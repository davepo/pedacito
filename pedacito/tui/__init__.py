# ruff: noqa: F401
"""`pedacito tui`: a zero-dependency ANSI split-screen terminal UI.

The TUI keeps the same warm index/session as `pedacito chat`, but paints a
four-zone screen instead of a scrolling REPL:

    +--------------------------------------------------------------+
    | 1. header: project, profile/model, calibration, routing, git  |
    +------------------------------------+-------------------------+
    | 2. transcript, diffs and answers    | live activity / plan    |
    +------------------------------------+-------------------------+
    | 3. telemetry: context meter, burn rate, speed, cache, model   |
    +--------------------------------------------------------------+
    | 4. prompt: pdc tui (profile) >                                |
    +--------------------------------------------------------------+

Only the standard library is used. POSIX terminals enter the alternate
screen; Windows console handles get ENABLE_VIRTUAL_TERMINAL_PROCESSING via
`ctypes`. The same engine also runs headless (a non-TTY stdin or `--headless`)
so tests can feed a scripted stream and assert on complete frames without a
PTY. Every task runs on a worker thread while a 150 ms watcher tails the
active `.pedacito/events/*.jsonl` log and the client's telemetry, repainting
under a lock.

Slash commands mirror `pedacito chat` and add the TUI-specific panes:
`/help`, `/status` (`/telemetry`), `/auto`, `/plan`, `/consolidate`
(`/compact`), `/profile`, `/auto-route`, `/think`, `/apply`, `/verify`,
`/skills`, `/skill NAME`, `/memory`, `/procs`, `/diff`, `/checkpoints`, `/undo`, `/checkout`,
`/run`, `/fix`, `/update`, `/reset`, `/sidebar`, `/clear`, and `/quit`
(`/exit`)."""

from __future__ import annotations

# Imported collaborators stay visible on the package exactly as they were on
# the old monolithic module, so existing monkeypatches of ``pedacito.tui.os``,
# ``pedacito.tui.loop`` and friends keep resolving live.
import codecs
import copy
import json
import os
import re
import shutil
import signal
import sys
import textwrap
import threading
import time
from pathlib import Path

from .. import checkpoints as checkpoints_mod
from .. import events as events_mod
from .. import gitinfo
from .. import gitops
from .. import i18n
from .. import index as index_mod
from .. import llm as llm_mod
from .. import loop
from .. import memory as memory_mod
from .. import modelcard
from .. import processes
from .. import profiles as profiles_mod
from .. import prompts as prompts_mod
from .. import roles as roles_mod
from .. import runner as runner_mod
from .. import safety
from .. import security
from .. import select as select_mod
from .. import servers as servers_mod
from .. import skills as skills_mod
from .. import testsel
from .. import themes as themes_mod
from .. import update as update_mod
from .. import workspace
from ..agent import Agent
from ..config import Config
from ..llm import LLMClient, LLMError

from .common import (  # noqa: F401  (compatibility re-exports)
    MAX_PROMPT_ROWS, _ALT_SCREEN_OFF, _ALT_SCREEN_ON, _ANSI_RE,
    _AT_TOKEN_RE, _CLEAR, _FILES_LIMIT, _HIDE_CURSOR, _HOME,
    _KNOWN_KEYS, _MAP_FILE_LIMIT, _MAP_SYMBOL_KINDS, _MAP_SYMBOL_LIMIT,
    _MOUSE_SGR_OFF, _MOUSE_SGR_ON, _PASTE_END, _PASTE_START,
    _PICKER_IMAGE_EXTS, _PLAN_RE, _SGR_MOUSE_RE, _SHOW_CURSOR,
    _SLASH_COMMANDS, _SWAP_ARROW, _SYNC_OFF, _SYNC_ON, _TAB_PREFIX,
    _TERM_CONTROL_RE, _TERM_ESCAPE_RE, _TOOL_CARD_ID_RE, _active_label,
    _as_float, _as_int, _compact_tokens, _display_width, _fit,
    _headless_rows, _isatty, _meter, _screen_size, _truncate_visible,
    _untrusted_text, enable_vt_mode
)
from .diff import (  # noqa: F401
    format_unified_diff, style_unified_diff_line
)
from .input import (  # noqa: F401
    _fuzzy_subsequence_score, _windows_key_sequence, extract_at_query,
    fuzzy_rank_picker_candidates, parse_escape_sequence
)
from .commands import (  # noqa: F401
    HELP_TEXT, HELP_TEXT_ES, KEYS_TEXT, KEYS_TEXT_ES, help_text,
    keys_text
)
from .session import TuiSession, run_tui  # noqa: F401

__all__ = ['TuiSession', 'enable_vt_mode', 'parse_escape_sequence', 'run_tui', 'HELP_TEXT', 'KEYS_TEXT', 'style_unified_diff_line', 'format_unified_diff', 'fuzzy_rank_picker_candidates', 'extract_at_query']
