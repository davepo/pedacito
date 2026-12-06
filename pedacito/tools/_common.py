"""Shared low-level helpers for the :mod:`pedacito.tools` package.

These helpers are used by more than one tool submodule, so they live here to
keep the split free of circular imports. They are re-exported from
:mod:`pedacito.tools` exactly as before.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .. import fileio


def _as_text(value) -> str:
    """String coercion for model-supplied step fields (a salvaged step can
    carry null/number/list values; one bad field must not kill the run)."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def _as_int(value, default: int = 0) -> int:
    """Integer coercion for model-supplied fields ("12", 12.0, null, prose)
    that never raises."""
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return default


def _root_rel(index, name) -> str | None:
    """Resolve a model-supplied path to a project-relative POSIX path, or None
    when it is empty or escapes the root (`..`, absolute, or via a symlink).
    This is the single gate for paths the tools touch."""
    raw = fileio.normalise_rel(_as_text(name))
    if not raw:
        return None
    root = Path(index.root).resolve()
    try:
        cand = Path(raw)
        if not cand.is_absolute():
            cand = root / cand
        return cand.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return None


def _rel_or_abs(root: Path, p: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:                            # pragma: no cover
        return str(p)


def _pkg_call(name: str, *args, **kwargs):
    """Call a helper as exposed on :mod:`pedacito.tools` at call time.

    Tests and plugins have long monkeypatched helpers such as
    ``_policy_denied``, ``_run_gate`` and ``_snapshot`` on ``pedacito.tools``.
    Internal callers resolve those seams through the package object so a
    patched attribute still wins after the module was split.
    """
    pkg = sys.modules.get(__package__)
    fn = getattr(pkg, name) if pkg is not None else None
    if fn is None:  # pragma: no cover - only before package init finishes
        raise AttributeError(f"pedacito.tools has no attribute {name!r}")
    return fn(*args, **kwargs)
