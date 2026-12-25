"""License hygiene guards for WP-9706.

Ensures user-facing docs, locale catalogs, and UI/help strings do not claim or
imply that older Pedacito versions were distributed under MIT or another
permissive license, and that the current license is consistently AGPL-3.0-only.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# MIT is matched case-sensitively via (?-i:MIT) so German "mit" never trips
# these patterns, while surrounding English/Spanish words stay case-insensitive.
PRIOR_LICENSE_PATTERNS = [
    re.compile(
        r"\b(?:moves?|moved|changed|switches?|switched|migrates?|migrated|relicensed)"
        r"\s+from\s+(?-i:MIT)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bearlier\s+(?-i:MIT)\b", re.IGNORECASE),
    re.compile(r"\bpreviously\s+distributed\s+under\s+(?-i:MIT)\b", re.IGNORECASE),
    re.compile(r"\bremain(?:s|ed)?\s+under\s+(?-i:MIT)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:retain(?:s|ed)?|keep(?:s|ing)?|kept)\s+(?:their|its)\s+original\s+terms\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bconservan\s+(?:sus\s+condiciones\s+originales|esa\s+licencia|su\s+licencia)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bbajo\s+(?:la\s+licencia\s+)?(?-i:MIT)\b", re.IGNORECASE),
    re.compile(r"\bmore\s+permissive\s+license\b", re.IGNORECASE),
    re.compile(r"\blicencia\s+permisiva\b", re.IGNORECASE),
    re.compile(r"\blicencia\s+m[aá]s\s+permisiva\b", re.IGNORECASE),
    re.compile(r"\brelicensed\s+from\s+(?-i:MIT)\b", re.IGNORECASE),
    re.compile(r"\bprior\s+(?-i:MIT)\s+license\b", re.IGNORECASE),
    re.compile(
        r"\b(?:licensed|released)\s+under\s+(?:the\s+)?(?-i:MIT)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bunder\s+the\s+(?-i:MIT)\s+license\b", re.IGNORECASE),
    re.compile(
        r"\b(?:formerly|originally|previously|was)\s+(?-i:MIT)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?-i:MIT)-licensed\b", re.IGNORECASE),
    re.compile(r"\blicense\s*=\s*[\"'](?-i:MIT)[\"']", re.IGNORECASE),
    re.compile(r"\blicense\s+changes?\b", re.IGNORECASE),
    re.compile(r"\bcambio\s+de\s+licencia\b", re.IGNORECASE),
    re.compile(r"\brelicenciad[oa]s?\b", re.IGNORECASE),
    re.compile(
        r"\bStarting\s+with\s+v0\.9\.3[\s\S]{0,200}?"
        r"\b(?:licen[cs]\w*|AGPL|contributions)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bA\s+partir\s+de\s+la\s+versi[oó]n\s+0\.9\.3[\s\S]{0,200}?"
        r"\b(?:licencia\w*|AGPL|contribuciones)\b",
        re.IGNORECASE,
    ),
]

EXCLUDED_NAMES = {"LICENSE", "THIRD_PARTY_NOTICES"}


def _target_files() -> list[Path]:
    files: set[Path] = set()

    markdown_globs = [
        "README*.md",
        "CHANGELOG.md",
        "QUICKSTART*.md",
        "MODEL_GUIDE*.md",
        "TECHNIQUES*.md",
        "docs/**/*.md",
        "extensions/**/*.md",
        "sdks/**/*.md",
        "bench_container/**/*.md",
    ]
    for pattern in markdown_globs:
        files.update(p for p in ROOT.glob(pattern) if p.is_file())

    # Locale catalogs and user-facing UI/data/help strings.
    files.update(p for p in (ROOT / "pedacito" / "locales").glob("*.json") if p.is_file())
    for pattern in (
        "pedacito/gui/static/**/*.js",
        "pedacito/gui/static/**/*.html",
        "pedacito/gui/static/**/*.css",
        "pedacito/gui/*.py",
        "pedacito/gui/routes/*.py",
        "pedacito/data/**/*.json",
        "pedacito/cli/*.py",
        "pedacito/tui/*.py",
    ):
        files.update(p for p in ROOT.glob(pattern) if p.is_file())

    return sorted(
        p for p in files if p.name not in EXCLUDED_NAMES and p.exists()
    )


def test_no_prior_permissive_license_wording():
    failures: list[str] = []
    for path in _target_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for pattern in PRIOR_LICENSE_PATTERNS:
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                failures.append(
                    f"{path.relative_to(ROOT)}:{line_no}: "
                    f"{match.group(0)!r} matched /{pattern.pattern}/"
                )

    if failures:
        pytest.fail(
            "Prior-permissive-license wording found in user-facing files:\n"
            + "\n".join(failures)
        )


def test_current_license_declarations():
    for name in ("README.md", "README.es.md", "CHANGELOG.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "AGPL-3.0-only" in text, f"{name} must state AGPL-3.0-only"
        assert "(LICENSE)" in text, f"{name} must link to LICENSE"
        assert "(THIRD_PARTY_NOTICES)" in text, (
            f"{name} must link to THIRD_PARTY_NOTICES"
        )

    for name, link in (
        ("docs/CONTRIBUTING.md", "(../LICENSE)"),
        ("docs/es/CONTRIBUTING.md", "(../../LICENSE)"),
    ):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "AGPL-3.0-only" in text, f"{name} must state AGPL-3.0-only"
        assert link in text, f"{name} must link to LICENSE as {link}"

    license_path = ROOT / "LICENSE"
    notices_path = ROOT / "THIRD_PARTY_NOTICES"
    assert license_path.is_file() and license_path.stat().st_size > 0
    assert notices_path.is_file() and notices_path.stat().st_size > 0

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["license"] == "AGPL-3.0-only"
