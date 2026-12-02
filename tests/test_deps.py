"""WP-5204: the `desktop` optional extra in `pedacito.deps`.

`pedacito[desktop]` pulls in pywebview for the native desktop shell. These
tests pin the extra's wiring in `deps.py` and `pyproject.toml`, and that the
extra reports its state without importing `webview` at module load. Offline:
no network and no real pip/pipx ever runs.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import deps  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def test_desktop_extra_is_registered():
    expected_spec = (
        ("pywebview[qt]>=5.0",)
        if sys.platform.startswith("linux")
        else ("pywebview>=5.0",)
    )
    assert "desktop" in deps.EXTRAS
    assert "desktop-qt" in deps.EXTRAS
    assert "desktop-gtk" in deps.EXTRAS
    assert deps._EXTRA_SPECS["desktop"] == expected_spec
    assert deps._EXTRA_SPECS["desktop-qt"] == ("pywebview[qt]>=5.0",)
    assert deps._EXTRA_SPECS["desktop-gtk"] == ("pywebview[gtk]>=5.0",)
    assert deps._EXTRA_MODULES["desktop"] == ("webview",)
    assert "webview" in deps._EXTRA_MODULES["desktop-qt"]
    assert deps._EXTRA_MODULES["desktop-gtk"] == ("webview", "gi")
    assert deps._EXTRA_VERSION_DIST["desktop"] == "pywebview"
    assert deps._EXTRA_VERSION_DIST["desktop-qt"] == "pywebview"
    assert deps._EXTRA_VERSION_DIST["desktop-gtk"] == "pywebview"


def test_desktop_extra_in_pyproject():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    optional = data["project"]["optional-dependencies"]
    assert "desktop" in optional
    assert optional["desktop"] == [
        "pywebview>=5.0",
        "pywebview[qt]>=5.0; sys_platform == 'linux'",
    ]
    assert optional["desktop-qt"] == ["pywebview[qt]>=5.0"]
    assert optional["desktop-gtk"] == ["pywebview[gtk]>=5.0"]


def test_desktop_status_shape(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    expected = (
        ("pywebview[qt]>=5.0",)
        if sys.platform.startswith("linux")
        else ("pywebview>=5.0",)
    )
    status = deps.extra_status("desktop")
    assert status.name == "desktop"
    assert status.packages == expected
    assert status.install_argv[:3] == (sys.executable, "-m", "pip")
    assert expected[0] in status.install_argv


def test_desktop_status_linux_uses_qt_backend_extra(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    monkeypatch.setattr(deps.sys, "platform", "linux")
    status = deps.extra_status("desktop")
    assert status.packages == ("pywebview[qt]>=5.0",)
    assert "pywebview[qt]>=5.0" in status.install_argv


def test_desktop_backend_extras_status(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    qt_status = deps.extra_status("desktop-qt")
    gtk_status = deps.extra_status("desktop-gtk")
    assert qt_status.packages == ("pywebview[qt]>=5.0",)
    assert gtk_status.packages == ("pywebview[gtk]>=5.0",)
    assert "pywebview[qt]>=5.0" in qt_status.install_argv
    assert "pywebview[gtk]>=5.0" in gtk_status.install_argv


def test_desktop_status_uses_importlib_find_spec():
    # Reporting the desktop extra must never import webview eagerly.
    assert "webview" not in sys.modules
    deps.extra_status("desktop")
    deps.extra_status("desktop-qt")
    deps.extra_status("desktop-gtk")
    assert "webview" not in sys.modules


def test_all_extras_status_includes_desktop():
    names = tuple(s.name for s in deps.all_extras_status())
    assert "desktop" in names
    assert "desktop-qt" in names
    assert "desktop-gtk" in names
    assert names == deps.EXTRAS


def test_install_desktop_refuses_without_confirmation():
    result = deps.install_extra("desktop")
    assert result["ok"] is False and result["refused"] is True


def test_install_desktop_dry_run_runs_nothing(monkeypatch):
    def no_proc(*a, **k):
        raise AssertionError("subprocess spawned on a dry run")

    monkeypatch.setattr(deps.update_mod, "run_upgrade", no_proc)
    expected = (
        "pywebview[qt]>=5.0"
        if sys.platform.startswith("linux")
        else "pywebview>=5.0"
    )
    result = deps.install_extra("desktop", dry_run=True)
    assert result["ok"] is True and result["dry_run"] is True
    assert result["argv"][-1] == expected


def test_status_to_dict_is_json_safe(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    data = deps.status_to_dict(deps.extra_status("desktop"))
    json.dumps(data)
    assert data["name"] == "desktop"
