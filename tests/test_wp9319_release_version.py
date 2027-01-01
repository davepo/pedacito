"""WP-9319: focused release-version and release-metadata guards.

Complements the generic drift guards (test_release_hygiene.py,
test_doc_sync.py) with the canonical v0.9.10 candidate expectations:

* the two-file version contract agrees on the release version;
* CHANGELOG.md carries the dated v0.9.10 prerelease heading, names the
  v0.9.10 work packages and states the pending qualification explicitly (no
  false final-release claims inside the candidate section);
* README.md / README.es.md carry the matching 0.9.10 "What's new" sections,
  keep the previous-release details range in sync, and preserve the v0.9.9,
  v0.9.8 and v0.9.7 history sections;
* the offline-shell service worker cache version tracks the package version.

Hermetic: only repository file reads.
"""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import __version__  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

RELEASE_VERSION = "0.9.10"
RELEASE_TAG = "v0.9.10"
RELEASE_DATE = "2026-12-31"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _pyproject_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def _changelog_section(version: str) -> str:
    """The CHANGELOG body between `## v<version>` and the next version
    heading, so candidate-only claims can be checked in isolation."""
    changelog = _read("CHANGELOG.md")
    start = re.search(rf"^## v{re.escape(version)}\b.*$", changelog, re.M)
    assert start, f"CHANGELOG.md has no '## v{version}' heading"
    rest = changelog[start.end():]
    end = re.search(r"^## v\d", rest, re.M)
    return rest[:end.start()] if end else rest


def test_two_file_version_contract_is_the_release_version():
    assert _pyproject_version() == RELEASE_VERSION
    assert __version__ == RELEASE_VERSION


def test_changelog_v0910_heading_is_dated_and_marked_prerelease():
    changelog = _read("CHANGELOG.md")
    heading = re.search(
        rf"^## {re.escape(RELEASE_TAG)} — {RELEASE_DATE} \(Prerelease\)$",
        changelog, re.M)
    assert heading, (
        "CHANGELOG.md needs the exact '## v0.9.10 — 2026-12-31 (Prerelease)' "
        "heading for the candidate.")


def test_changelog_v0910_states_the_pending_qualification():
    section = _changelog_section(RELEASE_VERSION)
    # The v0.9.10 work packages and qualification surfaces are named
    # explicitly, never faked as delivered: Plan 11 prep is complete while
    # Plan 12 dogfooding qualification and owner approval remain pending.
    for required in ("WP-91000", "WP-91001A", "WP-91001B", "WP-9903",
                     "WP-9905A", "WP-9905B", "WP-91002A", "WP-91002B",
                     "WP-91003", "WP-91004", "Gate 0", "SH-Interactive",
                     "SH-Orchestrated", "prerelease candidate", "pending"):
        assert required in section, f"v0.9.10 section is missing {required!r}"
    # The candidate section frames itself as prerelease and makes no
    # final-release or publication claims.
    assert "prerelease candidate" in section
    for false_claim in ("merged to `main`", "published to PyPI"):
        assert false_claim not in section, false_claim


def test_readme_whats_new_sections_track_the_release():
    en = _read("README.md")
    es = _read("README.es.md")
    assert "## What's new in 0.9.10" in en
    assert "## Novedades en 0.9.10" in es
    # The previous-release details range covers everything up to v0.9.9.
    assert "<summary>Previous releases (v0.3.0 – v0.9.9)</summary>" in en
    assert "<summary>Versiones anteriores (v0.3.0 – v0.9.9)</summary>" in es
    # The v0.9.9, v0.9.8 and v0.9.7 history sections are preserved.
    assert "## What's new in 0.9.9" in en
    assert "## Novedades en 0.9.9" in es
    assert "## What's new in 0.9.8" in en
    assert "## Novedades en 0.9.8" in es
    assert "## What's new in 0.9.7" in en
    assert "## Novedades en 0.9.7" in es


def test_service_worker_cache_version_tracks_the_release():
    """The offline-shell service worker cache name must track the package
    version, or an upgrade serves users the stale PWA shell. sw.js is
    product code; this guard lives here because the release version bump
    is the failure mode it catches (the same constant is also pinned by
    test_gui_views_v082.py and test_wp9022a_gui_modularization.py)."""
    sw = _read("pedacito/gui/static/sw.js")
    assert f"const PED_VERSION = '{__version__}';" in sw
