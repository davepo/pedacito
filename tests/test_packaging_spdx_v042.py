"""Packaging metadata contracts for the SPDX migration."""

import json
from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]


def _project_metadata():
    with (ROOT / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)


def test_project_uses_spdx_license_and_license_file():
    project = _project_metadata()["project"]

    assert project["license"] == "AGPL-3.0-only"
    assert {"LICENSE", "THIRD_PARTY_NOTICES"} <= set(project["license-files"])
    assert not any(c.startswith("License ::") for c in project["classifiers"])
    for manifest in ("extensions/acp-registry/pedacito.json",
                     "extensions/vscode/package.json", "sdks/js/package.json"):
        data = json.loads((ROOT / manifest).read_text(encoding="utf-8"))
        assert data["license"] == project["license"]


def test_runtime_assets_are_declared_as_package_data():
    package_data = _project_metadata()["tool"]["setuptools"]["package-data"]

    assert "starter_packs/**/*" in package_data["pedacito"]
    assert "locales/*.json" in package_data["pedacito"]
    assert "static/*" in package_data["pedacito.gui"]
