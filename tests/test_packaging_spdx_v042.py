"""Packaging metadata contracts for the SPDX migration."""

from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]


def _project_metadata():
    with (ROOT / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)


def test_project_uses_spdx_license_and_license_file():
    project = _project_metadata()["project"]

    assert project["license"] == "MIT"
    assert "LICENSE" in project["license-files"]
    assert "License :: OSI Approved :: MIT License" not in project["classifiers"]


def test_runtime_assets_are_declared_as_package_data():
    package_data = _project_metadata()["tool"]["setuptools"]["package-data"]

    assert "starter_packs/**/*" in package_data["pedacito"]
    assert "locales/*.json" in package_data["pedacito"]
    assert "static/*" in package_data["pedacito.gui"]
