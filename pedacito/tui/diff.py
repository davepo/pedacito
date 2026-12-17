"""Unified diff rendering and semantic color/ANSI-256 contrast resolution."""
from __future__ import annotations

import os
from collections.abc import Mapping
from .. import themes as themes_mod
from .common import _untrusted_text

_ANSI16_RGB: tuple[tuple[int, int, int], ...] = (
    (0, 0, 0), (128, 0, 0), (0, 128, 0), (128, 128, 0),
    (0, 0, 128), (128, 0, 128), (0, 128, 128), (192, 192, 192),
    (128, 128, 128), (255, 0, 0), (0, 255, 0), (255, 255, 0),
    (0, 0, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255),
)
_CUBE_LEVELS: tuple[int, ...] = (0, 95, 135, 175, 215, 255)


def ansi256_index_to_hex(index: int) -> str:
    """Convert an xterm-256 palette index (0..255) back to ``#rrggbb``."""
    idx = max(0, min(255, int(index)))
    if idx < 16:
        r, g, b = _ANSI16_RGB[idx]
    elif idx < 232:
        cube = idx - 16
        r = _CUBE_LEVELS[cube // 36]
        g = _CUBE_LEVELS[(cube // 6) % 6]
        b = _CUBE_LEVELS[cube % 6]
    else:
        v = 8 + (idx - 232) * 10
        r = g = b = v
    return f"#{r:02x}{g:02x}{b:02x}"


def _best_ansi256_for_contrast(fg_hex: str, bg_hex_256: str,
                               min_ratio: float) -> int:
    """Return the closest ANSI-256 index (16..255) to `fg_hex` that meets
    `min_ratio` against `bg_hex_256`, or the highest-contrast fallback."""
    orig_idx = themes_mod.nearest_ansi256(fg_hex)
    if themes_mod.contrast_ratio(ansi256_index_to_hex(orig_idx),
                                 bg_hex_256) >= min_ratio:
        return orig_idx
    fr, fg_c, fb = themes_mod.hex_to_rgb(fg_hex)
    best_idx = -1
    best_dist = 1 << 30
    max_ratio = -1.0
    max_ratio_idx = orig_idx
    for cand in range(16, 256):
        chex = ansi256_index_to_hex(cand)
        ratio = themes_mod.contrast_ratio(chex, bg_hex_256)
        if ratio > max_ratio:
            max_ratio = ratio
            max_ratio_idx = cand
        if ratio >= min_ratio:
            cr, cg, cb = themes_mod.hex_to_rgb(chex)
            dist = (fr - cr) ** 2 + (fg_c - cg) ** 2 + (fb - cb) ** 2
            if dist < best_dist:
                best_dist = dist
                best_idx = cand
    return best_idx if best_idx >= 0 else max_ratio_idx


def _default_theme_and_roles(
    theme: Mapping[str, str] | None,
    roles: Mapping[str, str] | None,
    high_contrast: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    if isinstance(theme, Mapping) and all(k in theme for k in themes_mod.THEME_KEYS):
        base = {k: str(theme[k]) for k in themes_mod.THEME_KEYS}
    else:
        base = dict(themes_mod.BUILTIN_THEMES[themes_mod.DEFAULT_THEME])
        if isinstance(theme, Mapping):
            for k in themes_mod.THEME_KEYS:
                if k in theme and theme[k]:
                    base[k] = str(theme[k])
    if isinstance(roles, Mapping) and "cyan" in roles:
        derived = {str(k): str(v) for k, v in roles.items()}
    else:
        derived = themes_mod.derive_theme_roles(base, high_contrast=high_contrast)
    return base, derived


def _role_hex(role: str, base: dict[str, str], derived: dict[str, str],
              eff_bg: str, min_ratio: float) -> str:
    key = str(role or "text").strip().lower()
    if key == "text":
        return base["text"]
    if key == "muted":
        cand = base["muted"]
        if themes_mod.contrast_ratio(cand, eff_bg) >= min_ratio:
            return cand
        return base["text"]
    if key == "accent":
        cand = base["accent"]
        if themes_mod.contrast_ratio(cand, eff_bg) >= min_ratio:
            return cand
        return derived.get("accent_text") or base["text"]
    if key in ("success", "diff_add"):
        cand = derived.get("success_text") or base["success"]
        if themes_mod.contrast_ratio(cand, eff_bg) >= min_ratio:
            return cand
        return base["text"]
    if key in ("danger", "diff_del"):
        cand = derived.get("danger_text") or base["danger"]
        if themes_mod.contrast_ratio(cand, eff_bg) >= min_ratio:
            return cand
        return base["text"]
    if key == "warning":
        cand = derived.get("warning_text") or base["warning"]
        if themes_mod.contrast_ratio(cand, eff_bg) >= min_ratio:
            return cand
        return base["text"]
    if key in ("cyan", "code", "diff_hunk"):
        cand = derived.get("cyan") or derived.get("accent_text") or base["accent"]
        if themes_mod.contrast_ratio(cand, eff_bg) >= min_ratio:
            return cand
        return base["text"]
    if key == "border":
        return derived.get("control_border") or base["border"]
    if key in base:
        return base[key]
    if key in derived:
        return derived[key]
    return base["text"]


def resolve_semantic_style(
    role: str,
    theme: Mapping[str, str] | None = None,
    *,
    roles: Mapping[str, str] | None = None,
    bg: str | None = None,
    truecolor: bool = True,
    high_contrast: bool = False,
    bold: bool = False,
    underline: bool = False,
) -> dict:
    """Resolve a semantic theme role to a contrast-verified fg color + emphasis.

    When `truecolor=False`, maps both fg and bg to ANSI-256 indices, rechecks
    WCAG contrast on the quantized pair, adjusts fg when needed, and flags
    `collapsed=True` (adding emphasis) if distinct roles collapse together.
    """
    base, derived = _default_theme_and_roles(theme, roles, high_contrast)
    eff_bg = str(bg or base.get("bg") or "#0d1117")
    is_border = str(role or "").strip().lower() == "border"
    min_ratio = 3.0 if is_border else (themes_mod.HC_TEXT_MIN_RATIO if high_contrast else 4.5)
    fg_hex = _role_hex(role, base, derived, eff_bg, min_ratio)

    if truecolor:
        if not is_border and themes_mod.contrast_ratio(fg_hex, eff_bg) < min_ratio:
            fg_hex = themes_mod.pick_contrast_fg(eff_bg, "#111111", "#ffffff")
        collapsed = themes_mod.contrast_ratio(fg_hex, eff_bg) < 1.5
        return {
            "fg": fg_hex,
            "ansi256_idx": None,
            "bold": bool(bold),
            "underline": bool(underline),
            "collapsed": collapsed,
        }

    bg_idx = themes_mod.nearest_ansi256(eff_bg)
    bg_256 = ansi256_index_to_hex(bg_idx)
    fg_idx = _best_ansi256_for_contrast(fg_hex, bg_256, min_ratio)
    if fg_idx == bg_idx:
        fg_idx = _best_ansi256_for_contrast(
            themes_mod.pick_contrast_fg(bg_256, "#000000", "#ffffff"),
            bg_256, min_ratio)

    text_idx = _best_ansi256_for_contrast(base["text"], bg_256, min_ratio)
    role_key = str(role or "").strip().lower()
    collapsed = False
    out_bold = bool(bold)
    out_underline = bool(underline)

    if role_key in ("diff_add", "success", "diff_del", "danger"):
        add_idx = _best_ansi256_for_contrast(
            _role_hex("diff_add", base, derived, eff_bg, min_ratio),
            bg_256, min_ratio)
        del_idx = _best_ansi256_for_contrast(
            _role_hex("diff_del", base, derived, eff_bg, min_ratio),
            bg_256, min_ratio)
        if add_idx == del_idx or fg_idx == text_idx or fg_idx == bg_idx:
            collapsed = True
            if role_key in ("diff_add", "success"):
                out_bold = True
            else:
                out_underline = True
    elif role_key in ("cyan", "code", "diff_hunk"):
        if fg_idx == text_idx or fg_idx == bg_idx:
            collapsed = True
            out_underline = True
    elif role_key != "text" and fg_idx == bg_idx:
        collapsed = True

    return {
        "fg": ansi256_index_to_hex(fg_idx),
        "ansi256_idx": fg_idx,
        "bold": out_bold,
        "underline": out_underline,
        "collapsed": collapsed,
    }


def apply_semantic_style(
    text: str,
    role: str,
    *,
    theme: Mapping[str, str] | None = None,
    roles: Mapping[str, str] | None = None,
    truecolor: bool = True,
    bg: str | None = None,
    high_contrast: bool = False,
    bold: bool = False,
    underline: bool = False,
) -> str:
    """Wrap `text` using semantic theme color + ANSI-256 verification."""
    if os.environ.get("NO_COLOR"):
        return str(text)
    spec = resolve_semantic_style(
        role, theme=theme, roles=roles, bg=bg,
        truecolor=truecolor, high_contrast=high_contrast,
        bold=bold, underline=underline)
    codes: list[str] = []
    if spec["bold"]:
        codes.append("\x1b[1m")
    if spec["underline"]:
        codes.append("\x1b[4m")
    if spec["ansi256_idx"] is not None:
        codes.append(f"\x1b[38;5;{spec['ansi256_idx']}m")
    elif spec["fg"]:
        codes.append(themes_mod.ansi_fg(spec["fg"], truecolor=True))
    if not codes:
        return str(text)
    return "".join(codes) + str(text) + "\x1b[0m"


def style_unified_diff_line(
    line: str,
    *,
    color: bool = True,
    theme: Mapping[str, str] | None = None,
    roles: Mapping[str, str] | None = None,
    truecolor: bool | None = None,
    bg: str | None = None,
    high_contrast: bool = False,
) -> str:
    """Syntax-highlight one unified diff line using semantic theme roles.

    When `theme`, `roles`, `truecolor`, `bg` and `high_contrast` are all left at
    their standalone defaults (`None`/`False`), emits classic ANSI codes
    (`\\x1b[1m`, `\\x1b[36m`, `\\x1b[32m`, `\\x1b[31m`). Whenever a theme or
    color-depth option is provided, resolves semantic theme roles instead.

    + added lines -> semantic `diff_add` (`success_text` / `success`)
    - removed lines -> semantic `diff_del` (`danger_text` / `danger`)
    @@ ... @@ hunk headers -> semantic `diff_hunk` (`cyan`)
    --- / +++ / diff --git / index file headers -> bold semantic `text`
    When `color=False` or `NO_COLOR` is set, returns plain text with zero ANSI bytes.
    """
    raw = _untrusted_text(line)
    if not color or os.environ.get("NO_COLOR"):
        return raw
    use_semantic = (
        theme is not None
        or roles is not None
        or truecolor is not None
        or bg is not None
        or high_contrast
    )
    eff_truecolor = True if truecolor is None else bool(truecolor)
    stripped = raw.lstrip()
    if (stripped.startswith("diff --git")
            or stripped.startswith("index ")
            or stripped.startswith("--- ")
            or stripped.startswith("+++ ")
            or stripped in ("---", "+++")):
        if not use_semantic:
            return f"\x1b[1m{raw}\x1b[0m"
        return apply_semantic_style(
            raw, "text", theme=theme, roles=roles,
            truecolor=eff_truecolor, bg=bg, high_contrast=high_contrast, bold=True)
    if stripped.startswith("@@"):
        if not use_semantic:
            return f"\x1b[36m{raw}\x1b[0m"
        return apply_semantic_style(
            raw, "diff_hunk", theme=theme, roles=roles,
            truecolor=eff_truecolor, bg=bg, high_contrast=high_contrast)
    if stripped.startswith("+"):
        if not use_semantic:
            return f"\x1b[32m{raw}\x1b[0m"
        return apply_semantic_style(
            raw, "diff_add", theme=theme, roles=roles,
            truecolor=eff_truecolor, bg=bg, high_contrast=high_contrast)
    if stripped.startswith("-"):
        if not use_semantic:
            return f"\x1b[31m{raw}\x1b[0m"
        return apply_semantic_style(
            raw, "diff_del", theme=theme, roles=roles,
            truecolor=eff_truecolor, bg=bg, high_contrast=high_contrast)
    return raw


def format_unified_diff(
    diff_text: str,
    *,
    color: bool = True,
    theme: Mapping[str, str] | None = None,
    roles: Mapping[str, str] | None = None,
    truecolor: bool | None = None,
    bg: str | None = None,
    high_contrast: bool = False,
) -> list[str]:
    """Format a multi-line unified diff block into syntax-highlighted lines."""
    lines = _untrusted_text(diff_text).splitlines()
    return [
        style_unified_diff_line(
            ln, color=color, theme=theme, roles=roles,
            truecolor=truecolor, bg=bg, high_contrast=high_contrast)
        for ln in lines
    ]
