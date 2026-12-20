"""WP-9319: focused v0.9.6 release-version and release-metadata guards.

Complements the generic drift guards (test_release_hygiene.py,
test_doc_sync.py) with the canonical v0.9.6 candidate expectations:

* the two-file version contract agrees on 0.9.6;
* CHANGELOG.md carries the dated v0.9.6 prerelease heading and states the
  deferred/blocked qualification items explicitly (no false final-release
  claims inside the candidate section);
* RELEASE.md names v0.9.6 as the current release, keeps its version-in-tree
  and CHANGELOG rows in sync with the actual files, preserves the v0.9.5
  publication history, does not claim the candidate is merged/tagged/
  published, and still documents the Option 1A approval-gated flow;
* README.md / README.es.md carry the matching 0.9.6 "What's new" sections,
  keep the previous-release details range in sync, and preserve the v0.9.5
  history section;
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

RELEASE_VERSION = "0.9.6"
RELEASE_TAG = "v0.9.6"
RELEASE_DATE = "2026-12-20"
PREVIOUS_RELEASE = "v0.9.5"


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


def test_changelog_v096_heading_is_dated_and_marked_prerelease():
    changelog = _read("CHANGELOG.md")
    heading = re.search(
        rf"^## {re.escape(RELEASE_TAG)} — {RELEASE_DATE} \(Prerelease\)$",
        changelog, re.M)
    assert heading, (
        "CHANGELOG.md needs the exact '## v0.9.6 — 2026-12-20 (Prerelease)' "
        "heading for the candidate (see RELEASE.md step 4).")


def test_changelog_v096_states_the_deferred_qualification():
    section = _changelog_section(RELEASE_VERSION)
    # The deferred/BLOCKED items are named explicitly, never faked as
    # delivered: WP-9309 full G6c, WP-9619 P1 hosted benchmarks,
    # R13/hardware and the pending final qualification.
    for required in ("WP-9309", "G6c", "WP-9619", "P1", "R13",
                     "hardware", "pending"):
        assert required in section, f"v0.9.6 section is missing {required!r}"
    # The candidate section frames itself as prerelease and makes no
    # final-release or publication claims.
    assert "prerelease candidate" in section
    for false_claim in ("merged to `main`", "published to PyPI"):
        assert false_claim not in section, false_claim


def test_release_md_current_release_is_v096_without_publication_claim():
    text = _read("RELEASE.md")
    assert re.search(rf"^## Current release: {re.escape(RELEASE_TAG)} "
                     r"\(prerelease\)$", text, re.M)
    assert "Current release: v0.9.5" not in text
    # The candidate must not claim merge/tag/publication.
    row = re.search(r"^\| Merged to `main`, tagged, built for upload, or "
                    r"published \| (.+) \|$", text, re.M)
    assert row, "RELEASE.md status table lost its merge/tag/publish row"
    assert row.group(1).startswith("No."), row.group(1)
    # The v0.9.5 publication history is preserved, not deleted.
    assert PREVIOUS_RELEASE in text
    # The Option 1A approval-gated exact-byte flow is still documented.
    assert "workflow_dispatch" in text
    assert "expected_wheel_sha256" in text


def test_release_md_status_rows_match_the_tree():
    text = _read("RELEASE.md")
    version = _pyproject_version()
    assert version == __version__
    version_row = re.search(
        rf"^\| Version in the tree \| `{re.escape(version)}` in "
        r"`pyproject.toml` and `pedacito/__init__.py`", text, re.M)
    assert version_row, (
        "RELEASE.md version-in-tree row does not match the tree version")
    changelog_row = re.search(
        rf"^\| CHANGELOG \| `## v{re.escape(version)} — "
        r"(\d{4}-\d{2}-\d{2}) \(Prerelease\)`", text, re.M)
    assert changelog_row, (
        "RELEASE.md CHANGELOG row does not quote the tree version")
    # The row quotes the exact CHANGELOG heading that exists in the tree.
    assert re.search(
        rf"^## v{re.escape(version)} — {changelog_row.group(1)} "
        r"\(Prerelease\)$", _read("CHANGELOG.md"), re.M)


def test_readme_whats_new_sections_track_the_release():
    en = _read("README.md")
    es = _read("README.es.md")
    assert "## What's new in 0.9.6" in en
    assert "## Novedades en 0.9.6" in es
    # The previous-release details range covers everything up to v0.9.5.
    assert "<summary>Previous releases (v0.3.0 – v0.9.5)</summary>" in en
    assert "<summary>Versiones anteriores (v0.3.0 – v0.9.5)</summary>" in es
    # The v0.9.5 history section is preserved (inside the details block).
    assert "## What's new in 0.9.5" in en
    assert "## Novedades en 0.9.5" in es


def test_service_worker_cache_version_tracks_the_release():
    """The offline-shell service worker cache name must track the package
    version, or an upgrade serves users the stale PWA shell. sw.js is
    product code; this guard lives here because the release version bump
    is the failure mode it catches (the same constant is also pinned by
    test_gui_views_v082.py and test_wp9022a_gui_modularization.py)."""
    sw = _read("pedacito/gui/static/sw.js")
    assert f"const PED_VERSION = '{__version__}';" in sw
