"""WP-8012 / DF-020: MSYS & WSL path redaction in the debug-report redactor.

Git-Bash/MSYS (`/c/Users/<name>`), WSL (`/mnt/c/Users/<name>`) and Cygwin
(`/cygdrive/c/Users/<name>`) spellings of home and project paths must scrub to
`<HOME>` / `<PROJECT>` without leaving the username behind.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy  # noqa: E402


def test_redact_debug_text_scrubs_msys_and_wsl_home_and_project_paths():
    # Git-Bash/MSYS, WSL and Cygwin home spellings all collapse to <HOME>.
    stats: dict[str, int] = {}
    for home in (
        "/c/Users/alice/dev/app.py",
        "/mnt/c/Users/alice/dev/app.py",
        "/cygdrive/c/Users/alice/dev/app.py",
    ):
        out = autopsy.redact_debug_text(home, stats=stats)
        assert "alice" not in out
        assert "<HOME>" in out
    assert stats.get("home_paths", 0) >= 3

    # _path_variants exposes the MSYS, WSL and Cygwin spellings of any Windows
    # drive path, so project paths are masked in Git-Bash/MSYS logs too.
    variants = autopsy._path_variants(Path(r"C:\work\pedacito"))
    assert "/c/work/pedacito" in variants
    assert "/mnt/c/work/pedacito" in variants
    assert "/cygdrive/c/work/pedacito" in variants

    # End-to-end: a project on a non-home drive masks its WSL spelling.
    if os.name == "nt":
        pstats: dict[str, int] = {}
        out = autopsy.redact_debug_text(
            "/mnt/c/work/pedacito/src/main.py",
            root=Path(r"C:\work\pedacito"), stats=pstats)
        assert "<PROJECT>" in out
        assert "work" not in out
        assert pstats.get("project_paths", 0) >= 1


def test_path_variants_emit_msys_wsl_cygdrive_spellings():
    variants = autopsy._path_variants(Path(r"C:\Users\bob\projects\x"))
    assert "/c/Users/bob/projects/x" in variants
    assert "/mnt/c/Users/bob/projects/x" in variants
    assert "/cygdrive/c/Users/bob/projects/x" in variants


def test_scrub_home_masks_nested_project_root_as_project_before_home():
    # A project nested inside home must scrub to <PROJECT>, while a sibling
    # home path still scrubs to <HOME>.
    root = Path.home() / "projects" / "demo"
    text = f"{root / 'app.py'} and {Path.home() / 'secret_repo'}"
    stats: dict[str, int] = {}
    out = autopsy.redact_debug_text(text, root=root, stats=stats)
    assert "<PROJECT>" in out
    assert out.startswith("<PROJECT>")
    assert "<HOME>" in out
    assert "demo" not in out
    assert "secret_repo" in out
    assert stats.get("project_paths", 0) >= 1
    assert stats.get("home_paths", 0) >= 1
