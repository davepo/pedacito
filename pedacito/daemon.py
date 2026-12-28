"""Headless daemon: a loopback-only session registry with warm index sharing.

The daemon owns *sessions*, not one project. Each session gets its own
`SessionContext` (config clone, event bus, permission broker, policy engine,
review queue, resource registry) while the parsed index and the model-lease
manager stay warm and shared. Editors and machine clients attach over a tiny
HTTP/SSE control surface:

    GET    /v1/health
    GET    /v1/sessions
    POST   /v1/sessions                 create or attach
    GET    /v1/sessions/<id>
    DELETE /v1/sessions/<id>
    GET    /v1/sessions/<id>/events     SSE (or JSON with once=1)
    POST   /v1/sessions/<id>/prompt
    POST   /v1/sessions/<id>/cancel
    POST   /v1/sessions/<id>/permission
    POST   /v1/sessions/<id>/review
    POST   /v1/sessions/<id>/steer      queue a steering message
    GET    /v1/sessions/<id>/queue      list queued prompts
    POST   /v1/sessions/<id>/queue      enqueue/edit/cancel/clear prompts
    POST   /v1/sessions/<id>/control    idempotent control command (WP-9316)
    GET    /v1/sessions/<id>/control    control-plane snapshot
    GET    /v1/sessions/<id>/diff       redacted unified diff
    POST   /v1/sessions/<id>/permission/relay   signed remote permission callback
    POST   /v1/blackboard/publish       publish a scoped message
    GET    /v1/blackboard/messages      query scoped messages
    POST   /v1/blackboard/locks         acquire/release an advisory file lock
    GET    /v1/blackboard/locks         list scoped advisory locks
    POST   /v1/quiesce
    POST   /v1/shutdown

Security is deliberately narrow for this milestone: the server binds only a
loopback address, every endpoint requires the per-run bearer token
(``X-Pedacito-Token`` or ``Authorization: Bearer``), and the discovery file is
written atomically under the per-user state folder with 0o600 where the
platform honours it. There is no WAN exposure and no remote bind option.
"""

from __future__ import annotations

import copy
import hmac
import json
import logging
import os
import queue
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from . import daemon_sessions, fileio, permission_recovery, workspace
from .session_ctx import SessionContext, spawn_thread_with_context, use_session
from .llm.errors import CancelledError, RateLimitPausedError

logger = logging.getLogger(__name__)
_DAEMON_BEST_EFFORT_ERRORS = (
    OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
    ImportError, sqlite3.Error,
)

DAEMON_PROTOCOL_VERSION = "0.5.2"
DISCOVERY_FILENAME = "daemon.json"

# WP-4202A: the extended WorkspaceSession lifecycle states.
DAEMON_SESSION_STATES = (
    "idle", "running", "waiting_permission", "waiting_review", "done",
    "failed", "draining", "closed", "paused_rate_limit", "paused_budget",
    "cancelled",
)
# States that count as "busy" for the max_parallel_sessions ceiling.
_ACTIVE_STATES = ("running", "waiting_permission", "waiting_review")

_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
_LOOPBACK_SET = set(_LOOPBACK_HOSTS)

# Sensible cap on request bodies so a client cannot force unbounded reads.
_MAX_BODY_BYTES = 2 * 1024 * 1024
_BODY_TOO_LARGE = object()
# A body whose bytes are not valid JSON (or not decodable) is a caller error:
# refusing it as HTTP 400 keeps a malformed request from silently coercing to
# `{}` and mutating state on a payload the client never actually sent.
_BODY_MALFORMED = object()

# WP-5403b: cap on queued prompts a busy session may hold before the queue
# refuses new items (users can cancel/edit/clear to make room).
MAX_QUEUED_PROMPTS = 20


class SessionResolveError(ValueError):
    """A daemon session could not be resolved unambiguously (WP08)."""

    def __init__(self, status: int, detail: str,
                 *, sessions: list[dict[str, Any]] | None = None,
                 session_id: str = "") -> None:
        super().__init__(detail)
        self.status = int(status)
        self.detail = str(detail)
        self.sessions = list(sessions or [])
        self.session_id = str(session_id or "")


@dataclass
class QueuedPrompt:
    """One prompt queued for a busy session; raw text lives in memory only.

    `text` is the user's intent verbatim in memory; every copy that is
    serialized to a log or event is redacted before it leaves the daemon."""

    item_id: str                 # "q_<8-hex>"
    text: str
    mode: str = "task"           # "task" | "ask" | "auto" | "explain"
    pinned: list[str] = field(default_factory=list)
    execution_mode: str = ""     # optional per-prompt loop override
    created_at: float = field(default_factory=time.time)
    held: bool = False

    def to_dict(self) -> dict[str, Any]:
        out = {
            "item_id": self.item_id,
            "text": self.text,
            "mode": self.mode,
            "pinned": list(self.pinned),
            "held": self.held,
            "created_at": self.created_at,
        }
        if self.execution_mode:
            out["execution_mode"] = self.execution_mode
        return out


_PROMPT_REVIEW_MODES = frozenset({
    "review", "staged", "stage", "staged_review", "stage_review",
})
_PROMPT_DRY_MODES = frozenset({
    "dry_run", "dryrun", "preview", "preview_only", "ask", "explain", "plan",
})
_PROMPT_APPLY_MODES = frozenset({
    "task", "auto", "apply", "write", "code",
})
_LOOP_MODES = ("auto", "two_phase", "interleaved", "direct",
               "micro_step", "deep_refactor")
_DAEMON_MISSING = object()


def resolve_execution_mode_override(body: dict[str, Any] | None = None, *,
                                    execution_mode: Any = None,
                                    loop: Any = None) -> tuple[str, str]:
    """Validate a per-request loop override from a daemon body/runner call.

    Returns ``(mode, error)``; mode is ``""`` when the request did not ask
    for an override. Uses the shared precedence rule: canonical
    ``execution_mode`` wins when explicitly supplied (non-empty), otherwise
    the ``loop`` alias applies. Unknown values are rejected with the
    valid-mode list rather than silently running a different loop.
    """
    from .loop.modes import resolve_loop_override
    data = dict(body or {}) if body is not None else {}
    if execution_mode is None:
        execution_mode = data.get("execution_mode")
        if execution_mode is None or (
                isinstance(execution_mode, str)
                and not execution_mode.strip()):
            execution_mode = data.get("executionMode")
    if loop is None:
        loop = data.get("loop")
    return resolve_loop_override(
        execution_mode=execution_mode, loop=loop)


def _loop_fields_from_decision(decision: Any) -> dict[str, Any]:
    """Canonical loop-selection fields for daemon result payloads."""
    if decision is None:
        return {}
    if hasattr(decision, "to_dict"):
        try:
            data = dict(decision.to_dict() or {})
        except Exception:
            data = {}
    elif isinstance(decision, dict):
        data = dict(decision)
    else:
        data = {}
    mode = str(data.get("mode") or data.get("selected_loop") or "")
    if not mode:
        return {}
    data.setdefault("mode", mode)
    data["selected_loop"] = str(data.get("selected_loop") or mode)
    data.setdefault("rationale", "")
    data.setdefault("signals", {})
    data.setdefault("override_applied", False)
    data.setdefault("fallback_from", "")
    return {
        "selected_loop": mode,
        "loop_selected": mode,
        "loop_rationale": str(data.get("rationale") or ""),
        "execution_decision": data,
    }


def _mode_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on", "review", "staged"):
        return True
    if text in ("0", "false", "no", "n", "off", "dry", "dry_run",
                "dry-run", "preview", "none", ""):
        return False
    return default


def resolve_prompt_mode(body: dict[str, Any] | None, *,
                        default_apply: bool = False) -> tuple[bool, bool, str]:
    """Resolve the explicit prompt mode into (apply, review, mode_name).

    The three modes stay distinct: ``dry_run`` previews without writing,
    ``apply`` writes directly, and ``review`` stages the proposal for an
    explicit sign-off.  A review request never silently becomes a direct
    apply, and a dry run never stages a review.
    """
    data = dict(body or {})
    raw_mode = data.get("mode")
    if raw_mode is None:
        raw_mode = data.get("write")
    mode = str(raw_mode or "").strip().lower().replace("-", "_")
    apply = bool(default_apply)
    review = False
    dry = False
    if mode in _PROMPT_REVIEW_MODES:
        review = True
    elif mode in _PROMPT_DRY_MODES:
        dry = True
    elif mode in _PROMPT_APPLY_MODES:
        apply = True
    if any(k in data for k in ("review", "review_mode", "reviewMode",
                               "staged")):
        value = data.get("review", data.get("review_mode",
                        data.get("reviewMode", data.get("staged"))))
        review = _mode_bool(value, False)
    if any(k in data for k in ("no_review", "noReview")):
        if _mode_bool(data.get("no_review", data.get("noReview")), False):
            review = False
    if any(k in data for k in ("dry_run", "dryRun", "preview")):
        value = data.get("dry_run", data.get("dryRun", data.get("preview")))
        dry = _mode_bool(value, False)
    if any(k in data for k in ("apply", "apply_")):
        apply = _mode_bool(data.get("apply", data.get("apply_")), False)
    # R15-F4: an explicit review request is never silently bypassed, even
    # when conflicting legacy flags (apply/dry_run) are also present.
    if review:
        return False, True, "review"
    if dry:
        return False, False, "dry_run"
    return bool(apply), False, ("apply" if apply else "dry_run")


def _call_daemon_runner(runner: Callable[..., Any], ctx: Any, task: str,
                        apply_: bool, pins: list[str],
                        review: bool, execution_mode: str = "") -> Any:
    """Invoke a daemon runner while keeping legacy signatures working.

    The stock runner accepts an explicit ``review`` flag; older custom/test
    runners may only accept ``(ctx, task, apply_)`` or ``pinned``.  Passing a
    keyword the callable does not accept used to fall back by dropping
    arguments, so resolve the accepted signature before the call.
    """
    import inspect

    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        sig = None
    if sig is None:
        try:
            return runner(ctx, task, apply_, pins, review=bool(review))
        except TypeError:
            try:
                return runner(ctx, task, apply_, pins)
            except TypeError:
                try:
                    return runner(ctx, task, apply_)
                except TypeError:
                    return runner(ctx, task)
    params = sig.parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD
                     for p in params.values())
    has_var_pos = any(p.kind is inspect.Parameter.VAR_POSITIONAL
                      for p in params.values())
    pos_params = [p for p in params.values()
                  if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    kwargs: dict[str, Any] = {}
    if "review" in params:
        kwargs["review"] = bool(review)
    elif "review_" in params:
        kwargs["review_"] = bool(review)
    elif "review_mode" in params:
        kwargs["review_mode"] = bool(review)
    elif has_var_kw:
        kwargs["review"] = bool(review)
    pinned_param = params.get("pinned")
    if pinned_param is not None and pinned_param.kind is not inspect.Parameter.POSITIONAL_ONLY:
        kwargs["pinned"] = list(pins)
    elif has_var_kw:
        kwargs["pinned"] = list(pins)
    if execution_mode:
        if "execution_mode" in params:
            kwargs["execution_mode"] = str(execution_mode)
        elif "loop" in params:
            kwargs["loop"] = str(execution_mode)
        elif has_var_kw:
            kwargs["execution_mode"] = str(execution_mode)

    def _binds(args: list[Any], kw: dict[str, Any]) -> bool:
        try:
            sig.bind(*args, **kw)
            return True
        except TypeError:
            return False

    args = [ctx, task, apply_]
    if _binds(args, kwargs):
        return runner(*args, **kwargs)
    if not has_var_pos and len(pos_params) >= 4 and "pinned" not in kwargs:
        cand = [ctx, task, apply_, list(pins)]
        if _binds(cand, kwargs):
            return runner(*cand, **kwargs)
    if not has_var_pos and len(pos_params) < len(args):
        cand = args[:len(pos_params)]
        if _binds(cand, kwargs):
            return runner(*cand, **kwargs)
    # Last compatibility path: drop the review/pinned/loop extras and trim.
    for key in ("review", "review_", "pinned", "execution_mode", "loop"):
        if key in kwargs:
            trial = dict(kwargs)
            trial.pop(key)
            for cand in ([ctx, task, apply_, list(pins)],
                         [ctx, task, apply_], [ctx, task]):
                if _binds(cand, trial):
                    return runner(*cand, **trial)
    try:
        return runner(ctx, task, apply_)
    except TypeError:
        try:
            return runner(ctx, task, apply_, kwargs.get("pinned"))
        except TypeError:
            return runner(ctx, task)


def _exhausted_budget(ctx: Any) -> str:
    """The ledger's reason when a budget is spent, else '' (never raises)."""
    try:
        ok, reason = ctx.budget_ledger.check()
    except _DAEMON_BEST_EFFORT_ERRORS as exc:
        logger.debug("Could not check session budget: %s", exc)
        return ""
    return "" if ok else str(reason or "budget exceeded")


def _coerce_channel_entries(channels: Any) -> list[dict[str, Any]]:
    """Normalize a ``--channels`` value into relay-channel config dicts.

    Accepts a list of dicts or of ``RelayChannel``-shaped objects. Bare strings
    and unknown shapes are dropped (the caller resolves names against config)."""
    if channels is None:
        return []
    if isinstance(channels, str):
        channels = [c.strip() for c in channels.split(",") if c.strip()]
    out: list[dict[str, Any]] = []
    for entry in channels or ():
        if isinstance(entry, dict):
            out.append(dict(entry))
        elif hasattr(entry, "kind") and hasattr(entry, "url"):
            out.append({
                "name": str(getattr(entry, "name", "") or ""),
                "kind": str(getattr(entry, "kind", "") or ""),
                "url": str(getattr(entry, "url", "") or ""),
                "token_env": str(getattr(entry, "token_env", "") or ""),
                "secret_env": str(getattr(entry, "secret_env", "") or ""),
                "timeout_s": float(getattr(entry, "timeout_s", 120.0) or 120.0),
            })
    return out


def _as_int(value: Any) -> int:
    """Coerce a token/step count from an event payload to a non-negative int."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    """Coerce a cost from an event payload to a float (never raises)."""
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _relay_fingerprint(entry: dict[str, Any]) -> tuple[str, str, str]:
    """The identity of one relay channel: (name, kind, url), normalized.

    A client may only NARROW the daemon's trusted relay set, never introduce an
    arbitrary channel, so the requested entry must name the exact configured
    (name, kind, url) triple to be kept."""
    return (
        str(entry.get("name") or "").strip().lower(),
        str(entry.get("kind") or "").strip().lower(),
        str(entry.get("url") or "").strip(),
    )


def _narrow_relay_channels(trusted: Any, requested: Any) -> list[dict[str, Any]]:
    """Keep only the requested relay channels that match a trusted one.

    `trusted` is the union of the session config's `permission_relay_channels`
    and the daemon's `--channels` default. Every requested entry that is not an
    exact (name, kind, url) match is dropped, so an HTTP body can never add an
    unvalidated relay channel -- it can only select (narrow) from trusted ones."""
    requested_entries = _coerce_channel_entries(requested)
    trusted_entries = _coerce_channel_entries(trusted)
    trusted_fps = {_relay_fingerprint(e) for e in trusted_entries}
    return [e for e in requested_entries
            if _relay_fingerprint(e) in trusted_fps]


# Bus event kinds that advance the live supervision fields on a
# `WorkspaceSession` while a background run executes (BUG-008 / UX #3).
_LIVE_EVENT_KINDS = ("step", "gather_done", "call", "llm_start", "answer")


def _state_path(state_dir: Path | str | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser()
    from . import instance_paths
    return instance_paths.user_state_dir()


def _discovery_path(state_dir: Path | str | None = None) -> Path:
    return _state_path(state_dir) / DISCOVERY_FILENAME


def state_dir_path(state_dir: Path | str | None = None) -> Path:
    """The state directory `daemon`/`agents` read (BUG-5112).

    Exposed so the CLI can name the directory it checked in an empty-list
    message instead of silently talking to a different one."""
    return _state_path(state_dir)


def _format_url(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{int(port)}"


def _daemon_budget_mode(cfg: Any) -> str:
    """Canonical daemon session budget mode: strict vs advisory (or uncapped)."""
    from . import billing
    if bool(getattr(cfg, "strict_cost_budget", False)
            or billing.configured_daily_limit_usd(cfg) > 0.0):
        return billing.BUDGET_MODE_STRICT
    try:
        cap = float(getattr(cfg, "max_cost", 0.0) or 0.0)
    except (TypeError, ValueError):
        cap = 0.0
    return billing.BUDGET_MODE_ADVISORY if cap > 0.0 else "uncapped"


class _DaemonBudgetScope:
    """Bind a durable ``BillingLedger`` around one daemon prompt/background run."""

    def __init__(self, ws: "WorkspaceSession", ctx: SessionContext):
        self.ws = ws
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.root = Path(ctx.root).expanduser() if ctx.root is not None else None
        self.billing = None
        self.ledger = None
        self.active = False
        self.strict = False
        self.max_cost = 0.0
        self.mode = "uncapped"
        self.receipt_path: Path | None = None
        self.root_task_id = ""
        self.preflight_error = ""
        self._ctx = None
        self._closed = False
        self._refused = False

    def __enter__(self):
        from . import billing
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
        self.mode = _daemon_budget_mode(self.cfg)
        self.active = bool(self.strict or self.max_cost > 0.0)
        self.ws.budget_mode = self.mode
        self.ws.receipt_path = ""
        self.ws.budget_root_task_id = ""
        # R14-F4: one daemon session owns one task-scoped ledger. Reusing the
        # session id (instead of minting a fresh random task id per prompt)
        # makes a stale-state retry reopen the same authoritative ledger and
        # refresh actual spend before dispatch instead of granting a new
        # per-task budget. A genuinely new task is a new session/task root;
        # --max-cost/--strict-cost still apply to that task ledger only.
        env_root = str(os.environ.get(
            "PEDACITO_USAGE_ROOT_TASK_ID", "") or "").strip()
        try:
            self.ledger = billing.create_task_ledger(
                env_root or self.ws.session_id,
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
            # Refresh authoritative persisted caps/mode/spend before the run.
            try:
                snap = self.ledger.refresh()
            except Exception:
                snap = {}
            ledger_strict = bool(getattr(self.ledger, "strict", False))
            try:
                ledger_cap = max(0.0, float(
                    getattr(self.ledger, "max_cost_usd", 0.0) or 0.0))
            except (TypeError, ValueError):
                ledger_cap = 0.0
            if ledger_strict:
                self.strict = True
            if ledger_cap > 0.0:
                self.max_cost = ledger_cap
            if self.strict:
                self.mode = billing.BUDGET_MODE_STRICT
            elif self.max_cost > 0.0:
                self.mode = billing.BUDGET_MODE_ADVISORY
            else:
                self.mode = "uncapped"
            self.active = bool(self.strict or self.max_cost > 0.0)
            self.ws.budget_mode = self.mode
            self._ctx = billing.use_ledger(self.ledger, self.cfg)
            self._ctx.__enter__()
            self.root_task_id = str(
                getattr(self.ledger, "root_task_id", "") or "")
            if self.active and self.root is not None and self.root_task_id:
                from . import instance_paths
                self.receipt_path = (
                    instance_paths.project_state_dir(self.root) / "receipts"
                    / f"{self.root_task_id}.json")
            self.ws.receipt_path = (
                str(self.receipt_path) if self.receipt_path else "")
            self.ws.budget_root_task_id = self.root_task_id
            self.ws.usage_ledger_path = str(self.ledger.ledger_path)
            self.ws.usage_root_task_id = self.root_task_id
            self._publish_budget_state(snap)
            try:
                from .session_ctx import bind_usage_ledger
                bind_usage_ledger(
                    self.cfg, self.ledger,
                    root_task_id=self.root_task_id,
                    session_id=str(self.ws.session_id),
                    parent_task_id=str(
                        getattr(self.cfg, "_parent_task_id", "") or ""),
                    campaign_id=str(
                        getattr(self.cfg, "_campaign_id", "") or ""),
                    actor="daemon",
                    role="coordinator",
                    scheduled_task_id=str(
                        getattr(self.cfg, "_scheduled_task_id", "") or ""),
                    retry_of=str(getattr(self.cfg, "_retry_of", "") or ""),
                    attempt_index=int(
                        getattr(self.cfg, "_attempt_id", 1) or 1),
                    model_version=str(
                        getattr(self.cfg, "model_version", "") or ""),
                )
            except Exception:
                pass
            if self.active:
                self.preflight_error = self._preflight_strict_unknown_pricing()
        return self

    def _publish_budget_state(self, snap: dict | None = None) -> dict:
        """Publish authoritative spend/effective limits on the session."""
        if self.ledger is None:
            return {}
        if snap is None:
            try:
                snap = self.ledger.refresh()
            except Exception:
                snap = {}
        snap = snap if isinstance(snap, dict) else {}
        limits = dict(snap.get("effective_limits") or {})
        if not limits:
            try:
                limits = dict(self.ledger.snapshot().get("effective_limits") or {})
            except Exception:
                limits = {}
        try:
            spent = float(snap.get("spent_usd") or 0.0)
        except (TypeError, ValueError):
            spent = 0.0
        try:
            committed = float(snap.get("committed_usd") or spent)
        except (TypeError, ValueError):
            committed = spent
        remaining = snap.get("remaining_usd")
        try:
            remaining = float(remaining) if remaining is not None else None
        except (TypeError, ValueError):
            remaining = None
        try:
            self.ws.budget_scope = str(
                snap.get("budget_scope") or limits.get("scope") or "task")
            self.ws.budget_effective_limits = limits
            self.ws.authoritative_spent_usd = spent
            self.ws.budget_committed_usd = committed
            self.ws.budget_remaining_usd = remaining
        except Exception:
            pass
        return limits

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
            from .llm import BudgetExceeded
            self._refused = True
            raise BudgetExceeded(self.preflight_error)

    def export(self) -> dict:
        if self.ledger is None:
            return {}
        try:
            return self.billing.export_receipt(
                self.ledger, output_path=self.receipt_path)
        except Exception as exc:
            logger.debug("Could not export daemon cost receipt: %s", exc)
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
        if text:
            low = text.lower()
            if any(marker in low for marker in (
                    "strict cost cap", "cost budget exhausted",
                    "cost budget spent", "token budget spent",
                    "strict budget", "budget ceiling", "budget refused",
                    "worst-case bound cannot be reserved",
                    "output token bound")):
                for segment in text.split("\n\n"):
                    seg = segment.strip().strip("[]").strip()
                    if seg and any(marker in seg.lower() for marker in (
                            "strict cost cap", "cost budget exhausted",
                            "cost budget spent", "token budget spent",
                            "strict budget", "budget ceiling",
                            "budget refused")):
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
        text = self._text_from_result(result).lower()
        markers = ("strict cost cap", "cost budget exhausted",
                   "cost budget spent", "token budget spent",
                   "strict budget", "budget ceiling", "budget refused",
                   "worst-case bound cannot be reserved",
                   "output token bound")
        if any(m in text for m in markers) or self.refused_attempts() > 0:
            self._refused = True
            return self.refusal_detail(result)
        return ""

    def __exit__(self, exc_type, exc, tb):
        if self._closed:
            return False
        self._closed = True
        try:
            self.export()
        finally:
            try:
                self._publish_budget_state()
            except Exception:
                pass
            if self._ctx is not None:
                try:
                    self._ctx.__exit__(None, None, None)
                except Exception:
                    pass
                self._ctx = None
            self.ws.budget_mode = self.mode
            self.ws.receipt_path = (
                str(self.receipt_path) if self.receipt_path else "")
            self.ws.budget_root_task_id = self.root_task_id
        return False


@dataclass
class WorkspaceSession:
    """One daemon-owned session and its live lifecycle state."""

    ctx: SessionContext
    state: str = "idle"                 # see DAEMON_SESSION_STATES
    attached_clients: set[str] = field(default_factory=set)
    last_activity: float = field(default_factory=time.time)
    project_root: Path | None = None
    worktree_branch: str = ""
    error: str = ""
    # R15-F3: permission timeout/decision supervision surfaced to headless
    # clients (metadata) instead of disappearing into a silent retry loop.
    last_permission_decision: dict = field(default_factory=dict)
    permission_timeout_count: int = 0
    permission_request_deadline: float = 0.0
    workers: list[threading.Thread] = field(default_factory=list, repr=False)
    # --- WP-4202A additive supervision fields ------------------------------
    task: str = ""
    # Session-level execution-loop override (explicit create/attach setting).
    # Empty means "use ctx.cfg.execution_mode"; per-request prompt overrides
    # are snapshotted at task start and never written here.
    session_execution_mode: str = ""
    progress: dict = field(default_factory=lambda: {
        "phase": "", "step": 0, "max_steps": 0})
    tokens: dict = field(default_factory=lambda: {
        "prompt": 0, "completion": 0, "total": 0})
    cost_usd: float = 0.0
    auto_resume_rate_limits: bool = False
    rate_limit_reset_at: float = 0.0
    rate_limit_provider: str = ""
    journal_wal_id: str = ""
    rate_limit_apply: bool = True
    rate_limit_review: bool = False
    rate_limit_execution_mode: str = ""
    # WP-9105 5C (W041/W074): credential-slot identity and hard-quota flag for
    # the paused call, and the in-place resume signal. A worker parked on a
    # cooldown sets `_rate_limit_worker_parked` and waits on `_rate_limit_resume`;
    # the cooldown watcher signals it (resume the pending call) instead of
    # re-dispatching the whole top-level task via `_spawn_prompt`.
    rate_limit_credential_id: str = ""
    rate_limit_hard_quota: bool = False
    _rate_limit_resume: threading.Event = field(
        default_factory=threading.Event, repr=False, compare=False)
    _rate_limit_worker_parked: bool = False
    # True when a live worker surfaced ``RateLimitPausedError`` and STOPPED
    # (``_park_for_rate_limit(parked_worker=False)``). Such a session must be
    # resumed explicitly; the cooldown watcher never blind-replays it via
    # ``_spawn_prompt`` (which would duplicate already-completed edits).
    _rate_limit_worker_exited: bool = False
    changed_files: list[str] = field(default_factory=list)
    background: bool = False
    # WP-5104: the per-session webhook permission relay (None when the session
    # has no `permission_relay_channels` configured).
    relay: Any = None
    # Steering inbox: messages queued by POST /v1/sessions/<id>/steer are
    # drained by the worker between gather steps (see agent.py steering).
    steering_inbox: "queue.Queue[str]" = field(
        default_factory=queue.Queue, repr=False)
    # WP-5403b: the busy-session prompt queue. Queued prompts auto-fire on a
    # clean run settle; a user Stop/Cancel leaves them intact.
    prompt_queue: list[QueuedPrompt] = field(default_factory=list, repr=False)
    _queue_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False)
    # WP-9009: explicit pinned context the currently-running prompt carries
    # (surfaced by the queue auto-drain so a queued `@file` pin is not dropped).
    pinned: list[str] = field(default_factory=list, repr=False)
    # WP-9208-B2: durable billing mode + exported per-run receipt path.
    budget_mode: str = ""
    receipt_path: str = ""
    budget_root_task_id: str = ""
    usage_ledger_path: str = ""
    usage_root_task_id: str = ""
    # R13-F4/R14-F4: exposed effective limits/scope + authoritative spend.
    budget_scope: str = ""
    budget_effective_limits: dict = field(default_factory=dict)
    authoritative_spent_usd: float = 0.0
    budget_committed_usd: float = 0.0
    budget_remaining_usd: float | None = None
    # WP-9316: per-session control plane, created lazily by ensure_control().
    # Serialises idempotent control commands (steer/queue_next/pause/resume/
    # cancel) against the session's root/attempt/revision and answers each with
    # a stable accepted/pending_boundary/applied/rejected/superseded result.
    control: Any = field(default=None, repr=False, compare=False)
    last_apply: bool = False
    last_review: bool = False
    checkpoint_id: str = ""
    # R15 F1: explicit cancellation forgets the durable restart snapshot;
    # any later prompt/attach re-engages persistence.
    persist_snapshot: bool = True

    @property
    def session_id(self) -> str:
        return self.ctx.session_id

    def _stage_hunk_revision(self, context: dict[str, Any]) -> Any:
        """Validate/stage a hunk revision into this session's real review."""
        from . import control_ui
        return control_ui.stage_hunk_revision(
            getattr(self.ctx, "review_queue", None), context,
            root=self.ctx.root or self.project_root)

    def ensure_control(self) -> Any:
        """Return (creating on first use) this session's :class:`ControlPlane`."""
        if self.control is None:
            from . import steering
            self.control = steering.ControlPlane(
                root_task_id=str(self.budget_root_task_id or self.session_id),
                budget_ok=lambda: not _exhausted_budget(self.ctx),
                stage_hunk=self._stage_hunk_revision)
        return self.control

    def metadata(self) -> dict[str, Any]:
        cfg = self.ctx.cfg
        tokens = dict(self.tokens or {})
        tokens.setdefault("total", int(tokens.get("prompt", 0))
                          + int(tokens.get("completion", 0)))
        out = {
            "session_id": self.ctx.session_id,
            "root": str(self.ctx.root or ""),
            "project_root": str(self.project_root or self.ctx.root or ""),
            "state": self.state,
            "attached_clients": sorted(self.attached_clients),
            "worktree_branch": self.worktree_branch,
            "profile": str(getattr(cfg, "active_profile", "") or ""),
            # `execution_mode` is the effective session default; the explicit
            # session-level override (if any) is surfaced separately so
            # clients can distinguish it from config/profile defaults.
            "execution_mode": (
                str(self.session_execution_mode or "")
                or str(getattr(cfg, "execution_mode", "auto") or "auto")),
            "session_execution_mode": str(self.session_execution_mode or ""),
            "config_execution_mode": str(
                getattr(cfg, "execution_mode", "auto") or "auto"),
            "created_at": self.ctx.created_at,
            "last_activity": self.last_activity,
            # --- WP-4202A additive supervision fields ----------------------
            "task": self.task,
            "progress": dict(self.progress or {}),
            "tokens": tokens,
            "cost_usd": float(self.cost_usd or 0.0),
            "changed_files": list(self.changed_files),
            "error": self.error,
            "auto_resume_rate_limits": bool(self.auto_resume_rate_limits),
            "rate_limit_reset_at": float(self.rate_limit_reset_at or 0.0),
            "rate_limit_provider": self.rate_limit_provider,
            "journal_wal_id": self.journal_wal_id,
            "rate_limit_apply": bool(self.rate_limit_apply),
            "rate_limit_review": bool(self.rate_limit_review),
            "rate_limit_execution_mode": str(
                self.rate_limit_execution_mode or ""),
            "last_apply": bool(self.last_apply),
            "last_review": bool(self.last_review),
            "rate_limit_credential_id": self.rate_limit_credential_id,
            "rate_limit_hard_quota": bool(self.rate_limit_hard_quota),
            "background": bool(self.background),
            # --- WP-5104 additive relay supervision field ------------------
            "relay_channels": self._relay_channel_names(),
            # --- WP-5403b additive prompt-queue supervision field ----------
            "queue_len": len(self.list_prompt_queue()),
            # --- WP-9208-B2 additive billing supervision fields ------------
            "budget_mode": str(
                self.budget_mode or _daemon_budget_mode(cfg)),
            "receipt_path": str(self.receipt_path or ""),
            "budget_root_task_id": str(self.budget_root_task_id or ""),
            "usage_ledger_path": str(self.usage_ledger_path or ""),
            "usage_root_task_id": str(self.usage_root_task_id or ""),
            # R13-F4/R14-F4: effective scope/limits and authoritative spend.
            "budget_scope": str(self.budget_scope or "task"),
            "effective_limits": dict(self.budget_effective_limits or {}),
            "authoritative_spent_usd": float(
                self.authoritative_spent_usd or 0.0),
        }
        try:
            from . import billing as _billing
            _hard_liability = float(_billing.MAX_LIABILITY_RESERVATION_USD)
        except Exception:
            _hard_liability = 2.0
        _limits = dict(self.budget_effective_limits or {})
        _per_call = float(
            _limits.get("per_call_liability_bound_usd") or _hard_liability)
        out["per_call_liability_bound_usd"] = _per_call
        out["hard_liability_ceiling_usd"] = _hard_liability
        out["max_cost_usd"] = float(
            _limits.get("max_cost_usd")
            if _limits.get("max_cost_usd") is not None
            else float(getattr(cfg, "max_cost", 0.0) or 0.0))
        out["budget"] = {
            "mode": str(out["budget_mode"]),
            "strict": str(out["budget_mode"]) == "strict",
            "scope": str(out["budget_scope"]),
            "max_cost_scope": "task",
            "max_cost_usd": float(out["max_cost_usd"]),
            "per_call_liability_bound_usd": _per_call,
            "hard_liability_ceiling_usd": _hard_liability,
            "max_cost_raises_per_call_bound": False,
            "effective_limits": dict(_limits),
            "spent_usd": float(self.authoritative_spent_usd or 0.0),
            "committed_usd": float(self.budget_committed_usd or 0.0),
            "remaining_usd": (
                float(self.budget_remaining_usd)
                if self.budget_remaining_usd is not None else None),
            "receipt_path": str(self.receipt_path or ""),
            "usage_ledger_path": str(self.usage_ledger_path or ""),
        }
        try:
            from . import control_ui
            pending = control_ui.pending_state(
                permission_broker=getattr(self.ctx, "permission_broker", None),
                review_queue=getattr(self.ctx, "review_queue", None),
                root=self.ctx.root or self.project_root,
            )
            for key in (
                "pending_approvals", "pending_permissions",
                "pending_permission_ids", "pending_permission_count",
                "permission_ids", "permission_count",
                "pending_reviews", "pending_review_ids",
                "pending_review_count", "review_ids", "review_count",
            ):
                out[key] = pending.get(key)
            out["pending_approval_count"] = len(
                pending.get("pending_approvals") or [])
            pending_perms = list(out.get("pending_permissions") or [])
            deadlines = []
            for item in pending_perms:
                if not isinstance(item, dict):
                    continue
                try:
                    d = float(item.get("deadline")
                              or item.get("expires_at") or 0.0)
                except (TypeError, ValueError):
                    d = 0.0
                if d > 0.0:
                    deadlines.append(d)
            if deadlines:
                out["pending_permission_deadline"] = min(deadlines)
                out["pending_permission_expires_at"] = min(deadlines)
            else:
                out["pending_permission_deadline"] = 0.0
                out["pending_permission_expires_at"] = 0.0
        except Exception:
            pass
        out["permission_timeout_s"] = float(
            getattr(cfg, "permission_relay_timeout_s", 120.0) or 120.0)
        out["last_permission_decision"] = dict(
            getattr(self, "last_permission_decision", None) or {})
        out["permission_timeout_count"] = int(
            getattr(self, "permission_timeout_count", 0) or 0)
        out["permission_request_deadline"] = float(
            getattr(self, "permission_request_deadline", 0.0) or 0.0)
        return out

    def _relay_channel_names(self) -> list[str]:
        relay = getattr(self, "relay", None)
        if relay is None:
            return []
        try:
            return sorted({ch.name for ch in relay._channels})
        except (AttributeError, TypeError, RuntimeError) as exc:
            logger.debug("Could not enumerate relay channels: %s", exc)
            return []

    def queue_steering(self, message: str) -> None:
        """Queue one steering message for the worker to drain between steps."""
        text = str(message or "").strip()[:4000]
        if text:
            self.steering_inbox.put(text)

    def pending_steering_notes(self) -> list[str]:
        """Steering notes still queued for the worker (oldest first)."""
        try:
            with self.steering_inbox.mutex:
                return [str(item) for item in self.steering_inbox.queue]
        except (AttributeError, TypeError, ValueError):
            return []

    # ------------------------------------------------------------------ #
    # WP-5403b: busy-session prompt queue (thread-safe)
    # ------------------------------------------------------------------ #
    def enqueue_prompt(
        self, text: str, *, mode: str = "task", pinned: list[str] | None = None,
        execution_mode: str = "",
    ) -> QueuedPrompt:
        """Append a prompt to the queue, enforcing ``MAX_QUEUED_PROMPTS``.

        Raises ``ValueError`` when ``text`` is empty or the queue is full."""
        text = str(text or "").strip()
        if not text:
            raise ValueError("prompt text is required")
        if isinstance(pinned, str):
            pinned = [pinned]
        item = QueuedPrompt(
            item_id="q_" + secrets.token_hex(4),
            text=text,
            mode=str(mode or "task"),
            pinned=[str(p) for p in (pinned or []) if str(p)],
            execution_mode=str(execution_mode or "").strip().lower(),
        )
        with self._queue_lock:
            if len(self.prompt_queue) >= MAX_QUEUED_PROMPTS:
                raise ValueError("prompt queue is full")
            self.prompt_queue.append(item)
        return item

    def edit_queued_prompt(self, item_id: str, text: str) -> QueuedPrompt | None:
        """Update a queued item's text in place; ``None`` when not found."""
        text = str(text or "").strip()
        if not text:
            raise ValueError("prompt text is required")
        with self._queue_lock:
            for item in self.prompt_queue:
                if item.item_id == str(item_id):
                    item.text = text
                    item.held = False
                    return item
        return None

    def cancel_queued_prompt(self, item_id: str) -> bool:
        """Remove a queued item by id; ``True`` when it was removed."""
        with self._queue_lock:
            for i, item in enumerate(self.prompt_queue):
                if item.item_id == str(item_id):
                    self.prompt_queue.pop(i)
                    return True
        return False

    def clear_prompt_queue(self) -> int:
        """Empty the queue and return the number of items removed."""
        with self._queue_lock:
            removed = len(self.prompt_queue)
            self.prompt_queue.clear()
            return removed

    def reorder_prompt_queue(self, item_id: str, direction: Any = None, *,
                             index: int | None = None,
                             to_index: int | None = None,
                             delta: int | None = None,
                             move: Any = None) -> bool:
        """Move one queued prompt up/down or to an explicit 0-based index.

        Mutates only the persisted queue order; never pops/executes an item.
        Returns True when the order changed.
        """
        with self._queue_lock:
            n = len(self.prompt_queue)
            if n < 2 and index is None and to_index is None \
                    and not isinstance(direction, int):
                return False
            if isinstance(item_id, int) and not isinstance(item_id, bool) \
                    and isinstance(direction, int) \
                    and not isinstance(direction, bool):
                from_i, target = item_id, direction
                if not (0 <= from_i < n):
                    return False
            else:
                from_i = None
                for i, item in enumerate(self.prompt_queue):
                    if item.item_id == str(item_id):
                        from_i = i
                        break
                if from_i is None:
                    return False
                target = None
                if direction is None and move is not None:
                    direction = move
                if to_index is not None:
                    target = to_index
                elif index is not None:
                    target = index
                elif delta is not None:
                    try:
                        target = from_i + int(delta)
                    except (TypeError, ValueError):
                        return False
                elif isinstance(direction, int) \
                        and not isinstance(direction, bool):
                    target = direction
                else:
                    word = str(direction or "").strip().lower()
                    if word in ("up", "move_up", "higher", "-1"):
                        target = from_i - 1
                    elif word in ("down", "move_down", "lower", "+1"):
                        target = from_i + 1
                    elif word in ("top", "first"):
                        target = 0
                    elif word in ("bottom", "last"):
                        target = n - 1
                    elif word == "":
                        return False
                    else:
                        try:
                            target = int(word)
                        except ValueError:
                            return False
            if not isinstance(target, int) or isinstance(target, bool):
                return False
            target = max(0, min(n - 1, target))
            if target == from_i:
                return False
            item = self.prompt_queue.pop(from_i)
            self.prompt_queue.insert(target, item)
            return True

    def list_prompt_queue(self) -> list[dict]:
        """A snapshot of the queue as JSON-safe dicts (raw text, in memory)."""
        with self._queue_lock:
            return [item.to_dict() for item in self.prompt_queue]

    def pop_next_prompt(self, *, expected: tuple[str, str] | None = None) -> QueuedPrompt | None:
        """Atomically pop the head of the queue, or ``None`` when empty."""
        with self._queue_lock:
            if not self.prompt_queue or self.prompt_queue[0].held:
                return None
            head = self.prompt_queue[0]
            if expected is not None and (head.item_id, head.text) != expected:
                return None
            return self.prompt_queue.pop(0)


class DaemonServer:
    """A loopback HTTP/SSE daemon that owns isolated workspace sessions."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        state_dir: Path | None = None,
        cfg: Any = None,
        runner: Callable[..., Any] | None = None,
        channels: Any = None,
    ) -> None:
        clean_host = str(host or "").strip().lower()
        if clean_host not in _LOOPBACK_SET:
            raise ValueError(
                f"daemon host must be loopback ({', '.join(_LOOPBACK_HOSTS)}); "
                f"refusing {host!r}")
        self.host = clean_host
        self.port = int(port or 0)
        self.state_dir = Path(state_dir).expanduser() if state_dir else None
        self._token = secrets.token_urlsafe(32)
        self._cfg_template = cfg
        self._runner = runner
        self._lock = threading.RLock()
        self._sessions: dict[str, WorkspaceSession] = {}
        self._indexes: dict[str, Any] = {}
        # WP-9009: the set of roots ("" == every root) currently being quiesced.
        # `_prompt` refuses new admission while a session's root is present, so
        # `quiesce()` cannot be undercut by a freshly-admitted run.
        self._quiescing: set[str] = set()
        # SH-2 F4: durable parked permission store in the daemon state dir.
        self._permission_recovery = permission_recovery.PermissionRecoveryStore(
            _state_path(self.state_dir))
        # R15 F1: durable daemon-session snapshots in the same state dir.
        self._durable_sessions = daemon_sessions.DaemonSessionStore(
            _state_path(self.state_dir))
        self._http: Any = None
        self._thread: threading.Thread | None = None
        self._started = False
        self._stopped = threading.Event()
        self._cooldown_stop = threading.Event()
        self._cooldown_thread: threading.Thread | None = None
        self._stop_guard = threading.Lock()
        self._quiesce_hook = self._hook_active_sessions
        # WP-5104: the cross-session blackboard and the default relay channels
        # (from `daemon --channels` or the daemon's own config).
        from .blackboard import BlackboardStore
        self._blackboard = BlackboardStore()
        self._relay_channels_default: list = _coerce_channel_entries(channels)
        from . import leases as leases_mod
        self._leases = leases_mod.default_lease_manager()

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    @property
    def url(self) -> str:
        if self._http is not None:
            host, port = self._http.server_address[:2]
            return _format_url(str(host), int(port))
        return _format_url(self.host, self.port)

    @property
    def token(self) -> str:
        return self._token

    def start(self) -> dict[str, Any]:
        """Bind, serve on a background thread, and publish the discovery file."""
        with self._lock:
            if self._started:
                return self._info()
            from .local_server import LocalHTTPServer

            daemon = self

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, *_args: Any) -> None:  # noqa: D401
                    return

                def do_GET(self) -> None:       # noqa: N802 - http.server API
                    daemon._handle(self, "GET")

                def do_POST(self) -> None:      # noqa: N802
                    daemon._handle(self, "POST")

                def do_DELETE(self) -> None:    # noqa: N802
                    daemon._handle(self, "DELETE")

            self._http = LocalHTTPServer((self.host, self.port), _Handler)
            self._thread = spawn_thread_with_context(
                self._http.serve_forever,
                name="pedacito-daemon-http",
                daemon=True)
            workspace.register_quiesce_hook(self._quiesce_hook)
            self._started = True
            self._stopped.clear()
            self._cooldown_stop.clear()
            # R15 F1: restore durable sessions (same ids/metadata), then
            # SH-2 F4: recover parked permissions onto them (same state dir,
            # original ids/deadline) before publishing the discovery
            # file/serving new clients. Recovery never emits a notification
            # or replays a task, and never resurrects stale authorization.
            self._recover_durable_sessions()
            self._recover_parked_permissions()
            self._cooldown_thread = spawn_thread_with_context(
                self._cooldown_watch, name="pedacito-rate-limit-watcher",
                daemon=True)
            self._write_discovery()
            return self._info()

    def stop(self, *, drain_timeout_s: float = 10.0,
             preserve_pending: bool = True) -> None:
        """Drain workers, close every session and socket, and clean discovery.

        `preserve_pending` (default True) keeps durable parked permission
        records for the next daemon process; explicit cancellation paths
        (`/cancel`, DELETE, ordinary close) always clear them.
        """
        with self._stop_guard:
            self._stop_impl(drain_timeout_s=drain_timeout_s,
                            preserve_pending=preserve_pending)

    def _stop_impl(self, *, drain_timeout_s: float = 10.0,
                   preserve_pending: bool = True) -> None:
        with self._lock:
            if not self._started and self._http is None:
                self._remove_discovery()
                return
            self._started = False
            sessions = list(self._sessions.values())
        # SH-2 F4: preserve durable parked permission records across a daemon
        # stop/restart, while still waking and cancelling live workers below.
        if preserve_pending:
            for ws in sessions:
                # R15 F1: snapshot every session before shutdown so the next
                # daemon process can restore the same ids/metadata/history.
                self._persist_durable_session(ws)
                # Freeze the snapshot: worker teardown below must not
                # overwrite it with a cancelled/idle shutdown state.
                ws.persist_snapshot = False
                broker = getattr(ws.ctx, "permission_broker", None)
                preserve = getattr(
                    broker, "preserve_pending_for_shutdown", None)
                if callable(preserve):
                    try:
                        preserve(True)
                    except Exception as exc:
                        logger.debug(
                            "Could not mark permissions restart-preserved: %s",
                            exc)
                review_queue = getattr(ws.ctx, "review_queue", None)
                preserve_reviews = getattr(
                    review_queue, "preserve_pending_for_shutdown", None)
                if callable(preserve_reviews):
                    try:
                        preserve_reviews(True)
                    except Exception as exc:
                        logger.debug(
                            "Could not mark reviews restart-preserved: %s",
                            exc)
        else:
            for ws in sessions:
                ws.persist_snapshot = False
        self._cooldown_stop.set()
        watcher = self._cooldown_thread
        if watcher is not None and watcher is not threading.current_thread():
            watcher.join(timeout=2.0)
        self._cooldown_thread = None
        deadline = time.monotonic() + max(0.0, float(drain_timeout_s or 0.0))
        for ws in sessions:
            if ws.state != "closed":
                ws.state = "draining"
        # SH1-F4: signal cancellation on every session BEFORE denying pending
        # permissions, so a worker woken from `waiting_permission` observes the
        # cancel token and stops immediately instead of issuing extra steps.
        for ws in sessions:
            ctx = getattr(ws, "ctx", None)
            if ctx is None:
                continue
            cancel_fn = getattr(ctx, "cancel", None)
            try:
                if callable(cancel_fn):
                    cancel_fn("daemon shutdown")
                else:
                    event = getattr(ctx, "cancel_event", None)
                    setter = getattr(event, "set", None)
                    if callable(setter):
                        setter()
            except (OSError, RuntimeError, ValueError) as exc:
                logger.debug("Could not cancel session context: %s", exc)
                try:
                    event = getattr(ctx, "cancel_event", None)
                    setter = getattr(event, "set", None)
                    if callable(setter):
                        setter()
                except Exception:
                    pass
            client = getattr(ctx, "client", None)
            if client is not None:
                client_cancel = getattr(client, "cancel", None)
                if callable(client_cancel):
                    try:
                        client_cancel()
                    except Exception as exc:
                        logger.debug("Could not cancel session client: %s", exc)
        # WP-5104: unblock any worker parked on a permission prompt (local or
        # relay) immediately, so shutdown never hangs on Windows or POSIX while
        # a headless session waits for a remote approve/deny that will never
        # arrive. `deny_all` fails closed (deny) and wakes every waiting slot.
        for ws in sessions:
            broker = getattr(ws.ctx, "permission_broker", None)
            deny = getattr(broker, "deny_all", None)
            if callable(deny):
                try:
                    deny("daemon shutdown")
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.debug("Could not deny pending permission: %s", exc)
                    pass
        while time.monotonic() < deadline:
            if not any(ws.state in (*_ACTIVE_STATES, "draining") and ws.workers
                       for ws in sessions):
                break
            time.sleep(0.02)
        for ws in sessions:
            self.close_session(
                ws.session_id, reason="daemon shutdown",
                preserve_restart=bool(preserve_pending))
            for worker in list(ws.workers):
                try:
                    worker.join(timeout=max(0.0, deadline - time.monotonic()))
                except RuntimeError:
                    pass
        httpd = self._http
        thread = self._thread
        self._http = None
        self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except (OSError, RuntimeError, ValueError) as exc:
                logger.debug("HTTP server shutdown failed: %s", exc)
                pass
            try:
                httpd.server_close()
            except (OSError, RuntimeError) as exc:
                logger.debug("HTTP server close failed: %s", exc)
                pass
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=max(0.1, deadline - time.monotonic()))
            except RuntimeError:
                pass
        workspace.unregister_quiesce_hook(self._quiesce_hook)
        self._remove_discovery()
        self._stopped.set()
        with self._lock:
            self._sessions.clear()
            self._indexes.clear()

    # ------------------------------------------------------------------ #
    # sessions
    # ------------------------------------------------------------------ #
    def create_session(
        self,
        root: Path | str,
        *,
        profile: str = "",
        permission_mode: str = "",
        execution_mode: str = "",
        worktree_name: str = "",
        dirty_policy: str = "refuse",
        relay_channels: Any = None,
        _session_id: str = "",
        _created_at: float = 0.0,
        _root_override: Path | str | None = None,
        _persist: bool = True,
    ) -> WorkspaceSession:
        """Create an isolated session; the index and lease manager stay warm."""
        from . import events as events_mod
        from . import policy as policy_mod
        from . import security

        root_path = Path(root).expanduser().resolve()
        final_root = (
            Path(_root_override).expanduser().resolve()
            if _root_override is not None else root_path)
        mode, mode_error = resolve_execution_mode_override(
            execution_mode=execution_mode)
        if mode_error:
            raise ValueError(mode_error)
        cfg = self._load_cfg(root_path, profile)
        if permission_mode:
            cfg.permission_mode = str(permission_mode).strip().lower()
        if mode:
            cfg.execution_mode = mode
            try:
                if not isinstance(getattr(cfg, "sources", None), dict):
                    cfg.sources = {}
                cfg.sources["execution_mode"] = "daemon /v1/sessions"
            except (AttributeError, TypeError, ValueError):
                pass
        # WP-9009 (ARCH-21): `permission_relay_channels` from the HTTP body may
        # only NARROW the daemon's trusted relay set (session config + daemon
        # `--channels`); an arbitrary channel never survives the gate.
        if relay_channels is not None:
            try:
                trusted = list(
                    getattr(cfg, "permission_relay_channels", None) or [])
                trusted = trusted + list(self._relay_channels_default or [])
                cfg.permission_relay_channels = _narrow_relay_channels(
                    trusted, relay_channels)
            except (TypeError, ValueError):
                cfg.permission_relay_channels = []
        approval = str(getattr(cfg, "approval_policy", "ask") or "ask").lower()
        idx = self._index_for(final_root)
        ctx_kwargs: dict[str, Any] = {
            "root": final_root, "cfg": cfg, "idx": idx, "mode": "daemon",
        }
        if _session_id:
            ctx_kwargs["session_id"] = str(_session_id)
        if _created_at:
            ctx_kwargs["created_at"] = float(_created_at)
        ctx = SessionContext(**ctx_kwargs)
        bus = events_mod.SessionEventBus(
            ctx.session_id, sink=self._root_log(root_path, cfg))
        ctx.event_bus = bus
        bus.add_listener(
            lambda env, _sid=ctx.session_id: self._on_bus_event(_sid, env))
        # The permission broker waits up to `permission_relay_timeout_s` before
        # failing closed (deny), matching the remote relay's own expiry.
        relay_timeout = float(
            getattr(cfg, "permission_relay_timeout_s", 120.0) or 120.0)
        ctx.permission_broker = security.SessionPermissionBroker(
            ctx.session_id,
            approval_policy=approval,
            cancel_event=ctx.cancel_event,
            event_bus=bus,
            interactive=approval != "never",
            timeout_s=relay_timeout,
            cfg=cfg,
            root=root_path,
        )
        # The policy engine is bound AFTER any worktree re-root below: it must
        # resolve paths against the session's FINAL `ctx.root`, never the
        # primary root a worktree session was cloned from.
        if ctx.review_queue is not None:
            try:
                ctx.review_queue.set_listener(
                    lambda review: bus.emit(
                        "review_staged",
                        review_id=review.review_id,
                        files=[d.rel for d in review.diffs
                               if not d.removed_source]))
            except _DAEMON_BEST_EFFORT_ERRORS as exc:
                logger.debug("Could not queue review request: %s", exc)
                pass

        ws = WorkspaceSession(ctx=ctx, state="idle",
                              project_root=root_path,
                              last_activity=time.time(),
                              budget_mode=_daemon_budget_mode(cfg))
        if mode:
            ws.session_execution_mode = mode
        ws.relay = self._build_relay(cfg)
        if worktree_name:
            from . import worktree as worktree_mod
            handle = worktree_mod.create_session_worktree(
                root_path, worktree_name,
                session_id=ctx.session_id,
                dirty_policy=dirty_policy)
            ctx.worktree = handle
            ctx.root = handle.path
            ws.worktree_branch = handle.branch
            # BUG-001: the warm index was loaded from the PRIMARY root, but the
            # agent and edit engine resolve every relative path against
            # `idx.root`. Re-root a copy onto the worktree so reads and writes
            # land in the isolated checkout, never the primary working tree.
            ctx.idx = self._re_root_index(idx, handle.path)
        # WP08/WP02: bind the session's review queue to the FINAL workspace
        # root and durable store before any prompt can stage a review, so
        # hunk revisions have real, revalidatable review identities.
        if ctx.review_queue is not None:
            try:
                ctx.review_queue.root = Path(ctx.root).expanduser().resolve()
                ctx.review_queue.durable = True
            except _DAEMON_BEST_EFFORT_ERRORS as exc:
                logger.debug("Could not bind review queue root: %s", exc)
        ctx.policy = policy_mod.PolicyEngine(
            cfg, root=ctx.root, event_bus=bus,
            budget_ledger=ctx.budget_ledger)
        if ctx.permission_broker is not None:
            ctx.permission_broker._root = ctx.root
            ctx.permission_broker.revalidate_policy(cfg, ctx.root)
        self._wire_permission_recovery(ws)
        with self._lock:
            self._sessions[ctx.session_id] = ws
        # R15 F1: make the session discoverable in project history and keep a
        # durable snapshot for stop/restart recovery.
        self._ensure_history_session(ws)
        if _persist:
            self._persist_durable_session(ws)
        bus.emit("session_created", root=str(ctx.root),
                 project_root=str(root_path),
                 worktree_branch=ws.worktree_branch)
        return ws

    # ------------------------------------------------------------------ #
    # R15 F1: durable daemon session lifecycle, history and restart recovery
    # ------------------------------------------------------------------ #
    @staticmethod
    def _resolved_path_text(value: Any) -> str:
        if value is None or str(value).strip() == "":
            return ""
        try:
            return str(Path(value).expanduser().resolve())
        except (OSError, ValueError):
            return str(value)

    @staticmethod
    def _serialize_prompt_queue(ws: WorkspaceSession) -> list[dict[str, Any]]:
        """Data-only, secret-redacted snapshot of `ws.prompt_queue` for disk."""
        from . import safety
        from . import security

        with ws._queue_lock:
            items = list(ws.prompt_queue[:MAX_QUEUED_PROMPTS])
        out: list[dict[str, Any]] = []
        for item in items:
            raw_text = str(getattr(item, "text", "") or "").strip()
            if not raw_text:
                continue
            safe_text = security.redact_secrets_in_text(
                safety.redact(raw_text)).strip()
            if not safe_text:
                continue
            item_id = str(getattr(item, "item_id", "") or "").strip()
            if not item_id:
                continue
            pinned = getattr(item, "pinned", None) or []
            try:
                created_at = float(getattr(item, "created_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                created_at = 0.0
            item_mode = str(getattr(item, "execution_mode", "") or "")
            out.append({
                "item_id": item_id,
                "text": safe_text,
                "mode": str(getattr(item, "mode", "task") or "task"),
                "pinned": [str(p) for p in pinned if str(p)],
                **({"execution_mode": item_mode} if item_mode else {}),
                "held": bool(getattr(item, "held", False)),
                "created_at": created_at,
            })
        return out

    @staticmethod
    def _deserialize_prompt_queue(raw: Any) -> list[QueuedPrompt]:
        """Rebuild bounded, validated `QueuedPrompt` entries from disk."""
        if not isinstance(raw, list):
            return []
        restored: list[QueuedPrompt] = []
        seen_ids: set[str] = set()
        for entry in raw:
            if len(restored) >= MAX_QUEUED_PROMPTS:
                break
            if not isinstance(entry, dict):
                continue
            item_id = str(entry.get("item_id") or "").strip()
            text = str(entry.get("text") or "").strip()
            if not item_id or not text or item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            mode = str(entry.get("mode") or "task").strip() or "task"
            raw_pinned = entry.get("pinned")
            pinned = (
                [str(p) for p in raw_pinned if str(p)]
                if isinstance(raw_pinned, list) else [])
            loop_mode, loop_error = resolve_execution_mode_override(entry)
            if loop_error:
                loop_mode = ""
            held = bool(entry.get("held", False))
            try:
                created_at = float(entry.get("created_at") or 0.0)
            except (TypeError, ValueError):
                created_at = 0.0
            if created_at <= 0.0:
                created_at = time.time()
            restored.append(QueuedPrompt(
                item_id=item_id,
                text=text,
                mode=mode,
                pinned=pinned,
                execution_mode=loop_mode,
                created_at=created_at,
                held=held,
            ))
        return restored

    def _durable_session_snapshot(self, ws: WorkspaceSession) -> dict[str, Any]:
        """Data-only snapshot of a live session (never any live grant)."""
        cfg = getattr(ws.ctx, "cfg", None)
        root_text = self._resolved_path_text(
            ws.ctx.root or ws.project_root)
        project_text = self._resolved_path_text(ws.project_root) or root_text
        tokens = dict(ws.tokens or {})
        tokens.setdefault(
            "total",
            int(tokens.get("prompt", 0) or 0)
            + int(tokens.get("completion", 0) or 0))
        return {
            "session_id": ws.session_id,
            "root": root_text,
            "project_root": project_text,
            "profile": str(getattr(cfg, "active_profile", "") or ""),
            "permission_mode": str(
                getattr(cfg, "permission_mode", "") or ""),
            "background": bool(ws.background),
            "worktree_branch": str(ws.worktree_branch or ""),
            "created_at": float(ws.ctx.created_at or 0.0),
            "last_activity": float(ws.last_activity or 0.0),
            "state": str(ws.state or "idle"),
            "error": str(ws.error or ""),
            "task": str(ws.task or "")[:4000],
            "progress": dict(ws.progress or {}),
            "tokens": tokens,
            "cost_usd": float(ws.cost_usd or 0.0),
            "changed_files": [str(f) for f in (ws.changed_files or [])],
            "attached_clients": sorted(
                str(c) for c in (ws.attached_clients or ()) if str(c)),
            "last_apply": bool(ws.last_apply),
            "last_review": bool(ws.last_review),
            "checkpoint_id": str(ws.checkpoint_id or ""),
            "budget_mode": str(ws.budget_mode or ""),
            "receipt_path": str(ws.receipt_path or ""),
            "budget_root_task_id": str(ws.budget_root_task_id or ""),
            "usage_ledger_path": str(ws.usage_ledger_path or ""),
            "usage_root_task_id": str(ws.usage_root_task_id or ""),
            "budget_scope": str(ws.budget_scope or ""),
            "budget_effective_limits": dict(ws.budget_effective_limits or {}),
            "authoritative_spent_usd": float(ws.authoritative_spent_usd or 0.0),
            "budget_committed_usd": float(ws.budget_committed_usd or 0.0),
            "budget_remaining_usd": (
                float(ws.budget_remaining_usd)
                if ws.budget_remaining_usd is not None else None),
            "prompt_queue": self._serialize_prompt_queue(ws),
        }

    def _persist_durable_session(self, ws: WorkspaceSession) -> None:
        store = getattr(self, "_durable_sessions", None)
        if store is None or ws is None:
            return
        if not bool(getattr(ws, "persist_snapshot", True)):
            return
        try:
            store.save_session(self._durable_session_snapshot(ws))
        except _DAEMON_BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not persist daemon session %s: %s",
                         getattr(ws, "session_id", "?"), exc)

    def _history_root_for(self, ws: WorkspaceSession) -> Path | None:
        root = ws.project_root or ws.ctx.root
        if root is None or str(root).strip() == "":
            return None
        try:
            return Path(root).expanduser().resolve()
        except (OSError, ValueError):
            return None

    def _ensure_history_session(self, ws: WorkspaceSession) -> None:
        """Ensure the session has a SessionStore history row (best effort)."""
        root = self._history_root_for(ws)
        if root is None:
            return
        try:
            from . import session_store
            with session_store.SessionStore(root) as store:
                if store.get_session(ws.session_id) is not None:
                    return
                title = str(ws.task or "").strip().splitlines()
                store.create_session(
                    session_id=ws.session_id,
                    mode="daemon",
                    title=(title[0][:200] if title else ""),
                    metadata={
                        "daemon": True,
                        "worktree_branch": str(ws.worktree_branch or ""),
                        "root": str(ws.ctx.root or ""),
                    })
        except _DAEMON_BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not mirror daemon session %s into history: %s",
                         getattr(ws, "session_id", "?"), exc)

    def _record_history_turn(self, ws: WorkspaceSession, role: str,
                             content: str, *, checkpoint_id: str = "",
                             tokens_in: int = 0, tokens_out: int = 0,
                             cost_usd: float = 0.0) -> None:
        """Best-effort mirror of one daemon turn into the SessionStore."""
        if not str(content or "").strip():
            return
        root = self._history_root_for(ws)
        if root is None:
            return
        try:
            from . import session_store
            with session_store.SessionStore(root) as store:
                if store.get_session(ws.session_id) is None:
                    title = str(ws.task or "").strip().splitlines()
                    store.create_session(
                        session_id=ws.session_id, mode="daemon",
                        title=(title[0][:200] if title else ""),
                        metadata={"daemon": True})
                cfg = getattr(ws.ctx, "cfg", None)
                store.append_turn(
                    ws.session_id, str(role), str(content),
                    model=str(getattr(cfg, "model", "") or ""),
                    profile=str(getattr(cfg, "active_profile", "") or ""),
                    checkpoint_id=str(checkpoint_id or ""),
                    tokens_in=int(tokens_in or 0),
                    tokens_out=int(tokens_out or 0),
                    cost_usd=float(cost_usd or 0.0))
        except _DAEMON_BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not mirror daemon turn for %s: %s",
                         getattr(ws, "session_id", "?"), exc)

    def _recover_durable_sessions(self) -> list[WorkspaceSession]:
        """Rebuild durable daemon sessions in the same state dir after restart.

        Restored sessions keep their original ids/metadata and become idle
        (no live worker, no persisted authorization). Parked permissions are
        re-attached afterwards by :meth:`_recover_parked_permissions`; staged
        reviews are revalidated by ``recover_staged_reviews`` (never replayed).
        """
        store = getattr(self, "_durable_sessions", None)
        if store is None:
            return []
        try:
            records = store.load_sessions()
        except Exception as exc:
            logger.debug("Could not read durable daemon sessions: %s", exc)
            return []
        recovered: list[WorkspaceSession] = []
        for record in records:
            sid = str(record.get("session_id") or "").strip()
            if not sid or self.get_session(sid) is not None:
                continue
            state = str(record.get("state") or "idle").strip() or "idle"
            # Explicit cancellation/closure is terminal: never resurrect it.
            if state in ("cancelled", "closed"):
                continue
            root_text = str(record.get("root") or "")
            project_text = str(
                record.get("project_root") or root_text or "")
            if not root_text or not Path(root_text).is_dir():
                logger.debug(
                    "Skipping durable session recovery: workspace missing "
                    "for %s", sid)
                continue
            if not project_text or not Path(project_text).is_dir():
                logger.debug(
                    "Skipping durable session recovery: project missing "
                    "for %s", sid)
                continue
            root_path = Path(root_text).expanduser().resolve()
            project_path = Path(project_text).expanduser().resolve()
            root_override = root_path if root_path != project_path else None
            try:
                ws = self.create_session(
                    project_path,
                    profile=str(record.get("profile") or ""),
                    permission_mode=str(record.get("permission_mode") or ""),
                    _session_id=sid,
                    _created_at=float(record.get("created_at") or 0.0),
                    _root_override=root_override,
                    _persist=False,
                )
            except Exception as exc:
                logger.debug("Could not restore durable session %s: %s",
                             sid, exc)
                continue
            ws.background = bool(record.get("background", False))
            ws.worktree_branch = str(record.get("worktree_branch") or "")
            ws.task = str(record.get("task") or "")
            try:
                ws.last_activity = float(
                    record.get("last_activity") or ws.last_activity or 0.0)
            except (TypeError, ValueError):
                pass
            ws.error = str(record.get("error") or "")
            changed = record.get("changed_files")
            if isinstance(changed, list):
                ws.changed_files = [str(f) for f in changed if str(f)]
            tokens = record.get("tokens")
            if isinstance(tokens, dict):
                ws.tokens = {
                    "prompt": _as_int(tokens.get("prompt")),
                    "completion": _as_int(tokens.get("completion")),
                    "total": _as_int(tokens.get("total")),
                }
                ws.tokens["total"] = ws.tokens["total"] or (
                    ws.tokens["prompt"] + ws.tokens["completion"])
            try:
                ws.cost_usd = float(record.get("cost_usd") or 0.0)
            except (TypeError, ValueError):
                ws.cost_usd = 0.0
            progress = record.get("progress")
            if isinstance(progress, dict):
                ws.progress = dict(progress)
            clients = record.get("attached_clients")
            if isinstance(clients, list):
                ws.attached_clients.update(
                    str(c) for c in clients if str(c))
            ws.last_apply = bool(record.get("last_apply", False))
            ws.last_review = bool(record.get("last_review", False))
            ws.checkpoint_id = str(record.get("checkpoint_id") or "")
            ws.budget_mode = str(record.get("budget_mode") or "")
            ws.receipt_path = str(record.get("receipt_path") or "")
            ws.budget_root_task_id = str(
                record.get("budget_root_task_id") or "")
            ws.usage_ledger_path = str(
                record.get("usage_ledger_path") or "")
            ws.usage_root_task_id = str(
                record.get("usage_root_task_id") or "")
            if not ws.budget_root_task_id:
                ws.budget_root_task_id = ws.usage_root_task_id
            ws.budget_scope = str(record.get("budget_scope") or "")
            eff = record.get("budget_effective_limits")
            ws.budget_effective_limits = dict(eff) if isinstance(eff, dict) else {}
            try:
                ws.authoritative_spent_usd = float(
                    record.get("authoritative_spent_usd") or 0.0)
            except (TypeError, ValueError):
                ws.authoritative_spent_usd = 0.0
            try:
                ws.budget_committed_usd = float(
                    record.get("budget_committed_usd") or 0.0)
            except (TypeError, ValueError):
                ws.budget_committed_usd = 0.0
            try:
                rem = record.get("budget_remaining_usd")
                ws.budget_remaining_usd = (
                    float(rem) if rem is not None else None)
            except (TypeError, ValueError):
                ws.budget_remaining_usd = None
            restored_queue = self._deserialize_prompt_queue(
                record.get("prompt_queue"))
            if restored_queue:
                with ws._queue_lock:
                    ws.prompt_queue = restored_queue
            if state in _ACTIVE_STATES or state in (
                    "draining", "waiting_review", "paused_rate_limit",
                    "paused_budget", "waiting_permission"):
                state = "idle"
            if state not in DAEMON_SESSION_STATES:
                state = "idle"
            ws.state = state
            self._ensure_history_session(ws)
            self._persist_durable_session(ws)
            # Re-attach pending durable reviews with revalidation; terminal
            # records are never re-armed and nothing is auto-applied.
            self._recover_session_reviews(ws)
            recovered.append(ws)
        return recovered

    # ------------------------------------------------------------------ #
    # SH-2 F4: durable parked permission persistence/recovery
    # ------------------------------------------------------------------ #
    @staticmethod
    def _minimal_session_identity(ws: WorkspaceSession) -> dict[str, Any]:
        cfg = getattr(ws.ctx, "cfg", None)
        root = ws.ctx.root or ws.project_root
        try:
            root_text = str(Path(root).expanduser().resolve()) if root else ""
        except (OSError, ValueError):
            root_text = str(root or "")
        try:
            project_text = str(
                Path(ws.project_root).expanduser().resolve()
            ) if ws.project_root is not None else root_text
        except (OSError, ValueError):
            project_text = str(ws.project_root or root_text)
        return {
            "session_id": ws.session_id,
            "root": root_text,
            "project_root": project_text,
            "profile": str(getattr(cfg, "active_profile", "") or ""),
            "permission_mode": str(
                getattr(cfg, "permission_mode", "") or ""),
            "background": bool(ws.background),
            "worktree_branch": str(ws.worktree_branch or ""),
            "created_at": float(ws.ctx.created_at or 0.0),
            "task": str(ws.task or "")[:4000],
            "attached_clients": sorted(
                str(c) for c in (ws.attached_clients or ()) if str(c)),
        }

    def _wire_permission_recovery(self, ws: WorkspaceSession) -> None:
        broker = getattr(ws.ctx, "permission_broker", None)
        setter = getattr(broker, "set_persistence_hooks", None)
        if not callable(setter):
            return

        def _persist(req: Any) -> None:
            session = self._minimal_session_identity(ws)
            self._permission_recovery.save_pending(
                session, req.to_dict(),
                deadline=float(getattr(req, "deadline", 0.0) or 0.0))

        def _resolved(request_id: str, decision: str, reason: str) -> None:
            self._permission_recovery.resolve_pending(
                ws.session_id, request_id, decision, reason)

        setter(on_pending=_persist, on_resolved=_resolved)

    def _clear_persisted_permissions(self, session_id: str, *,
                                     reason: str = "closed",
                                     decision: str = "deny") -> int:
        store = getattr(self, "_permission_recovery", None)
        if store is None:
            return 0
        try:
            return int(store.clear_session(
                str(session_id), decision=decision,
                reason=str(reason or "closed")) or 0)
        except Exception as exc:
            logger.debug("Could not clear persisted permissions: %s", exc)
            return 0

    def _register_recovered_relay(self, ws: WorkspaceSession,
                                  req: Any, deadline: float) -> None:
        """Re-arm the one-time relay callback slot WITHOUT sending a duplicate
        alert for a recovered prompt."""
        relay = getattr(ws, "relay", None)
        if relay is None or not ws.background:
            return
        try:
            from . import safety
            from .channels import RelayPrompt
            prompt = RelayPrompt(
                request_id=str(req.request_id),
                session_id=ws.session_id,
                capability=str(req.category or "shell"),
                target=safety.scrub(str(req.detail or ""))[:240],
                reason=safety.scrub(
                    str(req.action_summary or req.reason or ""))[:300],
                callback_token=secrets.token_urlsafe(16),
                expires_at=float(deadline or req.deadline or 0.0),
            )
            relay.register(prompt)
        except Exception as exc:
            logger.debug("Could not re-arm recovered relay prompt: %s", exc)

    def _recover_parked_permissions(self) -> list[WorkspaceSession]:
        """Rebuild sessions with durable parked permissions from state_dir.

        Original session/request ids and the absolute deadline are preserved.
        Recovery emits no notification/relay alert and never replays a task.
        """
        store = getattr(self, "_permission_recovery", None)
        if store is None:
            return []
        try:
            records = store.load_pending()
        except Exception as exc:
            logger.debug("Could not read durable pending permissions: %s", exc)
            return []
        if not records:
            return []
        from . import security

        now = time.time()
        recovered: list[WorkspaceSession] = []
        for record in records:
            session = record.get("session") or {}
            sid = str(session.get("session_id") or "")
            if not sid:
                continue
            existing = self.get_session(sid)
            if existing is not None and existing.state == "closed":
                continue
            root_text = str(session.get("root") or "")
            project_text = str(
                session.get("project_root") or root_text or "")
            ws = existing
            if ws is None:
                if not root_text or not Path(root_text).is_dir():
                    logger.debug(
                        "Skipping parked permission recovery: workspace "
                        "missing for %s", sid)
                    continue
                root_path = Path(root_text)
                project_path = Path(project_text or root_text)
                root_override = (
                    root_path if str(root_path) != str(project_path)
                    else None)
                try:
                    ws = self.create_session(
                        project_path,
                        profile=str(session.get("profile") or ""),
                        permission_mode=str(
                            session.get("permission_mode") or ""),
                        _session_id=sid,
                        _created_at=float(
                            session.get("created_at") or 0.0),
                        _root_override=root_override,
                        _persist=False,
                    )
                except Exception as exc:
                    logger.debug(
                        "Could not restore parked session %s: %s", sid, exc)
                    continue
            pending_items = list(record.get("pending") or [])
            valid: list[tuple[Any, float]] = []
            expired: list[Any] = []
            for item in pending_items:
                raw_req = item.get("request") if isinstance(item, dict) else None
                if not isinstance(raw_req, dict):
                    continue
                try:
                    req = security.PermissionRequest.from_dict(raw_req)
                except (TypeError, ValueError):
                    continue
                try:
                    deadline = float(
                        item.get("deadline") or req.deadline or 0.0)
                except (TypeError, ValueError):
                    deadline = float(req.deadline or 0.0)
                if deadline <= 0.0:
                    deadline = float(req.created_at or now)
                if deadline > 0.0 and now >= deadline:
                    expired.append(req)
                    continue
                valid.append((req, deadline))
            for req in expired:
                try:
                    store.resolve_pending(
                        sid, req.request_id, "deny", "timeout")
                except Exception as exc:
                    logger.debug(
                        "Could not expire stale parked permission: %s", exc)
            if existing is None:
                ws.background = bool(session.get("background", False))
                ws.worktree_branch = str(session.get("worktree_branch") or "")
                ws.task = str(session.get("task") or "")
            else:
                if session.get("background"):
                    ws.background = True
                if session.get("worktree_branch") and not ws.worktree_branch:
                    ws.worktree_branch = str(
                        session.get("worktree_branch") or "")
                if session.get("task") and not ws.task:
                    ws.task = str(session.get("task") or "")
            clients = session.get("attached_clients")
            if isinstance(clients, list):
                ws.attached_clients.update(
                    str(c) for c in clients if str(c))
            ws.last_activity = now
            broker = ws.ctx.permission_broker
            restored_reqs: list[Any] = []
            for req, deadline in valid:
                try:
                    restored = broker.restore_pending(
                        req, deadline=deadline)
                except Exception as exc:
                    logger.debug(
                        "Could not restore pending permission %s: %s",
                        getattr(req, "request_id", "?"), exc)
                    continue
                restored_reqs.append(restored)
                self._register_recovered_relay(ws, restored, deadline)
            if restored_reqs:
                with self._lock:
                    ws.state = "waiting_permission"
                bus = getattr(ws.ctx, "event_bus", None)
                emit = getattr(bus, "emit", None)
                if callable(emit):
                    for req in restored_reqs:
                        try:
                            emit("permission_recovered", **req.to_dict())
                        except Exception:
                            pass
            else:
                with self._lock:
                    if ws.state in ("waiting_permission", "idle",
                                    "waiting_review"):
                        ws.state = "idle"
            self._ensure_history_session(ws)
            self._persist_durable_session(ws)
            self._recover_session_reviews(ws)
            recovered.append(ws)
        return recovered

    def get_session(self, session_id: str) -> WorkspaceSession | None:
        with self._lock:
            return self._sessions.get(str(session_id))

    @staticmethod
    def _workspace_paths(ws: WorkspaceSession) -> list[Path]:
        out: list[Path] = []
        for raw in (getattr(ws.ctx, "root", None),
                    getattr(ws, "project_root", None)):
            if raw is None or str(raw).strip() == "":
                continue
            try:
                path = Path(raw).expanduser().resolve()
            except OSError:
                continue
            if path not in out:
                out.append(path)
        return out

    def _workspace_matches(self, ws: WorkspaceSession, root: Any) -> bool:
        try:
            wanted = Path(str(root)).expanduser().resolve()
        except (OSError, ValueError):
            return False
        return wanted in self._workspace_paths(ws)

    def resolve_session(self, session_id: str = "", root: Any = None, *,
                        include_closed: bool = False) -> WorkspaceSession:
        """Resolve an active session by explicit id or unambiguous workspace.

        Explicit identity always wins (and a supplied workspace must match it).
        A workspace-only lookup refuses ambiguity instead of picking one of
        several sessions on the same root.
        """
        sid = str(session_id or "").strip()
        root_raw = "" if root is None else str(root).strip()
        if sid:
            ws = self.get_session(sid)
            if ws is None or (not include_closed and ws.state == "closed"):
                raise SessionResolveError(404, f"session not found: {sid}",
                                          session_id=sid)
            if root_raw and not self._workspace_matches(ws, root_raw):
                raise SessionResolveError(
                    409,
                    f"session {sid} belongs to a different workspace",
                    session_id=sid)
            return ws
        if not root_raw:
            raise SessionResolveError(
                400, "session_id or workspace root is required")
        try:
            wanted = Path(root_raw).expanduser().resolve()
        except (OSError, ValueError) as exc:
            raise SessionResolveError(
                400, f"invalid workspace root: {exc}") from exc
        matches = [
            ws for ws in self._all_sessions()
            if ws.state != "closed" and self._workspace_matches(ws, wanted)
        ]
        if not matches:
            raise SessionResolveError(
                404, f"no active daemon session matches workspace: {wanted}")
        if len(matches) > 1:
            raise SessionResolveError(
                409,
                f"ambiguous workspace match: {len(matches)} active sessions "
                f"for {wanted}; pass an explicit session_id",
                sessions=[ws.metadata() for ws in matches])
        return matches[0]

    def resolve(self, session_id: str = "", root: Any = None, *,
                include_closed: bool = False) -> WorkspaceSession:
        """Alias for :meth:`resolve_session`."""
        return self.resolve_session(session_id, root,
                                    include_closed=include_closed)

    def close_session(self, session_id: str, *, reason: str = "closed",
                      preserve_restart: bool = False) -> bool:
        with self._lock:
            ws = self._sessions.pop(str(session_id), None)
            if ws is None:
                return False
            ws.state = "closed"
            # A closing worker must not re-persist a durable snapshot after
            # an explicit delete/close removed it.
            ws.persist_snapshot = False
        broker = getattr(ws.ctx, "permission_broker", None)
        preserve_fn = getattr(broker, "preserve_pending_for_shutdown", None)
        if preserve_restart and callable(preserve_fn):
            try:
                preserve_fn(True)
            except Exception as exc:
                logger.debug("Could not preserve pending permissions: %s", exc)
        try:
            ws.ctx.close(reason=reason)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Session context close failed: %s", exc)
            pass
        if not preserve_restart:
            # Ordinary close/cancel clears any durable parked permission
            # record so a later daemon restart can never resurrect it, and
            # forgets the durable session snapshot (explicit delete/close).
            store = getattr(self, "_durable_sessions", None)
            if store is not None:
                try:
                    store.remove_session(ws.ctx.session_id)
                except Exception as exc:
                    logger.debug(
                        "Could not remove durable session %s: %s",
                        ws.ctx.session_id, exc)
            self._clear_persisted_permissions(
                ws.ctx.session_id, reason=reason, decision="deny")
        bus = getattr(ws.ctx, "event_bus", None)
        emit = getattr(bus, "emit", None)
        if callable(emit):
            try:
                emit("session_closed", reason=str(reason))
            except (OSError, RuntimeError, ValueError) as exc:
                logger.debug("Could not emit session-closed event: %s", exc)
                pass
        try:
            self._leases.release_session(ws.ctx.session_id)
        except (OSError, RuntimeError, ValueError, KeyError, AttributeError) as exc:
            logger.debug("Could not release session leases: %s", exc)
            pass
        # WP-5104: release every advisory file lock this session held and drop
        # any pending relay callback slots, so a late signed callback is refused.
        try:
            self._blackboard.release_all_for_session(ws.ctx.session_id)
        except (OSError, RuntimeError, ValueError, KeyError, AttributeError) as exc:
            logger.debug("Could not release blackboard locks: %s", exc)
            pass
        if getattr(ws, "relay", None) is not None:
            try:
                ws.relay.release_session(ws.ctx.session_id)
            except (OSError, RuntimeError, ValueError, KeyError, AttributeError) as exc:
                logger.debug("Could not release relay session: %s", exc)
                pass
        return True

    def active_sessions_for(self, root: Path | str) -> list[dict[str, Any]]:
        wanted = Path(root).expanduser().resolve()
        out: list[dict[str, Any]] = []
        for ws in self._all_sessions():
            if ws.state == "closed":
                continue
            base = ws.project_root or ws.ctx.root
            try:
                same = Path(base).resolve() == wanted
            except OSError:
                same = False
            if same:
                out.append(ws.metadata())
        return out

    def quiesce(self, root: Path | str | None = None,
                *, timeout_s: float = 10.0) -> tuple[bool, str]:
        """Drain active (running) sessions; refuse while a worker still runs.

        Idle sessions are left open: quiescing is about waiting out in-flight
        work, not forcibly closing a session that is merely parked. While the
        quiesce is in flight, `_prompt` refuses new admission for the scoped
        root (never killing a foreground session that is already running)."""
        wanted = Path(root).expanduser().resolve() if root is not None else None
        key = str(wanted) if wanted is not None else ""
        with self._lock:
            self._quiescing.add(key)
        try:
            targets: list[WorkspaceSession] = []
            for ws in self._all_sessions():
                if ws.state == "closed":
                    continue
                if wanted is not None:
                    base = ws.project_root or ws.ctx.root
                    try:
                        if Path(base).resolve() != wanted:
                            continue
                    except OSError:
                        continue
                targets.append(ws)
            running = [ws for ws in targets
                       if ws.state in (*_ACTIVE_STATES, "draining")]
            if not running:
                return True, ""
            for ws in running:
                if ws.state in _ACTIVE_STATES:
                    ws.state = "draining"
            deadline = time.monotonic() + max(0.0, float(timeout_s or 0.0))
            while True:
                still = [ws for ws in running
                         if ws.state in (*_ACTIVE_STATES, "draining")]
                if not still:
                    break
                if time.monotonic() >= deadline:
                    verb = f" for {root}" if root is not None else ""
                    return (False,
                            f"cannot maintain now: {len(still)} active "
                            f"session(s){verb} still draining "
                            f"(state: draining)")
                time.sleep(0.02)
            for ws in running:
                self.close_session(ws.session_id, reason="quiesced")
            return True, ""
        finally:
            with self._lock:
                self._quiescing.discard(key)

    def _quiescing_for(self, ws: WorkspaceSession) -> bool:
        """Whether `ws`'s root (or every root) is currently being quiesced."""
        with self._lock:
            quiescing = set(self._quiescing)
        if not quiescing:
            return False
        if "" in quiescing:
            return True
        base = ws.project_root or ws.ctx.root
        if base is None:
            return False
        try:
            base_key = str(Path(base).resolve())
        except OSError:
            return False
        return base_key in quiescing

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _build_relay(self, cfg: Any) -> Any:
        """A `PermissionRelay` for `cfg`, or None when no channel is configured.

        The session config wins; when it lists no channels, the daemon-level
        `--channels` default (if any) applies."""
        entries = list(getattr(cfg, "permission_relay_channels", None) or [])
        if not entries and self._relay_channels_default:
            entries = list(self._relay_channels_default)
        if not entries:
            return None
        from .channels import PermissionRelay
        try:
            return PermissionRelay(entries, cfg)
        except (OSError, ValueError, TypeError, RuntimeError, KeyError) as exc:
            logger.debug("Could not create permission relay: %s", exc)
            return None

    def _load_cfg(self, root: Path, profile: str) -> Any:
        from . import config as config_mod
        cfg = None
        if self._cfg_template is not None:
            from .session_ctx import clone_config
            cfg = clone_config(self._cfg_template)
        if cfg is None:
            try:
                cfg = config_mod.load(
                    root=root, profile=profile or None,
                    require_hardware=False, warn_budgets=False)
            except (OSError, ValueError, TypeError, RuntimeError, ImportError) as exc:
                logger.debug("Could not load session config: %s", exc)
                cfg = config_mod.Config()
        if profile:
            profiles = getattr(cfg, "profiles", {}) or {}
            entry = profiles.get(profile) if isinstance(profiles, dict) else None
            if isinstance(entry, dict):
                for key, value in entry.items():
                    if hasattr(cfg, key):
                        try:
                            setattr(cfg, key, value)
                        except (AttributeError, TypeError, ValueError) as exc:
                            logger.debug("Could not set session config %s: %s", key, exc)
                            pass
            try:
                cfg.active_profile = profile
            except (AttributeError, TypeError, ValueError) as exc:
                logger.debug("Could not set active config profile: %s", exc)
                pass
        return cfg

    def _index_for(self, root: Path) -> Any:
        key = str(root)
        with self._lock:
            cached = self._indexes.get(key)
        if cached is not None:
            return cached
        idx = None
        try:
            from .index import Index
            idx = Index.load(root) or Index(root, [])
        except _DAEMON_BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not load daemon index for %s: %s", root, exc)
            idx = None
        with self._lock:
            self._indexes.setdefault(key, idx)
            return self._indexes.get(key)

    def _re_root_index(self, idx: Any, root: Path) -> Any:
        """A fresh `Index` rooted at `root`, cloning the primary index's chunks
        and metadata so the agent sees the worktree's files without sharing the
        (mutable) primary index object. The worktree is a clean checkout of the
        same HEAD, so the relative paths and line ranges stay valid."""
        from .index import Index
        if idx is None:
            return Index(root, [])
        # WP-9009 (ARCH-21): shallow-copy every Chunk so `Index.hydrate()` on a
        # worktree session mutates the COPY's `source`, never the primary repo's
        # warm cached index (which would leak the primary root's file contents
        # into the isolated checkout).
        chunks = [copy.copy(c) for c in (getattr(idx, "chunks", []) or [])]
        return Index(
            root,
            chunks,
            dict(getattr(idx, "file_summaries", None) or {}),
            dict(getattr(idx, "file_hashes", None) or {}),
            dict(getattr(idx, "file_stats", None) or {}),
            dict(getattr(idx, "file_imports", None) or {}),
        )

    def _root_log(self, root: Path, cfg: Any) -> Any:
        try:
            from . import events as events_mod
            log = events_mod.get(root, cfg)
            if hasattr(log, "_emit_direct"):
                return log
            return getattr(log, "_log", None)
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("Could not access log adapter: %s", exc)
            return None

    def _hook_active_sessions(self, root: Path, _action: str) -> list[str]:
        out: list[str] = []
        wanted = Path(root).expanduser().resolve()
        for ws in self._all_sessions():
            if ws.state not in (*_ACTIVE_STATES, "draining"):
                continue
            base = ws.project_root or ws.ctx.root
            try:
                if Path(base).resolve() != wanted:
                    continue
            except OSError:
                continue
            out.append(ws.session_id)
        return out

    def _info(self) -> dict[str, Any]:
        from . import instance_paths
        ident = instance_paths.current_identity()
        info = {
            "protocol_version": DAEMON_PROTOCOL_VERSION,
            "pid": os.getpid(),
            "start_time": workspace._process_start_time(os.getpid()),
            "url": self.url,
            "host": self.host,
            "port": int(self.port or 0),
            "token": self._token,
            "started_at": time.time(),
            "instance": instance_paths.identity_payload(ident),
            "instance_name": ident.name,
            "instance_kind": ident.kind,
        }
        if self._http is not None:
            host, port = self._http.server_address[:2]
            info.update(url=_format_url(str(host), int(port)),
                        host=str(host), port=int(port))
        return info

    def _write_discovery(self) -> None:
        path = _discovery_path(self.state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._info(), indent=1, sort_keys=True).encode(
            "utf-8")
        # Write with 0o600 in a single step so there is no post-write chmod
        # window where the token-bearing file is world-readable.
        fileio.write_bytes(path, payload, mode=0o600)

    def _remove_discovery(self) -> None:
        path = _discovery_path(self.state_dir)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        try:
            if int(data.get("pid") or 0) != os.getpid():
                return
        except (TypeError, ValueError):
            return
        try:
            path.unlink()
        except OSError:
            pass

    def _request_stop(self, *, preserve_pending: bool = True) -> None:
        def _stop() -> None:
            time.sleep(0.05)
            self.stop(preserve_pending=bool(preserve_pending))

        spawn_thread_with_context(_stop, name="pedacito-daemon-stop")

    def _all_sessions(self) -> list[WorkspaceSession]:
        with self._lock:
            return list(self._sessions.values())

    # ------------------------------------------------------------------ #
    # HTTP dispatch
    # ------------------------------------------------------------------ #
    def _handle(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        try:
            parsed = urlparse(handler.path)
            if not self._authorized(handler):
                self._json(handler, 401, {"error": "unauthorized"})
                return
            query = parse_qs(parsed.query)
            if method == "GET":
                parts = [p for p in parsed.path.split("/") if p]
                if (len(parts) == 4 and parts[:2] == ["v1", "sessions"]
                        and parts[3] == "events"):
                    self._stream_events(handler, query)
                    return
            body = self._body(handler)
            if body is _BODY_TOO_LARGE:
                self._json(handler, 413, {"error": "request body too large"})
                return
            if body is _BODY_MALFORMED:
                self._json(handler, 400, {"error": "invalid JSON body"})
                return
            status, payload = self._route(method, parsed.path, query, body)
            self._json(handler, status, payload)
        except Exception as exc:      # never kill the daemon on one request
            try:
                self._json(handler, 500,
                           {"error": f"{type(exc).__name__}: {exc}"})
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                logger.debug("Could not send daemon error response: %s", exc)
                pass

    def _authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        supplied = str(handler.headers.get("X-Pedacito-Token") or "")
        if not supplied:
            auth = str(handler.headers.get("Authorization") or "")
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        if not supplied:
            return False
        # A valid token is ASCII; reject any non-ASCII value fail-closed with
        # a clean 401 (never compare or treat it as passing).
        if not supplied.isascii():
            return False
        # Compare as UTF-8 bytes so a non-ASCII header value answers 401
        # instead of raising a 500 TypeError from `hmac.compare_digest`.
        return hmac.compare_digest(supplied.encode("utf-8"),
                                   self._token.encode("utf-8"))

    @staticmethod
    def _body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
        try:
            length = int(handler.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > _MAX_BODY_BYTES:
            return _BODY_TOO_LARGE
        raw = handler.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _BODY_MALFORMED
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _json(handler: BaseHTTPRequestHandler, status: int,
              payload: dict[str, Any]) -> None:
        data = json.dumps(payload, default=str).encode("utf-8")
        handler.send_response(int(status))
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(data)
        handler.close_connection = True

    def _route(self, method: str, path: str, query: dict[str, list[str]],
               body: dict[str, Any]) -> tuple[int, Any]:
        if path == "/v1/health" and method == "GET":
            from . import instance_paths
            ident = instance_paths.current_identity()
            return 200, {
                "ok": True,
                "protocol_version": DAEMON_PROTOCOL_VERSION,
                "pid": os.getpid(),
                "sessions": len([ws for ws in self._all_sessions()
                                 if ws.state != "closed"]),
                "instance": instance_paths.identity_payload(ident),
                "instance_name": ident.name,
            }
        if path.rstrip("/") == "/v1/sessions/resolve" \
                and method in ("GET", "POST"):
            return self._resolve_session_endpoint(method, query, body)
        if path == "/v1/sessions" and method == "GET":
            return 200, {"sessions": [
                ws.metadata() for ws in self._all_sessions()
                if ws.state != "closed"]}
        if path == "/v1/sessions" and method == "POST":
            return self._create_or_attach(body)
        if path == "/v1/reload" and method == "POST":
            from . import packages as packages_mod, safety
            try:
                items = packages_mod.reload_packages()
                project_root = body.get("root")
                if project_root:
                    project_root = Path(str(project_root)).expanduser().resolve()
                    project_container = packages_mod._packages_root(
                        "project", project_root)
                    items += packages_mod.reload_packages(
                        root=project_container)
                return 200, {"ok": True, "packages": [
                    {"name": item.name, "version": item.version,
                     "kind": item.kind,
                     "path": safety.scrub(item.path.as_posix()),
                     "trusted": item.trusted}
                    for item in items]}
            except (OSError, ValueError) as exc:
                return 400, {"ok": False,
                             "error": safety.scrub(str(exc))}
        if path == "/v1/quiesce" and method == "POST":
            root = body.get("root")
            try:
                timeout_s = float(body.get("timeout_s",
                                           body.get("timeout", 10.0)))
            except (TypeError, ValueError):
                timeout_s = 10.0
            ok, reason = self.quiesce(root, timeout_s=timeout_s)
            return 200, {
                "ok": bool(ok),
                "reason": reason,
                "state": "ready" if ok else "draining",
            }
        if path == "/v1/shutdown" and method == "POST":
            preserve_raw = body.get(
                "preserve_pending", body.get("preservePending", True))
            if isinstance(preserve_raw, str):
                preserve = preserve_raw.strip().lower() not in (
                    "0", "false", "no", "off")
            else:
                preserve = bool(preserve_raw)
            self._request_stop(preserve_pending=preserve)
            return 202, {"ok": True, "stopping": True}

        if path.startswith("/v1/blackboard"):
            return self._route_blackboard(method, path, query, body)

        parts = [p for p in path.split("/") if p]
        if len(parts) >= 3 and parts[0] == "v1" and parts[1] == "sessions":
            sid = parts[2]
            ws = self.get_session(sid)
            if ws is None:
                return 404, {"error": f"session not found: {sid}"}
            if len(parts) == 3 and method == "GET":
                return 200, ws.metadata()
            if len(parts) == 3 and method == "DELETE":
                ok = self.close_session(sid, reason="deleted")
                return (200 if ok else 404), {
                    "ok": bool(ok), "session_id": sid}
            if len(parts) == 4 and method == "POST":
                action = parts[3]
                if action == "auto-resume":
                    return self._auto_resume(ws, body)
                if action == "prompt":
                    return self._prompt(ws, body)
                if action == "cancel":
                    return self._cancel(ws)
                if action == "permission":
                    return self._permission(ws, body)
                if action == "review":
                    return self._review(ws, body)
                if action == "steer":
                    return self._steer(ws, body)
                if action == "queue":
                    return self._queue(ws, body)
                if action == "control":
                    return self._control(ws, body)
            if (len(parts) == 5 and method == "POST" and parts[3] == "permission"
                    and parts[4] == "relay"):
                return self._permission_relay(ws, body)
            if len(parts) == 4 and method == "GET" and parts[3] == "diff":
                return self._diff(ws)
            if len(parts) == 4 and method == "GET" and parts[3] == "queue":
                return 200, {
                    "ok": True,
                    "session_id": sid,
                    "queue": ws.list_prompt_queue(),
                }
            if len(parts) == 4 and method == "GET" and parts[3] == "control":
                return self._control_snapshot(ws)
            if len(parts) == 4 and method == "GET" and parts[3] == "snapshot":
                return 200, self._session_view(ws)
            if len(parts) == 4 and method == "GET" and parts[3] == "usage":
                return self._session_usage(ws, query)
            if len(parts) == 4 and method == "POST" and parts[3] == "usage":
                return self._session_usage(ws, query, body=body)
        return 404, {"error": f"not found: {method} {path}"}

    # ------------------------------------------------------------------ #
    # WP-5104 blackboard + permission relay routes
    # ------------------------------------------------------------------ #
    def _route_blackboard(self, method: str, path: str,
                          query: dict[str, list[str]],
                          body: dict[str, Any]) -> tuple[int, Any]:
        parts = [p for p in path.split("/") if p]
        action = parts[2] if len(parts) >= 3 else ""
        if action == "publish" and method == "POST":
            # BUG-5110: never coerce an invalid publish into a "success".
            # `payload` must be a JSON object (a list/string is a caller bug
            # that would otherwise vanish), and an explicitly empty scope or
            # topic is a typo, not "use the default".
            if "scope" in body:
                scope = body.get("scope")
                if not isinstance(scope, str) or not scope.strip():
                    return 400, {"error": "scope must be a non-empty string",
                                 "field": "scope"}
                scope = scope.strip()
            else:
                scope = "global"
            if "topic" in body:
                topic = body.get("topic")
                if not isinstance(topic, str) or not topic.strip():
                    return 400, {"error": "topic must be a non-empty string",
                                 "field": "topic"}
                topic = topic.strip()
            else:
                topic = "status"
            payload = body.get("payload", {})
            if payload is None:
                payload = {}
            if not isinstance(payload, dict):
                return 400, {"error": "payload must be a JSON object",
                             "field": "payload"}
            sender = str(body.get("sender_session_id")
                         or body.get("session_id") or "")
            try:
                ttl_s = float(body.get("ttl_s") or body.get("ttl") or 3600.0)
            except (TypeError, ValueError):
                ttl_s = 3600.0
            msg = self._blackboard.publish(
                scope, topic, sender, payload, ttl_s=ttl_s)
            self._emit_blackboard(scope, msg)
            return 200, {"ok": True, "message": msg.to_dict()}
        if action == "messages" and method == "GET":
            scope = str((query.get("scope") or ["global"])[0])
            topic = str((query.get("topic") or [""])[0])
            try:
                since = float((query.get("since") or ["0"])[0] or 0.0)
            except (TypeError, ValueError):
                since = 0.0
            try:
                limit = int((query.get("limit") or ["50"])[0] or 50)
            except (TypeError, ValueError):
                limit = 50
            msgs = self._blackboard.query(scope, topic=topic, since=since,
                                          limit=limit)
            return 200, {"messages": [m.to_dict() for m in msgs]}
        if action == "locks" and method == "POST":
            return self._blackboard_lock(body)
        if action == "locks" and method == "GET":
            scope = str((query.get("scope") or ["global"])[0])
            return 200, {"locks": [
                lk.to_dict() for lk in self._blackboard.list_locks(scope)]}
        return 404, {"error": f"not found: {method} {path}"}

    def _blackboard_lock(self, body: dict[str, Any]) -> tuple[int, Any]:
        scope = str(body.get("scope") or "global")
        rel_path = str(body.get("rel_path") or body.get("path") or "")
        session_id = str(body.get("session_id") or "")
        if not rel_path or not session_id:
            return 400, {"error": "rel_path and session_id are required"}
        action = str(body.get("action") or "acquire").strip().lower()
        # BUG-5111: a ghost session must not hold an advisory lock for ten
        # minutes. Validate the holder against the live registry; releasing a
        # lock that already exists stays possible so a stale holder can be
        # cleaned up after its session disappeared.
        known = self.get_session(session_id) is not None
        if not known:
            held = any(
                str(lk.rel_path) == rel_path
                and str(lk.holder_session_id) == session_id
                for lk in self._blackboard.list_locks(scope))
            if action not in ("release", "unlock") or not held:
                return 404, {
                    "error": f"unknown session: {session_id}",
                    "field": "session_id"}
        if action in ("release", "unlock"):
            ok = self._blackboard.release_lock(scope, rel_path, session_id)
            return 200, {"ok": bool(ok), "released": bool(ok)}
        reason = str(body.get("reason") or "")
        try:
            ttl_s = float(body.get("ttl_s") or body.get("ttl") or 600.0)
        except (TypeError, ValueError):
            ttl_s = 600.0
        ok, advisory = self._blackboard.acquire_lock(
            scope, rel_path, session_id, reason=reason, ttl_s=ttl_s)
        return (200 if ok else 409), {
            "ok": bool(ok), "lock": advisory.to_dict()}

    def _emit_blackboard(self, scope: str, msg: Any) -> None:
        """Emit `blackboard_message` to every session subscribed to `scope`."""
        for ws in self._all_sessions():
            if ws.state == "closed":
                continue
            base = ws.project_root or ws.ctx.root
            same_scope = str(scope) == "global"
            if not same_scope and base is not None:
                try:
                    same_scope = Path(base).as_posix() == str(scope)
                except OSError:
                    same_scope = False
            if not same_scope:
                continue
            bus = getattr(ws.ctx, "event_bus", None)
            emit = getattr(bus, "emit", None)
            if callable(emit):
                try:
                    emit("blackboard_message", **msg.to_dict())
                except (OSError, RuntimeError, ValueError, TypeError) as exc:
                    logger.debug("Could not emit blackboard message: %s", exc)
                    pass

    def _permission_relay(self, ws: WorkspaceSession,
                          body: dict[str, Any]) -> tuple[int, Any]:
        relay = getattr(ws, "relay", None)
        if relay is None:
            return 404, {"error": "no permission relay configured for this session"}
        request_id = str(body.get("request_id") or body.get("requestId") or "")
        decision = str(body.get("decision") or "")
        signature = str(body.get("signature") or "")
        if not request_id or not decision or not signature:
            return 400, {"error": "request_id, decision and signature are required"}
        from .channels import canonical_callback_body
        canonical = canonical_callback_body(request_id, decision)
        if not relay.verify_callback(request_id, decision, signature, canonical):
            return 403, {"error": "invalid or expired relay callback"}
        broker = ws.ctx.permission_broker
        if broker is None:
            return 404, {"error": "no permission broker for this session"}
        ok, detail = broker.decide(ws.session_id, request_id, decision)
        ws.last_activity = time.time()
        return (200 if ok else 409), {"ok": bool(ok), "detail": detail}

    def _relay_permission(self, ws: WorkspaceSession,
                          payload: dict[str, Any]) -> None:
        """Dispatch a parked permission prompt to the session's relay channels.

        Only background/headless sessions relay; the callback is registered
        synchronously so a fast approve/deny can race the network send, and the
        send itself runs on a daemon thread so it never stalls the event bus."""
        relay = getattr(ws, "relay", None)
        if relay is None or not ws.background:
            return
        request_id = str(payload.get("request_id") or payload.get("id") or "").strip()
        if not request_id:
            return
        from . import safety
        from .channels import RelayPrompt
        capability = str(payload.get("category") or "shell")
        target = safety.scrub(str(payload.get("detail") or ""))[:240]
        reason = safety.scrub(
            str(payload.get("action_summary") or payload.get("reason") or ""))[:300]
        timeout = float(getattr(ws.ctx.cfg, "permission_relay_timeout_s", 120.0)
                        or 120.0)
        prompt = RelayPrompt(
            request_id=request_id,
            session_id=ws.session_id,
            capability=capability,
            target=target,
            reason=reason,
            callback_token=secrets.token_urlsafe(16),
            expires_at=time.time() + max(0.0, timeout),
        )
        relay.register(prompt)
        callback_url = (f"{self.url.rstrip('/')}/v1/sessions/{ws.session_id}"
                        "/permission/relay")

        def _send() -> None:
            try:
                relay.send_prompt(prompt, callback_url=callback_url)
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                logger.debug("Could not send relay prompt: %s", exc)
                pass

        spawn_thread_with_context(
            _send, name=f"pedacito-relay-{request_id[-6:]}", daemon=True)

    def _control_state(self, ws: WorkspaceSession) -> dict[str, Any]:
        from . import control_ui, safety
        with self._lock:
            ws.last_activity = ws.last_activity
            state = control_ui.snapshot(
                ws.ensure_control(), cfg=ws.ctx.cfg, tokens=ws.tokens,
                progress=ws.progress, queued=len(ws.list_prompt_queue()),
                branch=ws.worktree_branch, checkpoint=ws.checkpoint_id,
                blockers=[ws.error], approvals=(),
                permission_broker=getattr(ws.ctx, "permission_broker", None),
                review_queue=getattr(ws.ctx, "review_queue", None),
                root=ws.ctx.root or ws.project_root)
        notes = [safety.scrub(note)
                 for note in ws.pending_steering_notes()]
        state["queued_steering"] = notes
        state["pending_steering_count"] = len(notes)
        state["steering"] = {"pending": len(notes), "notes": notes}
        return state

    def _diff_payload(self, ws: WorkspaceSession, *,
                      state: dict[str, Any] | None = None) -> dict[str, Any]:
        """The session diff plus authoritative staged diff / revision state."""
        from . import safety
        root = ws.ctx.root or ws.project_root
        diff = ""
        try:
            if root is not None and (Path(root) / ".git").exists():
                from . import worktree as worktree_mod
                diff = worktree_mod._git_raw(
                    root, ["diff", "HEAD", "--"])
        except _DAEMON_BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not read worktree diff: %s", exc)
            diff = ""
        if state is None:
            state = self._control_state(ws)
        staged = state.get("staged_diff") or {}
        staged_text = str(staged.get("diff") or "")
        combined = str(diff or "")
        if staged_text:
            combined = (combined.rstrip("\n") + "\n" + staged_text
                        if combined.strip() else staged_text)
        changed = [str(f) for f in (ws.changed_files or [])]
        for item in staged.get("files") or []:
            rel = str(item.get("rel") or item.get("file") or "")
            if rel and rel not in changed:
                changed.append(rel)
        if changed and root is not None:
            # A non-git workspace (or an untracked/new changed file) has no
            # `git diff HEAD` entry; synthesize a readable unified-diff sample
            # from the current bytes so the endpoint never reports changed
            # files with an empty diff.
            import difflib
            root_path = Path(root)
            sections = [combined.rstrip("\n")] if combined.strip() else []
            for rel in changed:
                if rel in combined:
                    continue
                path = root_path / rel
                try:
                    if not path.exists():
                        sections.append(
                            f"diff --git a/{rel} b/{rel}\n"
                            f"--- a/{rel}\n+++ /dev/null")
                        continue
                    if not path.is_file():
                        continue
                    text, _style = fileio.read(path, errors="replace")
                except (OSError, ValueError):
                    continue
                diff_lines = list(difflib.unified_diff(
                    [], text.splitlines(), fromfile=f"a/{rel}",
                    tofile=f"b/{rel}", lineterm=""))
                if not diff_lines:
                    diff_lines = [f"--- a/{rel}", f"+++ b/{rel}",
                                  "@@ -0,0 +0,0 @@"]
                sections.append(
                    f"diff --git a/{rel} b/{rel}\n"
                    + "\n".join(diff_lines))
            combined = "\n".join(sections)
            if combined and not combined.endswith("\n"):
                combined += "\n"
        out = {
            "ok": True,
            "session_id": ws.session_id,
            "changed_files": changed,
            "diff": safety.scrub(combined),
            "version": state.get("version"),
            "snapshot_version": state.get("version"),
            "control": state,
            "staged_diff": staged,
            "staged_reviews": list(state.get("staged_reviews") or []),
            "revision_targets": list(state.get("revision_targets") or []),
            "revision_target_map": dict(state.get("revision_target_map") or {}),
        }
        self._publish_pending(out, state)
        return out

    def _session_view(self, ws: WorkspaceSession, *,
                      extra: dict[str, Any] | None = None) -> dict[str, Any]:
        meta = ws.metadata()
        state = self._control_state(ws)
        diffp = self._diff_payload(ws, state=state)
        out = {
            **meta,
            "ok": True,
            "session_id": ws.session_id,
            "session": dict(meta),
            "control": state,
            "snapshot": state,
            "version": state.get("version"),
            "diff": diffp.get("diff", ""),
            "changed_files": diffp.get("changed_files", []),
            "staged_diff": state.get("staged_diff"),
            "staged_reviews": list(state.get("staged_reviews") or []),
            "revision_targets": list(state.get("revision_targets") or []),
            "revision_target_map": dict(state.get("revision_target_map") or {}),
        }
        self._publish_pending(out, state)
        if extra:
            out.update(extra)
        return out

    @staticmethod
    def _publish_pending(out: dict[str, Any], state: dict[str, Any]) -> None:
        for key in (
            "pending_approvals", "pending_approval_count",
            "pending_permissions", "pending_permission_ids",
            "pending_permission_count", "permission_ids", "permission_count",
            "pending_reviews", "pending_review_ids",
            "pending_review_count", "review_ids", "review_count",
        ):
            if key in state:
                out[key] = copy.deepcopy(state[key])

    def _resolve_session_endpoint(self, method: str,
                                  query: dict[str, list[str]],
                                  body: dict[str, Any]) -> tuple[int, Any]:
        src: dict[str, Any] = {}
        if method == "GET":
            for key in ("session_id", "sessionId", "id", "sid", "session",
                        "root", "project", "workspace", "path", "cwd",
                        "client_id", "clientId", "attach"):
                vals = query.get(key) or []
                if vals:
                    src[key] = vals[0]
        else:
            src = dict(body or {})
        sid = str(src.get("session_id") or src.get("sessionId")
                  or src.get("id") or src.get("sid")
                  or src.get("session") or "").strip()
        root = (src.get("root") or src.get("project")
                or src.get("workspace") or src.get("path")
                or src.get("cwd") or "")
        client = str(src.get("client_id") or src.get("clientId") or "").strip()
        if sid.lower() == "local":
            return 400, {
                "ok": False, "error": "local is not a daemon session; use the "
                                      "explicit local-session path",
                "detail": "local is not a daemon session",
            }
        try:
            ws = self.resolve_session(sid, root or None)
        except SessionResolveError as exc:
            payload: dict[str, Any] = {
                "ok": False, "error": exc.detail, "detail": exc.detail,
                "status": exc.status,
            }
            if exc.sessions:
                payload["sessions"] = exc.sessions
            if exc.session_id:
                payload["session_id"] = exc.session_id
            return exc.status, payload
        attach_raw = src.get("attach", True)
        attach = not (isinstance(attach_raw, str)
                      and attach_raw.strip().lower() in ("0", "false", "no"))
        if client and attach:
            ws.attached_clients.add(client)
            ws.last_activity = time.time()
        extra = {
            "resolved": True,
            "attached": bool(client and attach),
            "created": False,
            "mode": "daemon",
        }
        return 200, self._session_view(ws, extra=extra)

    def _session_usage(self, ws: WorkspaceSession,
                       query: dict[str, list[str]] | None = None,
                       *, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        """Authorized read-only usage report for one daemon session.

        The route is already behind the daemon bearer token and resolves the
        session by id; caller-supplied filesystem paths are rejected on GET
        and POST, every response is the redacted allowlisted projection, and
        all scopes are constrained to this session/tree ownership.
        """
        from . import session_ctx as _sctx
        from . import usage_reporting as ur
        q = query or {}
        # WP-9619 F08: reject arbitrary path parameters on GET and POST
        # before any whitelist filtering could silently drop them.
        for key in ("ledger_path", "path", "receipt_path"):
            if key in q or (isinstance(body, dict) and key in body):
                return 403, {"ok": False,
                             "error": f"arbitrary {key} is not authorized"}
        src: dict[str, Any] = {}
        for key in ("scope", "timezone", "day", "campaign_id", "root_task_id",
                    "tree", "project_id", "session_id", "breakdowns",
                    "breakdown"):
            vals = q.get(key) or []
            if vals:
                src[key] = vals[0]
        if isinstance(body, dict):
            src.update({k: v for k, v in body.items() if v is not None})
        req_sid = str(src.get("session_id") or "").strip()
        if req_sid and req_sid != ws.session_id:
            return 403, {"ok": False,
                         "error": "requested session is not authorized",
                         "session_id": ws.session_id}
        scope = str(src.get("scope") or "session").strip().lower()
        if scope not in ("session", "tree", "project", "campaign", "day"):
            return 400, {"ok": False, "error": f"invalid usage scope: {scope!r}"}
        timezone = str(src.get("timezone") or "UTC").strip()
        try:
            ur._tz(timezone)
        except Exception as exc:
            return 400, {"ok": False, "error": str(exc)}
        root = Path(ws.ctx.root or ws.project_root or "").expanduser().resolve()
        if not root.is_dir():
            return 400, {"ok": False, "error": "authorized project root not found"}
        try:
            auth_billing = self._usage_billing_dir(root)
        except ur.UsageAuthorizationError as exc:
            return 403, {"ok": False, "error": str(exc)}
        ledger = None
        if ws.usage_ledger_path:
            try:
                cand = Path(ws.usage_ledger_path).resolve()
                if cand.is_relative_to(auth_billing) and cand.is_file():
                    ledger = _sctx.read_only_ledger(cand)
            except (OSError, ur.UsageReportError):
                ledger = None
        if ledger is None:
            try:
                if ws.usage_root_task_id:
                    ledger = _sctx.resolve_read_only_ledger(
                        root, root_task_id=ws.usage_root_task_id)
                else:
                    ledger = _sctx.resolve_read_only_ledger(
                        root, root_task_id=ws.session_id)
            except ur.UsageAuthorizationError:
                ledger = None
        if ledger is None:
            return 404, {"ok": False,
                         "error": "no authorized usage ledger for this session"}
        authorized_sid = str(ws.session_id or "")
        info = _sctx.usage_ledger_authorization_info(ledger)
        cfg = getattr(ws.ctx, "cfg", None)
        lineage = _sctx.usage_lineage_identity(cfg)
        authorized_roots = {authorized_sid}
        for value in (ws.usage_root_task_id, ws.budget_root_task_id,
                      getattr(cfg, "_root_task_id", "") if cfg else "",
                      lineage.get("root_task_id", "")):
            text = str(value or "").strip()
            if text:
                authorized_roots.add(text)
        authorized_projects: set[str] = set()
        authorized_campaigns: set[str] = set()
        for value in (lineage.get("campaign_id", ""),
                      getattr(cfg, "_campaign_id", "") if cfg else ""):
            text = str(value or "").strip()
            if text:
                authorized_campaigns.add(text)
        if (info["top_root"] in authorized_roots
                or info["top_session"] == authorized_sid):
            authorized_projects |= info["top_projects"]
            authorized_campaigns |= info["top_campaigns"]
        owned_entries = [
            e for e in info["entries"]
            if _sctx.usage_entry_owned(
                e, session_id=authorized_sid, root_ids=authorized_roots)
        ]
        for ent in owned_entries:
            ptext = str(ent.get("project_id") or "").strip()
            if ptext:
                authorized_projects.add(ptext)
            ctext = str(ent.get("campaign_id") or "").strip()
            if ctext:
                authorized_campaigns.add(ctext)
            rtext = str(ent.get("root_task_id") or "").strip()
            if rtext:
                authorized_roots.add(rtext)
        # Reject foreign project/campaign/tree selection not belonging to
        # this session's authorized ledger identity.
        project_id = str(src.get("project_id") or "").strip()
        if project_id and project_id not in authorized_projects:
            return 403, {"ok": False,
                         "error": "requested project is not authorized for "
                                  "this session"}
        campaign_id = str(src.get("campaign_id") or "").strip()
        if campaign_id and campaign_id not in authorized_campaigns:
            return 403, {"ok": False,
                         "error": "requested campaign is not authorized for "
                                  "this session"}
        root_task_id = str(src.get("root_task_id")
                           or src.get("tree") or "").strip()
        if not root_task_id and scope == "tree":
            root_task_id = (str(ws.usage_root_task_id or "").strip()
                            or authorized_sid)
        if root_task_id:
            allowed_tree_roots = authorized_roots | authorized_campaigns
            if root_task_id not in allowed_tree_roots:
                return 403, {"ok": False,
                             "error": "requested tree/root is not authorized "
                                      "for this session"}
        day = str(src.get("day") or "").strip() or None
        raw_bd = src.get("breakdowns") or src.get("breakdown") or []
        if isinstance(raw_bd, str):
            raw_bd = [part.strip() for part in raw_bd.split(",")]
        if not isinstance(raw_bd, (list, tuple)):
            raw_bd = []
        breakdowns = tuple(str(x).strip() for x in raw_bd if str(x).strip())
        query_obj = ur.UsageQuery(
            project_id=project_id,
            root_task_id=root_task_id,
            session_id=(ws.session_id if scope == "session" else
                        str(src.get("session_id") or "")),
            campaign_id=campaign_id,
            scope=scope,
            timezone=timezone,
            day=day,
            breakdowns=breakdowns,
        )
        try:
            report = ur.project_usage(ledger, query_obj)
        except ur.UsageReportError as exc:
            return 400, {"ok": False, "error": str(exc)}
        # Enforce session/tree ownership for scopes that could otherwise
        # summarize rows written by sibling sessions in a shared ledger.
        if scope not in ("session", "tree"):
            allowed_roots = authorized_roots | authorized_campaigns
            rows = (report.get("detail") or {}).get("attempts") or []
            for row in rows:
                if not _sctx.usage_entry_owned(
                        row, session_id=authorized_sid,
                        root_ids=allowed_roots):
                    return 403, {
                        "ok": False,
                        "error": "usage scope includes rows not authorized "
                                 "for this session",
                    }
        # Redacted allowlisted projection only (never raw ledger data).
        safe_report = json.loads(ur.export_usage_json(report, indent=None))
        safe_report = _sctx.scrub_usage_payload(safe_report)
        out = dict(safe_report)
        out["ok"] = True
        return 200, out

    @staticmethod
    def _usage_billing_dir(root: Path) -> Path:
        from . import session_ctx
        return session_ctx.authorized_billing_dir(root)

    def _steer(self, ws: WorkspaceSession,
               body: dict[str, Any]) -> tuple[int, Any]:
        """Queue a steering message into the session's steering inbox."""
        message = str(body.get("message") or body.get("text") or "").strip()
        if not message:
            return 400, {"error": "message is required"}
        ws.queue_steering(message)
        ws.last_activity = time.time()
        note = message[:4000]
        bus = getattr(ws.ctx, "event_bus", None)
        if bus is not None:
            try:
                bus.emit("steer_queued", note=note, text=note, message=note,
                         queued=True)
            except _DAEMON_BEST_EFFORT_ERRORS as exc:
                logger.debug("Could not emit steer_queued event: %s", exc)
        return 200, {"ok": True, "session_id": ws.session_id,
                     "queued": True, "note": note}

    def _control(self, ws: WorkspaceSession,
                 body: dict[str, Any]) -> tuple[int, Any]:
        from . import control_ui

        def enqueue(data):
            item = ws.enqueue_prompt(data["text"], mode=data.get("mode") or "task",
                                     pinned=data.get("pinned"))
            self._persist_durable_session(ws)
            self._emit_queue_updated(ws)
            return item.to_dict()

        def retry(strategy):
            if not ws.task or ws.workers:
                return "No settled task to retry"
            task = ws.task + (f"\nRetry strategy: {strategy}" if strategy else "")
            payload = {"task": task, "apply": ws.last_apply,
                       "client_id": "retry"}
            if ws.last_review:
                payload["review"] = True
            code, reply = self._prompt(ws, payload)
            return "" if code == 202 else reply["error"]

        if getattr(ws.ctx.review_queue, "durable", False):
            self._recover_session_reviews(ws)
        with self._lock:
            ws.last_activity = time.time()
            plane = ws.ensure_control()
            code, payload = control_ui.submit(
                plane, ws.session_id, body or {},
                cfg=ws.ctx.cfg, enqueue=enqueue,
                cancel=lambda: self._cancel(ws), retry=retry,
                review_queue=getattr(ws.ctx, "review_queue", None),
                root=ws.ctx.root or ws.project_root)
            if code == 200:
                payload["version"] = plane.snapshot().get("version")
            return code, payload

    def _control_snapshot(self, ws: WorkspaceSession) -> tuple[int, Any]:
        """WP-9316: the session's control-plane snapshot (commands + drafts)."""
        state = self._control_state(ws)
        out = {
            "ok": True,
            "session_id": ws.session_id,
            "version": state.get("version"),
            "control": state,
            "staged_diff": state.get("staged_diff"),
            "staged_reviews": list(state.get("staged_reviews") or []),
            "revision_targets": list(state.get("revision_targets") or []),
        }
        self._publish_pending(out, state)
        return 200, out

    def _queue(self, ws: WorkspaceSession,
               body: dict[str, Any]) -> tuple[int, Any]:
        """Enqueue / edit / cancel / clear the session's prompt queue."""
        action = str(body.get("action") or "enqueue").strip().lower()
        if action in ("", "enqueue", "add"):
            text = str(body.get("text") or body.get("prompt") or "").strip()
            if not text:
                return 400, {"error": "text is required"}
            execution_mode, mode_error = resolve_execution_mode_override(body)
            if mode_error:
                return 400, {"ok": False, "error": mode_error,
                             "valid_modes": list(_LOOP_MODES)}
            try:
                item = ws.enqueue_prompt(
                    text, mode=str(body.get("mode") or "task"),
                    pinned=body.get("pinned"),
                    execution_mode=execution_mode)
            except ValueError:
                return 429, {"error": f"prompt queue is full "
                                      f"({MAX_QUEUED_PROMPTS} max)"}
            ws.last_activity = time.time()
            self._persist_durable_session(ws)
            self._emit_queue_updated(ws)
            return 200, {"ok": True, "item": item.to_dict(),
                         "queue": ws.list_prompt_queue()}
        if action == "edit":
            item_id = str(body.get("item_id") or body.get("itemId") or "")
            text = str(body.get("text") or "").strip()
            if not item_id or not text:
                return 400, {"error": "item_id and text are required"}
            item = ws.edit_queued_prompt(item_id, text)
            if item is None:
                return 404, {"error": f"queued prompt not found: {item_id}"}
            ws.last_activity = time.time()
            self._persist_durable_session(ws)
            self._emit_queue_updated(ws)
            return 200, {"ok": True, "item": item.to_dict(),
                         "queue": ws.list_prompt_queue()}
        if action == "cancel":
            item_id = str(body.get("item_id") or body.get("itemId") or "")
            if not item_id:
                return 400, {"error": "item_id is required"}
            if not ws.cancel_queued_prompt(item_id):
                return 404, {"error": f"queued prompt not found: {item_id}"}
            ws.last_activity = time.time()
            self._persist_durable_session(ws)
            self._emit_queue_updated(ws)
            return 200, {"ok": True, "item_id": item_id,
                         "queue": ws.list_prompt_queue()}
        if action == "clear":
            removed = ws.clear_prompt_queue()
            ws.last_activity = time.time()
            self._persist_durable_session(ws)
            self._emit_queue_updated(ws)
            return 200, {"ok": True, "removed": removed,
                         "queue": ws.list_prompt_queue()}
        if action in ("reorder", "move"):
            item_id = str(body.get("item_id") or body.get("itemId") or "")
            if not item_id:
                return 400, {"error": "item_id is required"}
            if not any(i.item_id == item_id for i in ws.prompt_queue):
                return 404, {"error": f"queued prompt not found: {item_id}"}
            direction = body.get("direction")
            to_index = body.get("to_index")
            index = body.get("index")
            try:
                if to_index is not None:
                    to_index = int(to_index)
                if index is not None:
                    index = int(index)
            except (TypeError, ValueError):
                return 400, {"error": "index must be an integer"}
            changed = ws.reorder_prompt_queue(
                item_id, direction, index=index, to_index=to_index)
            ws.last_activity = time.time()
            self._persist_durable_session(ws)
            self._emit_queue_updated(ws)
            return 200, {"ok": True, "reordered": bool(changed),
                         "item_id": item_id,
                         "queue": ws.list_prompt_queue()}
        return 400, {"error": f"unknown action: {action}"}

    def _emit_queue_updated(self, ws: WorkspaceSession) -> None:
        """Emit a ``queue_updated`` event with queued prompt text redacted."""
        bus = getattr(ws.ctx, "event_bus", None)
        emit = getattr(bus, "emit", None)
        if not callable(emit):
            return
        from . import safety
        from . import security
        with ws._queue_lock:
            redacted = [
                {"item_id": i.item_id,
                 "text": security.redact_secrets_in_text(
                     safety.redact(i.text)),
                 "mode": i.mode,
                 "pinned": list(i.pinned),
                 "execution_mode": getattr(i, "execution_mode", ""),
                 "created_at": i.created_at}
                for i in ws.prompt_queue
            ]
        try:
            emit("queue_updated", queue_len=len(redacted), queue=redacted)
        except _DAEMON_BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not emit queue update: %s", exc)
            pass

    def _diff(self, ws: WorkspaceSession) -> tuple[int, Any]:
        """A redacted unified diff of the session's worktree / changed files."""
        return 200, self._diff_payload(ws)

    def _create_or_attach(self, body: dict[str, Any]) -> tuple[int, Any]:
        sid = str(body.get("session_id") or body.get("sessionId")
                  or body.get("sid") or "").strip()
        client = str(body.get("client_id") or body.get("clientId") or "http")
        root = (body.get("root") or body.get("project")
                or body.get("workspace") or body.get("path")
                or body.get("cwd") or "")
        execution_mode, mode_error = resolve_execution_mode_override(body)
        if mode_error:
            return 400, {"ok": False, "error": mode_error,
                         "valid_modes": list(_LOOP_MODES)}
        if sid:
            if sid.lower() == "local":
                return 400, {
                    "ok": False, "error": "local is not a daemon session; use "
                                          "the explicit local-session path",
                    "detail": "local is not a daemon session",
                }
            ws = self.get_session(sid)
            if ws is None:
                return 404, {"error": f"session not found: {sid}"}
            if str(root).strip() and not self._workspace_matches(ws, root):
                return 409, {
                    "ok": False,
                    "error": f"session {sid} belongs to a different workspace",
                    "detail": f"session {sid} belongs to a different workspace",
                    "session_id": sid,
                }
            ws.attached_clients.add(client)
            ws.last_activity = time.time()
            ws.persist_snapshot = True
            if execution_mode:
                # Session-level override is snapshotted by each task start.
                # Mutate the live cfg only while no task is in flight; during
                # a run this only affects FUTURE tasks (the in-flight worker
                # keeps its snapshot and restores/syncs in its finally block).
                with self._lock:
                    ws.session_execution_mode = execution_mode
                    if (ws.state not in _ACTIVE_STATES
                            and not getattr(ws, "workers", None)):
                        try:
                            ws.ctx.cfg.execution_mode = execution_mode
                            if not isinstance(
                                    getattr(ws.ctx.cfg, "sources", None),
                                    dict):
                                ws.ctx.cfg.sources = {}
                            ws.ctx.cfg.sources["execution_mode"] = (
                                "daemon /v1/sessions")
                        except (AttributeError, TypeError, ValueError):
                            pass
            self._persist_durable_session(ws)
            return 200, self._session_view(
                ws, extra={"attached": True, "resolved": True,
                           "created": False, "mode": "daemon"})
        resolve_only = any(bool(body.get(key)) for key in (
            "attach", "resolve", "resolve_existing", "existing",
            "existing_only", "attach_existing", "workspace_match"))
        if body.get("create") is False:
            resolve_only = True
        if resolve_only:
            if not str(root).strip():
                return 400, {"error": "root is required to resolve a session"}
            try:
                ws = self.resolve_session("", root)
            except SessionResolveError as exc:
                payload: dict[str, Any] = {
                    "ok": False, "error": exc.detail, "detail": exc.detail,
                    "status": exc.status,
                }
                if exc.sessions:
                    payload["sessions"] = exc.sessions
                return exc.status, payload
            ws.attached_clients.add(client)
            ws.last_activity = time.time()
            ws.persist_snapshot = True
            self._persist_durable_session(ws)
            return 200, self._session_view(
                ws, extra={"attached": True, "resolved": True,
                           "created": False, "mode": "daemon"})
        if not str(root).strip():
            return 400, {"error": "root is required to create a session"}
        try:
            channels = body.get("channels") or body.get("permission_relay_channels")
            ws = self.create_session(
                Path(str(root)),
                profile=str(body.get("profile") or ""),
                permission_mode=str(body.get("permission_mode")
                                    or body.get("permissionMode") or ""),
                execution_mode=execution_mode,
                worktree_name=str(body.get("worktree")
                                  or body.get("worktree_name") or ""),
                dirty_policy=str(body.get("dirty_policy") or "refuse"),
                relay_channels=channels,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            return 400, {"error": f"{type(exc).__name__}: {exc}"}
        ws.background = bool(body.get("background", False))
        ws.attached_clients.add(client)
        self._persist_durable_session(ws)
        return 201, self._session_view(
            ws, extra={"attached": False, "resolved": False,
                       "created": True, "mode": "daemon"})

    def _max_parallel(self, cfg: Any = None) -> int:
        """The clamped `max_parallel_sessions` ceiling (1..16, default 3)."""
        cfg = cfg if cfg is not None else self._cfg_template
        try:
            return max(1, min(16, int(
                getattr(cfg, "max_parallel_sessions", 3) or 3)))
        except (TypeError, ValueError):
            return 3

    def _background_active_count(self) -> int:
        """Background sessions currently running or waiting on permission."""
        with self._lock:
            return sum(
                1 for ws in self._sessions.values()
                if ws.background and ws.state in _ACTIVE_STATES)

    def _prompt(self, ws: WorkspaceSession,
                body: dict[str, Any]) -> tuple[int, Any]:
        task = str(body.get("task") or body.get("prompt")
                   or body.get("message") or "").strip()
        if not task:
            return 400, {"error": "task is required"}
        execution_mode, mode_error = resolve_execution_mode_override(body)
        if mode_error:
            return 400, {"ok": False, "error": mode_error,
                         "valid_modes": list(_LOOP_MODES)}
        apply_, review_, mode_name = resolve_prompt_mode(
            body, default_apply=False)
        # R15-F4: a session whose config asks for review sign-off must never
        # let a direct apply prompt bypass review. An explicit `no_review`
        # (or an explicit review request) stays authoritative.
        explicit_no_review = _mode_bool(
            body.get("no_review", body.get("noReview")), False)
        if (apply_ and not review_ and not explicit_no_review
                and bool(getattr(ws.ctx.cfg, "review", False))):
            apply_, review_, mode_name = False, True, "review"
        client = str(body.get("client_id") or body.get("clientId") or "http")
        deadline = time.monotonic() + 5.0
        while True:
            finishing: list[threading.Thread] = []
            with self._lock:
                if ws.state in _ACTIVE_STATES:
                    return 409, {"error": "session is busy"}
                if ws.workers:
                    # A finished worker exposes idle/done before its finally
                    # block persists and prunes itself from ws.workers. Wait
                    # outside the admission lock so an immediate follow-up
                    # prompt is accepted once cleanup finishes instead of a
                    # spurious 409 "session is busy".
                    if time.monotonic() >= deadline:
                        return 409, {"error": "session is busy"}
                    finishing = list(ws.workers)
                else:
                    # WP-9009: while the daemon is quiescing (this root or
                    # globally), refuse NEW prompts so a concurrent `quiesce()`
                    # cannot be undercut by a freshly-admitted run. Active
                    # foreground sessions are left to drain on their own; only
                    # admission is refused here.
                    if self._quiescing_for(ws):
                        return 409, {"error": "session is quiescing"}
                    ws.background = ws.background or bool(
                        body.get("background", False))
                    if ws.background:
                        limit = self._max_parallel(ws.ctx.cfg)
                        active_bg = sum(
                            1 for s in self._sessions.values()
                            if s.background and s.state in _ACTIVE_STATES)
                        if active_bg >= limit:
                            return 429, {
                                "error": f"max_parallel_sessions ({limit}) "
                                         f"reached: {active_bg} background "
                                         f"session(s) already running; cancel "
                                         f"one or wait for it to finish"}
                    ws.attached_clients.add(client)
                    spawn_extra = ({"execution_mode": execution_mode}
                                   if execution_mode else {})
                    if review_:
                        self._spawn_prompt(ws, task, apply_, review=True,
                                           **spawn_extra)
                    else:
                        self._spawn_prompt(ws, task, apply_, **spawn_extra)
                    state = ws.state
                    break
            current = threading.current_thread()
            for worker in finishing:
                if worker is not current and worker.is_alive():
                    worker.join(timeout=max(0.01, deadline - time.monotonic()))
        effective_mode = (
            execution_mode
            or str(getattr(ws, "session_execution_mode", "") or "")
            or str(getattr(ws.ctx.cfg, "execution_mode", "auto") or "auto"))
        return 202, {
            "ok": True, "session_id": ws.session_id,
            "state": state, "mode": mode_name,
            "execution_mode": effective_mode,
            "requested_execution_mode": execution_mode,
            "apply": bool(apply_), "review": bool(review_),
            "permission_timeout_s": float(getattr(
                ws.ctx.cfg, "permission_relay_timeout_s", 120.0) or 120.0),
            "permissions_endpoint": (
                f"/v1/sessions/{ws.session_id}/permission"),
            "events_endpoint": f"/v1/sessions/{ws.session_id}/events",
        }

    def _spawn_prompt(self, ws: WorkspaceSession, task: str,
                      apply_: bool, pinned: list[str] | None = None,
                      review: bool = False,
                      execution_mode: str = "") -> None:
        """Mark `ws` running and start a worker for `task` (no busy/parallel
        checks: the caller owns admission, e.g. the prompt queue auto-drain)."""
        if ws.control is not None and ws.control.fenced:
            ws.control = None
        mode, mode_error = resolve_execution_mode_override(
            execution_mode=execution_mode)
        if mode_error:
            raise ValueError(mode_error)
        ws.ensure_control().start_turn()
        ws.last_apply = bool(apply_)
        ws.last_review = bool(review)
        ws.task = task
        ws.pinned = [str(p) for p in (pinned or []) if str(p)]
        ws.progress = {"phase": "running", "step": 0,
                       "max_steps": int(getattr(ws.ctx.cfg, "max_steps", 0)
                                         or 0)}
        ws.error = ""
        ws.last_permission_decision = {}
        ws.permission_timeout_count = 0
        ws.permission_request_deadline = 0.0
        ws.state = "running"
        ws.last_activity = time.time()
        ws.persist_snapshot = True
        # R15 F1: mirror the user turn into project history and snapshot the
        # running state before the worker starts.
        self._ensure_history_session(ws)
        self._record_history_turn(ws, "user", task)
        self._persist_durable_session(ws)
        # WP-9009: a fresh prompt starts from a CLEAR cancel event, so a prior
        # cancel (which set `ctx.cancel_event`) can never permanently poison the
        # session's next run.
        try:
            ws.ctx.cancel_event.clear()
        except (AttributeError, TypeError) as exc:
            logger.debug("Could not clear session cancel event: %s", exc)
            pass
        with self._lock:
            # Spawn and append atomically with respect to the worker's own
            # finally-prune (which takes self._lock), so a fast finishing
            # worker can never be appended after it already pruned itself.
            # Snapshot the session-level override into the worker: an attach
            # during the run then only changes future tasks, never this one.
            task_execution_mode = (
                mode
                or str(getattr(ws, "session_execution_mode", "") or ""))
            worker = spawn_thread_with_context(
                self._prompt_worker,
                args=(ws.session_id, task, apply_, ws.pinned, bool(review),
                      task_execution_mode),
                name=f"pedacito-daemon-{ws.session_id[-6:]}", daemon=True)
            ws.workers.append(worker)

    def _auto_resume(self, ws: WorkspaceSession,
                     body: dict[str, Any]) -> tuple[int, Any]:
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            return 400, {"ok": False, "error": "enabled must be a boolean"}
        with self._lock:
            ws.auto_resume_rate_limits = enabled
            try:
                ws.ctx.cfg.auto_resume_rate_limits = enabled
            except (AttributeError, TypeError, ValueError) as exc:
                logger.debug("Could not update auto-resume config: %s", exc)
                pass
        return 200, {"ok": True, "session_id": ws.session_id,
                     "auto_resume_rate_limits": enabled}

    def _cooldown_watch(self) -> None:
        """Resume opted-in sessions after their provider cooldown expires.

        W041: a session whose worker is still parked on the cooldown resumes
        IN-PLACE (signal ``_rate_limit_resume``) so the pending call continues
        without resubmitting the top-level task. Only a *restored* session (no
        live worker -- e.g. after a daemon restart) falls back to
        ``_spawn_prompt``."""
        while not self._cooldown_stop.wait(1.5):
            now = time.time()
            with self._lock:
                due = [ws for ws in self._sessions.values()
                       if ws.state == "paused_rate_limit"
                       and ws.auto_resume_rate_limits
                       and not ws._rate_limit_worker_exited
                       and now >= ws.rate_limit_reset_at]
                for ws in due:
                    ws.state = "idle"  # claim this cooldown exactly once
            for ws in due:
                with self._lock:
                    if (ws.state != "idle"
                            or self._cooldown_stop.is_set()
                            or ws.ctx.cancel_event.is_set()):
                        continue
                    if not ws.auto_resume_rate_limits:
                        ws.state = "paused_rate_limit"
                        continue
                root = Path(ws.ctx.root or ws.project_root or Path.cwd())
                journal = None
                try:
                    from .journal import TaskJournal
                    journal = TaskJournal(root, ws.task or "rate-limit resume",
                                          session_id=ws.session_id,
                                          wal_id=ws.journal_wal_id or None)
                    journal.append("rate_limit_resume",
                                   provider=ws.rate_limit_provider)
                except _DAEMON_BEST_EFFORT_ERRORS as exc:
                    logger.debug("Could not record rate-limit resume: %s", exc)
                    journal = None
                resumed = False
                with self._lock:
                    if ws.state == "idle" and not self._cooldown_stop.is_set():
                        if ws.ctx.cancel_event.is_set():
                            # Cancelled while the resume was being journaled:
                            # never wake or respawn a cancelled task.
                            continue
                        if not ws.auto_resume_rate_limits:
                            # Opted out while the resume was being journaled:
                            # restore paused_rate_limit and never wake or respawn.
                            ws.state = "paused_rate_limit"
                            continue
                        if ws._rate_limit_worker_parked:
                            # In-place resume: wake the parked worker. Never
                            # re-dispatch the whole task.
                            ws._rate_limit_resume.set()
                            resumed = True
                        elif ws._rate_limit_worker_exited:
                            # A live worker surfaced RateLimitPausedError and
                            # stopped. Surface the paused/exhausted state and
                            # require explicit continuation: NEVER blind-replay
                            # the already-started task (which duplicates edits).
                            continue
                        else:
                            # Restored session (no live worker): re-dispatch.
                            resume_mode = str(getattr(
                                ws, "rate_limit_execution_mode", "") or "")
                            spawn_extra = ({"execution_mode": resume_mode}
                                           if resume_mode else {})
                            if ws.rate_limit_review:
                                self._spawn_prompt(
                                    ws, ws.task, ws.rate_limit_apply,
                                    pinned=getattr(ws, "pinned", None),
                                    review=True, **spawn_extra)
                            else:
                                self._spawn_prompt(
                                    ws, ws.task, ws.rate_limit_apply,
                                    pinned=getattr(ws, "pinned", None),
                                    **spawn_extra)
                            resumed = True
                if resumed and journal is not None:
                    try:
                        journal.close(status="paused_resumed")
                    except _DAEMON_BEST_EFFORT_ERRORS as exc:
                        logger.debug("Could not close rate-limit resume journal: %s", exc)

    def _on_bus_event(self, session_id: str, env: Any) -> None:
        """Mirror permission traffic and live run progress into the session."""
        kind = str(getattr(env, "kind", "") or "")
        payload = dict(getattr(env, "payload", None) or {})
        with self._lock:
            ws = self._sessions.get(session_id)
        if ws is None:
            return
        if kind == "permission_decision":
            ws.last_permission_decision = dict(payload or {})
            reason = str(payload.get("reason") or "").strip().lower()
            decision = str(payload.get("decision") or "").strip().lower()
            if reason == "timeout" and not payload.get("reused"):
                ws.permission_timeout_count = int(
                    getattr(ws, "permission_timeout_count", 0) or 0) + 1
                try:
                    deadline = float(
                        payload.get("deadline")
                        or payload.get("expires_at") or 0.0)
                except (TypeError, ValueError):
                    deadline = 0.0
                rid = str(payload.get("request_id") or "")
                detail = str(payload.get("action_summary") or "")
                msg = (
                    "permission timeout: request "
                    + (f"{rid} " if rid else "")
                    + "timed out before the deadline "
                    + (f"({deadline:.3f}s)" if deadline > 0 else "(unknown)")
                    + " without a decision; the action was denied"
                    + (f" ({detail})" if detail else ""))
                if not str(getattr(ws, "error", "") or "").strip():
                    ws.error = msg
            if ws.state == "waiting_permission":
                # A live worker continues running after its decision; a
                # recovered (worker-less) parked session returns to a settled
                # state instead of pretending a task is running/replayed.
                workers = getattr(ws, "workers", None)
                if workers is None or workers:
                    ws.state = "running"
                else:
                    if decision in ("deny", "denied"):
                        ws.state = "cancelled" if ws.background else "idle"
                    else:
                        ws.state = "idle"
            return
        if kind == "review_staged":
            if ws.state == "running":
                ws.state = "waiting_review"
            return
        if kind == "review_decision":
            if ws.state == "waiting_review":
                ws.state = "running"
            return
        if kind == "permission_request":
            if ws.state == "running":
                ws.state = "waiting_permission"
            try:
                ws.permission_request_deadline = float(
                    payload.get("deadline")
                    or payload.get("expires_at") or 0.0)
            except (TypeError, ValueError):
                pass
            self._notify(ws, "permission",
                         str(payload.get("action_summary")
                             or "Permission requested"))
            # WP-5104: forward the parked prompt to the session's relay channels
            # (a no-op for foreground sessions or when no channel is configured).
            self._relay_permission(ws, payload)
            return
        self._on_live_event(ws, kind, payload)

    def _on_live_event(self, ws: WorkspaceSession, kind: str,
                       payload: dict[str, Any]) -> None:
        """Advance `progress` / `tokens` / `cost_usd` / `last_activity` while a
        background run executes, so `agents list` reads fresh values instead of
        the values only written at completion (BUG-008 / UX #3)."""
        if kind not in _LIVE_EVENT_KINDS:
            return
        ws.last_activity = time.time()
        if kind == "step":
            n = _as_int(payload.get("n"))
            if n > 0:
                prog = dict(getattr(ws, "progress", None) or {})
                prog["phase"] = "running"
                prog["step"] = n
                ws.progress = prog
        elif kind == "gather_done":
            steps = _as_int(payload.get("steps"))
            if steps:
                prog = dict(getattr(ws, "progress", None) or {})
                prog["step"] = steps
                ws.progress = prog
        elif kind == "call":
            tokens = dict(getattr(ws, "tokens", None) or {})
            pt = _as_int(payload.get("prompt_tokens"))
            ct = _as_int(payload.get("completion_tokens"))
            tokens["prompt"] = _as_int(tokens.get("prompt")) + pt
            tokens["completion"] = _as_int(tokens.get("completion")) + ct
            tokens["total"] = tokens["prompt"] + tokens["completion"]
            ws.tokens = tokens
            ws.cost_usd = _as_float(getattr(ws, "cost_usd", 0.0)) \
                + _as_float(payload.get("cost"))

    def _notify(self, ws: WorkspaceSession, event: str, detail: str) -> None:
        """Fire the configured notification channels for `ws`; never raises."""
        try:
            from . import notify as notify_mod
            note = notify_mod.make_notification(
                event, detail, session_id=ws.session_id,
                project=Path(str(ws.project_root or ws.ctx.root or "")).name,
                cost_usd=ws.cost_usd)
            notify_mod.dispatch_async(ws.ctx.cfg, note)
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("Could not dispatch daemon notification: %s", exc)
            pass

    def _clear_run_grants(self, ws: WorkspaceSession) -> None:
        """W074: clear run-scoped grants at run end and pause/resume boundaries.

        Clears run-scoped (`allow_run`) grants and run-scoped external-write
        grants so an admin-revoked permission or expired run grant is never
        revived for the next run or after a pause."""
        broker = getattr(ws.ctx, "permission_broker", None)
        clear = getattr(broker, "clear_run_grants", None)
        if callable(clear):
            try:
                clear()
            except Exception as exc:
                logger.debug("Could not clear run grants: %s", exc)

    def _revalidate_session_policy_and_grants(self, ws: WorkspaceSession) -> None:
        """W074: reload managed/project policy and expire session grants on change."""
        from . import policy as policy_mod
        ctx = ws.ctx
        pol = getattr(ctx, "policy", None)
        changed = False
        if pol is not None and hasattr(pol, "revalidate"):
            try:
                changed = bool(pol.revalidate())
            except Exception as exc:
                logger.debug("Policy revalidation failed: %s", exc)
        elif getattr(ctx, "cfg", None) is not None:
            try:
                ctx.policy = policy_mod.PolicyEngine(
                    ctx.cfg, root=ctx.root,
                    event_bus=getattr(ctx, "event_bus", None),
                    budget_ledger=getattr(ctx, "budget_ledger", None))
            except Exception as exc:
                logger.debug("Policy creation failed: %s", exc)
        broker = getattr(ctx, "permission_broker", None)
        if broker is not None:
            reval = getattr(broker, "revalidate_policy", None)
            if callable(reval):
                try:
                    reval(getattr(ctx, "cfg", None), getattr(ctx, "root", None))
                except Exception as exc:
                    logger.debug("Broker policy revalidation failed: %s", exc)
            if changed:
                clear_sess = getattr(broker, "clear_session_grants", None)
                if callable(clear_sess):
                    try:
                        clear_sess("policy_changed")
                    except Exception as exc:
                        logger.debug("Could not expire session grants: %s", exc)

    def _wait_rate_limit_resume(self, ws: WorkspaceSession, ctx: Any) -> bool:
        """W041: park the worker in-place until the cooldown watcher wakes it.

        Returns True when the resume was signalled (retry the pending call);
        False when cancelled during the wakeup race (zero further requests)."""
        while True:
            if ctx.cancel_event.is_set():
                with self._lock:
                    ws._rate_limit_worker_parked = False
                return False
            if ws._rate_limit_resume.wait(timeout=0.25):
                ws._rate_limit_resume.clear()
                if ctx.cancel_event.is_set():
                    # Cancelled in the same slice the resume was signalled:
                    # never retry a cancelled task.
                    with self._lock:
                        ws._rate_limit_worker_parked = False
                    return False
                with self._lock:
                    ws._rate_limit_worker_parked = False
                return True

    def _park_for_rate_limit(self, ws: WorkspaceSession, exc: RateLimitPausedError,
                             task: str, apply_: bool,
                             parked_worker: bool = False,
                             review: bool = False,
                             execution_mode: str = "") -> bool:
        """Record a rate-limit pause and report whether to auto-resume in-place.

        W041: stores the pause metadata + journal WAL, clears run-scoped
        permission grants (W074), and marks the session parked. ``parked_worker``
        is True when the caller (the in-place pause hook) will wait on
        ``_rate_limit_resume`` inside the pending LLM call; False when the
        worker is parking-and-stopping (``_prompt_worker``'s exception handler),
        so the cooldown watcher never re-dispatches a live task that already
        surfaced ``RateLimitPausedError``. Returns the auto_resume opt-in."""
        ws.error = str(exc)
        ws.rate_limit_provider = exc.provider
        ws.rate_limit_reset_at = exc.reset_at or (time.time() + exc.retry_after_s)
        ws.rate_limit_apply = bool(apply_)
        ws.rate_limit_review = bool(review)
        ws.rate_limit_execution_mode = str(execution_mode or "")
        ws.rate_limit_credential_id = str(getattr(exc, "credential_id", "") or "")
        ws.rate_limit_hard_quota = bool(getattr(exc, "hard_quota", False))
        ws.auto_resume_rate_limits = bool(
            getattr(ws.ctx.cfg, "auto_resume_rate_limits", False))
        # W074: revalidate permissions before the next protected operation --
        # an admin-revoked run-scoped grant must never survive the pause.
        self._clear_run_grants(ws)
        # Publish the paused WAL and its id BEFORE flipping the state: observers
        # (tests, `agents list`, the cooldown watcher) treat `paused_rate_limit`
        # as the signal that both are already in place.
        ws.journal_wal_id = ""
        try:
            from .journal import TaskJournal
            journal = TaskJournal(
                Path(ws.ctx.root or ws.project_root or Path.cwd()),
                task or "rate-limited task", session_id=ws.session_id)
            _resume_payload = {"task": task, "apply": bool(apply_),
                               "review": bool(review)}
            if execution_mode:
                _resume_payload["execution_mode"] = str(execution_mode)
            journal.record_pause(
                str(exc), provider=exc.provider,
                retry_after_s=exc.retry_after_s,
                reset_at=ws.rate_limit_reset_at,
                resume_payload=_resume_payload)
            ws.journal_wal_id = journal.wal_id
        except _DAEMON_BEST_EFFORT_ERRORS as exc2:
            logger.debug("Could not record rate-limit pause: %s", exc2)
            pass
        with self._lock:
            ws.state = "paused_rate_limit"
            ws._rate_limit_worker_parked = bool(parked_worker)
            ws._rate_limit_worker_exited = not bool(parked_worker)
            ws._rate_limit_resume.clear()
        return ws.auto_resume_rate_limits

    def _make_rate_limit_pause_hook(self, ws: WorkspaceSession, ctx: Any,
                                    task: str, apply_: bool,
                                    review: bool = False,
                                    execution_mode: str = "") -> Callable[..., bool]:
        """Return the in-place pause hook the LLM client calls when a long
        cooldown cannot be waited out against a wall-clock budget (W041).

        The hook parks the session (state, journal WAL, W074 grant clear) and
        waits for ``_cooldown_watch`` to signal ``_rate_limit_resume``, all
        INSIDE the pending LLM call, so ``_execute_with_retry`` retries only
        that HTTP request and the top-level ``self._runner`` is never re-run.
        Returns True when resumed, False when cancelled during the wakeup."""
        def hook(provider: str, cred_id: str, reset_at: float,
                 retry_after_s: float, hard_quota: bool) -> bool:
            exc = RateLimitPausedError(
                f"Rate limit cooldown is {retry_after_s:.0f}s; task paused for "
                "automatic resume.",
                provider=provider, retry_after_s=retry_after_s,
                reset_at=reset_at)
            exc.credential_id = str(cred_id or "")
            exc.hard_quota = bool(hard_quota)
            self._park_for_rate_limit(ws, exc, task, apply_,
                                      parked_worker=True, review=review,
                                      execution_mode=execution_mode)
            if not self._wait_rate_limit_resume(ws, ctx):
                # Cancelled during the wakeup race: park cleanly and abort.
                ws.error = "cancelled during the rate-limit wait"
                with self._lock:
                    ws.state = "cancelled" if ws.background else "idle"
                ws.progress = {"phase": "cancelled", "step": 0, "max_steps": 0}
                return False
            # W041: the paused call resumed -- clear the stale pause error so a
            # clean completion metadata never carries a rate-limit failure.
            ws.error = ""
            self._clear_run_grants(ws)
            self._revalidate_session_policy_and_grants(ws)
            with self._lock:
                ws.state = "running"
            return True
        return hook

    def _prompt_worker(self, session_id: str, task: str,
                       apply_: bool, pinned: list[str] | None = None,
                       review: bool = False,
                       execution_mode: str = "") -> None:
        ws = self.get_session(session_id)
        if ws is None or ws.state == "closed":
            return
        ctx = ws.ctx
        bus = ctx.event_bus
        cfg = ctx.cfg
        requested_mode, _mode_error = resolve_execution_mode_override(
            execution_mode=execution_mode)
        saved_execution_mode = getattr(cfg, "execution_mode", _DAEMON_MISSING)
        _sources = getattr(cfg, "sources", None)
        saved_execution_source = (
            _sources.get("execution_mode", _DAEMON_MISSING)
            if isinstance(_sources, dict) else _DAEMON_MISSING)
        pins = [str(p) for p in (pinned or []) if str(p)]
        from .steering import ControlInbox
        plane = ws.ensure_control()
        try:
            cfg._steer = ControlInbox(plane, ws.steering_inbox, ctx.cancel_event)
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("Could not attach steering inbox to config: %s", exc)
        # WP-5403b: only a clean, non-cancelled settle may auto-drain the queue.
        drained_cleanly = False
        pending_head = None
        result = None
        try:
            if requested_mode:
                try:
                    cfg.execution_mode = requested_mode
                    if not isinstance(getattr(cfg, "sources", None), dict):
                        cfg.sources = {}
                    cfg.sources["execution_mode"] = "daemon /v1/prompts"
                except (AttributeError, TypeError, ValueError):
                    pass
            if bus is not None:
                bus.emit("prompt_started", task=task[:4000], apply=bool(apply_),
                         review=bool(review),
                         mode=("review" if review else
                               "apply" if apply_ else "dry_run"),
                         execution_mode=requested_mode,
                         pinned=list(pins))
            # W041: install the in-place pause hook so a long cooldown during
            # the task's LLM calls parks + resumes INSIDE the pending call
            # (_execute_with_retry), never re-running self._runner from the top
            # (which would duplicate already-completed edits).
            try:
                cfg._rate_limit_pause_hook = self._make_rate_limit_pause_hook(
                    ws, ctx, task, apply_, review=review,
                    execution_mode=requested_mode)
            except (AttributeError, TypeError, ValueError) as exc:
                logger.debug("Could not install rate-limit pause hook: %s", exc)
                pass
            self._revalidate_session_policy_and_grants(ws)
            with use_session(ctx), _DaemonBudgetScope(ws, ctx) as budget:
                budget.guard()
                if plane.paused:
                    plane.worker_boundary(ctx.cancel_event, finishing=True)
                    plane.begin_atomic()
                if self._runner is not None:
                    result = _call_daemon_runner(
                        self._runner, ctx, task, apply_, pins, bool(review),
                        execution_mode=requested_mode)
                else:
                    result = None
                detail = budget.check_refusal(result)
                if detail:
                    from .llm import BudgetExceeded
                    raise BudgetExceeded(detail)
            plane.worker_boundary(ctx.cancel_event, finishing=True)
            reply = ""
            changed: list[str] = []
            tokens: dict = {"prompt": 0, "completion": 0, "total": 0}
            cost_usd = 0.0
            result_ok = True
            result_error = ""
            if isinstance(result, dict):
                ws.checkpoint_id = str(result.get("checkpoint_id") or ws.checkpoint_id)
                reply = str(result.get("reply") or result.get("digest") or "")
                changed = list(result.get("changed_files")
                               or result.get("changed") or [])
                tokens = dict(result.get("tokens") or {})
                try:
                    cost_usd = float(result.get("cost_usd") or 0.0)
                except (TypeError, ValueError):
                    cost_usd = 0.0
                if result.get("ok") is False:
                    result_ok = False
                raw_err = str(result.get("error") or "").strip()
                if raw_err:
                    result_error = raw_err
                    if result.get("ok") is not True:
                        result_ok = False
            elif result is not None:
                reply = str(result)
            ws.changed_files = [str(f) for f in changed]
            ws.tokens = {"prompt": int(tokens.get("prompt") or 0),
                         "completion": int(tokens.get("completion") or 0),
                         "total": int(tokens.get("total") or 0)}
            ws.cost_usd = cost_usd
            if reply and str(reply).strip():
                self._record_history_turn(
                    ws, "assistant", str(reply),
                    checkpoint_id=ws.checkpoint_id,
                    tokens_in=int(ws.tokens.get("prompt") or 0),
                    tokens_out=int(ws.tokens.get("completion") or 0),
                    cost_usd=float(ws.cost_usd or 0.0))
            if ctx.cancel_event.is_set():
                # W041: /cancel during an active run is a cancellation, never
                # `done`/success with an empty error.
                existing = str(getattr(ws, "error", "") or "")
                ws.error = (existing if "cancel" in existing.lower()
                            else "cancelled")
                ws.state = "cancelled" if ws.background else "idle"
                ws.progress = {"phase": "cancelled", "step": 0,
                               "max_steps": 0}
                if bus is not None:
                    bus.emit("prompt_finished", ok=False,
                             reply=reply[:8000], cancelled=True)
                drained_cleanly = False
            else:
                perm_timed_out = int(
                    getattr(ws, "permission_timeout_count", 0) or 0) > 0
                if perm_timed_out or not result_ok:
                    # A permission timeout or unlanded/failed task must never
                    # emit a clean `prompt_finished(ok=True)` / `done` verdict.
                    if perm_timed_out:
                        if not str(getattr(ws, "error", "") or "").strip():
                            ws.error = (
                                "permission timeout: a pending permission "
                                "request expired before its deadline; the "
                                "action was denied")
                    else:
                        ws.error = (result_error
                                    or "task did not complete cleanly")
                    ws.state = "failed" if ws.background else "idle"
                    ws.progress = {"phase": "failed", "step": 0,
                                   "max_steps": 0}
                    if bus is not None:
                        bus.emit("prompt_error", ok=False,
                                 error=ws.error[:1000])
                    if ws.background:
                        self._notify(ws, "failed", ws.error)
                    drained_cleanly = False
                else:
                    # Background sessions keep a rich terminal state; attached
                    # (foreground) sessions return to `idle` so an editor can
                    # prompt them again -- the pre-WP-4202A contract tests rely
                    # on that. W041: a successful completion clears any stale
                    # pause error (e.g. after an in-place rate-limit resume).
                    ws.error = ""
                    # Once idle is visible a new draft belongs to the next
                    # turn, even while this worker is still persisting state.
                    with ws._queue_lock:
                        if ws.prompt_queue and not ws.prompt_queue[0].held:
                            head = ws.prompt_queue[0]
                            pending_head = (head.item_id, head.text)
                        ws.state = "done" if ws.background else "idle"
                    ws.progress = {"phase": "done", "step": 1, "max_steps": 1}
                    if bus is not None:
                        bus.emit("prompt_finished", ok=True, reply=reply[:8000])
                    if ws.background:
                        why = _exhausted_budget(ctx)
                        self._notify(ws, "budget" if why else "done",
                                     why or task)
                    drained_cleanly = True
        except RateLimitPausedError as exc:
            # W041: if the cancel landed around the pause, report cancelled
            # rather than a parked/done state; otherwise park and STOP -- the
            # in-place resume lives inside _execute_with_retry (5A). NEVER
            # re-run self._runner on an already-mutated task (no edit replay).
            if ctx.cancel_event.is_set():
                existing = str(getattr(ws, "error", "") or "")
                ws.error = (existing if "cancel" in existing.lower()
                            else "cancelled")
                ws.state = "cancelled" if ws.background else "idle"
                ws.progress = {"phase": "cancelled", "step": 0,
                               "max_steps": 0}
                return
            self._park_for_rate_limit(ws, exc, task, apply_,
                                      parked_worker=False, review=review,
                                      execution_mode=requested_mode)
            ws.progress = {"phase": "paused", "step": 0, "max_steps": 0}
            if bus is not None:
                bus.emit("prompt_error", ok=False, error=ws.error[:1000])
            return
        except CancelledError as exc:
            existing = str(getattr(ws, "error", "") or "")
            if "cancel" in existing.lower():
                ws.error = existing
            elif ctx.cancel_event.is_set():
                # A cancelled run must report cancellation rather than a
                # control-boundary fence message.
                ws.error = "cancelled"
            else:
                ws.error = str(exc) or "cancelled"
            ws.state = "cancelled" if ws.background else "idle"
            ws.progress = {"phase": "cancelled", "step": 0, "max_steps": 0}
            if bus is not None:
                bus.emit("prompt_finished", ok=False, reply="",
                         cancelled=True)
            return
        except Exception as exc:
            if ctx.cancel_event.is_set():
                existing = str(getattr(ws, "error", "") or "")
                ws.error = (existing if "cancel" in existing.lower()
                            else "cancelled")
                ws.state = "cancelled" if ws.background else "idle"
                ws.progress = {"phase": "cancelled", "step": 0,
                               "max_steps": 0}
                if bus is not None:
                    bus.emit("prompt_finished", ok=False, reply="",
                             cancelled=True)
                return
            ws.error = f"{type(exc).__name__}: {exc}"
            ws.state = "failed" if ws.background else "idle"
            ws.progress = {"phase": "failed", "step": 0, "max_steps": 0}
            if bus is not None:
                bus.emit("prompt_error", ok=False, error=ws.error[:1000])
            if ws.background:
                self._notify(ws, "failed", ws.error)
        finally:
            plane.finish_turn()
            self._clear_run_grants(ws)
            with self._lock:
                latest_session_mode = str(
                    getattr(ws, "session_execution_mode", "") or "")
            try:
                if requested_mode:
                    if saved_execution_mode is _DAEMON_MISSING:
                        cfg.__dict__.pop("execution_mode", None)
                    else:
                        cfg.execution_mode = saved_execution_mode
                    _cur_sources = getattr(cfg, "sources", None)
                    if isinstance(_cur_sources, dict):
                        if saved_execution_source is _DAEMON_MISSING:
                            _cur_sources.pop("execution_mode", None)
                        else:
                            _cur_sources["execution_mode"] = (
                                saved_execution_source)
                # Apply any session-level attach that landed mid-run to the
                # live config only now, after this task finished.
                if latest_session_mode:
                    cfg.execution_mode = latest_session_mode
                    if not isinstance(getattr(cfg, "sources", None), dict):
                        cfg.sources = {}
                    cfg.sources["execution_mode"] = "daemon /v1/sessions"
            except (AttributeError, TypeError, ValueError):
                pass
            ws.last_activity = time.time()
            self._persist_durable_session(ws)
            try:
                cfg.__dict__.pop("_steer", None)
            except (AttributeError, TypeError, KeyError) as exc:
                logger.debug("Could not clear steering config: %s", exc)
                pass
            try:
                cfg.__dict__.pop("_rate_limit_pause_hook", None)
            except (AttributeError, TypeError, KeyError) as exc:
                logger.debug("Could not clear rate-limit pause hook: %s", exc)
                pass
            # WP-9009: drop the finished worker from the live thread list so
            # `ws.workers` only ever holds in-flight threads (drain/stop join
            # semantics and the `draining` predicate stay honest).
            current = threading.current_thread()
            with self._lock:
                try:
                    ws.workers = [t for t in ws.workers if t is not current]
                except (AttributeError, TypeError, ValueError) as exc:
                    logger.debug("Could not prune finished worker: %s", exc)
                    pass
        # WP-5403b: auto-drain AFTER `_steer` is released so the next worker
        # owns it. Synchronize with `self._lock` and re-check cancel_event +
        # `_ACTIVE_STATES` atomically so a concurrent `_prompt` or `_cancel`
        # can never race with queue drain.
        if drained_cleanly and pending_head is not None:
            with self._lock:
                if (not ctx.cancel_event.is_set()
                        and not plane.fenced and not plane.paused
                        and ws.state not in _ACTIVE_STATES
                        and not self._quiescing_for(ws)):
                    nxt = ws.pop_next_prompt(expected=pending_head)
                    if nxt is not None:
                        # WP-9009: honor the queued item's mode and carry its
                        # pinned files instead of forcing apply=True / dropping
                        # the pins on every auto-drained prompt.
                        apply_nxt, review_nxt, _mode = resolve_prompt_mode(
                            {"mode": nxt.mode}, default_apply=False)
                        next_mode = str(getattr(
                            nxt, "execution_mode", "") or "")
                        spawn_extra = ({"execution_mode": next_mode}
                                       if next_mode else {})
                        if review_nxt:
                            self._spawn_prompt(
                                ws, nxt.text, apply_nxt,
                                pinned=list(nxt.pinned), review=True,
                                **spawn_extra)
                        else:
                            self._spawn_prompt(ws, nxt.text, apply_nxt,
                                               pinned=list(nxt.pinned),
                                               **spawn_extra)

    def _cancel(self, ws: WorkspaceSession) -> tuple[int, Any]:
        with self._lock:
            if not ws.ensure_control().fenced:
                ws.control.submit({"kind": "cancel"})
            with ws._queue_lock:
                for prompt in ws.prompt_queue:
                    prompt.held = True
        try:
            ws.ctx.cancel("cancelled")
        except (AttributeError, OSError, RuntimeError, ValueError) as exc:
            logger.debug("Could not cancel session context: %s", exc)
            pass
        # Ordinary cancellation always clears durable parked permissions (a
        # restart preserves them; an explicit cancel must not resurrect them).
        self._clear_persisted_permissions(
            ws.session_id, reason="cancelled", decision="deny")
        # W041: wake a parked rate-limit hook immediately; it checks
        # cancel_event and aborts with zero further provider requests. Mark an
        # honest cancelled outcome (never `done` with an empty error).
        prior_paused = (
            ws.state == "paused_rate_limit"
            or bool(getattr(ws, "_rate_limit_worker_parked", False)))
        was_running = bool(
            ws.state in _ACTIVE_STATES
            or getattr(ws, "workers", None)
            or prior_paused)
        try:
            ws._rate_limit_resume.set()
        except (AttributeError, RuntimeError, ValueError):
            pass
        with self._lock:
            if was_running or prior_paused:
                ws.error = ("cancelled during the rate-limit wait"
                            if prior_paused else "cancelled")
                ws.progress = {"phase": "cancelled", "step": 0,
                               "max_steps": 0}
                ws.state = "cancelled" if ws.background else "idle"
            else:
                ws.state = "idle"
        ws.last_activity = time.time()
        # Explicit cancellation is terminal for restart recovery: forget the
        # durable snapshot so a stopped/restarted daemon never resurrects a
        # cancelled session (a later prompt/attach re-engages persistence).
        ws.persist_snapshot = False
        store = getattr(self, "_durable_sessions", None)
        if store is not None:
            try:
                store.remove_session(ws.session_id)
            except Exception as exc:
                logger.debug("Could not remove cancelled session %s: %s",
                             ws.session_id, exc)
        return 200, {"ok": True, "session_id": ws.session_id,
                     "cancelled": True}

    def _permission(self, ws: WorkspaceSession,
                    body: dict[str, Any]) -> tuple[int, Any]:
        broker = ws.ctx.permission_broker
        request_id = str(body.get("request_id") or body.get("requestId") or "")
        decision = str(body.get("decision") or "")
        if broker is None:
            return 404, {"error": "no permission broker for this session"}
        if not request_id or not decision:
            return 400, {"error": "request_id and decision are required"}
        ok, detail = broker.decide(ws.session_id, request_id, decision)
        ws.last_activity = time.time()
        return (200 if ok else 409), {"ok": bool(ok), "detail": detail}

    def _review(self, ws: WorkspaceSession,
                body: dict[str, Any]) -> tuple[int, Any]:
        queue = ws.ctx.review_queue
        review_id = str(body.get("review_id") or body.get("reviewId") or "")
        action = str(body.get("action") or "")
        if queue is None:
            return 404, {"error": "no review queue for this session"}
        if not review_id or not action:
            return 400, {"error": "review_id and action are required"}
        if queue.get(review_id) is None:
            self._recover_session_reviews(ws)
        files = body.get("files")
        if files is not None and not isinstance(files, list):
            files = None
        hunks = body.get("accepted_hunks") or body.get("acceptedHunks")
        if hunks is not None and not isinstance(hunks, dict):
            hunks = None
        ok, detail = queue.decide(review_id, action, files=files,
                                  accepted_hunks=hunks)
        if ok:
            staged = queue.get(review_id)
            action_norm = str(action or "").strip().lower()
            if action_norm in ("apply", "accept", "approve"):
                # R15-F4: an applied review is a real write boundary; record
                # the review checkpoint so undo/restore works for reviews
                # decided over HTTP as well as through the local page.
                try:
                    from . import checkpoints as checkpoints_mod
                    review_root = ws.ctx.root or ws.project_root
                    if review_root is not None:
                        checkpoints_mod.record_checkpoint(
                            Path(review_root),
                            "review: "
                            + str(getattr(staged, "task", "") or "")[:180],
                            mode="task",
                            enabled=bool(getattr(
                                ws.ctx.cfg, "checkpoints", True)),
                            prefix="review checkpoint",
                            root_task_id=str(
                                ws.budget_root_task_id
                                or ws.session_id or ""),
                            on_error=lambda message: logger.debug(
                                "review checkpoint skipped: %s", message))
                except _DAEMON_BEST_EFFORT_ERRORS as exc:
                    logger.debug("Could not record review checkpoint: %s", exc)
            bus = getattr(ws.ctx, "event_bus", None)
            emit = getattr(bus, "emit", None)
            if callable(emit):
                try:
                    emit("review_decision", review_id=review_id,
                         action=str(action or ""),
                         outcome=str(getattr(staged, "outcome", "") or ""))
                except _DAEMON_BEST_EFFORT_ERRORS as exc:
                    logger.debug("Could not emit review decision: %s", exc)
        ws.last_activity = time.time()
        return (200 if ok else 409), {"ok": bool(ok), "detail": detail}

    def _recover_session_reviews(self, ws: WorkspaceSession) -> list[Any]:
        """Re-attach durable pending reviews with a host writer (best effort)."""
        queue = getattr(ws.ctx, "review_queue", None)
        if queue is None:
            return []
        recover = getattr(queue, "recover_staged_reviews", None)
        if not callable(recover):
            return []
        root = ws.ctx.root or ws.project_root
        if root is None:
            return []

        def _factory(record):
            rid = str(record.get("review_id") or "")
            root_path = Path(root)

            def _writer():
                from . import review as review_mod
                live = queue.get(rid)
                if live is not None:
                    diffs = list(live.diffs)
                else:
                    diffs = review_mod.staged_review_from_record(record).diffs
                return review_mod.write_files(root_path, diffs, None)
            return _writer

        try:
            return list(recover(writer_factory=_factory) or [])
        except _DAEMON_BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not recover durable reviews: %s", exc)
            return []

    @staticmethod
    def _event_replay_after(handler: BaseHTTPRequestHandler,
                            query: dict[str, list[str]]) -> int:
        """Resolve the exclusive replay cursor from query/Last-Event-ID.

        `after` (or the `since` / `last_event_id` aliases) names the cursor
        explicitly; otherwise the standard SSE `Last-Event-ID` header from a
        reconnect is used. A non-numeric or `resync` value fails open to 0 so
        the client at least receives the retained event window instead of an
        empty stream.
        """
        raw_after = ""
        for key in ("after", "since", "last_event_id", "last-event-id"):
            vals = query.get(key) or []
            if vals and str(vals[0] or "").strip():
                raw_after = str(vals[0]).strip()
                break
        if not raw_after:
            headers = getattr(handler, "headers", None)
            try:
                raw_after = str(
                    (headers.get("Last-Event-ID") if headers is not None
                     else "") or "").strip()
            except (AttributeError, TypeError, ValueError):
                raw_after = ""
        if raw_after.lower() == "resync":
            return 0
        try:
            return max(0, int(raw_after)) if raw_after else 0
        except (TypeError, ValueError):
            return 0

    def _stream_events(self, handler: BaseHTTPRequestHandler,
                       query: dict[str, list[str]]) -> None:
        parts = [p for p in urlparse(handler.path).path.split("/") if p]
        ws = self.get_session(parts[2]) if len(parts) == 4 else None
        if ws is None:
            self._json(handler, 404, {"error": "session not found"})
            return
        after = self._event_replay_after(handler, query)
        once = str((query.get("once") or ["0"])[0]).lower() in (
            "1", "true", "yes")
        bus = getattr(ws.ctx, "event_bus", None)
        if bus is None:
            self._json(handler, 404, {"error": "session has no event bus"})
            return
        if once:
            events, resync = bus.replay(after)
            self._json(handler, 200, {
                "session_id": ws.session_id,
                "after": after,
                "resync": bool(resync),
                "events": [e.to_dict() for e in events],
            })
            return
        try:
            timeout = float((query.get("timeout") or ["5"])[0])
        except (TypeError, ValueError):
            timeout = 5.0
        timeout = max(0.0, min(timeout, 30.0))
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True
        deadline = time.monotonic() + timeout
        current = after
        try:
            while True:
                events, resync = bus.replay(current)
                if resync:
                    frame = {"seq": current, "kind": "resync",
                             "session_id": ws.session_id}
                    handler.wfile.write(
                        ("id: resync\nevent: resync\ndata: "
                         + json.dumps(frame) + "\n\n").encode("utf-8"))
                    handler.wfile.flush()
                    current = bus.seq
                    events = []
                if events:
                    for event in events:
                        payload = json.dumps(event.to_dict(), default=str)
                        handler.wfile.write(
                            (f"id: {event.seq}\nevent: {event.kind}\ndata: "
                             f"{payload}\n\n").encode("utf-8"))
                        current = event.seq
                    handler.wfile.flush()
                remaining = deadline - time.monotonic()
                if remaining <= 0 or ws.state == "closed":
                    break
                waiting, resynced = bus.wait(current, timeout=min(0.5, remaining))
                if resynced:
                    frame = {"seq": current, "kind": "resync",
                             "session_id": ws.session_id}
                    handler.wfile.write(
                        ("id: resync\nevent: resync\ndata: "
                         + json.dumps(frame) + "\n\n").encode("utf-8"))
                    handler.wfile.flush()
                    current = bus.seq
                    waiting = []
                if waiting:
                    for event in waiting:
                        payload = json.dumps(event.to_dict(), default=str)
                        handler.wfile.write(
                            (f"id: {event.seq}\nevent: {event.kind}\ndata: "
                             f"{payload}\n\n").encode("utf-8"))
                        current = event.seq
                    handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            pass


# --------------------------------------------------------------------------- #
# client discovery helpers
# --------------------------------------------------------------------------- #

def _discovery_identity_matches(data: dict[str, Any]) -> bool:
    """False when a discovery record names a different instance identity."""
    from . import instance_paths
    try:
        ident = instance_paths.current_identity()
    except Exception:
        return False
    raw = data.get("instance")
    raw_name = ""
    raw_kind = ""
    if isinstance(raw, dict):
        raw_name = str(raw.get("name") or "")
        raw_kind = str(raw.get("kind") or "")
    elif isinstance(raw, str):
        raw_name = raw
    name = raw_name or str(data.get("instance_name") or "")
    kind = raw_kind or str(data.get("instance_kind") or "")
    if not name:
        # Legacy discovery files predate instance identity; only the personal
        # identity may consume them.
        return ident.is_personal
    if name != ident.name:
        return False
    return not kind or kind == ident.kind


def read_daemon_info(state_dir: Path | str | None = None) -> dict[str, Any] | None:
    """The live daemon's discovery record, or None when absent/stale/mismatched."""
    path = _discovery_path(state_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0 or not workspace._pid_alive(pid):
        return None
    try:
        recorded = float(data.get("start_time") or 0.0)
    except (TypeError, ValueError):
        recorded = 0.0
    if recorded > 0.0:
        current = workspace._process_start_time(pid)
        if current > 0.0 and abs(current - recorded) > 2.0:
            return None
    if not _discovery_identity_matches(data):
        return None
    return data


def _requester(url: str, token: str, method: str, path: str,
               body: dict[str, Any] | None, timeout: float) -> tuple[int, dict]:
    parsed = urlparse(str(url or ""))
    if (parsed.hostname or "").lower() not in _LOOPBACK_SET:
        return 0, {"error": "daemon discovery URL is not loopback"}
    data = None
    headers = {"X-Pedacito-Token": str(token),
               "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url.rstrip("/") + path, data=data,
                                     headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        status = int(exc.code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}
    if not raw:
        return status, {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return status, {"error": "response was not JSON"}
    return status, payload if isinstance(payload, dict) else {"result": payload}


def daemon_request(method: str, path: str, body: dict[str, Any] | None = None,
                   *, state_dir: Path | str | None = None,
                   timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
    """Call the running daemon; returns ``(status, payload)`` (0 on no daemon)."""
    info = read_daemon_info(state_dir)
    if info is None:
        return 0, {"error": "daemon not running"}
    return _requester(str(info.get("url") or ""),
                      str(info.get("token") or ""),
                      method.upper(), path, body, timeout)


def resolve_session(session_id: str = "", root: Path | str | None = None,
                    *, state_dir: Path | str | None = None,
                    client_id: str = "", timeout: float = 3.0
                    ) -> tuple[int, dict[str, Any]]:
    """Resolve an authenticated daemon session by id or workspace match."""
    body: dict[str, Any] = {}
    if session_id:
        body["session_id"] = str(session_id)
    if root is not None:
        body["root"] = str(root)
    if client_id:
        body["client_id"] = str(client_id)
    if not body.get("session_id") and "root" not in body:
        body["root"] = str(Path.cwd())
    return daemon_request("POST", "/v1/sessions/resolve", body,
                          state_dir=state_dir, timeout=timeout)


resolve = resolve_session


def daemon_status(state_dir: Path | str | None = None) -> dict[str, Any]:
    """A JSON-safe status record that is always safe to call offline."""
    info = read_daemon_info(state_dir)
    if info is None:
        return {"running": False, "protocol_version": DAEMON_PROTOCOL_VERSION}
    status, health = daemon_request("GET", "/v1/health",
                                    state_dir=state_dir, timeout=2.0)
    if status != 200:
        return {"running": False, "protocol_version": DAEMON_PROTOCOL_VERSION,
                "reason": health.get("error") or f"health returned {status}",
                "info": info}
    return {"running": True, "protocol_version": DAEMON_PROTOCOL_VERSION,
            "info": info, "health": health}


def _task_result_failure(tr: Any, *, apply_: bool, review: bool) -> str:
    """Return a concise failure reason when `tr` did not finish cleanly.

    Mirrors the CLI's BUG-212 verdict rules so daemon sessions never report a
    failed apply, refused/rolled-back write, budget stop, or backend error as
    a clean completion. Review rejections, dry runs, read-only Q&A, and honest
    "No changes:" replies return `""`.
    """
    if tr is None:
        return ""
    results = list(getattr(tr, "results", None) or ())
    reply = str(getattr(tr, "reply", "") or "")
    terminal_error = str(getattr(tr, "terminal_error", "") or "").strip()
    if getattr(tr, "ok", None) is False:
        if terminal_error:
            return terminal_error
        for r in results:
            if not getattr(r, "ok", False):
                msg = str(getattr(r, "message", "") or "").strip()
                rel = str(getattr(r, "file", "") or "").strip()
                if msg:
                    return f"edit failed ({rel}): {msg}" if rel else msg
        return "task did not complete cleanly"
    if getattr(tr, "budget_hit", False):
        reason = str(getattr(tr, "budget_reason", "") or "task budget").strip()
        return f"stopped: {reason} (task budget exhausted)"
    if terminal_error:
        return terminal_error
    landed = bool(getattr(tr, "applied", False)
                  or getattr(tr, "settled", False))
    if apply_ and not review and not landed:
        failed = [r for r in results if not getattr(r, "ok", False)]
        if failed:
            detail = str(getattr(failed[0], "message", "") or "").strip()
            base = (f"NOTHING APPLIED: {len(failed)}/{len(results)} edit "
                    "target(s) failed; zero files were changed")
            return f"{base} ({detail[:200]})" if detail else base
        is_noop = bool(getattr(tr, "no_change_needed", False))
        if not is_noop:
            try:
                from . import loop as loop_mod
                is_noop = bool(loop_mod._is_noop(reply))
            except Exception:
                is_noop = False
        if not is_noop and getattr(tr, "unaccepted", None):
            return ("NOTHING APPLIED: no task clause was addressed by an "
                    "edit")
    return ""


def run_task_in_session(ctx, task: str, apply_: bool = True,
                        pinned: list[str] | None = None,
                        review: bool = False,
                        execution_mode: str = "",
                        loop: str = "") -> dict:
    """The daemon's default worker runner: run `task` in the session's context.

    Builds the LLM client and agent from the session's (warm, shared) index and
    runs the standard task ladder. An explicit per-request ``execution_mode``
    (or its ``loop`` alias) overrides the session config for this task only
    and is restored afterwards. Returns a JSON-safe result the worker turns
    into `reply` / `changed_files` / `tokens` / `cost_usd`. Every exception
    propagates to the worker, which records it as `failed`.
    """
    from . import loop as loop_mod
    from . import index as index_mod
    from .agent import Agent
    from .llm import LLMClient

    mode, mode_error = resolve_execution_mode_override(
        execution_mode=execution_mode, loop=loop)
    if mode_error:
        raise ValueError(mode_error)
    root = ctx.root
    cfg = ctx.cfg
    saved_execution_mode = getattr(cfg, "execution_mode", _DAEMON_MISSING)
    _cfg_sources = getattr(cfg, "sources", None)
    saved_execution_source = (
        _cfg_sources.get("execution_mode", _DAEMON_MISSING)
        if isinstance(_cfg_sources, dict) else _DAEMON_MISSING)
    if mode:
        try:
            cfg.execution_mode = mode
            if not isinstance(getattr(cfg, "sources", None), dict):
                cfg.sources = {}
            cfg.sources["execution_mode"] = "daemon runner"
        except (AttributeError, TypeError, ValueError):
            pass
    idx = ctx.idx
    if idx is None:
        try:
            idx = index_mod.Index.load(root)
        except _DAEMON_BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not load index for daemon session: %s", exc)
            idx = None
        if idx is None:
            idx = index_mod.Index(root, [])
    client = LLMClient(cfg)
    # Route per-call usage into the session's event bus so `agents list` shows
    # live tokens/cost while the run executes (BUG-008 / UX #3).
    try:
        from . import events as events_mod
        events_mod.attach(client, events_mod.get(root, cfg))
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.debug("Could not attach daemon event stream: %s", exc)
        pass
    agent = Agent(idx, client, cfg)
    decision = None
    try:
        tr = loop_mod.run_task(root, cfg, client, agent, idx, str(task),
                               apply=bool(apply_), review=bool(review),
                               pinned=[str(p) for p in (pinned or [])
                                       if str(p)])
        decision = getattr(cfg, "_last_loop_decision", None)
        if decision is None:
            try:
                from . import config as config_mod
                decision = config_mod.select_execution_loop(
                    cfg, task=str(task))
            except Exception:
                decision = None
    finally:
        if mode:
            try:
                if saved_execution_mode is _DAEMON_MISSING:
                    cfg.__dict__.pop("execution_mode", None)
                else:
                    cfg.execution_mode = saved_execution_mode
                _cur_sources = getattr(cfg, "sources", None)
                if isinstance(_cur_sources, dict):
                    if saved_execution_source is _DAEMON_MISSING:
                        _cur_sources.pop("execution_mode", None)
                    else:
                        _cur_sources["execution_mode"] = (
                            saved_execution_source)
            except (AttributeError, TypeError, ValueError):
                pass
    results_list = list(getattr(tr, "results", None) or ())
    if hasattr(tr, "settled") or hasattr(tr, "applied"):
        landed = bool(getattr(tr, "applied", False)
                      or getattr(tr, "settled", False))
    else:
        landed = bool(apply_)
    changed: list[str] = []
    diffs: list[str] = []
    for r in results_list:
        if not getattr(r, "ok", False):
            continue
        text = str(getattr(r, "diff", "") or "")
        if text:
            diffs.append(text)
    if landed:
        changed = [str(f) for f in (getattr(tr, "changed", []) or [])
                   if str(f).strip()]
        if not changed:
            for r in results_list:
                if not getattr(r, "ok", False):
                    continue
                if str(getattr(r, "message", "") or "").startswith("not written"):
                    continue
                if getattr(r, "deleted", False):
                    continue
                rel = str(getattr(r, "file", "") or "")
                if rel and rel not in changed:
                    changed.append(rel)
    failure = _task_result_failure(
        tr, apply_=bool(apply_), review=bool(review))
    stats = getattr(tr, "stats", {}) or {}
    try:
        prompt = int(stats.get("prompt_tokens")
                     or stats.get("input_tokens") or 0)
    except (TypeError, ValueError):
        prompt = 0
    try:
        completion = int(stats.get("completion_tokens")
                         or stats.get("output_tokens") or 0)
    except (TypeError, ValueError):
        completion = 0
    out = {
        "ok": not bool(failure),
        "error": failure,
        "applied": bool(getattr(tr, "applied", False)),
        "settled": bool(landed),
        "reply": str(getattr(tr, "reply", "") or ""),
        "checkpoint_id": str(getattr(tr, "checkpoint_id", "") or ""),
        "changed_files": changed,
        "diff": "\n".join(diffs),
        "tokens": {"prompt": prompt, "completion": completion,
                   "total": prompt + completion},
        "cost_usd": float(stats.get("cost") or 0.0),
    }
    if mode:
        out["requested_execution_mode"] = mode
    out.update(_loop_fields_from_decision(decision))
    return out


__all__ = [
    "DAEMON_PROTOCOL_VERSION",
    "DAEMON_SESSION_STATES",
    "MAX_QUEUED_PROMPTS",
    "QueuedPrompt",
    "DaemonServer",
    "SessionResolveError",
    "WorkspaceSession",
    "daemon_request",
    "daemon_status",
    "read_daemon_info",
    "resolve_execution_mode_override",
    "resolve_prompt_mode",
    "resolve_session",
    "run_task_in_session",
]
