"""Filesystem locations and project config discovery for Pedacito.

Split out of the single-module `pedacito.config` in WP-5001A. Every name is
re-exported from `pedacito.config`, so existing imports keep working.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _live_config():
    """The `pedacito.config` package, resolved lazily for monkeypatch parity."""
    import pedacito.config as _cfg_pkg
    return _cfg_pkg


def _is_windows() -> bool:
    """True on Windows, including a Linux test that simulates win32."""
    return os.name == "nt" or sys.platform == "win32"


def _selected_instance():
    """Frozen non-personal instance identity, if one is selected.

    The resolver is stdlib-only and fail-closed; importing it here keeps the
    instance identity frozen before config constants are built.  Personal
    (unselected) lookups stay environment-dynamic for XDG/HOME parity.
    """
    from .. import instances as _instances
    return _instances.active_instance_for_paths()


def _user_config_dir() -> Path:
    """%APPDATA%\\pedacito on Windows, $XDG_CONFIG_HOME/pedacito (or
    ~/.config/pedacito) elsewhere; the instance config dir when selected."""
    selected = _selected_instance()
    if selected is not None:
        return selected.config_dir
    if _is_windows():
        base = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
        return Path(base) / "pedacito"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "pedacito"


def user_config_dir() -> Path:
    """Public spelling of the per-user config directory.

    `themes.py` and the GUI handlers use this instead of copying the XDG /
    APPDATA rules, so `themes.json` always lives beside `config.toml`.
    """
    return _user_config_dir()


def _user_state_dir() -> Path:
    """Per-user state that is not tied to a project (session logs and chat
    threads opened with no folder): $XDG_STATE_HOME/pedacito on Linux/macOS
    (or ~/.local/state/pedacito), %LOCALAPPDATA%\\pedacito on Windows; the
    instance state dir when an instance is selected."""
    selected = _selected_instance()
    if selected is not None:
        return selected.state_dir
    if _is_windows():
        base = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        return Path(base) / "pedacito"
    return Path(os.environ.get("XDG_STATE_HOME")
                or Path.home() / ".local" / "state") / "pedacito"


USER_CONFIG = _user_config_dir() / "config.toml"


# Unified theme store: custom palettes and the globally selected theme.  The
# GUI's Theme Manager and the TUI's `/theme` command both read this file.
USER_THEMES = _user_config_dir() / "themes.json"


# Optional per-project state config.  A theme override lives under
# `{"theme": "name"}`; other projects may keep unrelated keys there.
PROJECT_STATE_CONFIG = Path(".pedacito") / "config.json"


USER_STATE_DIR = _user_state_dir()


PROJECT_CONFIG_NAMES = (".pedacito.toml", "pedacito.toml")


def xdg_shadow_note() -> str:
    """A line naming the user config `XDG_CONFIG_HOME` made pedacito ignore.

    The XDG spec says `$XDG_CONFIG_HOME` REPLACES `~/.config`, so setting it
    moves the whole tree -- and a user who edits `~/.config/pedacito/
    config.toml` after that is editing a file pedacito never opens. `profiles`
    then prints an empty table with no reason, which reads as "my config is
    broken" rather than "the config lives somewhere else now". Empty when
    nothing is shadowed."""
    if _selected_instance() is not None:
        return ""
    if os.name == "nt" or not os.environ.get("XDG_CONFIG_HOME"):
        return ""
    home_cfg = Path.home() / ".config" / "pedacito" / "config.toml"
    if home_cfg == _live_config().USER_CONFIG or not home_cfg.exists():
        return ""
    return (f"  note: {home_cfg} exists but is NOT read -- XDG_CONFIG_HOME is "
            f"set to {os.environ.get('XDG_CONFIG_HOME')!r}, and by the XDG "
            f"spec that replaces ~/.config. Profiles belong in "
            f"{_live_config().USER_CONFIG}.")


def find_project_config(root: Path) -> Path | None:
    """Locate a project-level config file under `root`, if one exists."""
    for name in _live_config().PROJECT_CONFIG_NAMES:
        p = root / name
        if p.exists():
            return p
    p = root / ".pedacito" / "config.toml"
    return p if p.exists() else None


def is_project_config_path(path: Path) -> bool:
    """Whether `path` is where `load` would read a PROJECT config: one of the
    PROJECT_CONFIG_NAMES, or a `<proj>/.pedacito/config.toml` state-dir file.
    The user's own config.toml is compared against (not excluded by) the
    state-dir shape, so it keeps the user starter even if the user config
    dir were ever named `.pedacito`."""
    p = Path(path)
    if p.name in _live_config().PROJECT_CONFIG_NAMES:
        return True
    if p.parent.name == ".pedacito":
        return p.resolve() != (_user_config_dir() / "config.toml").resolve()
    return False
