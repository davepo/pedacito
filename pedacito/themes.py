"""One color-scheme engine for the GUI and the terminal UI.

A theme is exactly ten hex color tokens (`THEME_KEYS`).  The same palette
paints the browser (as CSS custom properties) and the TUI (as 24-bit or
256-color ANSI), so a scheme picked in one place reads the same everywhere.

Built-in presets live in this module.  User-created themes and the globally
selected theme are stored in ``themes.json`` beside the user's config file
(``~/.config/pedacito/themes.json`` by default, honouring
``$XDG_CONFIG_HOME``).  A project may pin its own theme in
``<root>/.pedacito/config.json``::

    {"theme": "nord"}

The helpers are intentionally small and dependency-free: the GUI handlers and
the TUI slash command both call the same functions.
"""

from __future__ import annotations

import colorsys
import json
import math
import os
import re
import threading
from pathlib import Path
from typing import Mapping

from . import config as config_mod
from . import fileio

__all__ = [
    "THEME_KEYS", "BUILTIN_THEMES", "DEFAULT_THEME",
    "IMPORTABLE_PRESETS", "get_importable_preset", "export_theme_json",
    "normalize_hex", "validate_theme",
    "list_themes", "get_active_theme", "get_active_theme_name",
    "set_active_theme", "save_custom_theme", "delete_custom_theme",
    "set_project_theme", "clear_project_theme", "themes_path",
    "high_contrast_enabled", "set_high_contrast", "set_user_high_contrast",
    "to_high_contrast",
    "relative_luminance", "contrast_ratio",
    "mix_hex", "pick_contrast_fg", "derive_theme_roles",
    "theme_css_properties", "audit_theme_contrast",
    "HC_TEXT_MIN_RATIO", "HC_BORDER_MIN_RATIO",
    "hex_to_rgb", "nearest_ansi256", "supports_truecolor",
    "ansi_fg", "ansi_bg", "style_text",
]

THEME_KEYS = (
    "bg",           # primary background
    "surface",      # panel / card background
    "surface_alt",  # elevated / input / hover surface
    "text",         # primary foreground text
    "muted",        # secondary / muted text
    "accent",       # primary brand / action accent
    "border",       # dividers and borders
    "success",      # green / passing status
    "warning",      # amber / caution status
    "danger",       # red / error status
)

DEFAULT_THEME = "slate"

# Every preset carries the complete ten-token schema.  Names are stable and
# are what the GUI and `/theme <name>` use.  The first nine presets are exactly
# the GUI's crafted gui_theme schemes (config.py's closed enum, app.css's
# palette blocks): surface=panel, surface_alt=panel2, border=line, success=ok,
# warning=warn, danger=err.  The last two, high_contrast_dark and
# high_contrast_light, are the WCAG AAA schemes (config.py's enum and app.css
# carry them too).  The legacy set (pedacito-dark, catppuccin-mocha,
# tokyo-night, gruvbox-dark, solarized-dark) is gone; a saved preference
# carrying one of those names falls back to the default.
BUILTIN_THEMES: dict[str, dict[str, str]] = {
    "slate": {
        "bg": "#0d1117", "surface": "#161b22", "surface_alt": "#21262d",
        "text": "#e6edf3", "muted": "#8b949e", "accent": "#58a6ff",
        "border": "#30363d", "success": "#3fb950", "warning": "#d29922",
        "danger": "#f85149",
    },
    "light": {
        "bg": "#f6f8fa", "surface": "#ffffff", "surface_alt": "#f6f8fa",
        "text": "#1f2328", "muted": "#59636e", "accent": "#0969da",
        "border": "#d0d7de", "success": "#1a7f37", "warning": "#9a6700",
        "danger": "#cf222e",
    },
    "daylight": {
        "bg": "#fcfaf2", "surface": "#f3efe2", "surface_alt": "#f8f5ea",
        "text": "#1c1e21", "muted": "#6b665a", "accent": "#b54900",
        "border": "#ddd5c3", "success": "#2f6f3b", "warning": "#8a5a00",
        "danger": "#b3261e",
    },
    "nord": {
        "bg": "#242933", "surface": "#2e3440", "surface_alt": "#373e4d",
        "text": "#eceff4", "muted": "#c4cddb", "accent": "#88c0d0",
        "border": "#4c566a", "success": "#a3be8c", "warning": "#ebcb8b",
        "danger": "#e89199",
    },
    "midnight": {
        "bg": "#05070a", "surface": "#0f141c", "surface_alt": "#151c26",
        "text": "#ffffff", "muted": "#aab6c8", "accent": "#38bdf8",
        "border": "#3b4659", "success": "#4ade80", "warning": "#fbbf24",
        "danger": "#fb7185",
    },
    "jazz_solo": {
        "bg": "#f4f1ea", "surface": "#ffffff", "surface_alt": "#e6f4f3",
        "text": "#161925", "muted": "#3d5a5b", "accent": "#00695c",
        "border": "#b2dfdb", "success": "#147537", "warning": "#8a5a00",
        "danger": "#c62828",
    },
    "trapper_keeper": {
        "bg": "#eef2f9", "surface": "#ffffff", "surface_alt": "#dfe7f5",
        "text": "#101828", "muted": "#475467", "accent": "#2541b2",
        "border": "#b8c7e0", "success": "#087336", "warning": "#8a5a00",
        "danger": "#b3261e",
    },
    "memphis_arcade": {
        "bg": "#121324", "surface": "#1b1d36", "surface_alt": "#232645",
        "text": "#f8f9fa", "muted": "#a5accd", "accent": "#00e5ff",
        "border": "#393e6f", "success": "#00e676", "warning": "#ffe600",
        "danger": "#ff5299",
    },
    "windbreaker": {
        "bg": "#191326", "surface": "#241c35", "surface_alt": "#2f2544",
        "text": "#f3effb", "muted": "#b5a8ce", "accent": "#00d2b8",
        "border": "#463866", "success": "#3ddc84", "warning": "#ffca28",
        "danger": "#ff6262",
    },
    # WCAG AAA (>= 7:1) for every text token against bg, surface and
    # surface_alt; the border is a non-text boundary (>= 3:1 on bg).
    "high_contrast_dark": {
        "bg": "#000000", "surface": "#0d0d0d", "surface_alt": "#1a1a1a",
        "text": "#ffffff", "muted": "#d6d6d6", "accent": "#7fd4ff",
        "border": "#a6a6a6", "success": "#66ff99", "warning": "#ffe680",
        "danger": "#ff9494",
    },
    "high_contrast_light": {
        "bg": "#ffffff", "surface": "#f4f4f4", "surface_alt": "#e8e8e8",
        "text": "#000000", "muted": "#2e2e2e", "accent": "#00367a",
        "border": "#595959", "success": "#00501a", "warning": "#5a3a00",
        "danger": "#8a0000",
    },
}

# Importable custom preset helpers (outside the 11 built-in preset IDs),
# including the prior Catppuccin-style palette previously labeled `nord`.
IMPORTABLE_PRESETS: dict[str, dict[str, str]] = {
    "catppuccin-mocha": {
        "bg": "#181825", "surface": "#1e1e2e", "surface_alt": "#24243a",
        "text": "#cdd6f4", "muted": "#a6adc8", "accent": "#89b4fa",
        "border": "#313244", "success": "#a6e3a1", "warning": "#f9e2af",
        "danger": "#f38ba8",
    },
}


def get_importable_preset(name: str = "catppuccin-mocha") -> dict[str, str]:
    """Return a validated ten-token copy of an importable custom preset."""
    key = str(name or "").strip().lower()
    if key not in IMPORTABLE_PRESETS:
        raise ValueError(f"unknown importable preset {name!r}")
    return dict(IMPORTABLE_PRESETS[key])


def export_theme_json(name: str, tokens: Mapping[str, str]) -> str:
    """Serialize a custom theme as canonical importable JSON."""
    clean = validate_theme(tokens)
    clean_name = str(name or "").strip() or "custom-theme"
    return json.dumps({"name": clean_name, "tokens": clean}, indent=2)

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_BAD_NAME_RE = re.compile(r"[\x00-\x1f\x7f]")
_PROJECT_OVERRIDE_KEYS = ("theme", "active_theme", "gui_theme")

# Resolved at import time for the common case.  `themes_path()` follows a
# patched `config.USER_CONFIG` (as the GUI tests do) and accepts an explicit
# `THEMES_FILE` or `$PEDACITO_THEMES_FILE` override.
_DEFAULT_USER_CONFIG = Path(config_mod.USER_CONFIG).expanduser()
_DEFAULT_THEMES_FILE = _DEFAULT_USER_CONFIG.parent / "themes.json"
THEMES_FILE = _DEFAULT_THEMES_FILE


# --------------------------------------------------------------------- paths

def themes_path() -> Path:
    """The user theme store, honouring a test/application override.

    Precedence: ``$PEDACITO_THEMES_FILE``, a monkeypatched module
    ``THEMES_FILE``, then ``themes.json`` beside ``config.USER_CONFIG`` (which
    already follows ``$XDG_CONFIG_HOME`` on Linux/macOS and ``%APPDATA%`` on
    Windows).
    """
    env = os.environ.get("PEDACITO_THEMES_FILE")
    if env:
        return Path(env).expanduser()
    current = Path(THEMES_FILE).expanduser()
    if current != _DEFAULT_THEMES_FILE:
        return current
    config_path = Path(config_mod.USER_CONFIG).expanduser()
    if config_path != _DEFAULT_USER_CONFIG:
        return config_path.parent / "themes.json"
    config_themes = Path(getattr(config_mod, "USER_THEMES",
                                 _DEFAULT_THEMES_FILE)).expanduser()
    if config_themes != _DEFAULT_THEMES_FILE:
        return config_themes
    # No explicit override: let a caller that changed $XDG_CONFIG_HOME at
    # runtime get the matching store instead of the import-time path.
    return Path(config_mod.user_config_dir()).expanduser() / "themes.json"


def _project_config_path(root) -> Path | None:
    if root is None:
        return None
    return Path(str(root)).expanduser() / ".pedacito" / "config.json"


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    """Atomically replace `path`; a failed write leaves the old file intact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fileio.write_bytes(path, text.encode("utf-8"))


# -------------------------------------------------------------- validation

def normalize_hex(value) -> str:
    """Return `value` as a lowercase ``#rrggbb`` string.

    Accepts the leading ``#`` optionally and expands 3-digit shorthand
    (``#abc`` -> ``#aabbcc``).  Anything else raises ``ValueError`` with a
    message naming the offending value.
    """
    if not isinstance(value, str):
        raise ValueError(f"color must be a hex string, got {type(value).__name__}")
    match = _HEX_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"invalid hex color {value!r}; expected #rgb or #rrggbb")
    digits = match.group(1).lower()
    if len(digits) == 3:
        digits = "".join(ch * 2 for ch in digits)
    return "#" + digits


def validate_theme(tokens) -> dict[str, str]:
    """Validate one complete palette and return normalized tokens.

    Every key in `THEME_KEYS` is required; unknown keys are rejected so a
    typo cannot silently disappear from a saved theme.
    """
    if not isinstance(tokens, Mapping):
        raise ValueError("a theme must be a mapping of ten color tokens")
    normal = {str(k).strip().lower(): v for k, v in tokens.items()}
    missing = [key for key in THEME_KEYS if key not in normal]
    if missing:
        raise ValueError("theme is missing color token(s): " + ", ".join(missing))
    unknown = sorted(key for key in normal if key not in THEME_KEYS)
    if unknown:
        raise ValueError("unknown theme color token(s): " + ", ".join(unknown))
    return {key: normalize_hex(normal[key]) for key in THEME_KEYS}


# ------------------------------------------------------ high-contrast transform

HC_TEXT_MIN_RATIO = 7.0      # WCAG AAA for text, against every surface
HC_BORDER_MIN_RATIO = 3.0    # WCAG non-text contrast for borders
_HC_TEXT_TOKENS = ("text", "muted", "accent", "success", "warning", "danger")
_HC_SURFACES = ("bg", "surface", "surface_alt")
# Surface lightness limits (HSL L).  Dark palettes push the surfaces toward
# black (caps); light palettes push them toward white (floors).  The 0.005
# slack absorbs 8-bit rounding so an already-clamped palette is a fixed point.
_HC_DARK_SURFACE_CAPS = {"bg": 0.02, "surface": 0.06, "surface_alt": 0.12}
_HC_LIGHT_SURFACE_FLOORS = {"bg": 0.98, "surface": 0.95, "surface_alt": 0.88}
_HC_LIGHTNESS_SLACK = 0.005
_HC_POLARITY_LUMINANCE = 0.179   # where black and white contrast equally


def relative_luminance(hex_str) -> float:
    """WCAG relative luminance of a ``#rrggbb`` color, 0.0 (black) to 1.0."""
    channels = []
    for value in hex_to_rgb(hex_str):
        c = value / 255
        channels.append(c / 12.92 if c <= 0.03928
                        else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast_ratio(a, b) -> float:
    """WCAG contrast ratio between two hex colors, 1.0 to 21.0."""
    hi, lo = sorted((relative_luminance(a), relative_luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _hls(hex_str) -> tuple[float, float, float]:
    r, g, b = (value / 255 for value in hex_to_rgb(hex_str))
    h, lightness, s = colorsys.rgb_to_hls(r, g, b)
    return h, lightness, s


def _from_hls(h: float, lightness: float, s: float) -> str:
    channels = colorsys.hls_to_rgb(h, min(1.0, max(0.0, lightness)), s)
    return "#" + "".join(f"{round(c * 255):02x}" for c in channels)


def _clamp_surface(color: str, *, cap: float | None = None,
                   floor: float | None = None) -> str:
    h, lightness, s = _hls(color)
    target = lightness
    if cap is not None and lightness > cap + _HC_LIGHTNESS_SLACK:
        target = cap
    if floor is not None and lightness < floor - _HC_LIGHTNESS_SLACK:
        target = floor
    return color if target == lightness else _from_hls(h, target, s)


def _meets(color: str, surfaces, ratio: float) -> bool:
    return min(contrast_ratio(color, surface) for surface in surfaces) >= ratio


def _push_lightness(color: str, surfaces, ratio: float, *,
                    lighter: bool) -> str:
    """The least HLS-lightness move (hue and saturation fixed) that makes
    `color` reach `ratio` against every surface.  Binary search on the rounded
    8-bit result, so the returned hex is itself guaranteed to comply."""
    if _meets(color, surfaces, ratio):
        return color
    h, lightness, s = _hls(color)
    end = 1.0 if lighter else 0.0
    end_color = _from_hls(h, end, s)
    if not _meets(end_color, surfaces, ratio):
        return "#ffffff" if lighter else "#000000"
    failing, passing = lightness, end
    for _ in range(48):
        mid = (failing + passing) / 2
        if _meets(_from_hls(h, mid, s), surfaces, ratio):
            passing = mid
        else:
            failing = mid
    return _from_hls(h, passing, s)


def to_high_contrast(tokens: Mapping[str, str]) -> dict[str, str]:
    """A WCAG AAA variant of any ten-token palette.

    The polarity comes from the `bg` relative luminance.  Surfaces are pushed
    toward black (dark) or white (light) until they pass a headroom limit, with
    their hue kept, which gives the text the most room.  Each text-like token
    (text, muted, accent, success, warning, danger) gets the smallest
    hue-preserving lightness step that reaches 7:1 against all three surfaces,
    and the border reaches 3:1.  A color that already complies is returned
    unchanged, so the high-contrast presets map to themselves.
    """
    clean = validate_theme(tokens)
    dark = relative_luminance(clean["bg"]) < _HC_POLARITY_LUMINANCE
    out = dict(clean)
    for key in _HC_SURFACES:
        if dark:
            out[key] = _clamp_surface(clean[key], cap=_HC_DARK_SURFACE_CAPS[key])
        else:
            out[key] = _clamp_surface(clean[key],
                                      floor=_HC_LIGHT_SURFACE_FLOORS[key])
    surfaces = [out[key] for key in _HC_SURFACES]
    for key in _HC_TEXT_TOKENS:
        out[key] = _push_lightness(clean[key], surfaces, HC_TEXT_MIN_RATIO,
                                   lighter=dark)
    out["border"] = _push_lightness(clean["border"], surfaces,
                                    HC_BORDER_MIN_RATIO, lighter=dark)
    return {key: out[key] for key in THEME_KEYS}


# ------------------------------------------------------ interaction roles

def _round_half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def _derive_from_hls(h: float, lightness: float, s: float) -> str:
    channels = colorsys.hls_to_rgb(h % 1.0, min(1.0, max(0.0, lightness)),
                                   min(1.0, max(0.0, s)))
    return "#" + "".join(f"{_round_half_up(c * 255):02x}" for c in channels)


def _derive_push_lightness(color: str, surfaces, ratio: float, *,
                           lighter: bool) -> str:
    if _meets(color, surfaces, ratio):
        return color
    h, lightness, s = _hls(color)
    steps = 2048
    end = steps if lighter else 0
    end_color = _derive_from_hls(h, end / steps, s)
    if not _meets(end_color, surfaces, ratio):
        return "#ffffff" if lighter else "#000000"
    failing = _round_half_up(lightness * steps)
    passing = end
    while abs(passing - failing) > 1:
        mid = (failing + passing) // 2
        if _meets(_derive_from_hls(h, mid / steps, s), surfaces, ratio):
            passing = mid
        else:
            failing = mid
    return _derive_from_hls(h, passing / steps, s)


def mix_hex(a: str, b: str, pct_a: float) -> str:
    """Linear sRGB mix: `pct_a`% of `a` with `100 - pct_a`% of `b`."""
    ra, ga, ba = hex_to_rgb(a)
    rb, gb, bb = hex_to_rgb(b)
    t = max(0.0, min(1.0, float(pct_a) / 100.0))
    r = _round_half_up(ra * t + rb * (1.0 - t))
    g = _round_half_up(ga * t + gb * (1.0 - t))
    bl = _round_half_up(ba * t + bb * (1.0 - t))
    return f"#{r:02x}{g:02x}{bl:02x}"


def pick_contrast_fg(bg_hex: str, dark_ink: str = "#111111",
                     light_ink: str = "#ffffff") -> str:
    """Pick whichever of `dark_ink` or `light_ink` has higher WCAG contrast."""
    d_ratio = contrast_ratio(dark_ink, bg_hex)
    l_ratio = contrast_ratio(light_ink, bg_hex)
    return dark_ink if d_ratio >= l_ratio else light_ink


def _hover_fill(fill: str, fg: str, pct: float, target: float) -> str:
    if relative_luminance(fg) > 0.5:
        cand = mix_hex("#000000", fill, pct)
        if contrast_ratio(cand, fg) >= target:
            return cand
        if relative_luminance(fill) < 0.02:
            alt = mix_hex("#ffffff", fill, pct)
            if contrast_ratio(alt, fg) >= target:
                return alt
    else:
        if relative_luminance(fill) < 0.72:
            cand = mix_hex("#ffffff", fill, pct)
            if contrast_ratio(cand, fg) >= target:
                return cand
        cand = mix_hex("#000000", fill, pct)
        if contrast_ratio(cand, fg) >= target:
            return cand
    return fill


def derive_theme_roles(tokens: Mapping[str, str], *,
                       high_contrast: bool = False) -> dict[str, str]:
    """Derive distinct interaction, status, focus, border, and ANSI roles
    from a ten-token palette using WCAG relative luminance."""
    t = validate_theme(tokens)
    bg_lum = relative_luminance(t["bg"])
    is_dark = bg_lum < _HC_POLARITY_LUMINANCE
    target = HC_TEXT_MIN_RATIO if high_contrast else 4.5
    dark_ink = ("#000000" if high_contrast
                else (t["bg"] if bg_lum < 0.012 else "#111111"))
    light_ink = "#ffffff"
    surfs = [t["bg"], t["surface"], t["surface_alt"]]

    accent_fg = pick_contrast_fg(t["accent"], dark_ink, light_ink)
    danger_fg = pick_contrast_fg(t["danger"], dark_ink, light_ink)
    accent_hover = _hover_fill(t["accent"], accent_fg, 16, target)
    accent_active = _hover_fill(t["accent"], accent_fg, 28, target)
    danger_hover = _hover_fill(t["danger"], danger_fg, 14, target)
    danger_active = _hover_fill(t["danger"], danger_fg, 26, target)

    if high_contrast:
        accent_soft = t["surface_alt"]
        hover_bg = t["surface_alt"]
        active_bg = t["surface_alt"]
    else:
        if is_dark:
            base_soft = t["surface"]
        else:
            bg_l = relative_luminance(t["bg"])
            sf_l = relative_luminance(t["surface"])
            base_soft = t["bg"] if bg_l > sf_l else t["surface"]
        pct = 20 if is_dark else 10
        accent_soft = mix_hex(t["accent"], base_soft, pct)
        while pct > 4 and contrast_ratio(t["text"], accent_soft) < target:
            pct -= 2
            accent_soft = mix_hex(t["accent"], base_soft, pct)

        hpct = 10
        hover_bg = mix_hex(t["accent"], t["surface_alt"], hpct)
        while hpct > 4 and min(
                contrast_ratio(t["text"], hover_bg),
                contrast_ratio(t["muted"], hover_bg)) < target:
            hpct -= 2
            hover_bg = mix_hex(t["accent"], t["surface_alt"], hpct)

        apct = 16
        active_bg = mix_hex(t["accent"], t["surface_alt"], apct)
        while apct > 6 and contrast_ratio(t["text"], active_bg) < target:
            apct -= 2
            active_bg = mix_hex(t["accent"], t["surface_alt"], apct)

    all_surfs = surfs + [accent_soft, hover_bg, active_bg]
    accent_text = _derive_push_lightness(t["accent"], all_surfs, target,
                                         lighter=is_dark)
    selected_fg = accent_text
    danger_text = _derive_push_lightness(t["danger"], surfs, target,
                                         lighter=is_dark)
    success_text = _derive_push_lightness(t["success"], surfs, target,
                                          lighter=is_dark)
    warning_text = _derive_push_lightness(t["warning"], surfs, target,
                                          lighter=is_dark)

    focus_ring = _derive_push_lightness(
        t["accent"], surfs, 4.55 if high_contrast else 3.05, lighter=is_dark)
    control_border = _derive_push_lightness(
        t["border"], surfs, 3.05, lighter=is_dark)
    line2 = _derive_push_lightness(
        mix_hex(t["text"], t["border"], 22), surfs, 3.05, lighter=is_dark)
    divider = t["border"]

    if high_contrast:
        btn_bg = t["surface_alt"]
        btn_hover = t["surface_alt"]
        btn_active = t["surface"]
    elif is_dark:
        btn_bg = mix_hex("#ffffff", t["surface_alt"], 7)
        btn_hover = hover_bg
        btn_active = active_bg
    else:
        btn_bg = mix_hex(t["surface"], t["bg"], 60)
        btn_hover = accent_soft
        btn_active = active_bg
    btn_border = control_border

    panel3 = (mix_hex(t["text"], t["surface_alt"], 6) if is_dark
              else mix_hex(t["border"], t["surface_alt"], 35))

    term_bg = t["bg"]
    term_text = t["text"]
    code_bg = t["surface"]
    add_bg = _derive_push_lightness(t["success"], ["#ffffff"], target,
                                    lighter=False)
    del_bg = _derive_push_lightness(t["danger"], ["#ffffff"], target,
                                    lighter=False)

    term_surfs = surfs + [term_bg]
    cyan_seed = "#39c5cf" if is_dark else "#0e7490"
    rep_seed = "#bc8cff" if is_dark else "#6d28d9"
    ansi4_seed = "#79c0ff" if is_dark else "#0969da"
    ansi5_seed = "#d2a8ff" if is_dark else "#8250df"
    ansi6_seed = "#56d4dd" if is_dark else "#007a78"

    cyan = _derive_push_lightness(cyan_seed, term_surfs, target,
                                  lighter=is_dark)
    rep = _derive_push_lightness(rep_seed, term_surfs, target,
                                 lighter=is_dark)
    ansi_4 = _derive_push_lightness(ansi4_seed, term_surfs, target,
                                    lighter=is_dark)
    ansi_5 = _derive_push_lightness(ansi5_seed, term_surfs, target,
                                    lighter=is_dark)
    ansi_6 = _derive_push_lightness(ansi6_seed, term_surfs, target,
                                    lighter=is_dark)

    return {
        "accent_fg": accent_fg,
        "danger_fg": danger_fg,
        "accent_hover": accent_hover,
        "accent_active": accent_active,
        "danger_hover": danger_hover,
        "danger_active": danger_active,
        "accent_soft": accent_soft,
        "selected_bg": accent_soft,
        "selected_fg": selected_fg,
        "hover_bg": hover_bg,
        "active_bg": active_bg,
        "accent_text": accent_text,
        "danger_text": danger_text,
        "success_text": success_text,
        "warning_text": warning_text,
        "focus_ring": focus_ring,
        "control_border": control_border,
        "line2": line2,
        "divider": divider,
        "btn_bg": btn_bg,
        "btn_hover": btn_hover,
        "btn_active": btn_active,
        "btn_border": btn_border,
        "panel3": panel3,
        "term_bg": term_bg,
        "term_text": term_text,
        "code_bg": code_bg,
        "add_bg": add_bg,
        "del_bg": del_bg,
        "cyan": cyan,
        "rep": rep,
        "ansi_0": t["muted"],
        "ansi_1": danger_text,
        "ansi_2": success_text,
        "ansi_3": warning_text,
        "ansi_4": ansi_4,
        "ansi_5": ansi_5,
        "ansi_6": ansi_6,
        "ansi_7": t["text"],
    }


def theme_css_properties(tokens: Mapping[str, str], *,
                         high_contrast: bool = False) -> dict[str, str]:
    """Complete CSS custom property map for a ten-token palette."""
    t = validate_theme(tokens)
    r = derive_theme_roles(t, high_contrast=high_contrast)
    return {
        "--bg": t["bg"],
        "--surface": t["surface"],
        "--surface-alt": t["surface_alt"],
        "--text": t["text"],
        "--muted": t["muted"],
        "--accent": t["accent"],
        "--border": t["border"],
        "--success": t["success"],
        "--warning": t["warning"],
        "--danger": t["danger"],
        "--panel": t["surface"],
        "--panel2": t["surface_alt"],
        "--panel3": r["panel3"],
        "--line": t["border"],
        "--line2": r["line2"],
        "--divider": r["divider"],
        "--control-border": r["control_border"],
        "--focus-ring": r["focus_ring"],
        "--soft": t["surface_alt"],
        "--ok": t["success"],
        "--err": t["danger"],
        "--warn": t["warning"],
        "--accent-soft": r["accent_soft"],
        "--selected-bg": r["selected_bg"],
        "--selected-fg": r["selected_fg"],
        "--hover-bg": r["hover_bg"],
        "--active-bg": r["active_bg"],
        "--accent-fg": r["accent_fg"],
        "--accent-hover": r["accent_hover"],
        "--accent-active": r["accent_active"],
        "--accent-text": r["accent_text"],
        "--danger-fg": r["danger_fg"],
        "--danger-hover": r["danger_hover"],
        "--danger-active": r["danger_active"],
        "--danger-text": r["danger_text"],
        "--success-text": r["success_text"],
        "--warning-text": r["warning_text"],
        "--btn-bg": r["btn_bg"],
        "--btn-hover": r["btn_hover"],
        "--btn-active": r["btn_active"],
        "--btn-border": r["btn_border"],
        "--cyan": r["cyan"],
        "--rep": r["rep"],
        "--add-bg": r["add_bg"],
        "--del-bg": r["del_bg"],
        "--term-bg": r["term_bg"],
        "--term-text": r["term_text"],
        "--code-bg": r["code_bg"],
        "--ansi-0": r["ansi_0"],
        "--ansi-1": r["ansi_1"],
        "--ansi-2": r["ansi_2"],
        "--ansi-3": r["ansi_3"],
        "--ansi-4": r["ansi_4"],
        "--ansi-5": r["ansi_5"],
        "--ansi-6": r["ansi_6"],
        "--ansi-7": r["ansi_7"],
    }


def audit_theme_contrast(tokens: Mapping[str, str], *,
                         high_contrast: bool = False) -> list[dict]:
    """Audit unrounded WCAG contrast ratios across text, interaction, focus,
    control-edge, status, and terminal roles."""
    t = validate_theme(tokens)
    r = derive_theme_roles(t, high_contrast=high_contrast)
    text_min = HC_TEXT_MIN_RATIO if high_contrast else 4.5
    ui_min = 3.0
    checks: list[tuple[str, str, str, float]] = []
    for surf in ("bg", "surface", "surface_alt"):
        for tok in ("text", "muted"):
            checks.append((f"{tok} on {surf}", t[tok], t[surf], text_min))
        checks.append((f"accent_text on {surf}", r["accent_text"], t[surf], text_min))
        checks.append((f"danger_text on {surf}", r["danger_text"], t[surf], text_min))
        checks.append((f"success_text on {surf}", r["success_text"], t[surf], text_min))
        checks.append((f"warning_text on {surf}", r["warning_text"], t[surf], text_min))
        checks.append((f"focus_ring on {surf}", r["focus_ring"], t[surf], ui_min))
        checks.append((f"control_border on {surf}", r["control_border"], t[surf], ui_min))
        checks.append((f"line2 on {surf}", r["line2"], t[surf], ui_min))
    checks.extend([
        ("accent_fg on accent", r["accent_fg"], t["accent"], text_min),
        ("accent_fg on accent_hover", r["accent_fg"], r["accent_hover"], text_min),
        ("accent_fg on accent_active", r["accent_fg"], r["accent_active"], text_min),
        ("danger_fg on danger", r["danger_fg"], t["danger"], text_min),
        ("danger_fg on danger_hover", r["danger_fg"], r["danger_hover"], text_min),
        ("danger_fg on danger_active", r["danger_fg"], r["danger_active"], text_min),
        ("text on selected_bg", t["text"], r["selected_bg"], text_min),
        ("selected_fg on selected_bg", r["selected_fg"], r["selected_bg"], text_min),
        ("text on hover_bg", t["text"], r["hover_bg"], text_min),
        ("text on active_bg", t["text"], r["active_bg"], text_min),
        ("text on btn_bg", t["text"], r["btn_bg"], text_min),
        ("text on btn_hover", t["text"], r["btn_hover"], text_min),
        ("white on add_bg", "#ffffff", r["add_bg"], text_min),
        ("white on del_bg", "#ffffff", r["del_bg"], text_min),
        ("cyan on term_bg", r["cyan"], r["term_bg"], text_min),
        ("rep on term_bg", r["rep"], r["term_bg"], text_min),
        ("ansi_4 on term_bg", r["ansi_4"], r["term_bg"], text_min),
        ("ansi_5 on term_bg", r["ansi_5"], r["term_bg"], text_min),
        ("ansi_6 on term_bg", r["ansi_6"], r["term_bg"], text_min),
    ])
    results = []
    for pair, fg, bg, min_ratio in checks:
        ratio = contrast_ratio(fg, bg)
        results.append({
            "pair": pair,
            "fg": fg,
            "bg": bg,
            "ratio": ratio,
            "min_ratio": min_ratio,
            "ok": ratio >= min_ratio,
        })
    return results


# ------------------------------------------------------------------- store

_STORE_LOCK = threading.RLock()


def _store_path() -> Path:
    return themes_path()


def _load_store() -> dict:
    data = _read_json(_store_path())
    raw = data.get("custom_themes", data.get("themes", data.get("custom", {})))
    custom: dict[str, dict[str, str]] = {}
    if isinstance(raw, dict):
        for name, tokens in raw.items():
            try:
                clean = validate_theme(tokens)
            except (ValueError, TypeError):
                continue        # a hand-edited bad entry must not break the app
            key = str(name).strip()
            if key and key.casefold() not in {n.casefold() for n in BUILTIN_THEMES}:
                custom[key] = clean
    active = data.get("active_theme", data.get("theme", DEFAULT_THEME))
    if not isinstance(active, str) or not active.strip():
        active = DEFAULT_THEME
    return {"active_theme": active.strip(), "custom_themes": custom,
            "high_contrast": data.get("high_contrast") is True}


def _save_store(store: dict) -> None:
    _write_json(_store_path(), {
        "active_theme": str(store.get("active_theme") or DEFAULT_THEME),
        "custom_themes": dict(store.get("custom_themes") or {}),
        "high_contrast": bool(store.get("high_contrast", False)),
    })


def high_contrast_enabled() -> bool:
    """Whether the shared high-contrast toggle is on (GUI and TUI)."""
    return bool(_load_store().get("high_contrast", False))


def set_high_contrast(on: bool) -> bool:
    """Persist the shared high-contrast toggle in `themes.json`.

    The load-modify-save runs under `_STORE_LOCK`, so rapid on/off toggles in
    one process land in call order and the last one always persists."""
    with _STORE_LOCK:
        store = _load_store()
        store["high_contrast"] = bool(on)
        _save_store(store)
    return bool(on)


def set_user_high_contrast(on: bool) -> bool:
    """The TUI's toggle: the shared `themes.json` flag plus `gui_high_contrast`
    in the user config, so the GUI shows the same palette. Raises OSError when
    the config cannot be written."""
    # Lazy: the GUI settings module is heavy and only needed to edit the file.
    from .gui import settings as gui_settings
    with _STORE_LOCK:
        value = set_high_contrast(on)
        path = Path(config_mod.USER_CONFIG).expanduser()
        created = not path.exists()
        text = (config_mod.TEMPLATE if created
                else path.read_text(encoding="utf-8-sig"))
        new_text = gui_settings.set_values(text, {"gui_high_contrast": value})
        path.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(path, new_text.encode("utf-8"))
    return value


def _find_name(name: str, names) -> str | None:
    """Exact match first, then a case-insensitive one."""
    wanted = str(name or "").strip()
    if not wanted:
        return None
    if wanted in names:
        return wanted
    folded = wanted.casefold()
    for candidate in names:
        if candidate.casefold() == folded:
            return candidate
    return None


def _project_theme_name(root) -> str | None:
    path = _project_config_path(root)
    if path is None:
        return None
    data = _read_json(path)
    for key in _PROJECT_OVERRIDE_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    nested = data.get("pedacito")
    if isinstance(nested, dict):
        for key in _PROJECT_OVERRIDE_KEYS:
            value = nested.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _merged(store: dict) -> dict[str, dict[str, str]]:
    themes = {name: dict(tokens) for name, tokens in BUILTIN_THEMES.items()}
    builtin_folded = {name.casefold() for name in BUILTIN_THEMES}
    for name, tokens in (store.get("custom_themes") or {}).items():
        if name.casefold() not in builtin_folded:
            themes[name] = dict(tokens)
    return themes


def _active_name(store: dict, root=None, themes=None) -> str:
    themes = themes or _merged(store)
    project = _project_theme_name(root)
    if project:
        match = _find_name(project, themes)
        if match:
            return match
    match = _find_name(str(store.get("active_theme") or DEFAULT_THEME), themes)
    return match or DEFAULT_THEME


def list_themes(root=None) -> dict:
    """All built-in and custom palettes plus the resolved active theme.

    Returns ``{"themes": {name: tokens}, "active_theme": name,
    "builtin_names": [...], "custom_names": [...]}``.  `root` only affects
    the active theme: a valid `.pedacito/config.json` override wins there.
    """
    store = _load_store()
    themes = _merged(store)
    custom = [name for name in store.get("custom_themes", {})
              if name in themes]
    # Package themes are inert JSON token maps; no package Python is imported.
    try:
        from . import packages as packages_mod
        roots = [None]
        if root is not None:
            roots.append(Path(root) / ".pedacito" / "packages")
        for package_root in roots:
            for asset in packages_mod.package_asset_paths(
                    "themes", root=package_root):
                files = ([asset] if asset.is_file() else
                         sorted(asset.glob("*.json")) if asset.is_dir() else [])
                for path in files:
                    try:
                        payload = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    entries = payload if "tokens" not in payload else {
                        str(payload.get("name") or path.stem): payload["tokens"]}
                    for name, tokens in entries.items():
                        key = str(name).strip()
                        if not key or key.casefold() in {
                                n.casefold() for n in BUILTIN_THEMES}:
                            continue
                        try:
                            themes[key] = validate_theme(tokens)
                            custom.append(key)
                        except (TypeError, ValueError):
                            continue
    except (OSError, ValueError):
        pass
    custom = sorted(set(custom))
    return {
        "themes": themes,
        "active_theme": _active_name(store, root, themes),
        "builtin_names": list(BUILTIN_THEMES),
        "custom_names": custom,
        "project_theme": _project_theme_name(root),
        "high_contrast": bool(store.get("high_contrast", False)),
    }


def get_active_theme_name(root=None) -> str:
    """The active theme's name, project override first."""
    return list_themes(root)["active_theme"]


def get_active_theme(root=None) -> dict[str, str]:
    """The active palette as a fresh ten-token dict.  With the shared
    high-contrast toggle on, the WCAG AAA transform is applied first."""
    data = list_themes(root)
    tokens = dict(data["themes"][data["active_theme"]])
    return to_high_contrast(tokens) if data.get("high_contrast") else tokens


def _validate_theme_name(name: str, themes) -> str:
    cleaned = str(name or "").strip()
    if not cleaned:
        raise ValueError("theme name is required")
    if len(cleaned) > 64:
        raise ValueError("theme name must be 64 characters or fewer")
    if _BAD_NAME_RE.search(cleaned):
        raise ValueError("theme name cannot contain control characters")
    match = _find_name(cleaned, themes)
    if match and match in BUILTIN_THEMES:
        raise ValueError(f"{match!r} is a built-in theme and cannot be overwritten")
    return match or cleaned


def set_active_theme(name: str, root=None) -> dict[str, str]:
    """Select `name` globally, or update a project's own override.

    When `root` has `.pedacito/config.json` with a theme key, only that
    project override changes.  Otherwise the global store is updated.  The
    selected palette is returned.  Unknown names raise ``ValueError``.
    """
    with _STORE_LOCK:
        store = _load_store()
        themes = _merged(store)
        match = _find_name(name, themes)
        if not match:
            raise ValueError(f"unknown theme {name!r}. Available: "
                             + ", ".join(themes))
        if _project_theme_name(root):
            set_project_theme(match, root)
        else:
            store["active_theme"] = match
            _save_store(store)
    return dict(themes[match])


def save_custom_theme(name: str, tokens, root=None) -> dict[str, str]:
    """Validate and persist a custom palette; returns its normalized tokens.

    Built-in names are reserved.  `root` is accepted for symmetry with the
    project-aware helpers; custom themes are always global so they can be
    reused across projects.
    """
    del root
    with _STORE_LOCK:
        store = _load_store()
        themes = _merged(store)
        clean_name = _validate_theme_name(name, themes)
        clean = validate_theme(tokens)
        store.setdefault("custom_themes", {})[clean_name] = clean
        _save_store(store)
    return dict(clean)


def delete_custom_theme(name: str) -> bool:
    """Delete a custom theme.  Built-in presets and unknown names return False."""
    wanted = str(name or "").strip()
    if not wanted:
        return False
    if _find_name(wanted, BUILTIN_THEMES):
        return False
    with _STORE_LOCK:
        store = _load_store()
        custom = store.get("custom_themes") or {}
        match = _find_name(wanted, custom)
        if not match:
            return False
        del custom[match]
        if str(store.get("active_theme", "")).casefold() == match.casefold():
            store["active_theme"] = DEFAULT_THEME
        _save_store(store)
    return True


def set_project_theme(name: str, root) -> dict[str, str]:
    """Pin a theme to one project in `<root>/.pedacito/config.json`."""
    if root is None:
        raise ValueError("a project root is required")
    path = _project_config_path(root)
    if path is None:
        raise ValueError("a project root is required")
    store = _load_store()
    themes = _merged(store)
    match = _find_name(name, themes)
    if not match:
        raise ValueError(f"unknown theme {name!r}. Available: "
                         + ", ".join(themes))
    data = _read_json(path)
    key = next((k for k in _PROJECT_OVERRIDE_KEYS
                if isinstance(data.get(k), str) and data.get(k)), "theme")
    data[key] = match
    _write_json(path, data)
    return dict(themes[match])


def clear_project_theme(root) -> bool:
    """Remove a project's theme override.  True when a key was removed."""
    path = _project_config_path(root)
    if path is None or not path.is_file():
        return False
    data = _read_json(path)
    changed = False
    for key in _PROJECT_OVERRIDE_KEYS:
        if key in data:
            data.pop(key, None)
            changed = True
    nested = data.get("pedacito")
    if isinstance(nested, dict):
        for key in _PROJECT_OVERRIDE_KEYS:
            if key in nested:
                nested.pop(key, None)
                changed = True
    if changed:
        _write_json(path, data)
    return changed


# -------------------------------------------------------------------- ANSI

def hex_to_rgb(hex_str) -> tuple[int, int, int]:
    """``#abc`` / ``#aabbcc`` -> ``(r, g, b)``."""
    value = normalize_hex(hex_str)[1:]
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def nearest_ansi256(hex_str) -> int:
    """The closest xterm-256 palette index (6x6x6 cube or gray ramp)."""
    r, g, b = hex_to_rgb(hex_str)
    levels = (0, 95, 135, 175, 215, 255)
    best_index, best_distance = 16, 1 << 30
    for ri, rv in enumerate(levels):
        for gi, gv in enumerate(levels):
            for bi, bv in enumerate(levels):
                distance = (r - rv) ** 2 + (g - gv) ** 2 + (b - bv) ** 2
                if distance < best_distance:
                    best_distance = distance
                    best_index = 16 + 36 * ri + 6 * gi + bi
    for i in range(24):
        value = 8 + i * 10
        distance = (r - value) ** 2 + (g - value) ** 2 + (b - value) ** 2
        if distance < best_distance:
            best_distance = distance
            best_index = 232 + i
    return best_index


def supports_truecolor(environ=None) -> bool:
    """True when the terminal advertises 24-bit color via COLORTERM/TERM."""
    env = os.environ if environ is None else environ
    colorterm = str(env.get("COLORTERM") or "").lower()
    term = str(env.get("TERM") or "").lower()
    return (colorterm in ("truecolor", "24bit")
            or "truecolor" in term or "24bit" in term
            or "direct" in term)


def ansi_fg(hex_str, truecolor=True) -> str:
    """A foreground SGR sequence.

    `truecolor=True` emits ``\\x1b[38;2;R;G;Bm``; ``False`` emits the nearest
    ``\\x1b[38;5;Nm``.  Pass ``None`` to detect support from the environment.
    """
    if truecolor is None:
        truecolor = supports_truecolor()
    if truecolor:
        r, g, b = hex_to_rgb(hex_str)
        return f"\x1b[38;2;{r};{g};{b}m"
    return f"\x1b[38;5;{nearest_ansi256(hex_str)}m"


def ansi_bg(hex_str, truecolor=True) -> str:
    """A background SGR sequence; same truecolor/256-color rule as ansi_fg."""
    if truecolor is None:
        truecolor = supports_truecolor()
    if truecolor:
        r, g, b = hex_to_rgb(hex_str)
        return f"\x1b[48;2;{r};{g};{b}m"
    return f"\x1b[48;5;{nearest_ansi256(hex_str)}m"


def style_text(text, fg=None, bg=None, bold=False, truecolor=True) -> str:
    """Wrap `text` in the requested SGR styles.

    `NO_COLOR` (set to a non-empty value) disables styling entirely, as does
    an empty style request.  The caller decides when the terminal supports
    color; this function never adds escapes for an unstyled call.
    """
    if os.environ.get("NO_COLOR"):
        return str(text)
    codes: list[str] = []
    if bold:
        codes.append("\x1b[1m")
    if fg:
        codes.append(ansi_fg(fg, truecolor=truecolor))
    if bg:
        codes.append(ansi_bg(bg, truecolor=truecolor))
    if not codes:
        return str(text)
    return "".join(codes) + str(text) + "\x1b[0m"
