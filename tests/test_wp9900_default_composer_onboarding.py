"""WP-9900A (Plan 01 Part A): 2-intent default composer, safe prompted
defaults, zero-config project auto-detection, R13-098 onboarding fixes and
7-locale UI key parity.

Hermetic by construction: no network beyond loopback fakes on 127.0.0.1, no
GPU, scripted calibration clients, tmp_path isolation and monkeypatched
probes/brokers. Deterministic under cp1252 / PYTHONIOENCODING (no unicode is
ever printed; catalog values are compared, not rendered).

Run:  python -m pytest tests/test_wp9900_default_composer_onboarding.py -q
"""
from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pedacito.config as config_pkg  # noqa: E402
from pedacito import (  # noqa: E402
    cli, discovery, doctor, interleaved, modelcard, setup_wizard, workspace,
)
import pedacito.imagegen as imagegen_mod  # noqa: E402
import pedacito.security as security_mod  # noqa: E402
import pedacito.session_ctx as session_ctx_mod  # noqa: E402
from pedacito import i18n  # noqa: E402
from pedacito import llm as llm_mod  # noqa: E402
from pedacito.cli import cmd_models, cmd_tools, registry as cli_registry  # noqa: E402
from pedacito.cli.parser import build_parser  # noqa: E402
from pedacito.command_aliases import resolve_tui_command  # noqa: E402
from pedacito.config import Config, REFERENCE_TEMPLATE, TEMPLATE  # noqa: E402
from pedacito.config.schema import (  # noqa: E402
    PROMPTED_CAPABILITIES,
    capability_explicitly_disabled,
    capability_prompted_default,
)
from pedacito.gui import core, jobs  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402
from pedacito.gui.routes import projects as projects_routes  # noqa: E402
from pedacito.llm import LLMError  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from pedacito.loop import gather  # noqa: E402
from pedacito.setup_wizard import HardwareProbe  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from pedacito.tui import commands as tui_commands  # noqa: E402
from pedacito.tui.common import _SLASH_COMMANDS  # noqa: E402
from test_features_misc import Model  # noqa: E402  (scripted calibration client)

ROOT = Path(__file__).resolve().parents[1]
LOCALE_DIR = ROOT / "pedacito" / "locales"
LOCALE_CODES = ("en", "es", "de", "fr", "ja", "pt-br", "zh")
COMMUNITY_CODES = ("fr", "de", "pt-br", "ja", "zh")

LOCAL = "http://127.0.0.1:11434/v1"

# ---------------------------------------------------------------------------
# The 27 i18n keys WP-9900A introduces (verified against the working tree:
# PDC.t/t literals in chat.js / settings_providers.js / settings.js, the
# variable-keyed settings.fit.* map, and the TUI _tr_fallback calls).
# ---------------------------------------------------------------------------
NEW_KEYS = [
    "gui.intent.aria",
    "gui.intent.build.label",
    "gui.intent.build.title",
    "gui.intent.plan.label",
    "gui.intent.plan.title",
    "gui.power.summary",
    "gui.power.summary_title",
    "gui.power.batch_auto",
    "gui.power.plan_only",
    "gui.power.plan_file",
    "gui.power.plan_file_ph",
    "gui.power.creative",
    "gui.power.critic",
    "gui.power.critic_title",
    "gui.power.delegation",
    "gui.power.loop",
    "gui.power.loop_hint",
    "settings.scan.installed",
    "settings.scan.installed_title",
    "settings.scan.fit_title",
    "settings.calall.step_of",
    "settings.fit.fits_vram",
    "settings.fit.tight",
    "settings.fit.too_large",
    "tui.calibration.progress",
    "tui.calibration.done",
    "tui.chat_intent.build",
    "tui.chat_intent.plan",
]

NEW_KEY_PLACEHOLDERS = {
    "settings.calall.step_of": {"step", "total"},
    "tui.calibration.done": {"profile"},
    # every other new key carries no placeholder
}

# EN strings for keys whose JS fallback is not a plain literal (dynamic
# concatenation) or that live in Python (TUI).
HARDCODED_EN = {
    "settings.calall.step_of": "step {step}/{total}",
    "settings.fit.fits_vram": "Fits VRAM",
    "settings.fit.tight": "Tight",
    "settings.fit.too_large": "Too large for VRAM",
    "tui.calibration.progress": "Calibrating",
    "tui.calibration.done": "Calibration finished ({profile}).",
    # TUI intent labels: English fallbacks of the _tt() calls in
    # tui/render.py `_chat_intent_label` (compact slash form, no spaces)
    "tui.chat_intent.build": "Build/Edit",
    "tui.chat_intent.plan": "Plan/Ask",
}

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
_PDC_T_RE = re.compile(
    r"PDC\.t\(\s*'([A-Za-z][\w.]*)'\s*,\s*null\s*,\s*'((?:[^'\\]|\\.)*)'")
_JS_T_RE = re.compile(
    r"(?<![A-Za-z0-9_.])t\(\s*'([A-Za-z][\w.]*)'\s*,\s*(?:null|\{[^}]*\})"
    r"\s*,\s*'((?:[^'\\]|\\.)*)'")


def _catalog(code: str) -> dict:
    return json.loads((LOCALE_DIR / f"{code}.json").read_bytes()
                      .decode("utf-8"))


def _js_fallbacks(rel: str, pattern: re.Pattern) -> dict:
    text = (ROOT / rel).read_text(encoding="utf-8")
    out: dict[str, str] = {}
    for m in pattern.finditer(text):
        key, raw = m.group(1), m.group(2)
        decoded = raw.encode("ascii", "backslashreplace").decode(
            "unicode_escape") if raw.isascii() else raw
        out.setdefault(key, decoded)
    return out


def _expected_placeholders(key: str) -> set:
    return set(NEW_KEY_PLACEHOLDERS.get(key, set()))


# ---------------------------------------------------------- loopback fakes --

class _FakeHTTP:
    """Minimal loopback HTTP fake (127.0.0.1, ephemeral port)."""

    def __init__(self, handler_cls):
        self._srv = LocalHTTPServer(("127.0.0.1", 0), handler_cls)
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(5)


def _models_handler(models, size_fn=None):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            if path.rstrip("/") in ("/v1/models", "/api/v1/models"):
                data = []
                for mid in models:
                    row = {"id": mid}
                    if size_fn:
                        row["size"] = size_fn(mid)
                    data.append(row)
                body = json.dumps({"data": data}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()
    return H


class _Auth401Handler(BaseHTTPRequestHandler):
    """Answers 401 on every /models path (auth-gated LM Studio shape)."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"error": {"type": "authentication_error",
                                     "message": "bad token"}}).encode()
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _tui_session(tmp_path: Path) -> TuiSession:
    return TuiSession(tmp_path, Config(), client=None, headless=True,
                      stdout=io.StringIO(), width=100, height=30)


def _card_home(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "cards"
    home.mkdir()
    monkeypatch.setattr(modelcard, "_path", lambda: home / "model_cards.json")
    return home


# ===========================================================================
# A. 7-locale UI key parity (plan item 5 / invariant 4)
# ===========================================================================

def test_all_seven_catalogs_carry_every_wp9900_key():
    for code in LOCALE_CODES:
        catalog = _catalog(code)
        for key in NEW_KEYS:
            value = catalog.get(key)
            assert isinstance(value, str), (code, key, "missing or not str")
            assert value.strip(), (code, key, "empty value")


def test_wp9900_key_placeholders_match_across_all_catalogs():
    for code in LOCALE_CODES:
        catalog = _catalog(code)
        for key in NEW_KEYS:
            got = set(_PLACEHOLDER_RE.findall(catalog[key]))
            assert got == _expected_placeholders(key), (code, key, got)


def test_english_catalog_matches_the_inline_js_fallbacks():
    """EN catalog values must equal the fallbacks the JS renders when the
    catalog key is missing, so EN never changes under users."""
    chat_fb = _js_fallbacks("pedacito/gui/static/views/chat.js", _PDC_T_RE)
    sp_fb = _js_fallbacks(
        "pedacito/gui/static/views/settings_providers.js", _JS_T_RE)
    st_fb = _js_fallbacks("pedacito/gui/static/settings.js", _JS_T_RE)
    en = _catalog("en")
    checked = 0
    for key in NEW_KEYS:
        # hardcoded EN wins: some JS fallbacks are dynamic expressions the
        # literal regex cannot capture (settings.calall.step_of concatenates)
        fallback = (HARDCODED_EN.get(key) or chat_fb.get(key)
                    or sp_fb.get(key) or st_fb.get(key))
        if fallback is None:
            continue
        assert en[key] == fallback, key
        checked += 1
    assert checked >= 24, f"only {checked} fallbacks verified"


def test_spanish_catalog_translates_wp9900_keys():
    en = _catalog("en")
    es = _catalog("es")
    differing = [k for k in NEW_KEYS if es[k] != en[k]]
    # Only the product name "Batch Auto / PLAN.md" may stay verbatim.
    assert len(differing) >= len(NEW_KEYS) - 2, differing
    assert es["settings.scan.installed"] == "Ya instalado localmente"
    assert es["settings.fit.too_large"] == "Demasiado grande para la VRAM"
    assert es["tui.calibration.done"] == \
        "Calibraci\u00f3n finalizada ({profile})."
    assert es["gui.power.summary"] == "Opciones avanzadas"
    assert es["tui.chat_intent.build"] == "Construir/Editar"
    assert es["tui.chat_intent.plan"] == "Planificar/Preguntar"


def test_community_catalogs_do_not_copy_english_for_wp9900_keys():
    en = _catalog("en")
    for code in COMMUNITY_CODES:
        other = _catalog(code)
        same = [k for k in NEW_KEYS if other[k] == en[k]]
        # "Batch Auto / PLAN.md" (product name) + "Critic Pass" (reserved
        # slot name) may stay; everything else must be translated.
        assert len(same) <= 3, (code, same)


def test_wp9900_keys_resolve_through_i18n_in_every_locale():
    for code in LOCALE_CODES:
        for key in NEW_KEYS:
            got = i18n.t(key, lang=code)
            assert got != key, (code, key, "unresolved")
            assert got.strip()


def test_backend_fit_labels_match_english_catalog():
    """discovery.FIT_LABELS / INSTALLED_LOCALLY_LABEL are the stable backend
    contract; the EN catalog must render the same strings the GUI badges use."""
    en = _catalog("en")
    assert discovery.INSTALLED_LOCALLY_LABEL == en["settings.scan.installed"]
    assert discovery.FIT_LABELS["fits"] == en["settings.fit.fits_vram"]
    assert discovery.FIT_LABELS["tight"] == en["settings.fit.tight"]
    assert discovery.FIT_LABELS["too_large"] == en["settings.fit.too_large"]


def test_full_catalog_key_set_parity_regression():
    """Regression guard mirroring test_i18n_and_docs_integrity: identical key
    sets, no empty values, placeholders match per key across all 7."""
    en = _catalog("en")
    assert len(en) > 0
    for code in LOCALE_CODES[1:]:
        other = _catalog(code)
        assert set(en) == set(other), code
        assert len(other) == len(en), code
        for key, value in other.items():
            assert isinstance(value, str) and value.strip(), (code, key)
        for key in en:
            assert set(_PLACEHOLDER_RE.findall(en[key])) == \
                set(_PLACEHOLDER_RE.findall(other[key])), (code, key)


# ===========================================================================
# B. GUI static surface: 2-intent composer + Power Options drawer
# ===========================================================================

def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_chat_js_exposes_two_primary_intents():
    js = _read("pedacito/gui/static/views/chat.js")
    assert 'id="intentBar"' in js
    assert 'role="group"' in js
    assert "gui.intent.aria" in js
    assert "gui.intent.build.label" in js and "'Build / Edit'" in js
    assert "gui.intent.plan.label" in js and "'Plan / Ask'" in js
    # the two intents map onto existing router modes, not new backend surfaces
    assert "function composerIntent()" in js
    assert "S.mode === 'auto-route'" in js and "return 'build'" in js
    assert "S.mode === 'explain'" in js and "return 'plan'" in js
    assert "setMode('auto-route')" in js and "setMode('explain')" in js
    # the welcome copy names the two intents
    assert "<b>Build / Edit</b>" in js and "<b>Plan / Ask</b>" in js


def test_chat_js_power_options_drawer_holds_specialized_controls():
    js = _read("pedacito/gui/static/views/chat.js")
    assert "function PowerOptionsDrawer()" in js
    assert '<details id="powerOptions">' in js
    assert "gui.power.summary" in js and "gui.power.summary_title" in js
    # Batch Auto / PLAN.md group keeps plan_only + plan_file state
    assert 'id="powerBatchAuto"' in js
    assert "setAutoOpt('plan_only'" in js and "setAutoOpt('plan_file'" in js
    assert "gui.power.plan_file_ph" in js
    # Creative keeps the existing toggle + state
    assert 'id="powerCreative"' in js and "creativeBtn" in js
    assert "toggleCreative" in js and "S.creative" in js
    # Critic Pass became a real opt-in toggle in the Power Options grid
    # (WP-9901B Slice 4B): the disabled "coming soon" slot is gone.
    assert 'id="powerCritic"' in js
    assert "setCriticPass" in js and "setCriticProfile" in js
    assert "gui.power.critic_toggle" in js and "gui.power.critic_title" in js
    assert "gui.power.critic_soon" not in js
    # Delegation & verification: auto-delegate, subagents, post-edit verify
    assert 'id="powerRouting"' in js
    assert "autoRouteChip" in js and "setAutoRoute" in js
    assert "subagentsChip" in js and "setAllowSubagents" in js
    assert "postEditVerifyChip" in js and "setPostEditVerify" in js
    # Loop override renders the real execution_mode control or a hint
    assert 'id="powerLoop"' in js
    assert "'execution_mode'" in js and "gui.power.loop_hint" in js
    # the drawer is mounted in the composer
    assert "<${PowerOptionsDrawer} />" in js


def test_chat_js_preserves_legacy_modes_and_layered_escape():
    js = _read("pedacito/gui/static/views/chat.js")
    # every legacy mode stays reachable through the mode pill
    assert 'id="modePill"' in js
    assert "loopPill(s, S.loop)" in js
    # the legacy chip ids survive the move into the drawer
    for chip in ("creativeBtn", "autoRouteChip", "subagentsChip",
                 "postEditVerifyChip"):
        assert chip in js, chip
    # Escape closes the drawer (layered dismissal) before other surfaces
    assert "function closePowerOptions()" in js
    assert "closePowerOptions()" in js
    esc_pos = js.index("} else if (menuOpen) {")
    power_pos = js.index("} else if (closePowerOptions()) {")
    confirm_pos = js.index("} else if (S.ui.modeConfirm) {")
    assert esc_pos < power_pos < confirm_pos


def test_components_css_two_intent_and_drawer_styles():
    css = _read("pedacito/gui/static/styles/components.css")
    assert "#intentBar" in css
    assert ".intent-btn" in css and ".intent-btn.on" in css
    assert ".intent-btn:focus-visible" in css
    assert "#powerOptions" in css
    assert "#powerOptions > summary" in css
    assert "#powerOptions[open]" in css
    assert ".power-grid" in css and ".power-group" in css
    assert ".power-file" in css and ".power-note" in css
    assert ".power-loop-field" in css
    # fit badges carry their own text signal (color is never the only cue)
    assert ".tag.fit-ok" in css and ".tag.fit-warn" in css
    assert ".tag.fit-err" in css


def _media_blocks(css: str, query: str) -> list[str]:
    """Bodies of every @media block matching `query` (brace-balanced)."""
    blocks: list[str] = []
    pos = 0
    while True:
        start = css.find(query, pos)
        if start < 0:
            return blocks
        open_at = css.index("{", start)
        depth = 0
        end = -1
        for i in range(open_at, len(css)):
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        assert end >= 0, f"unbalanced {query}"
        blocks.append(css[open_at + 1:end])
        pos = end + 1


def test_components_css_compact_viewport_rules():
    css = _read("pedacito/gui/static/styles/components.css")
    # narrow viewports (375x812 class): intents and drawer stack
    narrow = "".join(_media_blocks(css, "@media (max-width: 540px)"))
    assert narrow, "max-width 540px media block missing"
    assert "#intentBar" in narrow and ".intent-btn" in narrow
    assert ".power-grid" in narrow and ".power-file" in narrow
    # short viewports (780x380 class): the drawer shrinks so Send/Stop stay
    short = "".join(_media_blocks(css, "@media (max-height: 540px)"))
    assert short, "max-height 540px media block missing"
    assert "#powerOptions" in short
    assert "max-height" in short


def test_settings_providers_installed_copy_and_fit_badges():
    js = _read("pedacito/gui/static/views/settings_providers.js")
    assert "function modelInstalledLocally(r)" in js
    for flag in ("r.installed === true", "r.installed_locally === true",
                 "r.local === true", "r.downloaded === true"):
        assert flag in js, flag
    # installed rows render the label, never a size/download prompt
    assert "function scanSizeCell(r)" in js
    assert "settings.scan.installed" in js
    assert "settings.scan.installed_title" in js
    assert "'Already installed locally'" in js
    # fit badges prefer the backend classification, then compute defensively;
    # the badge key carries the fit basis so a RAM verdict never reads
    # "Fits VRAM" (WP-91000 honest RAM/VRAM labels).
    assert "function modelFitBadge(r)" in js
    assert "r.fit || r.fit_class || r.vram_fit" in js
    assert "_fitBasisOf" in js and "fit_basis" in js
    for klass in ("fits_vram", "fits_ram", "tight_vram", "tight_ram",
                  "too_large_vram", "too_large_ram"):
        assert f"'settings.fit.{klass}'" in js, klass
    assert "function modelFitBadgeText(badge)" in js
    assert "modelInstalledLocally, modelFitBadge, modelFitBadgeText, " \
           "scanSizeCell" in js


def test_settings_providers_calibration_progress_rendering():
    js = _read("pedacito/gui/static/views/settings_providers.js")
    # the calibrate-all modal reads the live progress payload defensively
    assert "j.progress || null" in js
    assert "settings.calall.step_of" in js
    assert "jp.percent" in js and "jp.step" in js and "jp.message" in js
    # percent is clamped and rendered next to the step counter
    assert "Math.min(100, Math.round(pct))" in js


def test_settings_js_scan_table_uses_fit_badges_and_installed_copy():
    js = _read("pedacito/gui/static/settings.js")
    assert "modelFitBadge" in js and "modelFitBadgeText" in js
    assert "scanSizeCell" in js
    assert "settings.scan.fit_title" in js
    assert "'tag fit-' + fitBadge.cls" in js


NODE_BIN = shutil.which("node")


@pytest.mark.skipif(NODE_BIN is None, reason="node not available")
def test_changed_gui_js_passes_node_syntax_check(tmp_path):
    for rel in ("pedacito/gui/static/views/chat.js",
                "pedacito/gui/static/views/settings_providers.js",
                "pedacito/gui/static/settings.js"):
        target = tmp_path / (Path(rel).stem + ".mjs")
        target.write_bytes((ROOT / rel).read_bytes())
        proc = subprocess.run([NODE_BIN, "--check", str(target)],
                              capture_output=True, timeout=60)
        assert proc.returncode == 0, \
            f"{rel}: {proc.stderr.decode('utf-8', 'replace')[:400]}"


# ===========================================================================
# C. TUI surface: intent labels, preserved commands, calibration progress
# ===========================================================================

def test_tui_help_documents_two_intents_and_preserves_power_commands():
    help_en = tui_commands.HELP_TEXT
    for cmd in ("/plan", "/loop", "/chat-mode", "/creative",
                "/auto-delegate", "/verify", "/agents", "/auto", "/hybrid",
                "/mode"):
        assert cmd in help_en, cmd
    assert "Build/Edit" in help_en and "Plan/Ask" in help_en
    assert "Power Options" in help_en
    assert "strictly read-only" in help_en.lower()
    # the help footer keeps its classic shortcuts line; the keys overlay
    # keeps its own quit entry
    assert "/help | /quit" in help_en
    assert "/quit" in tui_commands.KEYS_TEXT


def test_tui_help_es_documents_two_intents():
    help_es = tui_commands.HELP_TEXT_ES
    assert "Build/Edit" in help_es and "Plan/Ask" in help_es
    assert "Dos intenciones primarias" in help_es
    assert "solo lectura" in help_es


def test_tui_slash_commands_all_resolve():
    """Invariant 1: no slash command is lost by the 2-intent relabel."""
    for cmd in ("/plan", "/loop", "/chat-mode", "/creative",
                "/auto-delegate", "/verify", "/agents", "/auto", "/hybrid",
                "/mode", "/ask", "/how"):
        assert resolve_tui_command(cmd) == cmd, cmd
    # subagents live under /agents (there is no /subagents command)
    assert "/agents" in _SLASH_COMMANDS


def test_tui_intent_label_maps_modes_to_two_intents(tmp_path):
    s = _tui_session(tmp_path)
    s.chat_mode = "auto-route"
    assert s._chat_intent_label() == "Build/Edit"
    s.chat_mode = "ask"
    assert s._chat_intent_label() == "Plan/Ask"
    # advanced modes keep their raw names (the header stays honest)
    for mode in ("task", "auto", "plan"):
        s.chat_mode = mode
        assert s._chat_intent_label() == mode
    # the labels are localized through tui.chat_intent.* catalog keys
    s.lang = "es"
    s.chat_mode = "auto-route"
    assert s._chat_intent_label() == "Construir/Editar"
    s.chat_mode = "ask"
    assert s._chat_intent_label() == "Planificar/Preguntar"
    s.chat_mode = "task"
    assert s._chat_intent_label() == "task"     # raw name in any language
    s.lang = "en"


def test_tui_calibration_progress_badge(tmp_path):
    s = _tui_session(tmp_path)
    assert s._calibration_progress_badge() == ""
    s._calibration_progress = {
        "phase": "metadata", "step": 3, "total": 13, "percent": 23.1,
        "message": "Reading server metadata", "profile": "p1", "done": False}
    badge = s._calibration_progress_badge()
    assert "Calibrating" in badge
    assert "step 3/13" in badge and "23%" in badge
    assert "Reading server metadata" in badge
    # the header badge prefers live progress over the classic badge
    assert s._calibration_badge() == badge
    # a finished calibration clears the live badge
    s._calibration_progress["done"] = True
    assert s._calibration_progress_badge() == ""


def test_tui_calibration_progress_badge_degrades_defensively(tmp_path):
    s = _tui_session(tmp_path)
    s._calibration_progress = {"phase": "metadata", "step": 1, "total": 0,
                               "percent": 0, "message": "", "done": False}
    badge = s._calibration_progress_badge()
    assert "Calibrating" in badge and "step 1" in badge
    s._calibration_progress = None
    assert s._calibration_progress_badge() == ""


def test_tui_session_consumes_calibration_progress_events(tmp_path):
    s = _tui_session(tmp_path)
    s._apply_event("calibration_progress", {
        "phase": "metadata", "step": 2, "total": 13, "percent": 15.4,
        "message": "Reading server metadata", "profile": "qwen",
        "done": False})
    assert s._calibration_progress is not None
    assert s._calibration_progress["step"] == 2
    assert s.activity and "step 2/13" in s.activity[-1]
    # terminal event clears the badge and announces completion
    s._apply_event("calibration_progress", {
        "phase": "done", "step": 13, "total": 13, "percent": 100.0,
        "message": "Calibration complete", "profile": "qwen", "done": True})
    assert s._calibration_progress is None
    texts = [body for _kind, body in s.transcript]
    assert any("Calibration finished (qwen)" in t for t in texts)


def test_tui_calibration_progress_handles_bad_payloads(tmp_path):
    s = _tui_session(tmp_path)
    s.show_calibration_progress(None)
    s.show_calibration_progress("not-a-dict")
    s.show_calibration_progress({})
    assert s._calibration_progress is None
    s._apply_event("calibration_progress", None)   # must not raise
    assert s._calibration_progress is None


def test_tui_calibration_messages_use_locale_keys(tmp_path):
    s = _tui_session(tmp_path)
    assert s._tr_fallback("tui.calibration.progress", "Calibrating") == \
        _catalog("en")["tui.calibration.progress"]
    s.lang = "es"
    done = s._tr_fallback("tui.calibration.done", "Calibration finished.",
                          profile="mi-perfil")
    assert done == _catalog("es")["tui.calibration.done"].format(
        profile="mi-perfil")
    assert done != "tui.calibration.done"


# ===========================================================================
# D. Safe interactive-prompted defaults (fail-closed guarantees)
# ===========================================================================

def _broker(monkeypatch, active: bool):
    monkeypatch.setattr(security_mod, "permission_broker_active",
                        lambda: active)


def _session_mode(monkeypatch, mode: str | None):
    sess = None if mode is None else SimpleNamespace(mode=mode)
    monkeypatch.setattr(session_ctx_mod, "current_session", lambda: sess)


def test_prompted_capability_contract():
    assert PROMPTED_CAPABILITIES == ("allow_write", "allow_shell")
    cfg = Config()
    cfg.sources = {}
    # a fresh direct Config leaves both capabilities at the implicit default
    assert cfg.allow_write is False and cfg.allow_shell is False
    assert "allow_write" not in getattr(
        cfg, "_explicit_disabled_capabilities", set())
    assert "allow_shell" not in getattr(
        cfg, "_explicit_disabled_capabilities", set())
    assert capability_explicitly_disabled(cfg, "allow_write") is False
    # non-prompted keys just report the raw flag
    assert capability_prompted_default(cfg, "allow_serve") is False
    cfg.allow_serve = True
    assert capability_prompted_default(cfg, "allow_serve") is True


def test_fresh_interactive_config_prompts_under_broker(monkeypatch):
    _broker(monkeypatch, True)
    _session_mode(monkeypatch, None)
    cfg = Config()
    cfg.sources = {}
    assert capability_prompted_default(cfg, "allow_write") is True
    assert capability_prompted_default(cfg, "allow_shell") is True
    # explicit true grants without asking (raw flag on)
    cfg.allow_write = True
    assert capability_prompted_default(cfg, "allow_write") is True


def test_explicit_false_fails_closed_despite_broker(monkeypatch):
    _broker(monkeypatch, True)
    _session_mode(monkeypatch, None)
    cfg = Config()
    cfg.sources = {"allow_write": "user config",
                   "allow_shell": "project config"}
    assert capability_explicitly_disabled(cfg, "allow_write") is True
    assert capability_explicitly_disabled(cfg, "allow_shell") is True
    assert capability_prompted_default(cfg, "allow_write") is False
    assert capability_prompted_default(cfg, "allow_shell") is False


@pytest.mark.parametrize("flag", ["safe_mode", "_unattended",
                                  "_non_interactive", "_subagent_readonly"])
def test_gate_fails_closed_for_unsafe_modes(monkeypatch, flag):
    _broker(monkeypatch, True)
    _session_mode(monkeypatch, None)
    cfg = Config()
    cfg.sources = {}
    setattr(cfg, flag, True)
    assert capability_prompted_default(cfg, "allow_write") is False
    assert capability_prompted_default(cfg, "allow_shell") is False


@pytest.mark.parametrize("mode", ["plan", "read_only", "readonly"])
def test_gate_fails_closed_for_readonly_permission_modes(monkeypatch, mode):
    _broker(monkeypatch, True)
    _session_mode(monkeypatch, None)
    cfg = Config()
    cfg.sources = {}
    cfg.permission_mode = mode
    assert capability_prompted_default(cfg, "allow_write") is False
    assert capability_prompted_default(cfg, "allow_shell") is False


def test_gate_fails_closed_for_never_approval_policy(monkeypatch):
    _broker(monkeypatch, True)
    _session_mode(monkeypatch, None)
    cfg = Config()
    cfg.sources = {}
    cfg.approval_policy = "never"
    assert capability_prompted_default(cfg, "allow_write") is False
    assert capability_prompted_default(cfg, "allow_shell") is False


@pytest.mark.parametrize("mode", ["headless", "daemon", "subagent",
                                  "unattended"])
def test_gate_fails_closed_for_noninteractive_session_modes(monkeypatch,
                                                             mode):
    _broker(monkeypatch, True)
    _session_mode(monkeypatch, mode)
    cfg = Config()
    cfg.sources = {}
    assert capability_prompted_default(cfg, "allow_write") is False
    assert capability_prompted_default(cfg, "allow_shell") is False


def test_diff_review_gates_writes_but_never_shell(monkeypatch):
    _broker(monkeypatch, False)          # no live broker at all
    _session_mode(monkeypatch, None)
    cfg = Config()
    cfg.sources = {}
    cfg._review_mode = True
    # Diff Review staging is itself the interactive safety gate for writes
    assert capability_prompted_default(cfg, "allow_write") is True
    # shell execution is NEVER gated by Diff Review alone
    assert capability_prompted_default(cfg, "allow_shell") is False
    cfg._review_mode = False
    cfg._dry_run_mode = True
    assert capability_prompted_default(cfg, "allow_write") is True
    assert capability_prompted_default(cfg, "allow_shell") is False


def test_no_gate_means_fail_closed(monkeypatch):
    _broker(monkeypatch, False)
    _session_mode(monkeypatch, None)
    cfg = Config()
    cfg.sources = {}
    assert capability_prompted_default(cfg, "allow_write") is False
    assert capability_prompted_default(cfg, "allow_shell") is False


def _loaded_config(monkeypatch, tmp_path: Path, user_text: str = "",
                   root: Path | None = None):
    user_cfg = tmp_path / "user" / "config.toml"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(user_text, encoding="utf-8")
    monkeypatch.setattr(config_pkg, "USER_CONFIG", user_cfg)
    return config_pkg.load(root=root, require_hardware=False,
                           warn_budgets=False, upgrade_user_config=False)


def test_loader_records_user_config_explicit_false(monkeypatch, tmp_path):
    cfg = _loaded_config(
        monkeypatch, tmp_path,
        'base_url = "http://localhost:11434/v1"\nmodel = "m"\n'
        'allow_write = false\n')
    assert cfg.allow_write is False
    assert cfg.sources.get("allow_write", "default") != "default"
    assert "allow_write" in cfg._explicit_disabled_capabilities
    assert capability_explicitly_disabled(cfg, "allow_write") is True
    assert capability_prompted_default(cfg, "allow_write") is False


def test_loader_untrusted_project_false_cannot_widen_prompted_default(
        monkeypatch, tmp_path):
    """Security-critical: an UNTRUSTED project's allow_write=false is dropped
    by trust filtering, but the loader records it BEFORE filtering, so it can
    never be relaxed into the prompted default (and never hardens either)."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".pedacito.toml").write_text("allow_write = false\n"
                                         "allow_shell = false\n",
                                         encoding="utf-8")
    cfg = _loaded_config(monkeypatch, tmp_path, root=proj)
    # trust filtering dropped the project values ...
    assert cfg.sources.get("allow_write", "default") == "default"
    # ... but the explicit denial is still tracked and honored
    assert "allow_write" in cfg._explicit_disabled_capabilities
    assert "allow_shell" in cfg._explicit_disabled_capabilities
    assert capability_explicitly_disabled(cfg, "allow_write") is True
    _broker(monkeypatch, True)
    _session_mode(monkeypatch, None)
    assert capability_prompted_default(cfg, "allow_write") is False
    assert capability_prompted_default(cfg, "allow_shell") is False


def test_loader_records_profile_layer_explicit_false(monkeypatch, tmp_path):
    user_cfg = tmp_path / "user" / "config.toml"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(
        'base_url = "http://localhost:11434/v1"\nmodel = "m"\n\n'
        '[profiles.safe]\nallow_shell = false\n', encoding="utf-8")
    monkeypatch.setattr(config_pkg, "USER_CONFIG", user_cfg)
    cfg = config_pkg.load(root=None, profile="safe", require_hardware=False,
                          warn_budgets=False, upgrade_user_config=False)
    assert cfg.allow_shell is False
    assert "allow_shell" in cfg._explicit_disabled_capabilities
    assert capability_explicitly_disabled(cfg, "allow_shell") is True


def test_loader_records_env_layer_explicit_false(monkeypatch, tmp_path):
    monkeypatch.setenv("PEDACITO_ALLOW_WRITE", "false")
    cfg = _loaded_config(monkeypatch, tmp_path,
                         'base_url = "http://localhost:11434/v1"\n'
                         'model = "m"\n')
    assert cfg.allow_write is False
    assert str(cfg.sources.get("allow_write", "")).startswith("env ")
    assert capability_explicitly_disabled(cfg, "allow_write") is True
    _broker(monkeypatch, True)
    _session_mode(monkeypatch, None)
    assert capability_prompted_default(cfg, "allow_write") is False


def test_template_has_no_hardcoded_dead_end_and_is_honest():
    active = [ln for ln in TEMPLATE.splitlines()
              if re.match(r"^\s*allow_(write|shell)\s*=", ln)]
    assert active == [], f"TEMPLATE hardcodes capability flags: {active}"
    # the commented guidance explains unset/false/true semantics
    assert "prompted through the live permission broker" in TEMPLATE
    assert "# allow_write = false" in TEMPLATE
    assert "# allow_shell = false" in TEMPLATE


def test_reference_template_guidance_is_honest():
    assert re.search(r"# allow_write enables.*?unset = prompt",
                     REFERENCE_TEMPLATE, re.S)
    assert "false = always" in REFERENCE_TEMPLATE
    assert "true = allow without asking" in REFERENCE_TEMPLATE
    assert re.search(r"# allow_shell enables.*?prompt",
                     REFERENCE_TEMPLATE, re.S)


def _explicit_off_cfg() -> Config:
    cfg = Config()
    cfg.sources = {"allow_write": "user config",
                   "allow_shell": "user config"}
    cfg._explicit_disabled_capabilities = {"allow_write", "allow_shell"}
    return cfg


def test_gather_explicit_refusal_messages():
    off = _explicit_off_cfg()
    write_msg = gather._explicit_capability_refusal(off, "write")
    assert write_msg.startswith("ERROR: `write` is disabled")
    assert "allow_write = false" in write_msg
    run_msg = gather._explicit_capability_refusal(off, "run")
    assert run_msg.startswith("ERROR: `run` is disabled")
    assert "allow_shell = false" in run_msg
    diag = gather._explicit_capability_refusal(off, "diagnose")
    assert diag.startswith("ERROR: `diagnose` is disabled")
    # a fresh unset config gets no hard refusal (the broker prompts instead)
    fresh = Config()
    fresh.sources = {}
    assert gather._explicit_capability_refusal(fresh, "write") == ""
    assert gather._explicit_capability_refusal(fresh, "run") == ""


def test_gather_schema_drops_explicitly_disabled_actions(monkeypatch):
    _broker(monkeypatch, True)
    off = _explicit_off_cfg()
    enum = gather._schema_for_cfg(off)["properties"]["action"]["enum"]
    for action in ("write", "append", "move", "delete", "rename", "run",
                   "diagnose"):
        assert action not in enum, action
    # a fresh interactive config keeps the broker-gated actions
    fresh = Config()
    fresh.sources = {}
    enum2 = gather._schema_for_cfg(fresh)["properties"]["action"]["enum"]
    assert "write" in enum2 and "run" in enum2 and "move" in enum2


def test_interleaved_schemas_respect_capabilities(monkeypatch):
    _broker(monkeypatch, True)
    fresh = Config()
    fresh.sources = {}
    names = [t["function"]["name"]
             for t in interleaved.build_tool_schemas(fresh, apply=True)]
    assert "move" in names and "run" in names
    off = _explicit_off_cfg()
    names_off = [t["function"]["name"]
                 for t in interleaved.build_tool_schemas(off, apply=True)]
    assert "move" not in names_off
    assert "run" not in names_off
    assert "edit_file" not in names_off
    assert "write_file" not in names_off
    # without a broker, a fresh config is not offered the prompt-only tools
    _broker(monkeypatch, False)
    names_cold = [t["function"]["name"]
                  for t in interleaved.build_tool_schemas(fresh, apply=True)]
    assert "move" not in names_cold and "run" not in names_cold


# ===========================================================================
# E. Zero-config project auto-detection
# ===========================================================================

def _detect(tmp: Path, **kwargs) -> dict:
    return workspace.detect_project_environment(tmp, **kwargs)


def _hermetic_detection(monkeypatch):
    """No PATH leakage and no real inference-server probes."""
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(discovery, "discover_servers",
                        lambda *a, **k: [])


def test_detect_pytest_project(tmp_path, monkeypatch):
    _hermetic_detection(monkeypatch)
    root = tmp_path / "pyproj"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "tests" / "test_x.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8")
    det = _detect(root)
    tr = det["test_runner"]
    assert tr["name"] == "pytest" and tr["detected"] is True
    assert "pytest" in det["test_command"]


def test_detect_vitest_project(tmp_path, monkeypatch):
    _hermetic_detection(monkeypatch)
    root = tmp_path / "jsproj"
    (root / "node_modules" / ".bin").mkdir(parents=True)
    (root / "node_modules" / ".bin" / "vitest").write_text("#!/bin/sh\n",
                                                           encoding="utf-8")
    (root / "package.json").write_text(json.dumps({
        "scripts": {"test": "vitest run"},
        "devDependencies": {"vitest": "^2.0.0"}}), encoding="utf-8")
    det = _detect(root)
    tr = det["test_runner"]
    assert tr["name"] == "vitest"
    assert "vitest" in det["test_command"]


def test_detect_cargo_project(tmp_path, monkeypatch):
    _hermetic_detection(monkeypatch)
    root = tmp_path / "rustproj"
    root.mkdir()
    (root / "Cargo.toml").write_text("[package]\nname = \"x\"\n",
                                     encoding="utf-8")
    det = _detect(root)
    assert det["test_runner"]["name"] == "cargo"
    assert det["test_command"] == "cargo test"


def test_detect_go_project(tmp_path, monkeypatch):
    _hermetic_detection(monkeypatch)
    root = tmp_path / "goproj"
    root.mkdir()
    (root / "go.mod").write_text("module example.com/x\n\ngo 1.22\n",
                                 encoding="utf-8")
    det = _detect(root)
    assert det["test_runner"]["name"] == "go"
    assert "go test" in det["test_command"]


def test_detect_local_checks_only_when_binaries_present(tmp_path,
                                                        monkeypatch):
    _hermetic_detection(monkeypatch)
    root = tmp_path / "checked"
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "ruff").write_text("#!/bin/sh\n",
                                                 encoding="utf-8")
    (root / "node_modules" / ".bin").mkdir(parents=True)
    (root / "node_modules" / ".bin" / "tsc").write_text("#!/bin/sh\n",
                                                        encoding="utf-8")
    det = _detect(root)
    assert det["linter"] == "ruff check ."
    assert det["type_checker"] == "npx --no-install tsc --noEmit"
    kinds = {c["name"]: c["kind"] for c in det["checks"]}
    assert kinds["ruff"] == "linter" and kinds["tsc"] == "type_checker"
    # nothing present -> nothing reported (never a download/install)
    empty = tmp_path / "empty"
    empty.mkdir()
    det2 = _detect(empty)
    assert det2["linter"] == "" and det2["type_checker"] == ""
    assert det2["checks"] == []


def test_detect_tsc_requires_project_local_binary(tmp_path, monkeypatch):
    _hermetic_detection(monkeypatch)
    # a bare PATH tsc must not be offered (npx --no-install guard)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/tsc"
                        if name == "tsc" else None)
    root = tmp_path / "tsc-only-path"
    root.mkdir()
    det = _detect(root)
    assert det["type_checker"] == ""


def test_detect_git_state_clean_then_dirty(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not available")
    # gitinfo resolves git via shutil.which, so keep PATH resolution alive;
    # only the inference-server probes are stubbed (loopback-only anyway).
    monkeypatch.setattr(discovery, "discover_servers",
                        lambda *a, **k: [])
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True,
                       capture_output=True,
                       env={"PATH": "/usr/bin:/bin",
                            "GIT_CONFIG_GLOBAL": "/dev/null",
                            "GIT_CONFIG_SYSTEM": "/dev/null",
                            "HOME": str(tmp_path)})
    git("init", "-q")
    git("symbolic-ref", "HEAD", "refs/heads/wp9900")
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    git("add", "a.txt")
    git("-c", "user.name=test", "-c", "user.email=t@e.test",
        "commit", "-qm", "init")
    det = _detect(root)
    g = det["git"]
    assert g["is_repo"] is True
    assert g["branch"] == "wp9900"
    assert g["clean"] is True and g["dirty"] is False
    assert g["head"]
    assert g["ahead"] is None and g["behind"] is None
    # untracked file -> dirty
    (root / "b.txt").write_text("new\n", encoding="utf-8")
    det = _detect(root)
    assert det["git"]["dirty"] is True
    assert det["git"]["clean"] is False
    assert "b.txt" in det["git"]["untracked_files"]
    # modified tracked file -> dirty list
    git("add", "b.txt")
    git("-c", "user.name=test", "-c", "user.email=t@e.test",
        "commit", "-qm", "second")
    (root / "a.txt").write_text("changed\n", encoding="utf-8")
    det = _detect(root)
    assert det["git"]["dirty"] is True
    assert "a.txt" in det["git"]["dirty_files"]
    # a non-repo directory reports not-a-repo
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _detect(plain)["git"]["is_repo"] is False


def test_detect_servers_probe_loopback_only(monkeypatch, tmp_path):
    recorded: dict = {}

    def fake_discover(*args, **kwargs):
        recorded.update(kwargs)
        return [("Lemonade", "http://localhost:11434/v1", ["lemon/m"])]

    monkeypatch.setattr(discovery, "discover_servers", fake_discover)
    monkeypatch.setattr("shutil.which", lambda name: None)
    det = _detect(tmp_path)
    # strictly loopback: no URLs, no profile URLs, no env injection, no LAN
    assert recorded.get("urls") == ()
    assert recorded.get("profile_urls") == ()
    assert recorded.get("lan_consent") is False
    assert recorded.get("include_env") is False
    ports = set(recorded.get("ports") or ())
    assert ports and ports <= {1234, 11434, 8000, 8080}
    assert float(recorded.get("timeout", 9)) <= 1.0
    assert float(recorded.get("budget", 99)) <= 2.0
    assert det["servers"] == [{"label": "Lemonade",
                               "base_url": "http://localhost:11434/v1",
                               "models": ["lemon/m"]}]
    assert det["inference_servers"] == det["servers"]
    assert det["network_calls"] == 0 and det["downloads"] == 0


def test_detect_dead_loopback_ports_make_no_http(monkeypatch, tmp_path):
    """With nothing listening, project detection must not issue a single HTTP
    request anywhere (dead-port guard), and any fallback probe stays on
    loopback."""
    attempted: list[str] = []

    class FakeRequests:
        @staticmethod
        def get(url, **kw):
            attempted.append(url)
            raise OSError("connection refused")

    monkeypatch.setattr(discovery, "_listening",
                        lambda root, timeout, deadline=None: False)
    monkeypatch.setattr(discovery, "requests", FakeRequests)
    monkeypatch.setattr("shutil.which", lambda name: None)
    det = _detect(tmp_path)
    assert det["servers"] == []
    for url in attempted:
        host = re.match(r"https?://([^/:]+)", url).group(1)
        assert host in ("localhost", "127.0.0.1"), url


def test_detect_payload_shape_and_empty_inputs(monkeypatch, tmp_path):
    _hermetic_detection(monkeypatch)
    det = _detect(tmp_path)
    for key in ("root", "test_runner", "test_command", "linter",
                "type_checker", "checks", "linters", "type_checkers", "git",
                "servers", "inference_servers", "network_calls", "downloads",
                "duration_ms"):
        assert key in det, key
    assert det["network_calls"] == 0 and det["downloads"] == 0
    assert det["duration_ms"] >= 0
    # None and missing directories never raise; they return the empty shape
    none_det = workspace.detect_project_environment(None)
    assert none_det["test_runner"]["name"] == ""
    assert none_det["git"]["is_repo"] is False
    missing = workspace.detect_project_environment(tmp_path / "nope")
    assert missing["root"] == ""


def test_gui_project_routes_registered():
    from pedacito.gui.routes import projects  # noqa: F401  (registers routes)
    assert "/api/project/environment" in gui_server.GET_ROUTES
    assert "/api/project/detection" in gui_server.GET_ROUTES


def test_gui_project_detection_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(discovery, "discover_servers",
                        lambda *a, **k: [])
    monkeypatch.setattr("shutil.which", lambda name: None)
    fake_state = SimpleNamespace(lock=threading.Lock(), root=tmp_path,
                                 project_detection={})
    # route handlers run with the server module's globals: patch STATE there
    monkeypatch.setattr(gui_server, "STATE", fake_state)
    code, payload = projects_routes._project_environment({}, None)
    assert code == 200 and payload["ok"] is True
    assert Path(payload["project"]).resolve() == tmp_path.resolve()
    assert Path(payload["detection"]["root"]).resolve() == tmp_path.resolve()
    assert payload["environment"] is payload["detection"]
    # the alias route returns the same shape
    code2, payload2 = projects_routes._project_detection({}, None)
    assert code2 == 200 and payload2["ok"] is True
    # a cached detection is served without recomputing
    fake_state.project_detection = {"root": "/cached-project"}
    _code, cached = projects_routes._project_environment({}, None)
    assert cached["detection"]["root"] == "/cached-project"
    # no project open -> empty payload, never an error
    fake_state.root = None
    fake_state.project_detection = {}
    code3, payload3 = projects_routes._project_environment({}, None)
    assert code3 == 200 and payload3["detection"] is None


def test_cli_project_command_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(discovery, "discover_servers",
                        lambda *a, **k: [])
    monkeypatch.setattr("shutil.which", lambda name: None)
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "tests" / "test_a.py").write_text(
        "def test_a():\n    assert True\n", encoding="utf-8")
    from pedacito.cli import dispatch
    rc = dispatch.main(["project", str(root), "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["test_runner"]["name"] == "pytest"
    assert payload["network_calls"] == 0 and payload["downloads"] == 0


def test_cli_project_registered_in_registry_and_specs():
    assert cli_registry.COMMAND_HANDLERS["project"] == \
        ("cmd_ops", "_cmd_project")
    assert "project" in cli_registry.EARLY_COMMANDS
    from pedacito.cli.specs import COMMAND_GROUPS, COMMAND_SPECS
    spec = next(s for s in COMMAND_SPECS if s["name"] == "project")
    # specs carry ("arg", flags_tuple, kwargs) entries
    flags = {tuple(a[1]) for a in spec["args"] if a[0] == "arg"}
    assert ("--json",) in flags
    assert ("--root",) in flags
    core_cmds = next(cmds for name, cmds in COMMAND_GROUPS
                     if "Core" in name)
    assert "project" in core_cmds


# ===========================================================================
# F. R13-098 onboarding: honest installed copy, fit badges, progress
# ===========================================================================

def test_annotate_model_record_installed_never_shows_download():
    rec = {"id": "qwen2.5-coder:7b", "size_bytes": 5_000_000_000}
    discovery.annotate_model_record(rec, installed=True, vram_gb=8,
                                    ram_gb=16)
    assert rec["installed"] is True
    assert rec["installed_locally"] is True
    assert rec["available_locally"] is True
    assert rec["installed_label"] == "Already installed locally"
    assert rec["install_label"] == "Already installed locally"
    assert rec["download_copy"] == "Already installed locally"
    assert rec["download_mb"] == 0 and rec["download_gb"] == 0.0
    assert rec["requires_download"] is False
    assert rec["download_required"] is False
    assert rec["fit_class"] in ("fits", "tight", "too_large", "unknown")
    blob = json.dumps(rec)
    assert "download ~" not in blob
    # uninstalled records keep no installed claim
    rec2 = {"id": "other"}
    discovery.annotate_model_record(rec2, installed=False, vram_gb=8)
    assert rec2.get("installed_locally") is not True
    assert discovery.install_fields(False)["installed"] is False


def test_describe_models_include_install_status(monkeypatch):
    srv = _FakeHTTP(_models_handler(
        ["qwen2.5-coder:7b", "llama-3-70b"],
        size_fn=lambda mid: 5_000_000_000 if "7b" in mid else 40_000_000_000))
    monkeypatch.setattr(llm_mod.LLMClient, "model_info",
                        lambda self, model=None: {
                            "size_bytes": 5_000_000_000 if model and "7b"
                            in model else 40_000_000_000})
    monkeypatch.setattr(llm_mod.LLMClient, "loaded_models",
                        lambda self: {})
    try:
        rows = discovery.describe_models(srv.url + "/v1", vram_gb=8,
                                         ram_gb=16,
                                         include_install_status=True)
        by_id = {r["id"]: r for r in rows}
        assert "qwen2.5-coder:7b" in by_id
        row = by_id["qwen2.5-coder:7b"]
        assert row["installed_locally"] is True
        assert row["installed_label"] == "Already installed locally"
        assert row["download_gb"] == 0.0
        assert row["requires_download"] is False
        assert "download ~" not in json.dumps(row)
        # the oversized twin is filtered by the VRAM filter, never badged as
        # an importable local model
        assert "llama-3-70b" not in by_id
        # without the flag, no install claims are made
        rows2 = discovery.describe_models(srv.url + "/v1", vram_gb=0)
        assert all(r.get("installed_locally") is not True for r in rows2)
    finally:
        srv.close()


def test_describe_models_oversized_badged_not_dropped_without_vram(
        monkeypatch):
    srv = _FakeHTTP(_models_handler(
        ["llama-3-70b"], size_fn=lambda mid: 40_000_000_000))
    monkeypatch.setattr(llm_mod.LLMClient, "model_info",
                        lambda self, model=None: {"size_bytes":
                                                  40_000_000_000})
    monkeypatch.setattr(llm_mod.LLMClient, "loaded_models",
                        lambda self: {})
    try:
        rows = discovery.describe_models(srv.url + "/v1", vram_gb=0,
                                         ram_gb=16,
                                         include_install_status=True)
        assert rows and rows[0]["fit_class"] == "too_large"
        # RAM-only budget (vram_gb=0): the badge names RAM, never VRAM.
        assert rows[0]["fit_label"] == "Too large for RAM"
        assert rows[0]["installed_locally"] is True
    finally:
        srv.close()


@pytest.mark.parametrize("model_id,vram,ram,expected", [
    ("qwen2.5-coder-4b", 8, 0, "fits"),          # 4B weights ~2.4GB < 6.4
    ("qwen2.5-coder-14b", 8, 16, "too_large"),   # 14B ~7GB*1.15 > 6.4
    ("qwen2.5-coder:27b", 8, 16, "too_large"),
    ("qwen3:30b-a3b", 8, 16, "too_large"),
    ("llama-3.1-70b", 8, 32, "too_large"),
    ("qwen2.5-coder-4b", 0, 16, "fits"),         # RAM fallback (50% budget)
    ("mystery-model", 0, 0, "unknown"),          # no size, no memory
])
def test_model_fit_classification_boundaries(model_id, vram, ram, expected):
    fit = discovery.model_fit_classification(model_id=model_id,
                                             vram_gb=vram, ram_gb=ram)
    assert fit["classification"] == expected
    assert fit["fit_class"] == expected
    # WP-91000: a RAM-only budget (VRAM unknown/zero) never claims a VRAM
    # label -- FIT_LABELS stays the stable VRAM-basis contract, and RAM-basis
    # verdicts get honest "Fits RAM" / "Tight in RAM" / "Too large for RAM".
    if fit.get("fit_basis") == "ram":
        ram_label = {"fits": "Fits RAM", "tight": "Tight in RAM",
                     "too_large": "Too large for RAM"}.get(expected)
        assert ram_label is not None
        assert fit["label"] == ram_label
        assert fit["fit_label"] == ram_label
    else:
        assert fit["label"] == discovery.FIT_LABELS[expected]
        assert fit["fit_label"] == discovery.FIT_LABELS[expected]


def test_model_fit_classification_size_boundaries():
    # explicit sizes: fits / tight / too_large against an 8GB VRAM budget
    fits = discovery.model_fit_classification(size_gb=4.0, vram_gb=8)
    assert fits["classification"] == "fits" and fits["fits"] is True
    tight = discovery.model_fit_classification(size_gb=5.5, vram_gb=8)
    assert tight["classification"] == "tight" and tight["fits"] is True
    large = discovery.model_fit_classification(size_gb=6.0, vram_gb=8)
    assert large["classification"] == "too_large" and large["fits"] is False
    # vram wins over ram when both known
    both = discovery.model_fit_classification(size_gb=2.5, vram_gb=8,
                                              ram_gb=64)
    assert both["fit_basis"] == "vram"


def _hw(vram=8.0, ram=16.0) -> HardwareProbe:
    return HardwareProbe("linux", "x86_64", ram, vram, "detected", 200.0,
                         ("ollama",), ())


def test_recommend_configuration_installed_model_honest_copy():
    res = setup_wizard.recommend_configuration(
        _hw(), installed_models=[{"id": "qwen2.5-coder:7b",
                                  "runtime": "ollama",
                                  "size_bytes": 4_700_000_000}],
        reachable_servers=[{"label": "Ollama",
                            "base_url": "http://localhost:11434/v1",
                            "models": ["qwen2.5-coder:7b"]}])
    rec = res["recommended"]
    assert rec["source"] in ("installed_model", "reachable_server")
    assert rec["installed_label"] == "Already installed locally"
    assert rec["download_mb"] == 0 and rec["download_gb"] == 0.0
    assert rec["requires_download"] is False
    assert "Already installed locally" in res["explanation"]
    assert "download ~" not in res["explanation"]


def test_recommend_configuration_oversized_alternatives_filtered():
    # Case A: an explicitly requested small model stays honestly a download;
    # the oversized installed model is filtered out of the visible list.
    res = setup_wizard.recommend_configuration(
        _hw(vram=6.0), model="qwen2.5-coder:3b",
        installed_models=[{"id": "llama-3.1-70b-instruct",
                           "runtime": "ollama",
                           "size_bytes": 40_000_000_000}])
    rec = res["recommended"]
    assert rec["model_id"] == "qwen2.5-coder:3b"
    assert rec.get("requires_download") is True
    for alt in res["alternatives"]:
        assert alt.get("fit_class") != "too_large", alt
    excluded = res.get("excluded_alternatives") or []
    assert any(a.get("model_id") == "llama-3.1-70b-instruct"
               and a.get("fit_class") == "too_large" for a in excluded)
    # Case B: with no explicit request the tier recommendation is chosen and
    # the oversized installed model is excluded with an honest badge.
    res2 = setup_wizard.recommend_configuration(
        _hw(vram=6.0),
        installed_models=[{"id": "llama-3.1-70b-instruct",
                           "runtime": "ollama",
                           "size_bytes": 40_000_000_000}])
    rec2 = res2["recommended"]
    # the recommendation is never silently oversized: it fits, is tight, or
    # carries the explicit "Too large for VRAM" badge
    assert rec2.get("fit_class") != "too_large" or \
        rec2.get("fit_label") == "Too large for VRAM"
    excluded2 = res2.get("excluded_alternatives") or []
    assert any(a.get("model_id") == "llama-3.1-70b-instruct"
               and a.get("fit_class") == "too_large"
               and a.get("installed_label") == "Already installed locally"
               for a in excluded2)
    # installed alternatives always carry the honest install fields
    for alt in res2["alternatives"]:
        if alt.get("source") == "installed_model":
            assert alt.get("installed_label") == "Already installed locally"


def test_format_setup_report_installed_copy():
    rec = {"model_id": "qwen2.5-coder:7b", "runtime": "ollama",
           "tier": "small", "installed_locally": True,
           "installed_label": "Already installed locally",
           "source": "installed_model", "download_gb": 0.0,
           "explanation": "x"}
    report = setup_wizard.format_setup_report({
        "ok": True, "recommendation": rec, "hardware": {
            "os_name": "linux", "arch": "x86_64", "ram_gb": 16.0,
            "vram_display": "8 GB", "vram_source": "detected",
            "disk_free_gb": 200.0, "runtimes": ["ollama"]}})
    assert "Already installed locally" in report
    assert "download ~" not in report
    # a not-installed recommendation keeps the download estimate
    rec2 = {"model_id": "qwen2.5-coder:7b", "runtime": "ollama",
            "tier": "small", "download_mb": 4700, "download_gb": 4.6,
            "disk_gb": 6.0, "explanation": "x"}
    report2 = setup_wizard.format_setup_report({
        "ok": True, "recommendation": rec2, "hardware": {}})
    assert "download ~4.6 GB" in report2


def test_installation_guidance_installed_omits_model_pull():
    inst = setup_wizard.installation_guidance(
        "linux", rec={"model_id": "qwen2.5-coder:3b", "runtime": "ollama",
                      "installed_locally": True,
                      "source": "installed_model"}, runtime="ollama")
    assert inst["installed_locally"] is True
    assert inst["installed_label"] == "Already installed locally"
    cmds = " ".join(str(s.get("command", "")) for s in inst["steps"])
    assert "ollama pull" not in cmds
    notes = " ".join(str(s.get("note", "")) for s in inst["steps"])
    assert "Already installed locally" in notes
    # the uninstalled path still offers the consent-gated pull
    inst2 = setup_wizard.installation_guidance(
        "linux", rec={"model_id": "qwen2.5-coder:3b",
                      "runtime": "ollama"}, runtime="ollama")
    assert inst2.get("installed_locally") is not True
    cmds2 = " ".join(str(s.get("command", "")) for s in inst2["steps"])
    assert "ollama pull qwen2.5-coder:3b" in cmds2


def _progress_contract(events: list, total: int | None = None):
    assert events, "no progress events emitted"
    for e in events:
        assert isinstance(e, dict)
        for field in ("phase", "step", "total", "message", "percent",
                      "profile", "done"):
            assert field in e, field
        assert 0 <= float(e["percent"]) <= 100
        assert int(e["step"]) >= 0
    steps = [int(e["step"]) for e in events]
    assert steps == sorted(steps), "steps must be monotonic"
    pcts = [float(e["percent"]) for e in events]
    assert pcts == sorted(pcts), "percent must be monotonic"
    last = events[-1]
    assert last["done"] is True
    assert float(last["percent"]) == 100.0
    assert int(last["step"]) == int(last["total"])
    if total is not None:
        assert int(last["total"]) == total


def test_calibration_progress_emit_contract():
    events: list = []
    modelcard._emit_calibration_progress(events.append, phase="p", step=3,
                                         total=10, message="m")
    # done clamps step to total (total never drops below step)
    modelcard._emit_calibration_progress(events.append, phase="d", step=99,
                                         total=10, message="m", done=True)
    assert events[0]["percent"] == 30.0
    assert events[1]["percent"] == 100.0
    assert events[1]["step"] == events[1]["total"]
    assert events[1]["done"] is True
    # a raising callback can never break calibration
    def boom(event):
        raise ValueError("callback exploded")
    modelcard._emit_calibration_progress(boom, phase="p", step=1, total=2,
                                         message="m")
    # non-callable progress is a no-op
    modelcard._emit_calibration_progress(None, phase="p", step=1, total=2,
                                         message="m")


def test_micro_calibrate_progress_events(monkeypatch, tmp_path):
    _card_home(monkeypatch, tmp_path)

    class BrokenClient:
        chars_per_token = 3.5
        native_override = None

        def model_info(self):
            raise RuntimeError("offline")

        def timing_record(self):
            return None

        def complete_once(self, messages, max_tokens, stream=False,
                          disable_thinking=True):
            raise RuntimeError("offline")

        def chat(self, messages, max_tokens, **kw):
            raise RuntimeError("offline")

    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "broken-model"
    cfg.vram_gb = 8
    cfg.sources = {}
    events: list = []
    out = modelcard.micro_calibrate(BrokenClient(), cfg, progress=events.append)
    assert out["chats_ok"] == 0        # unreachable server: partial card
    _progress_contract(events)
    phases = [e["phase"] for e in events]
    assert phases[0] == "start" and phases[-1] == "done"
    assert "metadata" in phases and "tokenizer" in phases


def test_full_calibrate_progress_events(monkeypatch, tmp_path):
    _card_home(monkeypatch, tmp_path)
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "qwen2.5-coder-7b"
    cfg.vram_gb = 24
    cfg.sources = {}
    events: list = []
    card = modelcard.calibrate(Model(True), cfg, verbose=False, quick=True,
                               progress=events.append)
    assert card.get("measured")
    _progress_contract(events)
    phases = [e["phase"] for e in events]
    assert phases[0] == "start" and phases[-1] == "done"
    assert "edit_format" in phases and "instructions" in phases


def test_bounded_calibrate_progress_events(monkeypatch, tmp_path):
    _card_home(monkeypatch, tmp_path)
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "qwen2.5-coder-7b"
    cfg.vram_gb = 24
    cfg.sources = {}
    events: list = []
    card = modelcard._calibrate_bounded(Model(True), cfg, verbose=False,
                                        quick=True, budget_seconds=25.0,
                                        progress=events.append)
    assert card.get("measured") or card.get("provenance")
    _progress_contract(events)


def test_auto_micro_calibrate_emits_skip_events(monkeypatch, tmp_path):
    _card_home(monkeypatch, tmp_path)
    events: list = []
    cfg = Config()
    cfg.sources = {}
    cfg.auto_micro_calibrate = False
    assert modelcard.auto_micro_calibrate(cfg, client=None,
                                          progress=events.append) is None
    assert events[-1]["phase"] == "skipped"
    assert events[-1]["done"] is True
    hosted = Config()
    hosted.sources = {}
    hosted.auto_micro_calibrate = True
    hosted.base_url = "https://api.openai.com/v1"
    hosted.provider = "openai"
    hosted.model = "gpt-4o"
    assert modelcard.auto_micro_calibrate(hosted, client=None,
                                          progress=events.append) is None
    assert events[-1]["phase"] == "skipped"
    assert "hosted" in events[-1]["message"].lower()


def test_calibrate_routes_image_progress(monkeypatch, tmp_path):
    _card_home(monkeypatch, tmp_path)
    monkeypatch.setattr(imagegen_mod, "profile_is_image_model",
                        lambda cfg, probe_server=False: True)
    seen: dict = {}

    def fake_image(cfg, verbose=True, cancel_event=None, progress=None):
        seen["progress"] = progress
        if callable(progress):
            progress({"phase": "done", "step": 3, "total": 3,
                      "message": "image calibration complete",
                      "percent": 100.0, "profile": "", "done": True})
        return {"version": 2, "modality": "image", "measured": {}}

    monkeypatch.setattr(modelcard, "calibrate_image_model", fake_image)
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "flux-dev"
    cfg.sources = {}
    events: list = []
    modelcard.calibrate(None, cfg, verbose=False, progress=events.append)
    assert seen["progress"] is not None
    assert events and events[-1]["done"] is True


def test_cli_call_calibration_compat_with_legacy_callables():
    def legacy(*args, **kwargs):
        if "progress" in kwargs:
            raise TypeError("legacy() got an unexpected keyword "
                            "argument 'progress'")
        return "legacy-result"

    def modern(*args, progress=None, **kwargs):
        return f"modern({progress is not None})"

    assert cmd_models._call_calibration(legacy, 1, 2) == "legacy-result"
    assert cmd_models._call_calibration(
        legacy, 1, progress=lambda e: None) == "legacy-result"
    assert cmd_models._call_calibration(modern, 1,
                                        progress=lambda e: None) == \
        "modern(True)"
    assert cmd_models._call_calibration(modern, 1) == "modern(False)"
    # jobs.py carries the same compatibility shim
    assert jobs._call_calibration(legacy, 1) == "legacy-result"


def test_gui_calibration_progress_callback(monkeypatch):
    class FakeBus:
        def __init__(self):
            self.events = []

        def publish(self, kind, **kw):
            self.events.append((kind, kw))

    bus = FakeBus()
    monkeypatch.setattr(core.STATE, "bus", bus)
    job = core.Job(1, "calibrate", "Calibrating")
    cb = jobs._calibration_progress_callback(job, "prof1", batch_index=1,
                                             batch_total=3)
    cb({"phase": "metadata", "step": 2, "total": 13, "message": "Reading",
        "percent": 15.4, "profile": "other", "done": False})
    assert job.progress["phase"] == "metadata"
    assert job.progress["step"] == 2
    assert job.progress["profile"] == "prof1"      # callback profile wins
    assert job.progress["batch_index"] == 1
    assert job.stream_phase == "metadata"
    kinds = [k for k, _ in bus.events]
    assert "calibration_progress" in kinds
    # malformed payloads never raise
    cb("not-a-dict")
    cb(None)
    assert job.progress["step"] == 2


def test_job_progress_exposed_in_state_payload(monkeypatch, tmp_path):
    job = core.Job(1, "calibrate", "Calibrating")
    assert job.progress == {}
    job.progress = {"phase": "metadata", "step": 2, "total": 13,
                    "message": "Reading", "percent": 15.4, "profile": "p",
                    "done": False}
    state = core.State(load_global_threads=False)
    monkeypatch.setattr(state, "job", job, raising=False)
    payload = state.status()
    jp = payload.get("job") or {}
    assert jp.get("kind") == "calibrate"
    assert jp.get("progress", {}).get("step") == 2
    assert jp.get("progress", {}).get("percent") == 15.4


# ===========================================================================
# G. Doctor: auth-gated endpoint (HTTP 401) handling
# ===========================================================================

def test_probe_endpoint_flags_auth_required(monkeypatch):
    import urllib.error
    import urllib.request

    def raise_401(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized",
                                     {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", raise_401)
    probe = doctor.probe_endpoint("http://localhost:1234/v1", timeout=1.0)
    assert probe["reachable"] is True
    assert probe["status"] == 401
    assert probe["auth_required"] is True
    assert probe["reason"] == "HTTP 401"

    class OkResp:
        status = 200

        def read(self, n):
            return json.dumps({"data": [{"id": "m1"}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=None: OkResp())
    healthy = doctor.probe_endpoint("http://localhost:11434/v1", timeout=1.0)
    assert healthy["reachable"] is True
    assert healthy["auth_required"] is False
    assert healthy["models"] == ["m1"]


def test_auth_gated_notice_variants():
    probe = {"reachable": True, "status": 401, "auth_required": True,
             "base_url": "http://localhost:1234/v1"}
    healthy = [{"label": "Lemonade",
                "base_url": "http://localhost:11434/v1",
                "models": ["lemon/m"]}]
    notice = doctor.auth_gated_endpoint_notice(probe, healthy,
                                               configured_url=probe["base_url"])
    assert notice and "NOTICE" in notice
    assert "Lemonade" in notice and "http://localhost:11434/v1" in notice
    # tuple-shaped servers are accepted too
    notice2 = doctor.auth_gated_endpoint_notice(
        probe, [("Ollama", "http://localhost:11434/v1", ["m"])],
        configured_url=probe["base_url"])
    assert notice2 and "Ollama" in notice2
    # no healthy alternative -> no notice (the caller keeps failing)
    assert doctor.auth_gated_endpoint_notice(probe, [],
                                             configured_url=probe["base_url"]) == ""
    # the only server IS the configured one -> no notice
    assert doctor.auth_gated_endpoint_notice(
        probe, healthy, configured_url="http://localhost:11434/v1") == ""
    # a healthy (non-auth) probe never produces the notice
    assert doctor.auth_gated_endpoint_notice(
        {"reachable": True, "status": 200}, healthy) == ""
    # non-dict probes never raise
    assert doctor.auth_gated_endpoint_notice(None, healthy) == ""


def test_doctor_scan_classifies_auth_required_server():
    srv = _FakeHTTP(_Auth401Handler)
    try:
        scan = discovery.scan_servers(urls=[srv.url], ports=(),
                                      include_env=False)
        assert srv.url in (scan.get("auth_required") or [])
        statuses = {c.get("root"): c.get("status")
                    for c in scan.get("candidates") or []}
        assert any(s == "auth-required" for s in statuses.values())
        # doctor renders it as a non-fatal info finding
        findings = doctor.check_server_reachability(scan)
        auth_findings = [f for f in findings
                         if "authentication" in str(f.get("message", ""))]
        assert auth_findings
        assert all(f["severity"] == "info" for f in auth_findings)
    finally:
        srv.close()


def _doctor_cfg(monkeypatch, tmp_path: Path) -> Config:
    user_cfg = tmp_path / "config.toml"
    user_cfg.write_text(
        'base_url = "http://localhost:1234/v1"\nmodel = "lm-model"\n'
        'vram_gb = 8\napi_key = "bad-token"\n', encoding="utf-8")
    monkeypatch.setattr(config_pkg, "USER_CONFIG", user_cfg)
    cfg = config_pkg.load(root=tmp_path, require_hardware=False,
                          warn_budgets=False, upgrade_user_config=False)
    return cfg


def test_doctor_config_exit_zero_with_healthy_alternative(monkeypatch,
                                                          tmp_path, capsys):
    cfg = _doctor_cfg(monkeypatch, tmp_path)
    monkeypatch.setattr(doctor, "probe_endpoint", lambda *a, **k: {
        "reachable": True, "status": 401, "auth_required": True,
        "models": [], "reason": "HTTP 401", "elapsed": 0.1,
        "base_url": cfg.base_url})
    monkeypatch.setattr(doctor, "discover_local_servers", lambda **k: [
        {"label": "Lemonade", "base_url": "http://localhost:11434/v1",
         "models": ["lemon/m"]}])
    monkeypatch.setattr(modelcard, "apply", lambda cfg: None)
    monkeypatch.setattr(modelcard, "load", lambda cfg: None)
    from pedacito import deps as deps_mod
    monkeypatch.setattr(deps_mod, "missing_required_runtime_deps",
                        lambda: [])
    args = build_parser().parse_args(["config", "--doctor", str(tmp_path)])
    rc = cmd_tools._cmd_config(args, cfg)
    captured = capsys.readouterr()
    assert rc == 0
    assert "NOTICE" in captured.err
    assert "Lemonade" in captured.err
    assert "http://localhost:11434/v1" in captured.err


def test_doctor_config_still_fails_without_healthy_alternative(monkeypatch,
                                                               tmp_path,
                                                               capsys):
    cfg = _doctor_cfg(monkeypatch, tmp_path)
    monkeypatch.setattr(doctor, "probe_endpoint", lambda *a, **k: {
        "reachable": True, "status": 401, "auth_required": True,
        "models": [], "reason": "HTTP 401", "elapsed": 0.1,
        "base_url": cfg.base_url})
    monkeypatch.setattr(doctor, "discover_local_servers", lambda **k: [])
    monkeypatch.setattr(modelcard, "apply", lambda cfg: None)
    monkeypatch.setattr(modelcard, "load", lambda cfg: None)
    from pedacito import deps as deps_mod
    monkeypatch.setattr(deps_mod, "missing_required_runtime_deps",
                        lambda: [])

    def refuse(self, warn=True):
        raise LLMError("HTTP 401: Unauthorized (bad LM Studio token)")

    monkeypatch.setattr(llm_mod.LLMClient, "check", refuse)
    args = build_parser().parse_args(["config", "--doctor", str(tmp_path)])
    rc = cmd_tools._cmd_config(args, cfg)
    captured = capsys.readouterr()
    assert rc == 1
    assert "FAIL" in captured.err
    assert "NOTICE" not in captured.err


# ===========================================================================
# H. Auto-fit warning suppression + regression guards
# ===========================================================================

def test_auto_fit_suppresses_routine_jargon_keeps_real_warnings(
        tmp_path, monkeypatch, capsys):
    def noisy_auto_fit(cfg, verbose=True):
        if verbose:
            print("[auto-fit] max_gathered_chars: 24,000 -> 1,024 "
                  "(safety minimum)", file=sys.stderr)
            print("[auto-fit] max_tokens_answer: 3,000 -> 2,048 "
                  "(fits context)", file=sys.stderr)
            print("[config warning] context_tokens pinned below the model "
                  "minimum", file=sys.stderr)
            print("[auto-fit] warning: task output may spill; budget "
                  "exceeded", file=sys.stderr)
            print("[auto-fit] probe failed: server busy", file=sys.stderr)
        return []

    monkeypatch.setattr(cli, "load_config", lambda **kw: Config())
    monkeypatch.setattr(cli, "auto_fit", noisy_auto_fit)
    monkeypatch.setattr(modelcard, "load", lambda cfg: None)
    monkeypatch.setattr(modelcard, "auto_micro_calibrate",
                        lambda cfg: None)
    monkeypatch.setattr(modelcard, "apply", lambda cfg: None)
    args = types.SimpleNamespace(
        cmd="ask", root=str(tmp_path), project=None, config=None,
        profile=None, lang=None, safe_mode=False, json=True, jsonl=False,
        rpc=False)
    cli._config(args)
    captured = capsys.readouterr()
    # routine internal budget-reallocation jargon is gone ...
    assert "max_gathered_chars: 24,000 -> 1,024" not in captured.err
    assert "max_tokens_answer: 3,000 -> 2,048" not in captured.err
    # ... while genuine warnings and failures stay visible
    assert "[config warning] context_tokens pinned below the model minimum" \
        in captured.err
    assert "warning: task output may spill" in captured.err
    assert "probe failed: server busy" in captured.err


def test_auto_fit_quiet_on_non_model_commands(tmp_path, monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(cli, "load_config", lambda **kw: Config())
    monkeypatch.setattr(cli, "auto_fit",
                        lambda cfg, verbose=True: calls.append(verbose) or [])
    monkeypatch.setattr(modelcard, "apply", lambda cfg: None)
    args = types.SimpleNamespace(
        cmd="diagnose", root=str(tmp_path), project=None, config=None,
        profile=None, lang=None, safe_mode=False, json=True, jsonl=False,
        rpc=False)
    cli._config(args)
    assert calls == [False]


# ===========================================================================
# I. Regression guard: the P1 tag-collision defect reported by Slice 1C
# (family-key match falsely claiming "Already installed locally" for a
# different ollama tag). Fixed via _strict_model_id/_same_model_id in
# setup_wizard.py; kept as a permanent guard.
# ===========================================================================

def test_explicit_model_tag_must_not_claim_another_tag_as_installed():
    res = setup_wizard.recommend_configuration(
        _hw(vram=8.0), model="qwen2.5-coder:3b",
        installed_models=[{"id": "qwen2.5-coder:32b", "runtime": "ollama",
                           "size_bytes": 20_000_000_000}])
    rec = res["recommended"]
    assert rec.get("model_id") == "qwen2.5-coder:3b"
    # the requested :3b tag is NOT installed (only :32b is): the report must
    # never claim "Already installed locally" for it
    assert not rec.get("installed_locally"), \
        "unrequested tag falsely claimed installed"
    assert rec.get("requires_download") is not False
    # mirror image: with both tags installed, the exact tag wins and never
    # inherits the other tag's size
    res_both = setup_wizard.recommend_configuration(
        _hw(vram=8.0), model="qwen2.5-coder:3b",
        installed_models=[
            {"id": "qwen2.5-coder:32b", "runtime": "ollama",
             "size_bytes": 20_000_000_000},
            {"id": "qwen2.5-coder:3b", "runtime": "ollama",
             "size_bytes": 2_000_000_000}])
    rec_both = res_both["recommended"]
    assert rec_both.get("installed_model", {}).get("id") == "qwen2.5-coder:3b"
    assert rec_both.get("model_disk_mb") == 1907
