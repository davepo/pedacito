"""One split-screen session; composes the input, render and command mixins."""
from __future__ import annotations

import codecs
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from .. import events as events_mod
from .. import i18n
from .. import index as index_mod
from .. import loop
from .. import security
from .. import themes as themes_mod
from .. import update as update_mod
from .. import workspace
from .. import agent as agent_mod
from .. import config as config_mod
from .. import llm as llm_mod
from .common import _ALT_SCREEN_OFF, _ALT_SCREEN_ON, _MOUSE_SGR_ON, _SWAP_ARROW, _as_float, _as_int, _isatty, _safe_glyph, _screen_size, _untrusted_text, enable_vt_mode, screen_reader_requested
from .commands import CommandsMixin
from .input import InputMixin, _fuzzy_subsequence_score
from .render import RenderMixin

# The session this TUI process starts in. Other sessions are identified by
# their SessionStore id and may be opened from the Ctrl+K switcher.
TUI_DEFAULT_SESSION_ID = "tui-current"
SWITCHER_MAX_ROWS = 60
# How often an open live /diff pane re-reads the working tree while idle.
DIFF_PANE_REFRESH_S = 2.0
# F-02: persistent command history lives at <root>/.pedacito/tui_history.
TUI_HISTORY_PATH = ".pedacito" / Path("tui_history")
TUI_HISTORY_MAX = 500


class _TuiSignalExit(SystemExit):
    """TUI-06: a headless session was stopped by SIGTERM/SIGINT.

    Raised from the signal handler so `run()`'s `finally` runs `close()`
    (which releases `<root>/.pedacito/run.lock`) instead of the process
    dying mid-`readline` and leaving the lock naming a dead pid.
    """

    def __init__(self, signum: int):
        self.signum = int(signum or 0)
        super().__init__(128 + self.signum)


def run_tui(root: Path, cfg: config_mod.Config, *, initial_task: str = "",
            initial_images: list[dict] | None = None,
            headless: bool = False, stdin=None, stdout=None,
            client=None, apply: bool = True, lang: str | None = None,
            screen_reader: bool | None = None) -> int:
    """Entry point for `pedacito tui`; returns the process exit code.

    `headless=True`, or any non-TTY stdin, reads commands from `stdin` and
    writes complete plain-text frames to `stdout`. This is the deterministic
    path exercised on Linux and Windows CI without a real PTY. `screen_reader`
    (None = from ACCESSIBLE, PEDACITO_SCREEN_READER or the config) selects the
    linear screen-reader output instead of frames.
    """
    # Resolve through the package so a test or caller that replaces
    # ``pedacito.tui.TuiSession`` keeps steering the entry point, exactly as
    # the old single-module function did.
    from . import TuiSession as session_cls
    session = session_cls(root, cfg, client=client, apply=apply,
                          headless=headless, stdin=stdin, stdout=stdout,
                          initial_task=initial_task,
                          initial_images=initial_images, lang=lang,
                          screen_reader=screen_reader)
    return session.run()


class TuiSession(InputMixin, RenderMixin, CommandsMixin):
    """One split-screen session.

    The constructor is deliberately side-effect-light: it installs the live
    event listener and permission broker, but connects to no model and builds
    no index. Those happen lazily on the first plain-text task. Headless
    callers can pass width/height to make frames byte-for-byte deterministic.
    """

    # --- state -------------------------------------------------------------
    def __init__(self, root, cfg: config_mod.Config | None = None, client=None, *,
                 agent=None, idx=None,
                 apply: bool = True, headless: bool | None = None,
                 stdin=None, stdout=None, initial_task: str = "",
                 initial_images: list[dict] | None = None,
                 width: int | None = None, height: int | None = None,
                 color: bool | None = None, sidebar: bool = True,
                 lang: str | None = None,
                 screen_reader: bool | None = None):
        self.root = Path(str(root)).expanduser().resolve()
        self.cfg = cfg if cfg is not None else config_mod.Config()
        # Unified composer (WP-8007): plain text defaults to auto-route; an
        # explicit mode pins it. `_last_route` feeds the ask -> task/auto
        # escalation guard, and `/chat-mode` cycles the mode pill.
        mode = str(getattr(self.cfg, "unified_chat_default_mode", "auto-route")
                   or "auto-route").strip().lower()
        self.chat_mode = mode if mode in (
            "auto-route", "ask", "task", "auto", "plan") else "auto-route"
        self._last_route = ""
        self._active_plan_path: Path | None = None
        self._permission_mode_before_plan = str(
            getattr(self.cfg, "_permission_mode_before_plan", "") or "ask")
        self.lang = i18n.detect_lang(lang, self.cfg)
        i18n.set_current_lang(self.lang)
        # The active palette is shared with the GUI. Loading is tolerant:
        # a hand-edited themes.json can never stop the session from opening.
        try:
            self.theme_name = themes_mod.get_active_theme_name(self.root)
            self.theme = themes_mod.get_active_theme(self.root)
        except Exception:
            self.theme_name = themes_mod.DEFAULT_THEME
            self.theme = dict(themes_mod.BUILTIN_THEMES[themes_mod.DEFAULT_THEME])
        self.client = client
        self.agent = agent
        self.idx = idx
        self.apply = bool(apply)
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.initial_task = str(initial_task or "")
        self.width = int(width) if width else None
        self._pinned_width = self.width
        self.height = int(height) if height else None
        self.screen_reader = (screen_reader_requested(self.cfg)
                              if screen_reader is None else bool(screen_reader))
        if self.screen_reader:
            # Line-based input keeps the terminal in cooked mode: no alternate
            # screen, raw keys or cursor movement for a screen reader to read.
            headless = True
        if headless is None:
            headless = not _isatty(self.stdin)
        self.headless = bool(headless) or not _isatty(self.stdin)
        if color is None:
            color = not self.headless
        self._color_requested = bool(color)
        self.color = self._color_requested and not self.screen_reader
        self.sidebar = bool(sidebar)
        self.sidebar_available = True

        self.transcript: list[tuple[str, str]] = []
        self.activity: list[str] = []
        self.modified: list[str] = []
        # Prompt editing and viewport state. scroll_offset == 0 is pinned to
        # the live bottom; positive values mean "N wrapped lines back".
        self.input_buf = ""
        self.cursor_pos = 0
        self.command_history: list[str] = []
        self._history_pos = 0
        self._history_draft = ""
        self._load_tui_history()
        self.scroll_offset = 0
        self.sidebar_scroll_offset = 0
        self.sidebar_tab = "all"
        self.mouse_sgr = False
        self._last_mouse_col = 0
        self._last_mouse_row = 0
        self.tool_cards: list[dict] = []
        self._tool_call_starts: dict[str, tuple[float, int]] = {}
        self._last_step_t = time.monotonic()
        self.picker_open = False
        self.picker_query = ""
        self.picker_items: list[dict] = []
        self.picker_index = 0
        self._picker_dismissed_at: int | None = None
        self._picker_candidates_cache: tuple[float, list[dict]] | None = None
        self._current_task_text = ""
        self._tests_not_run_flag = False
        self._tests_ran_flag = False
        self._prompt_view_start = 0
        self._prompt_line_offset = 0
        self._preferred_col: int | None = None
        self._raw_buf = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._old_termios = None
        self._raw_mode = False
        self._last_render_scroll_total = 0
        self._scroll_seen_total = 0
        self._scroll_seen_width = 0
        self.folds = 0
        self.resume_context = ""
        # The last failed /run result, kept so /fix can turn the exact
        # command, exit code and traceback into a repair task. `last_traceback`
        # is the same text a scripted caller would display.
        self.last_run_failure: dict | None = None
        self.last_traceback = ""
        # Explicit session pins added with `/pin add`. They ride every Task
        # and Auto prompt through cfg._pinned_refs, independently of the
        # prompt's own @file/@symbol mentions.
        self.pins: list[str] = []
        self.pending_images: list[dict] = list(initial_images or ())
        # Busy-session prompt queue (WP-5403): follow-up prompts parked while a
        # task runs, then auto-fired in order once it finishes cleanly. Items
        # are {"id", "text", "mode", "created_at"} (mode: "task" | "auto").
        self._prompt_queue: list[dict] = []
        self.last_telemetry: dict = {}
        self._event_prompt = 0
        self._event_completion = 0
        self._event_speed = 0.0
        self._event_session_prompt = 0
        self._event_session_completion = 0
        self._event_cached = 0
        self._event_cost = 0.0
        self._event_active = ""
        self._context_override: int | None = None
        self._prompt_banner = ""
        # Compact live stream indicator, updated by `llm_stream` events and
        # shown before the prompt while a reply is being generated:
        # "[thinking... 412 tok | 38.4 tok/s]".
        self._stream_status = ""
        self._stream_phase = ""
        self._dirty = True
        self._quit = False
        self._closed = False
        self._running = False
        self._write_lock = threading.RLock()
        self._input_lock = threading.Lock()
        # Per-prompt cancel flag: set when the main loop catches Ctrl+C during a
        # task, so a worker blocked in `_read_answer_line()` abandons its stdin
        # read instead of competing with `_run_interactive()` (SEC-04).
        self._perm_cancel = threading.Event()
        self._terminal_ready = False
        self._old_signals: dict = {}
        self._event_path: Path | None = None
        self._event_offset = 0
        self._recent_events: dict[tuple, float] = {}
        self._last_telemetry_key: tuple = ()
        self._headless_sent = 0
        self._headless_activity_sent = 0
        self._headless_telemetry = ""
        # Slash commands piped on stdin while a task waits on a prompt: run
        # in order once the task finishes (see input._read_headless_answer).
        self._headless_pending: list[str] = []
        # Security notices already printed in this session (fingerprints and
        # unignored-file keys), so a run does not repeat the same warning.
        self._security_notified: set[str] = set()
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._git_cache: tuple[float, dict] = (0.0, {})
        self._session_allows: set[str] = set()
        self._external_write_allows: set[str] = set()
        self._local_service_allows: set[str] = set()
        self._local_service_ports: set[int] = set()
        # Ctrl+K fuzzy session switcher: each session's unsent prompt, cursor
        # and transcript scroll, keyed by session id, plus the overlay state.
        self._active_session_id = TUI_DEFAULT_SESSION_ID
        self._session_ui_state: dict[str, dict] = {}
        self._switcher_open = False
        self._switcher_query = ""
        self._switcher_index = 0
        self._switcher_items: list[dict] = []
        # CORE-05: one durable SessionStore session per TUI session, mirroring
        # every user/assistant turn so `pdc tree` / `/resume` / the GUI sidebar
        # see TUI conversations (instead of a RAM-only transcript lost on exit).
        self._session_store = None
        self._store_sid = ""
        self._store_title = ""
        # Ephemeral /btw side-question overlay: never written to the transcript,
        # SessionStore or the coding prompt. `_btw_seq` discards stale answers
        # after /btw clear or a newer question.
        self.btw_open = False
        self.btw_unread = False
        self.btw_question = ""
        self.btw_answer = ""
        self.btw_busy = False
        self._btw_seq = 0
        # Ephemeral /how help overlay: same zero-transcript contract as /btw.
        self.how_open = False
        self.how_question = ""
        self.how_answer = ""
        self.how_busy = False
        self._how_seq = 0
        # Live fullscreen /diff pane (right split column, width >= 100).
        self.diff_pane_open = False
        self.diff_pane_lines: list[str] = []
        self.diff_pane_scroll = 0
        self.diff_pane_stamp = 0.0
        # The last non-empty line submitted, restored into the editor by Esc.
        self._last_sent_input = ""
        self._perm_waiting = False
        get_hook = getattr(security, "permission_handler", None)
        try:
            self._prev_permission_hook = get_hook() if callable(get_hook) else None
        except Exception:
            self._prev_permission_hook = None

        self.elog = events_mod.get(self.root, self.cfg)
        self._listener = self._on_event
        try:
            self.elog.listeners.append(self._listener)
        except Exception:
            pass
        self._init_event_tail()
        self.install_permission_handler()
        # Quiet release check on a daemon thread (pedacito.update): never
        # delays startup by a network round-trip; silent when offline or
        # opted out (check_for_updates = false).
        self.update_info: dict | None = None
        self._update_thread = update_mod.check_for_update_async(
            self.cfg, on_done=self._note_update)

    @property
    def profile(self) -> str:
        return str(getattr(self.cfg, "active_profile", "") or "default")

    @property
    def pinned(self) -> list[str]:
        """Canonical session pin references (the `/pin list` contents)."""
        return list(self.pins)

    @property
    def interactive(self) -> bool:
        return not self.headless

    def _size(self) -> tuple[int, int]:
        if self.width and self.height:
            return self.width, self.height
        columns, lines = _screen_size()
        return self.width or columns, self.height or lines

    def set_size(self, width: int, height: int) -> None:
        """Pin the frame size (tests) or nudge it after a resize event."""
        self.width = max(40, int(width))
        self.height = max(12, int(height))
        self._dirty = True

    # --- theme -------------------------------------------------------------
    def _colors_on(self) -> bool:
        """ANSI styling needs an interactive color terminal and no NO_COLOR."""
        return bool(self.color) and not os.environ.get("NO_COLOR")

    def _style(self, text: str, token: str | None = None, *,
               fg: str | None = None, bold: bool = False) -> str:
        """Paint `text` with one token from the active shared palette."""
        if not self._colors_on():
            return text
        color = fg or self.theme.get(token or "")
        if not color:
            return text
        return themes_mod.style_text(text, fg=color, bold=bold)

    def _reload_theme(self) -> None:
        try:
            self.theme_name = themes_mod.get_active_theme_name(self.root)
            self.theme = themes_mod.get_active_theme(self.root)
        except Exception:
            self.theme_name = themes_mod.DEFAULT_THEME
            self.theme = dict(themes_mod.BUILTIN_THEMES[themes_mod.DEFAULT_THEME])
        self._dirty = True

    # --- durable SessionStore mirror + command history (CORE-05 / F-02) ------
    def _load_tui_history(self) -> None:
        """Restore the bounded command history from `.pedacito/tui_history`."""
        path = self.root / TUI_HISTORY_PATH
        try:
            lines = path.read_text(encoding="utf-8",
                                   errors="replace").splitlines()
            self.command_history = [ln for ln in lines if ln][-TUI_HISTORY_MAX:]
        except OSError:
            self.command_history = []

    def _save_tui_history(self) -> None:
        """Persist the command history (bounded to 500 entries)."""
        if not self.command_history:
            return
        path = self.root / TUI_HISTORY_PATH
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "\n".join(self.command_history[-TUI_HISTORY_MAX:]) + "\n",
                encoding="utf-8")
        except OSError:
            pass

    def _append(self, text: str, kind: str = "system") -> None:
        """Append a transcript row; assistant answers mirror into the durable
        SessionStore session (CORE-05). User turns are mirrored explicitly by
        the runners (so slash-command echoes never become store turns)."""
        if kind == "assistant":
            self._mirror_turn(kind, text)
        super()._append(text, kind)

    def _mirror_turn(self, role: str, text: str) -> None:
        """Append one user/assistant turn to this TUI session's SessionStore.

        Best-effort: a SessionStore failure must never disturb the transcript.
        """
        text = str(text or "").strip()
        if not text:
            return
        try:
            from .. import session_store
            with self._write_lock:
                if self._closed:
                    return
                if self._session_store is None:
                    self._session_store = session_store.SessionStore(self.root)
                store = self._session_store
                if self._store_sid and store.get_session(self._store_sid) is None:
                    self._store_sid = ""
                if not self._store_sid:
                    title = (self._store_title
                             or (text.splitlines()[:1] or [""])[0][:80]
                             or "tui session")
                    sess = store.create_session(title=title, mode="tui")
                    self._store_sid = sess.session_id
                    self._store_title = sess.title
                store.append_turn(self._store_sid, role, text)
        except Exception:
            pass

    def _active_store_session(self, store):
        """The SessionStore session `/tree` & friends should act on: the active
        session id when it names a stored session, else the latest session."""
        sid = str(getattr(self, "_active_session_id", "") or "")
        if sid and sid != TUI_DEFAULT_SESSION_ID:
            sess = store.get_session(sid)
            if sess is not None:
                return sess
        return store.latest_session()

    def _load_session_into_transcript(self, sid: str) -> None:
        """Replace the transcript with a stored session's turns and set
        `resume_context` to its distilled summary (Ctrl+K / `/resume`)."""
        try:
            from .. import session_store
            with session_store.SessionStore(self.root) as store:
                sess = store.get_session(sid)
                if sess is None:
                    return
                turns = store.lineage(sess.session_id)
                summary = store.distill_summary(sess.session_id)
        except Exception:
            return
        self.transcript = []
        self.tool_cards = []
        self._tool_call_starts.clear()
        for t in turns:
            if t.role not in ("user", "assistant"):
                continue
            for line in (t.content.splitlines() or [""]):
                self.transcript.append((t.role, line))
        if summary.get("ok"):
            self.resume_context = str(summary.get("summary") or "")
        else:
            self.resume_context = ""
        self.scroll_offset = 0
        self._dirty = True

    # --- events ------------------------------------------------------------
    def _init_event_tail(self) -> None:
        """Start at the end of the newest log so old sessions stay out."""
        directory = self.root / ".pedacito" / "events"
        try:
            files = sorted(directory.glob("*.jsonl"),
                           key=lambda p: p.stat().st_mtime_ns)
        except OSError:
            return
        if not files:
            return
        self._event_path = files[-1]
        try:
            self._event_offset = files[-1].stat().st_size
        except OSError:
            self._event_offset = 0

    def _event_key(self, kind: str, fields: dict) -> tuple:
        try:
            payload = json.dumps(fields, sort_keys=True, default=str)
        except (TypeError, ValueError):
            payload = repr(fields)
        return (str(kind), payload[:2000])

    def _remember_event(self, kind: str, fields: dict,
                        source: str = "live") -> bool:
        """False when a file-tail record repeats the live listener's event."""
        key = self._event_key(kind, fields)
        now = time.monotonic()
        seen = self._recent_events.get(key)
        if source == "file" and seen is not None and now - seen < 2.0:
            return False
        self._recent_events[key] = now
        if len(self._recent_events) > 400:
            cutoff = now - 5.0
            self._recent_events = {
                k: ts for k, ts in self._recent_events.items() if ts >= cutoff}
        return True

    def _on_event(self, kind: str, fields: dict) -> None:
        self._apply_event(kind, fields, source="live")

    def _apply_event(self, kind: str, fields: dict,
                     source: str = "live") -> None:
        if not isinstance(fields, dict):
            fields = {}
        if not self._remember_event(kind, fields, source):
            return
        kind = str(kind or "")
        if kind == "llm_stream":
            # Throttled live deltas: keep one compact status line instead of
            # appending every token to the transcript (which would flood it).
            phase = str(fields.get("phase") or "")
            tokens = _as_int(fields.get("tokens_so_far"))
            speed = _as_float(fields.get("tok_per_sec"))
            label = "thinking..." if phase == "reasoning" else "generating..."
            self._stream_phase = phase
            self._stream_status = f"[{label} {tokens} tok | {speed:.1f} tok/s]"
            self._dirty = True
            return
        if kind == "llm_start":
            self._stream_status = ""
            self._stream_phase = ""
            provider = str(fields.get("provider") or "")
            model = str(fields.get("model") or "")
            label = (f"{provider}/{model}" if provider and model
                     else model or provider or "model")
            phase = str(fields.get("phase") or "")
            tail = f" ({phase})" if phase else ""
            self.activity.append(f"[llm] Waiting for {label}...{tail}")
        elif kind == "rate_limit":
            provider = str(fields.get("provider") or "provider")
            try:
                wait = max(0.0, float(fields.get("retry_after_s") or 0.0))
            except (TypeError, ValueError):
                wait = 0.0
            self._stream_status = f"[rate limited by {provider}; retry in {wait:.0f}s]"
            self.activity.append(self._stream_status)
            self._dirty = True
            return
        elif kind == "rate_limit_resume":
            self._stream_status = "[rate limit reset; resuming]"
            self.activity.append(self._stream_status)
            self._dirty = True
            return
        elif kind == "complex_auto":
            text = str(fields.get("text") or "")
            if text:
                self.activity.append(text)
                self._append(text, "system")
        elif kind == "step":
            action = str(fields.get("action") or "step")
            detail = str(fields.get("detail") or fields.get("file") or "")
            if fields.get("file") and fields.get("file") not in detail:
                detail = f"{fields['file']} {detail}".strip()
            self.activity.append(f"{action} {detail}".rstrip())
            now_t = time.monotonic()
            dur_ms = _as_int(fields.get("duration_ms"),
                             max(1, int((now_t - self._last_step_t) * 1000)))
            self._last_step_t = now_t
            ok = not bool(fields.get("error", False))
            output = str(fields.get("output") or fields.get("preview")
                         or fields.get("obs") or "")
            if not output and fields.get("obs_chars"):
                output = f"({int(fields['obs_chars'])} chars observed)"
            self.add_tool_card(action, detail, ok=ok, duration_ms=dur_ms,
                               output=output)
        elif kind == "tool_call":
            name = str(fields.get("name") or fields.get("action") or "tool")
            args = str(fields.get("args") or fields.get("detail") or "")
            call_id = str(fields.get("id") or f"tc-{len(self.tool_cards) + 1}")
            self.activity.append(f"{name} {args}".rstrip())
            card = self.add_tool_card(name, args, ok=True, duration_ms=0,
                                      output="")
            self._tool_call_starts[call_id] = (time.monotonic(), card["id"])
        elif kind == "tool_result":
            call_id = str(fields.get("id") or "")
            name = str(fields.get("name") or "tool")
            ok = bool(fields.get("ok", True))
            preview = str(fields.get("preview") or fields.get("output") or "")
            dur_ms = _as_int(fields.get("duration_ms"), 0)
            started = self._tool_call_starts.pop(call_id, None)
            if started is not None:
                t0, cid = started
                if not dur_ms:
                    dur_ms = max(1, int((time.monotonic() - t0) * 1000))
                card = self.get_tool_card(cid)
                if card is not None:
                    card["ok"] = ok
                    card["duration_ms"] = dur_ms
                    if preview:
                        card["output"] = _untrusted_text(preview)
            else:
                self.add_tool_card(name, str(fields.get("args") or ""),
                                   ok=ok, duration_ms=dur_ms, output=preview)
        elif kind == "tests":
            self._tests_ran_flag = True
        elif kind == "tests_not_run":
            self._tests_not_run_flag = True
        elif kind == "call":
            self._stream_status = ""
            self._stream_phase = ""
            site = str(fields.get("site") or "call")
            pt = _as_int(fields.get("prompt_tokens"))
            ct = _as_int(fields.get("completion_tokens"))
            seconds = _as_float(fields.get("seconds"))
            cached = _as_int(fields.get("cached_tokens"))
            self._context_override = None
            self._event_prompt = pt
            self._event_completion = ct
            self._event_session_prompt += pt
            self._event_session_completion += ct
            self._event_cached += cached
            self._event_cost += _as_float(fields.get("cost"))
            if seconds > 0:
                self._event_speed = ct / seconds
            model = str(fields.get("model") or "")
            if model:
                self._event_active = model
            self.activity.append(f"call {site} +{pt:,} in / +{ct:,} out")
        elif kind == "specialist_routed":
            profile = str(fields.get("profile") or "?")
            specialty = str(fields.get("specialty") or "")
            model = str(fields.get("model") or "")
            tail = f" ({specialty})" if specialty else ""
            self.activity.append(
                f"specialist_routed {_safe_glyph(_SWAP_ARROW, '->')} "
                f"{profile}{tail} {model}".strip())
            detail = f" ({specialty})" if specialty else ""
            self._event_active = f"{profile}{detail}"
        elif kind == "model_swap":
            old = str(fields.get("unloaded") or fields.get("from") or "?")
            new = str(fields.get("loaded") or fields.get("to") or "?")
            self.activity.append(
                f"model_swap: {old} {_safe_glyph(_SWAP_ARROW, '->')} {new}")
            if new and new != "?":
                self._event_active = new
        elif kind == "hybrid_stage":
            label = str(fields.get("label") or
                        f"Hybrid Stage {fields.get('stage', '?')}")
            self.activity.append(label)
            self._append(label, "system")
            model = str(fields.get("model") or "")
            if model:
                self._event_active = model
        elif kind == "arena_stage":
            label = str(fields.get("label") or "arena")
            self.activity.append(label)
            if str(fields.get("phase") or "") in ("arena_start", "start"):
                self._append(label, "system")
        elif kind == "verify":
            errors = _as_int(fields.get("errors"))
            warnings = _as_int(fields.get("warnings"))
            mark = "\u2713" if not errors else "\u2717"
            task_check = str(fields.get("task") or self._current_task_text or "")
            skipped_shell = bool(fields.get("tests_skipped")) or (
                not bool(getattr(self.cfg, "allow_shell", False))
                and not self._tests_ran_flag
                and (bool(loop._task_named_tests(task_check))
                     or self._tests_not_run_flag)
            )
            skipped_note = (
                " \u2014 " + i18n.t("tui.verify.tests_skipped_shell",
                                   lang=self.lang)
                if skipped_shell else ""
            )
            text = (f"{mark} verify: {errors} error(s), "
                    f"{warnings} warning(s){skipped_note}")
            self.activity.append(text)
            self._append(f"verification: {errors} error(s), "
                         f"{warnings} warning(s){skipped_note}", "receipt")
        elif kind == "fold":
            n = _as_int(fields.get("n"), self.folds + 1)
            self.folds = max(self.folds + 1, n)
            self.activity.append(f"fold {self.folds} (context compacted)")
        elif kind == "task":
            title = str(fields.get("task") or fields.get("title") or "task")
            self._current_task_text = title
            self.activity.append(f"task: {title}")
        elif kind == "command":
            cmd = str(fields.get("cmd") or fields.get("command") or "")
            if cmd:
                self.activity.append(f"command: {cmd}")
        if len(self.activity) > 200:
            del self.activity[:-200]
        self._dirty = True

    def _poll_events(self, force: bool = False) -> None:
        """Read complete new lines from the active event log (150 ms ticks)."""
        directory = self.root / ".pedacito" / "events"
        try:
            files = sorted(directory.glob("*.jsonl"),
                           key=lambda p: p.stat().st_mtime_ns)
        except OSError:
            return
        if not files:
            return
        path = files[-1]
        if path != self._event_path:
            self._event_path = path
            self._event_offset = 0
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size < self._event_offset:
            self._event_offset = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(self._event_offset)
                while True:
                    line = fh.readline()
                    if not line:
                        break
                    self._event_offset = fh.tell()
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    kind = str(record.get("kind") or "")
                    fields = {k: v for k, v in record.items()
                              if k not in ("t", "kind")}
                    self._apply_event(kind, fields, source="file")
        except OSError:
            return

    # --- watcher -----------------------------------------------------------
    def _start_watcher(self) -> None:
        if self._watch_thread is not None and self._watch_thread.is_alive():
            return
        self._watch_stop.clear()
        self._watch_thread = threading.Thread(
            target=self._watch_loop, name="pdc-tui-watch", daemon=True)
        self._watch_thread.start()

    def _stop_watcher(self) -> None:
        self._watch_stop.set()
        thread = self._watch_thread
        if thread is not None:
            thread.join(timeout=1.0)
        self._watch_thread = None

    def _watch_loop(self) -> None:
        while not self._watch_stop.wait(0.15):
            self._poll_events()
            before = self._last_telemetry_key
            snapshot = self.telemetry()
            key = (snapshot["last_prompt_tokens"],
                   snapshot["last_completion_tokens"],
                   snapshot["last_tok_per_s"],
                   snapshot["avg_tok_per_s"],
                   snapshot["context_utilization_pct"],
                   snapshot["cache_hit_pct"],
                   snapshot["session_prompt_tokens"],
                   snapshot["session_completion_tokens"],
                   snapshot["folds"])
            if key != before:
                self.last_telemetry = snapshot
                self._last_telemetry_key = key
                self._dirty = True
            if (self.interactive or self.screen_reader) and self._dirty:
                self._redraw()

    # --- permissions -------------------------------------------------------
    def active_local_service_ports(self) -> tuple[int, ...]:
        """Deduplicated, sorted loopback ports granted to `CAT_LOCAL_SERVICE`
        commands this session."""
        return tuple(sorted(
            p for p in self._local_service_ports
            if isinstance(p, int) and not isinstance(p, bool)
            and 1 <= p <= 65535
        ))

    def active_external_write_roots(self) -> tuple[Path, ...]:
        """Session-granted external write folders (non-broad, non-denylisted)
        for dynamic sandbox bind-mounts."""
        out: dict[str, Path] = {}
        for k in list(self._external_write_allows):
            text = str(k or "").strip()
            if not text:
                continue
            try:
                p = Path(text)
                if not p.is_absolute():
                    continue
                if security.is_external_always_allow_blocked(p)[0]:
                    continue
                resolved = p.resolve()
                out[resolved.as_posix()] = resolved
            except (OSError, ValueError):
                continue
        return tuple(sorted(out.values(), key=lambda p: p.as_posix()))

    def install_permission_handler(self) -> None:
        security.set_permission_handler(self._permission_hook)
        security.set_active_grant_providers(
            external_write_roots=self.active_external_write_roots,
            local_service_ports=self.active_local_service_ports,
        )

    def _permission_hook(self, info: dict) -> tuple[bool, str]:
        if self._perm_cancel.is_set():
            return False, "Cancelled."
        category = str(info.get("category") or security.CAT_SHELL)
        label = security.CATEGORY_LABELS.get(category, category)
        detail = (str(info.get("detail") or "")
                  or str(info.get("action_summary") or "")).strip()
        key = str(info.get("key") or category)
        target_path = str(info.get("target_path") or "")
        diff_preview = str(info.get("diff_preview") or "")
        always_allow_blocked = bool(info.get("always_allow_blocked"))
        always_allow_block_reason = str(
            info.get("always_allow_block_reason") or "")
        service_cli = str(info.get("service_cli") or "")
        _raw_ports = info.get("service_ports")
        if isinstance(_raw_ports, int):
            _raw_ports = (_raw_ports,)
        service_ports = tuple(
            int(p) for p in (_raw_ports or ())
            if isinstance(p, int) and not isinstance(p, bool)
            and 1 <= int(p) <= 65535
        )
        if category == security.CAT_EXTERNAL_WRITE:
            tainted = False
            try:
                from .. import taint
                tainted, _ = taint.quarantine_gate(
                    "external_write", target_path or key)
            except Exception:
                tainted = False
            if not tainted and not always_allow_blocked:
                check_target = target_path or key
                if any(security._external_write_grant_matches(check_target, gk)
                       for gk in self._external_write_allows):
                    return True, f"Allowed for this session ({label})."
        elif category == security.CAT_LOCAL_SERVICE:
            tainted = False
            try:
                from .. import taint
                tainted, _ = taint.quarantine_gate("local_service", key)
            except Exception:
                tainted = False
            if not tainted and key in self._local_service_allows:
                self._local_service_ports.update(service_ports)
                return True, f"Allowed for this session ({label})."
        elif key in self._session_allows or f"{category}:*" in self._session_allows:
            # A cached mutating session allow (or the `f"{category}:*"` wildcard)
            # is refused while the turn is taint-quarantined: a prior shell/test
            # allow must never silently auto-approve a later quarantined action
            # (SEC-03 / WP-9001a). Read-only categories (external_read) pass.
            capability = security._CATEGORY_CAPABILITY.get(category)
            if capability is None:
                return True, f"Allowed for this session ({label})."
            tainted = False
            try:
                from .. import taint
                tainted, _ = taint.quarantine_gate(capability, key)
            except Exception:
                tainted = False
            if not tainted:
                return True, f"Allowed for this session ({label})."

        pattern = str(info.get("suggested_pattern") or "")
        if not pattern and category in (security.CAT_SHELL,
                                        security.CAT_TEST_EXECUTION):
            pattern = security.suggest_shell_pattern(detail)
        root = str(info.get("project_root") or "") or str(self.root)
        allow_cue = (i18n.t("picard.confirm", lang=self.lang)
                     if bool(getattr(self.cfg, "picard_mode", False))
                     else "Allow?")
        ext_blocked = False
        if category == security.CAT_EXTERNAL_WRITE:
            ext_blocked = always_allow_blocked
            if not ext_blocked:
                for cand in (key, target_path):
                    if not cand:
                        continue
                    try:
                        if Path(cand).is_absolute() and \
                                security.is_external_always_allow_blocked(
                                    Path(cand))[0]:
                            ext_blocked = True
                            break
                    except (OSError, ValueError):
                        ext_blocked = True
                        break
            target_shown = target_path or key or detail
            self._append(f"Target: {target_shown}", "activity")
            if diff_preview:
                diff_lines = diff_preview.splitlines()
                max_diff_lines = 24
                if len(diff_lines) > max_diff_lines:
                    shown_diff = "\n".join(diff_lines[:max_diff_lines]) + (
                        f"\n... ({len(diff_lines) - max_diff_lines} more lines)")
                else:
                    shown_diff = "\n".join(diff_lines)
                self._append(shown_diff, "diff")
            if ext_blocked:
                why_blk = always_allow_block_reason or "protected host path"
                self._append(f"Always Allow blocked: {why_blk}", "warn")
                opts = "[y] Allow This Edit / [n] Deny"
            else:
                opts = ("[y] Allow This Edit / [s] Allow Folder for Session / "
                        "[w] Always Allow Folder / [n] Deny")
            banner = (f"[Permission Required: {category} ({label}) "
                      f"\u2014 {target_shown[:160]}] {allow_cue} ({opts}):")
        elif category == security.CAT_LOCAL_SERVICE:
            ports_text = (", ".join(f"localhost:{p}" for p in service_ports)
                          if service_ports else "(none)")
            cli_text = service_cli or "(port-only)"
            self._append(
                f"Local Service CLI: {cli_text} | Loopback ports: {ports_text}",
                "activity")
            opts = "[y] Allow Once / [s] Allow for Session / [n] Deny"
            banner = (f"[Permission Required: {category} ({label}) "
                      f"\u2014 {detail[:160]}] {allow_cue} ({opts}):")
        else:
            opts = "y = once / a = session / n = deny"
            if pattern:
                opts += " / " + i18n.t("tui.perm.allow_project", lang=self.lang,
                                       pattern=pattern)
            banner = (f"[Permission Required: {category} ({label}) "
                      f"\u2014 {detail[:160]}] {allow_cue} ({opts}):")
        self._set_banner(banner)
        self._append(banner, "activity")
        self._redraw(force=True)
        self._perm_waiting = True
        try:
            answer = self._read_answer_line()
        finally:
            self._perm_waiting = False
        self.input_buf = ""
        self.cursor_pos = 0
        self._set_banner("")
        text = (answer or "").strip().lower()
        first = text.split()[0] if text else "n"

        if category == security.CAT_EXTERNAL_WRITE:
            if first in ("y", "yes", "once"):
                self._append("permission: allowed once", "receipt")
                self._dirty = True
                return True, f"Allowed once ({label})."
            if first in ("s", "session", "a", "all"):
                if ext_blocked:
                    self._append(
                        "permission: folder session grant refused (blocked path)",
                        "warn")
                    self._dirty = True
                    return False, security.DENIED_MESSAGE
                self._external_write_allows.add(key)
                self._append("permission: allowed folder for this session",
                             "receipt")
                self._dirty = True
                return True, f"Allowed for this session ({label})."
            if first in ("w", "always"):
                if ext_blocked:
                    self._append(
                        "permission: Always Allow refused (blocked host path)",
                        "warn")
                    self._dirty = True
                    return False, security.DENIED_MESSAGE
                self._external_write_allows.add(key)
                try:
                    security.save_trusted_external_write_root(root, Path(key))
                except (OSError, ValueError):
                    pass
                self._append("permission: always allowed external folder",
                             "receipt")
                self._dirty = True
                return True, f"Always allowed folder ({label})."
            self._append("permission: denied", "receipt")
            self._dirty = True
            return False, security.DENIED_MESSAGE

        if category == security.CAT_LOCAL_SERVICE:
            if first in ("y", "yes", "once"):
                self._local_service_ports.update(service_ports)
                self._append("permission: allowed once", "receipt")
                self._dirty = True
                return True, f"Allowed once ({label})."
            if first in ("s", "session", "a", "all"):
                self._local_service_allows.add(key)
                self._local_service_ports.update(service_ports)
                self._append("permission: allowed for this session", "receipt")
                self._dirty = True
                return True, f"Allowed for this session ({label})."
            self._append("permission: denied", "receipt")
            self._dirty = True
            return False, security.DENIED_MESSAGE

        if first in ("y", "yes", "once"):
            self._append("permission: allowed once", "receipt")
            self._dirty = True
            return True, f"Allowed once ({label})."
        if first in ("a", "all", "always", "session"):
            self._session_allows.add(key)
            # External-read grants are scoped to the specific resolved
            # directory key -- never a `external_read:*` wildcard that would
            # cover every out-of-tree path (and an overly broad key is never
            # widened to a prefix here).
            if category != security.CAT_EXTERNAL_READ:
                self._session_allows.add(f"{category}:*")
            self._append("permission: allowed for this session", "receipt")
            self._dirty = True
            return True, f"Allowed for this session ({label})."
        if first in ("p", "project") and pattern:
            from .. import config as config_mod
            norm = security.normalize_project_root(root)
            cfg = self.cfg
            if cfg is not None and norm:
                mapping = dict(getattr(cfg, "shell_allowlist_by_project",
                                       None) or {})
                pats = tuple(mapping.get(norm, ()) or ())
                if pattern not in pats:
                    mapping[norm] = pats + (pattern,)
                cfg.shell_allowlist_by_project = mapping
            try:                                # best effort: in-memory wins
                config_mod.add_project_shell_pattern(root, pattern)
            except Exception:
                pass
            self._session_allows.add(key)
            self._append(f"permission: allowed in this project ({pattern})",
                         "receipt")
            self._dirty = True
            return True, f"Allowed in this project ({pattern})."
        self._append("permission: denied", "receipt")
        self._dirty = True
        return False, security.DENIED_MESSAGE

    # --- backend -----------------------------------------------------------
    def _ensure_client(self):
        if self.client is None:
            self.client = llm_mod.LLMClient(self.cfg)
        try:
            if not getattr(self.cfg, "_root", ""):
                # The LLM transport uses this to route `llm_stream` events to
                # the project's EventLog (the TUI status listener reads them).
                self.cfg._root = str(self.root)
        except Exception:
            pass
        try:
            events_mod.attach(self.client, self.elog)
        except Exception:
            pass
        return self.client

    def _ensure_backend(self):
        client = self._ensure_client()
        try:
            from .. import config as config_mod
            config_mod.auto_fit(self.cfg, verbose=False)
        except Exception:
            pass
        if self.idx is None:
            try:
                self.idx = index_mod.Index.load(self.root)
            except Exception:
                self.idx = None
            if self.idx is None:
                try:
                    workspace.ensure(self.root, self.cfg.manage_gitignore,
                                     self.cfg.create_ignore_file)
                    self.idx = index_mod.build(
                        [str(self.root)], self.cfg, client=None,
                        root=self.root, summarise=False, verbose=False)
                except (SystemExit, Exception):
                    # An empty or all-ignored project must still open a UI:
                    # the model can answer questions without local source.
                    self.idx = index_mod.Index(self.root, [])
        if self.agent is None:
            self.agent = agent_mod.Agent(self.idx, client, self.cfg)
        return client, self.agent, self.idx

    def _attach_runtime(self) -> None:
        """Apply live toggles to already-built objects after /profile etc."""
        if self.agent is not None:
            self.agent.cfg = self.cfg
        if self.idx is not None and self.agent is not None:
            self.agent.index = self.idx

    def _refresh_index_after_rewind(self) -> None:
        """Reload the index after /rewind, /undo or /checkout changed files, so
        the next turn sees the restored tree (F-02)."""
        try:
            idx = index_mod.Index.load(self.root)
        except Exception:
            idx = None
        if idx is not None:
            self.idx = idx
            if self.agent is not None:
                self.agent.index = idx
        self._dirty = True

    def _sync_pins(self) -> None:
        """Publish the session pin list to every phase of the next run."""
        try:
            self.cfg._pinned_refs = list(self.pins)
        except Exception:
            pass
        if self.agent is not None:
            self.agent.cfg = self.cfg

    def _refresh_warmup(self, client) -> None:
        check = getattr(client, "check", None)
        warmup = getattr(client, "warmup", None)
        try:
            if callable(check):
                check(warn=False)
            if callable(warmup):
                warmup()
        except llm_mod.LLMError as exc:
            self._append(f"model warning: {exc}", "error")
        except Exception:
            pass

    # --- task worker -------------------------------------------------------
    def _run_in_worker(self, work) -> dict:
        holder: dict = {"result": None, "error": None, "telemetry": {}}
        self._perm_cancel.clear()
        self._start_watcher()

        def runner():
            # One run-scoped collector per task: every LLM call folds into it
            # (events.note_call) so the closing aggregate covers exactly this
            # run, never a previous one.
            events_mod.begin_run()
            try:
                holder["result"] = work()
            except BaseException as exc:          # shown, never silently lost
                holder["error"] = exc
            finally:
                holder["telemetry"] = events_mod.end_run()

        thread = threading.Thread(target=runner, name="pdc-tui-task",
                                  daemon=True)
        thread.start()
        try:
            thread.join()
        except KeyboardInterrupt:
            # Signal any in-flight permission prompt to abandon its stdin read,
            # then wait briefly for the worker to leave `_read_answer_line()` so
            # it never competes with `_run_interactive()` for the tty or
            # approves a cancelled tool call (SEC-04).
            self._perm_cancel.set()
            cancel = getattr(self.client, "cancel", None)
            try:
                if callable(cancel):
                    cancel()
            except Exception:
                pass
            try:
                thread.join(timeout=0.5)
            except Exception:
                pass
            self._append("cancelled (the session stays open)", "error")
            holder["error"] = KeyboardInterrupt()
        finally:
            self._stream_status = ""
            self._stream_phase = ""
            self._poll_events(force=True)
            self._stop_watcher()
            self._sync_telemetry()
        return holder

    def _sync_telemetry(self) -> None:
        snapshot = self.telemetry()
        self.last_telemetry = snapshot
        self._last_telemetry_key = (
            snapshot["last_prompt_tokens"],
            snapshot["last_completion_tokens"],
            snapshot["last_tok_per_s"],
            snapshot["avg_tok_per_s"],
            snapshot["context_utilization_pct"],
            snapshot["cache_hit_pct"],
            snapshot["session_prompt_tokens"],
            snapshot["session_completion_tokens"],
            snapshot["folds"])
        self._dirty = True

    def _report_run_telemetry(self, holder: dict) -> None:
        """The closing aggregate line after a run -- the same `[run: ...]`
        text the CLI prints, so both surfaces tell one tokens/speed story."""
        line = events_mod.run_line(holder.get("telemetry") or {})
        if line:
            self._append(line, "receipt")

    # --- prompt queue (WP-5403) --------------------------------------------
    def _queue_new_id(self) -> str:
        return f"q_{int(time.time() * 1000)}_{len(self._prompt_queue)}"

    def queue_add(self, text: str, mode: str = "task") -> None:
        text = " ".join(str(text or "").split())
        if not text:
            self._append("Usage: /queue add <text>", "error")
            return
        self._prompt_queue.append({
            "id": self._queue_new_id(), "text": text,
            "mode": str(mode or "task"), "created_at": time.time()})
        self._append(f"queued [{len(self._prompt_queue)}]: {text}", "system")
        self._dirty = True

    def queue_list(self) -> None:
        if not self._prompt_queue:
            self._append("Prompt queue is empty.", "system")
            return
        self._append(f"Prompt queue ({len(self._prompt_queue)}):", "system")
        for i, item in enumerate(self._prompt_queue, 1):
            self._append(f"  [{i}] ({item.get('mode', 'task')}) {item['text']}",
                         "system")

    def queue_edit(self, index: int, text: str) -> None:
        text = " ".join(str(text or "").split())
        if not text:
            self._append("Usage: /queue edit <N> <text>", "error")
            return
        i = int(index) - 1 if isinstance(index, int) else None
        if i is None or not (0 <= i < len(self._prompt_queue)):
            self._append(f"No queued prompt at #{index}.", "error")
            return
        self._prompt_queue[i]["text"] = text
        self._append(f"queued #{index} updated: {text}", "system")
        self._dirty = True

    def queue_cancel(self, index: int) -> None:
        i = int(index) - 1 if isinstance(index, int) else None
        if i is None or not (0 <= i < len(self._prompt_queue)):
            self._append(f"No queued prompt at #{index}.", "error")
            return
        item = self._prompt_queue.pop(i)
        self._append(f"cancelled queued #{index}: {item.get('text', '')}",
                     "system")
        self._dirty = True

    def queue_clear(self) -> None:
        n = len(self._prompt_queue)
        self._prompt_queue.clear()
        self._append(f"Prompt queue cleared ({n} removed).", "system")
        self._dirty = True

    def _drain_prompt_queue(self) -> None:
        """Auto-fire the next queued prompt after a clean (non-cancelled) finish.

        Pops exactly one item and runs it; the next run's own drain continues
        the chain, so a Stop/Cancel simply leaves the remaining items intact.
        """
        if not self._prompt_queue:
            return
        nxt = self._prompt_queue.pop(0)
        mode = str(nxt.get("mode") or "task")
        text = str(nxt.get("text") or "").strip()
        if not text:
            self._drain_prompt_queue()
            return
        self._append(f"auto-running queued prompt "
                     f"[{len(self._prompt_queue)} left]", "system")
        self._dirty = True
        if mode == "auto":
            self.run_auto(text)
        else:
            self.run_task(text)

    def _record_result(self, task: str, tr) -> None:
        def field(row, name, default=None):
            if isinstance(row, dict):
                return row.get(name, default)
            return getattr(row, name, default)

        if tr is None:
            self._append(f"task finished: {task}", "system")
            return
        if isinstance(tr, int):
            self._append(f"task finished with exit code {tr}", "system")
            return
        reply = field(tr, "reply", "") or ""
        if reply:
            self._append(reply, "assistant")
        for row in field(tr, "results", []) or []:
            ok = bool(field(row, "ok", False))
            rel = str(field(row, "file", "") or "?")
            msg = str(field(row, "message", "") or "")
            mark = "\u2713 applied" if ok else "\u2717 failed"
            self._append(f"{mark} {rel}: {msg}".rstrip(), "receipt")
            if ok:
                if rel not in self.modified:
                    self.modified.append(rel)
                for line in (field(row, "diff", "") or "").splitlines()[:24]:
                    self._append(line, "diff")
        for rel in field(tr, "changed", []) or []:
            rel = str(rel)
            if rel and rel not in self.modified:
                self.modified.append(rel)
        for step in field(tr, "steps", []) or []:
            text = str(step).strip()
            if text:
                self.activity.append(text)
        tests_ok = field(tr, "tests_ok")
        if tests_ok is True:
            self._append("tests: GREEN", "receipt")
        elif tests_ok is False:
            self._append("tests: RED", "error")
        elif (not bool(getattr(self.cfg, "allow_shell", False))
              and not self._tests_ran_flag
              and (bool(loop._task_named_tests(task))
                   or self._tests_not_run_flag)):
            skipped_lbl = i18n.t("tui.verify.tests_skipped_shell",
                                 lang=self.lang)
            if not any(skipped_lbl in line for _k, line in self.transcript[-6:]):
                self._append(skipped_lbl, "receipt")
        for finding in field(tr, "findings", []) or []:
            if field(finding, "severity", "error") == "error":
                render = field(finding, "render")
                detail = render() if callable(render) else str(finding)
                self._append(f"finding: {detail}", "error")
        if field(tr, "rolled_back", False):
            self._append("green ratchet: this step was rolled back", "error")
        self._dirty = True

    # --- terminal ----------------------------------------------------------
    def _signal_handler(self, signum, _frame):
        if self.interactive:
            # The run loop / task joiner catches KeyboardInterrupt and the
            # try/finally restores the terminal; restoring here would leave the
            # session alive with cbreak/alternate-screen already torn down.
            raise KeyboardInterrupt
        # TUI-06: a headless session (a scripted/CI `pdc tui`, often a child
        # process) must exit through run()'s finally so close() releases the
        # project run.lock. Raising here lands in that try/finally; the
        # handler never does teardown itself (it may hold no locks).
        self._quit = True
        try:
            cancel = getattr(self.client, "cancel", None)
            if callable(cancel):
                cancel()
        except Exception:
            pass
        raise _TuiSignalExit(signum)

    def _install_signal_handlers(self) -> None:
        """Route SIGINT/SIGTERM through `_signal_handler` (TUI-06).

        Interactive sessions install them with the terminal setup; headless
        sessions install them at run() start, since they have no alternate
        screen to restore but still own the process's run lock.
        """
        for sig in (getattr(signal, "SIGINT", None),
                    getattr(signal, "SIGTERM", None)):
            if sig is None:
                continue
            try:
                self._old_signals[sig] = signal.getsignal(sig)
                signal.signal(sig, self._signal_handler)
            except (ValueError, OSError, RuntimeError):
                pass

    def _release_project_lock(self) -> None:
        """Drop this process's `<root>/.pedacito/run.lock` claim (TUI-06).

        `pdc tui` takes the project lock in the CLI dispatcher before the
        session starts. A SIGTERM'd headless session used to skip that
        release, leaving the next run to exit 2 on a lock naming a dead pid.
        `release_lock` is thread-scoped, so close() (which runs on the same
        main thread as the dispatcher's acquire) releases exactly that claim;
        a session that never acquired it is a no-op.
        """
        try:
            workspace.release_lock(self.root)
        except Exception:
            pass

    def _prepare_terminal(self) -> None:
        if not self.interactive:
            return
        enable_vt_mode(self.stdout)
        self._install_signal_handlers()
        self._enter_raw_mode()
        self._terminal_ready = True
        self._write(_ALT_SCREEN_ON)
        if self.mouse_sgr:
            self._write(_MOUSE_SGR_ON)

    def _restore_terminal(self) -> None:
        if self._terminal_ready:
            self._terminal_ready = False
            self._write(_ALT_SCREEN_OFF)
            self._restore_raw_mode()
        # Signal handlers are restored even when setup failed part-way, so an
        # exception during _prepare_terminal never leaves SIGINT rerouted.
        for sig, handler in list(self._old_signals.items()):
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError, RuntimeError):
                pass
        self._old_signals.clear()

    def _restore_permission_handler(self) -> None:
        """Put back the process-global broker this session replaced.

        The broker lives outside the session (a module global), so every exit
        path -- interactive, headless `run()`, or an explicit `close()` -- must
        undo the install. Never clobber a broker another session installed
        after this one.
        """
        current = getattr(security, "permission_handler", None)
        try:
            installed = current() if callable(current) else None
        except Exception:
            installed = None
        if installed is None or installed == self._permission_hook:
            security.set_permission_handler(self._prev_permission_hook)

    def __enter__(self) -> "TuiSession":
        return self

    def __exit__(self, *_exc_info) -> None:
        self.close()

    def close(self) -> None:
        """Idempotent teardown: watcher, listeners, broker, terminal."""
        with self._write_lock:
            already_closed = self._closed
            self._closed = True
        if already_closed:
            return
        # F-02: persist the command history before the session goes away.
        self._save_tui_history()
        store, self._session_store = self._session_store, None
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        # Restore the process-global broker first: it must never leak even if
        # a later terminal/listener teardown step raises.
        self._restore_permission_handler()
        # TUI-06: every exit path -- SIGTERM'd headless run included -- hands
        # the project's run.lock back before the process goes away.
        self._release_project_lock()
        self._stop_watcher()
        try:
            if self._listener in self.elog.listeners:
                self.elog.listeners.remove(self._listener)
        except Exception:
            pass
        self._set_banner("")
        self._restore_terminal()
        self._restore_raw_mode()

    # --- run loop ----------------------------------------------------------
    def _idle_tick(self) -> None:
        """Poll events/telemetry and repaint while no key is available."""
        self._poll_events()
        snapshot = self.telemetry()
        key = (snapshot["last_prompt_tokens"],
               snapshot["last_completion_tokens"],
               snapshot["last_tok_per_s"],
               snapshot["avg_tok_per_s"],
               snapshot["context_utilization_pct"],
               snapshot["cache_hit_pct"],
               snapshot["session_prompt_tokens"],
               snapshot["session_completion_tokens"],
               snapshot["folds"])
        if key != self._last_telemetry_key:
            self.last_telemetry = snapshot
            self._last_telemetry_key = key
            self._dirty = True
        if (self.diff_pane_open
                and time.monotonic() - self.diff_pane_stamp >= DIFF_PANE_REFRESH_S):
            self.refresh_diff_pane()
        if self._dirty:
            self._redraw()

    # --- fuzzy session switcher (Ctrl+K) -------------------------------------
    def _session_attention(self) -> str:
        if self._perm_waiting:
            return "waiting_permission"
        if self._running:
            return "running"
        if self.last_run_failure:
            return "failed"
        return "idle"

    def _save_session_ui(self) -> None:
        """Keep the active session's unsent prompt, cursor, scroll and
        attention, so a switch away and back restores them exactly."""
        entry = self._session_ui_state.setdefault(self._active_session_id, {})
        entry.update({"draft": self.input_buf, "cursor": self.cursor_pos,
                      "scroll": self.scroll_offset,
                      "attention": self._session_attention()})

    def _restore_session_ui(self, sid: str) -> None:
        entry = self._session_ui_state.get(sid, {})
        self.input_buf = str(entry.get("draft", ""))
        self.cursor_pos = max(0, min(int(entry.get("cursor", len(self.input_buf))),
                                     len(self.input_buf)))
        self.scroll_offset = max(0, int(entry.get("scroll", 0)))
        self._sync_picker()

    def _hot_swap_session(self, sid: str, title: str) -> None:
        if sid == self._active_session_id:
            return
        self._save_session_ui()
        self._active_session_id = sid
        self._session_ui_state.setdefault(sid, {})["title"] = title
        if sid != TUI_DEFAULT_SESSION_ID:
            # F-02: a stored session swap actually loads its turns into the
            # live transcript and resumes from its distilled summary.
            self._load_session_into_transcript(sid)
        self._append(f"switched to session: {title}", "system")
        self._restore_session_ui(sid)
        self._dirty = True

    def _live_title(self, sid: str) -> str:
        if sid == TUI_DEFAULT_SESSION_ID:
            return str(self._session_ui_state.get(sid, {}).get("title")
                       or "current session")
        return str(self._session_ui_state.get(sid, {}).get("title") or sid)

    def _switcher_row(self, sid: str, title: str, **extra) -> dict:
        if sid == self._active_session_id:
            attention = self._session_attention()
        else:
            attention = str(self._session_ui_state.get(sid, {}).get("attention", "idle"))
        row = {"session_id": sid, "title": title or sid, "git_branch": "",
               "pinned": False, "attention": attention, "preview": "",
               "fts": False, "score": 0}
        row.update(extra)
        return row

    def _switcher_rows(self, query: str) -> list[dict]:
        """Live tabs first, then SessionStore sessions; with a query, the
        FTS5 transcript hits are added too (their snippet is the preview)."""
        active = self._active_session_id
        rows: dict[str, dict] = {active: self._switcher_row(active, self._live_title(active))}
        for sid in self._session_ui_state:
            if sid not in rows:
                rows[sid] = self._switcher_row(sid, self._live_title(sid))
        try:
            from .. import session_store
            with session_store.SessionStore(self.root) as store:
                def add(hit_sid: str, title: str, branch: str, pinned: bool):
                    row = rows.get(hit_sid)
                    if row is None:
                        row = rows[hit_sid] = self._switcher_row(hit_sid, title)
                    row["git_branch"] = row["git_branch"] or branch
                    row["pinned"] = row["pinned"] or pinned
                    return row

                for rec in store.list_sessions(limit=SWITCHER_MAX_ROWS):
                    add(rec.session_id, rec.title, rec.git_branch, rec.pinned)
                if query:
                    for hit in store.search(query, limit=SWITCHER_MAX_ROWS):
                        row = add(hit.session_id, hit.title, hit.git_branch,
                                  hit.pinned)
                        row["fts"] = True
                        row["preview"] = _untrusted_text(hit.snippet).strip()[:120]
        except Exception:
            pass
        return list(rows.values())

    def _switcher_refresh(self) -> None:
        query = self._switcher_query.strip()
        items: list[dict] = []
        for row in self._switcher_rows(query):
            if query:
                scores = [
                    _fuzzy_subsequence_score(query, str(text))
                    for text in (row["title"], row["session_id"], row["git_branch"])
                    if text
                ]
                best = max((s for s in scores if s is not None), default=None)
                if best is None and not row["fts"]:
                    continue
                row["score"] = best or 0
            items.append(row)
        if query:
            items.sort(key=lambda r: (-r["score"], 0 if r["pinned"] else 1))
        self._switcher_items = items[:SWITCHER_MAX_ROWS]
        self._switcher_index = min(self._switcher_index,
                                   max(0, len(self._switcher_items) - 1))
        self._dirty = True

    def _switcher_set_query(self, query: str) -> None:
        self._switcher_query = query
        self._switcher_index = 0
        self._switcher_refresh()

    def _open_session_switcher(self) -> None:
        self._save_session_ui()
        self.picker_open = False
        self.picker_items = []
        self._switcher_open = True
        self._switcher_query = ""
        self._switcher_index = 0
        self._switcher_refresh()

    def _close_session_switcher(self) -> None:
        self._save_session_ui()
        self._switcher_open = False
        self._switcher_query = ""
        self._switcher_items = []
        self._switcher_index = 0
        self._dirty = True

    def _toggle_session_switcher(self) -> bool:
        if self._switcher_open:
            self._close_session_switcher()
        else:
            self._open_session_switcher()
        self._dirty = True
        return self._switcher_open

    def _switcher_move(self, delta: int) -> None:
        if self._switcher_items:
            n = len(self._switcher_items)
            self._switcher_index = (self._switcher_index + int(delta)) % n
        self._dirty = True

    def _switcher_accept(self) -> None:
        row = (self._switcher_items[self._switcher_index]
               if self._switcher_items else None)
        self._close_session_switcher()
        if row is not None:
            self._hot_swap_session(row["session_id"], row["title"])

    def _switcher_handle_key(self, key: str) -> bool:
        """The switcher is modal: every key is consumed while it is open."""
        if key in ("CTRL_K", "ESC", "CTRL_C"):
            self._close_session_switcher()
        elif key == "ENTER":
            self._switcher_accept()
        elif key == "UP":
            self._switcher_move(-1)
        elif key == "DOWN":
            self._switcher_move(1)
        elif key == "BACKSPACE":
            self._switcher_set_query(self._switcher_query[:-1])
        elif len(key) == 1 and key >= " ":
            self._switcher_set_query(self._switcher_query + key)
        self._dirty = True
        return True

    def _run_interactive(self) -> int:
        """Raw-key loop: every repaint keeps the prompt and cursor intact."""
        while not self._quit:
            key = self.read_key_event(0.05)
            if key is None:
                self._idle_tick()
                continue
            if key == "PASTE_START":
                pasted = self._read_bracketed_paste()
                if pasted:
                    self.handle_paste(pasted)
                    self._redraw()
                continue
            if key == "CTRL_C":
                if self.input_buf:
                    self.input_buf = ""
                    self.cursor_pos = 0
                    self._dirty = True
                else:
                    self._append(i18n.t("tui.cancelled", lang=self.lang),
                                 "error")
                if self._dirty:
                    self._redraw()
                continue
            # Ctrl+D scrolls down when there is scrollback to consume; at the
            # live bottom with an empty prompt it keeps its old "leave" role.
            if key == "CTRL_D" and not self.input_buf \
                    and self.scroll_offset == 0:
                break
            self.handle_key(key)
            if self._quit:
                break
            if self._dirty:
                self._redraw()
        return 0

    def _run_headless(self) -> int:
        while not self._quit:
            if self._headless_pending:
                line = self._headless_pending.pop(0)
            else:
                line = self._readline()
            if line is None:
                break
            if not line.strip():
                continue
            self.handle_line(line)
            self._redraw(force=True)
        for line in self._headless_pending:
            self._append(f"not run (session ended before it could start): "
                         f"{line}", "error")
        self._headless_pending.clear()
        self._redraw(force=True)
        return 0

    def run(self, initial_task: str = "") -> int:
        """Paint the session and read commands until EOF or /quit."""
        self._running = True
        try:
            self._prepare_terminal()
            if not self.interactive:
                # TUI-06: headless sessions skip the terminal setup (and its
                # handler install) but still need SIGTERM/SIGINT to unwind
                # through this finally so close() releases the run lock.
                self._install_signal_handlers()
            self._redraw(force=True)
            task = initial_task or self.initial_task
            if task:
                self.handle_line(task)
                self._redraw(force=True)
            if self.interactive:
                return self._run_interactive()
            return self._run_headless()
        except _TuiSignalExit as exc:
            if self.headless:
                try:
                    self._append(f"terminated by signal {exc.signum}; "
                                 "released the project run lock", "error")
                    self._redraw(force=True)
                except Exception:
                    pass
            raise
        except KeyboardInterrupt:
            if self.headless:
                self._append("interrupted", "error")
                try:
                    self._redraw(force=True)
                except Exception:
                    pass
        finally:
            self.close()
            if not self.headless and bool(
                getattr(self.cfg, "show_update_reminder", True)
            ):
                reminder = update_mod.active_dev_reminder(
                    self.cfg, lang=self.lang)
                if reminder:
                    self._write(reminder + "\n")
        return 0
