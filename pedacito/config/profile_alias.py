"""Profile effort aliases: ``<profile>-high`` / ``-medium`` / ``-low``.

An effort alias resolves to the configured base profile plus a concrete
reasoning effort without mutating the base profile body.  An exact configured
profile name always wins, even when the name itself ends with ``-high``.
"""

from __future__ import annotations

from collections.abc import Mapping

_EFFORT_SUFFIXES = (
    ("-high", "high"),
    ("-medium", "medium"),
    ("-low", "low"),
)


def split_profile_effort_alias(ref: str, profiles) -> tuple[str, str]:
    """Return ``(profile_name, effort)`` for a profile reference.

    Exact configured names are returned unchanged with ``effort == ""`` so a
    profile literally named ``team-high`` keeps priority over alias stripping.
    Otherwise a trailing ``-high`` / ``-medium`` / ``-low`` suffix resolves to
    the configured base profile when that base exists.  Unknown names are
    returned unchanged (callers preserve their existing clear errors).
    """
    raw = str(ref or "").strip()
    if not raw:
        return raw, ""
    if not isinstance(profiles, Mapping) or not profiles:
        return raw, ""
    if raw in profiles:
        return raw, ""
    lower_to_name = {str(name).lower(): str(name) for name in profiles}
    exact = lower_to_name.get(raw.lower())
    if exact is not None:
        return exact, ""
    low = raw.lower()
    for suffix, level in _EFFORT_SUFFIXES:
        if not low.endswith(suffix) or len(raw) <= len(suffix):
            continue
        base = raw[:-len(suffix)]
        if base in profiles:
            return base, level
        base_exact = lower_to_name.get(base.lower())
        if base_exact is not None:
            return base_exact, level
    return raw, ""


def apply_profile_effort_alias(cfg, level: str, *, source: str = "") -> None:
    """Apply an alias effort onto a loaded/derived config copy."""
    effort = str(level or "").strip().lower()
    if not effort:
        return
    try:
        cfg.reasoning_effort = effort
    except Exception:
        pass
    try:
        cfg.thinking_level = effort
    except Exception:
        pass
    try:
        if effort == "off":
            cfg.disable_thinking = True
        elif getattr(cfg, "disable_thinking", False):
            cfg.disable_thinking = False
    except Exception:
        pass
    sources = getattr(cfg, "sources", None)
    if isinstance(sources, dict):
        label = source or f"profile effort alias ({effort})"
        for key in ("reasoning_effort", "thinking_level"):
            try:
                sources[key] = label
            except Exception:
                pass
