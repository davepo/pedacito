"""WP-8304: the `desktop` optional extra in `pedacito.deps`.

`pedacito[desktop]` pulls in PySide6 for the native desktop shell. These tests
pin the extra's wiring in `deps.py` and `pyproject.toml`, and that the extra
reports its state without importing `PySide6` at module load. Offline: no
network and no real pip/pipx ever runs.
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
    assert "desktop" in deps.EXTRAS
    assert "desktop-qt" not in deps.EXTRAS
    assert "desktop-gtk" not in deps.EXTRAS
    assert deps._EXTRA_SPECS["desktop"] == ("PySide6>=6.7",)
    assert deps._EXTRA_MODULES["desktop"] == (
        "PySide6", "PySide6.QtWebEngineWidgets")
    assert deps._EXTRA_VERSION_DIST["desktop"] == "PySide6"


def test_desktop_extra_in_pyproject():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    optional = data["project"]["optional-dependencies"]
    assert "desktop" in optional
    assert optional["desktop"] == ["PySide6>=6.7"]
    assert "desktop-qt" not in optional
    assert "desktop-gtk" not in optional


def test_desktop_status_shape(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    status = deps.extra_status("desktop")
    assert status.name == "desktop"
    assert status.packages == ("PySide6>=6.7",)
    assert status.install_argv[:3] == (sys.executable, "-m", "pip")
    assert "PySide6>=6.7" in status.install_argv


def test_desktop_status_uses_importlib_find_spec():
    # Reporting the desktop extra must never import PySide6 eagerly.
    assert "PySide6" not in sys.modules
    deps.extra_status("desktop")
    assert "PySide6" not in sys.modules


def test_all_extras_status_includes_desktop():
    names = tuple(s.name for s in deps.all_extras_status())
    assert "desktop" in names
    assert "desktop-qt" not in names
    assert "desktop-gtk" not in names
    assert names == deps.EXTRAS


def test_install_desktop_refuses_without_confirmation():
    result = deps.install_extra("desktop")
    assert result["ok"] is False and result["refused"] is True


def test_install_desktop_dry_run_runs_nothing(monkeypatch):
    def no_proc(*a, **k):
        raise AssertionError("subprocess spawned on a dry run")

    monkeypatch.setattr(deps.update_mod, "run_upgrade", no_proc)
    result = deps.install_extra("desktop", dry_run=True)
    assert result["ok"] is True and result["dry_run"] is True
    assert result["argv"][-1] == "PySide6>=6.7"


def test_unknown_backend_extra_is_gone():
    from pedacito import deps as deps_mod

    assert "desktop-qt" not in deps_mod._EXTRA_SPECS
    assert "desktop-gtk" not in deps_mod._EXTRA_MODULES


def test_status_to_dict_is_json_safe(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    data = deps.status_to_dict(deps.extra_status("desktop"))
    json.dumps(data)
    assert data["name"] == "desktop"
