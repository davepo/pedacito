"""WP-91002 Part A, Slice 7B smoke tests: GUI extensions manager, TUI
/extensions, the status-panel starter extension and the new locale keys.

Focused and fully offline: no frontend build, no network, no model calls.
Invariant 7 (zero default-screen clutter) is asserted at the source level:
the default coding screen (index.html + app.js + workspace views) never
references extensions; the manager only renders inside the advanced Settings
surface.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# ruff: noqa: E402

STATIC = ROOT / "pedacito" / "gui" / "static"
STARTER = ROOT / "pedacito" / "starter_extensions" / "status-panel"

ALL_KEYS = [
    # GUI (Settings -> Extensions manager)
    "settings.tab.extensions",
    "settings.extensions.title",
    "settings.extensions.hint",
    "settings.extensions.loading",
    "settings.extensions.retry",
    "settings.extensions.unavailable",
    "settings.extensions.server_no_answer",
    "settings.extensions.done",
    "settings.extensions.failed",
    "settings.extensions.install",
    "settings.extensions.install_placeholder",
    "settings.extensions.install_title",
    "settings.extensions.install_need_source",
    "settings.extensions.trust",
    "settings.extensions.trust_title",
    "settings.extensions.enable",
    "settings.extensions.disable",
    "settings.extensions.rollback",
    "settings.extensions.rollback_title",
    "settings.extensions.remove",
    "settings.extensions.remove_confirm",
    "settings.extensions.status_enabled",
    "settings.extensions.status_disabled",
    "settings.extensions.none_installed",
    "settings.extensions.count",
    "settings.extensions.test",
    "settings.extensions.test_title",
    "settings.extensions.test_placeholder",
    # TUI (/extensions)
    "tui.extensions.title",
    "tui.extensions.none",
    "tui.extensions.row",
    "tui.extensions.state_enabled",
    "tui.extensions.state_disabled",
    "tui.extensions.install_need_source",
    "tui.extensions.name_required",
    "tui.extensions.test_need_path",
    "tui.extensions.unknown_sub",
    "tui.extensions.failed",
    "tui.extensions.unavailable",
    "tui.extensions.installed",
    "tui.extensions.enabled",
    "tui.extensions.disabled",
    "tui.extensions.rolled_back",
    "tui.extensions.removed",
    "tui.extensions.test_ok",
    "tui.extensions.test_failed",
]


# --- Invariant 7: the default fresh-install coding screen stays clean --------

def test_default_screen_html_has_no_extensions_ui():
    html = (STATIC / "index.html").read_text(encoding="utf-8").lower()
    assert "extension" not in html


def test_default_screen_shell_never_references_extensions():
    app_js = (STATIC / "app.js").read_text(encoding="utf-8").lower()
    assert "extension" not in app_js
    workspace = (STATIC / "views" / "workspace.js").read_text(
        encoding="utf-8").lower()
    assert "extension" not in workspace


def test_extensions_view_is_wired_only_inside_settings():
    """The manager lives in Settings (advanced) and the PWA precache; no other
    default-screen surface imports it."""
    hits = []
    for path in STATIC.glob("*.js"):
        if "settings_extensions" in path.read_text(encoding="utf-8"):
            hits.append(path.name)
    assert "settings.js" in hits
    assert "sw.js" in hits
    assert hits == ["settings.js", "sw.js"]
    settings = (STATIC / "settings.js").read_text(encoding="utf-8")
    assert "extensionsTab" in settings
    # Advanced-only: the extensions tab is gated behind Show Advanced.
    assert "extensions: 1" in settings


def test_extensions_view_module_is_registered_for_offline_shell():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert "/views/settings_extensions.js" in sw
    assert "/static/views/settings_extensions.js" in sw


# --- GUI Settings manager module --------------------------------------------

def test_settings_extensions_view_exposes_lifecycle_actions():
    view = (STATIC / "views" / "settings_extensions.js").read_text(
        encoding="utf-8")
    assert "/api/extensions" in view
    assert "/api/extensions/test" in view
    for action in ("install", "enable", "disable", "rollback", "remove"):
        assert f"'{action}'" in view, action
    for needle in ("extensionsTab", "resetExtensions", "loadExtensions"):
        assert needle in view, needle


# --- Backend route contract --------------------------------------------------

def test_extension_routes_are_registered():
    from pedacito.gui.routes import ROUTE_DEFS
    routes = {(m, p) for m, p, _fn in ROUTE_DEFS}
    assert ("GET", "/api/extensions") in routes
    for path in ("/api/extensions/install", "/api/extensions/enable",
                 "/api/extensions/disable", "/api/extensions/rollback",
                 "/api/extensions/remove", "/api/extensions/test"):
        assert ("POST", path) in routes, path


def test_routes_degrade_cleanly_without_the_extensions_module(monkeypatch):
    """A missing/broken `pedacito.extensions` must yield a clean
    unavailable payload, never an exception (GUI keeps starting)."""
    import pedacito
    import pedacito.gui.routes.extensions as ext_routes

    # Both import caches matter: a stale package attribute wins over
    # sys.modules for `from .. import extensions`, so hide both.
    monkeypatch.setitem(sys.modules, "pedacito.extensions", None)
    monkeypatch.delattr(pedacito, "extensions", raising=False)
    mod, err = ext_routes._extensions_module()
    assert mod is None and err.strip()
    payload = ext_routes._extensions_payload()
    assert payload["ok"] is False
    assert payload["available"] is False
    assert payload["extensions"] == []
    assert payload["detail"].strip()
    status, body = ext_routes._extensions_get(None, None)
    assert status == 200 and body["ok"] is False


def test_post_endpoints_require_a_target(monkeypatch):
    import pedacito.gui.routes.extensions as ext_routes

    status, body = ext_routes._extensions_enable(None, {"scope": "user"})
    assert status == 400 and not body["ok"]
    status, body = ext_routes._extensions_install(None, {"source": ""})
    assert status == 400 and not body["ok"]


# --- TUI /extensions ---------------------------------------------------------

def test_tui_registers_the_extensions_command():
    from pedacito.tui import commands as tui_commands
    from pedacito.tui.common import _SLASH_COMMANDS, _TAB_PREFIX

    assert "/extensions" in _SLASH_COMMANDS
    assert _TAB_PREFIX.get("/ext") == "/extensions "
    assert hasattr(tui_commands.CommandsMixin, "_extensions_command")


def test_tui_help_lists_the_extensions_command():
    from pedacito.tui.commands import HELP_TEXT, HELP_TEXT_ES
    assert "/extensions" in HELP_TEXT
    start = HELP_TEXT.index("/extensions [list]")
    block = HELP_TEXT[start:HELP_TEXT.index("/autopsy", start)]
    for sub in ("install", "enable", "rollback", "remove", "test"):
        assert sub in block, sub
    assert "/extensions" in HELP_TEXT_ES


def test_tui_busy_gate_covers_mutating_extensions_subcommands():
    """install/remove mutate files, so they must wait for an idle session."""
    source = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    assert 'cmd == "extensions" and sub in ("install", "remove")' in source


# --- Starter status/panel extension ------------------------------------------

def test_status_panel_manifest_loads_and_declares_versioned_contract():
    from pedacito.pkg_manifest import load_manifest

    manifest = load_manifest(STARTER)
    assert manifest.schema_version == 1
    assert manifest.name == "status-panel"
    assert manifest.version == "0.1.0"
    assert manifest.kind == "extension"
    assert manifest.entry_points.get("main") == "main.py"
    assert manifest.min_pedacito_version == "0.4.0"
    raw = tomllib.loads(
        (STARTER / "pedacito-package.toml").read_text(encoding="utf-8"))
    assert raw["runtime"] == "python"
    assert raw["api_version"] == 1
    assert raw["source"] == "bundled:status-panel"
    assert raw["permissions"] == []
    assert raw["service_dependencies"] == []


def _load_starter_main():
    old_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(
            "status_panel_starter_main", STARTER / "main.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        # Never leave __pycache__ behind in the bundled package source tree.
        sys.dont_write_bytecode = old_dont_write


class _PanelCtx:
    def __init__(self):
        self.panels = []

    def register_panel(self, name, provider, **_kwargs):
        self.panels.append((name, provider))


class _ListenerCtx:
    def __init__(self):
        self.listeners = []

    def register_listener(self, name, provider):
        self.listeners.append((name, provider))


class _BareCtx:
    pass


@pytest.mark.parametrize("ctx_factory,attr", [
    (_PanelCtx, "panels"), (_ListenerCtx, "listeners"), (_BareCtx, None),
])
def test_status_panel_register_uses_scoped_context_api(ctx_factory, attr):
    mod = _load_starter_main()
    ctx = ctx_factory()
    result = mod.register(ctx)
    assert result["name"] == "status-panel"
    if attr is None:
        assert result["ok"] is False and result["detail"]
        return
    registered = getattr(ctx, attr)
    assert len(registered) == 1
    name, provider = registered[0]
    assert name == "status-panel"
    assert result["ok"] is True
    snap = provider.snapshot()
    assert snap["ok"] is True
    assert snap["lines"] == list(mod.STATUS_LINES)
    # Deterministic: a second snapshot is byte-identical.
    assert provider.snapshot() == snap


# --- Real lifecycle against pedacito.extensions (offline, temp root) ---------

def test_status_panel_installs_loads_and_unwinds_cleanly(tmp_path):
    """The bundled starter installs, loads through the real ExtensionContext,
    unwinds deterministically (0 residual) and removes cleanly."""
    from pedacito import extensions as ext_mod

    mgr = ext_mod.ExtensionManager(tmp_path, scope="user")
    info = mgr.install(str(STARTER))
    assert info["name"] == "status-panel"
    assert info["enabled"] is False and info["status"] == "disabled"
    enabled = mgr.enable("status-panel")
    assert enabled["enabled"] is True
    assert enabled["status"] in ("mounted", "enabled")
    ctx = mgr.load("status-panel")
    provider = ctx.panels["status-panel"]
    assert provider.snapshot()["ok"] is True
    assert mgr.unload("status-panel") == ["status-panel"]
    assert ctx.active_count == 0
    assert mgr.disable("status-panel")["status"] == "disabled"
    assert mgr.remove("status-panel") is True
    assert mgr.list_installed() == []


def test_gui_extension_routes_drive_the_real_manager(tmp_path, monkeypatch):
    from pedacito.gui import core as gui_core
    from pedacito.gui.routes import extensions as ext_routes

    user_state = tmp_path / "user_state"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr("pedacito.instance_paths.user_state_dir",
                        lambda: user_state)
    monkeypatch.setattr(gui_core.STATE, "root", project, raising=False)
    status, body = ext_routes._extensions_get(None, None)
    assert status == 200 and body["ok"] is True and body["extensions"] == []
    status, body = ext_routes._extensions_install(
        None, {"source": str(STARTER), "trust": True})
    assert status == 200 and body["ok"] is True
    names = [row["name"] for row in body["extensions"]]
    assert names == ["status-panel"]
    # User scope lands in the user state dir, never in the open project root.
    assert (user_state / "extensions" / "status-panel").is_dir()
    assert not (project / "extensions").exists()
    assert not (project / "extensions.lock.json").exists()
    # Project scope resolves to <project>/.pedacito/extensions.
    status, body = ext_routes._extensions_install(
        None, {"source": str(STARTER), "scope": "project"})
    assert status == 200 and body["ok"] is True
    assert (project / ".pedacito" / "extensions" / "status-panel").is_dir()
    status, body = ext_routes._extensions_disable(
        None, {"name": "status-panel", "scope": "project"})
    assert status == 200 and body["ok"] is True
    status, body = ext_routes._extensions_remove(
        None, {"name": "status-panel", "scope": "project"})
    assert status == 200 and body["ok"] is True
    status, body = ext_routes._extensions_disable(None, {"name": "status-panel"})
    assert status == 200 and body["ok"] is True
    status, body = ext_routes._extensions_remove(None, {"name": "status-panel"})
    assert status == 200 and body["ok"] is True
    assert body["extensions"] == []


class _FakeTui:
    """Just enough TUI surface for _extensions_command."""

    def __init__(self, root):
        self.root = root
        self.cfg = None
        self.lang = "en"
        self.lines: list[tuple[str | None, str]] = []

    def _tt(self, key, default, **kwargs):
        from pedacito import i18n
        text = i18n.t(key, lang=self.lang, **kwargs)
        if text == key:
            return default.format(**kwargs) if kwargs else default
        return text

    def _append(self, text, kind=None):
        self.lines.append((kind, text))


def test_tui_extensions_command_installs_lists_and_removes(
        tmp_path, monkeypatch):
    from pedacito.tui import commands as tui_commands

    user_state = tmp_path / "user_state"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr("pedacito.instance_paths.user_state_dir",
                        lambda: user_state)
    fake = _FakeTui(project)
    tui_commands.CommandsMixin._extensions_command(
        fake, f"install {STARTER} --trust")
    kinds = [kind for kind, _text in fake.lines]
    assert "error" not in kinds
    fake.lines.clear()
    tui_commands.CommandsMixin._extensions_command(
        fake, "enable status-panel")
    fake.lines.clear()
    tui_commands.CommandsMixin._extensions_command(fake, "list")
    joined = "\n".join(text for _kind, text in fake.lines)
    assert "status-panel" in joined
    assert "enabled" in joined or "mounted" in joined
    fake.lines.clear()
    tui_commands.CommandsMixin._extensions_command(
        fake, "remove status-panel")
    assert not any(kind == "error" for kind, _text in fake.lines)
    from pedacito import extensions as ext_mod
    mgr = ext_mod.ExtensionManager(None, scope="user")
    assert mgr.list_installed() == []
    # User-scope TUI installs never land in the open project root.
    assert not (project / "extensions").exists()
    assert not (project / "extensions.lock.json").exists()


# --- Locale keys (EN + ES + 5 community locales) ------------------------------

def test_extension_locale_keys_exist_in_all_seven_catalogs():
    for code in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
        catalog = json.loads(
            (ROOT / "pedacito" / "locales" / f"{code}.json")
            .read_text(encoding="utf-8"))
        for key in ALL_KEYS:
            assert key in catalog, f"{code}: missing {key}"
            assert isinstance(catalog[key], str) and catalog[key].strip(), \
                f"{code}: empty {key}"


def test_extension_locale_catalogs_stay_valid_json():
    for path in (ROOT / "pedacito" / "locales").glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict) and len(data) > 100
