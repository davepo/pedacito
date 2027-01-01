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


def _profile_aliases(body) -> set[str]:
    if not isinstance(body, Mapping):
        return set()
    aliases = body.get("aliases")
    out: set[str] = set()
    if isinstance(aliases, (list, tuple, set)):
        for item in aliases:
            text = str(item or "").strip().lower()
            if text:
                out.add(text)
    elif isinstance(aliases, str) and aliases.strip():
        out.add(aliases.strip().lower())
    return out


def _resolve_base_profile(base: str, profiles: Mapping,
                          lower_to_name: Mapping[str, str]) -> str:
    """Resolve an alias base to a configured profile name, or ``""``.

    Exact/case-insensitive profile names win. When there is no profile by that
    name, a single profile whose ``model`` or explicit ``aliases`` equals the
    base (or its provider-prefixed model basename, e.g. ``alibaba/qwen4-35b-a3b``)
    is accepted so `<profile>-high` never drifts to an unrelated model.
    """
    raw = str(base or "").strip()
    if not raw:
        return ""
    if raw in profiles:
        return str(raw)
    exact = lower_to_name.get(raw.lower())
    if exact is not None:
        return exact
    low = raw.lower()
    candidates = [low]
    if "/" in low:
        tail = low.rsplit("/", 1)[-1].strip()
        if tail and tail not in candidates:
            candidates.append(tail)
    matches: list[str] = []
    for name, body in profiles.items():
        if not isinstance(body, Mapping):
            continue
        model = str(body.get("model") or "").strip().lower()
        model_forms = {model}
        if "/" in model:
            model_forms.add(model.rsplit("/", 1)[-1].strip())
        aliases = _profile_aliases(body)
        names = {str(name).strip().lower()}
        prof_forms = names | aliases | model_forms
        if any(cand and cand in prof_forms for cand in candidates):
            matches.append(str(name))
    unique = list(dict.fromkeys(matches))
    return unique[0] if len(unique) == 1 else ""


def split_profile_effort_alias(ref: str, profiles) -> tuple[str, str]:
    """Return ``(profile_name, effort)`` for a profile reference.

    Exact configured names are returned unchanged with ``effort == ""`` so a
    profile literally named ``team-high`` keeps priority over alias stripping.
    Otherwise a trailing ``-high`` / ``-medium`` / ``-low`` suffix resolves to
    the configured base profile when that base exists (by profile name, exact
    model id, or explicit alias).  Unknown names are returned unchanged
    (callers preserve their existing clear errors).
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
        resolved = _resolve_base_profile(base, profiles, lower_to_name)
        if resolved:
            return resolved, level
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
