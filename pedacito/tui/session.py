"""One split-screen session; composes the input, render and command mixins."""
from __future__ import annotations

import ast
import codecs
import contextlib
import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path
from .. import events as events_mod
from .. import i18n
from .. import index as index_mod
from .. import loop
from .. import personas as personas_mod
from .. import security
from .. import themes as themes_mod
from .. import update as update_mod
from .. import workspace
from .. import agent as agent_mod
from .. import config as config_mod
from .. import llm as llm_mod
from ..llm.diagnostics import _MAX_INLINE_RATE_WAIT
from ..llm.errors import RateLimitPausedError
from .common import _ALT_SCREEN_OFF, _ALT_SCREEN_ON, _ANSI_RE, _MOUSE_SGR_ON, _SWAP_ARROW, _TOOL_CARD_ID_RE, _as_float, _as_int, _isatty, _safe_glyph, _screen_size, _untrusted_text, enable_vt_mode, screen_reader_requested
from .diff import apply_semantic_style
from .commands import CommandsMixin
from .input import InputMixin, _fuzzy_subsequence_score
from .render import RenderMixin

# The session this TUI process starts in. Other sessions are identified by
# their SessionStore id and may be opened from the Ctrl+K switcher.
TUI_DEFAULT_SESSION_ID = "tui-current"
SWITCHER_MAX_ROWS = 60
# WP-9705 (Slice 5C): the /sessions grouped browser. It lists only the
# current project's SessionStore (read-only) with explicit pin/archive
# writes; caps keep the store query and the frame render bounded.
SESSIONS_BROWSER_MAX_ROWS = 200
SESSIONS_BROWSER_GROUPS = ("folder", "tag", "status")
# Attention states that promote a session into the "Needs Attention"
# section of the status grouping (live state or store status badge).
SESSIONS_BROWSER_BAD_ATTENTION = (
    "failed", "waiting_permission", "blocked", "stale", "paused")
# How often an open live /diff pane re-reads the working tree while idle.
DIFF_PANE_REFRESH_S = 2.0
# F-02: persistent command history lives at <root>/.pedacito/tui_history.
TUI_HISTORY_PATH = ".pedacito" / Path("tui_history")
TUI_HISTORY_MAX = 500


def _tool_failure(fields, output):
    """Gather steps can carry a refusal only in the observation preview."""
    status = str(fields.get("status") or fields.get("decision") or "").lower()
    code = fields.get("obs_code")
    if (fields.get("denied") or fields.get("allowed") is False
            or code in ("permission_denial", "permission_denied")
            or status in ("deny", "denied", "blocked")
            or re.match(r"\s*\[?(?:error:\s*)?(?:permission |access |write )?denied\b",
                        output, re.I)):
        return "denied"
    if (fields.get("rejected") or fields.get("accepted") is False
            or status in ("rejected", "refused")
            or code in ("schema_rejection", "unread_edit")
            or re.match(r"\s*\[?(?:error:\s*)?(?:write |edit |tool )?(?:rejected|refused)\b",
                        output, re.I)):
        return "rejected"
    if (fields.get("error") or fields.get("ok") is False
            or status in ("failed", "error") or code == "edit_failed"
            or output.lstrip().upper().startswith("ERROR:")):
        return "failed"
    return ""


class _TuiSignalExit(SystemExit):
    """TUI-06: a headless session was stopped by SIGTERM/SIGINT.

    Raised from the signal handler so `run()`'s `finally` runs `close()`
    (which releases `<root>/.pedacito/run.lock`) instead of the process
    dying mid-`readline` and leaving the lock naming a dead pid.
    """

    def __init__(self, signum: int):
        self.signum = int(signum or 0)
        super().__init__(128 + self.signum)


class _WorkerStreamCapture:
    """A `sys.stdout`/`sys.stderr` stand-in that routes stray worker-thread
    writes into the TUI activity log instead of scribbling over the alternate
    screen (TUI-03). The TUI's own output uses `self.stdout` (the original
    stream), so only worker prints are captured."""

    def __init__(self, session, name: str):
        self._session = session
        self._name = name

    @property
    def encoding(self):
        stream = getattr(sys, "__stdout__", None)
        return str(getattr(stream, "encoding", None) or "utf-8")

    def write(self, text) -> int:
        if text:
            try:
                self._session._capture_stream(self._name, text)
            except Exception:
                pass
        return len(text or "")

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def fileno(self):
        raise OSError("stream is captured by the TUI")


@contextlib.contextmanager
def _null_context():
    yield


def _load_session_config(root: Path | None):
    """Load the project/user config for a TUI session without hardware probes.

    Preserves configured session spend limits (max_cost / strict_cost_budget)
    instead of falling back to a bare ``Config()``. A broken config still
    opens a usable default session rather than crashing the UI.
    """
    try:
        loaded = config_mod.load(
            root=root, require_hardware=False, warn_budgets=False,
            upgrade_user_config=False)
    except Exception:
        loaded = None
    return loaded if loaded is not None else config_mod.Config()


def run_tui(root: Path, cfg: config_mod.Config | None = None, *,
            initial_task: str = "",
            initial_images: list[dict] | None = None,
            headless: bool = False, stdin=None, stdout=None,
            client=None, apply: bool = True, lang: str | None = None,
            screen_reader: bool | None = None, attach_daemon: bool = False) -> int:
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
    if cfg is None:
        cfg = _load_session_config(Path(str(root)).expanduser().resolve()
                                   if root is not None else None)
    session = session_cls(root, cfg, client=client, apply=apply,
                          headless=headless, stdin=stdin, stdout=stdout,
                          initial_task=initial_task,
                          initial_images=initial_images, lang=lang,
                          screen_reader=screen_reader, attach_daemon=attach_daemon)
    return session.run()


_TUI_BUDGET_REFUSAL_MARKERS = (
    "strict cost cap",
    "cost budget exhausted",
    "cost budget spent",
    "token budget spent",
    "strict budget",
    "budget ceiling",
    "budget refused",
    "worst-case bound cannot be reserved",
    "output token bound",
)


def _tui_budget_active(cfg) -> bool:
    if bool(getattr(cfg, "strict_cost_budget", False)):
        return True
    try:
        if float(getattr(cfg, "max_cost", 0.0) or 0.0) > 0.0:
            return True
        return float(getattr(cfg, "daily_max_cost", 0.0) or 0.0) > 0.0
    except (TypeError, ValueError):
        return False


def _tui_is_budget_refusal(text) -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _TUI_BUDGET_REFUSAL_MARKERS)


# WP-91104: the localized timeout stop / resume-hint helpers live in
# `tui.common` (the DAG leaf); `commands` may not import `session` without
# creating the static commands -> session cycle the decomp test refuses.


class _TuiBudgetScope:
    """Bind a durable ``BillingLedger`` around one TUI worker run + receipt."""

    def __init__(self, session, holder: dict):
        self.session = session
        self.holder = holder
        self.cfg = session.cfg
        self.root = (Path(session.root).expanduser()
                     if session.root is not None else None)
        self.billing = None
        self.ledger = None
        self.active = False
        self.strict = False
        self.max_cost = 0.0
        self.mode = "uncapped"
        self.receipt_path: Path | None = None
        self.root_task_id = ""
        self.session_id = ""
        self.actor = "tui"
        self.role = "coordinator"
        self.site = "tui"
        self.preflight_error = ""
        self._ctx = None
        self._closed = False
        self._refused = False

    def __enter__(self):
        from .. import billing
        self.billing = billing
        daily_cap = billing.configured_daily_limit_usd(self.cfg)
        self.strict = bool(
            getattr(self.cfg, "strict_cost_budget", False)
            or daily_cap > 0.0)
        try:
            self.max_cost = max(
                0.0, float(getattr(self.cfg, "max_cost", 0.0) or 0.0))
        except (TypeError, ValueError):
            self.max_cost = 0.0
        if self.strict:
            self.mode = billing.BUDGET_MODE_STRICT
        elif self.max_cost > 0.0:
            self.mode = billing.BUDGET_MODE_ADVISORY
        else:
            self.mode = "uncapped"
        self.active = bool(self.strict or self.max_cost > 0.0)
        # Uncapped is an enforcement state, not a reason to skip durable
        # capture. Every worker run gets a ledger before any model work.
        env_root = str(os.environ.get(
            "PEDACITO_USAGE_ROOT_TASK_ID", "") or "").strip()
        try:
            self.ledger = billing.create_task_ledger(
                env_root or None,
                strict=self.strict,
                max_cost_usd=self.max_cost,
                daily_limit_usd=daily_cap,
                workspace_root=self.root,
            )
        except OSError:
            if self.strict:
                raise
            self.ledger = None
        if self.ledger is not None:
            # Reopening an explicitly named durable root must never weaken its
            # persisted strict mode or cap to match a looser current config.
            ledger_strict = bool(getattr(self.ledger, "strict", False))
            try:
                ledger_cap = max(0.0, float(
                    getattr(self.ledger, "max_cost_usd", 0.0) or 0.0))
            except (TypeError, ValueError):
                ledger_cap = 0.0
            if ledger_strict:
                self.strict = True
                self.mode = billing.BUDGET_MODE_STRICT
            elif ledger_cap > 0.0 and self.mode == "uncapped":
                self.mode = billing.BUDGET_MODE_ADVISORY
            if ledger_cap > 0.0:
                self.max_cost = ledger_cap
            self.active = bool(self.strict or self.max_cost > 0.0)
            self._ctx = billing.use_ledger(self.ledger, self.cfg)
            self._ctx.__enter__()
            self.root_task_id = str(
                getattr(self.ledger, "root_task_id", "") or env_root)
            cfg = self.cfg
            stored = getattr(cfg, "_usage_lineage", None)
            stored = stored if isinstance(stored, dict) else {}
            active_sid = str(getattr(
                self.session, "_active_session_id", "") or "").strip()
            self.session_id = str(
                os.environ.get("PEDACITO_USAGE_SESSION_ID", "")
                or getattr(self.session, "_store_sid", "")
                or getattr(cfg, "_usage_session_id", "")
                or getattr(cfg, "_session_id", "")
                or stored.get("session_id", "")
                or getattr(self.session, "_usage_session_id", "")
                or (active_sid if active_sid != "tui-current" else "")
                or self.root_task_id)
            self.actor = str(
                os.environ.get("PEDACITO_USAGE_ACTOR", "")
                or getattr(cfg, "_usage_actor", "") or "tui")
            self.role = str(
                os.environ.get("PEDACITO_USAGE_ROLE", "")
                or getattr(cfg, "_usage_role", "") or "coordinator")
            self.site = str(
                os.environ.get("PEDACITO_USAGE_SITE", "")
                or getattr(cfg, "_usage_site", "") or "tui")
            try:
                attempt_index = max(1, int(getattr(cfg, "_attempt_id", 1) or 1))
            except (TypeError, ValueError):
                attempt_index = 1
            try:
                from .. import session_ctx
                session_ctx.bind_usage_ledger(
                    cfg, self.ledger,
                    root_task_id=self.root_task_id,
                    session_id=self.session_id,
                    parent_task_id=str(getattr(cfg, "_parent_task_id", "") or ""),
                    campaign_id=str(
                        os.environ.get("PEDACITO_USAGE_CAMPAIGN_ID", "")
                        or getattr(cfg, "_campaign_id", "") or ""),
                    actor=self.actor,
                    role=self.role,
                    site=self.site,
                    scheduled_task_id=str(
                        getattr(cfg, "_scheduled_task_id", "") or ""),
                    retry_of=str(getattr(cfg, "_retry_of", "") or ""),
                    attempt_index=attempt_index,
                    model_version=str(getattr(cfg, "model_version", "") or ""),
                    upstream=str(getattr(cfg, "_upstream", "") or ""),
                )
            except Exception:
                # Legacy ledgers remain usable if optional lineage cannot be
                # attached; strict enforcement itself is never disabled here.
                pass
            try:
                self.session._usage_session_id = self.session_id
                self.session._usage_root_task_id = self.root_task_id
                self.session._usage_ledger_path = str(self.ledger.ledger_path)
                self.session._usage_report_cache = {}
            except Exception:
                pass
            if self.root is not None and self.root_task_id:
                from .. import instance_paths
                self.receipt_path = (
                    instance_paths.project_state_dir(self.root) / "receipts"
                    / f"{self.root_task_id}.json")
            self.preflight_error = self._preflight_strict_unknown_pricing()
        return self

    def _preflight_strict_unknown_pricing(self) -> str:
        billing = self.billing
        if not self.strict or self.max_cost > 0.0:
            return ""
        try:
            rates = billing.resolve_rates(
                self.cfg,
                wire_model=str(getattr(self.cfg, "model", "") or ""),
            )
        except Exception:
            return ""
        if (rates.billing_mode == billing.BILLING_METERED_API
                and rates.price_status == billing.PRICE_STATUS_UNKNOWN):
            return (
                f"Strict cost cap: pricing for model '{rates.model}' at "
                f"{rates.endpoint or 'endpoint'} is unknown, so a worst-case "
                "bound cannot be reserved. Set explicit price_* fields for "
                "this model or switch to advisory mode."
            )
        return ""

    def guard(self) -> None:
        if self.preflight_error:
            self._refused = True
            raise llm_mod.BudgetExceeded(self.preflight_error)

    def _export(self) -> dict:
        if self.ledger is None:
            return {}
        try:
            return self.billing.export_receipt(
                self.ledger, output_path=self.receipt_path)
        except Exception:
            return {}

    def _receipt(self) -> dict:
        if self.ledger is None:
            return {}
        try:
            return self.billing.export_receipt(self.ledger) or {}
        except Exception:
            return {}

    def refused_attempts(self) -> int:
        try:
            return int((self._receipt().get("totals") or {}).get(
                "refused_attempts") or 0)
        except (TypeError, ValueError):
            return 0

    def _text_from_result(self, result) -> str:
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            for key in ("reply", "error", "budget_reason", "summary"):
                if result.get(key):
                    return str(result.get(key))
            return ""
        if result is not None:
            for attr in ("reply", "error", "budget_reason", "summary"):
                value = getattr(result, attr, None)
                if value:
                    return str(value)
        return ""

    def refusal_detail(self, result=None) -> str:
        text = self._text_from_result(result)
        if _tui_is_budget_refusal(text):
            for segment in text.split("\n\n"):
                seg = segment.strip().strip("[]").strip()
                if seg and _tui_is_budget_refusal(seg):
                    return seg[:800]
            return text.strip()[:800]
        if self.preflight_error:
            return self.preflight_error
        receipt = self._receipt()
        refused = [e for e in (receipt.get("entries") or [])
                   if isinstance(e, dict) and e.get("status") == "refused"]
        if refused:
            entry = refused[-1]
            reason = str(entry.get("reason") or "")
            model = str(entry.get("model") or "")
            endpoint = str(entry.get("endpoint") or "")
            if reason == "unknown_pricing":
                return (
                    f"Strict cost cap: pricing for model '{model}' at "
                    f"{endpoint or 'endpoint'} is unknown, so a worst-case "
                    "bound cannot be reserved. Set explicit price_* fields "
                    "for this model or switch to advisory mode.")
            if reason == "unbounded_output":
                return (
                    "Strict cost cap: output token bound is unknown or "
                    "non-positive, so worst-case cost cannot be reserved.")
            if reason == "max_reservation_exceeded":
                msg = str(entry.get("message") or "").strip()
                if msg:
                    return msg
                bound = float(getattr(
                    self.ledger, "max_reservation_usd",
                    self.billing.MAX_LIABILITY_RESERVATION_USD)
                    or self.billing.MAX_LIABILITY_RESERVATION_USD)
                return (
                    "Strict cost cap: maximum liability reservation exceeds "
                    f"per-call bound ${bound:.4f} (hard per-call safety "
                    "ceiling; --max-cost does not raise it).")
            if reason == "cap_exceeded":
                return (
                    "Strict cost cap: reserving this call would exceed the "
                    f"${float(self.max_cost or 0.0):.4f} cap.")
            if reason == "poisoned":
                return (
                    "Strict cost cap poisoned (prior call had unknown pricing "
                    "or usage); refusing to continue on estimates.")
        if self.strict:
            return "Strict cost cap refused the run."
        return "Cost budget refused the run (advisory estimate)."

    def check_refusal(self, result=None) -> str:
        if not self.active:
            return ""
        if self._refused:
            return self.refusal_detail(result)
        text = self._text_from_result(result)
        if _tui_is_budget_refusal(text) or self.refused_attempts() > 0:
            self._refused = True
            return self.refusal_detail(result)
        return ""

    def __exit__(self, exc_type, exc, tb):
        if self._closed:
            return False
        self._closed = True
        receipt = self._export()
        totals = (receipt.get("totals") or {}) if isinstance(receipt, dict) else {}
        refused = bool(self._refused or int(
            totals.get("refused_attempts") or 0) > 0)
        try:
            _limits = dict((self.ledger.snapshot().get("effective_limits") or {})
                           if self.ledger is not None else {})
        except Exception:
            _limits = {}
        _per_call = float(
            _limits.get("per_call_liability_bound_usd")
            or getattr(self.billing, "MAX_LIABILITY_RESERVATION_USD", 2.0))
        info = {
            "mode": self.mode,
            "cap": float(self.max_cost),
            "strict": bool(self.strict),
            "scope": "task",
            "effective_limits": _limits,
            "per_call_liability_bound_usd": _per_call,
            "hard_liability_ceiling_usd": float(
                getattr(self.billing, "MAX_LIABILITY_RESERVATION_USD", 2.0)),
            "receipt_path": (str(self.receipt_path)
                             if self.receipt_path else ""),
            "root_task_id": self.root_task_id,
            "session_id": self.session_id,
            "actor": self.actor,
            "role": self.role,
            "site": self.site,
            "usage_ledger_path": (str(self.ledger.ledger_path)
                                  if self.ledger is not None else ""),
            "refused": refused,
            "preflight_error": self.preflight_error,
            "totals": dict(totals),
        }
        report = None
        usage_error = ""
        if self.ledger is not None and self.root_task_id:
            try:
                projector = getattr(self.session, "_usage_report", None)
                if callable(projector):
                    report = projector(
                        scope="tree", session_id=self.session_id,
                        root_task_id=self.root_task_id, refresh=True)
                    usage_error = str(getattr(
                        self.session, "_usage_last_error", "") or "")
                else:
                    from .. import session_ctx
                    from .. import usage_reporting as ur
                    if self.root is not None:
                        read_ledger = session_ctx.resolve_read_only_ledger(
                            self.root, root_task_id=self.root_task_id)
                    else:
                        read_ledger = session_ctx.read_only_ledger(
                            self.ledger.ledger_path)
                    report = ur.project_usage(read_ledger, ur.UsageQuery(
                        scope="tree", root_task_id=self.root_task_id,
                        session_id=self.session_id))
            except Exception as exc:
                usage_error = str(exc) or type(exc).__name__
        if isinstance(report, dict):
            info["usage_report"] = report
        info["usage_error"] = usage_error
        evidence_factory = getattr(
            self.session, "_usage_evidence_fields", None)
        if callable(evidence_factory):
            info["usage_evidence"] = evidence_factory(report, usage_error)
        else:
            info["usage_evidence"] = {
                "available": isinstance(report, dict),
                "error": usage_error,
                "cost_evidence": "unknown",
                "token_evidence": "unknown",
                "usage_status": "complete" if report else "unavailable",
            }
        self.holder["budget"] = info
        try:
            self.session.last_budget = dict(info)
        except Exception:
            pass
        if self._ctx is not None:
            try:
                self._ctx.__exit__(None, None, None)
            except Exception:
                pass
            self._ctx = None
        return False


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
                 screen_reader: bool | None = None,
                 truecolor: bool | None = None,
                 inherit_background: bool | None = None,
                 attach_daemon: bool = False):
        self.root = Path(str(root)).expanduser().resolve()
        self.cfg = (cfg if cfg is not None
                    else _load_session_config(self.root))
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
        self._size_pinned = bool(self.width and self.height)
        self.screen_reader = (screen_reader_requested(self.cfg)
                              if screen_reader is None else bool(screen_reader))
        if headless is None:
            headless = not _isatty(self.stdin)
        self.headless = bool(headless) or not _isatty(self.stdin)
        if color is None:
            color = not self.headless
        self._color_requested = bool(color)
        self.color = self._color_requested and not self.screen_reader
        if truecolor is not None:
            self.truecolor = bool(truecolor)
        else:
            env_tc = str(os.environ.get("PEDACITO_TRUECOLOR", "")).strip().lower()
            env_ct = str(os.environ.get("COLORTERM", "")).strip().lower()
            env_term = str(os.environ.get("TERM", "")).strip().lower()
            if env_tc in ("0", "false", "no") or env_ct in ("256", "256color", "8bit"):
                self.truecolor = False
            elif env_term in ("vt100", "ansi", "screen", "linux"):
                self.truecolor = False
            else:
                self.truecolor = True
        if inherit_background is not None:
            self.inherit_background = bool(inherit_background)
        else:
            self.inherit_background = (
                str(os.environ.get("PEDACITO_TUI_INHERIT_BG", "")).strip().lower()
                in ("1", "true", "yes", "on")
                or bool(getattr(self.cfg, "tui_inherit_background", False))
            )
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
        self._last_step_t: float | None = None
        self.picker_open = False
        self.picker_query = ""
        self.picker_items: list[dict] = []
        self.picker_index = 0
        self._picker_dismissed_at: int | None = None
        self._picker_candidates_cache: tuple[float, list[dict]] | None = None
        # Inline `/` slash-command popup (F-01): filtered live as the user
        # types `/...`, including custom `.pedacito/commands/*.md` templates.
        self.slash_popup_open = False
        self.slash_popup_query = ""
        self.slash_popup_items: list[str] = []
        self.slash_popup_index = 0
        self._slash_cmds_cache: tuple[float, list[str]] | None = None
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
        self._scroll_anchor = None
        self._last_rendered_size = None
        self.folds = 0
        self.resume_context = ""
        self._resume_ctx_from_store: bool = False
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
        self.last_budget: dict = {}
        # WP-9619 current-run identity and short-TTL read-only projections.
        self._usage_session_id = str(
            getattr(self.cfg, "_usage_session_id", "")
            or getattr(self.cfg, "_session_id", "") or "")
        self._usage_root_task_id = str(
            getattr(self.cfg, "_root_task_id", "") or "")
        self._usage_ledger_path = ""
        self._usage_report_cache: dict = {}
        self._usage_last_error = ""
        self._event_prompt = 0
        self._event_completion = 0
        self._event_speed = 0.0
        self._event_session_prompt = 0
        self._event_session_completion = 0
        self._event_cached = 0
        self._event_cost = 0.0
        self._event_active = ""
        # WP-91103B: live-telemetry counters shared with the GUI footer/CLI
        # ribbon -- fresh (non-cached) input tokens, total model calls and the
        # active subagent count.
        self._event_fresh = 0
        self._event_calls = 0
        self._event_active_subagents = 0
        self._subagent_live_ids: set[str] = set()
        self._context_override: int | None = None
        self._prompt_banner = ""
        # Compact live stream indicator, updated by `llm_stream` events and
        # shown before the prompt while a reply is being generated:
        # "[thinking... 412 tok | 38.4 tok/s]".
        self._stream_status = ""
        self._stream_phase = ""
        # TUI-03: live streaming buffers — delta_content renders into the
        # active assistant entry, delta_reasoning into a collapsible block.
        self._live_content = ""
        self._live_reasoning = ""
        self._live_active = False
        self._live_reasoning_expanded = False
        self._dirty = True
        self._quit = False
        # H5-41: set by /quit so the shutdown path skips slow finalizers.
        self._quitting = False
        self._closed = False
        self._running = False
        # WP-9107: the thread that owns the TUI loop (and pumps `_handle_modal`).
        # A modal prompt asked on this thread is answered inline instead of
        # blocking on the `_modal_ready`/`_modal_done` handshake it must pump.
        self._main_thread_id = threading.get_ident()
        # TUI-01: a task is actively running on the worker thread (distinct
        # from `_running`, which is the session lifetime flag). While true the
        # main loop pumps redraws, steering, and Esc/Ctrl+C cancellation.
        self._task_running = False
        self._task_thread: threading.Thread | None = None
        self._detached_worker: threading.Thread | None = None
        self._task_holder: dict | None = None
        self._task_on_done = None
        # Mid-run steering queue (cfg._steer) and clarifying questions
        # (cfg._ask_user), installed per-run on `self.cfg`.
        self._steer_q = None
        self._ask_seq = 0
        # Per-run cancellation token (shared with the bound SessionContext and
        # the client) and the active run context for subprocess termination.
        self._cancel_event: threading.Event | None = None
        self._run_ctx = None
        # WP-9107 / W010: True when `_cancel_task()` already printed the
        # user-visible cancellation notice for the current run, so the runner's
        # `on_done` does not add a second "stopped by user" line.
        self._cancel_notice_emitted = False
        # Worker stream capture (TUI-03): active only while a task runs.
        self._stream_capture_active = False
        self._prev_stdout = None
        self._prev_stderr = None
        # Live hardware snapshot cache (ARCH-27 footer).
        self._hw_mem: dict | None = None
        self._hw_mem_ts = 0.0
        # Ctrl+C double-press state (TUI-02).
        self._last_ctrl_c = 0.0
        self._sigint_pending = False
        self._a11y_switched = False
        self._cancel_started_at = 0.0
        self._worker_cancel_events: dict[int, threading.Event] = {}
        # Worker -> main-loop modal prompt (permission or clarifying question).
        # The worker never reads stdin: it signals `_modal_ready` and waits on
        # `_modal_done`, and the main loop collects the answer (SEC-04).
        self._modal_question = ""
        self._modal_kind = "text"
        self._modal_choices: tuple = ()
        self._modal_answer = ""
        self._modal_ready = threading.Event()
        self._modal_done = threading.Event()
        # SIGWINCH / dynamic resize flag, set by the POSIX handler.
        self._resized = False
        self._write_lock = threading.RLock()
        self._input_lock = threading.Lock()
        # H5-37: lines left over when one stdin read carries several commands.
        self._line_pending: list[str] = []
        # Per-prompt cancel flag: set when the main loop catches Ctrl+C during a
        # task, so a worker blocked in `_read_answer_line()` abandons its stdin
        # read instead of competing with `_run_interactive()` (SEC-04).
        self._perm_cancel = threading.Event()
        self._terminal_ready = False
        self._old_signals: dict = {}
        self._event_path: Path | None = None
        self._event_offset = 0
        self._recent_events: dict[tuple, float] = {}
        # B-41/H5-39: one clean activity line/card per tool invocation in a
        # turn, even when `step` and `tool_call` (or the live listener and the
        # event-file tail) both report it.
        self._tool_dedupe_turn: int | None = None
        self._tool_dedupe_keys: dict[tuple, int] = {}
        self._tool_call_card_ids: dict[str, int] = {}
        self._tool_call_targets: dict[tuple, tuple[float, int]] = {}
        self._tool_step_targets: dict[tuple, tuple[float, int]] = {}
        self._last_telemetry_key: tuple = ()
        self._headless_sent = 0
        self._headless_activity_sent = 0
        self._headless_telemetry = ""
        # Deduplicate the model-warning troubleshooting block against the
        # fatal ERROR that follows it, and screen-reader worker/stderr lines
        # against their structured transcript rows.
        self._last_model_warning = ""
        self._sr_seen_keys: set[str] = set()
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
        self._run_allows: set[str] = set()
        self._external_write_allows: set[str] = set()
        self._run_external_write_allows: set[str] = set()
        self._local_service_allows: set[str] = set()
        self._run_local_service_allows: set[str] = set()
        self._local_service_ports: set[int] = set()
        self._policy_fingerprint: str | None = None
        # Ctrl+K fuzzy session switcher: each session's unsent prompt, cursor
        # and transcript scroll, keyed by session id, plus the overlay state.
        self._active_session_id = TUI_DEFAULT_SESSION_ID
        self._control_planes = {}
        self._control_remote = ""
        self._control_snapshot = None
        self._control_poll_at = 0.0
        self._control_polling = False
        self._attached_editors = {}
        self._session_ui_state: dict[str, dict] = {}
        self._switcher_open = False
        self._switcher_query = ""
        self._switcher_index = 0
        self._switcher_items: list[dict] = []
        # WP-9705 (Slice 5C): /sessions grouped browser overlay state
        # (separate from the Ctrl+K switcher on purpose).
        self._sessions_browser_open = False
        self._sessions_browser_query = ""
        self._sessions_browser_index = 0
        self._sessions_browser_scroll = 0
        self._sessions_browser_view_rows = 10
        self._sessions_browser_group_by = "folder"
        self._sessions_browser_items: list[dict] = []
        self._sessions_browser_count = 0
        # CORE-05: one durable SessionStore session per TUI session, mirroring
        # every user/assistant turn so `pdc tree` / `/resume` / the GUI sidebar
        # see TUI conversations (instead of a RAM-only transcript lost on exit).
        self._session_store = None
        self._store_sid = ""
        self._store_title = ""
        self._store_branch = ""
        # Ephemeral /btw side-question overlay: never written to the transcript,
        # SessionStore or the coding prompt. `_btw_seq` discards stale answers
        # after /btw clear or a newer question.
        self.btw_open = False
        self.btw_unread = False
        self.btw_question = ""
        self.btw_answer = ""
        self.btw_busy = False
        self.btw_scroll = 0
        self._btw_seq = 0
        # Ephemeral /how help overlay: same zero-transcript contract as /btw.
        self.how_open = False
        self.how_question = ""
        self.how_answer = ""
        self.how_busy = False
        self.how_scroll = 0
        self._how_seq = 0
        # Live fullscreen /diff pane (right split column, width >= 100).
        self.diff_pane_open = False
        self.diff_pane_lines: list[str] = []
        self.diff_pane_scroll = 0
        self.diff_pane_stamp = 0.0
        # The last non-empty line submitted, restored into the editor by Esc.
        self._last_sent_input = ""
        self._perm_waiting = False
        # WP-9900A: live local-calibration progress, filled by the
        # calibration_progress event (or a direct show_calibration_progress
        # call); None while no calibration is running.
        self._calibration_progress: dict | None = None
        self._calibration_progress_last = ""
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
        if attach_daemon or getattr(self.cfg, "_attach_daemon", False):
            self._attach_workspace_daemon()

    @property
    def profile(self) -> str:
        return str(getattr(self.cfg, "active_profile", "") or "default")

    @property
    def pinned(self) -> list[str]:
        """Canonical session pin references (the `/pin list` contents)."""
        return list(self.pins)

    @property
    def interactive(self) -> bool:
        return not getattr(self, "headless", False)

    def _size(self) -> tuple[int, int]:
        # An explicit size (constructor width+height or set_size) stays fixed
        # for byte-for-byte deterministic frames (tests/headless). Otherwise
        # the live terminal is re-queried every call, so a SIGWINCH resize or
        # any dynamic change is honoured instead of freezing at the frame-1
        # size (TUI-04). `getattr` tolerates `object.__new__` test sessions.
        width = getattr(self, "width", None)
        height = getattr(self, "height", None)
        if width and height:
            return width, height
        columns, lines = _screen_size()
        return width or columns, height or lines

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
               fg: str | None = None, bold: bool = False,
               underline: bool = False, bg_token: str = "bg") -> str:
        """Paint `text` using semantic theme roles + ANSI-256 verification."""
        if not self._colors_on():
            return text
        tc = self._truecolor_on()
        if fg:
            return themes_mod.style_text(
                text, fg=fg, bold=bold, truecolor=tc)
        if not token:
            return text
        return apply_semantic_style(
            text, token,
            theme=self.theme,
            roles=self._theme_roles(),
            truecolor=tc,
            bg=self._surface_bg_hex(bg_token),
            high_contrast=self._is_high_contrast(),
            bold=bold,
            underline=underline,
        )

    def _sidebar_column(self, col: int) -> bool:
        m = self._layout_metrics()
        if m["right_mode"] == "none":
            return False
        return int(col) >= m["side_col_start"]

    def handle_mouse_click(self, col: int, row: int) -> str | None:
        """Map 1-based SGR mouse `(col, row)` coordinates using the unified
        layout metrics so header, side-pane, scrollbar and tool-card zones
        always agree (including 100-col sidebar vs `/diff` replacement)."""
        m = self._layout_metrics()
        width = m["width"]
        col = max(1, int(col))
        row = max(1, int(row))

        if row == 2:
            raw_h2 = _ANSI_RE.sub("", self.header_lines(width)[1])
            for pill in ("[EN|es]", "[en|ES]"):
                idx = raw_h2.find(pill)
                if idx != -1:
                    lang_label = i18n.t("tui.header.lang", lang=self.lang)
                    lbl_idx = raw_h2.find(lang_label + ":")
                    start_c = (lbl_idx + 1) if lbl_idx != -1 else (idx + 1)
                    end_c = idx + len(pill) + 1
                    if start_c <= col <= end_c:
                        self._toggle_lang()
                        return "lang_badge"
            sb_label = i18n.t("tui.header.sidebar", lang=self.lang) + ":"
            sb_idx = raw_h2.find(sb_label)
            if sb_idx != -1 and (sb_idx + 1) <= col <= (sb_idx + len(sb_label) + 6):
                if m["right_mode"] == "diff":
                    self.diff_pane_open = False
                else:
                    self.sidebar = not self.sidebar
                self._dirty = True
                return "sidebar_toggle"

        body_top = m["body_top"]
        body_bottom = m["body_bottom"]
        if not (body_top <= row <= body_bottom):
            return None

        if m["right_mode"] != "none" and col >= m["side_col_start"]:
            if m["right_mode"] == "diff":
                return "diff_pane"
            vis_side = self._sidebar_lines(
                m["side_inner_width"], m["body_height"])
            s_idx = row - body_top
            clicked_line = _ANSI_RE.sub("", vis_side[s_idx]).strip() \
                if 0 <= s_idx < len(vis_side) else ""
            title_lbl = i18n.t("tui.sidebar.title", lang=self.lang)
            act_lbl = i18n.t("tui.sidebar.activity", lang=self.lang)
            mod_lbl = i18n.t("tui.sidebar.modified", lang=self.lang)
            if clicked_line.startswith(title_lbl):
                order = ("all", "plan", "activity", "files")
                cur = str(getattr(self, "sidebar_tab", "all") or "all")
                nxt = order[(order.index(cur) + 1) % len(order)] \
                    if cur in order else "all"
                self.sidebar_tab = nxt
                self.sidebar_scroll_offset = 0
                self._dirty = True
                return f"sidebar_tab:{nxt}"
            if clicked_line.startswith("PLAN:"):
                self.sidebar_tab = "plan" if self.sidebar_tab != "plan" else "all"
                self.sidebar_scroll_offset = 0
                self._dirty = True
                return f"sidebar_tab:{self.sidebar_tab}"
            if clicked_line.startswith(act_lbl):
                self.sidebar_tab = "activity" if self.sidebar_tab != "activity" else "all"
                self.sidebar_scroll_offset = 0
                self._dirty = True
                return f"sidebar_tab:{self.sidebar_tab}"
            if clicked_line.startswith(mod_lbl):
                self.sidebar_tab = "files" if self.sidebar_tab != "files" else "all"
                self.sidebar_scroll_offset = 0
                self._dirty = True
                return f"sidebar_tab:{self.sidebar_tab}"
            return "sidebar"

        if row == body_top:
            return "transcript_header"
        t_row_idx = row - (body_top + 1)
        t_height = m["transcript_viewport_height"]
        t_width = m["transcript_width"]

        if m["right_mode"] != "none" and col in (m["left_width"], m["divider_col"]):
            half = max(1, t_height // 2)
            if t_row_idx < t_height // 2:
                self.scroll_transcript(half)
                return "scrollbar_up"
            self.scroll_transcript(-half)
            return "scrollbar_down"

        vis_rows = self._transcript_rows(t_width, t_height)
        if 0 <= t_row_idx < len(vis_rows):
            plain = _ANSI_RE.sub("", vis_rows[t_row_idx])
            match = _TOOL_CARD_ID_RE.match(plain)
            if match:
                cid = int(match.group(1))
                if self.toggle_tool_card(cid):
                    return f"tool_card:{cid}"
        return None

    def handle_key(self, key: str, *, col: int | None = None,
                   row: int | None = None) -> bool:
        if (str(key) in ("WHEEL_UP", "WHEEL_DOWN")
                and not getattr(self, "_switcher_open", False)
                and not getattr(self, "_sessions_browser_open", False)
                and not getattr(self, "btw_open", False)
                and not getattr(self, "how_open", False)):
            m = self._layout_metrics()
            use_col = self._last_mouse_col if col is None else int(col)
            if (m["right_mode"] == "diff"
                    and use_col and use_col >= m["side_col_start"]):
                delta = -3 if str(key) == "WHEEL_UP" else 3
                room = max(0, m["body_height"] - 1)
                total = len(getattr(self, "diff_pane_lines", ()) or ())
                max_s = max(0, total - room)
                self.diff_pane_scroll = max(
                    0, min(max_s, int(self.diff_pane_scroll) + delta))
                self._dirty = True
                return True
        return super().handle_key(key, col=col, row=row)

    def _tt(self, key: str, default: str, **kwargs) -> str:
        """`i18n.t(key)` with a clear English fallback: when the catalog has
        not yet synced `key`, the English `default` is returned instead of the
        raw key (TUI-07)."""
        text = i18n.t(key, lang=self.lang, **kwargs)
        if text == key:
            return default.format(**kwargs) if kwargs else default
        return text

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

    def _format_checkpoints_tui(self, entries: list[dict]) -> str:
        """Compact checkpoint cards with the root/head header kept visible."""
        body = super()._format_checkpoints_tui(entries)
        from .. import checkpoints as checkpoints_mod
        try:
            head = str(checkpoints_mod.head_id(self.root) or "none")
        except Exception:
            head = "none"
        return f"Checkpoints for {self.root} (head: {head})\n{body}"

    def _append(self, text: str, kind: str = "system", *,
                checkpoint_id: str = "") -> None:
        """Append a transcript row; assistant answers mirror into the durable
        SessionStore session (CORE-05). User turns are mirrored explicitly by
        the runners (so slash-command echoes never become store turns).

        The offline-profile troubleshooting block is first shown as a model
        warning; the same block must not be repeated again as `ERROR: ...`."""
        if kind == "error" and self._last_model_warning:
            raw = str(text or "").strip()
            marker = "ERROR:"
            if raw.startswith(marker):
                body = raw[len(marker):].strip()
                if body and (body == self._last_model_warning
                             or body in self._last_model_warning
                             or self._last_model_warning in body):
                    self._last_model_warning = ""
                    return
        if kind == "user" and getattr(self, "_sr_seen_keys", None):
            self._sr_seen_keys.clear()
        if kind == "assistant":
            self._mirror_turn(kind, text, checkpoint_id=checkpoint_id)
        super()._append(text, kind)

    def _mirror_turn(self, role: str, text: str, *,
                     checkpoint_id: str = "") -> str:
        """Append one user/assistant turn to this TUI session's SessionStore.

        Returns the created ``turn_id`` (or ``""`` on skip/failure).
        Best-effort: a SessionStore failure must never disturb the transcript.
        """
        text = str(text or "").strip()
        if not text:
            return ""
        try:
            from .. import session_store
            with self._write_lock:
                if self._closed:
                    return ""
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
                    self._store_branch = sess.active_branch or "main"
                _cfg = getattr(self, "cfg", None)
                turn = store.append_turn(
                    self._store_sid,
                    role,
                    text,
                    branch_name=self._store_branch or None,
                    checkpoint_id=str(checkpoint_id or ""),
                    model=str(getattr(_cfg, "model", "") or ""),
                    profile=str(getattr(_cfg, "active_profile", "") or ""),
                )
                if getattr(turn, "branch_name", ""):
                    self._store_branch = str(turn.branch_name)
                return str(getattr(turn, "turn_id", "") or "")
        except Exception:
            return ""

    def _link_turn_checkpoint(self, turn_id: str, checkpoint_id: str) -> None:
        """Attach a real pre/post checkpoint id to an already-mirrored turn
        (BUG-5107 pattern) so TUI `/rewind` restores workspace files."""
        tid = str(turn_id or "").strip()
        cid = str(checkpoint_id or "").strip()
        if not tid or not cid:
            return
        try:
            with self._write_lock:
                store = self._session_store
                if store is None or self._closed:
                    return
                store.set_turn_checkpoint(tid, cid)
        except Exception:
            pass

    def _with_read_store(self, fn):
        """Run ``fn(store)`` against the open SessionStore or a read-only handle."""
        from .. import session_store
        with self._write_lock:
            if self._session_store is not None and not self._closed:
                return fn(self._session_store)
        with session_store.SessionStore(self.root, read_only=True) as store:
            return fn(store)

    def _attach_conversation_context(
        self,
        *,
        session_id: str = "",
        branch_name: str = "",
        current_turn_id: str = "",
        purpose: str = "prompt",
        store=None,
    ):
        """Build and attach bounded, branch-aware LH1 conversation context to
        ``self.cfg`` from ``SessionStore`` (via ``conversation_ctx.build_context``).
        """
        from .. import conversation_ctx as conv_ctx_mod

        sid = str(session_id or getattr(self, "_store_sid", "") or "").strip()
        branch = str(branch_name or getattr(self, "_store_branch", "") or "").strip()
        client = getattr(self, "client", None)

        def _build(st):
            b = branch
            if not b and sid:
                rec = st.get_session(sid)
                if rec is not None:
                    b = str(getattr(rec, "active_branch", "") or "")
            return conv_ctx_mod.build_context(
                store=st,
                session_id=sid,
                branch_name=b,
                current_turn_id=current_turn_id or None,
                cfg=self.cfg,
                client=client,
                purpose=purpose,
            )

        ctx = None
        if sid:
            try:
                ctx = _build(store) if store is not None else self._with_read_store(_build)
            except Exception:
                ctx = None
        if ctx is None:
            ctx = conv_ctx_mod.build_context(
                prior_messages=(),
                session_id=sid,
                branch_name=branch,
                current_turn_id=current_turn_id or None,
                cfg=self.cfg,
                client=client,
                purpose=purpose,
            )

        if self.cfg is not None:
            try:
                self.cfg._conversation_context = ctx.prompt_block
                self.cfg._conversation_ctx_meta = {
                    "included_turn_ids": list(ctx.included_turn_ids),
                    "excluded_turn_ids": list(ctx.excluded_turn_ids),
                    "token_estimate": ctx.token_estimate,
                    "token_budget": ctx.token_budget,
                    "compacted": ctx.compacted,
                    "branch_name": ctx.branch_name,
                    "session_id": ctx.session_id,
                }
            except (AttributeError, TypeError, ValueError):
                pass
        return ctx

    def _prepare_turn_context(
        self,
        *,
        current_turn_id: str = "",
        purpose: str = "prompt",
    ) -> str:
        """Attach LH1 context for a turn and clear store-derived resume_context
        so follow-ups never duplicate resumed history."""
        ctx = self._attach_conversation_context(
            current_turn_id=current_turn_id, purpose=purpose)
        block = str(getattr(ctx, "prompt_block", "") or "").strip()
        if (getattr(self, "resume_context", "") and
                getattr(self, "_resume_ctx_from_store", False) and block):
            self.resume_context = ""
            self._resume_ctx_from_store = False
        return block

    def _reset_store_binding(self) -> None:
        """Reset SessionStore and LH1 context state when switching workspaces."""
        with self._write_lock:
            if self._session_store is not None:
                try:
                    self._session_store.close()
                except Exception:
                    pass
                self._session_store = None
            self._store_sid = ""
            self._store_title = ""
            self._store_branch = ""
            self._active_session_id = TUI_DEFAULT_SESSION_ID
            self._usage_session_id = ""
            self._usage_root_task_id = ""
            self._usage_ledger_path = ""
            self._usage_report_cache = {}
            self._usage_last_error = ""
            self.resume_context = ""
            self._resume_ctx_from_store = False
        if self.cfg is not None:
            try:
                self.cfg._conversation_context = ""
                self.cfg._conversation_ctx_meta = {}
            except (AttributeError, TypeError, ValueError):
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

    def _load_session_into_transcript(
        self, sid: str, branch_name: str = ""
    ) -> bool:
        """Replace the transcript with a stored session's active-branch turns
        (as single transcript entries so ````diff```` fences and single chevrons
        are preserved), sync ``_store_sid``, and seed bounded LH1 conversation
        context from ``SessionStore`` (Ctrl+K / ``/resume``)."""
        try:
            def _fetch(store):
                sess = store.get_session(sid)
                if sess is None:
                    return None
                branch = str(branch_name or sess.active_branch or "")
                turns = store.lineage(sess.session_id, branch_name=branch)
                summary = store.distill_summary(sess.session_id)
                ctx = self._attach_conversation_context(
                    session_id=sess.session_id,
                    branch_name=branch,
                    store=store,
                )
                return sess, branch, turns, summary, ctx

            loaded = self._with_read_store(_fetch)
        except Exception:
            return False
        if loaded is None:
            return False
        sess, branch, turns, summary, ctx = loaded

        self._store_sid = sess.session_id
        self._store_title = sess.title or ""
        self._store_branch = branch
        with self._write_lock:
            self.transcript = []
            self.tool_cards = []
            self._tool_call_starts.clear()
            self._headless_sent = 0
            self.scroll_to_bottom()
            self._scroll_seen_total = 0
            self._scroll_seen_width = 0
            for t in turns:
                if t.role not in ("user", "assistant"):
                    continue
                body = _untrusted_text(t.content)
                # WP-91002B: same bounded-view cap as `_append` (render.py);
                # 16000 keeps replayed turns consistent with live appends.
                if len(body) > 16000:
                    body = body[:16000] + "\n[truncated in the transcript view]"
                self.transcript.append((t.role, body))
            width = self._transcript_width()
            self._scroll_seen_width = width
            self._scroll_seen_total = len(self._all_transcript_rows(width))

        prompt_block = str(getattr(ctx, "prompt_block", "") or "").strip()
        if summary.get("ok") and summary.get("summary"):
            self.resume_context = str(summary.get("summary") or "")
            self._resume_ctx_from_store = True
        elif prompt_block:
            self.resume_context = prompt_block
            self._resume_ctx_from_store = True
        else:
            self.resume_context = ""
            self._resume_ctx_from_store = False
        self._dirty = True
        return True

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
        normalized = {str(k): v for k, v in (fields or {}).items()
                      if k not in ("t", "kind", "session_id", "seq")}
        try:
            payload = json.dumps(normalized, sort_keys=True, default=str)
        except (TypeError, ValueError):
            payload = repr(normalized)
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

    def _tool_event_args(self, fields: dict):
        """The tool arguments, parsed from a dict or a dict-like string."""
        args = fields.get("args")
        if isinstance(args, str) and args.lstrip().startswith("{"):
            try:
                parsed = ast.literal_eval(args)
            except (ValueError, SyntaxError):
                parsed = None
            if isinstance(parsed, dict):
                args = parsed
        return args

    def _tool_event_target(self, fields: dict) -> str:
        """The primary argument of a tool event, used to match a `step` line
        with the `tool_call` that describes the same invocation."""
        args = self._tool_event_args(fields)
        if isinstance(args, dict):
            file = args.get("file") or args.get("path")
            if file:
                # Mirror the gather step's "file Lstart-end" label so a
                # `step` and its `tool_call` match for ranged reads.
                ranged = any(key in args for key in (
                    "start", "start_line", "end", "end_line"))
                if ranged:
                    start = args.get("start_line", args.get("start", 1))
                    end = args.get("end_line", args.get("end", "end"))
                    return f"{file} L{start}-{end}"
                return str(file)
            for key in ("pattern", "command", "target", "query"):
                value = args.get(key)
                if value not in (None, ""):
                    return str(value)
            try:
                return json.dumps(args, sort_keys=True, default=str)
            except (TypeError, ValueError):
                return repr(args)
        return str(fields.get("detail") or fields.get("file") or args or "")

    def _tool_args_signature(self, fields: dict) -> str:
        """Full argument signature: distinct line ranges stay distinct."""
        args = self._tool_event_args(fields)
        if isinstance(args, dict):
            try:
                return json.dumps(args, sort_keys=True, default=str)
            except (TypeError, ValueError):
                return repr(args)
        return str(fields.get("detail") or args or "")

    def _tool_turn(self, fields: dict) -> int:
        """The turn number for an event, resetting the per-turn dedupe state."""
        try:
            turn = int(fields.get("turn"))
        except (TypeError, ValueError):
            turn = (self._tool_dedupe_turn
                    if self._tool_dedupe_turn is not None else 0)
        if self._tool_dedupe_turn is None:
            self._tool_dedupe_turn = turn
        elif turn != self._tool_dedupe_turn:
            self._tool_dedupe_turn = turn
            self._tool_dedupe_keys.clear()
            self._tool_call_card_ids.clear()
            self._tool_call_targets.clear()
            self._tool_step_targets.clear()
        return turn

    def _tool_recent_target(self, table: dict, key: tuple,
                            window: float = 5.0) -> int | None:
        entry = table.get(key)
        if entry is None:
            return None
        recorded, card_id = entry
        if time.monotonic() - recorded > window:
            table.pop(key, None)
            return None
        return card_id

    def _reset_tool_dedupe(self) -> None:
        self._tool_dedupe_turn = None
        self._tool_dedupe_keys.clear()
        self._tool_call_card_ids.clear()
        self._tool_call_targets.clear()
        self._tool_step_targets.clear()
        self._tool_call_starts.clear()
        self._last_step_t = None

    def _on_event(self, kind: str, fields: dict) -> None:
        self._apply_event(kind, fields, source="live")

    # ---- WP-9900A: live local-calibration progress -------------------------
    def _apply_calibration_progress(self, fields: dict) -> None:
        if not isinstance(fields, dict) or not fields:
            return
        self.show_calibration_progress(fields)

    def show_calibration_progress(self, progress) -> None:
        """Consume one live calibration-progress payload (WP-9900A).

        Accepts the {phase, step, total, message, percent, profile, done} dict
        the local-calibration contract emits. Every field is optional and
        read defensively, so a payload shape the emitter has not filled in
        yet degrades to the classic badge instead of a silent wait with no
        signal at all."""
        if not isinstance(progress, dict) or not progress:
            return
        profile = str(progress.get("profile") or "").strip()
        if progress.get("done"):
            was_running = self._calibration_progress is not None
            self._calibration_progress = None
            self._dirty = True
            if was_running:
                if profile:
                    done_text = self._tr_fallback(
                        "tui.calibration.done",
                        "Calibration finished ({profile}).",
                        profile=profile)
                else:
                    # Drop the optional "({profile})" parenthetical instead
                    # of rendering an empty "()" in every locale.
                    template = self._tr_fallback(
                        "tui.calibration.done",
                        "Calibration finished ({profile}).")
                    done_text = re.sub(
                        r"\s*[\(\uff08]\s*\{profile\}\s*[\)\uff09]",
                        "", template).strip()
                self._append(done_text, "system")
            return
        self._calibration_progress = dict(progress)
        self._dirty = True
        line = self._calibration_progress_line(progress)
        if line and line != self._calibration_progress_last:
            self._calibration_progress_last = line
            self.activity.append(line)

    def _calibration_progress_line(self, progress: dict) -> str:
        parts = []
        step = _as_int(progress.get("step"), 0)
        total = _as_int(progress.get("total"), 0)
        pct = _as_float(progress.get("percent"), 0.0)
        message = str(progress.get("message") or "").strip()
        phase = str(progress.get("phase") or "").strip()
        profile = str(progress.get("profile") or "").strip()
        label = self._tr_fallback("tui.calibration.progress", "Calibrating")
        if profile:
            label += f" {profile}"
        if step > 0:
            parts.append(f"step {step}" + (f"/{total}" if total > 0 else ""))
        if pct > 0:
            parts.append(f"{min(100.0, max(0.0, pct)):.0f}%")
        if message:
            parts.append(message)
        elif phase:
            parts.append(phase)
        return label + (
            " \u00b7 " + " \u00b7 ".join(parts) if parts else "...")

    def _tr_fallback(self, key: str, default: str, **kw) -> str:
        """i18n lookup with an inline English default (no locale edit here).

        Slice 1C adds the catalogue keys; until then the English default
        renders instead of the raw key."""
        got = i18n.t(key, lang=self.lang, **kw)
        return default if got == key else got

    def _apply_event(self, kind: str, fields: dict,
                     source: str = "live") -> None:
        if not isinstance(fields, dict):
            fields = {}
        if not self._remember_event(kind, fields, source):
            return
        kind = str(kind or "")
        if kind == "calibration_progress":
            # WP-9900A: live local-calibration progress instead of a silent
            # wait. The calibration contract may instead call
            # show_calibration_progress directly; both paths tolerate a
            # callback not yet wired (defensive no-op).
            self._apply_calibration_progress(fields)
            return
        if kind == "llm_stream":
            # TUI-03: stream `delta_content` live into the active assistant
            # entry and accumulate `delta_reasoning` into a collapsible live
            # reasoning block (Ctrl+O / /think-view), instead of discarding both.
            phase = str(fields.get("phase") or "")
            tokens = _as_int(fields.get("tokens_so_far"))
            speed = _as_float(fields.get("tok_per_sec"))
            d_reasoning = str(fields.get("delta_reasoning") or "")
            d_content = str(fields.get("delta_content") or "")
            if d_reasoning:
                self._live_reasoning = (
                    self._live_reasoning + d_reasoning)[-40000:]
            if d_content:
                self._live_content = (self._live_content + d_content)[-40000:]
            if d_reasoning or d_content:
                self._live_active = True
            label = "thinking..." if phase == "reasoning" else "generating..."
            self._stream_phase = phase
            self._stream_status = (f"[{label} {tokens} tok]" if self.interactive else
                                   f"[{label} {tokens} tok | {speed:.1f} tok/s]")
            self._dirty = True
            return
        if kind == "llm_start":
            self._reset_tool_dedupe()
            self._stream_status = ""
            self._stream_phase = ""
            self._live_content = ""
            self._live_reasoning = ""
            self._live_active = False
            self._live_reasoning_expanded = False
            provider = str(fields.get("provider") or "")
            model = str(fields.get("model") or "")
            label = (f"{provider}/{model}" if provider and model
                     else model or provider or "model")
            phase = str(fields.get("phase") or "")
            tail = f" ({phase})" if phase else ""
            self.activity.append(f"[llm] Waiting for {label}...{tail}")
        elif kind == "rate_limit":
            cancel_ev = getattr(self, "_cancel_event", None)
            if cancel_ev is not None and cancel_ev.is_set():
                self._stream_status = "cancelling..."
                self._dirty = True
                return
            provider = str(fields.get("provider") or "provider")
            phase = str(fields.get("phase") or "")
            hard_quota = bool(fields.get("hard_quota"))
            try:
                reset_at = float(fields.get("reset_at") or 0.0)
            except (TypeError, ValueError):
                reset_at = 0.0
            try:
                remaining = float(fields.get("remaining_s"))
            except (TypeError, ValueError):
                remaining = max(0.0, reset_at - time.time()) if reset_at else 0.0
            if remaining <= 0:
                try:
                    remaining = max(0.0, float(fields.get("retry_after_s") or 0.0))
                except (TypeError, ValueError):
                    remaining = 0.0
            reset_txt = ""
            if reset_at:
                reset_txt = (", resets " +
                             time.strftime("%H:%M:%S", time.localtime(reset_at)))
            auto_resume = bool(getattr(
                self.cfg, "auto_resume_rate_limits", False))
            try:
                retry_after = float(fields.get("retry_after_s") or remaining)
            except (TypeError, ValueError):
                retry_after = remaining
            # Short cooldowns wait inline inside LLMClient even with
            # auto_resume off; long cooldowns only wait in place when
            # auto-resume is on (hook/authorized wait). Otherwise "resuming"
            # would promise a continuation that already terminated.
            will_resume = bool(
                not hard_quota
                and (auto_resume or retry_after <= _MAX_INLINE_RATE_WAIT))
            if will_resume:
                self._stream_status = (
                    f"[rate limited by {provider} \u2014 resuming in "
                    f"{remaining:.0f}s; press Esc/Ctrl+C to cancel{reset_txt}]")
            else:
                why = ("hard quota exhausted" if hard_quota
                       else "auto-resume is off")
                self._stream_status = (
                    f"[rate limited by {provider} \u2014 paused ({why})"
                    f"{reset_txt}; press Esc/Ctrl+C to cancel]")
            if phase != "waiting":
                self.activity.append(self._stream_status)
                self.clear_run_grants()
            self._dirty = True
            return
        elif kind == "rate_limit_resume":
            cancel_ev = getattr(self, "_cancel_event", None)
            if cancel_ev is not None and cancel_ev.is_set():
                self._stream_status = "cancelling..."
                self._dirty = True
                return
            self.clear_run_grants()
            self.revalidate_policy_grants()
            self._stream_status = "[rate limit reset; resuming]"
            self.activity.append(self._stream_status)
            self._dirty = True
            return
        elif kind == "complex_auto":
            text = str(fields.get("text") or "")
            if text:
                self.activity.append(text)
                self._append(text, "system")
        elif kind in ("step", "step_rejected"):
            action = str(fields.get("action") or fields.get("name") or "step")
            detail = str(fields.get("detail") or fields.get("file") or "")
            if fields.get("file") and fields.get("file") not in detail:
                detail = f"{fields['file']} {detail}".strip()
            now_t = time.monotonic()
            if fields.get("duration_ms") is not None:
                dur_ms = max(0, _as_int(fields.get("duration_ms"), 0))
            else:
                dur_ms = 0
            self._last_step_t = now_t
            output = str(fields.get("output_preview")
                         or fields.get("output") or fields.get("preview")
                         or fields.get("obs") or fields.get("reason") or "")
            failure = ("rejected" if kind == "step_rejected"
                       else _tool_failure(fields, output))
            if not output and fields.get("obs_chars"):
                output = f"({int(fields['obs_chars'])} chars observed)"
            turn = self._tool_turn(fields)
            target = self._tool_event_target(fields)
            target_key = (turn, action.strip().lower(), target)
            key = (turn, "step", action.strip().lower(), target)
            existing = self._tool_dedupe_keys.get(key)
            if existing is None:
                existing = self._tool_recent_target(
                    self._tool_call_targets, target_key)
            if existing is not None:
                # The same invocation was already recorded (as a tool_call or
                # an earlier step). Keep one line/card; refresh its timing and
                # attach the persisted observation/error text when it arrives.
                card = self.get_tool_card(existing)
                if card is not None:
                    if dur_ms:
                        card["duration_ms"] = dur_ms
                    if output and (failure or not card.get("output")):
                        card["output"] = _untrusted_text(output)
                    if failure or card["ok"] is None:
                        card.update(ok=not failure, failure=failure)
                self._tool_dedupe_keys[key] = existing
                self._dirty = True
                return
            self.activity.append(f"{action} {detail}".rstrip())
            card = self.add_tool_card(action, detail, ok=not failure, duration_ms=dur_ms,
                                      output=output, failure=failure)
            self._tool_dedupe_keys[key] = int(card["id"])
            self._tool_step_targets[target_key] = (
                time.monotonic(), int(card["id"]))
        elif kind == "tool_call":
            name = str(fields.get("name") or fields.get("action") or "tool")
            args = str(fields.get("args") or fields.get("detail") or "")
            call_id = str(fields.get("id") or f"tc-{len(self.tool_cards) + 1}")
            turn = self._tool_turn(fields)
            target_key = (turn, name.strip().lower(),
                          self._tool_event_target(fields))
            if call_id in self._tool_call_starts:
                # Exact duplicate delivery of a call already on screen.
                self._dirty = True
                return
            key = (turn, "call", name.strip().lower(),
                   self._tool_args_signature(fields))
            existing = self._tool_dedupe_keys.get(key)
            if existing is None:
                existing = self._tool_recent_target(
                    self._tool_step_targets, target_key)
            if existing is not None:
                # A `step` event already described this invocation: reuse its
                # card so the result still updates the right line.
                if call_id:
                    self._tool_call_starts[call_id] = (
                        time.monotonic(), existing)
                    self._tool_call_card_ids[call_id] = existing
                self._tool_dedupe_keys[key] = existing
                self._dirty = True
                return
            self.activity.append(f"{name} {args}".rstrip())
            card = self.add_tool_card(name, args, ok=None, duration_ms=0,
                                      output="")
            self._tool_dedupe_keys[key] = int(card["id"])
            if call_id:
                self._tool_call_starts[call_id] = (time.monotonic(), card["id"])
                self._tool_call_card_ids[call_id] = int(card["id"])
            self._tool_call_targets[target_key] = (
                time.monotonic(), int(card["id"]))
        elif kind == "tool_result":
            call_id = str(fields.get("id") or "")
            name = str(fields.get("name") or fields.get("action") or "tool")
            preview = str(fields.get("output_preview")
                          or fields.get("preview")
                          or fields.get("output") or fields.get("obs")
                          or fields.get("message") or fields.get("reason") or "")
            failure = _tool_failure(fields, preview)
            dur_ms = _as_int(fields.get("duration_ms"), 0)
            started = self._tool_call_starts.pop(call_id, None)
            if started is not None:
                t0, cid = started
                if not dur_ms:
                    dur_ms = max(1, int((time.monotonic() - t0) * 1000))
            else:
                cid = self._tool_call_card_ids.get(call_id)
            card = self.get_tool_card(cid) if cid is not None else None
            if card is not None:
                if dur_ms:
                    card["duration_ms"] = dur_ms
                # A duplicate success must not erase a recorded refusal.
                if card["ok"] is not False or failure in ("denied", "rejected"):
                    card.update(ok=not failure, failure=failure)
                    if preview:
                        card["output"] = _untrusted_text(preview)
            else:
                card = self.add_tool_card(name, str(fields.get("args") or ""),
                                          ok=not failure, duration_ms=dur_ms,
                                          output=preview, failure=failure)
                if call_id:
                    self._tool_call_card_ids[call_id] = card["id"]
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
            # WP-91103B: fresh (non-cached) input -- explicit when the
            # payload carries it, else the honest prompt-minus-cached read
            # of the same call (cached==0 means every input token was fresh).
            fresh = fields.get("fresh_input_tokens")
            fresh = _as_int(fresh) if fresh is not None else max(0, pt - cached)
            self._event_fresh += fresh
            self._event_calls += 1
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
        elif kind in ("subagent_start", "subagent_started", "subagent_finished",
                      "subagent_failed", "subagent_cancelled"):
            # WP-91103B: the footer's live counter must reflect reality --
            # increment on a fresh start (a new run_id with the same child id
            # is a fresh card, not a double count) and drop the child on any
            # terminal event.
            cid = str(fields.get("child_id") or fields.get("session_id") or "")
            if kind in ("subagent_start", "subagent_started"):
                self._subagent_live_ids.add(cid or str(len(self._subagent_live_ids)))
            else:
                self._subagent_live_ids.discard(cid)
            self._event_active_subagents = len(self._subagent_live_ids)
            self._dirty = True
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
                              if k not in ("t", "kind", "session_id", "seq")}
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
            thread.join(timeout=0.3)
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
                   snapshot["folds"], self._usage_telemetry_key(snapshot))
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

    def clear_run_grants(self) -> None:
        """W074: clear run-scoped grants at run end and pause/resume boundaries."""
        self._run_allows.clear()
        self._run_external_write_allows.clear()
        self._run_local_service_allows.clear()
        ctx = getattr(self, "_run_ctx", None)
        broker = getattr(ctx, "permission_broker", None) if ctx is not None else None
        clear = getattr(broker, "clear_run_grants", None)
        if callable(clear):
            try:
                clear()
            except Exception:
                pass

    def clear_session_grants(self) -> None:
        """W074: expire all run- and session-scoped grants when policy changes."""
        self.clear_run_grants()
        self._session_allows.clear()
        self._external_write_allows.clear()
        self._local_service_allows.clear()
        self._local_service_ports.clear()

    def revalidate_policy_grants(self) -> bool:
        """W074: recompute policy fingerprint and expire session grants on change."""
        from .. import policy as policy_mod
        fp = policy_mod.policy_fingerprint(self.cfg, self.root)
        changed = False
        if self._policy_fingerprint is None:
            self._policy_fingerprint = fp
        elif fp != self._policy_fingerprint:
            self._policy_fingerprint = fp
            self.clear_session_grants()
            changed = True
        ctx = getattr(self, "_run_ctx", None)
        pol = getattr(ctx, "policy", None) if ctx is not None else None
        if pol is not None and hasattr(pol, "revalidate"):
            try:
                if pol.revalidate():
                    self.clear_session_grants()
                    changed = True
            except Exception:
                pass
        return changed

    def active_external_write_roots(self) -> tuple[Path, ...]:
        """Session-granted external write folders (non-broad, non-denylisted)
        for dynamic sandbox bind-mounts."""
        out: dict[str, Path] = {}
        for k in list(self._external_write_allows | self._run_external_write_allows):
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

    # --- WP-9906B: two-step brokered external move/delete gate ---------------
    EXT_BROKER_PATH_CLIP = 40

    @staticmethod
    def _ext_broker_targets(info: dict) -> list[dict]:
        """Normalized target rows for the broker preview. Accepts the
        structured `targets` payload (move: ``{src, dst, size, is_dir}``;
        delete: ``{path, size, is_dir}``) and falls back to the flat
        `canonical_paths` list when `targets` is absent."""
        rows: list[dict] = []
        raw = info.get("targets")
        if isinstance(raw, (list, tuple)):
            for t in raw:
                if isinstance(t, dict):
                    src = str(t.get("src") or t.get("path") or t.get("from")
                              or "")
                    dst = str(t.get("dst") or t.get("to") or "")
                    if not src and dst:
                        src, dst = dst, ""
                    if src:
                        rows.append({"src": src, "dst": dst,
                                     "size": t.get("size"),
                                     "is_dir": bool(t.get("is_dir"))})
                elif isinstance(t, str) and t.strip():
                    rows.append({"src": t.strip(), "dst": "", "size": None,
                                 "is_dir": False})
        if not rows:
            paths = info.get("canonical_paths")
            if isinstance(paths, (list, tuple)):
                for p in paths:
                    text = str(p or "").strip()
                    if text:
                        rows.append({"src": text, "dst": "", "size": None,
                                     "is_dir": False})
        return rows

    @staticmethod
    def _ext_broker_hard_denied(info: dict, rows: list[dict]) -> bool:
        """Hard-denylisted / protected targets get ZERO override. The backend
        refuses them before prompting and flags the refusal in the payload;
        one-shot approvals also set `always_allow_blocked`, so a bare flag
        alone is NOT a hard denial — only an explicit marker (or
        `override_allowed: False`) is. The host denylist itself is re-checked
        defensively so a denylisted target can never be approved even if the
        marker fields are missing from the payload."""
        for flag in ("hard_denied", "zero_override", "protected_host",
                     "denylist_hit", "denylisted"):
            if info.get(flag) is True:
                return True
        hits = info.get("denylist_hits")
        if isinstance(hits, (list, tuple)) and len(hits) > 0:
            return True
        if info.get("always_allow_blocked") \
                and info.get("override_allowed") is False:
            return True
        for row in rows:
            for cand in (str(row.get("src") or ""), str(row.get("dst") or "")):
                if not cand:
                    continue
                try:
                    path = Path(cand)
                    if path.is_absolute() and \
                            security.is_external_always_allow_blocked(
                                path)[0]:
                        return True
                except (OSError, ValueError, RuntimeError):
                    return True
        return False

    @staticmethod
    def _fmt_broker_bytes(n) -> str:
        """Human-readable byte size (``1.5 MiB``); empty for unusable input."""
        try:
            size = float(n)
        except (TypeError, ValueError):
            return ""
        if size < 0:
            return ""
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if size < 1024 or unit == "TiB":
                if unit == "B":
                    return f"{int(size)} {unit}"
                return f"{size:.1f} {unit}"
            size /= 1024.0
        return ""

    def _external_broker_permission(self, info: dict, category: str,
                                    raw_key: str) -> tuple[bool, str]:
        """Two-step cautionary gate for `external_move` / `external_delete`
        (WP-9906B).

        Step 1 is a blocked-by-default interstitial: Enter/EOF keep the
        action blocked; only an explicit review choice reveals the broker
        preview (Step 2), where approval is strictly one-shot — no session
        grant, no Always Allow and no wildcard is ever cached. Hard-denylisted
        or protected targets surface a refusal with ZERO override option."""
        label = {"external_move": "External Move",
                 "external_delete": "External Delete"}.get(
            category, category)
        label = security.CATEGORY_LABELS.get(category, label)
        detail = (str(info.get("detail") or "")
                  or str(info.get("action_summary") or "")).strip()
        rows = self._ext_broker_targets(info)
        op = "move" if category == "external_move" else "delete"
        op_label = label
        item_count = info.get("item_count")
        if not isinstance(item_count, int) or isinstance(item_count, bool) \
                or item_count < 0:
            item_count = len(rows)
        size_text = self._fmt_broker_bytes(info.get("total_size"))
        permanent_delete = bool(info.get("permanent_delete"))
        undo_available = bool(info.get("undo_available"))
        warning = str(info.get("warning") or "")
        hard_denied = self._ext_broker_hard_denied(info, rows)
        allow_cue = personas_mod.persona_label(
            self.cfg, "permission_cue", "Allow?", lang=self.lang)

        # Defensive taint quarantine refusal (the backend enforces this too).
        try:
            from .. import taint as taint_mod
            # Map to a capability the current taint table treats as mutating,
            # so this defensive gate stays effective even if the taint table
            # has not grown external_move/external_delete entries yet (the
            # backend enforces the authoritative gate regardless).
            capability = {"external_move": "write",
                          "external_delete": "delete"}.get(category) \
                or security._CATEGORY_CAPABILITY.get(category) \
                or "external_write"
            tainted, _ = taint_mod.quarantine_gate(capability,
                                                   raw_key or detail)
        except Exception:
            tainted = False
        if tainted:
            self._append("permission: refused under taint quarantine", "warn")
            self._dirty = True
            return False, security.DENIED_MESSAGE

        def _fmt_targets() -> list[str]:
            lines: list[str] = []
            for row in rows:
                src = str(row.get("src") or "")
                dst = str(row.get("dst") or "")
                if op == "move" and dst:
                    lines.append(f"{src} -> {dst}")
                else:
                    lines.append(src)
            return lines

        def _banner(opts_text: str) -> str:
            return self._tt(
                "tui.perm.banner",
                "[Permission Required: {category} ({label}) \u2014 "
                "{detail}] {cue} ({opts}):",
                category=category, label=label, detail=detail[:160],
                cue=allow_cue, opts=opts_text)

        def _ask(opts_text: str, choices: tuple) -> str:
            banner = _banner(opts_text)
            self._set_banner(banner)
            self._append(banner, "activity")
            self._redraw(force=True)
            ring = getattr(self, "_ring_bell", None)
            if callable(ring):
                ring()
            self._perm_waiting = True
            try:
                if self.interactive and not self.screen_reader:
                    answer = self._await_tui_answer(banner, single=True,
                                                    choices=choices)
                else:
                    answer = self._read_answer_line()
            finally:
                self._perm_waiting = False
            self._set_banner("")
            text = (answer or "").strip().lower()
            return text.split()[0] if text else ""

        # --- Step 1: blocked-by-default interstitial -------------------------
        self._append(self._tt(
            "tui.ext.blocked_note",
            "Blocked by default: the model wants to {op} files outside the "
            "project. Nothing has happened yet.", op=op), "warn")
        size_part = (self._tt("tui.ext.total_size", "total size {size}",
                              size=size_text) if size_text else "")
        self._append(self._tt(
            "tui.ext.targets_header",
            "Exact canonical paths ({count}{sep}{size}):",
            count=self._tt("tui.ext.items", "{count} item(s)",
                           count=item_count),
            sep=" \u00B7 " if size_part else "",
            size=size_part), "activity")
        lines = _fmt_targets()
        for line in lines[:self.EXT_BROKER_PATH_CLIP]:
            self._append(f"  {line}", "activity")
        if len(lines) > self.EXT_BROKER_PATH_CLIP:
            self._append(f"  ... ({len(lines) - self.EXT_BROKER_PATH_CLIP}"
                         " more)", "activity")
        opts = self._tt(
            "tui.ext.opts_step1",
            "[n] Keep Blocked (Enter/EOF = keep blocked) / [r] Review "
            "{op}...",
            op=op_label)
        first = _ask(opts, ("r", "n"))
        if first not in ("r", "review"):
            self._append("permission: kept blocked", "warn")
            self._dirty = True
            return False, security.DENIED_MESSAGE

        # --- Step 2: broker preview & one-shot approval ----------------------
        self._append(self._tt(
            "tui.ext.preview_head",
            "Broker preview \u2014 every affected {op} target:", op=op),
            "warn")
        for line in lines:
            self._append(f"  {line}", "diff")
        if warning:
            self._append(warning, "warn")
        elif permanent_delete:
            self._append(self._tt(
                "tui.ext.permanent",
                "Permanent delete \u2014 cannot be undone with /undo"), "warn")
        if undo_available and not permanent_delete:
            self._append(self._tt(
                "tui.ext.undo_note",
                "/undo can reverse this {op} afterwards.", op=op), "activity")
        if hard_denied:
            why_blk = str(info.get("always_allow_block_reason")
                          or "protected host path")
            self._append(self._tt(
                "tui.ext.refusal",
                "Protected host path ({why}): refusal is final \u2014 no "
                "override is available.", why=why_blk), "warn")
            opts = self._tt(
                "tui.ext.opts_blocked",
                "[n] Keep Blocked (Enter/EOF = keep blocked)")
            _ask(opts, ("n",))
            self._append("permission: denied (protected host path)", "warn")
            self._dirty = True
            return False, security.DENIED_MESSAGE
        if op == "delete":
            opts = self._tt(
                "tui.ext.opts_delete",
                "[y] Approve One-Shot Delete / [n] Keep Blocked (Enter)")
        else:
            opts = self._tt(
                "tui.ext.opts_move",
                "[y] Approve One-Time Move / [n] Keep Blocked (Enter)")
        first = _ask(opts, ("y", "n"))
        if first in ("y", "yes", "once"):
            # Strictly one-shot: NO grant is cached and no config knob is
            # flipped — the same request would prompt again from scratch.
            self._append("permission: allowed once (one-shot)", "receipt")
            self._dirty = True
            return True, f"Allowed once ({label})."
        self._append("permission: kept blocked", "warn")
        self._dirty = True
        return False, security.DENIED_MESSAGE

    def _permission_hook(self, info: dict) -> tuple[bool, str]:
        # WP-9107: a stale `_perm_cancel` left by a previously cancelled turn
        # must not silently auto-deny a fresh main-thread escalation. Only
        # honour it while a task is actually running (an in-flight cancel).
        if self._perm_cancel.is_set() and getattr(self, "_task_running", False):
            return False, "Cancelled."
        category = str(info.get("category") or security.CAT_SHELL)
        label = security.CATEGORY_LABELS.get(category, category)
        detail = (str(info.get("detail") or "")
                  or str(info.get("action_summary") or "")).strip()
        raw_key = str(info.get("key") or category)
        setting_key = str(info.get("setting_key") or "")
        project_root_arg = str(info.get("project_root") or "") or str(self.root)
        if category == security.CAT_MODE_ESCALATION:
            key = security._broker_key(security.mode_escalation_scope_key(
                raw_key, setting_key, project_root_arg))
        else:
            key = raw_key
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
        # W074: revalidate policy & expire session grants before checking cache.
        self.revalidate_policy_grants()
        try:
            from .. import policy as policy_mod
            if policy_mod.policy_active(self.cfg, self.root):
                pol = policy_mod.PolicyEngine(self.cfg, root=self.root)
                if pol.approval_policy == "never" or pol.schema_errors:
                    return False, security.DENIED_MESSAGE
        except Exception:
            return False, security.DENIED_MESSAGE
        # WP-9906B: brokered external move/delete use a strictly two-step
        # cautionary gate with one-shot approval only — no session grants, no
        # Always Allow, no wildcard caching, ever.
        if category in ("external_move", "external_delete"):
            return self._external_broker_permission(info, category, raw_key)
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
                       for gk in (self._external_write_allows
                                  | self._run_external_write_allows)):
                    return True, f"Allowed for this session ({label})."
        elif category == security.CAT_LOCAL_SERVICE:
            tainted = False
            try:
                from .. import taint
                tainted, _ = taint.quarantine_gate("local_service", key)
            except Exception:
                tainted = False
            if not tainted and (key in self._local_service_allows
                                or key in self._run_local_service_allows):
                self._local_service_ports.update(service_ports)
                return True, f"Allowed for this session ({label})."
        elif (key in self._session_allows
              or key in self._run_allows
              or (category != security.CAT_MODE_ESCALATION and (
                  f"{category}:*" in self._session_allows
                  or f"{category}:*" in self._run_allows))):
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
        allow_cue = personas_mod.persona_label(
            self.cfg, "permission_cue", "Allow?", lang=self.lang)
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
            self._append(self._tt("tui.perm.target", "Target: {target}",
                                  target=target_shown), "activity")
            if diff_preview:
                diff_lines = diff_preview.splitlines()
                max_diff_lines = 200
                if len(diff_lines) > max_diff_lines:
                    shown_diff = "\n".join(diff_lines[:max_diff_lines]) + (
                        f"\n... ({len(diff_lines) - max_diff_lines} more lines)")
                else:
                    shown_diff = "\n".join(diff_lines)
                self._append(shown_diff, "diff")
            if ext_blocked:
                why_blk = always_allow_block_reason or "protected host path"
                self._append(self._tt("tui.perm.blocked",
                                      "Always Allow blocked: {why}",
                                      why=why_blk), "warn")
                opts = self._tt("tui.perm.opts_external_blocked",
                                "[y] Allow This Edit / [n] Deny")
            else:
                opts = self._tt(
                    "tui.perm.opts_external",
                    "[y] Allow This Edit / [s] Allow Folder for Session / "
                    "[w] Always Allow Folder / [n] Deny")
            banner = self._tt(
                "tui.perm.banner",
                "[Permission Required: {category} ({label}) \u2014 "
                "{detail}] {cue} ({opts}):",
                category=category, label=label,
                detail=target_shown[:160], cue=allow_cue, opts=opts)
        elif category == security.CAT_LOCAL_SERVICE:
            ports_text = (", ".join(f"localhost:{p}" for p in service_ports)
                          if service_ports else "(none)")
            cli_text = service_cli or "(port-only)"
            self._append(
                self._tt("tui.perm.local_service",
                         "Local Service CLI: {cli} | Loopback ports: {ports}",
                         cli=cli_text, ports=ports_text),
                "activity")
            opts = self._tt("tui.perm.opts_local_service",
                            "[y] Allow Once / [s] Allow for Session / [n] Deny")
            banner = self._tt(
                "tui.perm.banner",
                "[Permission Required: {category} ({label}) \u2014 "
                "{detail}] {cue} ({opts}):",
                category=category, label=label,
                detail=detail[:160], cue=allow_cue, opts=opts)
        else:
            opts = self._tt("tui.perm.opts_general",
                            "y = once / s = session / a = always / n = deny")
            if pattern:
                opts += " / " + i18n.t("tui.perm.allow_project", lang=self.lang,
                                       pattern=pattern)
            banner = self._tt(
                "tui.perm.banner",
                "[Permission Required: {category} ({label}) \u2014 "
                "{detail}] {cue} ({opts}):",
                category=category, label=label,
                detail=detail[:160], cue=allow_cue, opts=opts)
        # TUI-05: single-key responses (y/s/p/a/w/n) with Esc to deny, without
        # wiping the unsent draft. Interactive prompts run through the main
        # loop's modal reader (SEC-04); headless keeps the scripted line read.
        if category == security.CAT_EXTERNAL_WRITE:
            choices = ("y", "n") if ext_blocked else ("y", "s", "w", "n")
        elif category == security.CAT_LOCAL_SERVICE:
            choices = ("y", "s", "n")
        else:
            choices = ("y", "s", "a", "n") + (("p",) if pattern else ())
        self._set_banner(banner)
        self._append(banner, "activity")
        self._redraw(force=True)
        # F-12: ring the attention bell when a permission prompt awaits.
        ring = getattr(self, "_ring_bell", None)
        if callable(ring):
            ring()
        self._perm_waiting = True
        try:
            if self.interactive and not self.screen_reader:
                answer = self._await_tui_answer(banner, single=True, choices=choices)
            else:
                answer = self._read_answer_line()
        finally:
            self._perm_waiting = False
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
            self._append("permission: denied", "warn")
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
            self._append("permission: denied", "warn")
            self._dirty = True
            return False, security.DENIED_MESSAGE

        if first in ("y", "yes", "once"):
            self._append("permission: allowed once", "receipt")
            self._dirty = True
            return True, f"Allowed once ({label})."
        if first in ("s", "session"):
            self._session_allows.add(key)
            # External-read grants are scoped to the specific resolved
            # directory key -- never a `external_read:*` wildcard that would
            # cover every out-of-tree path (and an overly broad key is never
            # widened to a prefix here). Mode-escalation grants are already
            # scoped by escalation capability + root, so never wildcard across
            # unrelated capabilities (write vs screenshots/browser).
            if category not in (security.CAT_EXTERNAL_READ,
                                security.CAT_MODE_ESCALATION):
                self._session_allows.add(f"{category}:*")
            self._append("permission: allowed for this session", "receipt")
            self._dirty = True
            return True, f"Allowed for this session ({label})."
        if first in ("a", "all", "always"):
            # TUI-05: "Always Allow" honours `setting_key` (and the category
            # fallback table), flipping the config knob so the tool is
            # standalone-configurable from then on (GUI parity), plus a session
            # allow so this run never re-asks.
            self._session_allows.add(key)
            if category != security.CAT_EXTERNAL_READ:
                # Keep the legacy `category:*` marker for Always Allow. For
                # CAT_MODE_ESCALATION it is a compatibility marker only: the
                # cache check below never matches it (grants remain scoped by
                # escalation capability + project root, WP-9202a).
                self._session_allows.add(f"{category}:*")
            self._apply_always_allow(category, key, setting_key)
            self._append("permission: always allowed", "receipt")
            self._dirty = True
            return True, f"Always allowed ({label})."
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
        self._append("permission: denied", "warn")
        self._dirty = True
        return False, security.DENIED_MESSAGE

    def _apply_always_allow(self, category: str, key: str,
                            setting_key: str = "") -> None:
        """Flip the matching config knob for an "Always Allow" decision (the
        GUI's `_always_allow`, in-memory on the live config + persisted to the
        user config when a knob exists). A request may name its own knob via
        `setting_key`; otherwise the category table applies."""
        setting = setting_key or {
            security.CAT_WEB: "allow_fetch",
            security.CAT_SHELL: "allow_shell",
            security.CAT_PACKAGE_INSTALL: "auto_install_deps",
            security.CAT_TEST_EXECUTION: "enable_run_test_in_gather",
        }.get(category)
        if not setting:
            return
        cfg = self.cfg
        try:
            setattr(cfg, setting, True)
            try:
                cfg.sources[setting] = "tui always allow"
            except Exception:
                pass
        except (TypeError, AttributeError):
            return
        if category == security.CAT_WEB and key:
            hosts = tuple(getattr(cfg, "fetch_allowed_hosts", ()) or ())
            if "*" not in hosts and key not in hosts:
                try:
                    cfg.fetch_allowed_hosts = tuple(hosts) + (key,)
                except Exception:
                    pass

    # --- backend -----------------------------------------------------------
    def _install_cancelable_http(self, client) -> None:
        """Make buffered HTTP calls cancellable from Ctrl-C without touching
        non-TUI transport code: stream at requests level so headers return
        early and register the response for `client.cancel()` to close."""
        if client is None or getattr(client, "_tui_cancelable_http", False):
            return
        orig = getattr(client, "_http_post", None)
        if not callable(orig):
            return

        def _http_post(url, **kw):
            kw2 = dict(kw)
            if not kw2.get("stream"):
                kw2["stream"] = True
            r = orig(url, **kw2)
            lock = getattr(client, "_active_response_lock", None)
            if lock is not None:
                try:
                    with lock:
                        client._active_response = r
                except Exception:
                    pass
            return r

        try:
            client._http_post = _http_post
            client._tui_cancelable_http = True
        except Exception:
            pass

    def _install_cancel_aware_chat(self, client) -> None:
        """Guard a real client's chat calls with the calling worker's cancel
        token so a detached/timed-out run cannot start another model call."""
        if client is None or getattr(client, "_tui_cancel_aware_chat", False):
            return
        orig = getattr(client, "chat", None)
        if not callable(orig):
            return

        def _chat(*args, **kwargs):
            ev = self._worker_cancel_events.get(threading.get_ident())
            if ev is not None and ev.is_set():
                raise llm_mod.CancelledError("Stopped by user.")
            result = orig(*args, **kwargs)
            if ev is not None and ev.is_set():
                raise llm_mod.CancelledError("Stopped by user.")
            return result

        try:
            client.chat = _chat
            client._tui_cancel_aware_chat = True
        except Exception:
            pass

    def _configure_client_for_tui(self, client) -> None:
        """Disable echo_stream on every TUI client (including lazily created
        ones) and bind the active per-run cancellation token."""
        if client is None:
            return
        try:
            client.echo_stream = False
        except Exception:
            pass
        self._install_cancelable_http(client)
        self._install_cancel_aware_chat(client)
        # Clear a stale internal Stop flag from a previous interrupted probe
        # before binding this run's token (the external token still controls
        # cancellation if it is already set).
        reset = getattr(client, "reset_cancel", None)
        if callable(reset):
            try:
                reset()
            except Exception:
                pass
        else:
            flag = getattr(client, "_cancel", None)
            clear = getattr(flag, "clear", None)
            if callable(clear):
                try:
                    clear()
                except Exception:
                    pass
        event = getattr(self, "_cancel_event", None)
        if event is None:
            try:
                event = getattr(self.cfg, "_cancel_event", None)
            except Exception:
                event = None
        if event is not None:
            setter = getattr(client, "set_cancel_event", None)
            if callable(setter):
                try:
                    setter(event)
                except Exception:
                    pass

    def _reset_client_cancel_state(self) -> None:
        """Clear stale Stop state from the client so a later /think or /ask
        probe/check never reports `model check cancelled (Stop pressed)`."""
        client = self.client
        if client is None:
            return
        try:
            setter = getattr(client, "set_cancel_event", None)
            if callable(setter):
                setter(None)
            elif hasattr(client, "cancel_event"):
                try:
                    client.cancel_event = None
                except Exception:
                    pass
        except Exception:
            pass
        reset = getattr(client, "reset_cancel", None)
        if callable(reset):
            try:
                reset()
            except Exception:
                pass
        else:
            flag = getattr(client, "_cancel", None)
            clear = getattr(flag, "clear", None)
            if callable(clear):
                try:
                    clear()
                except Exception:
                    pass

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
        self._configure_client_for_tui(self.client)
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

    def _worker_cancel_requested(self) -> bool:
        ev = self._worker_cancel_events.get(threading.get_ident())
        return bool(ev is not None and ev.is_set())

    def _evict_servers(self) -> None:
        # WP-9208-B2: budgeted runs must not emit pre-budget server probes;
        # the ledger-bound model call starts directly.
        if _tui_budget_active(self.cfg):
            return
        return super()._evict_servers()

    def _refresh_warmup(self, client) -> None:
        if _tui_budget_active(self.cfg):
            return
        check = getattr(client, "check", None)
        warmup = getattr(client, "warmup", None)
        worker_ev = self._worker_cancel_events.get(threading.get_ident())
        run_ev = getattr(self, "_cancel_event", None)

        def _was_cancelled() -> bool:
            if self._worker_cancel_requested():
                return True
            sess_ev = None
            try:
                from .. import session_ctx
                sess = session_ctx.current_session()
                if sess is not None:
                    sess_ev = getattr(sess, "cancel_event", None)
            except Exception:
                sess_ev = None
            for ev in (worker_ev, run_ev, getattr(self, "_cancel_event", None),
                       sess_ev):
                try:
                    if ev is not None and ev.is_set():
                        return True
                except Exception:
                    continue
            return False

        try:
            if _was_cancelled():
                raise llm_mod.CancelledError("Stopped by user.")
            if callable(check):
                check(warn=False)
            if callable(warmup):
                warmup()
            self._last_model_warning = ""
        except llm_mod.CancelledError as exc:
            # A cancelled warmup/check is never a model warning for the next
            # turn; clear the stale client Stop flag only when this run still
            # owns the token (never clobber a newer run's token).
            if getattr(self, "_cancel_event", None) is run_ev:
                self._reset_client_cancel_state()
            raise llm_mod.CancelledError(
                str(exc) or "Stopped by user.") from exc
        except llm_mod.LLMError as exc:
            if _was_cancelled():
                if getattr(self, "_cancel_event", None) is run_ev:
                    self._reset_client_cancel_state()
                raise llm_mod.CancelledError(
                    str(exc) or "Stopped by user.") from exc
            warning = str(exc or "").strip()
            # A detached/abandoned worker whose run token is no longer the
            # active one must never write a stale warning onto a newer turn.
            if getattr(self, "_cancel_event", None) is not run_ev:
                return
            self._last_model_warning = warning
            self._append(f"model warning: {warning}", "error")
        except Exception:
            pass

    # --- task worker -------------------------------------------------------
    def _install_run_runtime(self) -> None:
        """Wire the per-run cancellation, steering and clarifying-question
        hooks onto `self.cfg`, and stop raw streamed tokens from scribbling
        over the alternate screen (TUI-01 / TUI-03).

        The same `threading.Event` is shared by `cfg._cancel_event`, the
        client's token and the bound SessionContext, so Esc/Ctrl+C reaches the
        loop's between-step check AND any in-flight child subprocess.
        """
        import queue
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._cancel_started_at = 0.0
        # Preserve cancel tokens for detached workers that are still running
        # so their abandoned warmup/check cannot mistake a newer turn's token
        # for its own; prune only entries whose threads have exited.
        existing_events = dict(
            getattr(self, "_worker_cancel_events", None) or {})
        try:
            alive_tids = {t.ident for t in threading.enumerate()
                          if t.is_alive()}
        except Exception:
            alive_tids = set()
        self._worker_cancel_events = {
            tid: ev for tid, ev in existing_events.items()
            if tid in alive_tids
        }
        self._last_step_t = None
        try:
            self.cfg._cancel_event = cancel_event
        except Exception:
            pass
        try:
            # W041: only auto-resume-enabled TUI runs get the in-place pause
            # hook; without it a long cooldown parks the pending call instead
            # of ending the task with a misleading "resuming" message.
            if bool(getattr(self.cfg, "auto_resume_rate_limits", False)):
                self.cfg._rate_limit_pause_hook = (
                    self._make_rate_limit_pause_hook(cancel_event))
            else:
                self.cfg.__dict__.pop("_rate_limit_pause_hook", None)
        except Exception:
            pass
        if self.client is not None:
            # Never echo streamed tokens to the real stdout while the
            # split-screen alt-buffer is active (the transcript renders them).
            self._configure_client_for_tui(self.client)
        # Mid-run steering: lines typed while the task runs are queued and
        # delivered at the next step boundary (loop/steering).
        if self.interactive:
            from ..steering import ControlInbox
            self._steer_q = ControlInbox(self._local_control(), queue.Queue(), cancel_event)
            try:
                self.cfg._steer = self._steer_q
            except Exception:
                pass
            try:
                self.cfg._ask_user = self._ask_user_in_tui
            except Exception:
                pass
        else:
            self._steer_q = None

    def _reject_busy(self, action: str) -> bool:
        """Stop requests cancellation; only worker exit makes a restore safe."""
        worker = getattr(self, "_task_thread", None) or getattr(self, "_detached_worker", None)
        if not (getattr(self, "_task_running", False) or getattr(self, "_busy", False)
                or (worker is not None and worker.is_alive())):
            return False
        self._append(
            f"{action} not run: a task is already running. "
            "Stop it (Esc/Ctrl+C) and wait for it to finish, then retry.",
            "error")
        self._dirty = True
        return True

    def _run_in_worker(self, work, on_done=None) -> dict:
        """Run `work` on the `pdc-tui-task` worker thread.

        Interactive: non-blocking — start the worker and return immediately
        with a placeholder holder. The main loop (`_run_interactive`) polls
        `_poll_task()`, pumping live redraws, steering, scrolling, Ctrl+O,
        Ctrl+K, `/btw` and Esc/Ctrl+C cancellation until the worker finishes,
        then runs `on_done(holder)` in the main thread (TUI-01).

        Headless/scripted: a deterministic blocking join, unchanged.
        """
        # WP-9107: a mid-run worker-spawning slash command must not clobber the
        # active task's thread/holder/cancel event. Refuse cleanly and keep the
        # in-flight task running (its thread and cancel token stay untouched).
        if self._reject_busy("Command"):
            return {"result": None, "error": None, "telemetry": {},
                    "done": True, "cancelled": False}
        holder: dict = {"result": None, "error": None, "telemetry": {},
                        "done": False, "cancelled": False}
        self._reset_tool_dedupe()
        self._perm_cancel.clear()
        self._cancel_notice_emitted = False
        self.revalidate_policy_grants()
        if self._local_control().fenced:
            self._control_planes.pop(self._active_session_id)
        plane = self._local_control()
        plane.start_turn()
        self._install_run_runtime()
        self._start_watcher()
        self._install_stream_capture()

        run_cancel = self._cancel_event

        def runner():
            worker_tid = threading.get_ident()
            if run_cancel is not None:
                self._worker_cancel_events[worker_tid] = run_cancel
            events_mod.begin_run()
            try:
                with _TuiBudgetScope(self, holder) as budget:
                    budget.guard()
                    with self._run_session_context():
                        if plane.paused:
                            plane.worker_boundary(run_cancel, finishing=True)
                            plane.begin_atomic()
                        result = work()
                        plane.worker_boundary(run_cancel, finishing=True)
                    detail = budget.check_refusal(result)
                    if detail:
                        raise llm_mod.BudgetExceeded(detail)
                    holder["result"] = result
            except KeyboardInterrupt:
                holder["cancelled"] = True
                holder["error"] = KeyboardInterrupt()
            except RateLimitPausedError as exc:
                # WP-9105 5C: a hosted call handed its pause back to the
                # surface (auto_resume off / hard quota / budget). Show the
                # true reset time + an actionable hint; never re-run work().
                holder["error"] = exc
                self._show_rate_limit_pause(exc)
            except BaseException as exc:          # shown, never silently lost
                holder["error"] = exc
            finally:
                plane.finish_turn()
                try:
                    if (run_cancel is not None
                            and self._worker_cancel_events.get(worker_tid)
                            is run_cancel):
                        self._worker_cancel_events.pop(worker_tid, None)
                except Exception:
                    pass
                holder["telemetry"] = events_mod.end_run()
                holder["done"] = True
                self.clear_run_grants()

        thread = threading.Thread(target=runner, name="pdc-tui-task",
                                  daemon=True)
        self._task_thread = thread
        self._task_holder = holder
        self._task_on_done = on_done
        self._task_running = True
        self._dirty = True
        thread.start()
        if not self.interactive:
            thread.join()
            self._finish_task(holder)
        return holder

    def _dispatch_task(self, work, on_done) -> None:
        """Start `work` and arrange `on_done(holder)` on completion.

        The real `_run_in_worker` runs `on_done` from `_finish_task` (in the
        main loop for interactive, synchronously for headless). Tests that
        stub `_run_in_worker` down to a 1-arg callable returning a holder are
        detected by identity, so the continuation still runs exactly once —
        never a double execution."""
        runner = self._run_in_worker
        real = getattr(type(self), "_run_in_worker", None)
        if getattr(runner, "__func__", None) is real:
            runner(work, on_done=on_done)
        else:
            holder = runner(work)
            on_done(holder)

    def _run_session_context(self):
        """Bind a minimal SessionContext around the worker's run so child
        subprocesses (`tools/execution._session_cancel_event`) and the
        client's cancel check share the same token. The TUI permission broker
        stays the process-global hook (`permission_broker=None`)."""
        try:
            from .. import session_ctx
        except Exception:
            return _null_context()
        ctx = session_ctx.SessionContext(
            root=self.root, cfg=self.cfg, client=self.client,
            permission_broker=None)
        try:
            ctx.cancel_event = self._cancel_event
        except Exception:
            pass
        self._run_ctx = ctx
        return session_ctx.use_session(ctx)

    def _make_rate_limit_pause_hook(self, cancel_event):
        """In-place TUI rate-limit pause/resume hook (W041, daemon parity).

        Installed only when ``auto_resume_rate_limits`` is enabled. The pending
        LLM call parks cooperatively until ``reset_at`` (or Ctrl-C/Esc wakes
        ``cancel_event`` and returns False, so the client aborts with zero
        further requests)."""
        def hook(provider: str, cred_id: str, reset_at: float,
                 retry_after_s: float, hard_quota: bool) -> bool:
            provider = str(provider or "provider")
            try:
                reset_at = float(reset_at or 0.0)
            except (TypeError, ValueError):
                reset_at = 0.0
            if reset_at <= 0.0:
                reset_at = time.time() + max(0.0, float(retry_after_s or 0.0))
            reset_txt = (", resets " + time.strftime(
                "%H:%M:%S", time.localtime(reset_at))) if reset_at else ""
            self.clear_run_grants()
            while True:
                if cancel_event.is_set():
                    self._stream_status = "cancelling..."
                    self._dirty = True
                    return False
                now = time.time()
                remaining = max(0.0, reset_at - now)
                auto_resume = bool(getattr(
                    self.cfg, "auto_resume_rate_limits", False))
                if auto_resume and not hard_quota:
                    if remaining <= 0.0:
                        self.clear_run_grants()
                        self.revalidate_policy_grants()
                        self._on_event("rate_limit_resume",
                                       {"provider": provider})
                        return True
                    self._stream_status = (
                        f"[rate limited by {provider} \u2014 resuming in "
                        f"{remaining:.0f}s; press Esc/Ctrl+C to cancel"
                        f"{reset_txt}]")
                    wait_s = min(0.25, remaining)
                else:
                    why = ("hard quota exhausted" if hard_quota
                           else "auto-resume is off")
                    self._stream_status = (
                        f"[rate limited by {provider} \u2014 paused ({why})"
                        f"{reset_txt}; press Esc/Ctrl+C to cancel]")
                    wait_s = 0.25
                self._dirty = True
                cancel_event.wait(wait_s)
        return hook

    def _show_rate_limit_pause(self, exc) -> None:
        """Surface a clear, actionable rate-limit pause (W041).

        Called from the worker thread when ``RateLimitPausedError`` escapes the
        run (auto_resume off / hard quota / budget / retry cap). Appends the
        true reset time + an honest hint to the activity pane, never falsely
        promising an in-place continuation that already terminated."""
        try:
            cancel_ev = getattr(self, "_cancel_event", None)
            if cancel_ev is not None and cancel_ev.is_set():
                self._stream_status = "cancelling..."
                self._dirty = True
                return
            self.clear_run_grants()
            self.revalidate_policy_grants()
            provider = str(getattr(exc, "provider", "") or "provider")
            try:
                reset_at = float(getattr(exc, "reset_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                reset_at = 0.0
            label = (time.strftime("%H:%M:%S", time.localtime(reset_at))
                     if reset_at else "unknown")
            auto_resume = bool(getattr(self.cfg, "auto_resume_rate_limits", False))
            hard_quota = bool(getattr(exc, "hard_quota", False))
            if hard_quota:
                hint = ("hard quota exhausted; top up or switch credentials/"
                        "providers before retrying")
            elif auto_resume:
                hint = ("auto-resume is on but the task stopped before it could "
                        "resume; re-run the task after the cooldown")
            else:
                hint = ("auto-resume is off; enable "
                        "auto_resume_rate_limits = true or re-run the task to "
                        "continue")
            msg = (f"Rate limited by {provider}: limits reset at {label}; the "
                   f"task is paused. {hint}.")
            self.activity.append(msg)
            self._stream_status = f"[rate limited by {provider}; paused]"
            self._dirty = True
        except Exception:
            pass

    # --- stream capture (TUI-03) ------------------------------------------
    def _install_stream_capture(self) -> None:
        if not self.interactive or self._stream_capture_active:
            return
        self._stream_capture_active = True
        self._prev_stdout = sys.stdout
        self._prev_stderr = sys.stderr
        sys.stdout = _WorkerStreamCapture(self, "stdout")
        sys.stderr = _WorkerStreamCapture(self, "stderr")

    def _restore_stream_capture(self) -> None:
        if not getattr(self, "_stream_capture_active", False):
            return
        self._stream_capture_active = False
        if sys.stdout is not self._prev_stdout and getattr(self, "_prev_stdout", None) is not None:
            sys.stdout = self._prev_stdout
        if sys.stderr is not self._prev_stderr and getattr(self, "_prev_stderr", None) is not None:
            sys.stderr = self._prev_stderr

    def _capture_stream(self, name: str, text: str) -> None:
        text = str(text or "")
        for line in text.splitlines():
            if line.strip():
                self.activity.append(f"[{name}] {line}")
        if len(self.activity) > 200:
            del self.activity[:-200]
        self._dirty = True

    # --- cancellation (TUI-01 / TUI-02) ------------------------------------
    def _terminate_active_procs(self) -> None:
        """Terminate any bound session's child subprocesses/resources."""
        ctx = getattr(self, "_run_ctx", None)
        if ctx is None:
            return
        cancel = getattr(ctx, "cancel", None)
        if callable(cancel):
            try:
                cancel("tui cancel")
            except Exception:
                pass

    def _request_quit(self) -> None:
        """`/quit`/`exit`: stop accepting work and unwind immediately (H5-41).

        The flag is set before anything else, and a running worker is
        cancelled without waiting on it. `_finish_task` skips the command's
        on_done hook while quitting, so slow finalizers (diff refresh, git
        probes, telemetry) can never keep the process alive.
        """
        self._quitting = True
        self._quit = True
        if bool(getattr(self, "_task_running", False)
                or getattr(self, "_busy", False)):
            self._cancel_task()

    def _cancel_task(self) -> None:
        """Cleanly cancel the running task: flag the loop, close the live
        stream, deny pending prompts and terminate child subprocesses —
        never the TUI session itself."""
        plane = getattr(self._steer_q, "plane", None)
        if plane and not plane.fenced:
            plane.submit({"kind": "cancel"})
        for prompt in self._prompt_queue:
            prompt["held"] = True
        cancel_event = getattr(self, "_cancel_event", None)
        if cancel_event is not None:
            try:
                cancel_event.set()
            except Exception:
                pass
        client = self.client
        if client is not None:
            cancel = getattr(client, "cancel", None)
            try:
                if callable(cancel):
                    cancel()
            except Exception:
                pass
        self._perm_cancel.set()
        self._terminate_active_procs()
        self._stream_status = "cancelling..."
        self._stream_phase = ""
        if not self._cancel_started_at:
            self._cancel_started_at = time.monotonic()
        if not self._cancel_notice_emitted:
            self._append("cancelling the running task (the session stays open)",
                         "system")
        self._cancel_notice_emitted = True
        self._dirty = True

    def _cancel_was_announced(self) -> bool:
        """WP-9107 / W010: True when `_cancel_task()` already printed the
        user-visible cancellation notice for the current run."""
        return bool(getattr(self, "_cancel_notice_emitted", False))

    def _emit_cancelled(self, text: str) -> None:
        """Append one cancellation line per run: suppressed when `_cancel_task()`
        already announced cancellation, so the user sees exactly one message."""
        if self._cancel_was_announced():
            return
        self._append(text, "system")

    def _finish_task(self, holder: dict) -> None:
        """Main-thread finalizer: fold the worker's telemetry, stop the
        watcher, restore streams, then run the command's on_done hook."""
        # WP-9107: a cancelled run must not leave `_perm_cancel` set, or the
        # next Ask -> Task/Auto/Goal escalation silently auto-denies.
        self._perm_cancel.clear()
        self.clear_run_grants()
        self._reset_client_cancel_state()
        self._cancel_started_at = 0.0
        # Drop only this finished worker's token; keep entries for detached
        # workers that are still alive so they remain cancellable/identified.
        worker = getattr(self, "_task_thread", None)
        worker_tid = getattr(worker, "ident", None)
        events = getattr(self, "_worker_cancel_events", None)
        if not isinstance(events, dict):
            self._worker_cancel_events = {}
        elif worker_tid is not None:
            try:
                still_alive = bool(worker.is_alive())
            except Exception:
                still_alive = False
            if still_alive:
                self._detached_worker = worker
            else:
                events.pop(worker_tid, None)
        self._poll_events(force=True)
        self._stop_watcher()
        self._restore_stream_capture()
        # Clear the transient status AFTER the final event poll so a late
        # rate-limit countdown record cannot repopulate stale status text.
        self._stream_status = ""
        self._stream_phase = ""
        self._sync_telemetry()
        on_done = self._task_on_done
        self._task_thread = None
        self._task_holder = None
        self._task_on_done = None
        self._task_running = False
        self._run_ctx = None
        self._live_active = False
        self._live_content = ""
        self._live_reasoning = ""
        try:
            if self.cfg is not None:
                self.cfg.__dict__.pop("_steer", None)
                self.cfg.__dict__.pop("_ask_user", None)
                self.cfg.__dict__.pop("_cancel_event", None)
                self.cfg.__dict__.pop("_rate_limit_pause_hook", None)
        except Exception:
            pass
        run_cancel = getattr(self, "_cancel_event", None)
        if on_done is not None and not bool(getattr(self, "_quitting", False)):
            on_done(holder)
        # Keep the cancellation token (and its set state) observable after a
        # quit-time teardown, where callers assert the active worker's token
        # was cancelled. Ordinary turn completion still clears its own token
        # so a detached abandoned worker cannot mistake it for a newer turn's.
        if not bool(getattr(self, "_quitting", False) or
                    getattr(self, "_quit", False)):
            if getattr(self, "_cancel_event", None) is run_cancel:
                self._cancel_event = None

    def _poll_task(self) -> None:
        """Main-loop tick while a task runs: pump live redraws and, when the
        worker finishes, run the finalizer. A blocked non-stream call that
        ignores cancellation is detached after a short grace so the prompt can
        never wedge on `cancelling...`."""
        thread = self._task_thread
        if thread is None or not self._task_running:
            return
        self._idle_tick()
        if not thread.is_alive():
            holder = self._task_holder or {"result": None, "error": None,
                                           "telemetry": {}, "done": True,
                                           "cancelled": False}
            self._finish_task(holder)
            return
        cancel_event = getattr(self, "_cancel_event", None)
        if (cancel_event is not None and cancel_event.is_set()
                and self._cancel_started_at
                and time.monotonic() - self._cancel_started_at >= 0.75):
            self._abandon_cancelled_task(thread)

    def _abandon_cancelled_task(self, thread) -> None:
        """Detach a worker that is still blocked after Stop (e.g. a hung
        non-stream HTTP response) so the interactive prompt returns cleanly."""
        holder = self._task_holder or {"result": None, "error": None,
                                       "telemetry": {}, "done": True,
                                       "cancelled": False}
        holder["done"] = True
        holder["cancelled"] = True
        if holder.get("error") is None:
            holder["error"] = KeyboardInterrupt()
        try:
            client = self.client
            cancel = getattr(client, "cancel", None)
            if callable(cancel):
                cancel()
        except Exception:
            pass
        self._finish_task(holder)

    def _steer_line(self, line: str) -> None:
        """Queue one typed line as a mid-run steering note (TUI-01)."""
        self._control_action("steer", line, local=True)
        self._dirty = True

    def _local_control(self):
        from ..steering import ControlPlane
        sid = self._active_session_id
        if sid not in self._control_planes:
            self._control_planes[sid] = ControlPlane(root_task_id=sid)
        return self._control_planes[sid]

    def _local_snapshot(self):
        from ..control_ui import snapshot
        return snapshot(
            self._local_control(), cfg=self.cfg, queued=len(self._prompt_queue),
            branch=self._store_branch, checkpoint=getattr(self, "_last_checkpoint", ""),
            progress={"phase": self._session_attention(local=True), "step": self._event_active},
            tokens=self.last_telemetry, blockers=[self.last_run_failure],
            approvals=["permission" if self._perm_waiting or self._modal_ready.is_set()
                       else None])

    def _attach_workspace_daemon(self):
        from .. import control_ui
        try:
            code, reply = control_ui.resolve_attachment(root=self.root)
            sid = reply.get("session_id")
            if code != 200 or not sid or not isinstance(reply.get("control"), dict):
                raise ValueError(reply.get("error") or "Daemon session unavailable")
            state = self._daemon_state(sid, reply["control"], reply)
            self._set_attachment(sid, state)
            self._append(self._control_report(state), "system")
        except (OSError, ValueError) as exc:
            self._append(f"Could not attach to daemon: {exc}", "error")

    @staticmethod
    def _daemon_snapshot(sid):
        from .. import control_ui, daemon
        code, reply = control_ui.remote(sid)
        if code != 200 or not isinstance(reply.get("control"), dict):
            raise ValueError(reply.get("error") or "Daemon controls unavailable")
        if reply.get("session_id", sid) != sid:
            raise ValueError("Daemon returned controls for a different session")
        code, meta = daemon.daemon_request("GET", f"/v1/sessions/{sid}", timeout=3.0)
        if code != 200 or meta.get("session_id") != sid:
            raise ValueError(meta.get("error") or "Daemon session unavailable")
        return TuiSession._daemon_state(sid, reply["control"], meta)

    @staticmethod
    def _daemon_state(sid, control, meta):
        """Join the control version to the daemon-owned session metadata."""
        state = dict(control, session_id=sid, task=meta.get("task", ""),
                     session_state=meta.get("state"), root=meta.get("root"),
                     changed_files=meta.get("changed_files", []))
        context = dict(state.get("context") or {})
        context["tokens"] = meta.get("tokens") or context.get("tokens", {})
        state["context"] = context
        if meta.get("state") in ("waiting_permission", "waiting_review"):
            state["pending_approvals"] = state.get("pending_approvals") or [meta["state"]]
        return state

    def _poll_attachment(self):
        """Refresh without blocking keys or overwriting a newer attachment."""
        sid, previous = self._control_remote, self._control_snapshot
        if not sid or self._control_polling or time.monotonic() < self._control_poll_at:
            return
        self._control_polling = True
        self._control_poll_at = time.monotonic() + 1

        def poll():
            try:
                try:
                    state = self._daemon_snapshot(sid)
                except (OSError, ValueError) as exc:
                    state = dict(previous or {}, stale=str(exc))
                with self._write_lock:
                    if (not self._closed and sid == self._control_remote
                            and previous is self._control_snapshot and state != previous):
                        self._control_snapshot = state
                        self._dirty = True
            finally:
                self._control_polling = False

        threading.Thread(target=poll, name="pdc-tui-controls", daemon=True).start()

    def _set_attachment(self, sid, state):
        with self._write_lock:
            if sid != self._control_remote:
                # Keep the unsent editor on first attach; restore each visited
                # editor exactly when returning, without rebinding local work.
                self._attached_editors[self._control_remote] = (self.input_buf, self.cursor_pos)
                if sid in self._attached_editors:
                    self.input_buf, self.cursor_pos = self._attached_editors[sid]
                    self._sync_picker()
            self._control_remote = sid
            self._control_snapshot = state
            self._control_poll_at = time.monotonic() + 1

    def _control_blocked(self, state):
        if self._perm_waiting or self._modal_ready.is_set() or (
                state and state.get("pending_approvals")):
            self._append("Blocked: pending approval. Decide before steering.", "warn")
            return True
        if state and state.get("stale"):
            self._append("Blocked: stale daemon state. Refresh with /control status.", "warn")
            return True
        return False

    def _control_action(self, action, text="", *, local=False, explicit_control=False):
        """Attach for supervision only; ordinary task input stays local."""
        from .. import control_ui
        remote = "" if local else self._control_remote
        try:
            if action in ("attach", "local"):
                remote = text.strip() if action == "attach" else ""
                if action == "attach" and not remote:
                    raise ValueError("Usage: /control attach SESSION_ID")
                action = "status"
            list_hunks = action == "hunks" or (action == "revise-hunk" and not text)
            if remote:
                state = self._control_snapshot
                if action == "status" or list_hunks or state is None or state.get("stale"):
                    state = self._daemon_snapshot(remote)
                    self._set_attachment(remote, state)
            else:
                state = self._local_snapshot()
                if not local:
                    self._set_attachment("", None)
            if action == "status":
                self._append(self._control_report(state), "system")
                return
            if action in ("steer", "queue-next", "queue_next"):
                if self._control_blocked(state):
                    return
                if remote:
                    # Permission requests need not advance the control version.
                    # Check for a newly parked worker without rebasing the command.
                    latest = self._daemon_snapshot(remote)
                    if self._control_blocked(latest):
                        self._set_attachment(remote, latest)
                        return
            if list_hunks:
                self._show_staged_hunks(state)
                return
            request = control_ui.command(state, action, text)
            if request["kind"] == "revise_hunk":
                self._bind_staged_hunk(state, request["payload"],
                                       explicit_control=explicit_control)
            if remote:
                code, reply = control_ui.remote(remote, request)
            else:
                def branch(data):
                    if self._task_running:
                        return "Wait for the current task before branching"
                    previous = self._active_session_id
                    if not self._fork(data["branch"], checkpoint_id=data["checkpoint_id"]):
                        return "Could not fork this conversation"
                    if previous != self._active_session_id:
                        self._control_planes[self._active_session_id] = (
                            self._control_planes.pop(previous))
                    return ""

                def retry(strategy):
                    if not getattr(self, "_retry_task", "") or self._task_running:
                        return "No settled task to retry"
                    return ""

                code, reply = control_ui.submit(
                    self._local_control(), self._active_session_id, request,
                    cfg=self.cfg, enqueue=lambda data: self.queue_add(data["text"]),
                    cancel=self._cancel_task, retry=retry, branch=branch)
                if code == 200 and action == "retry":
                    self.run_task(f"{self._retry_task}\nRetry strategy: {text}")
            if not remote and action == "steer" and code == 200:
                # 'applied' means the control plane accepted a note, not that
                # the model has seen it or acted on it.
                self._append(f"Steering queued for the next model step: {text}", "system")
                return
            self._append(f"{remote or 'local'} · {action} · {reply.get('status', code)}"
                         f" · {reply.get('detail') or reply.get('error', '')}",
                         "system" if code == 200 else "error")
            if remote and code in (200, 409):
                self._control_action("status")
        except (ValueError, OSError) as exc:
            if remote and remote == self._control_remote and action == "status":
                self._control_snapshot = dict(self._control_snapshot or {}, stale=str(exc))
            self._append(str(exc), "error")

    def _ask_user_in_tui(self, text: str) -> str:
        """`cfg._ask_user`, called from the worker thread: signal the main loop
        to show an in-TUI prompt banner and block until it answers (bounded).
        Accessible screen-reader mode uses a synchronous cooked line read
        (the main loop is not reading stdin while the task runs)."""
        if self.screen_reader:
            try:
                self._append(f"? {text}", "activity")
                self._redraw(force=True)
                line = self._readline()
                return "" if line is None else str(line).strip()
            except Exception:
                return ""
        # WP-9107: when already on the main loop thread, answer inline instead
        # of signalling the very thread that pumps `_handle_modal` (which would
        # block for the full 600s modal deadline — the escalation deadlock).
        if threading.get_ident() == getattr(self, "_main_thread_id", None):
            self._append(f"? {text}", "activity")
            self._set_banner(text)
            self._dirty = True
            self._redraw(force=True)
            try:
                return self._read_modal_answer(single=False, choices=())
            finally:
                self._set_banner("")
        self._ask_seq += 1
        seq = self._ask_seq
        self._modal_question = text
        self._modal_kind = "text"
        self._modal_choices = ()
        self._modal_answer = ""
        # Always clear `_modal_done` BEFORE signalling `_modal_ready` so a
        # fast main loop can never clear the fresh answer's done-flag (race).
        self._modal_done.clear()
        self._modal_ready.set()
        self._dirty = True
        deadline = time.monotonic() + 600.0
        while not self._modal_done.is_set():
            if self._perm_cancel.is_set() or self._closed:
                return ""
            if time.monotonic() > deadline:
                return ""
            time.sleep(0.01)
        if seq != self._ask_seq:
            return ""
        return self._modal_answer

    def _await_tui_answer(self, question: str, *, single: bool = False,
                          choices: tuple = ()) -> str:
        """Worker-thread entry for permission prompts: ask the main loop to
        collect the answer (never read stdin here — SEC-04).

        WP-9107: when already running on the main loop thread (e.g. the
        ask -> task/auto/goal escalation inside `handle_line`), read the answer
        inline. The main thread can never block on the `_modal_ready` /
        `_modal_done` handshake it is itself responsible for pumping via
        `_handle_modal` (the 600s escalation deadlock)."""
        if threading.get_ident() == getattr(self, "_main_thread_id", None):
            return self._read_modal_answer(single=single, choices=choices)
        self._modal_question = question
        self._modal_kind = "single" if single else "text"
        self._modal_choices = tuple(choices or ())
        self._modal_answer = ""
        # Always clear `_modal_done` BEFORE signalling `_modal_ready` so a
        # fast main loop can never clear the fresh answer's done-flag (race).
        self._modal_done.clear()
        self._modal_ready.set()
        self._dirty = True
        deadline = time.monotonic() + 600.0
        while not self._modal_done.is_set():
            if self._perm_cancel.is_set() or self._closed:
                return ""
            if time.monotonic() > deadline:
                return ""
            time.sleep(0.01)
        return self._modal_answer

    def _handle_modal(self, first_key=None) -> bool:
        """Main-loop tick: answer a pending worker-thread question (permission
        or clarifying question) without the worker touching stdin."""
        if not self._modal_ready.is_set():
            return False
        single = self._modal_kind == "single"
        choices = self._modal_choices
        self._perm_waiting = True
        try:
            answer = self._read_modal_answer(single=single, choices=choices,
                                             first_key=first_key)
        finally:
            self._perm_waiting = False
        self._modal_answer = answer
        self._modal_ready.clear()
        self._modal_done.set()
        self._dirty = True
        return True

    def _read_modal_answer(self, *, single: bool, choices: tuple, first_key=None) -> str:
        """Collect a permission/answer while the modal banner is up, in the
        main loop: single-key responses, Enter to submit a word, Esc/Ctrl+C to
        deny, and PgUp/PgDn/Wheel/Up/Down to scroll the transcript/diff.
        The user's unsent draft is preserved across the prompt (TUI-05)."""
        saved_input = self.input_buf
        saved_cursor = self.cursor_pos
        buf = ""
        try:
            while True:
                if self._perm_cancel.is_set():
                    return ""
                key = first_key if first_key is not None else self.read_key_event(0.05)
                first_key = None
                if key is None:
                    self._poll_events()
                    if self._dirty:
                        self._redraw()
                    continue
                if key == "PASTE_START":
                    pasted = self._read_bracketed_paste()
                    if pasted:
                        cleaned = _untrusted_text(
                            pasted.replace("\r\n", " ").replace("\r", " ")
                            .replace("\n", " "))
                        buf += cleaned
                        self.input_buf = buf
                        self.cursor_pos = len(buf)
                        self._redraw(force=True)
                    continue
                if key == "ENTER":
                    return buf
                if key in ("CTRL_C", "ESC"):
                    return ""
                if key in ("BACKSPACE", "DELETE"):
                    buf = buf[:-1] if buf else ""
                elif key in ("PAGE_UP", "PAGE_DOWN", "WHEEL_UP", "WHEEL_DOWN",
                             "UP", "DOWN", "SHIFT_UP", "SHIFT_DOWN"):
                    height = self._size()[1]
                    half = max(1, self._transcript_viewport_height(height) // 2)
                    if key in ("PAGE_UP", "SHIFT_UP"):
                        self.scroll_transcript(half if key == "PAGE_UP" else 3)
                    elif key in ("PAGE_DOWN", "SHIFT_DOWN"):
                        self.scroll_transcript(-half if key == "PAGE_DOWN" else -3)
                    elif key in ("WHEEL_UP",):
                        self.scroll_transcript(3)
                    elif key in ("WHEEL_DOWN",):
                        self.scroll_transcript(-3)
                    elif key == "UP":
                        self.scroll_transcript(1)
                    elif key == "DOWN":
                        self.scroll_transcript(-1)
                    self._redraw(force=True)
                    continue
                elif single and not buf and choices and key in choices:
                    return key
                elif len(key) == 1 and key >= " ":
                    buf += key
                self.input_buf = buf
                self.cursor_pos = len(buf)
                self._redraw(force=True)
        finally:
            self.input_buf = saved_input
            self.cursor_pos = saved_cursor
        return buf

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
            snapshot["folds"], self._usage_telemetry_key(snapshot))
        self._dirty = True

    def _report_run_telemetry(self, holder: dict) -> None:
        """The closing aggregate line after a run -- the same `[run: ...]`
        text the CLI prints, so both surfaces tell one tokens/speed story."""
        line = events_mod.run_line(holder.get("telemetry") or {})
        if line:
            self._append(line, "receipt")
        self._report_budget_telemetry(holder)
        # F-12: ring the terminal attention bell when a run finishes.
        ring = getattr(self, "_ring_bell", None)
        if callable(ring):
            ring()

    def _report_budget_telemetry(self, holder: dict) -> None:
        """WP-9208-B2: explicit strict-ceiling vs advisory-estimate summary."""
        info = (holder or {}).get("budget") or {}
        if not isinstance(info, dict) or not info:
            return
        mode = str(info.get("mode") or "")
        try:
            cap = float(info.get("cap") or 0.0)
        except (TypeError, ValueError):
            cap = 0.0
        cap_text = f"{cap:g}"
        if mode == "strict":
            label_key = "cli.budget.label.strict"
        elif mode == "advisory":
            label_key = "cli.budget.label.advisory"
        else:
            label_key = "cli.budget.label.uncapped"
        label = i18n.t(label_key, lang=self.lang, cap=cap_text)
        if label:
            self._append(label, "receipt")
        err = (holder or {}).get("error")
        refused = (bool(info.get("refused"))
                   or _tui_is_budget_refusal(str(err or "")))
        if refused:
            detail = str(info.get("preflight_error") or err or
                         "cost budget refused the run")
            key = ("cli.budget.refusal.strict" if mode == "strict"
                   else "cli.budget.refusal.advisory")
            banner = i18n.t(key, lang=self.lang, message=detail)
            if banner:
                self._append(banner, "error")
        receipt = str(info.get("receipt_path") or "")
        if receipt:
            self._append(
                i18n.t("cli.budget.receipt", lang=self.lang, path=receipt),
                "receipt")
        # WP-9619 completion evidence: current context stays distinct from
        # cumulative usage, and missing receipts never collapse to zero.
        report = info.get("usage_report")
        if not isinstance(report, dict) and info.get("root_task_id"):
            report = self._usage_report(
                scope="tree",
                session_id=str(info.get("session_id") or ""),
                root_task_id=str(info.get("root_task_id") or ""),
                refresh=True,
            )
        if not isinstance(report, dict):
            self._usage_last_error = str(
                info.get("usage_error") or self._usage_last_error
                or "billing ledger unavailable")
        self._append_usage_text(self._usage_report_text(report, detail=False))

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
        self._prompt_queue[i].pop("held", None)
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
        if self._prompt_queue[0].get("held"):
            self._append("Queue held after Stop. Use /queue edit 1 TEXT to requeue.", "system")
            return
        if self._local_control().paused or self._local_control().fenced:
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

    def _record_result(self, task: str, tr, *,
                       checkpoint_id: str = "") -> None:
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
            post_cp = (str(checkpoint_id or "")
                       or str(field(tr, "checkpoint_id", "") or ""))
            # WP-9701 Slice 1B: a refusal that blocked BEFORE any network
            # dispatch (model policy, spend cap, missing credential) surfaces
            # as an error banner with honest zeroed telemetry -- never as a
            # plain assistant "No files were changed." bubble.
            from .. import predispatch as predispatch_mod
            if (not predispatch_mod.result_has_dispatch_activity(tr)
                    and field(tr, "ok", None) is not True
                    and predispatch_mod.is_predispatch_text(reply)):
                self._append(reply.strip(), "error")
                self._append(predispatch_mod.telemetry_text(lang=self.lang),
                             "error")
                self._append(i18n.t("tui.error.predispatch_hint",
                                    lang=self.lang), "error")
            else:
                self._append(reply, "assistant", checkpoint_id=post_cp)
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
        if self.interactive and signum == getattr(signal, "SIGINT", None):
            # TUI-02: with ISIG disabled Ctrl+C arrives as \x03 (handled in the
            # key loop). An external SIGINT must never kill the TUI outright —
            # flag the main loop, which clears the draft or cancels the task.
            self._sigint_pending = True
            self._dirty = True
            return
        if self.interactive:
            # SIGTERM (and any other interactive signal) still tears down, so
            # run()'s finally restores the terminal.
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

    def _winch_handler(self, _signum, _frame):
        """TUI-04: a terminal resize only flags a redraw (the handler must not
        do I/O or take locks); `_size()` re-queries the real size each frame."""
        self._resized = True
        self._dirty = True

    def _install_signal_handlers(self) -> None:
        """Route SIGINT/SIGTERM through `_signal_handler` (TUI-06), and install
        a `SIGWINCH` resize flag on POSIX (TUI-04).

        Interactive sessions install them with the terminal setup; headless
        sessions install them at run() start, since they have no alternate
        screen to restore but still own the process's run lock.
        """
        handlers = [(getattr(signal, "SIGINT", None), self._signal_handler),
                    (getattr(signal, "SIGTERM", None), self._signal_handler),
                    (getattr(signal, "SIGWINCH", None), self._winch_handler)]
        for sig, handler in handlers:
            if sig is None:
                continue
            try:
                self._old_signals[sig] = signal.getsignal(sig)
                signal.signal(sig, handler)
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
        # TUI-05: screen-reader mode keeps the terminal in cooked line mode —
        # no alternate screen or raw keys — so a screen reader reads typed
        # input normally.
        if self.screen_reader:
            # WP-9107 / W010: still install SIGINT/SIGTERM so Ctrl+C cancels
            # the running task with one message and SIGTERM releases the
            # project run.lock (close() restores these handlers).
            self._install_signal_handlers()
            return
        enable_vt_mode(self.stdout)
        self._install_signal_handlers()
        self._enter_raw_mode()
        self._terminal_ready = True
        self._write(_ALT_SCREEN_ON)
        if self.mouse_sgr:
            self._write(_MOUSE_SGR_ON)

    def _restore_terminal(self) -> None:
        try:
            if self._terminal_ready:
                self._terminal_ready = False
                self._write(_ALT_SCREEN_OFF)
        finally:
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
        # WP-9107 / W010: a SIGTERM (KeyboardInterrupt) that lands while a task
        # runs must still cancel the active worker and terminate its child
        # subprocesses before the process goes away, so no worker keeps the tty.
        if getattr(self, "_task_running", False):
            try:
                self._cancel_task()
            except Exception:
                pass
        self._terminate_active_procs()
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
        self._restore_stream_capture()

    # --- run loop ----------------------------------------------------------
    def _idle_tick(self) -> None:
        """Poll events/telemetry and repaint while no key is available."""
        self._poll_attachment()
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
               snapshot["folds"], self._usage_telemetry_key(snapshot))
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
    def _session_attention(self, *, local=False) -> str:
        if self._perm_waiting or self._modal_ready.is_set():
            return "waiting_permission"
        if not local and self._control_remote:
            return self._control_phase(self._control_snapshot or {})
        plane = self._control_planes.get(self._active_session_id)
        if plane and plane.pending_approvals():
            return "waiting_permission"
        if plane and plane.paused:
            return "paused"
        # TUI-04: a task is "running" only while the worker thread is active
        # (`_task_running`), never for the whole session lifetime (`_running`).
        if self._task_running:
            return "running"
        if self.last_run_failure:
            return "failed"
        return "idle"

    def _save_session_ui(self) -> None:
        """Keep the active session's unsent prompt, cursor, scroll and
        attention, so a switch away and back restores them exactly."""
        if self._control_remote:
            self._attached_editors[self._control_remote] = (self.input_buf, self.cursor_pos)
            return
        entry = self._session_ui_state.setdefault(self._active_session_id, {})
        entry.update({"draft": self.input_buf, "cursor": self.cursor_pos,
                      "scroll": self.scroll_offset,
                      "anchor": self._scroll_anchor,
                      "retry_task": getattr(self, "_retry_task", ""),
                      "checkpoint": getattr(self, "_last_checkpoint", ""),
                      "queue": self._prompt_queue,
                      "attention": self._session_attention(),
                      "store_sid": self._store_sid,
                      "store_title": self._store_title,
                      "store_branch": self._store_branch})

    def _restore_session_ui(self, sid: str) -> None:
        entry = self._session_ui_state.get(sid, {})
        self.input_buf = str(entry.get("draft", ""))
        self.cursor_pos = max(0, min(int(entry.get("cursor", len(self.input_buf))),
                                     len(self.input_buf)))
        self.scroll_offset = max(0, int(entry.get("scroll", 0)))
        self._scroll_anchor = entry.get("anchor")
        self._retry_task = entry.get("retry_task", "")
        self._last_checkpoint = entry.get("checkpoint", "")
        self._prompt_queue = entry.get("queue", [])
        self._sync_picker()

    def _hot_swap_session(self, sid: str, title: str) -> None:
        if sid == self._active_session_id:
            return
        self._save_session_ui()
        self._active_session_id = sid
        entry = self._session_ui_state.setdefault(sid, {})
        entry["title"] = title
        self._store_sid = str(entry.get("store_sid") or "")
        self._store_title = str(entry.get("store_title") or title or "")
        self._store_branch = str(entry.get("store_branch") or "")
        if sid != TUI_DEFAULT_SESSION_ID:
            # F-02 / WP-9107: load turns as single transcript entries, sync
            # `_store_sid`, and seed bounded LH1 conversation context.
            if self._load_session_into_transcript(sid, branch_name=self._store_branch):
                entry["store_sid"] = self._store_sid
                entry["store_title"] = self._store_title
                entry["store_branch"] = self._store_branch
            else:
                self.resume_context = ""
                self._resume_ctx_from_store = False
                if self.cfg is not None:
                    try:
                        self.cfg._conversation_context = ""
                        self.cfg._conversation_ctx_meta = {}
                    except Exception:
                        pass
        elif self._store_sid:
            self._load_session_into_transcript(
                self._store_sid, branch_name=self._store_branch)
        else:
            self.resume_context = ""
            self._resume_ctx_from_store = False
            if self.cfg is not None:
                try:
                    self.cfg._conversation_context = ""
                    self.cfg._conversation_ctx_meta = {}
                except Exception:
                    pass
        self._usage_session_id = self._store_sid
        self._usage_root_task_id = ""
        self._usage_ledger_path = ""
        self._usage_report_cache = {}
        self._usage_last_error = ""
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
            attention = self._session_attention(local=True)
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
        rows: dict[str, dict] = {}
        if self._control_remote:
            state = self._control_snapshot or {}
            rows[self._control_remote] = self._switcher_row(
                self._control_remote, f"{self._control_remote} · {state.get('task') or '—'}",
                attention=self._control_phase(state), git_branch=state.get("active_branch"),
                remote=True)
        rows.setdefault(active, self._switcher_row(active, self._live_title(active)))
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
        if row is not None and not row.get("remote"):
            if self._control_remote:
                self._set_attachment("", None)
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

    # --- WP-9705 /sessions grouped browser (Slice 5C) ------------------------
    @staticmethod
    def _sessions_browser_record_row(rec, stats: dict) -> dict:
        """One flat display row from a SessionRecord, tolerating stores that
        predate the v5 org fields (getattr everywhere)."""
        sid = str(getattr(rec, "session_id", "") or "")
        st = stats.get(sid) or {}
        metadata = getattr(rec, "metadata", None) or {}
        return {
            "session_id": sid,
            "title": str(getattr(rec, "title", "") or sid),
            "git_branch": str(getattr(rec, "git_branch", "") or ""),
            "pinned": bool(getattr(rec, "pinned", False)),
            "archived": bool(getattr(rec, "archived", False)),
            "folder": str(getattr(rec, "folder_name", None)
                          or getattr(rec, "folder", "") or ""),
            "tags": tuple(str(t) for t in (getattr(rec, "tags", None) or ())),
            "parent": str(getattr(rec, "parent_session_id", "") or ""),
            "model": str(st.get("model") or metadata.get("model") or ""),
            "turn_count": _as_int(st.get("turn_count"), -1),
            "status_badge": str(st.get("status_badge")
                                or getattr(rec, "status_badge", "") or ""),
            "worktree_status": str(st.get("worktree_status")
                                   or getattr(rec, "worktree_status", "") or ""),
            "attention": "idle",
            "fts": False,
        }

    @staticmethod
    def _sessions_browser_hit_row(hit, stats: dict) -> dict:
        """A minimal row for an FTS-only SearchHit (beyond the list cap)."""
        sid = str(getattr(hit, "session_id", "") or "")
        st = stats.get(sid) or {}
        return {
            "session_id": sid,
            "title": str(getattr(hit, "title", "") or sid),
            "git_branch": str(getattr(hit, "git_branch", "") or ""),
            "pinned": bool(getattr(hit, "pinned", False)),
            "archived": bool(getattr(hit, "archived", False)),
            "folder": str(getattr(hit, "folder_name", None)
                          or getattr(hit, "folder", "") or ""),
            "tags": tuple(str(t) for t in (getattr(hit, "tags", None) or ())),
            "parent": str(getattr(hit, "parent_session_id", "") or ""),
            "model": str(st.get("model") or getattr(hit, "model", "") or ""),
            "turn_count": _as_int(st.get("turn_count")
                                  or getattr(hit, "turn_count", None), -1),
            "status_badge": str(st.get("status_badge")
                                or getattr(hit, "status_badge", "") or ""),
            "worktree_status": str(st.get("worktree_status")
                                   or getattr(hit, "worktree_status", "") or ""),
            "attention": "idle",
            "fts": True,
        }

    def _sessions_browser_load(self, query: str) -> list[dict]:
        """Read-only load of this project's SessionStore sessions (no
        cross-project access), plus session_stats and FTS hits for `query`.
        A read on a store without the v5 fields still works. The listing
        opens the store `read_only` per the WP-9705 contract, so merely
        opening /sessions never runs DDL or creates `.pedacito/`; the
        pin/archive toggle opens a writable store only at the mutation."""
        from .. import session_store
        rows: dict[str, dict] = {}
        try:
            with session_store.SessionStore(self.root, read_only=True) as store:
                stats: dict = {}
                stats_fn = getattr(store, "session_stats", None)
                if callable(stats_fn):
                    try:
                        stats = dict(stats_fn() or {})
                    except Exception:
                        stats = {}
                for rec in (store.list_sessions(
                        limit=SESSIONS_BROWSER_MAX_ROWS,
                        include_archived=True) or ()):
                    row = self._sessions_browser_record_row(rec, stats)
                    if row["session_id"]:
                        rows[row["session_id"]] = row
                q = str(query or "").strip()
                if q:
                    # Contract: FTS via store.search whenever the query is
                    # nonempty; failures fall back to the substring filter.
                    try:
                        for hit in (store.search(
                                q, limit=SESSIONS_BROWSER_MAX_ROWS) or ()):
                            sid = str(getattr(hit, "session_id", "") or "")
                            if not sid:
                                continue
                            if sid in rows:
                                rows[sid]["fts"] = True
                            else:
                                rows[sid] = self._sessions_browser_hit_row(
                                    hit, stats)
                    except Exception:
                        pass
        except Exception:
            return []
        return list(rows.values())

    def _sessions_browser_row_attention(self, row: dict) -> str:
        """Live attention state for a listed session (its own state when
        active, else the saved per-session UI state)."""
        sid = str(row.get("session_id") or "")
        if sid and sid == self._active_session_id:
            try:
                return self._session_attention(local=True)
            except Exception:
                return "idle"
        entry = self._session_ui_state.get(sid) or {}
        return str(entry.get("attention", "idle") or "idle")

    @staticmethod
    def _sessions_browser_row_attention_bad(row: dict) -> bool:
        if str(row.get("attention") or "") in SESSIONS_BROWSER_BAD_ATTENTION:
            return True
        badge = str(row.get("status_badge") or "").strip().lower()
        return bool(badge) and badge not in ("ok", "active", "running", "done")

    @staticmethod
    def _sessions_browser_family_order(rows: list[dict]) -> list[tuple[dict, int]]:
        """Parents first with their fork/children directly beneath them
        (depth 1); chained descendants and children whose parent lives in
        another section stay indented by parent_session_id."""
        ids = {r["session_id"] for r in rows}
        out: list[tuple[dict, int]] = []
        placed: set[str] = set()
        # Roots first (parent not listed in this section), each followed by
        # its immediate children in store order.
        for row in rows:
            sid = row["session_id"]
            if sid in placed or (row["parent"] and row["parent"] in ids):
                continue
            out.append((row, 0))
            placed.add(sid)
            for child in rows:
                if (child["parent"] == sid
                        and child["session_id"] not in placed):
                    out.append((child, 1))
                    placed.add(child["session_id"])
        # Everything left: deeper descendants and cross-section orphans.
        for row in rows:
            sid = row["session_id"]
            if sid in placed:
                continue
            out.append((row, 1 if row["parent"] else 0))
            placed.add(sid)
        return out

    def _sessions_browser_sections(self, rows: list[dict]) -> list[dict]:
        """Ordered, deduplicated sections per contract: `Pinned`, user
        folders (or tag groups), `Active` (needs-attention ahead of plain in
        status grouping), `Archived` last. Each item is
        {"kind": "header", "label": ...} or {"kind": "row", ...+depth}."""
        lang = self.lang
        mode = (self._sessions_browser_group_by
                if self._sessions_browser_group_by in SESSIONS_BROWSER_GROUPS
                else "folder")
        pinned = [r for r in rows if r["pinned"] and not r["archived"]]
        rest = [r for r in rows if not (r["pinned"] and not r["archived"])]
        archived = [r for r in rest if r["archived"]]
        live = [r for r in rest if not r["archived"]]

        groups: list[tuple[str, list[dict]]] = []
        if pinned:
            groups.append((i18n.t("tui.sessions.section.pinned", lang=lang),
                           pinned))
        if mode == "status":
            attention = [r for r in live
                         if self._sessions_browser_row_attention_bad(r)]
            plain = [r for r in live
                     if not self._sessions_browser_row_attention_bad(r)]
            if attention:
                groups.append((i18n.t("tui.sessions.section.attention",
                                      lang=lang), attention))
            if plain:
                groups.append((i18n.t("tui.sessions.section.active",
                                      lang=lang), plain))
        elif mode == "tag":
            tag_map: dict[str, list[dict]] = {}
            untagged: list[dict] = []
            for row in live:
                tags = [t for t in row["tags"] if t.strip()]
                if tags:
                    for tag in tags:
                        tag_map.setdefault(tag, []).append(row)
                else:
                    untagged.append(row)
            for tag in sorted(tag_map):
                groups.append((tag, tag_map[tag]))
            if untagged:
                groups.append((i18n.t("tui.sessions.section.untagged",
                                      lang=lang), untagged))
        else:
            folder_map: dict[str, list[dict]] = {}
            active: list[dict] = []
            for row in live:
                folder = row["folder"].strip()
                if folder:
                    folder_map.setdefault(folder, []).append(row)
                else:
                    active.append(row)
            for name in sorted(folder_map, key=str.casefold):
                groups.append((name, folder_map[name]))
            if active:
                groups.append((i18n.t("tui.sessions.section.active",
                                      lang=lang), active))

        items: list[dict] = []
        for label, group_rows in groups:
            fam = self._sessions_browser_family_order(group_rows)
            items.append({"kind": "header", "label": str(label),
                          "count": len(fam)})
            for row, depth in fam:
                row = dict(row)
                row["kind"] = "row"
                row["depth"] = depth
                items.append(row)
        # Archived is last and collapsed (header + count only); a filter
        # query expands it so archived sessions stay reachable/searchable.
        if archived:
            items.append({"kind": "header",
                          "label": i18n.t("tui.sessions.section.archived",
                                          lang=lang),
                          "count": len(archived)})
            if self._sessions_browser_query.strip():
                for row, depth in self._sessions_browser_family_order(archived):
                    row = dict(row)
                    row["kind"] = "row"
                    row["depth"] = depth
                    items.append(row)
        return items

    def _sessions_browser_refresh(self, keep_sid: str = "") -> None:
        """Reload from the store, rebuild sections and keep the selection on
        `keep_sid` when given (pin/archive)."""
        query = self._sessions_browser_query.strip()
        rows = self._sessions_browser_load(query)
        q_low = query.casefold()
        if q_low:
            filtered = []
            for row in rows:
                hay = " ".join((row["title"], row["folder"], row["git_branch"],
                                row["model"],
                                " ".join(row["tags"]))).casefold()
                if q_low in hay or row.get("fts"):
                    filtered.append(row)
            rows = filtered
        for row in rows:
            row["attention"] = self._sessions_browser_row_attention(row)
        self._sessions_browser_count = len(rows)
        items = self._sessions_browser_sections(rows)
        kept = False
        if keep_sid:
            for i, item in enumerate(items):
                if (item.get("kind") == "row"
                        and item.get("session_id") == keep_sid):
                    self._sessions_browser_index = i
                    kept = True
                    break
        if not kept:
            idx = self._sessions_browser_index
            if idx < 0 or idx >= len(items) \
                    or items[idx].get("kind") != "row":
                idx = min(idx, max(0, len(items) - 1))
                while idx < len(items) and items[idx].get("kind") != "row":
                    idx += 1
                if idx >= len(items):
                    idx = max(0, len(items) - 1)
                    while idx > 0 and items[idx].get("kind") != "row":
                        idx -= 1
                self._sessions_browser_index = idx
        self._sessions_browser_items = items
        self._dirty = True

    def _sessions_browser_set_query(self, query: str) -> None:
        self._sessions_browser_query = str(query or "")
        self._sessions_browser_index = 0
        self._sessions_browser_scroll = 0
        self._sessions_browser_refresh()

    def _sessions_browser_cycle_group(self) -> None:
        cur = (self._sessions_browser_group_by
               if self._sessions_browser_group_by in SESSIONS_BROWSER_GROUPS
               else "folder")
        self._sessions_browser_group_by = SESSIONS_BROWSER_GROUPS[
            (SESSIONS_BROWSER_GROUPS.index(cur) + 1) % len(SESSIONS_BROWSER_GROUPS)]
        self._sessions_browser_scroll = 0
        self._sessions_browser_refresh()

    def _sessions_browser_selected(self) -> dict | None:
        items = self._sessions_browser_items
        idx = self._sessions_browser_index
        if 0 <= idx < len(items) and items[idx].get("kind") == "row":
            return items[idx]
        return None

    def _sessions_browser_move(self, delta: int) -> None:
        """Move over selectable rows (headers are skipped), wrapping."""
        items = self._sessions_browser_items
        if not items or not any(i.get("kind") == "row" for i in items):
            self._dirty = True
            return
        n = len(items)
        idx = self._sessions_browser_index if 0 <= self._sessions_browser_index < n else 0
        step = 1 if int(delta) >= 0 else -1
        moved = 0
        while moved < n:
            idx = (idx + step) % n
            moved += 1
            if items[idx].get("kind") == "row":
                self._sessions_browser_index = idx
                return

    def _sessions_browser_page(self, direction: int) -> None:
        step = max(1, int(getattr(self, "_sessions_browser_view_rows", 10)) - 1)
        for _ in range(step):
            self._sessions_browser_move(step if direction > 0 else -step)

    def _sessions_browser_accept(self) -> None:
        row = self._sessions_browser_selected()
        self._close_sessions_browser()
        if row is None:
            return
        sid = str(row.get("session_id") or "")
        title = str(row.get("title") or sid)
        if sid and sid != self._active_session_id:
            self._hot_swap_session(sid, title)

    def _sessions_browser_toggle(self, field: str) -> None:
        """Explicit write path: `p` toggles pin, `a` toggles archive on the
        selected session (the only mutations the browser performs)."""
        row = self._sessions_browser_selected()
        if row is None:
            return
        sid = str(row.get("session_id") or "")
        if not sid:
            return
        from .. import safety
        from .. import session_store
        try:
            with session_store.SessionStore(self.root) as store:
                if field == "pinned":
                    new_val = not bool(row.get("pinned"))
                    rec = store.set_pinned(sid, new_val)
                    key = ("tui.sessions.pin.done" if new_val
                           else "tui.sessions.unpin.done")
                elif field == "archived":
                    new_val = not bool(row.get("archived"))
                    rec = store.set_archived(sid, new_val)
                    key = ("tui.sessions.archive.done" if new_val
                           else "tui.sessions.unarchive.done")
                else:
                    return
        except Exception as exc:
            self._append(i18n.t("tui.sessions.action.failed", lang=self.lang,
                                error=safety.redact(str(exc))), "error")
            return
        if rec is None:
            self._append(i18n.t("tui.sessions.action.failed", lang=self.lang,
                                error=f"no session {sid}"), "error")
            return
        self._append(i18n.t(key, lang=self.lang,
                            id=_untrusted_text(sid)[:20]), "system")
        self._sessions_browser_refresh(keep_sid=sid)

    def _open_sessions_browser(self) -> None:
        self._save_session_ui()
        self.picker_open = False
        self.picker_items = []
        self._sessions_browser_open = True
        self._sessions_browser_query = ""
        self._sessions_browser_index = 0
        self._sessions_browser_scroll = 0
        self._sessions_browser_refresh()

    def _close_sessions_browser(self) -> None:
        self._save_session_ui()
        self._sessions_browser_open = False
        self._sessions_browser_query = ""
        self._sessions_browser_index = 0
        self._sessions_browser_scroll = 0
        self._sessions_browser_items = []
        self._dirty = True

    def _toggle_sessions_browser(self) -> bool:
        if self._sessions_browser_open:
            self._close_sessions_browser()
        else:
            self._open_sessions_browser()
        return self._sessions_browser_open

    def _sessions_browser_handle_key(self, key: str) -> bool:
        """The browser is modal: every key is consumed while it is open."""
        if key in ("ESC", "CTRL_C"):
            self._close_sessions_browser()
        elif key == "ENTER":
            self._sessions_browser_accept()
        elif key == "UP":
            self._sessions_browser_move(-1)
        elif key == "DOWN":
            self._sessions_browser_move(1)
        elif key in ("WHEEL_UP", "SHIFT_UP"):
            self._sessions_browser_move(-3)
        elif key in ("WHEEL_DOWN", "SHIFT_DOWN"):
            self._sessions_browser_move(3)
        elif key in ("PAGE_UP", "CTRL_U"):
            self._sessions_browser_page(-1)
        elif key in ("PAGE_DOWN", "CTRL_D"):
            self._sessions_browser_page(1)
        elif key in ("TAB", "g"):
            self._sessions_browser_cycle_group()
        elif key == "p":
            self._sessions_browser_toggle("pinned")
        elif key == "a":
            self._sessions_browser_toggle("archived")
        elif key == "BACKSPACE":
            self._sessions_browser_set_query(self._sessions_browser_query[:-1])
        elif len(key) == 1 and key >= " ":
            self._sessions_browser_set_query(
                self._sessions_browser_query + key)
        self._dirty = True
        return True

    def _close_any_overlay(self) -> bool:
        """Close whichever overlay/popup is open (Esc priority, WP-9107).

        Returns True when an overlay was open and has now been closed, so the
        caller can keep Esc from falling through to task cancellation."""
        if getattr(self, "_switcher_open", False):
            self._close_session_switcher()
            return True
        if getattr(self, "_sessions_browser_open", False):
            self._close_sessions_browser()
            return True
        if getattr(self, "slash_popup_open", False):
            self._slash_popup_dismiss()
            return True
        if getattr(self, "picker_open", False):
            self.picker_dismiss()
            return True
        if getattr(self, "btw_open", False):
            self.btw_open = False
            self.btw_unread = False
            self._btw_seq += 1
            return True
        if getattr(self, "how_open", False):
            self.how_open = False
            self._how_seq += 1
            return True
        return False

    def _run_screen_reader(self) -> int:
        """TUI-05: accessible linear line mode. Cooked line input (no raw keys
        or alternate screen), but still interactive — permission prompts and
        escalations work. While a task runs, the loop pumps events without
        reading stdin (the worker reads permission answers), so the SEC-04
        stdin race never occurs."""
        while not self._quit:
            if not self.screen_reader:
                self._a11y_switched = True
                return 0
            if self._sigint_pending:
                self._sigint_pending = False
                self._handle_ctrl_c()
                if self._quit:
                    break
                continue
            if self._task_running:
                self._poll_task()
                time.sleep(0.05)
                continue
            line = self._readline()
            if line is None:
                break
            if not line.strip():
                continue
            self.handle_line(line)
            self._redraw(force=True)
        # A session exited mid-task must not leave the worker holding the tty
        # (same teardown as `_run_interactive`, WP-9107 / W010).
        if self._task_running:
            self._cancel_task()
            thread = self._task_thread
            if thread is not None:
                try:
                    # H5-41: /quit must not wait on a slow worker or probe.
                    thread.join(timeout=0.2 if self._quitting else 1.0)
                except Exception:
                    pass
            holder = self._task_holder or {}
            holder.setdefault("done", True)
            holder.setdefault("error", None)
            self._finish_task(holder)
        return 0

    def _run_interactive(self) -> int:
        """Raw-key loop: every repaint keeps the prompt and cursor intact.

        While a task runs on the worker thread, this loop keeps ticking — so
        scrolling, Ctrl+O, Ctrl+K, /btw, steering and Esc/Ctrl+C cancellation
        all stay live instead of blocking on `thread.join()` (TUI-01).
        """
        while not self._quit:
            if self.screen_reader:
                self._a11y_switched = True
                return 0
            if self._sigint_pending:
                self._sigint_pending = False
                self._handle_ctrl_c()
                if self._quit:
                    break
                continue
            if self._handle_modal():
                if self._dirty:
                    self._redraw(force=True)
                continue
            key = self.read_key_event(0.05)
            # A worker may have parked between the pre-read check and this
            # key. Give the modal first refusal, including Esc and Ctrl+C.
            if key is not None and self._modal_ready.is_set():
                self._handle_modal(first_key=key)
                self._redraw(force=True)
                continue
            if key is None:
                if self._task_running:
                    self._poll_task()
                else:
                    self._idle_tick()
                continue
            if key == "PASTE_START":
                pasted = self._read_bracketed_paste()
                if pasted:
                    self.handle_paste(pasted)
                    self._redraw()
                continue
            if key == "CTRL_C":
                self._handle_ctrl_c()
                if self._quit:
                    break
                continue
            # Esc closes any open overlay first (never cancelling a running
            # task while a popup is up); only with nothing open does it cancel.
            if key == "ESC":
                if self._close_any_overlay():
                    self._dirty = True
                    continue
                if self._task_running:
                    self._cancel_task()
                    continue
            # Ctrl+D scrolls down when there is scrollback to consume; at the
            # live bottom with an empty prompt it keeps its old "leave" role.
            if key == "CTRL_D" and not self.input_buf \
                    and self.scroll_offset == 0 and not self._task_running:
                break
            self.handle_key(key)
            if self._quit:
                break
            if self._dirty:
                self._redraw()
        # A session exited mid-task must not leave the worker holding the tty.
        if self._task_running:
            self._cancel_task()
            thread = self._task_thread
            if thread is not None:
                try:
                    # H5-41: /quit must not wait on a slow worker or probe.
                    thread.join(timeout=0.2 if self._quitting else 1.0)
                except Exception:
                    pass
            holder = self._task_holder or {}
            holder.setdefault("done", True)
            holder.setdefault("error", None)
            self._finish_task(holder)
        return 0

    def _handle_ctrl_c(self) -> None:
        """TUI-02: Ctrl+C never kills the TUI. A running task is cancelled;
        an idle draft is cleared with a hint; a second empty-draft press
        within 1.5s leaves cleanly."""
        if self._task_running:
            self._cancel_task()
            return
        now = time.monotonic()
        if self.input_buf:
            self.input_buf = ""
            self.cursor_pos = 0
            self._sync_picker()
            self._last_ctrl_c = now
            self._append(self._tt("tui.ctrl_c_draft_cleared",
                                  "Draft cleared. Press Ctrl+C again or "
                                  "/exit to quit."), "system")
            self._dirty = True
        elif now - self._last_ctrl_c <= 1.5:
            self._quit = True
            self._append(i18n.t("tui.goodbye", lang=self.lang), "system")
            self._dirty = True
        else:
            self._last_ctrl_c = now
            self._append(self._tt("tui.ctrl_c_hint",
                                  "Press Ctrl+C again or /exit to quit."),
                         "system")
            self._dirty = True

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
        for line in getattr(self, "_line_pending", []):
            self._append(f"not run (session ended before it could start): "
                         f"{line}", "error")
        self._line_pending.clear()
        self._redraw(force=True)
        return 0

    def run(self, initial_task: str = "") -> int:
        """Paint the session and read commands until EOF or /quit."""
        self._running = True
        # WP-9107: the thread that runs the loop pumps `_handle_modal`; modal
        # prompts asked on this thread are answered inline (never via the
        # `_modal_ready`/`_modal_done` handshake that this thread owns).
        self._main_thread_id = threading.get_ident()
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
                while True:
                    if self.screen_reader:
                        rc = self._run_screen_reader()
                    else:
                        rc = self._run_interactive()
                    if (self._a11y_switched and not self._quit
                            and not self._closed):
                        self._a11y_switched = False
                        continue
                    self._a11y_switched = False
                    return rc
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
