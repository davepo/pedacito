"""WP-4203A: optional extras provisioner, default_projects_dir, and stale-only
recalibration.

Covers `pedacito.deps` (live status + confirmation-gated installs, always
shell=False), `Config.default_projects_dir` wiring in the CLI/TUI/GUI, and the
GUI's stale-only recalibration filter. Everything here is offline: no network
and no real pip/pipx ever runs.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, config as config_mod, deps, how_index, modelcard
from pedacito.config import Config
from pedacito.gui import jobs

# Shared GUI fixtures (a live loopback server with an isolated config dir).
from test_gui import gui, project, fake_port  # noqa: F401


# ---------------------------------------------------------------- deps module --

def test_extras_match_pyproject_specs():
    assert deps.EXTRAS == (
        "vision",
        "browser",
        "keyring",
        "voice",
        "desktop",
        "router",
        "full",
    )
    assert deps._EXTRA_SPECS["vision"] == ("Pillow>=10",)
    assert deps._EXTRA_SPECS["browser"] == ("playwright>=1.40",)
    assert deps._EXTRA_SPECS["keyring"] == ("keyring>=25",)
    assert deps._EXTRA_SPECS["voice"] == ("faster-whisper>=1.0",)
    assert deps._EXTRA_SPECS["desktop"] == ("PySide6>=6.7",)
    assert deps._EXTRA_SPECS["router"] == ("model2vec>=0.3", "numpy>=1.24")
    assert deps._EXTRA_MODULES["desktop"] == (
        "PySide6", "PySide6.QtWebEngineWidgets")
    assert deps._EXTRA_MODULES["router"] == ("model2vec", "numpy")
    assert deps._EXTRA_VERSION_DIST["desktop"] == "PySide6"
    assert deps._EXTRA_VERSION_DIST["router"] == "model2vec"
    assert deps._EXTRA_SPECS["full"] == (
        "Pillow>=10",
        "playwright>=1.40",
        "keyring>=25",
        "faster-whisper>=1.0",
        "model2vec>=0.3",
        "numpy>=1.24",
        "PySide6>=6.7",
    )
    assert deps._EXTRA_MODULES["full"] == (
        "PIL",
        "playwright",
        "keyring",
        "faster_whisper",
        "model2vec",
        "numpy",
        "PySide6",
        "PySide6.QtWebEngineWidgets",
    )


def test_full_extra_matches_pyproject_and_covers_all_six_extras():
    import tomllib

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    optional = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
        "optional-dependencies"
    ]
    user_extras = ("vision", "browser", "keyring", "voice", "router", "desktop")
    for name in (*user_extras, "full"):
        assert tuple(optional[name]) == deps._EXTRA_SPECS[name]
    expected_specs = tuple(
        spec for name in user_extras for spec in deps._EXTRA_SPECS[name]
    )
    expected_modules = tuple(
        mod for name in user_extras for mod in deps._EXTRA_MODULES[name]
    )
    assert deps._EXTRA_SPECS["full"] == expected_specs
    assert deps._EXTRA_MODULES["full"] == expected_modules


def test_extra_status_shape_and_shell_free(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    status = deps.extra_status("vision")
    assert isinstance(status, deps.ExtraStatus)
    assert status.name == "vision"
    assert status.packages == ("Pillow>=10",)
    assert status.install_method == "pip"
    assert isinstance(status.install_argv, tuple)
    assert status.install_argv[:3] == (sys.executable, "-m", "pip")
    # Never a shell string: no metacharacters anywhere in the argv.
    assert all(isinstance(a, str) and "&&" not in a and "|" not in a
               for a in status.install_argv)


def test_extra_status_pipx_inject_argv(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "pipx")
    monkeypatch.setattr(deps.shutil, "which",
                        lambda name: "/usr/local/bin/pipx" if name == "pipx"
                        else None)
    status = deps.extra_status("browser")
    assert status.install_method == "pipx"
    assert status.install_argv == (
        "/usr/local/bin/pipx", "inject", "pedacito", "playwright>=1.40")


def test_extra_status_unknown_raises():
    with pytest.raises(ValueError):
        deps.extra_status("nope")


def test_all_extras_status_returns_four():
    statuses = deps.all_extras_status()
    assert tuple(s.name for s in statuses) == deps.EXTRAS


def test_install_extra_refuses_without_confirmation():
    result = deps.install_extra("vision")
    assert result["ok"] is False and result["refused"] is True
    assert "confirmation" in result["detail"]


def test_install_extra_dry_run_runs_nothing(monkeypatch):
    def no_proc(*a, **k):
        raise AssertionError("subprocess spawned on a dry run")

    monkeypatch.setattr(deps.update_mod, "run_upgrade", no_proc)
    result = deps.install_extra("keyring", dry_run=True)
    assert result["ok"] is True and result["dry_run"] is True
    assert result["argv"][:3] == [sys.executable, "-m", "pip"]


def test_install_extra_confirmed_streams_output(monkeypatch):
    calls = []

    def fake_run(argv, on_line=None, timeout=None):
        calls.append((argv, timeout))
        on_line("Collecting Pillow")
        on_line("Successfully installed Pillow")
        return 0

    monkeypatch.setattr(deps.update_mod, "run_upgrade", fake_run)
    result = deps.install_extra("vision", confirm=True)
    assert result["ok"] is True and result["returncode"] == 0
    assert "Successfully installed Pillow" in result["output"]
    assert calls and isinstance(calls[0][0], list)


def test_install_extra_unknown_name_is_not_refused():
    result = deps.install_extra("nope", confirm=True)
    assert result["ok"] is False and result["refused"] is False
    assert "unknown extra" in result["detail"]


def test_status_to_dict_is_json_safe():
    status = deps.extra_status("vision")
    data = deps.status_to_dict(status)
    json.dumps(data)  # must not raise
    assert isinstance(data["packages"], list)
    assert isinstance(data["install_argv"], list)


# ------------------------------------------------------- default_projects_dir --

def test_default_projects_dir_defaults_empty():
    assert Config().default_projects_dir == ""


def test_default_projects_dir_is_a_known_config_field():
    assert "default_projects_dir" in config_mod._FIELDS


def test_new_project_path_honours_default_dir(tmp_path):
    cfg = Config()
    cfg.default_projects_dir = str(tmp_path)
    out = cli._new_project_path("my-app", cfg)
    assert out == (tmp_path / "my-app").resolve()


def test_new_project_path_ignores_default_for_explicit_paths(tmp_path):
    cfg = Config()
    cfg.default_projects_dir = str(tmp_path)
    sub = tmp_path / "sub"
    out = cli._new_project_path(str(sub), cfg)   # has a separator: keep as-is
    assert out == sub.resolve()


def test_new_project_path_expands_tilde(monkeypatch, tmp_path):
    import os
    monkeypatch.setattr(os.path, "expanduser",
                        lambda p: str(tmp_path) + p[1:] if p.startswith("~") else p)
    cfg = Config()
    cfg.default_projects_dir = "~/projects"
    out = cli._new_project_path("my-app", cfg)
    assert out == (tmp_path / "projects" / "my-app").resolve()


# ------------------------------------------------------------------ CLI deps --

def test_cli_parser_accepts_deps():
    args = cli.build_parser().parse_args(["deps"])
    assert args.cmd == "deps" and args.action == "status"
    args = cli.build_parser().parse_args(["deps", "install", "vision", "--yes"])
    assert args.action == "install" and args.extra == "vision" and args.yes
    args = cli.build_parser().parse_args(["deps", "status", "--json"])
    assert args.action == "status" and args.json is True


def test_cli_deps_status_json(monkeypatch, capsys):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    assert cli._main(["deps", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [e["name"] for e in payload] == list(deps.EXTRAS)


def test_cli_deps_install_unknown_extra_exits_2(capsys):
    assert cli._main(["deps", "install", "nope"]) == 2
    assert "unknown extra" in capsys.readouterr().err


def test_cli_deps_install_refuses_without_yes(capsys):
    assert cli._main(["deps", "install", "vision"]) == 1
    assert "Refusing to install" in capsys.readouterr().out


def test_cli_deps_install_dry_run_prints_command(monkeypatch, capsys):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    assert cli._main(["deps", "install", "browser", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Dry run" in out and "playwright>=1.40" in out


def test_cli_deps_install_json_is_valid_and_refused_exits_1(capsys):
    assert cli._main(["deps", "install", "vision", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] is True and payload["ok"] is False


# ----------------------------------------------------- stale-only recalibration --

def test_todo_profiles_stale_only_includes_missing_and_stale(monkeypatch):
    import pedacito.config as cfg_mod
    import pedacito.modelcard as mc

    seen = []

    def fake_cfg_load(root=None, profile=None, **kw):
        seen.append(profile)
        return SimpleNamespace(name=profile)

    def fake_profile_calibration(cfg):
        # 'a' fresh, 'b' stale, 'c' missing, 'd' fresh
        return {"a": {"calibrated": True, "calibrated_stale": False},
                "b": {"calibrated": True, "calibrated_stale": True},
                "c": {"calibrated": False, "calibrated_stale": False},
                "d": {"calibrated": True, "calibrated_stale": False}}[
            cfg.name]

    monkeypatch.setattr(cfg_mod, "load", fake_cfg_load)
    monkeypatch.setattr(mc, "profile_calibration", fake_profile_calibration)
    todo = jobs._todo_profiles(["a", "b", "c", "d"], None,
                               recalibrate=False, stale_only=True)
    assert [n for n, _ in todo] == ["b", "c"]


def test_todo_profiles_default_skips_fresh_cards(monkeypatch):
    import pedacito.config as cfg_mod
    import pedacito.modelcard as mc

    def fake_cfg_load(root=None, profile=None, **kw):
        return SimpleNamespace(name=profile)

    def fake_load(cfg):
        # 'a' has a fresh card, 'b' has none.
        return {"a": {"version": 1}} if cfg.name == "a" else None

    monkeypatch.setattr(cfg_mod, "load", fake_cfg_load)
    monkeypatch.setattr(mc, "load", fake_load)
    todo = jobs._todo_profiles(["a", "b"], None,
                               recalibrate=False, stale_only=False)
    assert [n for n, _ in todo] == ["b"]


# ----------------------------------------------------------- model card chips --

def test_card_meta_exposes_speed_and_edit_format():
    import time as _time
    from pedacito.modelcard import CARD_VERSION
    card = {"key": "http://x|m", "version": CARD_VERSION, "ts": _time.time(),
            "model": "m", "url": "http://127.0.0.1:1234/v1",
            "measured": {"overall": 0.9, "tok_per_s": 44.2,
                         "edit_format": 0.85},
            "choices": {"temperature": 0.2}}
    meta = modelcard.card_meta(card)
    assert meta["calibrated"] is True
    assert meta["tok_per_s"] == 44.2
    assert meta["edit_format"] == 0.85
    assert modelcard.card_meta(None)["tok_per_s"] == 0.0
    assert modelcard.card_meta(None)["edit_format"] == 0.0


# ------------------------------------------------------------- how index sync --

def test_how_index_has_deps_card_and_default_projects_dir():
    cards = {c["name"]: c for c in how_index.CLI_COMMANDS}
    assert "deps" in cards
    assert "--yes" in {f["flag"] for f in cards["deps"]["flags"]}
    assert "default_projects_dir" in {
        s["key"] for s in how_index.settings_dictionary()}


# ------------------------------------------------------------ GUI endpoints --

def test_gui_deps_status(gui):  # noqa: F811
    status, j = gui.get("/api/deps")
    assert status == 200 and j["ok"] is True
    assert [e["name"] for e in j["extras"]] == list(deps.EXTRAS)


def test_gui_deps_install_dry_run(gui):  # noqa: F811
    status, j = gui.post("/api/deps/install", {"name": "vision", "dry_run": True})
    assert status == 200 and j["ok"] is True and j["dry_run"] is True
    assert j["argv"][:3] == [sys.executable, "-m", "pip"]


def test_gui_deps_install_refuses_without_confirm(gui):  # noqa: F811
    status, j = gui.post("/api/deps/install", {"name": "vision"})
    assert status == 200 and j["ok"] is False and j["refused"] is True


def test_gui_deps_install_unknown_extra_is_400(gui):  # noqa: F811
    status, j = gui.post("/api/deps/install", {"name": "nope", "confirm": True})
    assert status == 400 and j["ok"] is False


def test_gui_fs_default_root_honours_default_projects_dir(gui, monkeypatch):  # noqa: F811
    from pedacito.gui import core
    with core.STATE.lock:
        core.STATE.cfg = Config()
        core.STATE.cfg.default_projects_dir = str(gui.tmp)
        core.STATE.root = None
    status, j = gui.get("/api/fs")
    assert status == 200
    assert Path(j["path"]).resolve() == gui.tmp.resolve()
