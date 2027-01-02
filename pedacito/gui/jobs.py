"""Background jobs for the GUI: open a project, index, check the model, and the
four ways of working (task, explain, auto, new).

Each job runs the same code the command line does (`loop.run_task`,
`plan.run_planned`, `cli._cmd_auto`, `scaffold.run_new`), so the GUI gets
planning, preflight checks, escalation, and post-edit tests for free. What the
GUI adds is plumbing: streamed tokens and lookup steps go to the chat, text
printed to the terminal goes to the terminal pane, the model's questions are
answered in the chat, and reviews are signed off in the page.
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
import math
import re
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from .. import cli as cli_mod
from .. import events as events_mod
from .. import explain as explain_mod
from .. import fileio, gitinfo
from .. import index as index_mod
from .. import loop, scaffold, steering, workspace
from .. import plan as plan_mod
from .. import security as security_mod
from .. import session_ctx
from .. import update as update_mod
from ..agent import Agent
from ..config import ConfigError
from ..llm import (BudgetExceeded, CancelledError, LLMClient, LLMError,
                   SecretConfirmationRequired)
from ..llm.errors import RateLimitPausedError
from .core import (PROJECT_OPEN_LABELS, REGISTRY, RUN_KINDS, STATE, Job,
                   apply_thinking_override, args_for, job_is_internal_boot,
                   remember_recent, saved_thread_profile,
                   thinking_status_fields)

logger = logging.getLogger(__name__)
_GUI_JOB_ERRORS = (
    OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
    ImportError,
)

def _adopt_client_cfg(client, cfg) -> None:
    """Attach ``cfg`` to a client safely (WP-9701).

    Real LLMClient instances expose ``adopt_config`` which invalidates/rebinds
    stale URL, headers, API key and wire model under the binding lock. Test
    doubles and scripted clients without that helper keep the plain attribute
    assignment so existing callers stay backward-compatible.
    """
    helper = getattr(client, "adopt_config", None)
    if callable(helper):
        helper(cfg)
    else:
        client.cfg = cfg


MAX_TEXT_CHARS = 60000
_EDIT_BLOCK_RE = re.compile(
    r"^---\s*FILE:.*?^>>>>>>>\s*REPLACE[ \t]*$", re.MULTILINE | re.DOTALL)

# Status shown when Build Index runs on a workspace with 0 indexable files.
# The empty index is valid and the project is marked indexed; the user is told
# how to populate it instead of being left on a dead "no index" banner.
EMPTY_INDEX_MESSAGE = ("Index ready (0 files in workspace — run a Task or Auto "
                       "prompt to create files).")

# WP-9208-B2: strict/advisory cost budget binding + receipt export for GUI runs.
_BUDGET_REFUSAL_MARKERS = (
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


def _daily_cap(cfg) -> float:
    from .. import billing
    return billing.configured_daily_limit_usd(cfg)


def _budget_settings(cfg) -> tuple[bool, float, str]:
    from .. import billing
    daily_cap = _daily_cap(cfg)
    strict = bool(getattr(cfg, "strict_cost_budget", False) or daily_cap > 0.0)
    try:
        cap = max(0.0, float(getattr(cfg, "max_cost", 0.0) or 0.0))
    except (TypeError, ValueError):
        cap = 0.0
    if strict:
        mode = billing.BUDGET_MODE_STRICT
    elif cap > 0.0:
        mode = billing.BUDGET_MODE_ADVISORY
    else:
        mode = "uncapped"
    return strict, cap, mode


def _budget_active(cfg) -> bool:
    strict, cap, _mode = _budget_settings(cfg)
    return bool(strict or cap > 0.0)


def _is_budget_refusal_text(text) -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _BUDGET_REFUSAL_MARKERS)


def _coerce_budget_cap(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        cap = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cap) or cap < 0.0:
        return None
    return cap


def _coerce_budget_strict(value) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on", "strict"):
            return True
        if low in ("0", "false", "no", "off", "advisory"):
            return False
    return None


def _apply_budget_options(cfg, opts: dict) -> None:
    """Apply per-request spend limits onto the run's cloned config.

    Request bodies may carry ``max_cost_usd``/``max_cost`` and
    ``strict_cost_budget`` (the same fields the delegation preflight reads).
    A positive cap always propagates (advisory when strict is false, strict
    when the config or request asks for strict). A request can tighten or
    upgrade a configured limit, but never silently clears a configured strict
    mode or positive cap back to uncapped/0.0.
    """
    if cfg is None or not isinstance(opts, dict):
        return
    sources = getattr(cfg, "sources", None)
    if not isinstance(sources, dict):
        try:
            cfg.sources = {}
            sources = cfg.sources
        except Exception:
            sources = None
    raw_cap = opts.get("max_cost_usd")
    if raw_cap is None or (isinstance(raw_cap, str)
                           and not raw_cap.strip()):
        raw_cap = opts.get("max_cost")
    cap = _coerce_budget_cap(raw_cap)
    if cap is not None and cap > 0.0:
        try:
            cfg.max_cost = cap
            if sources is not None:
                sources["max_cost"] = "gui request"
        except Exception:
            pass
    raw_strict = opts.get("strict_cost_budget")
    if raw_strict is None or (isinstance(raw_strict, str)
                              and not raw_strict.strip()):
        raw_strict = opts.get("strict_cost")
    strict = _coerce_budget_strict(raw_strict)
    if strict is True:
        try:
            cfg.strict_cost_budget = True
            if sources is not None:
                sources["strict_cost_budget"] = "gui request"
        except Exception:
            pass
    # strict=False never downgrades an already-configured strict cap.


class _JobBudgetScope:
    """Bind a durable ``BillingLedger`` around one GUI run and export its receipt."""

    def __init__(self, job: Job | None, cfg, root=None):
        self.job = job
        self.cfg = cfg
        self.root = Path(root).expanduser() if root is not None else None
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
        self._exported = None
        self.usage_report = None
        self.usage_error = ""
        self.session_id = ""
        self.prior_session: dict | None = None
        self._prior_session: dict | None = None
        self._prior_cap_exhausted = False

    def _consume_prior_session(self) -> None:
        job = self.job
        state = getattr(job, "_state", None) if job is not None else None
        if state is None:
            try:
                from .core import STATE as _STATE
                state = _STATE
            except Exception:
                state = None
        prior = getattr(state, "resume_prior_session", None) \
            if state is not None else None
        if not isinstance(prior, dict) or not prior:
            prior = getattr(job, "_prior_session", None) \
                if job is not None else None
        if not isinstance(prior, dict) or not prior:
            return
        self.prior_session = prior
        self._prior_session = prior
        if job is not None:
            try:
                job._prior_session = prior
            except Exception:
                pass
        prior_cost = max(0.0, float(prior.get("cost_usd") or 0.0))
        if self.max_cost > 0.0 and prior_cost > 0.0:
            remaining_cap = round(max(0.0, self.max_cost - prior_cost), 9)
            if remaining_cap <= 0.0:
                self._prior_cap_exhausted = True
                self.max_cost = 0.0
            else:
                self.max_cost = remaining_cap
        if job is not None:
            try:
                job._prior_cap_exhausted = self._prior_cap_exhausted
            except Exception:
                pass
        if state is not None:
            try:
                state.resume_prior_session = None
            except Exception:
                pass

    def __enter__(self):
        from .. import billing
        self.billing = billing
        self.strict, self.max_cost, self.mode = _budget_settings(self.cfg)
        self._consume_prior_session()
        # ``active`` describes enforcement, not capture.  Uncapped GUI runs
        # also need a durable ledger so their later evidence report is real.
        self.active = bool(self.strict or self.max_cost > 0.0)
        try:
            from .. import instance_paths
            self.ledger = billing.create_task_ledger(
                None,
                strict=self.strict,
                max_cost_usd=self.max_cost,
                daily_limit_usd=_daily_cap(self.cfg),
                workspace_root=self.root,
                budget_dir=(instance_paths.user_state_dir() / "billing"
                            if self.root is None else None),
            )
        except OSError:
            if self.strict:
                raise
            self.ledger = None
        if self.ledger is not None:
            self._ctx = billing.use_ledger(self.ledger, self.cfg)
            self._ctx.__enter__()
            self.root_task_id = str(
                getattr(self.ledger, "root_task_id", "") or "")
            self.session_id = self._usage_session_id()
            session_ctx.bind_usage_ledger(
                self.cfg, self.ledger,
                root_task_id=self.root_task_id,
                session_id=self.session_id,
                parent_task_id=str(getattr(self.cfg, "_parent_task_id", "") or ""),
                campaign_id=str(getattr(self.cfg, "_campaign_id", "") or ""),
                actor="gui", role="coordinator", site="gui")
            if self.root is not None and self.root_task_id:
                from .. import instance_paths
                self.receipt_path = (
                    instance_paths.project_state_dir(self.root) / "receipts"
                    / f"{self.root_task_id}.json")
            self.preflight_error = self._preflight_strict_unknown_pricing()
            self.refresh_usage_report()
        if self.job is not None:
            try:
                self.job._budget_scope = self
                self.job.budget_mode = self.mode
                self.job.budget_cap_usd = float(self.max_cost)
                self.job.receipt_path = (
                    str(self.receipt_path) if self.receipt_path else "")
                self.job.budget_root_task_id = self.root_task_id
            except (AttributeError, TypeError, ValueError):
                pass
        return self

    def _usage_session_id(self) -> str:
        """Durable GUI thread identity, falling back to the tab identity."""
        stored = str(getattr(self.cfg, "_usage_session_id", "")
                     or getattr(self.cfg, "_session_id", "") or "")
        if stored:
            return stored
        state = getattr(self.job, "_state", None) if self.job is not None else None
        if state is not None:
            try:
                with state.lock:
                    rec = state.threads.get(state.thread_id) or {}
                    return str(rec.get("session_store_id") or state.session_id or "")
            except (AttributeError, TypeError, RuntimeError):
                pass
        sess = session_ctx.current_session()
        return str(getattr(sess, "session_id", "") or "")

    def refresh_usage_report(self) -> dict | None:
        """Refresh the cached shared projection outside state-poll paths."""
        if self.ledger is None:
            return None
        from .. import usage_reporting as ur
        from .core import usage_summary_projection
        # Tree scope keeps own/inclusive attempt rows aligned with the
        # ledger-backed summary; session-only drilldown is an explicit route.
        query = ur.UsageQuery(root_task_id=self.root_task_id, scope="tree")
        try:
            report = ur.project_usage(self.ledger, query)
            self.usage_report = report
            self.usage_error = ""
        except Exception as exc:  # noqa: BLE001 - visible uncertainty, never zero
            self.usage_report = None
            self.usage_error = f"{type(exc).__name__}: {exc}"
            report = None
        projected = usage_summary_projection(report)
        try:
            self.cfg._wp9619_usage_report = projected
        except Exception:
            pass
        if self.job is not None:
            try:
                self.job._usage_report = projected
                self.job._usage_report_error = self.usage_error
                self.job._usage_session_id = self.session_id
                self.job._usage_root = str(self.root) if self.root else ""
                self.job._usage_root_task_id = self.root_task_id
                client = getattr(self.job, "client", None)
                if client is not None:
                    client._wp9619_usage_report = projected
                state = getattr(self.job, "_state", None)
                # A detached older worker must never overwrite a newer tab's
                # cache.  Job-local evidence remains available to its own card.
                if state is not None and _owns_state(state, self.job):
                    with state.lock:
                        state._usage_report = projected
                        state._usage_report_error = self.usage_error
                        state._usage_report_session_id = self.session_id
                        state._usage_report_root = str(self.root) if self.root else ""
                        state._usage_report_root_task_id = self.root_task_id
            except (AttributeError, TypeError, RuntimeError):
                pass
        return report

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
        # Scopes built via ``object.__new__`` (test doubles) skip
        # ``__init__``: degrade to "no exhausted prior cap", never crash.
        if getattr(self, "_prior_cap_exhausted", False):
            from ..llm import BudgetExceeded
            self._refused = True
            raise BudgetExceeded(
                "Session budget exhausted: the prior run already spent "
                "the configured strict cap. Raise the budget or start a "
                "new session before resuming.")
        if self.preflight_error:
            from ..llm import BudgetExceeded
            self._refused = True
            raise BudgetExceeded(self.preflight_error)

    def is_refusal(self, text=None) -> bool:
        if self._refused:
            return True
        return text is not None and _is_budget_refusal_text(text)

    def refusal_banner(self, detail: str) -> str:
        from .. import i18n
        lang = str(getattr(self.cfg, "language", "") or "") or None
        key = ("cli.budget.refusal.strict" if self.mode == "strict"
               else "cli.budget.refusal.advisory")
        return i18n.t(key, lang=lang, message=str(detail or ""))

    def export(self) -> dict:
        if self.ledger is None:
            return {}
        try:
            receipt = self.billing.export_receipt(
                self.ledger, output_path=self.receipt_path)
            self._exported = receipt
            return receipt
        except Exception as exc:
            logger.debug("Could not export GUI cost receipt: %s", exc)
            return {}

    def _receipt(self) -> dict:
        if self.ledger is None:
            return {}
        try:
            return self.billing.export_receipt(self.ledger) or {}
        except Exception:
            return {}

    def _refused_entries(self) -> list[dict]:
        try:
            receipt = self._receipt()
        except Exception:
            return []
        return [e for e in (receipt.get("entries") or [])
                if isinstance(e, dict) and e.get("status") == "refused"]

    def refused_attempts(self) -> int:
        try:
            return int((self._receipt().get("totals") or {}).get(
                "refused_attempts") or 0)
        except (TypeError, ValueError):
            return 0

    def own_refused_attempts(self) -> int:
        """Refused attempts attributed to this (parent/coordinator) run only.

        A child subagent's refused attempt is surfaced on the child's task
        result; it must never retag the parent run's final stop reason/error.
        """
        entries = self._refused_entries()
        if not entries:
            return 0
        own = [e for e in entries
               if not str(e.get("child_id") or "").strip()]
        return len(own)

    def refusal_detail(self, result=None) -> str:
        if getattr(self, "_prior_cap_exhausted", False):
            return (
                "Session budget exhausted: the prior run already spent "
                "the configured strict cap. Raise the budget or start a "
                "new session before resuming.")
        texts: list[str] = []
        if isinstance(result, str):
            texts.append(result)
        elif result is not None:
            for attr in ("reply", "error", "budget_reason", "summary"):
                value = getattr(result, attr, None)
                if value:
                    texts.append(str(value))
        for text in texts:
            if not _is_budget_refusal_text(text):
                continue
            for segment in text.split("\n\n"):
                seg = segment.strip().strip("[]").strip()
                if seg and _is_budget_refusal_text(seg):
                    return seg[:800]
            return text.strip()[:800]
        if self.preflight_error:
            return self.preflight_error
        refused = [e for e in self._refused_entries()
                   if not str(e.get("child_id") or "").strip()]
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
        text_refused = False
        texts: list[str] = []
        if isinstance(result, str):
            texts.append(result)
        elif result is not None:
            for attr in ("reply", "error", "budget_reason", "summary"):
                value = getattr(result, attr, None)
                if value:
                    texts.append(str(value))
        if any(_is_budget_refusal_text(t) for t in texts):
            text_refused = True
        if text_refused or self.own_refused_attempts() > 0:
            self._refused = True
            return self.refusal_detail(result)
        return ""

    def __exit__(self, exc_type, exc, tb):
        if self._closed:
            return False
        self._closed = True
        try:
            self.export()
            self.refresh_usage_report()
        finally:
            if self._ctx is not None:
                try:
                    self._ctx.__exit__(None, None, None)
                except Exception:
                    pass
                self._ctx = None
            if self.job is not None:
                try:
                    self.job.receipt_path = (
                        str(self.receipt_path) if self.receipt_path else "")
                except (AttributeError, TypeError, ValueError):
                    pass
        return False


def _job_budget_meta(job: Job | None) -> dict:
    if job is None:
        return {}
    mode = str(getattr(job, "budget_mode", "") or "")
    cap = getattr(job, "budget_cap_usd", 0.0)
    receipt = str(getattr(job, "receipt_path", "") or "")
    if not mode or mode == "uncapped":
        return {}
    out: dict = {
        "budget_mode": mode,
        "budget_cap_usd": float(cap or 0.0),
    }
    if receipt:
        out["receipt_path"] = receipt
    return out


_PARKED_RATE_LIMITS: dict[str, dict] = {}
_PARKED_RATE_LIMITS_LOCK = threading.RLock()


def _clear_state_run_grants(state) -> None:
    """W074: clear run-scoped grants at run end and pause/resume boundaries."""
    if state is None:
        return
    clear_grants = getattr(state, "clear_run_grants", None)
    if callable(clear_grants):
        try:
            clear_grants()
        except Exception:
            pass
    else:
        with state.lock:
            run_allow = getattr(state, "run_allow", None)
            if isinstance(run_allow, set):
                run_allow.clear()


def _rate_limit_provider(state) -> str:
    """The provider named by the active rate-limit metadata, or ''."""
    try:
        rl = getattr(state, "rate_limit", None)
    except Exception:
        rl = None
    if isinstance(rl, dict):
        return str(rl.get("provider") or "")
    return ""


def _publish_rate_limit_resume(state, provider: str = "") -> None:
    """Tell the page the backend rate-limit state cleared (card removal)."""
    if state is None:
        return
    bus = getattr(state, "bus", None)
    if bus is None:
        return
    try:
        bus.publish("rate_limit_resume", provider=str(provider or ""))
    except (OSError, ValueError, RuntimeError, AttributeError):
        pass


def _clear_state_rate_limit(state, provider: str = "") -> bool:
    """Clear ``state.rate_limit`` and notify the page only when it was set."""
    if state is None:
        return False
    try:
        had = getattr(state, "rate_limit", None) is not None
    except Exception:
        had = False
    clear = getattr(state, "clear_rate_limit", None)
    if callable(clear):
        try:
            clear()
        except Exception:
            pass
    if had:
        _publish_rate_limit_resume(state, provider)
    return had


def _forget_job_cooldown(job) -> None:
    """Release the stopped job's own shared-cooldown registration (R7V2-NEW-03).

    Keyed by the job's exact ticket so unrelated credential slots (or a
    sibling request still cooling on the same slot) stay intact."""
    if job is None:
        return
    client = getattr(job, "client", None)
    key = getattr(client, "_active_cooldown_key", None)
    ticket = getattr(client, "_active_cooldown_ticket", None)
    if not key or ticket is None:
        return
    try:
        from ..llm import cooldowns as _cooldowns
        _cooldowns.forget(key[0], key[1], ticket)
    except Exception:
        pass


def _rate_limit_auto_enabled(target_state, job, fallback_cfg=None) -> bool:
    """The user's live auto-resume preference (not the GUI-forced client flag)."""
    if target_state is not None:
        try:
            with target_state.lock:
                cfg = getattr(target_state, "cfg", None)
                if cfg is not None:
                    return bool(getattr(cfg, "auto_resume_rate_limits", False))
        except Exception:
            pass
    if job is not None and hasattr(job, "_rate_limit_user_auto"):
        try:
            return bool(job._rate_limit_user_auto)
        except Exception:
            pass
    return bool(getattr(fallback_cfg, "auto_resume_rate_limits", False))


def cancel_parked_rate_limit(session_id: str) -> None:
    """Drop a parked prompt and clear its visible rate-limit countdown.

    W041: the cooldown is NEVER replayed by re-running ``fn(job)``. This hook
    forgets any legacy parked record and clears the active countdown metadata
    so the card disappears once the call is cancelled/closed."""
    with _PARKED_RATE_LIMITS_LOCK:
        record = _PARKED_RATE_LIMITS.pop(str(session_id), None)
    if record and record.get("timer") is not None:
        record["timer"].cancel()
    state = record.get("state") if record else None
    if state is None:
        try:
            state = REGISTRY.get(session_id, create=False)
        except Exception:
            state = None
    if state is not None:
        _clear_state_run_grants(state)
        _clear_state_rate_limit(state)


def set_auto_resume_rate_limits(target_state, enabled: bool) -> None:
    """Update the active GUI auto-resume preference and wake a parked job.

    W041: ``ctx.cfg.auto_resume_rate_limits`` keeps the configured user
    preference, while the per-job pause hook parks the pending LLM call and
    resumes it in place at the reset time (or immediately if the cooldown has
    already elapsed). Toggling this on wakes the waiter; no top-level replay."""
    with target_state.lock:
        cfg = target_state.cfg
        if cfg is not None:
            cfg.auto_resume_rate_limits = bool(enabled)
        rl = target_state.rate_limit
        job = target_state.job
        if job is not None:
            try:
                job._rate_limit_user_auto = bool(enabled)
            except Exception:
                pass
        wake = getattr(job, "_rate_limit_wake", None) if job is not None else None
    if isinstance(rl, dict):
        rl = dict(rl)
        rl["auto_resume"] = bool(enabled)
        setter = getattr(target_state, "set_rate_limit", None)
        if callable(setter):
            try:
                setter(rl)
            except Exception:
                pass
    if enabled and wake is not None:
        try:
            wake.set()
        except (RuntimeError, ValueError, AttributeError):
            pass


def _make_rate_limit_pause_hook(target_state, job, cfg):
    """In-place GUI rate-limit pause/resume hook (W041, daemon parity).

    The hook parks the pending LLM call (not the top-level job) on a
    cooperative event/timer, mirrors the countdown into ``state.rate_limit`` so
    the RateLimitCard stays honest across a reload, and resumes the same call
    once the cooldown has elapsed and auto-resume is enabled. Stop/cancel sets
    ``job.cancel_event`` and wakes the event; the hook returns False and the
    client raises a cancelled error without retrying."""
    def hook(provider: str, cred_id: str, reset_at: float,
             retry_after_s: float, hard_quota: bool) -> bool:
        provider = str(provider or "")
        try:
            reset_at = float(reset_at or 0.0)
        except (TypeError, ValueError):
            reset_at = 0.0
        if reset_at <= 0.0:
            reset_at = time.time() + max(0.0, float(retry_after_s or 0.0))
        wake = getattr(job, "_rate_limit_wake", None)
        if wake is None:
            wake = threading.Event()
            try:
                job._rate_limit_wake = wake
            except Exception:
                pass
        wake.clear()
        _clear_state_run_grants(target_state)
        auto_now = _rate_limit_auto_enabled(target_state, job, cfg)
        fields = {
            "provider": provider,
            "retry_after_s": float(retry_after_s or 0.0),
            "reset_at": reset_at,
            "auto_resume": auto_now,
            "credential_id": str(cred_id or ""),
            "hard_quota": bool(hard_quota),
            "job_id": job.id,
        }
        setter = getattr(target_state, "set_rate_limit", None)
        if callable(setter):
            try:
                setter(fields)
            except (OSError, ValueError, RuntimeError, AttributeError):
                pass
        reset_label = time.strftime("%H:%M:%S", time.localtime(reset_at))
        if _owns_state(target_state, job):
            try:
                target_state.add_message(
                    "system",
                    f"Rate limited by {provider or 'provider'}; waiting until "
                    f"{reset_label} for the provider cooldown to expire."
                    + ("" if auto_now else
                       " Auto-resume is off; enable it to continue "
                       "automatically or press Stop."),
                    kind="rate_limit_pause")
            except (OSError, ValueError, RuntimeError, AttributeError):
                pass
            try:
                target_state.bus.publish("rate_limit_pause", **fields)
            except (OSError, ValueError, RuntimeError, AttributeError):
                pass
        while True:
            if job.cancelled or job.cancel_event.is_set():
                _clear_state_rate_limit(target_state, provider)
                return False
            with target_state.lock:
                rl = target_state.rate_limit
                live_reset = reset_at
                if isinstance(rl, dict):
                    try:
                        candidate = float(rl.get("reset_at") or 0.0)
                    except (TypeError, ValueError):
                        candidate = 0.0
                    if candidate > 0.0:
                        live_reset = candidate
                auto_now = _rate_limit_auto_enabled(
                    target_state, job, cfg)
            if auto_now and time.time() >= live_reset:
                _clear_state_run_grants(target_state)
                reval = getattr(target_state, "revalidate_policy_grants", None)
                if callable(reval):
                    try:
                        reval()
                    except Exception:
                        pass
                _clear_state_rate_limit(target_state, provider)
                return True
            wake.clear()
            if auto_now and live_reset > 0.0:
                timeout = min(0.25, max(0.01, live_reset - time.time()))
            else:
                timeout = 0.25
            wake.wait(timeout)
    return hook


def _uninterruptible(fn, *args, **kwargs):
    """Run a cleanup step to completion (Stop is cooperative, never injected)."""
    while True:
        try:
            return fn(*args, **kwargs)
        except KeyboardInterrupt:
            continue


def _owns_state(target_state, job: Job | None) -> bool:
    """True while `job` still owns the single job slot on `target_state`.

    A force-detached worker (job A) that finishes late must never release a
    lock, restore shared client/agent/cfg state, fold telemetry, append a
    phantom message or flush a thread that a newer job (B) owns. Every
    late-callback side effect in the worker is gated on this identity check.
    """
    if target_state is None or job is None:
        return False
    with target_state.lock:
        return getattr(target_state, "job", None) is job


# --- WP-9621 owner-only, zero-inference cutover projection -------------------
_CUTOVER_CACHE_TTL_S = 5.0
_CUTOVER_SID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")


def _cutover_no_chain() -> dict:
    from .. import session_cutover as sc
    return {
        "schema": sc.STATUS_SCHEMA, "policy": None, "policy_revision": 0,
        "stage": 0, "stage_revision": 0, "policy_enabled": False,
        "no_chain_enabled": True, "active_route": "",
        "active_route_fingerprint": "", "source_revision": 0,
        "ledger_revision": 0, "last_decision": None, "pending_pause": None,
        "next_trigger": None, "remaining_rules": [], "history_count": 0,
        "read_only": False, "inference_calls": 0, "counters": {},
        "independent_caps": {},
    }


def _cutover_authority(state, cfg, params: dict | None = None) -> dict:
    from .. import instance_paths, rpc
    try:
        ident = str(instance_paths.current_identity().name or "")
    except Exception:
        ident = ""
    supplied = dict(params or {})
    supplied.setdefault("actor", "gui")
    return rpc.cutover_authority(supplied, cfg, ident)


def _cutover_require_authority(authority: dict) -> None:
    """Fail closed even when a previous owner's cached projection exists."""
    from .. import session_cutover as sc
    if authority.get("read_only"):
        raise sc.CutoverAuthorizationError(
            "read_only", "read-only handle cannot inspect cutover state")
    if authority.get("delegated"):
        raise sc.CutoverAuthorizationError(
            "delegated_not_owner", "delegated workers cannot manage cutover policy")
    if authority.get("project_controlled"):
        raise sc.CutoverAuthorizationError(
            "project_controlled_not_owner",
            "project-controlled mutations cannot manage cutover policy")
    if (not authority.get("owner")
            or str(authority.get("actor") or "") == "delegated"):
        raise sc.CutoverAuthorizationError(
            "owner_required", "cutover operation is owner-only")


def _cutover_scope(state, sid: str, params: dict | None = None):
    """Return root/cfg/authority for the active owner session only."""
    from .. import session_cutover as sc
    sid = str(sid or "").strip()
    if not _CUTOVER_SID_RE.fullmatch(sid) or ".." in sid:
        raise sc.CutoverValidationError("invalid session id", reasons=["invalid_session"])
    with state.lock:
        root = state.root
        cfg = state.cfg
        active = state.threads.get(state.thread_id) or {}
        active_sid = str(active.get("session_store_id") or state.session_id or "")
    if root is None:
        raise sc.CutoverValidationError("open a project first", reasons=["root_required"])
    if not active_sid or sid != active_sid:
        raise sc.CutoverAuthorizationError(
            "owner_required", "cutover is limited to the active owner session",
            reasons=["session_not_owner"], details={"session_id": sid})
    if cfg is None:
        cfg = state.global_config()
    authority = _cutover_authority(state, cfg, params)
    _cutover_require_authority(authority)
    durable_sid = "" if sid in ("gui-default", "tui-current") else sid
    return root, cfg, authority, durable_sid


def _cutover_open_ledger(root, cfg, durable_sid: str, *, mutate: bool,
                         create: bool = False, actor: str = "gui"):
    """Open a validated session ref/lineage match, never a sibling ledger."""
    from .. import billing, instance_paths, session_ctx, session_store
    root = Path(root)
    if not durable_sid:
        from .. import rpc
        return rpc._cutover_open_ledger(root, mutate=mutate, create=create)
    billing_dir = (instance_paths.project_state_dir(root) / "billing").resolve()

    def open_path(path: Path):
        from .. import session_cutover as sc
        real = path.resolve()
        if (not real.is_relative_to(billing_dir) or real.suffix != ".json"
                or not real.is_file()):
            raise sc.CutoverAuthorizationError(
                "owner_required", "cutover ledger reference is not authorized",
                reasons=["ledger_ref_unauthorized"])
        return (billing.BillingLedger(real) if mutate
                else session_ctx.read_only_ledger(real))

    try:
        with session_store.SessionStore(root, read_only=True) as store:
            ref = store.load_cutover_ref(durable_sid)
    except Exception:
        ref = None
    if isinstance(ref, dict) and ref.get("ledger_path"):
        return open_path(Path(str(ref["ledger_path"])))
    candidates: list[tuple[int, Path]] = []
    if billing_dir.is_dir():
        for path in billing_dir.glob("*.json"):
            try:
                real = path.resolve()
                if not real.is_relative_to(billing_dir) or not real.is_file():
                    continue
                data = json.loads(real.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                identities = {
                    str(data.get("session_id") or ""),
                    str(data.get("root_task_id") or ""),
                }
                for entry in data.get("entries") or []:
                    if not isinstance(entry, dict):
                        continue
                    identities.update(str(entry.get(key) or "") for key in (
                        "session_id", "child_id", "root_task_id"))
                if durable_sid in identities:
                    candidates.append((real.stat().st_mtime_ns, real))
            except (OSError, ValueError, TypeError):
                continue
    if candidates:
        return open_path(sorted(candidates)[-1][1])
    if not (mutate and create):
        return None
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", durable_sid)[:64] or "session"
    ledger = billing.create_task_ledger("cutover_" + safe, workspace_root=root)
    session_ctx.bind_usage_ledger(
        cfg, ledger, root_task_id=ledger.root_task_id,
        session_id=durable_sid, actor=actor, role="coordinator", site="gui")
    return ledger


def _cutover_remember_ref(root, durable_sid: str, ledger, payload: dict) -> None:
    if ledger is None:
        return
    if not durable_sid:
        from .. import rpc
        rpc._cutover_remember_project_ref(Path(root), ledger, payload)
        return
    from .. import session_store
    with session_store.SessionStore(root) as store:
        store.save_cutover_ref(durable_sid, {
            "ledger_path": str(ledger.ledger_path),
            "root_task_id": str(getattr(ledger, "root_task_id", "") or ""),
            "session_id": durable_sid,
            "policy_revision": payload.get("policy_revision") or 0,
            "source_revision": payload.get("source_revision") or 0,
        })


def _cutover_cache_key(root, sid: str, authority: dict) -> tuple:
    return (str(root), sid, str(authority.get("actor") or ""))


def cutover_status(state, sid: str, params: dict | None = None, *,
                   refresh: bool = False) -> dict:
    """Owner-scoped cached status; no client construction and no inference."""
    from .. import session_cutover as sc
    root, cfg, authority, durable_sid = _cutover_scope(state, sid, params)
    key = _cutover_cache_key(root, sid, authority)
    now = time.monotonic()
    cache = getattr(state, "_cutover_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        state._cutover_cache = cache
    cached = cache.get(key)
    if not refresh and isinstance(cached, tuple) and now - cached[0] < _CUTOVER_CACHE_TTL_S:
        payload = copy.deepcopy(cached[1])
        payload["cached"] = True
        return payload
    ledger = _cutover_open_ledger(root, cfg, durable_sid, mutate=False)
    if ledger is None:
        payload = _cutover_no_chain()
    else:
        payload = sc.get_status(ledger, cfg, authority=authority)
        payload["independent_caps"] = {
            "max_cost_usd": getattr(ledger, "max_cost_usd", None),
            "daily_limit_usd": getattr(ledger, "daily_limit_usd", None),
            "strict_cost_budget": bool(getattr(ledger, "strict", False)),
        }
    payload["session_id"] = sid
    payload["cached"] = False
    cache[key] = (now, copy.deepcopy(payload))
    if len(cache) > 16:
        state._cutover_cache = dict(list(cache.items())[-16:])
    return payload


def _cutover_invalidate(state, root, sid: str) -> None:
    cache = getattr(state, "_cutover_cache", None)
    if isinstance(cache, dict):
        for key in list(cache):
            if isinstance(key, tuple) and len(key) >= 2 and key[:2] == (str(root), sid):
                cache.pop(key, None)


def _cutover_draft_key(root, sid: str) -> tuple:
    return (str(root), sid)


def cutover_action(state, sid: str, params: dict) -> dict:
    """Preview/confirm/cancel/edit/disable/resume using the frozen core API."""
    from .. import session_cutover as sc
    params = dict(params or {})
    action = str(params.get("action") or "status").strip().lower()
    root, cfg, authority, durable_sid = _cutover_scope(state, sid, params)
    if action == "status":
        return {"action": "status", "status": cutover_status(
            state, sid, params, refresh=bool(params.get("refresh")))}
    drafts = getattr(state, "_cutover_drafts", None)
    if not isinstance(drafts, dict):
        drafts = {}
        state._cutover_drafts = drafts
    draft_key = _cutover_draft_key(root, sid)
    if action in ("preview", "save", "edit"):
        policy = params.get("policy")
        if not isinstance(policy, dict):
            raise sc.CutoverValidationError(
                "policy must be a JSON object", reasons=["invalid_policy"])
        preview = sc.preview_policy(cfg, policy, authority=authority)
        status = cutover_status(state, sid, params)
        expected = params.get("expected_revision")
        if expected is None:
            expected = int(status.get("policy_revision") or 0)
        try:
            expected = int(expected)
        except (TypeError, ValueError) as exc:
            raise sc.CutoverValidationError(
                "expected_revision must be an integer",
                reasons=["invalid_expected_revision"]) from exc
        stage = params.get("resulting_stage", params.get("stage"))
        if action == "edit" and (
                params.get("expected_revision") is None or stage is None):
            raise sc.CutoverValidationError(
                "edit requires expected_revision and resulting_stage",
                reasons=["expected_revision_required", "resulting_stage_required"])
        if not preview.get("ok"):
            drafts.pop(draft_key, None)
            return {"action": action, "ok": False, "preview": preview,
                    "status": status, "state_changed": False}
        drafts[draft_key] = {
            "action": action, "policy": copy.deepcopy(policy),
            "expected_revision": expected, "stage": stage,
        }
        return {
            "action": action, "ok": True, "preview": preview, "status": status,
            "draft": {"action": action, "expected_revision": expected,
                      "stage": stage},
            "needs_confirmation": True, "state_changed": False,
            "inference_calls": 0,
        }
    if action == "disable":
        if params.get("expected_revision") is None:
            raise sc.CutoverValidationError(
                "disable requires expected_revision",
                reasons=["expected_revision_required"])
        status = cutover_status(state, sid, params)
        expected = int(params["expected_revision"])
        drafts[draft_key] = {"action": "disable", "expected_revision": expected}
        preview = {
            "schema": sc.PREVIEW_SCHEMA, "ok": True, "errors": [],
            "consequences": {"previously_incurred_spend_preserved": True,
                             "hard_caps_preserved": True},
            "destinations": [], "inference_calls": 0,
        }
        return {"action": "disable", "ok": True, "preview": preview,
                "status": status, "draft": drafts[draft_key],
                "needs_confirmation": True, "state_changed": False}
    if action == "cancel":
        drafts.pop(draft_key, None)
        return {"action": "cancel", "ok": True, "cancelled": True,
                "state_changed": False, "inference_calls": 0}
    if action == "confirm":
        draft = drafts.get(draft_key)
        if not isinstance(draft, dict):
            raise sc.CutoverValidationError(
                "no cutover draft is pending", reasons=["draft_required"])
        kind = str(draft.get("action") or "")
        ledger = _cutover_open_ledger(
            root, cfg, durable_sid, mutate=True,
            create=(kind in ("preview", "save")),
            actor=str(authority.get("actor") or "gui"))
        if ledger is None:
            raise sc.CutoverStaleError(
                "no cutover policy is configured", reasons=["no_chain_enabled"])
        if kind in ("preview", "save", "edit"):
            policy = draft["policy"]
            preview = sc.preview_policy(cfg, policy, authority=authority)
            if not preview.get("ok"):
                drafts.pop(draft_key, None)
                return {"action": "confirm", "ok": False, "preview": preview,
                        "state_changed": False}
            if kind == "edit":
                result = sc.edit_policy(
                    ledger, cfg, policy,
                    expected_revision=int(draft["expected_revision"]),
                    resulting_stage=int(draft["stage"]), authority=authority)
            else:
                result = sc.save_policy(
                    ledger, cfg, policy,
                    expected_revision=int(draft["expected_revision"]),
                    explicit_stage=draft.get("stage"), authority=authority)
        elif kind == "disable":
            result = sc.disable_policy(
                ledger, cfg, expected_revision=int(draft["expected_revision"]),
                authority=authority)
        else:
            raise sc.CutoverValidationError("unknown draft action")
        _cutover_remember_ref(root, durable_sid, ledger, result)
        drafts.pop(draft_key, None)
        _cutover_invalidate(state, root, sid)
        status = cutover_status(state, sid, params, refresh=True)
        return {"action": "confirm", "ok": True, "result": result,
                "status": status, "state_changed": True, "inference_calls": 0}
    if action == "resume":
        status = cutover_status(state, sid, params)
        ledger = _cutover_open_ledger(
            root, cfg, durable_sid, mutate=True, create=False,
            actor=str(authority.get("actor") or "gui"))
        if ledger is None:
            raise sc.CutoverStaleError(
                "no cutover policy is configured", reasons=["no_chain_enabled"])
        result = sc.resume_cutover(
            ledger, cfg,
            expected_revision=params.get(
                "expected_revision", status.get("policy_revision")),
            expected_stage_revision=params.get(
                "expected_stage_revision", status.get("stage_revision")),
            resume_stage=params.get("resume_stage"), authority=authority)
        _cutover_remember_ref(root, durable_sid, ledger, result)
        _cutover_invalidate(state, root, sid)
        fresh = cutover_status(state, sid, params, refresh=True)
        return {"action": "resume", "ok": bool(result.get("ok")),
                "result": result, "status": fresh,
                "state_changed": bool(result.get("resumed")),
                "inference_calls": 0}
    raise sc.CutoverValidationError(
        f"unknown cutover action {action!r}", reasons=["unknown_action"])


def cutover_error_response(exc) -> tuple[int, dict]:
    """Map frozen errors to GUI HTTP semantics without losing pause details."""
    from .. import session_cutover as sc
    payload = exc.to_dict()
    pause = getattr(exc, "pause", None)
    if isinstance(pause, dict) and pause:
        payload["pause"] = dict(pause)
    if isinstance(exc, sc.CutoverAuthorizationError):
        code = 403
    elif isinstance(exc, (sc.CutoverStaleError, sc.CutoverPaused)):
        code = 409
    else:
        code = 400
    payload.update({"ok": False, "detail": exc.message})
    return code, payload


# --- running jobs -------------------------------------------------------------

STALL_NOTE_AFTER_S = 45.0
_STALL_POLL_S = 5.0


def _waiting_on_human(target_state) -> bool:
    """True while a Permission, route-escalation confirmation, Review or
    Question modal is open waiting for human input.

    WP-9704: covers every parked confirmation path in the GUI, including the
    pre-run `read-only Q&A -> edits` mode-escalation permission wait, and
    tolerates both the live `State` and lightweight test doubles.
    """
    if target_state is None:
        return False
    if getattr(target_state, "pending_permission", None) is not None:
        return True
    if getattr(target_state, "_perm_slots", None):
        return True
    for attr in ("pending_confirmation", "pending_route_escalation",
                 "route_escalation", "pending_decision", "permission_wait",
                 "pending_question"):
        val = getattr(target_state, attr, None)
        if isinstance(val, dict):
            if val:
                return True
        elif val:
            return True
    pd = getattr(target_state, "permission_decision", None)
    if isinstance(pd, dict):
        if str(pd.get("decision") or "").strip().lower() in (
                "ask", "pending", "waiting", "write"):
            return True
        if pd.get("pending"):
            return True
    elif pd:
        return True
    if getattr(target_state, "pending_review", None) is not None:
        return True
    # An open QuestionCard parks the worker on `_answers` until the user picks
    # an answer (or it times out). It is human-waiting, not a model stall.
    if getattr(target_state, "question_mid", 0):
        return True
    if getattr(target_state, "_answers", None):
        return True
    rv = getattr(target_state, "review", None)
    if rv is not None and not getattr(rv, "outcome", ""):
        return True
    rq = getattr(target_state, "review_queue", None)
    pending_fn = getattr(rq, "pending_reviews", None)
    if callable(pending_fn):
        try:
            if pending_fn():
                return True
        except Exception:
            pass
    return False


# Job kinds that never wait on the model (they drive index/config/local work):
# the stall watcher must stay silent for these instead of claiming the model is
# hung. Phase values that mean the worker is running local tools/tests, not
# waiting on a model reply.
_NON_LLM_KINDS = frozenset({"project", "index", "check", "calibrate",
                            "benchmark", "campaign"})
_LOCAL_TOOL_PHASES = frozenset({"verify", "repair", "tests", "test"})


def _is_llm_wait_phase(job: Job | None, target_state) -> bool:
    """True when the active job is genuinely waiting on a model reply (the
    only state where a stall message is honest). Non-LLM jobs and active
    local tool/test execution never qualify."""
    if job is None or not job.active:
        return False
    if job.kind not in RUN_KINDS or job.kind in _NON_LLM_KINDS:
        return False
    if getattr(target_state, "rate_limit", None) is not None:
        return False
    phase = str(getattr(target_state, "phase", "") or "").strip()
    if phase in _LOCAL_TOOL_PHASES:
        return False
    return True


def stall_status(job: Job | None, llm_call: dict | None, now: float) -> str:
    """The visible status for an active job that has streamed no tokens for
    `STALL_NOTE_AFTER_S` seconds while an LLM HTTP request is actually in
    flight. `""` when the job is healthy, finished, still producing tokens,
    waiting on a human, or not inside an LLM call at all."""
    if job is None or not job.active or job.live_tokens:
        return ""
    call = llm_call or {}
    # WP-9704: no LLM request is in flight (pre-run permission wait, route
    # escalation, local indexing, between calls) -> no model stall is honest.
    if not call:
        return ""
    since = max(
        float(job.live_updated or 0.0),
        float(getattr(job, "stall_reset_at", 0.0) or 0.0),
        float(call.get("started") or 0.0),
    )
    if since <= 0.0:
        since = float(job.started or 0.0)
    idle = now - since
    if since <= 0.0 or idle < STALL_NOTE_AFTER_S:
        return ""
    model = str(call.get("model") or "").strip()
    where = f" ({model})" if model else ""
    return (f"waiting on model / uncalibrated profile{where}: no tokens for "
            f"{int(idle)}s. Check the active profile or press Stop.")


_FORCE_CANCEL_GRACE_S = 5.0
_MANUAL_FORCE_CANCEL_S = 2.0


def _watch_stall(job: Job, target_state) -> None:
    """Keep a silent job visible: publish `stall_status` into the session's
    note (carried by /api/state) and ONE in-place transcript row while the job
    is quiet, strictly for LLM-waiting phases.

    Non-LLM jobs (project/index/check/calibrate/benchmark) and active local
    tool/test execution never show a "waiting on model" stall. The message is
    updated in-place (`set_message`) instead of appending a new chat row and
    flushing the thread to disk every 5 seconds."""
    noted = ""
    stall_mid = 0
    was_waiting = False
    last_wait_seen = 0.0

    def _clear_stall_row() -> None:
        nonlocal stall_mid
        if not stall_mid:
            return
        mid, stall_mid = stall_mid, 0
        setter = getattr(target_state, "set_message", None)
        try:
            if callable(setter):
                setter(mid, text="", kind="stall", cleared=True)
            else:
                with target_state.lock:
                    for m in reversed(getattr(target_state, "messages", None) or []):
                        if int(m.get("id", 0) or 0) == mid:
                            m["text"] = ""
                            m["cleared"] = True
                            break
                pub = getattr(target_state, "bus", None)
                if pub is not None:
                    pub.publish("msg_set", id=mid,
                                fields={"text": "", "kind": "stall",
                                        "cleared": True})
        except (OSError, ValueError, RuntimeError, AttributeError):
            pass

    while job.active:
        done_ev = getattr(job, "done_event", None)
        if done_ev is not None:
            if done_ev.wait(_STALL_POLL_S):
                break
        else:
            time.sleep(_STALL_POLL_S)
        if not job.active:
            break
        cancelled_at = float(getattr(job, "cancelled_at", 0.0) or 0.0)
        if job.cancelled and cancelled_at and (time.time() - cancelled_at) >= _FORCE_CANCEL_GRACE_S:
            target_state.force_end_cancelled_job(job)
            break
        try:
            now = time.time()
            publish_clear = False
            clear_row = False
            text = None
            with target_state.lock:
                if _waiting_on_human(target_state):
                    was_waiting = True
                    last_wait_seen = now
                    job.stall_reset_at = now
                    if noted and target_state.note == noted:
                        target_state.note = ""
                        noted = ""
                        publish_clear = True
                        clear_row = True
                    text = None
                else:
                    if was_waiting:
                        was_waiting = False
                        prev_reset = float(
                            getattr(job, "stall_reset_at", 0.0) or 0.0)
                        # Keep the real resolution time set by the modal
                        # handler; never push the baseline past an LLM call
                        # that already started while we were polling.
                        job.stall_reset_at = max(prev_reset, last_wait_seen)
                    if not _is_llm_wait_phase(job, target_state):
                        # An index/calibrate/benchmark/tool/test phase: stay
                        # silent, and drop any stale stall note.
                        text = None
                        if noted and target_state.note == noted:
                            target_state.note = ""
                            noted = ""
                            publish_clear = True
                            clear_row = True
                    else:
                        text = stall_status(
                            job, dict(target_state.llm_call or {}), now)
                        if text != noted:
                            target_state.note = text
                            if not text and noted:
                                clear_row = True
            if clear_row:
                _clear_stall_row()
            if publish_clear:
                target_state.bus.publish("status")
            if text is None or text == noted:
                continue
            if text:
                if stall_mid:
                    # One row, updated in place -- no 5s append + disk flush.
                    target_state.set_message(stall_mid, text=text, kind="stall")
                else:
                    msg = target_state.add_message("system", text, kind="stall")
                    stall_mid = int((msg or {}).get("id") or 0)
            target_state.bus.publish("status")
            noted = text
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            logger.debug("Could not publish job stall status: %s", exc)
            return
    # A finished, failed or cancelled job must never leave a stale stall note
    # or transcript row behind (WP-9704).
    cleared = False
    try:
        with target_state.lock:
            if noted and getattr(target_state, "note", "") == noted:
                target_state.note = ""
                cleared = True
            elif str(getattr(target_state, "note", "") or "").startswith(
                    "waiting on model / uncalibrated profile"):
                target_state.note = ""
                cleared = True
        _clear_stall_row()
        if cleared:
            target_state.bus.publish("status")
    except (OSError, ValueError, RuntimeError, AttributeError):
        pass


def _event_provider(cfg, job=None) -> str:
    p = str(getattr(cfg, "provider", "") or "").strip()
    if p:
        return p[:160]
    if job is not None:
        p = str(getattr(job, "target_provider", "") or "").strip()
        if p:
            return p[:160]
    try:
        from ..providers import provider_label
        p = str(provider_label(
            getattr(cfg, "base_url", ""),
            str(getattr(cfg, "provider", "") or "")) or "").strip()
        if p:
            return p[:160]
    except Exception:
        pass
    try:
        from .. import config as _config_mod
        if hasattr(_config_mod, "is_hosted"):
            return "hosted" if _config_mod.is_hosted(cfg) else "local"
    except Exception:
        pass
    return "local"


def _run_event_identity(run_cfg, job: Job | None, *,
                        model: str | None = None,
                        profile: str | None = None,
                        provider: str | None = None) -> dict:
    """Resolve non-empty model/provider/profile (or internal_boot marker) for
    run_start/finish events so trace/report consumers never see blank fields."""
    cfg_model = str(getattr(run_cfg, "model", "") or "").strip()
    cfg_profile = str(getattr(run_cfg, "active_profile", "") or "").strip()
    job_model = str(getattr(job, "target_model", "") or "").strip() if job else ""
    job_profile = str(getattr(job, "target_profile", "") or "").strip() if job else ""
    eff_model = str(model or "").strip() or cfg_model or job_model
    if not eff_model and job is not None:
        client = getattr(job, "client", None)
        ccfg = getattr(client, "cfg", None) if client is not None else None
        eff_model = str(getattr(ccfg, "model", "") or "").strip()
    eff_profile = str(profile or "").strip() or cfg_profile or job_profile
    if not eff_profile and job is not None:
        client = getattr(job, "client", None)
        ccfg = getattr(client, "cfg", None) if client is not None else None
        eff_profile = str(getattr(ccfg, "active_profile", "") or "").strip()
    eff_provider = str(provider or "").strip() or _event_provider(run_cfg, job)
    job_kind = str(getattr(job, "kind", "") or "").strip() if job else ""
    internal_boot = False
    if not eff_model:
        internal_boot = True
        eff_model = "internal"
    if job_kind in ("project", "index", "check", "open"):
        internal_boot = True
    if not eff_profile:
        eff_profile = "default"
    if not eff_provider:
        eff_provider = "internal" if internal_boot else "local"
    out = {
        "model": eff_model[:160],
        "provider": eff_provider[:160],
        "profile": eff_profile[:160],
    }
    if internal_boot:
        out["internal_boot"] = True
        if job_kind:
            out["job_kind"] = job_kind[:40]
    return out


def _emit_run_start(run_key: str, root, run_cfg, job: Job, *,
                    model: str | None = None,
                    profile: str | None = None,
                    provider: str | None = None) -> None:
    """Write a per-run marker into the event log so the trace inspector can
    report an accurate `started_at` for this turn (the file stamp is shared by
    every turn of the long-lived GUI process). Best-effort: never disturbs the
    run and never writes for a project-less scope."""
    if root is None:
        return
    try:
        started = float(getattr(job, "started", None) or time.time())
        ident = _run_event_identity(
            run_cfg, job, model=model, profile=profile, provider=provider)
        fields = {
            "run_id": run_key,
            "started_at": round(started, 3),
            **ident,
        }
        events_mod.get(root, run_cfg, session_id=run_key).emit(
            "run_start", **fields)
        try:
            snapshot = {
                "model": str(ident.get("model") or ""),
                "provider": str(ident.get("provider") or ""),
                "profile": str(ident.get("profile") or ""),
            }
            job._run_identity = dict(snapshot)
            by_run = getattr(job, "_run_identity_by_run", None)
            if not isinstance(by_run, dict):
                by_run = {}
                job._run_identity_by_run = by_run
            by_run[str(run_key or "")] = dict(snapshot)
        except Exception:
            pass
        job._run_starts = int(getattr(job, "_run_starts", 0) or 0) + 1
    except _GUI_JOB_ERRORS:
        pass


def _emit_run_finish(run_key: str, root, run_cfg, job: Job, err: str = "",
                     *, model: str | None = None,
                     profile: str | None = None,
                     provider: str | None = None) -> None:
    """Emit the matching `finish` event for a GUI run (WP-9704).

    Every started run gets exactly one finish with the same run_id/session_id,
    target model/profile, ok verdict and stop_reason. Best-effort."""
    if root is None:
        return
    try:
        status = str(getattr(job, "terminal_status", "") or "")
        ok = not err and status in ("", "success", "waiting_review")
        stop_reason = str(getattr(job, "stop_reason", "") or "").strip()
        if not stop_reason:
            stop_reason = ("completed" if ok else
                           "cancelled" if status == "cancelled" else
                           "failed" if status in ("failed", "blocked", "partial")
                           else "completed" if not err else "error")
        tele = getattr(job, "telemetry", None)
        if not isinstance(tele, dict):
            tele = {}
        # The parent run's model/provider/profile are snapshotted at run_start;
        # child worker telemetry may overwrite job.telemetry's last model, but
        # it must never bleed into the parent's terminal finish event.
        snap_ident = None
        by_run = getattr(job, "_run_identity_by_run", None)
        if isinstance(by_run, dict):
            cand = by_run.get(str(run_key or ""))
            if isinstance(cand, dict) and cand:
                snap_ident = cand
        if snap_ident is None:
            cand = getattr(job, "_run_identity", None)
            if isinstance(cand, dict) and cand:
                snap_ident = cand
        snap_model = str((snap_ident or {}).get("model") or "").strip()
        snap_profile = str((snap_ident or {}).get("profile") or "").strip()
        snap_provider = str((snap_ident or {}).get("provider") or "").strip()
        eff_model = str(
            snap_model or (
                model if model is not None else
                (getattr(job, "target_model", "") or
                 getattr(run_cfg, "model", "") or
                 tele.get("model") or "")))[:160]
        eff_profile = str(
            snap_profile or (
                profile if profile is not None else
                (getattr(job, "target_profile", "") or
                 getattr(run_cfg, "active_profile", "") or "")))[:160]
        eff_provider = str(
            snap_provider or (
                provider if provider is not None else
                (getattr(job, "target_provider", "") or
                 getattr(run_cfg, "provider", "") or
                 tele.get("provider") or "")))[:160]
        ident = _run_event_identity(
            run_cfg, job, model=eff_model, profile=eff_profile,
            provider=eff_provider)
        started = float(getattr(job, "started", None) or time.time())
        fields = {
            "run_id": run_key,
            **ident,
            "ok": bool(ok),
            "stop_reason": stop_reason,
            "elapsed_s": round(max(0.0, time.time() - started), 3),
        }
        if err:
            fields["error"] = str(err)[:600]
        events_mod.get(root, run_cfg, session_id=run_key).emit(
            "finish", **fields)
        job._run_finishes = int(getattr(job, "_run_finishes", 0) or 0) + 1
    except _GUI_JOB_ERRORS:
        pass


def _merge_client_usage(shared, isolated) -> None:
    """Fold a per-job client's accumulated usage/cache telemetry back into the
    shared session client so `/api/state` reflects real calls/tokens/cost and a
    warm cache TTL immediately after a run (H4)."""
    if shared is None or isolated is None or shared is isolated:
        return
    try:
        s_src = getattr(isolated, "stats", None)
        s_dst = getattr(shared, "stats", None)
        if isinstance(s_src, dict) and isinstance(s_dst, dict):
            with getattr(isolated, "_stats_lock", threading.RLock()):
                src = dict(s_src)
            with getattr(shared, "_stats_lock", threading.RLock()):
                for key in ("prompt_tokens", "completion_tokens", "total_tokens",
                            "reasoning_tokens", "cached_tokens",
                            "cache_write_tokens", "fresh_input_tokens"):
                    try:
                        s_dst[key] = int(s_dst.get(key, 0) or 0) + int(src.get(key, 0) or 0)
                    except (TypeError, ValueError):
                        pass
                for key in ("calls",):
                    try:
                        s_dst[key] = int(s_dst.get(key, 0) or 0) + int(src.get(key, 0) or 0)
                    except (TypeError, ValueError):
                        pass
                for key in ("seconds", "cost"):
                    try:
                        s_dst[key] = float(s_dst.get(key, 0.0) or 0.0) + float(src.get(key, 0.0) or 0.0)
                    except (TypeError, ValueError):
                        pass
                by_src = src.get("by_site")
                if isinstance(by_src, dict):
                    by_dst = s_dst.setdefault("by_site", {})
                    for site, row in by_src.items():
                        if not isinstance(row, dict):
                            continue
                        target = by_dst.setdefault(site, {
                            "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                            "cached_tokens": 0, "cache_write_tokens": 0,
                            "reasoning_tokens": 0, "fresh_input_tokens": 0,
                            "cost": 0.0})
                        for k in ("calls", "prompt_tokens", "completion_tokens",
                                  "cached_tokens", "cache_write_tokens",
                                  "reasoning_tokens", "fresh_input_tokens"):
                            try:
                                target[k] = int(target.get(k, 0) or 0) + int(row.get(k, 0) or 0)
                            except (TypeError, ValueError):
                                pass
                        try:
                            target["cost"] = float(target.get("cost", 0.0) or 0.0) + float(row.get("cost", 0.0) or 0.0)
                        except (TypeError, ValueError):
                            pass
        lc = float(getattr(isolated, "last_cache_hit_at", 0.0) or 0.0)
        if lc:
            try:
                cur = float(getattr(shared, "last_cache_hit_at", 0.0) or 0.0)
                shared.last_cache_hit_at = max(cur, lc)
            except (TypeError, ValueError):
                pass
        for key in ("last_prompt_tokens", "last_completion_tokens",
                    "last_total_tokens", "last_elapsed_s", "last_tok_per_s",
                    "last_ttft_s", "last_prefill_tok_per_s",
                    "last_thinking_level", "last_thinking_mechanism",
                    "last_thinking_ui_hint"):
            val = getattr(isolated, key, None)
            if val not in (None, 0, 0.0, ""):
                try:
                    setattr(shared, key, val)
                except (AttributeError, TypeError):
                    pass
        # Dictionaries are copied, never aliased (they belong to the isolated
        # client that is about to be discarded).
        for key in ("last_timings", "active_model_role"):
            val = getattr(isolated, key, None)
            if isinstance(val, dict):
                try:
                    setattr(shared, key, dict(val))
                except (AttributeError, TypeError):
                    pass
        # `last_reasoning_tokens` always overwrites (including 0) so a stale
        # non-zero reasoning count from a previous turn never sticks.
        try:
            setattr(shared, "last_reasoning_tokens",
                    int(getattr(isolated, "last_reasoning_tokens", 0) or 0))
        except (AttributeError, TypeError, ValueError):
            pass
    except Exception:  # noqa: BLE001 - usage merging must never break a run
        pass


def spawn(kind: str, title: str, fn, *, echo=None,
          _target_state=None) -> Job | None:
    """Run `fn(job)` on a background thread; None while another job runs.

    `echo` (when given) runs synchronously after the job slot is claimed and
    before the thread starts, so a submitted prompt reaches the chat
    transcript -- and the SSE stream -- without waiting for the worker."""
    target_state = (_target_state or
                    (STATE._resolve() if hasattr(STATE, "_resolve") else STATE))
    cancel_parked_rate_limit(str(getattr(target_state, "session_id", "")))
    with target_state.lock:
        job = target_state.begin_job(kind, title)
        if job is None:
            return None
        if target_state.control is not None and target_state.control.fenced:
            target_state.control = None
        job.control = target_state.ensure_control()
        job.control.start_turn()
    try:
        job._state = target_state
        job._rate_limit_wake = threading.Event()
        job._live_turn = {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
        job._live_own_usage = {
            "input": 0, "cached": 0, "output": 0, "reasoning": 0,
            "total": 0, "cost_usd": 0.0}
        job._live_subagent_usage = {
            "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
        job.live_telemetry = live_telemetry_snapshot(target_state, job)
    except Exception:
        pass
    if echo is not None:
        try:
            echo()
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            logger.debug("Could not echo job output: %s", exc)
            pass                    # a chat echo must never block the job

    outer = session_ctx.current_session()
    with target_state.lock:
        sid = str(getattr(target_state, "session_id", "gui-default") or "gui-default")
        root = getattr(target_state, "root", None)
        base_cfg = getattr(target_state, "cfg", None)
        client = getattr(target_state, "client", None)
    idx = getattr(target_state, "idx", None)  # resolve lazy index outside lock
    run_cfg = session_ctx.clone_config(base_cfg)
    # H3: each turn gets a distinct trace-run key so the Execution Trace
    # Inspector shows one run per turn (model/started_at/tokens stay accurate)
    # instead of merging every turn on the tab's session id. `run_key` tags the
    # JSONL events via the run bus's sink; `run_ctx.session_id` stays the tab id
    # so session isolation is preserved.
    run_key = f"{sid}-{uuid.uuid4().hex[:8]}"
    job.run_id = run_key
    try:
        run_cfg._run_id = run_key
    except Exception:
        pass
    run_log = events_mod._get_root_log(root, run_cfg)
    run_bus = events_mod.SessionEventBus(
        run_key,
        sink=run_log,
        redact=bool(getattr(run_cfg, "redact_secrets", True)) if run_cfg is not None else True,
    )

    def _track_run_finish(env) -> None:
        # Interleaved/engine finish events emitted through this run's bus count
        # as this run's finish so the spawn fallback does not duplicate them.
        try:
            if (env.kind == "finish"
                    and str(env.session_id) == str(run_key)):
                job._run_finishes = int(
                    getattr(job, "_run_finishes", 0) or 0) + 1
        except Exception:
            pass

    try:
        run_bus.add_listener(_track_run_finish)
    except Exception:
        pass
    run_ctx = session_ctx.SessionContext(
        session_id=sid,
        root=root,
        cfg=run_cfg,
        idx=idx,
        client=client,
        event_bus=run_bus,
        permission_broker=outer.permission_broker if outer is not None else None,
        cancel_event=job.cancel_event,
        parent_session_id=(
            outer.session_id
            if (outer is not None and outer.session_id != sid)
            else ""
        ),
        mode="interactive",
    )
    # WP-9702/WP-9704: calibrate/index/check jobs resolve their own target
    # profile and emit their run_start from inside the worker (with the actual
    # probed/used model), so a generic chat-model marker is never misleading.
    if job.kind not in ("calibrate", "index", "check"):
        _emit_run_start(run_key, root, run_cfg, job)

    def worker():
        err = ""
        # One run-scoped telemetry collector per job: every LLM call the job
        # makes folds into it (events.note_call), and the result cards read
        # the aggregate while the run is still open.
        try:
            job._run_telemetry = events_mod.begin_run()
        except Exception:
            events_mod.begin_run()
        try:
            try:
                if job.control.paused:
                    job.control.worker_boundary(job.cancel_event, finishing=True)
                    job.control.begin_atomic()
                try:
                    fn(job)
                except SecretConfirmationRequired as _sec_exc:
                    _sec_sess = session_ctx.current_session()
                    _sec_cfg = (
                        getattr(_sec_sess, "cfg", None)
                        or getattr(getattr(job, "client", None), "cfg", None)
                        or run_cfg)
                    handle_job_secret_confirmation(
                        job, _sec_cfg, _sec_exc, root=root)
                    fn(job)
                job.control.worker_boundary(job.cancel_event, finishing=True)
            except KeyboardInterrupt:
                job.terminal_status = "cancelled"
                job.stop_reason = job.stop_reason or "Stopped by user"
                if _owns_state(target_state, job) and job.kind not in ("check", "check_model"):
                    _uninterruptible(_finalize_user_stopped_assistant,
                                     target_state, job)
                    target_state.add_message(
                        "system", "Stopped. Anything already written can be "
                        "undone with Restore (project menu).", kind="cancelled")
            except CancelledError as _cancel_exc:
                # A timeout abort can surface as CancelledError (e.g. an
                # interleaved worker whose cancel_event was set by a bound).
                # Report the explicit timeout instead of mislabelling it as a
                # user Stop; a real Stop keeps the existing cancelled path.
                try:
                    from ..loop.types import timeout_stop_info
                    _cfg_c = run_cfg
                    _client_cfg_c = getattr(
                        getattr(job, "client", None), "cfg", None)
                    _pref_c = str(
                        getattr(job, "_timeout_reason", "") or ""
                        or getattr(_client_cfg_c, "_timeout_reason", "") or "")
                    _t_rs, _t_msg = timeout_stop_info(
                        str(job.stop_reason or ""),
                        str(getattr(job, "last_task_error", "") or _cancel_exc),
                        cfg=_cfg_c, preferred=_pref_c)
                except Exception:
                    _t_rs, _t_msg = "", ""
                if _t_rs and not job.cancelled and not job.cancel_event.is_set():
                    job.stop_reason = _t_msg or _t_rs
                    job.stream_phase = "stopped"
                    job.terminal_status = "failed"
                    err = _t_msg or _t_rs
                    if _owns_state(target_state, job):
                        target_state.add_message(
                            "error", err,
                            **_job_budget_meta(job))
                    record_turn_failure(error=err)
                else:
                    # A streamed call aborted through its cancel_event (the clean
                    # path Stop uses); show the user-facing stop state instead of
                    # an opaque transport error.
                    job.stop_reason = job.stop_reason or "Stopped by user"
                    job.stream_phase = "stopped"
                    job.terminal_status = "cancelled"
                    if _owns_state(target_state, job) and job.kind not in ("check", "check_model"):
                        _uninterruptible(_finalize_user_stopped_assistant,
                                         target_state, job)
                        target_state.add_message(
                            "system", "Stopped by user. Anything already written can "
                            "be undone with Restore (project menu).",
                            kind="cancelled")
            except RateLimitPausedError as e:
                err = str(e)
                job.terminal_status = "blocked"
                _clear_state_run_grants(target_state)
                reset_at = e.reset_at or time.time() + e.retry_after_s
                fields = {
                    "provider": e.provider,
                    "retry_after_s": e.retry_after_s,
                    "reset_at": reset_at,
                    "auto_resume": _rate_limit_auto_enabled(
                        target_state, job, run_cfg),
                    "credential_id": str(getattr(e, "credential_id", "") or ""),
                    "hard_quota": bool(getattr(e, "hard_quota", False)),
                    "job_id": job.id,
                }
                # W041: NEVER replay fn(job) from the top. Authorized waits
                # park/resume in-place inside the surface pause hook; reaching
                # this handler means the call terminated (hard quota / retry
                # cap / no resumable wait), so keep the countdown metadata for
                # /api/state & /api/snapshot and show an honest terminal hint.
                setter = getattr(target_state, "set_rate_limit", None)
                if callable(setter):
                    try:
                        setter(fields)
                    except (OSError, ValueError, RuntimeError, AttributeError):
                        pass
                reset_label = time.strftime("%H:%M:%S", time.localtime(reset_at))
                if _owns_state(target_state, job):
                    target_state.add_message(
                        "system",
                        f"Rate limited by {e.provider or 'provider'}; task "
                        f"paused until {reset_label}. Re-run after the "
                        "cooldown to continue.",
                        kind="rate_limit_pause")
                    try:
                        target_state.bus.publish("rate_limit_pause", **fields)
                    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
                        logger.debug("Could not publish rate-limit pause event: %s", exc)
                        pass
            except (ConfigError, LLMError) as e:
                detail = str(e)
                scope = getattr(job, "_budget_scope", None)
                if scope is not None and scope.is_refusal(detail):
                    err = scope.refusal_banner(detail)
                else:
                    err = detail
                job.terminal_status = "failed"
                try:
                    from ..loop.types import timeout_stop_info
                    _cfg_e = getattr(
                        getattr(job, "client", None), "cfg", None) or run_cfg
                    _t_rs, _t_msg = timeout_stop_info(
                        "", err, cfg=_cfg_e,
                        preferred=str(getattr(job, "_timeout_reason", "") or ""))
                    if _t_rs:
                        err = _t_msg or _t_rs
                except Exception:
                    pass
                err_stop = _budget_abort_stop_reason(err)
                budget_stop = err_stop
                if not budget_stop and isinstance(e, BudgetExceeded):
                    budget_stop = _budget_abort_stop_reason(
                        err, getattr(job, "stop_reason", ""),
                        getattr(job, "last_task_stop_reason", ""),
                        getattr(job, "last_task_error", ""))
                is_budget_abort = isinstance(e, BudgetExceeded) or bool(
                    err_stop)
                if _owns_state(target_state, job):
                    if is_budget_abort:
                        stop = budget_stop or "budget_stop"
                        if (not job.stop_reason or job.stop_reason == "failed"
                                or not _budget_abort_stop_reason(
                                    job.stop_reason)):
                            job.stop_reason = stop
                        try:
                            feed_obj = getattr(job, "_feed", None)
                            client_obj = getattr(job, "client", None)
                            stats_obj = (_usage_stats(client_obj)
                                         if client_obj is not None else {})
                            metered = bool(
                                int(stats_obj.get("tokens_in") or 0)
                                or int(stats_obj.get("tokens_out") or 0)
                                or float(stats_obj.get("cost") or 0.0))
                            if ((feed_obj is not None
                                 and getattr(feed_obj, "stream_mid", 0))
                                    or metered
                                    or getattr(job, "_aborted_assistant_mid", 0)):
                                _finalize_aborted_assistant(
                                    target_state, job, text=err,
                                    stop_reason=stop, feed=feed_obj,
                                    stats=stats_obj,
                                    extra={"error": err[:600]})
                        except Exception as exc:
                            logger.debug(
                                "Could not finalize aborted assistant turn: %s",
                                exc)
                    if not is_budget_abort:
                        stale_stop = str(getattr(job, "stop_reason", "") or "")
                        if stale_stop and (
                                _budget_abort_stop_reason(stale_stop)
                                or stale_stop.lower() in (
                                    "unknown_storage", "unknown_pricing",
                                    "unknown_tool_cost", "unbounded_reasoning",
                                    "unbounded_output", "cap_exceeded",
                                    "daily_cap_exceeded",
                                    "max_reservation_exceeded", "poisoned",
                                    "budget_stop")):
                            job.stop_reason = (
                                str(getattr(job, "last_task_stop_reason", "")
                                    or "") or "error")
                    target_state.add_message(
                        "error", err,
                        **_predispatch_error_fields(e, err),
                        **_job_budget_meta(job))
                    record_turn_failure(error=err)
            except SystemExit as e:
                # index.build signals a fatal condition (e.g. the model cannot
                # respond) with SystemExit. It is a BaseException, so without
                # this handler it would kill the worker thread silently and
                # leave the page stuck with no error shown.
                err = str(e).strip() or "The job stopped before finishing."
                job.terminal_status = "failed"
                if _owns_state(target_state, job):
                    target_state.add_message(
                        "error", err, **_predispatch_error_fields(e, err))
                    record_turn_failure(error=err)
            except Exception as e:  # surface it in the UI, keep the server up
                traceback.print_exc()
                err = f"{type(e).__name__}: {e}"
                job.terminal_status = "failed"
                if _owns_state(target_state, job):
                    target_state.add_message(
                        "error", err, **_predispatch_error_fields(e, err))
                    # E-03: keep a bounded stderr tail in the ledger so a
                    # follow-up question sees the actual exception, not just
                    # its class name.
                    stderr_tail = traceback.format_exc()
                    record_turn_failure(error=err, stderr=stderr_tail)
        except KeyboardInterrupt:
            pass            # a Stop that arrived after the job body finished
        finally:
            job.control.finish_turn()
            job.telemetry = _uninterruptible(events_mod.end_run)
            # One canonical terminal outcome (W089): a nonzero Auto exit was
            # already stored on `job.terminal_status` by run_auto; here the
            # cancelled/error handlers above fill the rest, and end_job's
            # fallback covers a plain clean return. A failed interleaved task
            # returns a TaskResult(ok=False) without raising; keep that honest
            # verdict on the job so the terminal finish event matches.
            if (job.cancelled and _owns_state(target_state, job)
                    and job.kind not in ("check", "check_model")
                    and not getattr(job, "_aborted_assistant_mid", 0)):
                _uninterruptible(_finalize_user_stopped_assistant,
                                 target_state, job)
            if not job.terminal_status:
                if (getattr(job, "last_task_ok", None) is False
                        and not job.cancelled):
                    job.terminal_status = "failed"
                    if not job.stop_reason:
                        job.stop_reason = (
                            str(getattr(job, "last_task_stop_reason", "") or "")
                            or str(getattr(job, "last_task_error", "") or "")
                            or "failed")
                else:
                    job.terminal_status = (
                        "cancelled" if job.cancelled else
                        "failed" if err else "success")
            if job.terminal_status != "success" or not _pending_review_open(target_state):
                _uninterruptible(_notify_job, job, err, run_cfg,
                                 Path(str(root or "")).name, sid)
            # WP-9704: complete the run_start/finish pair with the same
            # run_id/session_id and target model. Handlers that emit their own
            # per-profile pairs (calibrate) are not duplicated; if a handler
            # failed before emitting anything, emit a matched fallback pair.
            try:
                tele = job.telemetry if isinstance(job.telemetry, dict) else {}
                snap_ident = getattr(job, "_run_identity", None)
                if not isinstance(snap_ident, dict):
                    snap_ident = {}
                eff_model = str(
                    snap_ident.get("model")
                    or getattr(job, "target_model", "") or
                    getattr(run_cfg, "model", "") or
                    tele.get("model") or "")
                eff_profile = str(
                    snap_ident.get("profile")
                    or getattr(job, "target_profile", "") or
                    getattr(run_cfg, "active_profile", "") or "")
                eff_provider = str(
                    snap_ident.get("provider")
                    or getattr(job, "target_provider", "") or
                    getattr(run_cfg, "provider", "") or
                    tele.get("provider") or "")
                starts = int(getattr(job, "_run_starts", 0) or 0)
                finishes = int(getattr(job, "_run_finishes", 0) or 0)
                if starts <= 0:
                    _uninterruptible(_emit_run_start, run_key, root, run_cfg,
                                     job, model=eff_model,
                                     profile=eff_profile,
                                     provider=eff_provider)
                if finishes <= 0:
                    _uninterruptible(_emit_run_finish, run_key, root, run_cfg,
                                     job, err, model=eff_model,
                                     profile=eff_profile,
                                     provider=eff_provider)
            except _GUI_JOB_ERRORS:
                pass
            # H4: fold the per-job client's usage/cache telemetry back into the
            # session's shared client so /api/state reflects real calls, tokens,
            # cost and a warm cache TTL the moment the run settles. A detached
            # worker must never fold stale telemetry into a newer job's client.
            if _owns_state(target_state, job):
                _uninterruptible(_merge_client_usage, STATE.client, job.client)
                _uninterruptible(STATE.end_job, job, err)
            _uninterruptible(_clear_state_run_grants, target_state)
            # W041: clear the rate-limit countdown on any non-parked settle
            # (resume / complete / cancel) and tell the page immediately. A
            # terminal blocked run keeps it visible until Stop/new run.
            if job.terminal_status != "blocked":
                provider = _rate_limit_provider(target_state)
                _uninterruptible(_clear_state_rate_limit,
                                 target_state, provider)
            # Auto-fire the next queued prompt ONLY when this run settled as a
            # clean success (WP-9103 item 7). A Stop (cancelled), a failed Auto,
            # a blocked or a partial run never auto-drains: the queued items stay
            # for the user to edit, resume or clear.
            _uninterruptible(_drain_queue, target_state, job)
            # The run may have loaded/evicted models: let the topbar chip see
            # the post-run memory now, not at its next poll.
            _uninterruptible(_push_hardware)
            # the turn is over: the thread on disk must match what the user
            # just saw, including anything the throttled saves held back. A
            # detached worker must not flush a newer turn's thread, either.
            if _owns_state(target_state, job):
                _uninterruptible(STATE.save_active_thread, force=True)
            _uninterruptible(run_bus.close)

    with session_ctx.use_session(run_ctx):
        job.thread = session_ctx.spawn_thread_with_context(
            worker,
            daemon=True,
            name=f"pedacito-gui-job-{job.id}",
        )
    threading.Thread(target=_watch_stall, args=(job, target_state),
                     daemon=True, name=f"pedacito-gui-stall-{job.id}").start()
    return job


def resume_pending_run(target_state=None, *, explicit: bool = True):
    """Explicit user Resume action for the last interrupted run.

    Startup/reopen paths MUST NOT call this: the GUI only reports
    ``resumable_run`` state and requires an explicit click/flag. When called
    explicitly it replays the stored accepted request through the normal
    ``/api/run`` dispatch (same routing, gates, echo and idempotency handling)
    iff the context fingerprint still matches. Returns the spawned Job or None.
    """
    if not explicit:
        return None
    state = target_state or (
        STATE._resolve() if hasattr(STATE, "_resolve") else STATE)
    with state.lock:
        if state.job is not None and state.job.active:
            return None
        rr = getattr(state, "retry_request", None)
    if not (isinstance(rr, tuple) and len(rr) == 2):
        return None
    context, request = rr
    if not isinstance(request, dict):
        return None
    if context != queue_context_fingerprint(state):
        return None
    payload = dict(request)
    payload.pop("idempotency_key", None)
    prior = _session_prior_usage(state)
    prev_prior = getattr(state, "resume_prior_session", None)
    carry_prior = bool(prior) and (
        float(prior.get("cost_usd") or 0.0) > 0.0
        or int(prior.get("call_count") or 0) > 0)
    if carry_prior:
        try:
            state.resume_prior_session = prior
        except Exception:
            pass
    try:
        from .routes import jobs as route_jobs
        code, reply = route_jobs._run_impl({}, payload)
        if code != 202:
            if carry_prior:
                try:
                    state.resume_prior_session = prev_prior
                except Exception:
                    pass
            return None
        with state.lock:
            state.resumable_run = None
            return state.job
    except Exception:
        return None


def _split_queued_attachments(raw_attachments: list) -> tuple[list[dict], list[dict]]:
    """Separate queued text attachments from image attachments and validate all
    images. Raises ``ValueError``/``OSError`` on an invalid image so dispatch can
    surface a clear recoverable error instead of silently dropping it."""
    text_items: list[dict] = []
    raw_images: list[dict] = []
    for item in raw_attachments or []:
        if not isinstance(item, dict):
            continue
        is_img = (
            item.get("kind") == "image"
            or str(item.get("mime") or "").lower().startswith("image/")
            or (bool(item.get("data_b64") or item.get("data_url"))
                and "text" not in item)
        )
        if is_img:
            raw_images.append(item)
        else:
            text_items.append(item)
    images: list[dict] = []
    if raw_images:
        from .. import imagegen as imagegen_mod
        images = imagegen_mod.normalize_image_attachments(raw_images)
        for norm, raw in zip(images, raw_images):
            thumb = raw.get("thumb")
            if isinstance(thumb, str) and thumb.startswith("data:image/"):
                norm["thumb"] = thumb[:40_000]
    return text_items, images


def queue_context_fingerprint(target_state) -> dict:
    """The context a queued request is bound to at enqueue (WP-9103 item 7):
    project root, session, thread and active profile. Compared at drain time so
    a drifted target pauses instead of running against the wrong project/thread
    or profile."""
    with target_state.lock:
        root = str(target_state.root) if target_state.root else ""
        sid = str(getattr(target_state, "session_id", "") or "")
        tid = str(getattr(target_state, "thread_id", "") or "")
        req = str(getattr(target_state, "profile_request", "") or "")
        cfg = target_state.cfg
        active = str(getattr(cfg, "active_profile", "") or "") \
            if cfg is not None else ""
    return {"root": root, "session_id": sid, "thread_id": tid,
            "profile": req or active}


def _queue_drift_reason(target_state, nxt: dict) -> str:
    """A human-readable reason the queued item must NOT run against the current
    context, or "" when it still matches the enqueue-time fingerprint."""
    ctx = nxt.get("context")
    if not ctx:
        # A legacy item (enqueued without a fingerprint) has no context to
        # compare: leave it to fire, matching the pre-fingerprint behaviour.
        return ""
    if not isinstance(ctx, dict):
        return ""
    now = queue_context_fingerprint(target_state)
    if ctx.get("session_id") and str(ctx.get("session_id")) != now["session_id"]:
        return "the session changed since this prompt was queued"
    if str(ctx.get("root") or "") != now["root"]:
        return "the project changed since this prompt was queued"
    if ctx.get("thread_id") and str(ctx.get("thread_id")) != now["thread_id"]:
        return "the thread changed since this prompt was queued"
    if str(ctx.get("profile") or "") != now["profile"]:
        return "the active profile changed since this prompt was queued"
    return ""


def _pending_review_open(target_state) -> bool:
    """True while a diff review is open and unsigned -- never auto-drain past it."""
    if target_state is None:
        return False
    with target_state.lock:
        rv = target_state.review
        rq = getattr(target_state, "review_queue", None)
    if rv is not None and not getattr(rv, "outcome", ""):
        return True
    if rq is not None:
        pending_fn = getattr(rq, "pending_reviews", None)
        if callable(pending_fn):
            try:
                if pending_fn():
                    return True
            except Exception:
                pass
    return False


def _pause_queued(target_state, nxt: dict, reason: str) -> None:
    """Retain the queued item visibly at the head and tell the user why."""
    with target_state.lock:
        target_state.prompt_queue.insert(0, nxt)
    try:
        target_state.add_message(
            "system",
            f"Queued prompt paused: {reason}. It stays in the queue and will "
            "run once the context matches again.", kind="queue_paused")
    except Exception:
        pass
    target_state._publish_queue()


def _drop_queued_error(target_state, nxt: dict, detail: str) -> None:
    """Consume a queued item that can never run, with a clear visible error."""
    try:
        target_state.add_message(
            "error", f"A queued prompt could not run: {detail}")
    except Exception:
        pass
    target_state._publish_queue()


def _drain_queue(target_state, job: Job) -> None:
    """Drain the next queued prompt iff `job` settled as a clean success.

    The single canonical terminal outcome gates draining: only
    ``terminal_status == "success"`` auto-fires the queue. A Stop (``cancelled``),
    a failed Auto (``failed``), a rate-limit pause (``blocked``) or a ``partial``
    run leaves the queue untouched. `_dispatch_queued_prompt` owns retention
    (drift / pending-review pause and slot-contention re-insert), so a ``None``
    result needs no re-insert here."""
    if not _owns_state(target_state, job):
        return
    if job.terminal_status != "success":
        return
    plane = getattr(job, "control", None)
    if plane and (plane.fenced or plane.paused):
        return
    nxt = target_state.pop_next_prompt()
    if nxt is not None:
        _dispatch_queued_prompt(target_state, nxt)


def _dispatch_queued_prompt(target_state, nxt: dict):
    """Auto-fire one queued prompt on ``target_state`` after a clean settle.

    The queued item is an immutable request (WP-9103 item 7): text, mode,
    validated attachments, pins, creative flag, the complete option set and the
    enqueue-time context fingerprint all ride one record. It dispatches with the
    SAME routing, permission, outbound, review and budget checks as a direct
    Send by rebuilding `opts` exactly as `routes.jobs._run_impl` does and calling
    the same ``run_*`` functions.

    Returns the spawned ``Job``, or ``None`` when the item was not dispatched
    (paused for a changed context or an open diff review, re-queued after slot
    contention, or consumed after an unrecoverable validation error). On ``None``
    the item is already retained or consumed -- callers must not re-insert."""
    drift = _queue_drift_reason(target_state, nxt)
    if drift:
        _pause_queued(target_state, nxt, drift)
        return None
    if _pending_review_open(target_state):
        _pause_queued(target_state, nxt, "a diff review is pending")
        return None

    raw_mode = str(nxt.get("mode") or "").strip().lower()
    text = str(nxt.get("text") or "").strip()
    attachments_raw = list(nxt.get("attachments") or [])
    if not text and not attachments_raw:
        _drop_queued_error(target_state, nxt, "the prompt is empty")
        return None
    try:
        text_attachments, images = _split_queued_attachments(attachments_raw)
    except (ValueError, OSError) as exc:
        # Invalid image attachments are never dropped silently: surface a
        # clear, recoverable error instead.
        _drop_queued_error(target_state, nxt, str(exc))
        return None

    pinned = list(nxt.get("pinned") or [])
    creative = bool(nxt.get("creative", False))
    options = dict(nxt.get("options") or {})

    route_meta: dict = {}
    if raw_mode in ("auto-route", "plan"):
        from .. import intent_router
        with target_state.lock:
            root = target_state.root
            cfg = target_state.cfg
            previous = str(getattr(target_state, "last_resolved_route", "") or "")
        if cfg is None:
            cfg = target_state.global_config()
        decision = intent_router.route_intent(
            text, root, cfg, pinned_mode=raw_mode, previous_route=previous)
        mode = {"ask": "explain", "task": "task", "auto": "auto",
                "plan": "auto"}.get(decision.resolved_route, "task")
        route_meta = {
            "resolved_route": decision.resolved_route,
            "route_badge": decision.badge_label,
            "pinned_mode": decision.pinned_mode,
            "previous_route": previous,
            "escalation_required": bool(decision.escalation_required),
        }
        if decision.resolved_route == "plan":
            route_meta["plan_only"] = True
    else:
        # ask/explain are read-only Q&A; unknown modes are refused, never
        # silently coerced to task.
        mode = {"ask": "explain", "explain": "explain"}.get(raw_mode, raw_mode)

    fn_map = {"task": run_task, "explain": run_explain, "auto": run_auto}
    if mode not in fn_map:
        _drop_queued_error(target_state, nxt,
                           f"unsupported queued mode {raw_mode!r}")
        return None
    fn = fn_map[mode]
    kind = {"task": "task", "explain": "explain", "auto": "auto"}[mode]
    title = {"task": "running queued task", "explain": "answering queued prompt",
             "auto": "running queued auto"}[mode]

    # Rebuild opts exactly as a direct Send would (see routes.jobs._run_impl),
    # carrying the complete stored options (plan_only, verification command,
    # limits, creative, pins, validated attachments) through the same run_*.
    opts = {
        **options,
        "text": text,
        "pinned": pinned,
        "attachments": text_attachments,
        "images": images,
        "creative": creative,
        "_echoed": True,
        **route_meta,
    }
    if mode == "auto":
        # NEVER default a queued Auto to apply when Plan only was requested.
        opts["plan_only"] = auto_plan_only(opts)
        opts["apply"] = not opts["plan_only"]

    spawned = spawn(kind, title, lambda job: fn(job, opts),
                    echo=lambda: echo_submission(kind, {
                        "text": text,
                        "pinned": pinned,
                        "attachments": text_attachments,
                        "images": images,
                    }))
    if spawned is None:
        # A concurrent spawn() claimed the slot in the brief gap after
        # end_job(): put the item back at the head so it is never lost.
        with target_state.lock:
            target_state.prompt_queue.insert(0, nxt)
    return spawned


def _route_fields(opts: dict) -> dict:
    """Route metadata persisted on assistant messages (WP-8007)."""
    out: dict = {}
    for key in ("resolved_route", "route_badge"):
        value = str(opts.get(key) or "").strip()
        if value:
            out[key] = value
    if "escalation_required" in opts:
        out["escalation_required"] = bool(opts.get("escalation_required"))
    return out


def _record_resolved_route(cfg, route: str) -> None:
    """Advance GUI and config route state once a turn is permitted."""
    with STATE.lock:
        STATE.last_resolved_route = route
    try:
        cfg._last_intent_route = route
    except (AttributeError, TypeError, ValueError) as exc:
        logger.debug("Could not remember intent route: %s", exc)
        pass


# --- turn-failure ledger & follow-up context (E-03) --------------------------
_PRIOR_FAILURE_MAX_CHARS = 800


def _plan_issue_text(issue) -> str:
    """One human-readable blocker line from a PlanIssue dict or object."""
    if isinstance(issue, dict):
        severity = str(issue.get("severity") or "")
        task_index = issue.get("task_index") or 0
        file_ = str(issue.get("file") or "")
        symbol = str(issue.get("symbol") or "")
        message = str(issue.get("message") or "")
    else:
        severity = str(getattr(issue, "severity", "") or "")
        task_index = getattr(issue, "task_index", 0) or 0
        file_ = str(getattr(issue, "file", "") or "")
        symbol = str(getattr(issue, "symbol", "") or "")
        message = str(getattr(issue, "message", "") or "")
    where = file_
    if where and symbol:
        where += ":" + symbol
    prefix = f"task {task_index}: " if task_index else ""
    middle = f"{where}: " if where else ""
    sev = f"[{severity}] " if severity else ""
    return f"- {prefix}{sev}{middle}{message}" if message else ""


def _scrub_ledger_text(text: str, root=None) -> str:
    """Secret scrub for local ledger fields that may carry command output.

    WP-9704: keep the user's own filesystem paths intact in local state while
    still removing every provider token / credential."""
    try:
        from .. import safety
        return safety.redact_secrets_only(str(text or ""), root=root)
    except (OSError, ValueError, TypeError, RuntimeError, ImportError):
        return str(text or "")


def record_turn_failure(*, exit_code: int = 0, plan_issues=None,
                        error: str = "", stderr: str = "") -> None:
    """Persist a compact, redacted turn-failure ledger (E-03).

    `exit_code`, blocking `PlanIssue`s, an error summary and a bounded stderr
    tail are the exact bits a follow-up question needs to answer
    "what caused that to fail?" without re-reading logs. Cleared (None) when
    there is nothing to record.
    """
    plan_issues = list(plan_issues or [])
    error = str(error or "").strip()
    stderr = str(stderr or "").strip()
    if not exit_code and not plan_issues and not error and not stderr:
        STATE.record_turn_failure(None)
        return
    ledger = {
        "exit_code": int(exit_code or 0),
        "plan_issues": [_plan_issue_dict(i) for i in plan_issues][:6],
        "error": _scrub_ledger_text(error)[:2000],
        "stderr": _scrub_ledger_text(stderr)[:4000],
    }
    STATE.record_turn_failure(ledger)


def _prior_failure_context() -> str:
    """A compact, redacted follow-up summary of the last failed turn, or ''."""
    try:
        with STATE.lock:
            ledger = STATE.last_turn_failure
    except Exception:
        return ""
    if not ledger:
        return ""
    lines: list[str] = []
    code = ledger.get("exit_code")
    if code:
        lines.append(f"exit code: {code}")
    for issue in (ledger.get("plan_issues") or []):
        line = _plan_issue_text(issue)
        if line:
            lines.append(line)
    err = str(ledger.get("error") or "").strip()
    if err:
        lines.append(f"error: {err}")
    stderr = str(ledger.get("stderr") or "").strip()
    if stderr:
        lines.append("stderr tail:\n" + stderr)
    text = "\n".join(lines).strip()
    if len(text) > _PRIOR_FAILURE_MAX_CHARS:
        text = text[:_PRIOR_FAILURE_MAX_CHARS - 3].rstrip() + "..."
    return text


def _attach_prior_turn_failure(cfg) -> str:
    """Attach the last failed turn's summary to `cfg` for the current turn.

    `loop.gather` (and the follow-up Explain path) fold it into the prompt as a
    compact `[Prior turn outcome]` note, so a follow-up question sees the exact
    gate_plan error / exit code / stderr instead of guessing (E-03). Returns the
    note ('' when there is no prior failure), so callers can also inline it.
    """
    note = _prior_failure_context()
    if not note:
        return ""
    try:
        cfg._prior_turn_failure = note
    except (AttributeError, TypeError, ValueError) as exc:
        logger.debug("Could not attach prior turn failure: %s", exc)
        pass
    return note


def _align_default_thinking(cfg, task_text: str = "", route: str = "") -> None:
    """Resolve GUI ``default`` thinking to the canonical level the orchestrator
    / trace reports so outbound wire payloads never emit legacy union keys."""
    if cfg is None:
        return
    tl = str(getattr(cfg, "thinking_level", "default") or "default").strip().lower()
    if tl != "default":
        return
    try:
        from .. import thinking as thinking_mod
        dec = thinking_mod.resolve_orchestrator_thinking(
            cfg, task_text or "", route=route or "")
        eff = str(getattr(dec, "effective_level", "") or "").strip().lower()
        if eff in ("off", "on", "low", "medium", "high", "xhigh"):
            cfg.thinking_level = eff
            cfg.disable_thinking = (eff == "off")
            cfg.reasoning_effort = (
                "max" if eff == "xhigh" else ("default" if eff == "on" else eff)
            )
            sources = getattr(cfg, "sources", None)
            if isinstance(sources, dict):
                sources["thinking_level"] = "GUI Thinking default"
                sources["disable_thinking"] = "GUI Thinking default"
                sources["reasoning_effort"] = "GUI Thinking default"
        elif bool(getattr(cfg, "disable_thinking", False)):
            cfg.thinking_level = "off"
            cfg.reasoning_effort = "none"
    except Exception:
        pass


def _begin_turn(cfg) -> str:
    """Start a fresh turn: capture the prior failure as follow-up context and
    reset the ledger so it only ever reflects the turn that just finished."""
    note = _attach_prior_turn_failure(cfg)
    STATE.record_turn_failure(None)
    return note


def _escalation_blocked(cfg, root, opts: dict, to_route: str) -> str:
    """Enforce PolicyEngine.evaluate_escalation on ask -> task/auto.

    Returns an explanatory string when the turn must not run, else "".
    """
    previous = str(opts.get("previous_route") or "").strip().lower()
    if not previous:
        with STATE.lock:
            previous = str(
                getattr(STATE, "last_resolved_route", "") or ""
            ).strip().lower()
    if previous != "ask" or to_route not in ("task", "auto"):
        return ""
    from .. import policy as policy_mod
    reval = getattr(STATE, "revalidate_policy_grants", None)
    if callable(reval):
        try:
            reval(cfg, root)
        except Exception:
            pass
    try:
        engine = policy_mod.PolicyEngine(cfg, root=root)
        decision = engine.evaluate_escalation(
            from_route=previous, to_route=to_route,
            prompt_preview=str(opts.get("text") or "")[:240])
    except _GUI_JOB_ERRORS as exc:
        logger.warning("Route escalation guard failed: %s", exc)
        return ("Route escalation guard unavailable; refusing the mutating "
                "turn.")
    if decision.decision == "deny":
        return ("Permission mode blocked the switch from read-only Q&A to "
                f"edits: {decision.reason}")
    if decision.decision == "ask":
        detail = str(opts.get("text") or "")[:240]
        allowed, message = security_mod.request_permission(
            security_mod.CAT_MODE_ESCALATION,
            "Unified chat: switch from read-only Q&A to edits",
            detail=detail, risk_level="medium",
            reason=decision.reason, key="unified_chat_escalation",
            project_root=str(root or ""))
        if not allowed:
            return ("Permission denied for the switch from read-only Q&A to "
                    f"edits: {message or decision.reason}")
    try:
        cfg._last_intent_route = to_route
    except (AttributeError, TypeError, ValueError) as exc:
        logger.debug("Could not remember escalated intent route: %s", exc)
        pass
    return ""


def _notify_job(job: Job, err: str, cfg, project: str, sid: str) -> None:
    """Finished, failed or budget-stopped run: every notification channel.
    A run the user stopped is not news; the dispatch never raises.

    Privacy (W020): by default only the generic localized status heading is
    sent — never raw error text, the task title, project name or session ID.
    Explicit `notify_detailed` opt-in restores redacted details."""
    if job.kind not in RUN_KINDS or job.cancelled:
        return
    try:
        from .. import notify as notify_mod
        status = str(getattr(job, "terminal_status", "") or "")
        event = ("budget" if "budget exceeded" in err
                 else "failed" if err or status in ("failed", "blocked", "partial")
                 else "done")
        detailed = notify_mod.notifications_detailed(cfg)
        detail = (err or job.title) if detailed else ""
        note = notify_mod.make_notification(
            event, detail,
            session_id=(sid if detailed else ""),
            project=(project if detailed else ""))
        notify_mod.dispatch_async(cfg, note, gui_sink=STATE.notify_gui)
    except _GUI_JOB_ERRORS as exc:
        logger.debug("Could not dispatch job notification: %s", exc)
        pass


def stop_job(force: bool = False) -> bool:
    """Ask the running job to stop cooperatively.

    Stop only sets ``cancel_event`` (which aborts cancellable HTTP/stream I/O
    and any rate-limit pause wait), tells the model client to close its live
    socket, clears the visible rate-limit card, and wakes agent waiters
    (_perm_slots, _answers, review). It NEVER injects an asynchronous
    KeyboardInterrupt into the worker thread, so a multi-file edit, checkpoint
    or WAL write is never interrupted mid-transaction. If a cancelled job stays
    wedged past ``_MANUAL_FORCE_CANCEL_S`` (or ``force`` is True), a subsequent
    Stop detaches the job slot so Stop and the composer never remain disabled.
    """
    now = time.time()
    job = None
    force_target = None
    client = None
    rate_provider = ""
    clear_rate = False
    stop_subagents = None
    with STATE.lock:
        job = STATE.job
        rl = getattr(STATE, "rate_limit", None)
        if (job and job.active) or (STATE.control and STATE.control.fenced):
            for prompt in STATE.prompt_queue:
                prompt["held"] = True
        if isinstance(rl, dict):
            rate_provider = str(rl.get("provider") or "")
        clear_rate = rl is not None
        if job is None or not job.active:
            if clear_rate:
                clear = getattr(STATE, "clear_rate_limit", None)
                if callable(clear):
                    try:
                        clear()
                    except Exception:
                        pass
            job = None
        else:
            if not STATE.ensure_control().fenced:
                STATE.control.submit({"kind": "cancel"})
            if job.cancelled:
                cancelled_at = float(getattr(job, "cancelled_at", 0.0) or 0.0)
                if not force and (not cancelled_at or (now - cancelled_at) < _MANUAL_FORCE_CANCEL_S):
                    return False
                force_target = job
            else:
                force_target = None
                job.cancelled = True
                job.cancelled_at = now
                job.stop_reason = "Stopped by user"
                job.stream_phase = "stopped"
                # WP-91103A: Stop settles every nested subagent card in the
                # same breath, so no card keeps a "running" badge or a live
                # Cancel action while the cancelled run unwinds.
                try:
                    if STATE._reconcile_subagents_locked(
                            job, "interrupted", "cancelled by user"):
                        stop_subagents = [dict(x) for x in job.subagents]
                except Exception:
                    stop_subagents = None
                event = getattr(job, "cancel_event", None)
                if event is not None:
                    try:
                        event.set()
                    except (RuntimeError, ValueError, AttributeError) as exc:
                        logger.debug("Could not signal job cancellation event: %s", exc)
                # W041: wake a parked rate-limit hook immediately; it observes
                # cancel_event and returns False without sending another call.
                wake = getattr(job, "_rate_limit_wake", None)
                if wake is not None:
                    try:
                        wake.set()
                    except (RuntimeError, ValueError, AttributeError):
                        pass
                client = getattr(job, "client", None)
                if client is not None and hasattr(client, "cancel_event"):
                    try:
                        client.cancel_event = event
                    except (AttributeError, TypeError, ValueError) as exc:
                        logger.debug("Could not attach cancellation event to client: %s", exc)
            if clear_rate:
                clear = getattr(STATE, "clear_rate_limit", None)
                if callable(clear):
                    try:
                        clear()
                    except Exception:
                        pass
    if job is None:
        if clear_rate:
            _publish_rate_limit_resume(STATE, rate_provider)
        return False
    _forget_job_cooldown(job)
    if clear_rate:
        _publish_rate_limit_resume(STATE, rate_provider)
    if force_target is not None:
        return STATE.force_end_cancelled_job(force_target)
    try:
        if client is not None:
            client.cancel()
    except (OSError, RuntimeError, ValueError, AttributeError) as exc:
        logger.debug("Client cancellation failed: %s", exc)
    cancel_waiters = getattr(STATE, "cancel_waiters", None)
    if callable(cancel_waiters):
        cancel_waiters("Stopped by user")
    if stop_subagents is not None:
        try:
            STATE.bus.publish("subagent", job=job.id,
                              subagents=[dict(x) for x in stop_subagents])
        except Exception:
            pass
    STATE.bus.publish("job", job=job.id, state="stopping", kind=job.kind,
                      reason=job.stop_reason,
                      internal_boot=job_is_internal_boot(job, STATE))
    return True


# --- wiring a model client to the page ------------------------------------------

_CANCELLED_KINDS = frozenset({"cancelled", "stopped", "partial",
                              "stream", "activity"})


def model_transcript_snapshot(messages) -> list[dict]:
    """The transcript rows safe to feed into the NEXT model turn.

    A Stop leaves the streamed partial assistant row and a cancelled system
    card behind. They are UI evidence, not conversation: including them made
    the next Ask/Task believe a half-finished answer was part of the task.
    """
    out: list[dict] = []
    for m in messages or ():
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "")
        kind = str(m.get("kind") or "").lower()
        if role in ("stream", "activity", "diff"):
            continue
        if kind in _CANCELLED_KINDS:
            continue
        if m.get("cancelled") or m.get("partial") or m.get("job_cancelled"):
            continue
        text = str(m.get("content") or m.get("text") or "").strip()
        if role in ("user", "assistant") and not text:
            continue
        out.append(dict(m))
    return out


def _job_inline_meta(job: Job | None) -> dict:
    """Reasoning + tool-call timeline + subagents snapshot from `job` for
    inline chat cards (E-05 / F-03 / F-11)."""
    if job is None:
        return {}
    out: dict = {}
    with STATE.lock:
        r_text = str(getattr(job, "reasoning_text", "") or "")
        r_ms = int(getattr(job, "reasoning_elapsed_ms", 0) or 0)
        tl = [dict(x) for x in (getattr(job, "tool_timeline", None) or [])[-80:]]
        subs = [dict(x) for x in (getattr(job, "subagents", None) or [])[-32:]]
    if r_text:
        out["reasoning_text"] = r_text
        out["reasoning_ms"] = r_ms
    if tl:
        out["tool_timeline"] = tl
    if subs:
        out["subagents"] = subs
    out.update(_job_budget_meta(job))
    return out


def _budget_abort_stop_reason(*texts) -> str:
    """Canonical stop_reason for an aborted/budget-stopped run.

    Timeout aborts carry the explicit human/API-facing reason
    (``"Timed out: progress_timeout (120s) reached"`` /
    ``"Timed out: max_task_seconds (900s) reached"``) instead of a generic
    classifier or opaque ``"cancelled"``.
    """
    parts = [str(t) for t in texts
             if t is not None and str(t).strip()]
    if not parts:
        return ""
    low = " ".join(parts).lower()
    if "max_total_model_calls" in low:
        return "max_total_model_calls"
    if "max_task_completion_tokens" in low or "output tokens >=" in low:
        return "max_task_completion_tokens"
    if ("progress_timeout" in low or "server_stall" in low
            or "no response or token progress" in low):
        try:
            from ..loop.types import timeout_reason_from_text
            _, msg = timeout_reason_from_text(" ".join(parts))
            if msg:
                return msg
        except Exception:
            pass
        return "Timed out: progress_timeout reached"
    if "max_task_seconds" in low or "wall clock >=" in low:
        try:
            from ..loop.types import timeout_reason_from_text
            _, msg = timeout_reason_from_text(" ".join(parts))
            if msg:
                return msg
        except Exception:
            pass
        return "Timed out: max_task_seconds reached"
    if low.strip().startswith("timed out:"):
        return " ".join(str(parts[0]).split())
    if "budget_stop" in low or "max_minutes" in low \
            or "run_deadline" in low:
        return "budget_stop"
    if _is_budget_refusal_text(low) or "budget_exhausted" in low:
        return "budget_stop"
    return ""


def _parent_task_budget_outcome(job, result, scope) -> tuple[str, bool, bool, str]:
    """Resolve parent run budget attribution, never letting a child stop mask it.

    Returns ``(tr_stop, is_budget_abort, parent_non_budget, detail)``. When the
    parent task itself finished with a concrete non-budget stop/error (e.g. an
    outbound secret prompt), a child subagent's earlier refused ledger attempt
    is not allowed to retag the parent's final outcome as a budget stop.
    """
    last_stop = str(getattr(job, "last_task_stop_reason", "") or "")
    last_err = str(getattr(job, "last_task_error", "") or "")
    tr_term = str(getattr(result, "terminal_error", "") or "")
    tr_stop_reason = str(getattr(result, "stop_reason", "") or "")
    tr_budget = str(getattr(result, "budget_reason", "") or "")
    parent_own_stop = last_stop or tr_stop_reason or tr_term or last_err
    tr_stop = _budget_abort_stop_reason(
        tr_budget, last_stop, tr_term, last_err, tr_stop_reason)
    budget_hit = bool(getattr(result, "budget_hit", False))
    parent_non_budget = bool(parent_own_stop and not tr_stop
                             and not budget_hit)
    if not tr_stop and not parent_non_budget:
        tr_stop = _budget_abort_stop_reason(getattr(job, "stop_reason", ""))
    is_budget_abort = bool(budget_hit or tr_stop)
    detail = ""
    if not parent_non_budget and scope is not None:
        detail = scope.check_refusal(result)
    return tr_stop, is_budget_abort, parent_non_budget, detail


def _finalize_aborted_assistant(target_state, job, *, text: str = "",
                               stop_reason: str = "", feed=None,
                               stats: dict | None = None,
                               extra: dict | None = None) -> int:
    """Persist/finalize the partial assistant turn of a budget-aborted run.

    Reuses an open streamed assistant row when present (upgrading it to role
    `assistant` with real stats/stop_reason) instead of leaving an unmirrored
    stream row or creating a duplicate. Falls back to adding one assistant
    message when no stream is open. Idempotent per job.
    """
    state = target_state or getattr(job, "_state", None) or STATE
    if state is None:
        return 0
    existing_mid = int(getattr(job, "_aborted_assistant_mid", 0) or 0) \
        if job is not None else 0
    if existing_mid:
        try:
            patch = {"stop_reason": str(stop_reason or "").strip()}
            if isinstance(stats, dict) and stats:
                patch["stats"] = stats
            state.set_message(existing_mid, **patch)
        except Exception:
            pass
        return existing_mid
    client = getattr(job, "client", None) if job is not None else None
    if stats is None:
        stats = _usage_stats(client) if client is not None else {}
    if not isinstance(stats, dict):
        stats = {}
    feed = feed if feed is not None else (
        getattr(job, "_feed", None) if job is not None else None)
    fields = dict(extra or {})
    fields.setdefault("kind", "result")
    fields.setdefault("level", "warn")
    if stop_reason:
        fields["stop_reason"] = str(stop_reason)
    fields["stats"] = stats
    if job is not None:
        for key, value in _job_inline_meta(job).items():
            fields.setdefault(key, value)
    mid = 0
    if feed is not None and getattr(feed, "stream_mid", 0):
        try:
            feed_mid = feed.end_stream()
        except Exception:
            feed_mid = int(getattr(feed, "stream_mid", 0) or 0)
        if feed_mid:
            try:
                streamed = state.message_text(feed_mid)
            except Exception:
                streamed = ""
            final_text = str(streamed or "").strip() or str(text or "").strip()
            if final_text:
                fields["text"] = final_text
            try:
                state.set_message(feed_mid, role="assistant", **fields)
                mid = feed_mid
            except Exception:
                mid = 0
    if not mid:
        final_text = str(text or "").strip()
        if not final_text and client is not None:
            try:
                final_text = str(getattr(client, "partial_text", "") or "").strip()
            except Exception:
                final_text = ""
        if not final_text:
            final_text = "Run stopped before completion."
        try:
            msg = state.add_message("assistant", final_text, **fields)
            mid = int((msg or {}).get("id") or 0)
        except Exception:
            mid = 0
    if job is not None and mid:
        try:
            job._aborted_assistant_mid = mid
        except Exception:
            pass
    return mid


def _finalize_user_stopped_assistant(target_state, job) -> int:
    """Persist a stopped user turn's partial assistant row + metrics.

    Mirrors the normal completion turn shape so ``sessions.db`` records the
    partial assistant reply with its real ``tokens_in``/``tokens_out``/
    ``cost_usd`` and ``stop_reason='Stopped by user'``.
    """
    if job is None:
        return 0
    stop_reason = (str(getattr(job, "stop_reason", "") or "").strip()
                   or "Stopped by user")
    client = getattr(job, "client", None)
    stats = _usage_stats(client) if client is not None else {}
    if isinstance(stats, dict) and "cost" in stats \
            and "cost_usd" not in stats:
        try:
            stats["cost_usd"] = float(stats.get("cost") or 0.0)
        except (TypeError, ValueError):
            stats["cost_usd"] = 0.0
    text = ""
    if client is not None:
        try:
            text = str(getattr(client, "partial_text", "") or "")
        except Exception:
            text = ""
    return _finalize_aborted_assistant(
        target_state, job, text=text, stop_reason=stop_reason,
        feed=getattr(job, "_feed", None), stats=stats,
        extra={"kind": "result", "level": "warn", "cancelled": True})


_TOOL_PROTOCOL_ACTIONS = frozenset({
    "read", "write", "edit", "edit_file", "write_file", "delete", "delete_file",
    "move", "rename", "run", "shell", "command", "bash", "grep", "glob", "find",
    "list", "search", "fetch", "finish", "done", "ask", "question", "patch",
    "create", "remove", "inspect", "verify", "test", "tests",
})
_TOOL_WATCH_KEYS = frozenset({
    "tool_calls", "tool", "tool_name", "action", "name",
    "arguments", "parameters", "args", "function",
})
_FENCED_TOOL_XML_RE = re.compile(
    r"```(?:xml|tool|tool_call)?[ \t]*\r?\n\s*(?:"
    r"<(?:[a-z0-9_-]+:)?tool_call\b[^>]*>.*?</(?:[a-z0-9_-]+:)?tool_call>"
    r"|<(?:[a-z0-9_-]+:)?invoke\b[^>]*>.*?</(?:[a-z0-9_-]+:)?invoke>"
    r"|<(?:[a-z0-9_-]+:)?function_calls\b[^>]*>.*?</(?:[a-z0-9_-]+:)?function_calls>"
    r")\s*\r?\n```[ \t]*",
    re.DOTALL | re.IGNORECASE,
)
_TOOL_XML_RE = re.compile(
    r"<(?:[a-z0-9_-]+:)?tool_call\b[^>]*>.*?</(?:[a-z0-9_-]+:)?tool_call>"
    r"|<(?:[a-z0-9_-]+:)?invoke\b[^>]*>.*?</(?:[a-z0-9_-]+:)?invoke>"
    r"|<(?:[a-z0-9_-]+:)?function_calls\b[^>]*>.*?</(?:[a-z0-9_-]+:)?function_calls>"
    r"|<(?:[a-z0-9_-]+:)?(?:tool_call|invoke)\b[^>]*/\s*>"
    r"|<(?:[a-z0-9_-]+:)?(?:tool_call|invoke)\b[^>]*>\s*(?:<function\b|<parameter\b|\{).*$",
    re.DOTALL | re.IGNORECASE,
)
_FIRST_JSON_KEY_RE = re.compile(r'^\{\s*"([^"\\]{1,40})"\s*:')


def _is_tool_protocol_obj(obj) -> bool:
    if isinstance(obj, list):
        return bool(obj) and all(_is_tool_protocol_obj(item) for item in obj)
    if not isinstance(obj, dict):
        return False
    if "tool_calls" in obj and isinstance(obj["tool_calls"], list):
        return True
    tool = obj.get("tool") or obj.get("tool_name")
    if isinstance(tool, str) and tool.strip():
        return True
    action = obj.get("action")
    if isinstance(action, str) and action.strip():
        low_act = action.strip().lower()
        if low_act in _TOOL_PROTOCOL_ACTIONS or any(
            k in obj for k in (
                "file", "path", "rel", "command", "cmd", "args", "arguments",
                "pattern", "query", "summary", "text", "content", "target",
            )
        ):
            return True
    if isinstance(obj.get("name"), str) and obj.get("name").strip() and (
        "arguments" in obj or "parameters" in obj or "args" in obj
    ):
        return True
    if isinstance(obj.get("function"), dict) and "name" in obj["function"]:
        return True
    return False


def _is_tool_protocol_json(raw: str) -> bool:
    s = (raw or "").strip()
    if not s or s[0] not in "{[":
        return False
    try:
        obj = json.loads(s)
    except ValueError:
        return False
    return _is_tool_protocol_obj(obj)


def _find_json_end(text: str, start: int) -> int:
    n = len(text)
    if start >= n:
        return -1
    opener = text[start]
    closer = "}" if opener == "{" else "]" if opener == "[" else ""
    if not closer:
        return -2
    depth = 0
    in_str = False
    escape = False
    i = start
    while i < n:
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    return i + 1
        i += 1
    return -1


def strip_tool_protocol_json(text: str) -> str:
    """Remove raw protocol tool-call JSON / XML envelopes from assistant prose."""
    if not text:
        return ""
    s = _FENCED_TOOL_XML_RE.sub("", str(text))
    s = _TOOL_XML_RE.sub("", s)
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s.startswith("```", i):
            nl = s.find("\n", i + 3)
            if nl != -1:
                lang = s[i + 3:nl].strip().lower()
                if lang in ("", "json", "tool", "tool_call"):
                    close = s.find("\n```", nl)
                    if close != -1:
                        inner = s[nl + 1:close].strip()
                        if _is_tool_protocol_json(inner):
                            end_idx = close + 4
                            while end_idx < n and s[end_idx] in " \t\r\n":
                                end_idx += 1
                            i = end_idx
                            continue
        if s[i] == "{":
            m = _FIRST_JSON_KEY_RE.match(s[i:i + 80])
            if m and m.group(1) in _TOOL_WATCH_KEYS:
                end = _find_json_end(s, i)
                if end > i and _is_tool_protocol_json(s[i:end]):
                    while end < n and s[end] in " \t\r\n":
                        end += 1
                    i = end
                    continue
        out.append(s[i])
        i += 1
    cleaned = "".join(out)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


class _Feed:
    """Routes one job's streamed tokens and lookup steps into the chat."""

    _MAX_BUF = 65_536

    def __init__(self, client, job: Job):
        self.client = client
        self.job = job
        self.stream_mid = 0
        self.stream_site = None
        self.activity_mid = 0
        self._buf = ""

    def _emit_clean(self, text: str) -> None:
        if not text:
            return
        # WP-9103 3A-B2: a force-detached streaming worker that wakes up after
        # a newer job claimed the slot must not append to the newer job's
        # transcript or terminal.
        if not _owns_state(STATE, self.job):
            return
        site = getattr(self.client, "site", "") or "answer"
        if not self.stream_mid or site != self.stream_site:
            msg = STATE.add_message("stream", "", site=site, job=self.job.id)
            self.stream_mid, self.stream_site = msg["id"], site
        STATE.append_message(self.stream_mid, text)
        STATE.term_write(text)

    def _drain(self, *, final: bool = False) -> None:
        while self._buf:
            low_buf = self._buf.lower()
            idx_brace = self._buf.find("{")
            idx_fence = self._buf.find("```")
            idx_xml = min(
                (i for i in (
                    low_buf.find("<tool_call"),
                    low_buf.find("<invoke"),
                    low_buf.find("<function_calls"),
                ) if i >= 0),
                default=-1,
            )
            candidates = [i for i in (idx_brace, idx_fence, idx_xml) if i >= 0]
            if not candidates:
                self._emit_clean(self._buf)
                self._buf = ""
                return
            pos = min(candidates)
            if pos > 0:
                self._emit_clean(self._buf[:pos])
                self._buf = self._buf[pos:]
                low_buf = self._buf.lower()
            # Now self._buf starts with '{', '```', or an XML tool tag.
            xml_close = None
            if low_buf.startswith("<tool_call"):
                xml_close = "</tool_call>"
            elif low_buf.startswith("<invoke"):
                xml_close = "</invoke>"
            elif low_buf.startswith("<function_calls"):
                xml_close = "</function_calls>"
            if xml_close is not None:
                end_xml = low_buf.find(xml_close)
                if end_xml != -1:
                    self._buf = self._buf[end_xml + len(xml_close):].lstrip("\r\n")
                    continue
                if not final and len(self._buf) < self._MAX_BUF:
                    return
                cleaned = _TOOL_XML_RE.sub("", self._buf)
                self._emit_clean(cleaned)
                self._buf = ""
                return
            if self._buf.startswith("```"):
                nl = self._buf.find("\n")
                if nl == -1:
                    if not final and len(self._buf) < 64:
                        return
                    self._emit_clean(self._buf)
                    self._buf = ""
                    return
                lang = self._buf[3:nl].strip().lower()
                if lang not in ("", "json", "tool", "tool_call"):
                    self._emit_clean(self._buf[:nl + 1])
                    self._buf = self._buf[nl + 1:]
                    continue
                after_nl = self._buf[nl + 1:].lstrip()
                if not after_nl:
                    if not final and len(self._buf) < 256:
                        return
                    self._emit_clean(self._buf)
                    self._buf = ""
                    return
                if after_nl[0] not in "{[":
                    self._emit_clean(self._buf[:nl + 1])
                    self._buf = self._buf[nl + 1:]
                    continue
                close = self._buf.find("\n```", nl)
                if close == -1:
                    if not final and len(self._buf) < self._MAX_BUF:
                        return
                    # Final flush: strip if the fenced body is a tool JSON.
                    if _is_tool_protocol_json(after_nl.rstrip("` \r\n")):
                        self._buf = ""
                        return
                    self._emit_clean(self._buf)
                    self._buf = ""
                    return
                inner = self._buf[nl + 1:close].strip()
                if _is_tool_protocol_json(inner):
                    self._buf = self._buf[close + 4:].lstrip("\r\n")
                    continue
                self._emit_clean(self._buf[:close + 4])
                self._buf = self._buf[close + 4:]
                continue
            # Starts with '{'. Wait briefly until first key or non-JSON syntax appears.
            after_brace = self._buf[1:].lstrip()
            if not after_brace:
                if not final and len(self._buf) < 64:
                    return
                self._emit_clean(self._buf)
                self._buf = ""
                return
            if after_brace[0] != '"':
                self._emit_clean(self._buf[0])
                self._buf = self._buf[1:]
                continue
            key_match = _FIRST_JSON_KEY_RE.match(self._buf[:120])
            if key_match is None:
                # Key not yet finished (no ':' yet).
                if not final and ":" not in self._buf[:120] and len(self._buf) < 120:
                    return
                self._emit_clean(self._buf[0])
                self._buf = self._buf[1:]
                continue
            if key_match.group(1) not in _TOOL_WATCH_KEYS:
                self._emit_clean(self._buf[:key_match.end()])
                self._buf = self._buf[key_match.end():]
                continue
            end = _find_json_end(self._buf, 0)
            if end == -1:
                if not final and len(self._buf) < self._MAX_BUF:
                    return
                self._emit_clean(self._buf)
                self._buf = ""
                return
            if end > 0 and _is_tool_protocol_json(self._buf[:end]):
                self._buf = self._buf[end:].lstrip("\r\n")
                continue
            step = end if end > 0 else 1
            self._emit_clean(self._buf[:step])
            self._buf = self._buf[step:]

    def token(self, delta: str) -> None:
        if not delta:
            return
        self._buf += str(delta)
        self._drain(final=False)

    def end_stream(self) -> int:
        self._drain(final=True)
        mid, self.stream_mid, self.stream_site = self.stream_mid, 0, None
        return mid

    def _inline_meta(self) -> dict:
        return _job_inline_meta(self.job)

    def finish(self, text: str = "", **fields):
        """Promote the current stream to the final assistant message.

        The streamed text is the fallback when the engine returns no final
        answer, so a table of tokens already on screen is never replaced by
        an empty bubble. With no stream, a normal assistant message is added.
        """
        meta = self._inline_meta()
        for k, v in meta.items():
            fields.setdefault(k, v)
        mid = self.end_stream()
        text = strip_tool_protocol_json(text or "")
        if mid:
            if not text:
                text = strip_tool_protocol_json(STATE.message_text(mid))
            if text:
                fields["text"] = text
            STATE.set_message(mid, role="assistant", **fields)
            return mid
        if text:
            return STATE.add_message("assistant", text, **fields)["id"]
        return 0

    def activity(self, line: str) -> None:
        if not self.activity_mid:
            msg = STATE.add_message("activity", "", job=self.job.id)
            self.activity_mid = msg["id"]
            STATE.append_message(self.activity_mid, line)
        else:
            STATE.append_message(self.activity_mid, "\n" + line)

    def event(self, kind: str, f: dict) -> None:
        STATE.note_event(kind, f)      # feeds the ACTIVITY & PLAN panel
        if kind == "timeout":
            _sid = str(f.get("session_id") or "").strip()
            _rid = str(getattr(self.job, "run_id", "") or "").strip()
            _is_child = bool(
                f.get("child_id") or f.get("site") == "subagent"
                or (_sid and _rid and _sid != _rid))
            if not _is_child:
                try:
                    from ..loop.types import timeout_stop_message
                    _rc = str(f.get("reason_code") or "").strip().lower()
                    if _rc == "server_stall":
                        _msg = timeout_stop_message(
                            "progress_timeout", f.get("timeout_s"))
                    elif _rc == "max_task_seconds":
                        _msg = timeout_stop_message(
                            "max_task_seconds", f.get("timeout_s"))
                    elif _rc == "run_deadline":
                        _msg = "Timed out: max_task_seconds reached (run deadline)"
                    else:
                        _msg = ""
                    if _msg:
                        self.job._timeout_reason = _msg
                except Exception:
                    pass
        if kind in ("finish", "task_finish"):
            _sid = str(f.get("session_id") or "").strip()
            _rid = str(getattr(self.job, "run_id", "") or "").strip()
            _is_child = bool(
                _sid and _rid and _sid != _rid)
            if not _is_child:
                try:
                    from ..loop.types import timeout_stop_info
                    _cfg = getattr(getattr(self, "client", None), "cfg", None) \
                        or getattr(self.job, "cfg", None)
                    _pref = str(getattr(self.job, "_timeout_reason", "") or "")
                    _t_reason, _t_msg = timeout_stop_info(
                        str(f.get("stop_reason") or ""),
                        str(f.get("error") or ""),
                        cfg=_cfg, preferred=_pref)
                    if _t_reason:
                        f["stop_reason"] = _t_msg or _t_reason
                        if f.get("error") or _pref:
                            f["error"] = _t_msg or _t_reason
                        try:
                            self.job._timeout_reason = _t_msg or _t_reason
                            self.job.last_task_stop_reason = (
                                _t_msg or _t_reason)
                            self.job.last_task_error = _t_msg or _t_reason
                        except Exception:
                            pass
                except Exception:
                    pass
        if kind in ("subagent_start", "subagent_step",
                    "subagent_finished", "subagent_failed"):
            try:
                update_live_telemetry_event(STATE, kind, f, job=self.job)
                publish_live_telemetry(STATE, job=self.job)
            except Exception:
                pass
        if kind in ("plan_updated", "plan_archived"):
            # A live checklist change: render it now (the page also polls
            # /api/state, but the event lands the instant the box changes).
            STATE.bus.publish("plan", path=str(f.get("path") or ""),
                              reason=str(f.get("reason") or kind))
            return
        if kind == "loop_selected":
            # WP-9801: forward the engine's canonical loop decision to the
            # browser bus so the live run-header pill/tooltip and the open
            # Trace Inspector update immediately. The JSONL sink still gets
            # the full event; here only the fields the UI needs are published,
            # scrubbed defensively just like the event log.
            from .. import safety
            mode = safety.scrub(
                str(f.get("mode") or f.get("selected_loop") or ""))[:60]
            selected = safety.scrub(
                str(f.get("selected_loop") or mode))[:60]
            rationale = safety.scrub(
                str(f.get("rationale") or ""))[:500]
            fallback_from = safety.scrub(
                str(f.get("fallback_from") or ""))[:60]
            STATE.bus.publish(
                "loop_selected",
                mode=mode or selected,
                selected_loop=selected or mode,
                rationale=rationale,
                override_applied=bool(f.get("override_applied")),
                fallback_from=fallback_from,
            )
            return
        if kind == "step":
            self.activity(f"{f.get('n', '?')}. {f.get('action', '')} "
                          f"{f.get('detail', '')}".rstrip())
        elif kind == "interleaved_turn":
            self.activity(f"turn {f.get('turn', '?')}: "
                          f"{len(f.get('calls') or [])} tool call(s)")
        elif kind == "tool_call":
            self.activity(f"-> {f.get('name', '?')}")
        elif kind == "tool_result":
            self.activity(f"<- {f.get('name', '?')} "
                          f"({'ok' if f.get('ok') else 'FAILED'}, "
                          f"{f.get('chars', 0)} chars)")
        elif kind == "edit_staged":
            verb = "applied" if f.get("applied") else "staged"
            self.activity(f"edit {verb}: {f.get('file', '?')} "
                          f"(+{f.get('added', 0)}/-{f.get('removed', 0)})")
        elif kind == "gate_error":
            self.activity(f"gate error ({f.get('gate', '?')}): "
                          f"{f.get('file', '?')} -- {f.get('message', '')}")
        elif kind in ("finish", "task_finish"):
            self.activity(f"interleaved finish: "
                          f"{'ok' if f.get('ok') else 'not ok'} "
                          f"({f.get('stop_reason', '')}, "
                          f"{f.get('turns', 0)} turns, "
                          f"{f.get('tool_calls', 0)} tool calls)")
        elif kind == "budget_stop":
            reason = str(f.get("reason_code") or f.get("reason") or "").strip()
            is_child_event = bool(
                f.get("_child_session") or f.get("child_id")
                or f.get("parent_session_id")
                or (f.get("site") == "subagent"))
            sid = str(f.get("session_id") or "").strip()
            run_id = str(getattr(self.job, "run_id", "") or "").strip()
            if sid and run_id and sid != run_id:
                is_child_event = True
            if (self.job is not None and not is_child_event
                    and not self.job.stop_reason):
                try:
                    self.job.stop_reason = reason or "budget_stop"
                except (AttributeError, TypeError, ValueError):
                    pass
            self.activity("budget stop: " + (reason or "budget_stop"))
        elif kind == "recovery":
            self.activity(f"recovery: {f.get('signal', '')}")
        elif kind == "steer":
            note = str(f.get("note") or f.get("text") or "").strip()
            if note and _owns_state(STATE, self.job):
                # R03: steering accepted on the control plane used to be
                # consumed without ever reaching the transcript. Publish the
                # delivered note as a user/steer message (or mark the queued
                # /api/steer entry delivered) so consumed != delivered is
                # visible in the chat.
                existing = None
                with STATE.lock:
                    for m in reversed(STATE.messages):
                        if (m.get("role") == "user"
                                and m.get("kind") == "steer"
                                and str(m.get("text") or "").strip() == note[:4000]
                                and not m.get("delivered")):
                            existing = m["id"]
                            break
                if existing is not None:
                    STATE.set_message(existing, delivered=True)
                else:
                    STATE.add_message("user", note[:4000], kind="steer",
                                      delivered=True, job=self.job.id)
            self.activity("your note was delivered to the model")
        elif kind == "fold":
            self.activity("context folded to stay inside the window")
        elif kind == "degrade":
            self.activity("degraded: " + "; ".join(map(str, f.get("notices", []))))
        elif kind == "tests":
            self.activity(f"tests: {'passed' if f.get('ok') else 'failed'}")
        elif kind == "specialist_routed":
            self.activity(f"specialist router: {f.get('profile', '?')} "
                          f"({f.get('model', '?')}) for "
                          f"'{f.get('specialty', '?')}'")
        elif kind == "hybrid_stage":
            self.activity(str(f.get("label") or
                              f"Hybrid Stage {f.get('stage', '?')}: "
                              f"{f.get('model', '?')}"))
        elif kind == "arena_stage":
            phase = str(f.get("phase") or "")
            if phase == "start":
                self.activity(str(f.get("label") or
                                  f"Arena {f.get('side', '?')}: "
                                  f"{f.get('model', '?')}"))
            elif phase == "done":
                self.activity(
                    f"arena {str(f.get('side', '?')).upper()} finished: "
                    f"{'edits landed' if f.get('ok') else 'no edits'} "
                    f"({f.get('files_changed', 0)} file(s), "
                    f"{f.get('elapsed_sec', 0)}s)")
            elif phase in ("arena_start", "arena_done"):
                self.activity(str(f.get("label") or "arena"))
        elif kind == "model_swap":
            self.activity(f"model swap: {f.get('unloaded') or '-'} -> "
                          f"{f.get('loaded', '?')} ({f.get('elapsed_s', 0)}s)")
        elif kind == "call":
            live_tel = live_telemetry_snapshot(STATE, self.job)
            STATE.bus.publish("usage", usage=STATE.usage_snapshot(),
                              live_telemetry=live_tel)
        elif kind == "rate_limit_resume":
            # WP-9105 5C: the in-place cooldown finished and the call resumed;
            # clear the card immediately (not only when the whole job ends).
            _clear_state_run_grants(STATE)
            reval = getattr(STATE, "revalidate_policy_grants", None)
            if callable(reval):
                try:
                    reval()
                except Exception:
                    pass
            clear = getattr(STATE, "clear_rate_limit", None)
            if callable(clear):
                try:
                    clear()
                except Exception:
                    pass
            STATE.bus.publish("rate_limit_resume")
        elif kind == "rate_limit":
            # Live in-place cooldown (5A): mirror the countdown into STATE so
            # /api/state & /api/snapshot carry the same card a reload would
            # rebuild, and forward the typed event to the page for the live
            # tick. `phase == "waiting"` events arrive once per 0.25s slice.
            _clear_state_run_grants(STATE)
            fields = {
                "provider": str(f.get("provider") or ""),
                "reset_at": float(f.get("reset_at") or 0.0),
                "retry_after_s": float(f.get("retry_after_s") or 0.0),
                "auto_resume": bool(
                    getattr(STATE.cfg, "auto_resume_rate_limits", False)),
                "job_id": self.job.id,
                "credential_id": str(f.get("credential_id") or ""),
                "hard_quota": bool(f.get("hard_quota")),
            }
            setter = getattr(STATE, "set_rate_limit", None)
            if callable(setter):
                try:
                    setter(fields)
                except Exception:
                    pass
            STATE.bus.publish("rate_limit", **fields)
        elif kind == "complex_auto":
            self.activity(str(f.get("text") or
                              "Auto-enabled Complex scaffolding."))
        elif kind == "security_redacted":
            # Auto-redaction happened inside the LLM transport: surface the
            # notification in the page, never the raw secret.
            message = str(f.get("message") or
                          "Auto-redacted secrets before sending.")
            self.activity("[security] " + message)
            STATE.bus.publish("security", message=message)
        elif kind == "security_notice":
            # A post-run scan found something: the banner refreshes from
            # /api/state (the cache was invalidated by the scan).
            STATE.bus.publish("security",
                              message=str(f.get("message") or ""))


@contextmanager
def session(p: SimpleNamespace, job: Job, *, interactive: bool, lock: bool,
            target_state=None):
    """Attach the page to a client/config for the length of one job.

    `target_state` is the `State` this job was spawned on (defaults to the
    current `STATE`). It gates the teardown so a force-detached worker that
    unwinds after a newer job claimed the slot never releases the newer job's
    workspace lock nor restores the shared client/agent/cfg it no longer owns.
    """
    target_state = (target_state if target_state is not None
                    else getattr(job, "_state", STATE))
    if target_state is not None and hasattr(target_state, "_resolve"):
        try:
            target_state = target_state._resolve()
        except Exception:
            pass
    cfg, client, root = p.cfg, p.client, p.root
    if cfg is not None and cfg is STATE.cfg:
        cfg = session_ctx.clone_config(cfg)
        p.cfg = cfg
    # WP-8102: isolate the shared client per job so concurrent tabs never
    # clobber each other's cancel_event / cfg / stream_callback.
    client = _isolated_client(client, cfg)
    if client is None:
        # A project root adopted before `open_project`'s config validation
        # (e.g. `pedacito gui --project` with missing vram_gb) has no loaded
        # cfg/client. Surface the loader's actionable ConfigError, never a raw
        # AttributeError on `client.stream_callback`.
        if cfg is None and root is not None:
            detail = _project_config_error(
                root, getattr(p, "args", None),
                getattr(target_state, "profile_request", ""))
        elif cfg is None:
            detail = "No model configuration is loaded. Open a project first."
        else:
            detail = ("No model client is loaded for this job. Fix the model "
                      "configuration (or run `pedacito config --setup`) and "
                      "reopen the project.")
        raise ConfigError(detail)
    p.client = client
    sess = session_ctx.current_session()
    if sess is not None:
        with sess._lock:
            sess.cfg = cfg
            sess.root = Path(root) if root is not None else None
            sess.client = client
    job.client = client
    feed = _Feed(client, job)
    try:
        job._feed = feed
    except (AttributeError, TypeError, ValueError):
        pass
    saved_cb, saved_echo = client.stream_callback, client.echo_stream
    saved_cancel = getattr(client, "cancel_event", _MISSING)
    saved_client_cfg = getattr(client, "cfg", _MISSING)
    agent = getattr(p, "agent", None)
    saved_agent_cfg = getattr(agent, "cfg", _MISSING) if agent is not None else _MISSING
    saved_agent_client = (getattr(agent, "client", _MISSING)
                          if agent is not None else _MISSING)
    saved_agent_events = (getattr(agent, "events", _MISSING)
                          if agent is not None else _MISSING)
    try:
        client.cancel_event = job.cancel_event
    except (AttributeError, TypeError, ValueError) as exc:
        logger.debug("Could not attach job cancellation event: %s", exc)
        pass
    if cfg is not None:
        if saved_client_cfg is not _MISSING:
            try:
                _adopt_client_cfg(client, cfg)
            except (AttributeError, TypeError, ValueError) as exc:
                logger.debug("Could not attach job config to client: %s", exc)
                pass
        if agent is not None and saved_agent_cfg is not _MISSING:
            try:
                agent.cfg = cfg
            except (AttributeError, TypeError, ValueError) as exc:
                logger.debug("Could not attach config to agent: %s", exc)
                pass
    # WP-8102: the agent's answer step reads `agent.client` (not the passed
    # client), so re-point it at the per-job client for this run or the shared
    # agent would stream/cancel through the shared STATE.client.
    if agent is not None and saved_agent_client is not _MISSING:
        try:
            agent.client = client
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("Could not attach job client to agent: %s", exc)
            pass
    client.stream_callback = feed.token
    elog = events_mod.get(root, cfg)
    # WP-9704: bind the shared Agent's event sink to THIS run's log/bus for
    # every turn (a stale adapter from the previous run would otherwise emit
    # that run's session_id into this run's finish event).
    if agent is not None:
        try:
            agent.events = elog
        except (AttributeError, TypeError, ValueError):
            pass
    bus = sess.event_bus if sess is not None else None
    bus_listener = None
    if bus is not None and hasattr(bus, "add_listener"):
        def _on_bus_event(env) -> None:
            payload = env.payload
            run_id = str(getattr(job, "run_id", "") or "")
            if (env.kind == "budget_stop" and run_id
                    and str(env.session_id) != run_id):
                payload = dict(payload or {})
                payload["_child_session"] = True
            feed.event(env.kind, payload)

        bus_listener = _on_bus_event
        bus.add_listener(bus_listener)
    else:
        elog.listeners.append(feed.event)
    # Route per-call usage AND the pre-request heartbeat into the event log
    # (the scratchpad Ask has no agent to attach its own client). A New
    # preview's target does not exist yet: emitting into its EventLog would
    # create the very folder the preview promised not to touch, so attach
    # only for a real workspace (root None is the diskless scratchpad log).
    if root is None or Path(root).is_dir():
        events_mod.attach(client, elog)
    # H3: keep the pre-request heartbeat on the SSE bus (the pulsing indicator)
    # but do not write a 0-token `llm_start` span into the JSONL trace -- the
    # `call` event already carries the real tokens/cache/cost.
    if bus is not None and hasattr(client, "on_start"):
        def _on_start_heartbeat(info):
            try:
                bus.emit("llm_start", **info)
            except Exception:
                pass
        client.on_start = _on_start_heartbeat
    held = False
    had = {k: cfg.__dict__.get(k, _MISSING)
           for k in ("_steer", "_interactive", "_ask_user", "_cancel_event",
                     "_gui_job_run")}
    cfg._cancel_event = job.cancel_event
    # WP-9704: mark GUI engine events so per-task interleaved finish markers
    # are emitted as task_finish and the single terminal `finish` is owned by
    # the job (exactly one run_start/finish pair per GUI run_id).
    cfg._gui_job_run = job
    saved_gui_pause_hook = _MISSING
    saved_auto_resume = _MISSING
    saved_client_pause_hook = _MISSING
    saved_inline_auth = _MISSING
    gui_pause_hook = None
    if cfg is not None:
        user_auto = _rate_limit_auto_enabled(target_state, job, cfg)
        try:
            job._rate_limit_user_auto = user_auto
        except Exception:
            pass
        saved_gui_pause_hook = cfg.__dict__.get(
            "_rate_limit_pause_hook", _MISSING)
        saved_auto_resume = getattr(
            cfg, "auto_resume_rate_limits", _MISSING)
        gui_pause_hook = _make_rate_limit_pause_hook(target_state, job, cfg)
        try:
            cfg._rate_limit_pause_hook = gui_pause_hook
            # W041: the GUI hook parks/resumes long cooldowns cooperatively and
            # reads the live user preference itself, so the client must always
            # reach the hook (auto-resume off still parks until toggled on/Stop).
            cfg.auto_resume_rate_limits = True
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("Could not install GUI rate-limit pause hook: %s", exc)
            pass
    if client is not None and gui_pause_hook is not None:
        saved_client_pause_hook = getattr(
            client, "_rate_limit_pause_hook", _MISSING)
        try:
            client._rate_limit_pause_hook = gui_pause_hook
        except (AttributeError, TypeError, ValueError):
            pass
        saved_inline_auth = getattr(
            client, "_in_place_wait_authorized", _MISSING)
        if callable(saved_inline_auth):
            def _gui_no_inline_rate_wait(_retry_after_s):
                return False
            try:
                client._in_place_wait_authorized = _gui_no_inline_rate_wait
            except (AttributeError, TypeError, ValueError):
                saved_inline_auth = _MISSING
    if interactive:
        cfg._interactive = True
        cfg._ask_user = STATE.ask_user
    if hasattr(job, "control"):
        cfg._steer = steering.ControlInbox(
            job.control, STATE.steer_queue, job.cancel_event)
    elif interactive and cfg.allow_steering:
        cfg._steer = STATE.steer_queue
    try:
        if lock:
            try:
                owner = workspace.acquire_lock(root, return_owner=True)
                held = True
                job.lock_owner = owner
                job.lock_root = root
            except workspace.ProjectBusy as e:
                raise ConfigError(str(e)) from e
        yield feed
    finally:
        def _restore_session() -> None:
            client.stream_callback, client.echo_stream = saved_cb, saved_echo
            try:
                if saved_cancel is _MISSING:
                    if hasattr(client, "cancel_event"):
                        delattr(client, "cancel_event")
                else:
                    client.cancel_event = saved_cancel
            except _GUI_JOB_ERRORS as exc:
                logger.debug("Could not restore client cancellation state: %s", exc)
                pass
            if saved_client_cfg is not _MISSING:
                try:
                    _adopt_client_cfg(client, saved_client_cfg)
                except (AttributeError, TypeError, ValueError) as exc:
                    logger.debug("Could not restore client config: %s", exc)
                    pass
            if agent is not None and saved_agent_cfg is not _MISSING:
                try:
                    agent.cfg = saved_agent_cfg
                except (AttributeError, TypeError, ValueError) as exc:
                    logger.debug("Could not restore agent config: %s", exc)
                    pass
            if agent is not None and saved_agent_client is not _MISSING:
                try:
                    agent.client = saved_agent_client
                except (AttributeError, TypeError, ValueError) as exc:
                    logger.debug("Could not restore agent client: %s", exc)
                    pass
            if agent is not None and saved_agent_events is not _MISSING:
                try:
                    agent.events = saved_agent_events
                except (AttributeError, TypeError, ValueError):
                    pass
            for k, v in had.items():
                if v is _MISSING:
                    cfg.__dict__.pop(k, None)
                else:
                    cfg.__dict__[k] = v
            if saved_gui_pause_hook is _MISSING:
                cfg.__dict__.pop("_rate_limit_pause_hook", None)
            else:
                try:
                    cfg._rate_limit_pause_hook = saved_gui_pause_hook
                except (AttributeError, TypeError, ValueError):
                    pass
            if saved_auto_resume is not _MISSING:
                try:
                    cfg.auto_resume_rate_limits = saved_auto_resume
                except (AttributeError, TypeError, ValueError):
                    pass
            if client is not None:
                if saved_client_pause_hook is _MISSING:
                    try:
                        delattr(client, "_rate_limit_pause_hook")
                    except (AttributeError, TypeError):
                        pass
                else:
                    try:
                        client._rate_limit_pause_hook = saved_client_pause_hook
                    except (AttributeError, TypeError, ValueError):
                        pass
                if saved_inline_auth is not _MISSING:
                    try:
                        client._in_place_wait_authorized = saved_inline_auth
                    except (AttributeError, TypeError, ValueError):
                        pass

        # Always detach this job's event listener, even for a detached
        # worker: the shared `_NULL` EventLog (log_events=False / root None)
        # is process-global, so a leaked feed would keep feeding a newer job's
        # STATE with this run's subagent events.
        if bus is not None and bus_listener is not None:
            try:
                bus.remove_listener(bus_listener)
            except Exception:
                pass
        else:
            try:
                elog.listeners.remove(feed.event)
            except ValueError:
                pass
        owns = _owns_state(target_state, job)
        if owns:
            _uninterruptible(_restore_session)
        # WP-8102 (F11): release the per-job client's transport session so a
        # long-lived GUI never leaks socket pools. Never touches STATE.client.
        _uninterruptible(_close_client, client)
        # A detached worker (job A) must never release a lock owned by a newer
        # job (B) running on the same root. Atomically pop THIS job's exact
        # `LockOwner` token: either this worker releases it here, or
        # `force_end_cancelled_job()` already did on the HTTP thread -- never
        # both, and never Job B's distinct token.
        if held:
            with target_state.lock:
                owner = job.lock_owner
                lock_root = job.lock_root
                job.lock_owner = None
                job.lock_root = None
            if owner is not None and lock_root is not None:
                _uninterruptible(workspace.release_lock, lock_root, owner=owner)


_MISSING = object()


def _close_client(client) -> None:
    """Best-effort close of a per-job client (release its transport session and
    any in-flight response). Works for the real ``LLMClient`` (which has a
    ``close()``) and for test doubles that only expose a ``_session``."""
    if client is None:
        return
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except _GUI_JOB_ERRORS as exc:
            logger.debug("Could not close streaming event source: %s", exc)
            pass
        return
    sess = getattr(client, "_session", None)
    if sess is not None:
        try:
            sess.close()
        except _GUI_JOB_ERRORS as exc:
            logger.debug("Could not close session store: %s", exc)
            pass


def _isolated_client(client, cfg=None):
    """WP-8102: a per-job client instance.

    Concurrent tabs share one ``STATE.client``; mutating its ``cancel_event``,
    ``cfg`` and ``stream_callback`` for one job clobbered a sibling tab's job.
    Constructing a fresh instance of the same class (passing the run's config)
    isolates every run-scoped slot, and keeps a test double that tracks
    instances in ``__init__`` working. Falls back to a shallow copy (with its
    own ``_cancel`` token and run-scoped slots) when the class cannot be
    constructed from a bare config."""
    if client is None:
        return None
    cfg = cfg if cfg is not None else getattr(client, "cfg", None)
    try:
        return type(client)(cfg)
    except (TypeError, RuntimeError, AttributeError) as exc:
        logger.debug("Could not construct isolated LLM client: %s", exc)
        c = copy.copy(client)
        c._cancel = threading.Event()
        c._active_response = None
        c._active_reservation = None
        c.cancel_event = None
        c.stream_callback = None
        return c


def _project_config_error(root, args=None, profile: str = "") -> str:
    """Actionable ConfigError text for a project root whose cfg never loaded.

    Prefer the failure `open_project` already recorded; otherwise re-run the
    same CLI config load so a stale root still reports the real diagnostics
    (for example the mandatory `vram_gb` requirement)."""
    with STATE.lock:
        recorded = str(getattr(STATE, "_config_error", "") or "")
    if recorded:
        return recorded
    probe_args = args if args is not None else args_for(
        str(root), str(profile or "") or None)
    try:
        cli_mod._config(probe_args)
    except ConfigError as exc:
        return str(exc)
    except _GUI_JOB_ERRORS as exc:
        return f"Could not load the project configuration: {exc}"
    return ("The project configuration is not loaded. Fix the configuration "
            "error (or run `pedacito config --setup`) and reopen the project.")


def _project(need_index: bool = True) -> SimpleNamespace:
    """A snapshot of the open project's pieces for a worker to use unlocked.

    `cfg` is cloned per run so run-scoped attributes (`_cancel_event`,
    `_steer`, `_pinned_refs`, `hybrid_routing`, `max_steps`, etc.) never
    mutate the shared project config or sibling sessions."""
    with STATE.lock:
        if STATE.root is None:
            raise ConfigError("Open a project first.")
        root, args = STATE.root, STATE.args
        profile = str(getattr(STATE, "profile_request", "") or "")
        raw_cfg, raw_client = STATE.cfg, STATE.client
        config_error = str(getattr(STATE, "_config_error", "") or "")
    if raw_cfg is not None and not config_error:
        # Resolve `.idx`/`.agent` outside STATE.lock: the properties may
        # trigger the lazy loader (which takes `_lazy_index_lock`).
        idx = STATE.idx
        agent = STATE.agent
        if need_index and agent is None:
            raise ConfigError("This project has no index yet -- build it "
                              "first (the banner in the chat has a button).")
        cfg = session_ctx.clone_config(raw_cfg)
        override = getattr(STATE, "thinking_override", None)
        if override is not None:
            apply_thinking_override(cfg, override)
        return SimpleNamespace(root=root, args=args,
                               cfg=cfg,
                               client=raw_client, idx=idx,
                               agent=agent)
    # Root was adopted but open_project's config load failed: re-propagate the
    # actionable ConfigError instead of handing a None cfg/client downstream
    # (R03: raw NoneType.stream_callback AttributeError in index build).
    raise ConfigError(_project_config_error(root, args, profile))


def _global_project(profile: str = "") -> SimpleNamespace:
    """A model-only workspace for Ask with no project open.

    The question is answered directly by `LLMClient(cfg)` on the selected
    global profile; there is no index and no project root, and nothing is
    written. The header reports it as the scratchpad."""
    cfg = session_ctx.clone_config(STATE.global_config(profile=profile or None))
    with STATE.lock:
        override = getattr(STATE, "thinking_override", None)
    if override is not None:
        apply_thinking_override(cfg, override)
    return SimpleNamespace(root=None, args=None, cfg=cfg,
                           client=LLMClient(cfg), idx=None, agent=None)


def _push_hardware() -> None:
    """Push a fresh RAM/VRAM snapshot to the topbar chip over SSE.

    Evictions and finished jobs change memory outside the badge's polling
    cycle; the lightweight "hardware" event lets the chip follow live during
    model switches without a page refresh. Best-effort: a failed read must
    never disturb the job itself."""
    try:
        from .. import profiler
        STATE.bus.publish("hardware",
                          memory=profiler.snapshot(use_cache=False))
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        logger.debug("Could not publish hardware profile: %s", exc)
        pass


def _evict_other_servers(cfg) -> None:
    """Unload models resident on OTHER local servers before a run, and evict
    conflicting residents on the SAME Lemonade server (an image model left
    holding VRAM when an LLM is about to load, or vice versa).

    The handshake is a no-op with one server, with `auto_evict_servers` off,
    or when every other server is asleep. It runs in the job's worker thread,
    so a slow unload never blocks the page."""
    if _budget_active(cfg):
        # WP-9208-B2: a budgeted/strict run must not make pre-budget server
        # probes before its own ledger-bound calls; skip eviction handshake.
        return
    try:
        from .. import servers
        result = servers.evict_other_local_servers(
            getattr(cfg, "active_profile", "") or cfg.base_url, cfg)
        # A multi-model Lemonade server may hold an image model resident from a
        # previous probe; evict it before this run loads a different model.
        servers.evict_conflicting_same_server_models(
            cfg.base_url, cfg.model, cfg)
        # The freed VRAM/RAM must reach the topbar chip right away.
        _push_hardware()
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        logger.debug("Could not publish resource-release result: %s", exc)
        return
    evicted = [r for r in result.get("evicted", []) if r]
    if evicted:
        names = ", ".join(str(r.get("server") or r.get("base_url") or "?")
                          for r in evicted)
        STATE.add_message(
            "system", f"Unloaded {names} from another local server so this "
                      "run can use the VRAM/RAM.", kind="servers")


def _swap_index(idx) -> None:
    with STATE.lock:
        STATE.idx = idx
        STATE.index_gen += 1
        agent = STATE._agent  # raw read: never resolve lazy index under lock
    if agent is not None:
        agent.index = idx
    STATE.apply_index(idx)


def _refresh_index(p: SimpleNamespace) -> None:
    """Bring the index in line with disk after a job that wrote many files."""
    idx = cli_mod._refresh(STATE.idx or p.idx, p.args, p.cfg, p.root,
                           verbose=False)
    _swap_index(idx)


def _ensure_index(job: Job) -> None:
    """Zero-friction runs: a Task or Auto started in an unindexed workspace
    builds the index on demand instead of refusing with "build it first".
    Quick (no summaries -- that stays an explicit action), and an empty
    folder is fine: 0 files is a valid index the run can populate."""
    with STATE.lock:
        if STATE.root is None:
            raise ConfigError("Open a project first.")
    if STATE.agent is not None:  # resolve lazy index outside STATE.lock
        return
    build_index(job, summarise=False)


def _prose(reply: str) -> str:
    """The model's reply without its search/replace blocks or tool JSON/XML."""
    text = _EDIT_BLOCK_RE.sub("", reply or "")
    text = _FENCED_TOOL_XML_RE.sub("", text)
    text = _TOOL_XML_RE.sub("", text)
    text = strip_tool_protocol_json(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _is_image_item(a) -> bool:
    if not isinstance(a, dict):
        return False
    return (
        a.get("kind") == "image"
        or str(a.get("mime") or "").lower().startswith("image/")
        or (bool(a.get("data_b64") or a.get("data_url")) and "text" not in a)
    )


def _attachment_summary(a: dict) -> dict:
    """Lightweight attachment metadata for saved chat history (never raw base64)."""
    if _is_image_item(a):
        out: dict = {
            "name": str(a.get("name") or "image"),
            "kind": "image",
            "mime": str(a.get("mime") or "image/png"),
            "width": int(a.get("width") or 0),
            "height": int(a.get("height") or 0),
            "bytes": int(a.get("bytes") or 0),
        }
        thumb = a.get("thumb")
        if isinstance(thumb, str) and thumb.startswith("data:image/") and len(thumb) <= 40_000:
            out["thumb"] = thumb
        return out
    return {"name": str(a.get("name", "")), "chars": len(str(a.get("text", "")))}


def _extract_images(opts: dict) -> list[dict]:
    """Return validated image attachments from `opts['images']` (or fallback from
    `opts['attachments']` if called directly without server pre-splitting)."""
    from .. import imagegen as imagegen_mod

    imgs = list(opts.get("images") or ())
    if imgs:
        return imgs
    raw = [a for a in (opts.get("attachments") or ()) if _is_image_item(a)]
    if not raw:
        return []
    return imagegen_mod.normalize_image_attachments(raw)


def inspect_text_attachments(text: str, attachments: list | None, *,
                             max_chars: int = MAX_TEXT_CHARS) -> dict:
    """Measure combined prompt + text attachments before sending (P2).

    Returns exact char/line counts, whether clipping would occur, the exact
    retained range (`retained_chars`, `retained_lines`), and per-attachment
    clipping status so callers never silently clip oversized inputs.
    """
    typed = (text or "").strip()
    parts: list[tuple[str, str]] = []
    if typed:
        parts.append(("(prompt)", typed))
    for a in attachments or []:
        if not isinstance(a, dict) or _is_image_item(a):
            continue
        name = str(a.get("name") or "attachment")
        body = str(a.get("text") or "").strip()
        if body:
            parts.append((name, f"--- attached file: {name} ---\n{body}"))
    combined = "\n\n".join(body for _name, body in parts)
    total_chars = len(combined)
    total_lines = combined.count("\n") + 1 if combined else 0
    exceeds = total_chars > max_chars

    clipped_files: list[dict] = []
    cursor = 0
    for idx_part, (name, body) in enumerate(parts):
        if idx_part > 0:
            cursor += 2  # "\n\n"
        start = cursor
        end = start + len(body)
        cursor = end
        if name == "(prompt)":
            continue
        kept_end = min(end, max_chars)
        kept = max(0, kept_end - start)
        if kept < len(body):
            clipped_files.append({
                "name": name,
                "total_chars": len(body),
                "retained_chars": kept,
                "omitted_chars": len(body) - kept,
                "omitted_completely": kept == 0,
            })

    retained_prefix = combined[:max_chars] if exceeds else combined
    return {
        "combined": combined,
        "total_chars": total_chars,
        "total_lines": total_lines,
        "max_chars": max_chars,
        "exceeds": exceeds,
        "retained_chars": len(retained_prefix),
        "retained_lines": (retained_prefix.count("\n") + 1
                           if retained_prefix else 0),
        "omitted_chars": max(0, total_chars - len(retained_prefix)),
        "omitted_lines": max(
            0, total_lines - (retained_prefix.count("\n") + 1
                              if retained_prefix else 0)),
        "clipped_files": clipped_files,
    }


def compose(text: str, attachments: list | None, *,
            allow_truncate: bool = False,
            max_chars: int = MAX_TEXT_CHARS) -> str:
    """The typed text plus any attached text files, with P2 size honesty.

    Never silently clips oversized attachments after submission: when combined
    text exceeds `max_chars`, raises `ConfigError` disclosing the exact
    retained range and affected files unless `allow_truncate=True` was
    explicitly confirmed. When truncation is explicitly confirmed, appends an
    unmistakable retained-range disclosure to the prompt so the model never
    computes whole-dataset answers from a clipped prefix.
    """
    info = inspect_text_attachments(text, attachments, max_chars=max_chars)
    out = info["combined"]
    if not info["exceeds"]:
        return out

    affected = ", ".join(f["name"] for f in info["clipped_files"]) or "input"
    if not allow_truncate:
        raise ConfigError(
            f"Combined text/attachments ({info['total_chars']:,} chars, "
            f"{info['total_lines']:,} lines) exceed the {max_chars:,}-character "
            f"inline limit (affected: {affected}). Only chars 1-"
            f"{info['retained_chars']:,} (lines 1-{info['retained_lines']:,} "
            f"of {info['total_lines']:,}) would be retained, omitting "
            f"{info['omitted_chars']:,} chars. Refusing silent truncation so "
            "whole-file/whole-dataset conclusions are never computed from a "
            "clipped prefix: narrow the input, reference the full local file "
            "on disk for exact analysis, or explicitly confirm truncation "
            "(allow_truncate=True)."
        )

    # Explicitly confirmed lossy send: cut on a clean line boundary and append
    # an explicit retained-range banner visible to both user and model.
    banner_reserve = 260
    keep_limit = max(200, max_chars - banner_reserve)
    clipped = out[:keep_limit]
    nl = clipped.rfind("\n")
    if nl > keep_limit // 2:
        clipped = clipped[:nl]
    kept_chars = len(clipped)
    kept_lines = clipped.count("\n") + 1 if clipped else 0
    omitted_chars = max(0, info["total_chars"] - kept_chars)
    omitted_lines = max(0, info["total_lines"] - kept_lines)
    notice = (
        f"[ATTACHMENT TRUNCATED: kept chars 1-{kept_chars:,} "
        f"(lines 1-{kept_lines:,} of {info['total_lines']:,}; omitted "
        f"{omitted_chars:,} chars / {omitted_lines:,} lines; affected: "
        f"{affected}). Do NOT treat this prefix as the complete file or "
        "compute whole-dataset totals from it.]"
    )
    STATE.add_message("system", notice)
    return clipped + "\n\n" + notice


def _echo_user(mode: str, text: str, attachments: list | None,
               opts: dict | None = None, images: list | None = None,
               job: Job | None = None) -> str:
    """Record the user prompt once and return its canonical turn ID (LH1)."""
    from .. import conversation_ctx as conv_ctx_mod

    if opts is not None and opts.get("_echoed"):
        explicit = conv_ctx_mod.normalize_turn_id(opts.get("turn_id"))
        if explicit:
            return explicit
        if job is not None:
            jid = conv_ctx_mod.normalize_turn_id(
                getattr(job, "submission_turn_id", ""))
            if jid:
                return jid
        last_echoed = conv_ctx_mod.normalize_turn_id(
            getattr(STATE, "_last_echoed_turn_id", ""))
        if last_echoed:
            return last_echoed
        # Fallback when a caller manually added the user row and set _echoed.
        snap = STATE.messages_snapshot()
        for m in reversed(snap):
            if str(m.get("role") or "") == "user":
                return conv_ctx_mod.normalize_turn_id(
                    m.get("turn_id") or m.get("id"))
        return ""
    # E-08: persist the FULL prompt text (the UI collapses long messages
    # visually); truncation here used to destroy prompt history for replay.
    shown = text
    combined = list(attachments or ()) + list(images or ())
    msg = STATE.add_message("user", shown, mode=mode, attachments=[
        _attachment_summary(a) for a in combined if isinstance(a, dict)])
    turn_id = conv_ctx_mod.normalize_turn_id(
        msg.get("turn_id") or msg.get("id") if isinstance(msg, dict) else "")
    try:
        STATE._last_echoed_turn_id = turn_id
    except (AttributeError, TypeError):
        pass
    active_job = job if job is not None else getattr(STATE, "job", None)
    if active_job is not None and turn_id:
        try:
            active_job.submission_turn_id = turn_id
        except (AttributeError, TypeError):
            pass
    return turn_id


def echo_submission(mode: str, body: dict) -> str:
    """Record the submitted prompt before the worker thread starts.

    The job functions also call `_echo_user`, but they see the `_echoed`
    marker and skip it, so the prompt appears exactly once -- immediately,
    even while the model is still warming up."""
    text = str(body.get("text") or "")
    attachments = body.get("attachments") or []
    images = body.get("images") or []
    plan_file = str(body.get("plan_file") or "").strip()
    if not text.strip() and not attachments and not images and not (
            mode == "auto" and plan_file):
        return ""
    shown = text or (f"plan: {plan_file}" if mode == "auto" and plan_file
                     else "")
    return _echo_user(mode, shown, attachments, images=images)


# --- project ------------------------------------------------------------------

def _sync_index_watcher(idx, cfg) -> None:
    """Start/stop the debounced incremental AST watcher for the open project.

    The watcher keeps the SQLite index store in step with file edits between
    manual rebuilds. It is off unless ``cfg.index_watch`` is enabled, and the
    previous project's watcher is always stopped first (a background daemon,
    so it can never block the GUI or process exit)."""
    prev = STATE.index_watcher
    if prev is not None:
        try:
            prev.stop(timeout=0.5)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Could not stop previous index watcher: %s", exc)
            pass
        STATE.index_watcher = None
    if idx is not None and bool(getattr(cfg, "index_watch", False)):
        try:
            from .. import index_watcher
            debounce = int(getattr(cfg, "index_watch_debounce_ms", 500) or 500)
            STATE.index_watcher = index_watcher.IndexWatcher(
                idx, cfg, debounce_ms=debounce)
            STATE.index_watcher.start()
        except (OSError, RuntimeError, ValueError, AttributeError) as exc:
            logger.debug("Could not start index watcher: %s", exc)
            STATE.index_watcher = None


_PROJECT_OPEN_GRACE_S = 0.5
_PROJECT_OPEN_HANDSHAKE_S = 0.15
_PROJECT_OPEN_MIGRATION_WAIT_S = 0.12
_PROJECT_OPEN_HEARTBEAT_S = 0.5


def _project_open_set_phase(state, job, token, phase, label=None) -> None:
    """Update project_open + boot-job progress (lock-short, best-effort)."""
    if label is None:
        label = PROJECT_OPEN_LABELS.get(phase, phase)
    updater = getattr(state, "update_project_open", None)
    if callable(updater):
        try:
            updater(phase, label, token=token)
        except Exception:
            pass
    if job is not None and job_is_internal_boot(job, state):
        try:
            job.progress = {
                "phase": str(phase),
                "label": str(label),
                "heartbeat": time.time(),
                "internal_boot": True,
            }
        except Exception:
            pass


def _project_open_token_current(state, token, root) -> bool:
    if state is None:
        return False
    with state.lock:
        if int(token) != int(getattr(state, "_project_open_token", 0) or 0):
            return False
        cur_root = getattr(state, "root", None)
        if root is not None and cur_root is not None:
            if Path(str(cur_root)) != Path(str(root)):
                return False
    return True


def _project_open_owned(state, token, root, job) -> bool:
    """Token+root+job-slot ownership for background project-open state writes."""
    if not _project_open_token_current(state, token, root):
        return False
    if job is not None and not _owns_state(state, job):
        return False
    return True


def _project_open_heartbeat_loop(state, token, stop_event) -> None:
    while not stop_event.wait(_PROJECT_OPEN_HEARTBEAT_S):
        toucher = getattr(state, "touch_project_open", None)
        if callable(toucher):
            try:
                if not toucher(token):
                    return
            except Exception:
                return
        else:
            return


def open_project(path: str, profile: str, announce: bool = True,
                 job: Job | None = None) -> None:
    """Make a directory the active project: load its config, ensure workspace
    scaffolding, load (never build) its index, and return as soon as the
    interactive state is ready.

    WP-91101: the full-repo index refresh/re-hash walk, legacy migration check,
    project environment/git detection, model-server probe and full security
    scan run on a non-blocking daemon worker after critical readiness. The
    worker updates `STATE.project_open` phases + a periodic heartbeat, never
    holds `STATE.lock` across disk/index/git I/O, and cannot overwrite a newer
    project open (token + root + job-slot ownership fence).
    """
    p = Path(path).expanduser()
    if not p.is_dir():
        raise ConfigError(f"not a directory: {p}")
    state = STATE
    started_at = time.time()
    with state.lock:
        boot_job = job if job is not None else (
            state.job if state.job is not None and state.job.active else None)
    begin_open = getattr(state, "begin_project_open", None)
    token = int(begin_open(started_at)) if callable(begin_open) else 0
    hb_stop = threading.Event()
    if token:
        threading.Thread(
            target=_project_open_heartbeat_loop,
            args=(state, token, hb_stop),
            daemon=True,
            name="pedacito-project-heartbeat",
        ).start()
    _project_open_set_phase(state, boot_job, token, "loading_config")
    bg_done = threading.Event()
    critical_ready = threading.Event()
    migration_done = threading.Event()
    cancel_bg = threading.Event()
    bg_error: list[BaseException] = []

    def _abort_project_open() -> None:
        cancel_bg.set()
        hb_stop.set()
        finish = getattr(state, "finish_project_open", None)
        if callable(finish):
            try:
                finish(token, phase="aborted")
            except Exception:
                pass
        critical_ready.set()
        migration_done.set()

    try:
        # E-08: restore the thread's own profile on reopen (local-only policy).
        # Only when the caller passed no explicit profile, and only when the
        # saved name still exists in the project's config -- never silently
        # switching a local session to a hosted profile the thread did not
        # explicitly choose.
        from . import core as core_mod
        requested = str(profile or "").strip()
        restored = ""
        preloaded_records = None
        if not requested:
            if saved_thread_profile is core_mod.saved_thread_profile:
                preloaded_records = core_mod.load_thread_records(p)
                candidate = (str(preloaded_records[0].get("profile") or "")
                             if preloaded_records else "")
            else:
                candidate = saved_thread_profile(p)
            if candidate:
                try:
                    probe = cli_mod._config(args_for(str(p), candidate))
                    from ..config.profile_alias import (
                        split_profile_effort_alias,
                    )
                    resolved_candidate, _effort = split_profile_effort_alias(
                        candidate, probe.profiles or {})
                    if resolved_candidate in (probe.profiles or {}):
                        restored = candidate
                except (ConfigError, OSError, ValueError):
                    restored = ""
        active_profile = requested or restored
        args = args_for(str(p), active_profile)
        try:
            cfg = cli_mod._config(args)
        except ConfigError as exc:
            # Keep the loader's actionable diagnostics for any later GUI job on
            # this root (index build, model check) while no cfg/client is loaded.
            with state.lock:
                state._config_error = str(exc)
            raise
        with state.lock:
            state._config_error = ""
        root = cli_mod._root(args)
        with state.lock:
            active_job = job if job is not None else (
                state.job if state.job is not None and state.job.active else None)
        # WP-9103 3A-B2: propagate the job's Stop token BEFORE `_refresh` so a
        # force-detached open can abort mid-refresh instead of overwriting later.
        if active_job is not None:
            cfg._cancel_event = active_job.cancel_event
        _project_open_set_phase(state, boot_job, token, "loading_index")
        if (preloaded_records is not None
                and core_mod.threads_dir(p).resolve()
                == core_mod.threads_dir(root).resolve()):
            state.set_root(root, thread_records=preloaded_records)
        else:
            state.set_root(root)        # adopt + auto-detect any existing index
        workspace.ensure(root, cfg.manage_gitignore, cfg.create_ignore_file)

        # Fast index load only; the full `_refresh` rehash walk runs below on
        # the background daemon worker. Client/Agent construction happens after
        # the short handshake so a synchronously-cancelled refresh can abort
        # before touching any model-config fields.
        idx = index_mod.Index.load(root)
        client_box: dict = {"client": None}

        def _bg_owned() -> bool:
            return _project_open_owned(state, token, root, active_job)

        def _bg_cancelled() -> bool:
            if cancel_bg.is_set():
                return True
            if active_job is not None and active_job.cancel_event.is_set():
                return True
            with state.lock:
                if int(token) != int(getattr(
                        state, "_project_open_token", 0) or 0):
                    return True
            return False

        def _bg_probe() -> None:
            client = client_box.get("client")
            if client is None or not _bg_owned():
                return
            if _probe_server is _DEFAULT_PROBE_SERVER:
                _probe_server_guarded(
                    client, cfg, state=state, job=active_job,
                    token=token, root=root)
            else:
                _probe_server(client, cfg)

        def _bg_owned_slot() -> bool:
            return active_job is None or getattr(
                state, "job", None) is active_job

        def _run_background() -> None:
            nonlocal idx
            ready_done = False
            try:
                # Phase 1 (still loading_index): legacy migration check, then
                # the full incremental refresh walk. Both are idempotent.
                _project_open_set_phase(
                    state, active_job, token, "loading_index",
                    "Checking workspace format and refreshing index")
                migration_res = None
                migration_note = ""
                try:
                    from .. import migrations as migrations_mod
                    migration_res = migrations_mod.detect_and_migrate_workspace(
                        root, cfg, refresh_index=False)
                    if getattr(migration_res, "changed", False):
                        backups = [str(b) for b in (
                            getattr(migration_res, "backups", None) or [])
                            if b]
                        suffix = (f" (backup: {', '.join(backups)})"
                                  if backups else "")
                        migration_note = (
                            "Upgraded a legacy project index/state to the "
                            f"current format safely{suffix}.")
                except Exception as exc:
                    logger.warning(
                        "Workspace migration skipped on open (%s): %s",
                        root, exc)
                if migration_note and announce:
                    critical_ready.wait()
                    if _bg_owned() and not _bg_cancelled():
                        try:
                            state.add_message(
                                "system", migration_note, kind="system")
                        except Exception:
                            pass
                migration_done.set()
                # Run the heavy refresh walk BEFORE waiting for critical state
                # so a cancelled/stolen worker is observed by the handshake.
                migrated_idx = None
                if getattr(migration_res, "changed", False):
                    if not _bg_owned():
                        return
                    try:
                        migrated_idx = index_mod.Index.load(root)
                    except Exception:
                        migrated_idx = None
                if _bg_cancelled() or not _bg_owned():
                    return
                if idx is not None:
                    idx = cli_mod._refresh(
                        idx, args, cfg, root, verbose=False)
                if _bg_cancelled() or not _bg_owned():
                    return
                critical_ready.wait()
                if _bg_cancelled() or not _bg_owned():
                    return
                if (migrated_idx is not None and migrated_idx is not idx
                        and _bg_owned_slot()
                        and client_box.get("client") is not None):
                    migrated_agent = Agent(
                        migrated_idx, client_box["client"], cfg)
                    applied_migrated = False
                    with state.lock:
                        if state._idx is None and state.root == root:
                            state._idx = migrated_idx
                            state._agent = migrated_agent
                            state.index_gen += 1
                            applied_migrated = True
                    if applied_migrated:
                        try:
                            state.apply_index(migrated_idx)
                        except Exception:
                            pass
                        idx = migrated_idx

                # Phase 2: environment/git/test-runner detection + model probe.
                _project_open_set_phase(
                    state, active_job, token, "checking_git")
                project_detection: dict = {}
                try:
                    project_detection = workspace.detect_project_environment(
                        root)
                except Exception:
                    project_detection = {}
                if _bg_cancelled() or not _bg_owned():
                    return
                if active_job is not None:
                    try:
                        active_job.project_detection = project_detection
                    except Exception:
                        pass
                with state.lock:
                    if (int(token) == int(getattr(
                            state, "_project_open_token", 0) or 0)
                            and state.root == root):
                        state.project_detection = project_detection
                _bg_probe()
                if _bg_cancelled() or not _bg_owned():
                    return

                # Phase 3: full-repo security scan (warms the stale-while-
                # revalidate cache; never holds STATE.lock during scan I/O).
                _project_open_set_phase(
                    state, active_job, token, "security_scan")
                try:
                    security_mod.security_status(
                        root, cfg, use_cache=False)
                except Exception as exc:
                    logger.debug(
                        "Background security scan failed on open (%s): %s",
                        root, exc)
                if not _bg_owned():
                    return
                _project_open_set_phase(
                    state, active_job, token, "ready")
                finish = getattr(state, "finish_project_open", None)
                if callable(finish):
                    finish(token, phase="ready")
                ready_done = True
            except BaseException as exc:
                if not isinstance(exc, CancelledError):
                    logger.debug(
                        "Background project-open task failed (%s): %s",
                        root, exc)
                bg_error.append(exc)
            finally:
                migration_done.set()
                hb_stop.set()
                if not ready_done and token:
                    finish = getattr(state, "finish_project_open", None)
                    if callable(finish):
                        try:
                            finish(token, phase="aborted")
                        except Exception:
                            pass
                bg_done.set()

        # Start the background worker BEFORE applying critical state so a
        # monkeypatched/cancelled refresh that claims the job slot or raises
        # synchronously is observed before any state swap.
        bg_started = time.monotonic()
        bg_thread = threading.Thread(
            target=_run_background,
            daemon=True,
            name="pedacito-project-open-bg",
        )
        bg_thread.start()

        # Short handshake: if the worker failed/finished immediately (e.g.
        # Cancel during refresh, or the slot was stolen), honor it now.
        bg_done.wait(_PROJECT_OPEN_HANDSHAKE_S)
        if bg_done.is_set() and bg_error:
            raise bg_error[0]

        # WP-9103 3A-B2: a force-detached open_project() worker (job A) that
        # wakes up after a newer job (B) claimed the slot must never overwrite
        # B's cfg/client/idx/agent/review or append a phantom "Opened ..."
        # message.
        owns = _owns_state(state, active_job) if active_job is not None else True
        if owns:
            client = LLMClient(cfg)
            client_box["client"] = client
            with state.lock:
                if active_job is not None:
                    active_job.client = client
                    if hasattr(client, "cancel_event"):
                        client.cancel_event = active_job.cancel_event
            agent = Agent(idx, client, cfg) if idx is not None else None
            update_off = not update_mod.updates_enabled(cfg)
            with state.lock:
                state.args, state.cfg = args, cfg
                state.client, state.idx, state.agent = client, idx, agent
                state.profile_request = active_profile or ""
                state.thinking_override = None
                state.project_detection = {}
                state.index_gen += 1
                state.model_checked, state.model_status, state.model_ok = False, "", None
                # set_root attached this thread's pending review, if any.
                if state.review is not None and state.review.outcome:
                    state.review = None
                state.plan_path = None
                state.last_auto = {}
                state.last_resolved_route = ""
                # A project that opts out of update checks must not keep showing
                # the startup check's banner (pedacito.update).
                if update_off:
                    state.update = None
            state.apply_index(idx)
            _sync_index_watcher(idx, cfg)
            remember_recent(str(root))
            if announce:
                root_str = str(root)
                already_opened = any(
                    str((m or {}).get("kind") or "") == "opened"
                    and root_str in str((m or {}).get("text") or "")
                    for m in state.messages_snapshot()
                )
                if not already_opened:
                    bits = [f"model {cfg.model}"]
                    if cfg.active_profile:
                        bits.insert(0, f"profile {cfg.active_profile}")
                    state_text = (
                        f"index: {len(idx.files)} files" if idx is not None
                        else "no index yet")
                    state.add_message(
                        "system",
                        f"Opened {root} \u2014 {', '.join(bits)}; "
                        f"{state_text}.",
                        kind="opened",
                        needs_index=idx is None)
        critical_ready.set()
        if active_job is not None and active_job.cancel_event.is_set():
            raise CancelledError("Stopped by user")
        if not owns:
            _abort_project_open()
            return
        # Let quick migration notices land deterministically (bounded so a
        # slow legacy workspace never blocks interactive readiness).
        migration_done.wait(_PROJECT_OPEN_MIGRATION_WAIT_S)
        # Allow fast unit-test projects/background work to settle within a
        # small bounded grace; real repos return immediately and keep going.
        if not bg_done.is_set():
            remaining = max(
                0.0,
                _PROJECT_OPEN_GRACE_S - (time.monotonic() - bg_started))
            if remaining > 0.0:
                bg_done.wait(remaining)
        if bg_done.is_set() and bg_error:
            raise bg_error[0]
    except BaseException:
        _abort_project_open()
        raise


def _client_identity(cfg) -> tuple:
    """Fields that determine whether an existing LLMClient instance can be reused
    after an in-place config reload."""
    if cfg is None:
        return ()
    return (
        str(getattr(cfg, "model", "") or ""),
        str(getattr(cfg, "base_url", "") or ""),
        str(getattr(cfg, "provider", "") or ""),
        str(getattr(cfg, "api_key", "") or ""),
        str(getattr(cfg, "api_key_env", "") or ""),
        str(getattr(cfg, "api_key_keyring", "") or ""),
        str(getattr(cfg, "api_key_ref", "") or ""),
    )


def reload_config_in_place(
    profile: str | None = None,
    *,
    preserve_profile_request: bool = True,
) -> dict:
    """Reload ``STATE.cfg`` in place without spawning a ``"project"`` job,
    without refreshing the index, and without wiping ``STATE.review`` or
    ``STATE.plan_path``.

    ``STATE.client`` is swapped ONLY when the model, endpoint, or credential
    identity actually changed; otherwise the existing client is retained with
    its ``cfg`` updated.
    """
    from .. import config as config_mod

    with STATE.lock:
        root = STATE.root
        old_cfg = STATE.cfg
        old_client = STATE.client
        old_agent = STATE._agent
        old_idx = STATE._idx
        old_req = STATE.profile_request
        override = STATE.thinking_override
        STATE._user_cfg_stamp = None
        STATE._user_raw_prefs = None
        STATE._global_cfg_stamp = None
        STATE._global_cfg = None
        STATE._user_cfg = None

    target_profile = (
        old_req if (profile is None and preserve_profile_request)
        else str(profile or "").strip()
    )

    if root is None:
        if old_cfg is not None or not preserve_profile_request:
            try:
                new_cfg = config_mod.load(
                    root=None,
                    profile=target_profile or None,
                    require_hardware=False,
                    warn_budgets=False,
                    upgrade_user_config=False,
                )
            except ConfigError:
                new_cfg = None
            if new_cfg is not None:
                if override is not None:
                    apply_thinking_override(new_cfg, override)
                need_swap = (
                    old_client is not None
                    and _client_identity(old_cfg) != _client_identity(new_cfg)
                )
                new_client = LLMClient(new_cfg) if need_swap else old_client
                if not need_swap and old_client is not None:
                    _adopt_client_cfg(old_client, new_cfg)
                with STATE.lock:
                    if STATE.root is None:
                        STATE.cfg = new_cfg
                        STATE.client = new_client
                        if need_swap:
                            STATE.model_checked, STATE.model_status, STATE.model_ok = False, "", None
                        if not preserve_profile_request:
                            STATE.profile_request = target_profile
            elif not preserve_profile_request:
                with STATE.lock:
                    if STATE.root is None:
                        STATE.cfg = None
                        STATE.client = None
                        STATE.agent = None
                        STATE.profile_request = target_profile
                        STATE.model_checked, STATE.model_status, STATE.model_ok = False, "", None
        return {"reloaded": False}

    used_profile = target_profile
    args = args_for(str(root), used_profile)
    try:
        new_cfg = config_mod.load(
            root=root,
            profile=used_profile or None,
            require_hardware=False,
            warn_budgets=False,
            upgrade_user_config=False,
        )
    except ConfigError:
        if used_profile:
            used_profile = ""
            args = args_for(str(root), "")
            try:
                new_cfg = config_mod.load(
                    root=root,
                    profile=None,
                    require_hardware=False,
                    warn_budgets=False,
                    upgrade_user_config=False,
                )
            except ConfigError:
                return {"reloaded": False, "reload_pending": False}
        else:
            return {"reloaded": False, "reload_pending": False}

    if override is not None:
        apply_thinking_override(new_cfg, override)

    need_swap = (
        old_client is None
        or _client_identity(old_cfg) != _client_identity(new_cfg)
    )
    if need_swap:
        new_client = LLMClient(new_cfg)
        new_agent = Agent(old_idx, new_client, new_cfg) if old_idx is not None else None
    else:
        new_client = old_client
        if new_client is not None:
            _adopt_client_cfg(new_client, new_cfg)
        if old_agent is not None:
            new_agent = old_agent
            new_agent.cfg = new_cfg
        else:
            new_agent = Agent(old_idx, new_client, new_cfg) if old_idx is not None else None

    with STATE.lock:
        STATE.args = args
        STATE.cfg = new_cfg
        STATE.client = new_client
        STATE.agent = new_agent
        if preserve_profile_request:
            STATE.profile_request = used_profile
        else:
            STATE.profile_request = used_profile
        if need_swap:
            STATE.model_checked, STATE.model_status, STATE.model_ok = False, "", None
    try:
        STATE.bus.publish("status", profile=new_cfg.active_profile, model=new_cfg.model)
    except Exception:
        pass
    return {"reloaded": True, "reload_pending": False}


def switch_profile(profile: str) -> dict:
    """Switch the active profile IN PLACE, synchronously.

    Re-opening the whole project as a background "project" job made the Run
    button turn into Stop while the header select stayed open -- and a slow
    model probe could leave that job state visible long after the switch.
    Switching a profile does not touch the index or the plan: swap the config
    and client, keep the loaded index, and never claim the task-runner slot.
    """
    with STATE.lock:
        root = STATE.root
        job = STATE.job
    if root is None:
        raise ConfigError("Open a project first.")
    if job is not None and job.active:
        raise ConfigError("A job is running. Stop it before switching "
                          "profiles.")
    idx = STATE.idx  # resolve lazy index outside STATE.lock
    args = args_for(str(root), profile)
    cfg = cli_mod._config(args)
    name = str(profile or "").strip()
    if name:
        from ..config.profile_alias import split_profile_effort_alias
        resolved_name, _effort = split_profile_effort_alias(
            name, cfg.profiles or {})
        if resolved_name not in (cfg.profiles or {}):
            raise ConfigError(f"no profile named {name!r}")
    client = LLMClient(cfg)
    agent = Agent(idx, client, cfg) if idx is not None else None
    with STATE.lock:
        STATE.args, STATE.cfg = args, cfg
        STATE.client, STATE.agent = client, agent
        STATE.profile_request = name
        STATE.thinking_override = None
        STATE.model_checked, STATE.model_ok = False, None
        STATE.model_status = "profile switched; click the model chip to check"
        STATE.index_gen += 1
    STATE.bus.publish("status", profile=cfg.active_profile, model=cfg.model)
    return {"ok": True, "profile": cfg.active_profile, "model": cfg.model,
            "profiles": sorted(cfg.profiles or {}),
            "auto_route_specialties": bool(cfg.auto_route_specialties),
            "allow_subagents": bool(getattr(cfg, "allow_subagents", False)),
            "critic_pass": bool(getattr(cfg, "critic_pass", False)),
            "critic_profile": str(getattr(cfg, "critic_profile", "") or ""),
            **thinking_status_fields(cfg)}


def switch_session_profile(target_state, profile_name: str, *, model: str = "") -> dict:
    """Switch the profile (and optionally model) of ONE session tab in place.

    This is the per-tab counterpart of ``switch_profile``: it clones the tab's
    config via ``session_ctx.clone_config``, builds a fresh ``LLMClient``, and
    swaps the config/client/index wiring only on ``target_state`` -- never
    ``USER_CONFIG`` on disk and never a sibling tab in ``REGISTRY``. A hosted
    profile (or a ``model`` whose base URL is hosted) bypasses the local GPU
    lease pool automatically, so one tab can run hosted while another runs a
    local GPU.
    """
    with target_state.lock:
        root = target_state.root
        job = target_state.job
        base_cfg = target_state.cfg
    if job is not None and job.active:
        raise ConfigError("A job is running. Stop it before switching profiles.")
    if root is None:
        raise ConfigError("Open a project first.")
    if base_cfg is None:
        raise ConfigError("This tab has no config yet -- open a project first.")
    idx = target_state.idx  # resolve lazy index outside target_state.lock
    name = str(profile_name or "").strip()
    args = args_for(str(root), name or None)
    cfg = cli_mod._config(args)
    resolved_name = name
    if name:
        from ..config.profile_alias import split_profile_effort_alias
        resolved_name, _effort = split_profile_effort_alias(
            name, cfg.profiles or {})
        if resolved_name not in (cfg.profiles or {}):
            raise ConfigError(f"no profile named {name!r}")
    # Isolate: clone so mutating this tab's profile/model never touches the
    # shared project config, USER_CONFIG, or a sibling tab's cfg.
    cfg = session_ctx.clone_config(cfg)
    if name:
        try:
            cfg.active_profile = resolved_name
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("Could not set active GUI profile: %s", exc)
            pass
    model = str(model or "").strip()
    if model:
        cfg.model = model
    client = LLMClient(cfg)
    agent = Agent(idx, client, cfg) if idx is not None else None
    with target_state.lock:
        target_state.args = args
        target_state.cfg = cfg
        target_state.client = client
        target_state.agent = agent
        target_state.profile_request = name
        target_state.model_override = model
        target_state.thinking_override = None
        target_state.model_checked, target_state.model_ok = False, None
        target_state.model_status = "profile switched; click the model chip to check"
        target_state.index_gen += 1
    target_state.bus.publish("status", profile=cfg.active_profile, model=cfg.model)
    return {"ok": True, "session_id": target_state.session_id,
            "profile": cfg.active_profile, "model": cfg.model,
            **thinking_status_fields(cfg)}


def _probe_server_guarded(client, cfg, *, state=None, job=None,
                          token=0, root=None) -> None:
    """`_probe_server` with a token/root/job ownership fence before writing."""
    state = state if state is not None else STATE
    try:
        loaded = client.check(warn=False).split(", ")
    except LLMError as e:
        if _project_open_owned(state, token, root, job):
            with state.lock:
                if _project_open_token_current(state, token, root):
                    state.model_ok = False
                    state.model_status = str(e).splitlines()[0][:200]
        return
    listed = cfg.model in loaded
    status = ("server reachable" if listed else
              f"server reachable, but model '{cfg.model}' is not in its list")
    if _project_open_owned(state, token, root, job):
        with state.lock:
            if _project_open_token_current(state, token, root):
                state.model_ok = listed
                state.model_status = status


def _probe_server(client, cfg) -> None:
    """Cheap reachability check (no model load) for the header light."""
    try:
        loaded = client.check(warn=False).split(", ")
    except LLMError as e:
        with STATE.lock:
            STATE.model_ok = False
            STATE.model_status = str(e).splitlines()[0][:200]
        return
    listed = cfg.model in loaded
    with STATE.lock:
        STATE.model_ok = listed
        STATE.model_status = ("server reachable" if listed else
                              f"server reachable, but model '{cfg.model}' is "
                              "not in its list")


_DEFAULT_PROBE_SERVER = _probe_server


def check_model(job: Job):
    """LH6: Truthful model readiness check for the GUI model chip.

    Distinguishes ``reachable``, ``listed``, ``resident``,
    ``generation_verified``, ``unverified_identity``, ``missing_model``,
    ``inaccessible``, and ``wrong_served_model`` with exact evidence and an
    actionable next step. Never claims ``reachable and generating`` when hosted
    warmup was skipped or the requested model identity was not confirmed, and
    never writes stale green status after a profile switch.
    """
    p = _project(need_index=False)
    job.target_model = str(getattr(p.cfg, "model", "") or "")
    job.target_profile = str(getattr(p.cfg, "active_profile", "") or "")
    job.target_provider = str(getattr(p.cfg, "provider", "") or "")
    _emit_run_start(str(getattr(job, "run_id", "") or ""), p.root, p.cfg, job,
                    model=job.target_model, profile=job.target_profile,
                    provider=job.target_provider)
    client = _isolated_client(p.client, p.cfg)
    if client is not None:
        try:
            client.cancel_event = job.cancel_event
        except (AttributeError, TypeError, ValueError):
            pass
    with STATE.lock:
        job.client = client

    start_identity = (
        str(getattr(p.cfg, "active_profile", "") or ""),
        str(getattr(p.cfg, "model", "") or ""),
        str(getattr(p.cfg, "base_url", "") or ""),
    )

    # LH2: a model check probes residency (warmup / generation), so it must
    # hold the cross-process GPU lease for the probe's duration.
    from .. import leases as leases_mod
    sess = session_ctx.current_session()
    sid = sess.session_id if sess is not None else "gui-default"
    lease = leases_mod.default_lease_manager().acquire(
        sid, p.cfg.base_url, p.cfg.model, cfg=p.cfg,
        priority=leases_mod.LeasePriority.NORMAL,
        cancel_event=job.cancel_event)

    try:
        if callable(getattr(client, "check_readiness", None)):
            report = client.check_readiness(probe_generation=True, force=True)
        else:
            from ..llm.routing import _is_local_server
            from ..llm.transports.local import _suggest_smaller_preset
            loaded = client.check(warn=False)
            if job.cancel_event.is_set():
                raise CancelledError("Stopped by user")
            if isinstance(loaded, (list, tuple)):
                listed_ids = [str(x).strip() for x in loaded if str(x).strip()]
            else:
                listed_ids = [s.strip() for s in str(loaded or "").split(",") if s.strip()]
            req_model = str(getattr(p.cfg, "model", "") or "").strip()
            want_low = req_model.lower()
            matched = (
                not listed_ids
                or any(
                    x.lower() == want_low
                    or ("@" not in want_low and x.lower().split("@", 1)[0] == want_low)
                    for x in listed_ids
                )
            )
            hosted = not _is_local_server(p.cfg)
            if listed_ids and not matched:
                report = {
                    "status": "missing_model",
                    "ok": False,
                    "hosted": hosted,
                    "requested_model": req_model,
                    "resolved_model": "",
                    "alias_mapped": False,
                    "listed_models": listed_ids,
                    "evidence": (
                        f"Endpoint reachable; requested model '{req_model}' is missing "
                        f"from model list ({', '.join(listed_ids)})."
                    ),
                    "next_step": f"Select one of the listed models ({', '.join(listed_ids[:5])}) or load '{req_model}'.",
                    "suggested_preset": None,
                }
            elif hosted:
                report = {
                    "status": "listed" if listed_ids else "unverified_identity",
                    "ok": True if listed_ids else None,
                    "hosted": True,
                    "requested_model": req_model,
                    "resolved_model": req_model if listed_ids else "",
                    "alias_mapped": False,
                    "listed_models": listed_ids,
                    "evidence": (
                        f"Hosted catalog confirmed '{req_model}'; generation probe skipped to avoid billing."
                        if listed_ids else
                        "Hosted endpoint returned an empty model list; generation probe skipped to avoid billing."
                    ),
                    "next_step": "Entitlement, tool support, and context are verified on your first turn.",
                    "suggested_preset": None,
                }
            else:
                try:
                    try:
                        from .. import servers as servers_mod
                        servers_mod.evict_conflicting_same_server_models(
                            p.cfg.base_url, p.cfg.model, p.cfg)
                    except Exception:
                        pass
                    client.warmup()
                except LLMError as exc:
                    msg = str(exc)
                    preset = _suggest_smaller_preset(p.cfg, msg)
                    report = {
                        "status": "inaccessible",
                        "ok": False,
                        "hosted": False,
                        "requested_model": req_model,
                        "resolved_model": "",
                        "alias_mapped": False,
                        "listed_models": listed_ids,
                        "evidence": msg.splitlines()[0][:200] if msg else "model check failed",
                        "next_step": preset["summary"] if preset else "Check server logs or load the model manually.",
                        "suggested_preset": preset,
                    }
                    raise
                report = {
                    "status": "generation_verified",
                    "ok": True,
                    "hosted": False,
                    "requested_model": req_model,
                    "resolved_model": req_model,
                    "alias_mapped": False,
                    "listed_models": listed_ids,
                    "evidence": f"Confirmed '{req_model}' via model list and generation probe.",
                    "next_step": "",
                    "suggested_preset": None,
                }
    except LLMError as exc:
        err_line = str(exc).splitlines()[0][:200] if str(exc) else "model check failed"
        with STATE.lock:
            if STATE.job is None or STATE.job is job:
                cur_cfg = STATE.cfg
                same_profile = cur_cfg is None or (
                    str(getattr(cur_cfg, "active_profile", "") or ""),
                    str(getattr(cur_cfg, "model", "") or ""),
                    str(getattr(cur_cfg, "base_url", "") or ""),
                ) == start_identity
                if same_profile:
                    STATE.model_checked = True
                    STATE.model_ok = False
                    STATE.model_status = f"model check failed: {err_line}"
        raise
    finally:
        lease.release()

    if job.cancel_event.is_set():
        raise CancelledError("Stopped by user")

    status = str(report.get("status") or "")
    listed = report.get("listed_models") or []
    loaded_str = ", ".join(listed)
    evidence = str(report.get("evidence") or "")
    next_step = str(report.get("next_step") or "")
    req_model = str(report.get("requested_model") or getattr(p.cfg, "model", "") or "")
    resolved = str(report.get("resolved_model") or req_model)
    alias_note = f" (alias -> {resolved})" if report.get("alias_mapped") else ""

    if status == "generation_verified":
        ctx_tokens = int(getattr(p.cfg, "context_tokens", 0) or 0)
        ctx_src = (getattr(p.cfg, "sources", None) or {}).get("context_tokens", "default")
        step_cap = int(getattr(p.cfg, "max_tokens_step", 0) or 0)
        models_part = f" \u00b7 models: {loaded_str}" if loaded_str else ""
        status_text = (
            f"reachable and generating \u2014 {req_model}{alias_note} \u00b7 "
            f"window {ctx_tokens:,} ({ctx_src}) \u00b7 reply cap {step_cap:,}{models_part}"
        )
    elif status == "listed":
        listed_note = (
            "hosted; generation not probed \u2014 no billing"
            if report.get("hosted")
            else "not yet probed"
        )
        status_text = (
            f"listed ({listed_note}) "
            f"\u2014 {evidence}"
            + (f" {next_step}" if next_step else "")
        )
    elif status == "resident":
        status_text = f"resident (generation not probed) \u2014 {evidence}"
    elif status == "reachable":
        status_text = f"reachable (model not verified) \u2014 {evidence}" + (f" Next: {next_step}" if next_step else "")
    elif status == "unverified_identity":
        status_text = f"unverified identity \u2014 {evidence}" + (f" Next: {next_step}" if next_step else "")
    else:
        status_text = f"{status}: {evidence}" + (f" Next: {next_step}" if next_step else "")

    with STATE.lock:
        if STATE.job is not None and STATE.job is not job:
            return report
        cur_cfg = STATE.cfg
        if cur_cfg is not None:
            cur_identity = (
                str(getattr(cur_cfg, "active_profile", "") or ""),
                str(getattr(cur_cfg, "model", "") or ""),
                str(getattr(cur_cfg, "base_url", "") or ""),
            )
            if cur_identity != start_identity:
                return report
        STATE.model_checked = True
        STATE.model_ok = report.get("ok")
        STATE.model_status = status_text
        if report.get("ok") is False:
            job.terminal_status = "failed"
    STATE.add_message("system", status_text, kind="model")
    return report


def _profile_is_image_model(cfg, *, probe_server: bool = False) -> bool:
    """Call `imagegen.profile_is_image_model` while tolerating legacy
    single-argument test doubles/fakes that predate the `probe_server` kwarg.
    The real classifier still gets the opt-in live metadata probe."""
    from .. import imagegen
    fn = imagegen.profile_is_image_model
    accepts_probe = False
    if probe_server:
        try:
            params = inspect.signature(fn).parameters.values()
        except (TypeError, ValueError):
            params = ()
        accepts_probe = any(
            p.kind is inspect.Parameter.VAR_KEYWORD or p.name == "probe_server"
            for p in params)
    if accepts_probe:
        return fn(cfg, probe_server=True)
    return fn(cfg)


def _clean_probe_detail(text, cap: int = 600) -> str:
    """Secret-redacted, whitespace-normalised probe detail (bounded)."""
    raw = str(text or "")
    try:
        from .. import safety
        raw = safety.scrub(raw, redact_paths=False)
    except Exception:
        pass
    return re.sub(r"\s+", " ", raw).strip()[:max(1, int(cap or 600))]


def _emit_probe_event(root, cfg, session_id: str, kind: str,
                      **fields) -> None:
    """Best-effort calibration run event tied to the probed profile's cfg."""
    if root is None:
        return
    try:
        events_mod.get(root, cfg, session_id=(session_id or None)).emit(
            kind, **fields)
    except Exception:
        pass


def _card_image_error(card) -> str:
    """The full redacted image-probe failure note from a card (or '')."""
    from .. import modelcard
    detail = ""
    try:
        meta = modelcard.card_meta(card)
        detail = str(meta.get("image_error") or "")
    except Exception:
        detail = ""
    if not detail and isinstance(card, dict):
        notes = card.get("notes")
        if isinstance(notes, (list, tuple)):
            for note in reversed(notes):
                text = str(note or "")
                if "image probe failed" in text.lower():
                    detail = text
                    break
            if not detail and notes:
                detail = str(notes[-1] or "")
    return _clean_probe_detail(detail)


def _call_calibration(fn, *args, progress=None, **kwargs):
    """Call a modelcard calibration entry point with optional progress while
    remaining compatible with tests/mocks that do not accept the kwarg."""
    if progress is None:
        return fn(*args, **kwargs)
    try:
        return fn(*args, progress=progress, **kwargs)
    except TypeError as exc:
        if "progress" in str(exc):
            return fn(*args, **kwargs)
        raise


def _calibration_progress_callback(job: Job, profile: str = "", *,
                                   batch_index: int | None = None,
                                   batch_total: int | None = None):
    """Publish one calibration progress event onto `job` and the SSE bus.

    Event shape matches modelcard's shared contract:
    {phase, step, total, message, percent, profile, done}; job.progress is
    polled by `/api/state` and also streamed as `calibration_progress` so the
    settings UI can render a live progress bar during ~60s+ calibration.
    """
    def _cb(event) -> None:
        try:
            if not isinstance(event, dict):
                return
            safe = {
                "phase": str(event.get("phase") or ""),
                "step": int(event.get("step") or 0),
                "total": int(event.get("total") or 0),
                "message": str(event.get("message") or ""),
                "percent": float(event.get("percent") or 0.0),
                "profile": str(profile or event.get("profile") or ""),
                "done": bool(event.get("done", False)),
            }
            if batch_index is not None:
                safe["batch_index"] = int(batch_index)
            if batch_total is not None:
                safe["batch_total"] = int(batch_total)
            try:
                job.progress = dict(safe)
                job.stream_phase = str(safe["phase"])
            except Exception:
                pass
            try:
                STATE.bus.publish("calibration_progress", job=job.id,
                                  progress=dict(safe), **safe)
            except Exception:
                pass
        except Exception:
            pass

    return _cb


def run_calibrate(job: Job, opts: dict) -> None:
    """`pedacito calibrate` for one profile: run the scripted mini-suite
    against its model and save the measured card. The suite's progress prints
    to stdout, which the GUI tee streams into the terminal pane; the score
    lands in the chat when it finishes. Hosted profiles are refused (the
    endpoint checks too; this keeps a direct job call honest)."""
    from .. import config as config_mod
    from .. import modelcard
    from . import settings_api
    name = str(opts.get("profile") or "").strip()
    quick = str(opts.get("mode") or "quick") != "full"
    hosted_err = settings_api.hosted_profile_error(name) if name else ""
    if hosted_err:
        raise ConfigError(hosted_err)
    with STATE.lock:
        root = STATE.root
    cfg = config_mod.load(root=root, profile=name or None,
                          require_hardware=False, warn_budgets=False)
    label = name or cfg.active_profile or "the current config"
    run_id = str(getattr(job, "run_id", "") or "")
    profile_name = str(getattr(cfg, "active_profile", "") or "") or name
    is_image = _profile_is_image_model(cfg, probe_server=True)
    modality = "image" if is_image else "text"
    started_at = round(
        float(getattr(job, "started", None) or time.time()), 3)
    t0 = time.monotonic()
    probe_ok = False
    probe_error = ""
    job.target_model = str(getattr(cfg, "model", "") or "")
    job.target_profile = profile_name
    job.target_provider = str(getattr(cfg, "provider", "") or "")
    progress_cb = _calibration_progress_callback(job, profile_name)
    progress_cb({"phase": "start", "step": 0, "total": 1,
                 "message": f"Preparing calibration for {cfg.model}",
                 "percent": 0.0, "profile": profile_name, "done": False})
    _ident = _run_event_identity(
        cfg, job, model=cfg.model, provider=cfg.provider,
        profile=profile_name)
    _emit_probe_event(
        root, cfg, run_id, "run_start",
        run_id=run_id, started_at=started_at, modality=modality, **_ident)
    job._run_starts = int(getattr(job, "_run_starts", 0) or 0) + 1
    try:
        if is_image:
            from .. import isolation as _isolation
            cfg._cancel_event = job.cancel_event
            STATE.add_message(
                "system", f"Probing image profile '{label}' \u2014 {cfg.model} at "
                f"{cfg.base_url} (1-call image check).", kind="calibrating")
            card = _call_calibration(
                modelcard.calibrate_image_model, cfg, verbose=True,
                cancel_event=job.cancel_event, progress=progress_cb)
            with _isolation.owner_config_change():
                path = modelcard.save_card(card)
            m = card.get("measured") or {}
            if m.get("image_ok"):
                probe_ok = True
                STATE.add_message(
                    "system", f"Image profile '{label}' verified \u2014 "
                    f"{m.get('width', 0)}x{m.get('height', 0)} {m.get('format', '')} "
                    f"in {m.get('latency_s', '?')}s. Card saved to {path}.",
                    kind="calibrated")
            else:
                detail = _card_image_error(card) or "no error detail recorded"
                probe_error = detail
                suffix = "" if detail.endswith((".", ";")) else "."
                STATE.add_message(
                    "system", f"Image probe for '{label}' failed: "
                    f"{detail}{suffix} Card saved to {path}.",
                    kind="error")
        else:
            STATE.add_message(
                "system", f"Calibrating '{label}' \u2014 {cfg.model} at "
                f"{cfg.base_url} ({'quick' if quick else 'full'} suite). "
                "Progress streams to the TERMINAL tab.", kind="calibrating")
            cfg._cancel_event = job.cancel_event
            client = LLMClient(cfg)
            client.cancel_event = job.cancel_event
            with STATE.lock:
                job.client = client
            from .. import leases as leases_mod
            lease = leases_mod.default_lease_manager().acquire(
                "gui-calibrate", cfg.base_url, cfg.model, cfg=cfg,
                exclusive=True,
                priority=leases_mod.LeasePriority.EXCLUSIVE, timeout_s=0.0,
                cancel_event=job.cancel_event)
            try:
                from .. import isolation as _isolation
                client.check(warn=False)
                client.warmup()
                card = _call_calibration(
                    modelcard.calibrate, client, cfg, verbose=True,
                    quick=quick, progress=progress_cb)
                with _isolation.owner_config_change():
                    path = modelcard.save_card(card)
            finally:
                lease.release()
            m = card.get("measured") or {}
            caps = ", ".join(
                f"{k[4:]}={'yes' if v else 'no' if v is False else '?'}"
                for k, v in sorted(m.items()) if k.startswith("cap_"))
            probe_ok = True
            STATE.add_message(
                "system", f"Calibration of '{label}' finished \u2014 "
                f"overall score {m.get('overall', '?')} "
                f"in {card.get('seconds', '?')} s. Card saved to {path}."
                + (f" Capabilities: {caps}." if caps else ""),
                kind="calibrated")
    except BaseException as exc:
        if not probe_error:
            probe_error = (_clean_probe_detail(str(exc))
                           or type(exc).__name__)
        raise
    finally:
        elapsed_s = round(max(0.0, time.monotonic() - t0), 3)
        finish = {
            "run_id": run_id,
            **_run_event_identity(
                cfg, job, model=cfg.model, provider=cfg.provider,
                profile=profile_name),
            "modality": modality,
            "ok": bool(probe_ok),
            "stop_reason": ("completed" if probe_ok else "error"),
            "elapsed_s": elapsed_s,
        }
        if probe_error:
            finish["error"] = probe_error
            if not probe_ok:
                finish["stop_reason"] = "error"
        _emit_probe_event(root, cfg, run_id, "finish", **finish)
        job._run_finishes = int(getattr(job, "_run_finishes", 0) or 0) + 1


def run_calibrate_all(job: Job, opts: dict) -> None:
    """Calibrate requested LOCAL profiles in the GUI, or all when unspecified,
    hosted profiles excluded, fresh cards skipped unless `recalibrate`, and
    with `stale_only` only profiles whose card is missing or stale.
    Each card is saved as soon as it finishes and the model is unloaded
    between profiles; `job.title` names the profile in flight so the modal
    (polling /api/state) can show live progress, and the `calibration` map
    marks each profile done."""
    from .. import config as config_mod
    from .. import modelcard, roles
    quick = str(opts.get("mode") or "quick") != "full"
    recalibrate = bool(opts.get("recalibrate"))
    stale_only = bool(opts.get("stale_only"))
    with STATE.lock:
        root = STATE.root
    base = config_mod.load(root=root, require_hardware=False,
                           warn_budgets=False)
    names = [n for n in (base.profiles or {})
             if not roles.profile_is_hosted(base, n)]
    requested = opts.get("profiles")
    if requested is not None:
        selected = {n for n in requested if isinstance(n, str)}
        names = [n for n in names if n in selected]
    todo = _todo_profiles(names, root, recalibrate=recalibrate,
                          stale_only=stale_only)
    if not todo:
        if names:
            state = "every selected local profile already has a fresh card"
        elif requested is not None:
            state = "none of the requested profiles is an eligible local profile"
        else:
            state = ("no local profiles are configured (hosted provider "
                     "models use provider-table defaults)")
        hint = ""
        if names and stale_only:
            hint = " \u2014 no selected local profile has a missing or stale card. Tick " \
                   "\u201cRe-calibrate\u201d to measure every one again."
        elif names:
            hint = " \u2014 every selected local profile already has a fresh card. Tick " \
                   "\u201cRe-calibrate\u201d to measure again."
        STATE.add_message(
            "system", "No local profiles need calibration"
            + (f" \u2014 {state}." + hint if names else f" \u2014 {state}."),
            kind="calibrated")
        return
    STATE.add_message(
        "system", f"Calibrating {len(todo)} local profile(s): "
        f"{', '.join(n for n, _ in todo)}. Each model loads in turn; "
        "progress streams to the TERMINAL tab.", kind="calibrating")
    done = 0
    failed: list[str] = []
    run_id = str(getattr(job, "run_id", "") or "")
    try:
        for idx, (n, cfg) in enumerate(todo):
            if job.cancelled:
                break
            is_img = _profile_is_image_model(cfg, probe_server=True)
            modality = "image" if is_img else "text"
            profile_name = str(getattr(cfg, "active_profile", "") or "") or n
            started_at = round(
                float(getattr(job, "started", None) or time.time()), 3)
            t0 = time.monotonic()
            probe_ok = False
            probe_error = ""
            progress_cb = _calibration_progress_callback(
                job, profile_name, batch_index=idx + 1,
                batch_total=len(todo))
            progress_cb({"phase": "start", "step": 0, "total": 1,
                         "message": f"Preparing calibration for {cfg.model}",
                         "percent": 0.0, "profile": profile_name,
                         "done": False})
            _ident = _run_event_identity(
                cfg, job, model=cfg.model, provider=cfg.provider,
                profile=profile_name)
            _emit_probe_event(
                root, cfg, run_id, "run_start",
                run_id=run_id, started_at=started_at, modality=modality,
                **_ident)
            job._run_starts = int(getattr(job, "_run_starts", 0) or 0) + 1
            try:
                if is_img:
                    with STATE.lock:
                        job.title = (f"probing image {n} "
                                     f"({idx + 1}/{len(todo)})")
                    cfg._cancel_event = job.cancel_event
                    client = LLMClient(cfg)
                    client.cancel_event = job.cancel_event
                    with STATE.lock:
                        job.client = client
                    from .. import leases as leases_mod
                    from ..llm.diagnostics import verified_unload_model
                    lease = leases_mod.default_lease_manager().acquire(
                        "gui-calibrate", cfg.base_url, cfg.model, cfg=cfg,
                        exclusive=True,
                        priority=leases_mod.LeasePriority.EXCLUSIVE,
                        timeout_s=0.0, cancel_event=job.cancel_event)
                    try:
                        # Under the pool reservation, evict conflicting
                        # residents on OTHER servers and on THIS same server
                        # before the probe (never evict before acquiring the
                        # lease).
                        try:
                            from .. import servers as servers_mod
                            servers_mod.evict_other_local_servers(
                                cfg.base_url, cfg)
                            servers_mod.evict_conflicting_same_server_models(
                                cfg.base_url, cfg.model, cfg)
                        except Exception:
                            pass
                        from .. import isolation as _isolation
                        card = _call_calibration(
                            modelcard.calibrate_image_model, cfg, verbose=True,
                            cancel_event=job.cancel_event,
                            progress=progress_cb)
                        with _isolation.owner_config_change():
                            path = modelcard.save_card(card)
                        done += 1
                        m = card.get("measured") or {}
                        if m.get("image_ok"):
                            probe_ok = True
                            status = f"verified ({m.get('latency_s', '?')}s)"
                            STATE.add_message(
                                "system",
                                f"Image probe of '{n}' finished \u2014 "
                                f"{status}. Card saved to {path}.",
                                kind="calibrated")
                        else:
                            detail = (_card_image_error(card)
                                      or "no error detail recorded")
                            probe_error = detail
                            suffix = ("" if detail.endswith((".", ";"))
                                      else ".")
                            STATE.add_message(
                                "system",
                                f"Image probe of '{n}' finished \u2014 "
                                f"probe failed: {detail}{suffix} "
                                f"Card saved to {path}.", kind="error")
                    except (CancelledError, KeyboardInterrupt):
                        raise
                    except Exception as exc:
                        probe_error = (_clean_probe_detail(str(exc))
                                       or type(exc).__name__)
                        failed.append(n)
                        STATE.add_message(
                            "system", f"Image probe of '{n}' failed: "
                            f"{probe_error} \u2014 skipping.",
                            kind="error")
                    finally:
                        # The image model (e.g. Qwen-Image-2512-GGUF, ~18 GiB)
                        # must NEVER stay resident for the next profile to load.
                        # Unload (verified + readiness-invalidated) while STILL
                        # holding the exclusive lease, then release.
                        try:
                            verified_unload_model(
                                client, reason="unload",
                                cancel_event=job.cancel_event)
                        finally:
                            lease.release()
                    continue
                with STATE.lock:
                    job.title = (f"calibrating {n} "
                                 f"({idx + 1}/{len(todo)})")
                cfg._cancel_event = job.cancel_event
                client = LLMClient(cfg)
                client.cancel_event = job.cancel_event
                with STATE.lock:
                    job.client = client
                from .. import leases as leases_mod
                from ..llm.diagnostics import verified_unload_model
                lease = leases_mod.default_lease_manager().acquire(
                    "gui-calibrate", cfg.base_url, cfg.model, cfg=cfg,
                    exclusive=True,
                    priority=leases_mod.LeasePriority.EXCLUSIVE,
                    timeout_s=0.0, cancel_event=job.cancel_event)
                try:
                    # Under the pool reservation, evict conflicting idle
                    # weights on OTHER local servers BEFORE warmup (never evict
                    # before acquiring the lease).
                    try:
                        from .. import servers as servers_mod
                        servers_mod.evict_other_local_servers(
                            cfg.base_url, cfg)
                        servers_mod.evict_conflicting_same_server_models(
                            cfg.base_url, cfg.model, cfg)
                    except Exception:
                        pass
                    from .. import isolation as _isolation
                    client.check(warn=False)
                    client.warmup()
                    card = _call_calibration(
                        modelcard.calibrate, client, cfg, verbose=True,
                        quick=quick, progress=progress_cb)
                    with _isolation.owner_config_change():
                        path = modelcard.save_card(card)
                    done += 1
                    probe_ok = True
                    m = card.get("measured") or {}
                    STATE.add_message(
                        "system", f"Calibration of '{n}' finished \u2014 "
                        f"overall score {m.get('overall', '?')}. "
                        f"Card saved to {path}.", kind="calibrated")
                except (CancelledError, KeyboardInterrupt):
                    raise
                except Exception as exc:
                    probe_error = (_clean_probe_detail(str(exc))
                                   or type(exc).__name__)
                    failed.append(n)
                    STATE.add_message(
                        "system", f"Calibration of '{n}' failed: "
                        f"{str(exc).splitlines()[0][:240]} \u2014 skipping and "
                        "continuing.", kind="error")
                finally:
                    # Owner-authorized handoff: unload (verified + readiness-
                    # invalidated) while STILL holding the exclusive lease, then
                    # release. The exclusive lease never self-vetoes; releasing
                    # first would race a sibling acquisition against the
                    # unload.
                    try:
                        verified_unload_model(client, reason="unload",
                                              cancel_event=job.cancel_event)
                    finally:
                        lease.release()
            except BaseException as exc:
                if not probe_error:
                    probe_error = (_clean_probe_detail(str(exc))
                                   or type(exc).__name__)
                raise
            finally:
                elapsed_s = round(max(0.0, time.monotonic() - t0), 3)
                finish = {
                    "run_id": run_id,
                    **_run_event_identity(
                        cfg, job, model=cfg.model, provider=cfg.provider,
                        profile=profile_name),
                    "modality": modality,
                    "ok": bool(probe_ok),
                    "stop_reason": ("completed" if probe_ok else "error"),
                    "elapsed_s": elapsed_s,
                }
                if probe_error:
                    finish["error"] = probe_error
                _emit_probe_event(root, cfg, run_id, "finish", **finish)
                job._run_finishes = int(
                    getattr(job, "_run_finishes", 0) or 0) + 1
    except (CancelledError, KeyboardInterrupt):
        pass                    # spawn's handler reports the stop
    # Reload the freshly saved calibration into the shared project config so
    # the next job resolves the new card in place — no restart required.
    if done:
        try:
            with STATE.lock:
                active_cfg = STATE.cfg
            if active_cfg is not None:
                modelcard.apply(active_cfg)
        except Exception:
            pass
    fail_note = (f" ({len(failed)} failed: {', '.join(failed)})"
                 if failed else "")
    STATE.add_message(
        "system", f"Calibration batch finished: {done} of {len(todo)} selected "
        f"local profile(s) calibrated{fail_note}.", kind="calibrated")


def _todo_profiles(names, root, *, recalibrate, stale_only):
    """The local profile (name, cfg) pairs that still need calibration.

    `recalibrate` re-measures fresh cards too; `stale_only` includes only
    profiles whose card is missing or stale (the "Re-calibrate Stale Only"
    button). Extracted from `run_calibrate_all` so the filter is unit-testable
    without running any model server."""
    from .. import config as config_mod
    from .. import modelcard
    todo: list[tuple[str, object]] = []
    for n in names:
        cfg = config_mod.load(root=root, profile=n, require_hardware=False,
                              warn_budgets=False)
        if stale_only:
            meta = modelcard.profile_calibration(cfg)
            if meta.get("calibrated") and not meta.get("calibrated_stale"):
                continue
        elif modelcard.load(cfg) and not recalibrate:
            continue
        todo.append((n, cfg))
    return todo


def run_benchmark(job: Job, opts: dict) -> None:
    """Run one built-in model benchmark as a background job.

    Progress from the scaffold and the two verification passes is streamed
    into one ACTIVITY message (and the terminal, because the scaffold prints
    through the GUI's stderr tee). The finished result is stored on
    ``STATE.benchmark`` for the Benchmarks dialog and summarised in chat.
    """
    from .. import benchmarks
    from .. import config as config_mod

    profile = str(opts.get("profile") or "").strip()
    benchmark_id = str(opts.get("benchmark_id") or "").strip()
    base_dir = str(opts.get("base_dir") or "").strip() or None
    with STATE.lock:
        current_root = STATE.root
        STATE.benchmark = None
    cfg = config_mod.load(
        root=Path(current_root).expanduser() if current_root else None,
        profile=profile or None, require_hardware=False, warn_budgets=False)
    cfg._cancel_event = job.cancel_event
    client = LLMClient(cfg)
    client.cancel_event = job.cancel_event
    with STATE.lock:
        job.client = client
    activity = STATE.add_message(
        "activity", f"Benchmark `{benchmark_id}` on profile "
        f"'{profile or 'default'}' starting\u2026", job=job.id)
    mid = activity["id"]

    def log(line: str) -> None:
        STATE.append_message(mid, "\n" + line.rstrip())

    result = benchmarks.run_benchmark(
        profile=profile or "", benchmark_id=benchmark_id,
        base_dir=base_dir, cfg=cfg, client=client,
        config_root=current_root, current_root=current_root,
        log=log, job_id=job.id)
    if job.cancelled:
        raise CancelledError(job.stop_reason or "Stopped by user")
    data = result.to_dict()
    with STATE.lock:
        STATE.benchmark = data
    level = ("ok" if result.rubric.ok and result.model_tests.ok else
             "warn" if result.rubric.passed or result.model_tests.passed
             else "error")
    lines = [
        f"Benchmark **{result.title}** finished for profile "
        f"`{result.profile}`\u2009\u00b7\u2009`{result.model}`.",
        "",
        f"- **Holdout rubric:** {result.rubric.passed}/{result.rubric.total} "
        f"checks passed",
        f"- **Model's own tests:** {result.model_tests.passed}/"
        f"{result.model_tests.total}"
        + (" (none generated)" if not result.model_tests.ran else ""),
        f"- **Duration:** {result.duration:.1f}s \u00b7 "
        f"{int(result.stats.get('calls', 0))} calls \u00b7 "
        f"{int(result.stats.get('total_tokens', 0)):,} tokens",
        f"- **Project:** `{result.project_dir}`",
        f"- **Report:** `{result.report_path}`",
    ]
    short = result.shortcomings
    if short:
        lines += ["", "**Shortcomings detected:**"]
        lines += [f"- {item}" for item in short[:8]]
        if len(short) > 8:
            lines.append(f"- \u2026 and {len(short) - 8} more")
    lines += ["", "Use **Benchmarks \u2192 Open Generated Project** to inspect "
              "it, or open that folder from the project bar."]
    STATE.add_message("assistant", "\n".join(lines), kind="benchmark",
                      level=level, benchmark={
                          "benchmark_id": result.benchmark_id,
                          "profile": result.profile,
                          "project_dir": str(result.project_dir),
                          "score": result.score,
                          "report_path": str(result.report_path or ""),
                      })


def empty_workspace_index() -> "dict | None":
    """Synchronous Build Index for a workspace with 0 indexable files.

    Returns the 200 reply dict after writing a valid empty index and marking
    the project indexed, or None when the normal background job should run
    (files exist, no project is open, or a job already holds the slot). An
    empty workspace has nothing to chunk or summarise, so answering inline
    gives the page a definite result instead of a background job -- and never
    touches the model, even for "Build index (with summaries)".
    """
    with STATE.lock:
        root, args, cfg = STATE.root, STATE.args, STATE.cfg
        client = STATE.client
        busy = STATE.job is not None and STATE.job.active
    if root is None or busy or args is None or cfg is None:
        return None
    matcher = cli_mod._matcher(args, root)
    if index_mod.select(args.paths, root, matcher,
                        index_mod.indexable_exts(cfg)):
        return None
    idx = index_mod.build(args.paths, cfg, client=None, root=root,
                          summarise=False, matcher=matcher)
    with STATE.lock:
        STATE.idx = idx
        STATE.agent = Agent(idx, client, cfg)
        STATE.index_gen += 1
    STATE.apply_index(idx)
    STATE.add_message("system", EMPTY_INDEX_MESSAGE, kind="indexed")
    return {"ok": True, "detail": EMPTY_INDEX_MESSAGE, "indexed": True,
            "files": 0, "chunks": 0}


def build_index(job: Job, summarise: bool = True) -> None:
    """Build the index, like `pedacito index` (summaries cost one model call
    per unit, so it is an explicit action).

    WP-9004 (B-01): while summaries generate, the chat token stream is
    DETACHED and `llm_stream` telemetry is suppressed -- thousands of
    per-token deltas used to flood the chat transcript (megabytes of stream
    bubbles) and the JSONL event trace (tens of megabytes). Progress is
    reported as short system status notes plus the Terminal tab instead.
    The structural build (`summarise=False`, the Quick Index default) never
    touches the model and finishes in seconds."""
    p = _project(need_index=False)
    job.target_model = str(getattr(p.cfg, "model", "") or "")
    job.target_profile = str(getattr(p.cfg, "active_profile", "") or "")
    job.target_provider = str(getattr(p.cfg, "provider", "") or "")
    _emit_run_start(str(getattr(job, "run_id", "") or ""), p.root, p.cfg, job,
                    model=job.target_model, profile=job.target_profile,
                    provider=job.target_provider)
    with session(p, job, interactive=False, lock=False) as feed:
        client = p.client
        # (obj, name, original_value, was_instance_attr). Class-method shadows
        # (emit/_emit_direct/event) are removed on restore, not re-set, so the
        # log/feed objects are left exactly as they were found.
        restore: list[tuple] = []

        def _patch(obj, name, value):
            restore.append((obj, name, getattr(obj, name),
                            name in obj.__dict__))
            setattr(obj, name, value)

        if summarise:
            prog_msg = STATE.add_message(
                "system",
                "Building index with AI summaries: one model call per "
                "eligible unit and per file. Live progress is in the "
                "Terminal tab; the chat stays quiet until it finishes.",
                kind="indexing")
            prog_mid = int((prog_msg or {}).get("id") or 0)
            prog_state = {"calls": 0, "last_at": time.monotonic()}
            if client is not None:
                # Detach the chat stream + terminal echo for the build
                # (session() restores the originals when the job ends).
                _patch(client, "stream_callback", None)
                _patch(client, "echo_stream", False)
            # Drop `llm_stream` at the root EventLog: covers the JSONL sink,
            # the direct listeners and the session-bus sink (all funnel into
            # these two methods on the one registry instance).
            elog = events_mod.get(p.root, p.cfg)
            log = getattr(elog, "_log", elog)
            orig_emit, orig_direct = log.emit, log._emit_direct

            def _note_summary_progress() -> None:
                prog_state["calls"] += 1
                now_m = time.monotonic()
                if (prog_state["calls"] % 25 == 0
                        or (now_m - prog_state["last_at"]) >= 1.0):
                    prog_state["last_at"] = now_m
                    note = (f"Indexing with AI summaries: "
                            f"{prog_state['calls']} model call(s) completed...")
                    with STATE.lock:
                        STATE.note = note
                    if prog_mid:
                        STATE.set_message(prog_mid, text=note)
                    STATE.bus.publish("status")

            def _quiet_emit(kind, _full=False, session_id="", seq=0, **fields):
                if kind == "llm_stream":
                    return None
                return orig_emit(kind, _full=_full, session_id=session_id,
                                 seq=seq, **fields)

            def _quiet_direct(kind, _full=False, session_id="", seq=0, **fields):
                if kind == "llm_stream":
                    return None
                if kind == "call":
                    _note_summary_progress()
                return orig_direct(kind, _full=_full, session_id=session_id,
                                   seq=seq, **fields)

            _patch(log, "emit", _quiet_emit)
            _patch(log, "_emit_direct", _quiet_direct)
            # The session-bus listener calls `feed.event` by attribute at
            # event time, so an instance-level filter covers that path too.
            orig_feed_event = feed.event

            def _quiet_event(kind, f):
                if kind == "llm_stream":
                    return
                orig_feed_event(kind, f)

            _patch(feed, "event", _quiet_event)
        try:
            idx = index_mod.build(
                p.args.paths, p.cfg, client=p.client if summarise else None,
                root=p.root, summarise=summarise,
                matcher=cli_mod._matcher(p.args, p.root))
        finally:
            for obj, name, value, was_own in reversed(restore):
                if was_own:
                    setattr(obj, name, value)
                else:
                    obj.__dict__.pop(name, None)
    if _owns_state(STATE, job):
        with STATE.lock:
            STATE.idx = idx
            STATE.agent = Agent(idx, p.client, p.cfg)
            STATE.index_gen += 1
        STATE.apply_index(idx)
        if not idx.files:
            STATE.add_message("system", EMPTY_INDEX_MESSAGE, kind="indexed")
        else:
            STATE.add_message("system", f"Indexed {len(idx.chunks)} units across "
                              f"{len(idx.files)} files.", kind="indexed")


def _undo_external_writes(root) -> list[str]:
    """Revert the most recent pending external write for `root` (best effort).

    Returns the restored absolute paths (possibly empty). GUI Undo folds this
    into the same click as a workspace restore, so a broken out-of-tree host
    config is reverted even when the project tree itself had no snapshot.
    """
    try:
        from .. import external_backups
        ext = external_backups.undo_last_external_write(root)
        return [str(p) for p in ext.get("external_restored", [])]
    except Exception:
        return []


def restore_snapshot(name: str = "") -> tuple[bool, str]:
    """Copy a backup snapshot back over the working tree (`pedacito restore`).
    Files created since the snapshot stay on disk. A pending external write is
    also reverted in the same click (even when no workspace snapshot exists)."""
    with STATE.lock:
        root, cfg = STATE.root, STATE.cfg
        if STATE.job is not None and STATE.job.active:
            return False, "A job is running; wait for it or stop it first."
    idx = STATE.idx  # resolve lazy index outside STATE.lock
    if root is None:
        # Restore belongs to the workspace-backed group: with no project open
        # it reads the scratchpad's backups instead of refusing.
        root = STATE.scratchpad_path()
    snaps = workspace.list_backups(root)
    if not snaps:
        # WP F-05 / R-103: no workspace snapshot, but a pending external write
        # (an approved out-of-tree edit) must still be reverted by Undo.
        external_restored = _undo_external_writes(root)
        if external_restored:
            detail = (f"Reverted {len(external_restored)} external file(s): "
                      + ", ".join(external_restored) + ".")
            STATE.add_message("system", detail, kind="restored")
            return True, detail
        return False, "No snapshots exist for this workspace yet."
    snap = snaps[0]
    if name:
        found = [s for s in snaps if s.name == name]
        if not found:
            from .. import checkpoints as checkpoints_mod
            try:
                cp_id = checkpoints_mod.resolve_id(root, name)
            except checkpoints_mod.CheckpointError:
                cp_id = ""
            if cp_id:
                out = checkpoints_mod.restore_checkpoint(root, cp_id)
                restored_cp = out.get("restored") or []
                deleted_cp = out.get("deleted") or []
                if idx is not None and cfg is not None:
                    for rel in restored_cp:
                        idx = index_mod.reindex_file(idx, rel, cfg)
                    for rel in deleted_cp:
                        idx.forget(rel)
                    _swap_index(idx)
                detail = f"Restored {out['files']} file(s) from {out['checkpoint']}."
                if deleted_cp:
                    detail += f" Removed {len(deleted_cp)} created file(s)."
                external_restored = _undo_external_writes(root)
                if external_restored:
                    detail += (f" Reverted {len(external_restored)} external file(s): "
                               + ", ".join(external_restored) + ".")
                STATE.add_message("system", detail, kind="restored")
                return True, detail
            return False, f"Snapshot {name!r} no longer exists."
        snap = found[0]
    restored = workspace.restore(root, snap)
    if idx is not None and cfg is not None:
        for rel in restored:
            idx = index_mod.reindex_file(idx, rel, cfg)
        _swap_index(idx)
    detail = f"Restored {len(restored)} file(s) from {snap.name}."
    # WP-8501: also revert the most recent approved external file edit, so
    # GUI Undo fixes a broken host-app config in the same click.
    external_restored = _undo_external_writes(root)
    if external_restored:
        detail += f" Reverted {len(external_restored)} external file(s): " \
                  + ", ".join(external_restored) + "."
    STATE.add_message("system", detail, kind="restored")
    return True, detail


# --- the four ways of working ----------------------------------------------------

def _apply_security_choices(cfg, opts: dict) -> None:
    """Carry the GUI preflight's three-way choice into this run.

    `acknowledge_secrets` sends the request as-is (and persists the
    fingerprints); `redact_secrets` replaces every detected secret before
    the request leaves. Reset on every run so one choice never leaks into
    the next prompt.
    """
    try:
        cfg._outbound_acknowledge_secrets = bool(
            opts.get("acknowledge_secrets"))
        cfg._outbound_redact_secrets = bool(opts.get("redact_secrets"))
    except (AttributeError, TypeError, ValueError) as exc:
        logger.debug("Could not set GUI secret-redaction options: %s", exc)
        pass
    _apply_run_capability_opts(cfg, opts)


def handle_job_secret_confirmation(job, cfg, exc, *, root=None) -> str:
    """Resolve a caught outbound ``SecretConfirmationRequired`` for a GUI job.

    Routes through the interactive broker / session auto-redact policy and
    applies the safe action to this run's cloned config.  Returns the
    canonical action (``redact``, ``acknowledge``, ``auto_redact`` or
    ``cancel``); cancel raises ``CancelledError`` so nothing is sent and the
    job stops honestly.  Exposed for tests and reused by run_task/run_auto.
    """
    findings = getattr(exc, "findings", ()) or ()
    host = str(getattr(exc, "host", "") or getattr(exc, "provider", "") or "")
    action = security_mod.resolve_outbound_secret_confirmation(
        findings, host, cfg, root=root)
    if action == security_mod.SECRET_DECISION_CANCEL:
        raise CancelledError(
            "Cancelled: outbound secrets were not approved for sending.")
    try:
        msg = {
            "redact": "Outbound secrets redacted before sending.",
            "acknowledge": "Outbound secrets acknowledged for this request.",
            "auto_redact": "Auto-redacting outbound secrets for this run.",
        }.get(action, "Outbound secret confirmation handled.")
        STATE.bus.publish("security", message=msg)
    except Exception:
        pass
    try:
        if job is not None:
            job.stop_reason = str(getattr(job, "stop_reason", "") or "")
    except Exception:
        pass
    return action


_handle_secret_confirmation = handle_job_secret_confirmation


def _apply_run_capability_opts(cfg, opts: dict) -> None:
    """Apply explicit run-only capability toggles (e.g. allow_subagents).

    The per-job config is already cloned by `_project`/`session`, so this only
    affects the current run/tab and never mutates STATE.cfg or sibling tabs.
    `safe_mode` still wins for subagent delegation.
    """
    if cfg is None or not isinstance(opts, dict):
        return
    if "allow_subagents" in opts:
        value = bool(opts.get("allow_subagents"))
        if value and bool(getattr(cfg, "safe_mode", False)):
            value = False
        try:
            cfg.allow_subagents = value
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug("Could not apply allow_subagents option: %s", exc)


_TURN1_DELEGATION_PROMPT_RE = re.compile(
    r"\b(?:delegat(?:e|ed|ion)|sub-?agents?|multi[- ]model|"
    r"multi[- ]profile|multiple\s+(?:models?|workers?|profiles?|slices?)|"
    r"turn[- ]1|spawn\s+(?:the\s+)?(?:assigned\s+)?"
    r"workers?|parallel\s+(?:workers?|models?|sub-?agents?|slices?))\b",
    re.IGNORECASE)


def _prompt_requests_turn1_delegation(text: str) -> bool:
    """True when the user prompt explicitly requests multi-model/worker
    delegation (used to grant run-only `allow_subagents` for that run)."""
    body = str(text or "")
    if not body.strip() or not _TURN1_DELEGATION_PROMPT_RE.search(body):
        return False
    return True


def _extract_pin_list(values) -> list[str]:
    if not values:
        return []
    if isinstance(values, dict):
        values = [values]
    refs: list[str] = []
    for value in values if isinstance(values, (list, tuple, set)) else [values]:
        if isinstance(value, dict):
            value = (value.get("insert") or value.get("label")
                     or value.get("path") or value.get("file") or "")
        text = str(value or "").strip().lstrip("@").strip()
        if text and text not in refs:
            refs.append(text)
    return refs


def _set_pinned_refs(cfg, opts: dict) -> None:
    """Attach the composer's explicit pinned/unpinned context to this run (LH5).

    The prompt's own `@file`/`@symbol` mentions are parsed by the agent; this
    list carries the Pinned pills (and API clients' `pinned` payload) plus any
    explicitly unpinned paths (`unpinned`) and UI-inserted pin tokens
    (`inserted_pins`) so removing a pill removes forced inclusion cleanly.
    """
    refs = _extract_pin_list(opts.get("pinned"))
    unpinned = _extract_pin_list(opts.get("unpinned"))
    inserted = _extract_pin_list(opts.get("inserted_pins"))
    try:
        cfg._pinned_refs = refs
        cfg._unpinned_refs = unpinned
        cfg._inserted_pin_refs = inserted
    except (AttributeError, TypeError, ValueError) as exc:
        logger.debug("Could not pin GUI references: %s", exc)
        pass


def _report_pin_preflight(prompt: str, index_or_root, cfg) -> None:
    """Surface unresolved/ambiguous `@` pins and explicit-unpin disclosures
    cleanly before execution (LH5)."""
    if index_or_root is None:
        return
    try:
        from .. import select as select_mod
        file_refs = [
            ref for ref in (getattr(cfg, "_pinned_refs", ()) or ())
            if not str(ref).strip().lower().startswith("skill:")
        ]
        res = select_mod.resolve_prompt_pins(
            prompt, index_or_root,
            explicit_refs=file_refs,
            unpinned_refs=getattr(cfg, "_unpinned_refs", ()) or (),
            inserted_refs=getattr(cfg, "_inserted_pin_refs", ()) or (),
        )
        if res.issues:
            STATE.add_message("system", select_mod.format_pin_issues(res.issues),
                              kind="pin_notice")
        if res.disclosure:
            STATE.add_message("system", res.disclosure, kind="pin_notice")
    except Exception as exc:
        logger.debug("Pin preflight notice skipped: %s", exc)


def _active_session_store_ref() -> tuple[str, str]:
    """Return ``(session_store_id, active_branch)`` for the active GUI thread."""
    try:
        with STATE.lock:
            tid = getattr(STATE, "thread_id", "")
            threads = getattr(STATE, "threads", None) or {}
            rec = threads.get(tid) if isinstance(threads, dict) else None
            if isinstance(rec, dict):
                sid = str(rec.get("session_store_id") or "").strip()
                # The thread's branch lives under `session_store_branch`
                # (`active_branch` is the *SessionStore session's* last-forked
                # branch, which points at a sibling after a fork). Reading the
                # wrong key made every reopen bind to `""` and fall back to
                # `sess.active_branch` (the sibling), leaking fork turns into
                # the original thread's model context.
                branch = str(rec.get("session_store_branch")
                             or rec.get("active_branch") or "").strip()
                return sid, branch
    except Exception:
        pass
    return "", ""


def _attach_conversation_context(
    cfg,
    *,
    root,
    current_turn_id: str = "",
    purpose: str = "prompt",
    client=None,
    opts: dict | None = None,
):
    """Build and attach LH1 bounded, branch-aware conversation context to `cfg`."""
    from .. import conversation_ctx as conv_ctx_mod
    from .. import session_store

    sid, branch = _active_session_store_ref()
    if opts:
        sid = str(opts.get("session_store_id") or sid or "").strip()
        branch = str(opts.get("branch_name") or branch or "").strip()

    prior_snapshot = STATE.messages_snapshot()
    ctx = None
    if root is not None and sid:
        try:
            with session_store.SessionStore(root, read_only=True) as store:
                ctx = conv_ctx_mod.build_context(
                    prior_messages=prior_snapshot,
                    store=store,
                    session_id=sid,
                    branch_name=branch,
                    current_turn_id=current_turn_id,
                    cfg=cfg,
                    client=client,
                    purpose=purpose,
                )
        except Exception as exc:
            logger.debug("SessionStore context read skipped: %s", exc)
            ctx = None

    if ctx is None:
        ctx = conv_ctx_mod.build_context(
            prior_messages=prior_snapshot,
            branch_name=branch,
            current_turn_id=current_turn_id,
            cfg=cfg,
            client=client,
            purpose=purpose,
        )
    try:
        cfg._conversation_context = ctx.prompt_block
        cfg._conversation_ctx_meta = {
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


_EXECUTION_MODES = ("two_phase", "interleaved", "auto", "direct",
                    "micro_step", "deep_refactor")


def _apply_execution_mode(cfg, opts: dict) -> None:
    """Apply an explicit `execution_mode` from the `/api/run` payload to this
    run's config (WP F-05 / R-103).

    `cfg` is the per-run clone built by `jobs._project` / `_global_project`
    (`session_ctx.clone_config(STATE.cfg)`), so setting `execution_mode` here
    never mutates a sibling tab, the shared project config, or the on-disk
    config. A valid value (`two_phase`, `interleaved`, `auto`, `direct`,
    `micro_step`, `deep_refactor`) is applied verbatim and recorded in
    `sources`; an absent, empty, or invalid value is ignored so the run keeps
    the config's existing engine choice.
    """
    from ..loop.modes import resolve_loop_override
    mode, error = resolve_loop_override(
        execution_mode=opts.get("execution_mode"), loop=opts.get("loop"))
    if error or not mode:
        return
    if mode not in _EXECUTION_MODES:
        return
    cfg.execution_mode = mode
    sources = getattr(cfg, "sources", None)
    if isinstance(sources, dict):
        try:
            sources["execution_mode"] = "gui /api/run"
        except (TypeError, ValueError):
            pass


def _apply_hybrid_opts(cfg, opts: dict) -> None:
    """The Options bar's split-stage hybrid choices for this run: the
    Architect toggle plus its provider/model selector. Selecting a model
    arms hybrid even without the explicit flag; a provider-only selection
    takes the model from that profile's body. Session-scoped: run_task
    restores the previous values when the job ends."""
    if not any(k in opts for k in ("hybrid", "architect_provider",
                                   "architect_model")):
        return
    cfg.hybrid_routing = bool(opts.get("hybrid"))
    provider = str(opts.get("architect_provider") or "").strip()
    model = str(opts.get("architect_model") or "").strip()
    if provider and not model:
        body = (cfg.profiles or {}).get(provider) or {}
        model = str(body.get("model") or "").strip()
    cfg.architect_provider = provider
    cfg.architect_model = model
    if model and model != cfg.model:
        cfg.hybrid_routing = True


def run_arena(job: Job, opts: dict) -> None:
    """The 2-model sandbox arena: one prompt, two contestants, each in an
    isolated copy of the workspace. The real project stays untouched until
    the user applies a winner from the scorecard."""
    from .. import arena as arena_mod
    p = _project(need_index=False)
    prompt = compose(opts.get("text", ""), opts.get("attachments"))
    if not prompt:
        raise ConfigError("Describe the task both contestants should run.")
    model_a = opts.get("model_a") or opts.get("a") or ""
    model_b = opts.get("model_b") or opts.get("b") or ""
    if not model_a or not model_b:
        raise ConfigError("Pick two contestants (profile or provider:model).")
    _echo_user("arena", opts.get("text", "") or prompt,
               opts.get("attachments"), opts)
    cfg, root = p.cfg, p.root
    _evict_other_servers(cfg)
    with session(p, job, interactive=False, lock=True) as feed:
        state = arena_mod.run_arena_comparison(root, prompt, model_a, model_b,
                                               cfg)
        feed.end_stream()
        ca = state["contestants"]["a"]
        cb = state["contestants"]["b"]
        STATE.add_message(
            "assistant",
            f"Arena finished: A ({ca['model']}) "
            f"{'landed edits' if ca['ok'] else 'no edits'} in "
            f"{ca['elapsed_sec']}s; B ({cb['model']}) "
            f"{'landed edits' if cb['ok'] else 'no edits'} in "
            f"{cb['elapsed_sec']}s. Compare the runs and apply a winner.",
            kind="arena", arena_id=state["arena_id"])


def _security_post_run(root, cfg, files=None) -> None:
    """Refresh and announce the non-blocking workspace security banner."""
    with STATE.lock:
        STATE.index_gen += 1
    try:
        status = security_mod.security_status(
            root, cfg, files=files, use_cache=False)
        security_mod.clear_security_cache(root)
        if status.get("secrets_found") or status.get("env_unignored"):
            STATE.bus.publish("security", security=status)
    except _GUI_JOB_ERRORS as exc:
        logger.debug("Could not publish GUI security status: %s", exc)
        pass


def run_task(job: Job, opts: dict) -> None:
    """`ask`: gather, edit, and review or write. `write` is "review" (sign off
    in the page) or "apply" (write now, backups first)."""
    try:
        job._run_opts = dict(opts or {})
    except Exception:
        pass
    _ensure_index(job)
    p = _project()
    images = _extract_images(opts)
    allow_truncate = bool(opts.get("allow_truncate") or opts.get("confirm_truncate")
                          or opts.get("acknowledge_truncation"))
    task = compose(opts.get("text", ""), opts.get("attachments"),
                   allow_truncate=allow_truncate)
    if not task and images:
        task = "Inspect the attached image(s)."
    if not task:
        raise ConfigError("Describe the change you want first.")
    current_turn_id = _echo_user("task", opts.get("text", "") or task,
                                 opts.get("attachments"), opts, images=images,
                                 job=job)
    write = opts.get("write", "review")
    reviewing, apply = write == "review", write == "apply"
    plan_pref = opts.get("plan", "auto")
    steps = int(opts.get("steps") or 0)
    cfg, client, root = p.cfg, p.client, p.root
    _apply_budget_options(cfg, opts)
    _apply_security_choices(cfg, opts)
    _set_pinned_refs(cfg, opts)
    saved_allow_subagents_task = cfg.__dict__.get("allow_subagents", _MISSING)
    _perm_task = str(getattr(cfg, "permission_mode", "") or "").lower()
    _explicit_task_delegation = (
        apply and not bool(getattr(cfg, "safe_mode", False))
        and _perm_task not in ("plan", "read_only", "readonly")
        and _prompt_requests_turn1_delegation(task)
        and getattr(cfg, "_delegation_plan", None) is None
        and not opts.get("_delegation_plan")
        and not opts.get("_delegation_grants")
        and not opts.get("delegation_grants")
    )
    if _explicit_task_delegation:
        cfg.allow_subagents = True
    _report_pin_preflight(task, p.idx or root, cfg)
    _apply_execution_mode(cfg, opts)
    _align_default_thinking(cfg, task, route="task")
    # E-03 + LH1: carry prior failure ledger AND bounded active-branch history.
    _begin_turn(cfg)
    _attach_conversation_context(
        cfg, root=root, current_turn_id=current_turn_id,
        purpose="prompt", client=client, opts=opts)
    blocked = _escalation_blocked(cfg, root, opts, "task")
    if blocked:
        STATE.add_message("assistant", blocked, kind="error", level="warn",
                          **_route_fields(opts))
        return
    _record_resolved_route(cfg, "task")

    sess = session_ctx.current_session()
    sid = sess.session_id if sess is not None else "gui-default"
    from .. import leases as leases_mod
    # LH2: reserve the cross-process GPU lease BEFORE any eviction — never
    # evict before acquiring, or a sibling process can steal the GPU mid-race.
    saved_steps = cfg.max_steps
    saved_creative = cfg.creative_mode
    saved_hybrid = (cfg.hybrid_routing, cfg.architect_provider,
                    cfg.architect_model)
    prev_lease = getattr(sess, "model_lease", None) if sess is not None else None
    lease = leases_mod.default_lease_manager().acquire(
        sid, cfg.base_url, cfg.model, cfg=cfg,
        priority=leases_mod.LeasePriority.NORMAL,
        cancel_event=job.cancel_event)
    try:
        if sess is not None:
            sess.model_lease = lease
        _evict_other_servers(cfg)
        _apply_hybrid_opts(cfg, opts)
        if steps > 0:
            cfg.max_steps = steps
        if "creative" in opts:
            cfg.creative_mode = bool(opts.get("creative"))
        with session(p, job, interactive=True, lock=apply) as feed, \
                _JobBudgetScope(job, cfg, root) as budget:
            budget.guard()
            # WP-8102: session() installed a per-job client on `p`; use it (not
            # the shared client captured above) so streaming/cancel/stats are
            # this job's alone.
            client = p.client
            if opts.get("reindex"):
                _refresh_index(p)
                p.agent.index = STATE.idx
            if not _budget_active(cfg):
                client.warmup()
            idx = STATE.idx
            want_plan = plan_pref == "always" or (
                plan_pref == "auto" and plan_mod.should_plan(task, idx, cfg))
            if want_plan and not reviewing:
                started = _now()
                def _bind_plan(path):
                    with STATE.lock:
                        STATE.plan_path = Path(path)

                if images:
                    cfg._task_images = list(images)
                try:
                    code = plan_mod.run_planned(root, cfg, client, idx, task,
                                                apply=apply, on_plan=_bind_plan)
                finally:
                    if images and hasattr(cfg, "_task_images"):
                        delattr(cfg, "_task_images")
                _note_plan_dir(root, started)
                detail = budget.check_refusal()
                if detail:
                    raise BudgetExceeded(detail)
                if apply:
                    _refresh_index(p)
                feed.end_stream()
                STATE.add_message(
                    "assistant", "Plan finished." if code == 0 else
                    "Plan stopped before every step finished \u2014 see the "
                    "Plan tab and terminal.",
                    kind="result", level="ok" if code == 0 else "warn",
                    plan=True, stats=_usage_stats(client),
                    **_job_inline_meta(job), **_route_fields(opts))
                return
            tr = None
            for _sec_try in range(2):
                try:
                    tr = loop.run_task(root, cfg, client, p.agent, idx, task,
                                       apply=apply, review=reviewing,
                                       images=images or None)
                    break
                except SecretConfirmationRequired as _sec_exc:
                    _sec_action = handle_job_secret_confirmation(
                        job, cfg, _sec_exc, root=root)
                    if _sec_try:
                        raise
            job.checkpoint_id = str(getattr(tr, "checkpoint_id", "") or "")
            try:
                from ..loop.types import timeout_stop_info
                _cfg_t = getattr(client, "cfg", None) or cfg
                _tr_stop = str(getattr(tr, "stop_reason", "") or "")
                _tr_err = (str(getattr(tr, "terminal_error", "") or "")
                           or str(getattr(tr, "budget_reason", "") or ""))
                _t_rs, _t_msg = timeout_stop_info(
                    _tr_stop, _tr_err, cfg=_cfg_t,
                    preferred=str(getattr(job, "_timeout_reason", "") or ""),
                    extra=str(getattr(tr, "reply", "") or ""))
                if _t_rs:
                    try:
                        tr.stop_reason = _t_rs
                        tr.terminal_error = _t_msg
                        tr.budget_hit = True
                        tr.budget_reason = _t_rs
                    except Exception:
                        pass
                    job._timeout_reason = _t_msg
                    job.stop_reason = _t_msg
                    job.last_task_stop_reason = _t_msg
                    job.last_task_error = _t_msg
            except Exception:
                pass
            if (getattr(tr, "ok", None) is False
                    and not job.cancelled and not job.terminal_status):
                job.terminal_status = "failed"
                _tr_term = str(getattr(tr, "terminal_error", "") or "")
                own_reason = (
                    _tr_term if _tr_term.startswith("Timed out:")
                    else str(getattr(job, "last_task_stop_reason", "") or "")
                    or _tr_term
                    or str(getattr(tr, "budget_reason", "") or "")
                    or "task failed")
                if (not job.stop_reason or job.stop_reason == "failed"
                        or (not _budget_abort_stop_reason(own_reason)
                            and not _budget_abort_stop_reason(
                                job.stop_reason))):
                    job.stop_reason = own_reason
            # Check Stop right after the commit window (R1 cooperative Stop):
            # an atomic batch already in flight finishes safely (never
            # interrupted mid-transaction), but the outcome must be reported
            # honestly as cancelled -- not as a silent success -- noting any
            # committed files that Restore can undo.
            if job.cancel_event.is_set() or job.cancelled:
                if getattr(tr, "idx", None) is not None:
                    _swap_index(tr.idx)
                if apply:
                    _refresh_index(p)
                feed.end_stream()
                _note_cancelled_after_commit(
                    job, _committed_files_from_result(
                        tr, reviewing=reviewing),
                    reviewing=reviewing)
                return
            tr_stop, is_budget_abort, parent_non_budget, detail = (
                _parent_task_budget_outcome(job, tr, budget))
            if detail:
                stop = tr_stop or _budget_abort_stop_reason(
                    detail, getattr(job, "last_task_error", "")) \
                    or "budget_stop"
                job.terminal_status = job.terminal_status or "failed"
                if (not job.stop_reason or job.stop_reason == "failed"
                        or not _budget_abort_stop_reason(job.stop_reason)):
                    job.stop_reason = stop
                _post_task_result(
                    tr, client, reviewing, opts, job=job,
                    stop_reason=stop, feed=feed, aborted=True)
                if not getattr(job, "_aborted_assistant_mid", 0):
                    _finalize_aborted_assistant(
                        STATE, job, text=str(getattr(tr, "reply", "") or detail),
                        stop_reason=stop, feed=feed,
                        stats=getattr(tr, "stats", None) or _usage_stats(client),
                        extra={"kind": "result", "level": "warn",
                               **_route_fields(opts)})
                raise BudgetExceeded(detail)
            _swap_index(tr.idx)
            if apply:
                # Pick up anything the run created beyond its edit results
                # (tool writes, generated files) so the tree and symbol
                # count are current the moment the job ends.
                _refresh_index(p)
            if is_budget_abort:
                stop = tr_stop or _budget_abort_stop_reason(
                    job.stop_reason, getattr(job, "last_task_error", "")) \
                    or "budget_stop"
                job.stop_reason = job.stop_reason or stop
                if not job.terminal_status:
                    job.terminal_status = "failed"
                _post_task_result(
                    tr, client, reviewing, opts, job=job,
                    stop_reason=stop, feed=feed, aborted=True)
                if not getattr(job, "_aborted_assistant_mid", 0):
                    _finalize_aborted_assistant(
                        STATE, job, text=str(getattr(tr, "reply", "") or stop),
                        stop_reason=stop, feed=feed,
                        stats=getattr(tr, "stats", None) or _usage_stats(client),
                        extra={"kind": "result", "level": "warn",
                               **_route_fields(opts)})
            else:
                feed.end_stream()
                _post_task_result(tr, client, reviewing, opts, job=job)
    finally:
        active_lease = getattr(sess, "model_lease", None) if sess is not None else lease
        if sess is not None:
            sess.model_lease = prev_lease
        try:
            if active_lease is not None:
                active_lease.release()
        finally:
            if active_lease is not lease:
                lease.release()
        cfg.max_steps = saved_steps
        cfg.creative_mode = saved_creative
        (cfg.hybrid_routing, cfg.architect_provider,
         cfg.architect_model) = saved_hybrid
        if locals().get("_explicit_task_delegation"):
            if saved_allow_subagents_task is _MISSING:
                cfg.__dict__.pop("allow_subagents", None)
            else:
                cfg.allow_subagents = saved_allow_subagents_task
        _security_post_run(root, cfg)


def _now() -> float:
    return time.time()


def _note_plan_dir(root: Path, since: float) -> None:
    d = Path(root) / ".pedacito" / "plans"
    try:
        newest = max((f for f in d.glob("*.md") if f.stat().st_mtime >= since - 1),
                     key=lambda f: f.stat().st_mtime, default=None)
    except OSError:
        newest = None
    if newest is not None:
        with STATE.lock:
            STATE.plan_path = newest


# --- WP-9902 live running token/USD telemetry -------------------------------

_LIVE_TOKEN_KEYS = ("input", "cached", "cache_write", "output", "reasoning")
_LIVE_TELEMETRY_LOCK = threading.RLock()


def _empty_token_bucket() -> dict:
    return {"input": 0, "cached": 0, "cache_write": 0, "fresh_input": 0,
            "output": 0, "reasoning": 0, "total": 0}


def _client_stats_snapshot(client) -> dict:
    if client is None:
        return {}
    lock = getattr(client, "_stats_lock", None) or threading.RLock()
    try:
        with lock:
            stats = dict(getattr(client, "stats", None) or {})
    except Exception:
        stats = {}
    return stats


def _fresh_from_counts(input_tokens: int, cached: int, written: int,
                       explicit=None) -> int:
    try:
        if explicit is not None:
            n = int(explicit)
            if n >= 0:
                return n
    except (TypeError, ValueError):
        pass
    return max(0, int(input_tokens or 0) - int(cached or 0)
               - int(written or 0))


def _tokens_from_stats(stats: dict) -> dict:
    if not isinstance(stats, dict):
        return _empty_token_bucket()
    inp = max(0, int(stats.get("prompt_tokens")
                     or stats.get("tokens_in") or 0))
    out = max(0, int(stats.get("completion_tokens")
                     or stats.get("tokens_out") or 0))
    cached = max(0, int(stats.get("cached_tokens") or 0))
    written = max(0, int(stats.get("cache_write_tokens") or 0))
    explicit_fresh = (stats.get("fresh_input_tokens")
                      if "fresh_input_tokens" in stats else None)
    return {
        "input": inp,
        "cached": cached,
        "cache_write": written,
        "fresh_input": _fresh_from_counts(inp, cached, written,
                                          explicit_fresh),
        "output": out,
        "reasoning": max(0, int(stats.get("reasoning_tokens") or 0)),
        "total": inp + out,
    }


def _split_client_stats(stats: dict) -> tuple[dict, dict, float, float]:
    """Split client stats into own vs subagent buckets using ``by_site``."""
    total_tok = _tokens_from_stats(stats)
    total_cost = float((stats or {}).get("cost") or 0.0)
    by_site = (stats or {}).get("by_site")
    sub_row = by_site.get("subagent") if isinstance(by_site, dict) else None
    if not isinstance(sub_row, dict):
        return total_tok, _empty_token_bucket(), total_cost, 0.0
    sub_in = max(0, int(sub_row.get("prompt_tokens") or 0))
    sub_out = max(0, int(sub_row.get("completion_tokens") or 0))
    sub_cached = max(0, int(sub_row.get("cached_tokens") or 0))
    sub_written = max(0, int(sub_row.get("cache_write_tokens") or 0))
    sub_cost = max(0.0, float(sub_row.get("cost") or 0.0))
    sub_explicit_fresh = (
        sub_row.get("fresh_input_tokens")
        if "fresh_input_tokens" in sub_row else None)
    sub_fresh = _fresh_from_counts(
        sub_in, sub_cached, sub_written, sub_explicit_fresh)
    sub_tok = {
        "input": sub_in,
        "cached": sub_cached,
        "cache_write": sub_written,
        "fresh_input": sub_fresh,
        "output": sub_out,
        "reasoning": max(0, int(sub_row.get("reasoning_tokens") or 0)),
        "total": sub_in + sub_out,
    }
    own_tok = {
        "input": max(0, total_tok["input"] - sub_in),
        "cached": max(0, total_tok["cached"] - sub_cached),
        "cache_write": max(0, total_tok["cache_write"] - sub_written),
        "fresh_input": max(0, total_tok["fresh_input"] - sub_fresh),
        "output": max(0, total_tok["output"] - sub_out),
        "reasoning": max(0, total_tok["reasoning"] - sub_tok["reasoning"]),
        "total": max(0, total_tok["total"] - sub_tok["total"]),
    }
    return own_tok, sub_tok, max(0.0, total_cost - sub_cost), sub_cost


def _job_live_scope(job, cfg):
    scope = getattr(job, "_budget_scope", None) if job is not None else None
    ledger = getattr(scope, "ledger", None) if scope is not None else None
    root_task_id = ""
    if scope is not None:
        root_task_id = str(
            getattr(scope, "root_task_id", "")
            or getattr(ledger, "root_task_id", "")
            or ""
        ).strip()
    if not root_task_id and job is not None:
        root_task_id = str(
            getattr(job, "budget_root_task_id", "")
            or getattr(job, "_usage_root_task_id", "")
            or ""
        ).strip()
    if ledger is None and cfg is not None:
        try:
            ledger = getattr(cfg, "_billing_ledger", None)
        except Exception:
            ledger = None
    if not root_task_id and ledger is not None:
        root_task_id = str(getattr(ledger, "root_task_id", "") or "").strip()
    return ledger, root_task_id


def _normalized_token_bucket(tok, *,
                             fresh_explicit=None) -> dict:
    src = tok if isinstance(tok, dict) else {}
    inp = max(0, int(src.get("input") or 0))
    cached = max(0, int(src.get("cached") or 0))
    written = max(0, int(src.get("cache_write")
                         or src.get("cache_write_tokens") or 0))
    out = max(0, int(src.get("output") or 0))
    reasoning = max(0, int(src.get("reasoning") or 0))
    explicit_fresh = fresh_explicit
    if explicit_fresh is None and "fresh_input" in src:
        explicit_fresh = src.get("fresh_input")
    fresh = _fresh_from_counts(inp, cached, written, explicit_fresh)
    return {
        "input": inp,
        "cached": cached,
        "cache_write": written,
        "fresh_input": fresh,
        "output": out,
        "reasoning": reasoning,
        "total": max(0, int(src.get("total") or 0) or (inp + out)),
    }


def _job_prior_session(job, state) -> dict:
    for holder in (job, getattr(job, "_budget_scope", None),
                   state):
        if holder is None:
            continue
        val = getattr(holder, "prior_session", None)
        if not isinstance(val, dict):
            val = getattr(holder, "_prior_session", None)
        if not isinstance(val, dict):
            val = getattr(holder, "resume_prior_session", None)
        if isinstance(val, dict) and val:
            return val
    return {}


def _active_subagents_count(job) -> int:
    if job is None:
        return 0
    active = getattr(job, "_live_active_subagents", None)
    if isinstance(active, dict):
        return max(0, len(active))
    if isinstance(active, set):
        return max(0, len(active))
    try:
        tracked = int(getattr(job, "_live_active_subagent_count", 0) or 0)
    except (TypeError, ValueError):
        tracked = 0
    if tracked > 0:
        return tracked
    subs = getattr(job, "subagents", None)
    if isinstance(subs, (list, tuple)) and subs:
        terminal = {"done", "failed", "error", "cancelled", "canceled",
                    "interrupted", "stopped", "timeout"}
        count = 0
        for item in subs:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "").strip().lower()
            if status and status not in terminal:
                count += 1
        return count
    return 0


def _session_prior_usage(state) -> dict:
    """Cumulative prior-session spend for Resume continuity.

    Reads the last job's durable task ledger (plus any prior chain already
    carried into that job) so an explicit Resume can both display session
    spend and enforce the remaining strict session cap.
    """
    if state is None:
        return {}
    job = getattr(state, "job", None)
    scope = getattr(job, "_budget_scope", None) if job is not None else None
    ledger = getattr(scope, "ledger", None) if scope is not None else None
    root_id = ""
    if scope is not None:
        root_id = str(
            getattr(scope, "root_task_id", "")
            or getattr(ledger, "root_task_id", "")
            or "").strip()
    if ledger is None:
        cfg = getattr(state, "cfg", None)
        if cfg is not None:
            try:
                from .. import billing as _billing
                ledger = _billing.current_ledger(cfg)
            except Exception:
                ledger = None
        if ledger is not None and not root_id:
            root_id = str(getattr(ledger, "root_task_id", "") or "").strip()
    if ledger is None:
        prior = getattr(state, "resume_prior_session", None)
        return dict(prior) if isinstance(prior, dict) else {}
    try:
        summary = ledger.live_usage_summary(root_task_id=root_id or None)
    except Exception:
        summary = {}
    if not isinstance(summary, dict):
        summary = {}
    own = summary.get("own_tokens") or {}
    sub = summary.get("subagent_tokens") or {}
    tokens = {}
    for key in ("input", "cached", "cache_write", "output", "reasoning"):
        tokens[key] = (max(0, int(own.get(key) or 0))
                       + max(0, int(sub.get(key) or 0)))
    tokens["total"] = tokens["input"] + tokens["output"]
    cost = round(float(summary.get("inclusive_cost_usd") or 0.0), 6)
    calls = int(summary.get("calls")
                or summary.get("attempts") or 0)
    root = str(root_id or getattr(ledger, "root_task_id", "") or "")
    prev = getattr(job, "_prior_session", None) if job is not None else None
    if isinstance(prev, dict) and prev:
        cost = round(cost + float(prev.get("cost_usd") or 0.0), 6)
        calls += int(prev.get("call_count") or 0)
        ptok = prev.get("tokens") if isinstance(prev.get("tokens"), dict) else {}
        for key in ("input", "cached", "cache_write", "output", "reasoning"):
            tokens[key] += max(0, int(ptok.get(key) or 0))
        tokens["total"] = tokens["input"] + tokens["output"]
    return {
        "cost_usd": cost,
        "call_count": calls,
        "root_task_id": root,
        "tokens": tokens,
    }


def live_telemetry_snapshot(state=None, job=None) -> dict:
    """Stable additive live running token/USD telemetry contract (WP-9902).

    Returned by ``/api/state`` (``live_telemetry``), the SSE ``usage`` event
    and dedicated ``live_telemetry`` SSE events. Own tokens/cost come from the
    current job ledger (coordinator entries) and delegated child entries are
    reported separately as subagent/inclusive spend; in-memory client stats
    backfill before the first durable ledger entry settles.
    """
    if state is None and job is not None:
        state = getattr(job, "_state", None)
    if state is None:
        try:
            from .core import STATE as _STATE
            state = _STATE
        except Exception:
            state = None
    if job is None and state is not None:
        job = getattr(state, "job", None)
    running = bool(
        job is not None
        and getattr(job, "active", False)
        and not job_is_internal_boot(job, state))
    cfg = None
    client = None
    if state is not None:
        try:
            cfg = getattr(state, "cfg", None)
            client = getattr(state, "client", None)
        except Exception:
            cfg = client = None
    if job is not None:
        jcfg = getattr(job, "_state", None)
        if cfg is None and jcfg is not None:
            cfg = getattr(jcfg, "cfg", None)
        jclient = getattr(job, "client", None)
        if jclient is not None:
            client = jclient
    if cfg is None and client is not None:
        cfg = getattr(client, "cfg", None)

    own_tok = _empty_token_bucket()
    sub_tok = _empty_token_bucket()
    own_fresh_explicit: int | None = None
    sub_fresh_explicit: int | None = None
    own_cost = 0.0
    sub_cost = 0.0
    call_count = 0
    cap_usd: float | None = None
    ledger, root_id = _job_live_scope(job, cfg)
    ledger_has_usage = False
    if ledger is not None:
        try:
            summary = ledger.live_usage_summary(root_task_id=root_id or None)
        except Exception:
            summary = None
        if isinstance(summary, dict):
            own_tok = dict(summary.get("own_tokens") or _empty_token_bucket())
            sub_tok = dict(summary.get("subagent_tokens") or _empty_token_bucket())
            if "own_fresh_input_tokens" in summary:
                own_fresh_explicit = int(
                    summary.get("own_fresh_input_tokens") or 0)
            if "subagent_fresh_input_tokens" in summary:
                sub_fresh_explicit = int(
                    summary.get("subagent_fresh_input_tokens") or 0)
            own_cost = float(summary.get("cost_usd") or 0.0)
            sub_cost = float(summary.get("subagent_cost_usd") or 0.0)
            cap_usd = summary.get("cap_usd")
            call_count = int(summary.get("calls")
                             or summary.get("attempts") or 0)
            ledger_has_usage = bool(
                any(int(own_tok.get(k) or 0) for k in _LIVE_TOKEN_KEYS)
                or any(int(sub_tok.get(k) or 0) for k in _LIVE_TOKEN_KEYS)
                or own_cost > 0.0 or sub_cost > 0.0
            )

    stats = _client_stats_snapshot(client)
    if not ledger_has_usage:
        s_own, s_sub, s_own_cost, s_sub_cost = _split_client_stats(stats)
        own_tok, sub_tok = s_own, s_sub
        own_cost, sub_cost = s_own_cost, s_sub_cost
        call_count = int(stats.get("calls") or 0) if isinstance(stats, dict) else 0
        if s_own_cost == 0.0 and s_own["total"] == 0 and s_sub_cost == 0.0 \
                and s_sub["total"] == 0:
            # Fall back to event-derived job accumulators, then the active run
            # collector (captures test doubles that only feed note_event).
            ev_own = getattr(job, "_live_own_usage", None) if job is not None else None
            if isinstance(ev_own, dict) and (
                int(ev_own.get("input") or 0)
                or int(ev_own.get("output") or 0)
                or float(ev_own.get("cost_usd") or 0.0)
            ):
                own_tok = _normalized_token_bucket(ev_own)
                own_cost = float(ev_own.get("cost_usd") or 0.0)
            else:
                run = getattr(job, "_run_telemetry", None) if job is not None else None
                if run is not None:
                    try:
                        sm = run.summary()
                    except Exception:
                        sm = {}
                    if sm:
                        own_tok = _normalized_token_bucket({
                            "input": int(sm.get("prompt_tokens") or 0),
                            "cached": 0,
                            "output": int(sm.get("completion_tokens") or 0),
                            "reasoning": int(sm.get("reasoning_tokens") or 0),
                            "total": int(sm.get("total_tokens") or 0)
                            or int(sm.get("prompt_tokens") or 0)
                            + int(sm.get("completion_tokens") or 0),
                        })
        if call_count <= 0 and job is not None:
            call_count = int(getattr(job, "_live_call_count", 0) or 0)
        if call_count <= 0:
            run = getattr(job, "_run_telemetry", None) if job is not None else None
            if run is not None:
                try:
                    call_count = int(run.summary().get("calls") or 0)
                except Exception:
                    pass
    if sub_tok.get("total", 0) == 0 and sub_cost == 0.0 and job is not None:
        ev_sub = getattr(job, "_live_subagent_usage", None)
        if isinstance(ev_sub, dict):
            sub_tok = _normalized_token_bucket({
                "input": int(ev_sub.get("tokens_in") or 0),
                "cached": int(ev_sub.get("cached_tokens") or 0),
                "cache_write": int(ev_sub.get("cache_write_tokens") or 0),
                "fresh_input": ev_sub.get("fresh_input_tokens"),
                "output": int(ev_sub.get("tokens_out") or 0),
                "reasoning": int(ev_sub.get("reasoning_tokens") or 0),
                "total": int(ev_sub.get("tokens_in") or 0)
                + int(ev_sub.get("tokens_out") or 0),
            })
            sub_cost = float(ev_sub.get("cost_usd") or 0.0)

    if cap_usd is None:
        strict_hint = bool(
            getattr(job, "budget_mode", "") == "strict"
            or getattr(cfg, "strict_cost_budget", False)
        )
        raw_cap = float(
            getattr(job, "budget_cap_usd", 0.0)
            or getattr(cfg, "max_cost", 0.0) or 0.0
        )
        if strict_hint and raw_cap > 0.0:
            cap_usd = raw_cap
    if cap_usd is not None:
        try:
            cap_usd = max(0.0, float(cap_usd))
        except (TypeError, ValueError):
            cap_usd = None

    own_tok = _normalized_token_bucket(own_tok, fresh_explicit=own_fresh_explicit)
    sub_tok = _normalized_token_bucket(sub_tok, fresh_explicit=sub_fresh_explicit)
    own_cost = round(max(0.0, float(own_cost or 0.0)), 6)
    sub_cost = round(max(0.0, float(sub_cost or 0.0)), 6)
    prior = _job_prior_session(job, state)
    prior_cost = round(max(0.0, float(prior.get("cost_usd") or 0.0)), 6)
    inclusive = round(prior_cost + own_cost + sub_cost, 6)
    # The ledger cap already carries the REDUCED remaining session budget
    # (`_consume_prior_session` subtracts the prior spend once), so the flat
    # remaining must NOT subtract the prior spend a second time -- it is the
    # full session cap minus ALL spend so far (own + delegated this run).
    remaining = (
        max(0.0, round(cap_usd - own_cost - sub_cost, 6))
        if cap_usd is not None else None
    )
    turn = getattr(job, "_live_turn", None) if job is not None else None
    if not isinstance(turn, dict):
        turn = {}
    if not turn and client is not None:
        turn = {
            "tokens_in": int(getattr(client, "last_prompt_tokens", 0) or 0),
            "tokens_out": int(getattr(client, "last_completion_tokens", 0) or 0),
            "cost_usd": 0.0,
        }
    turn_out = {
        "tokens_in": int(turn.get("tokens_in") or 0),
        "tokens_out": int(turn.get("tokens_out") or 0),
        "cost_usd": round(max(0.0, float(turn.get("cost_usd") or 0.0)), 6),
    }
    total_cached = own_tok["cached"] + sub_tok["cached"]
    total_write = own_tok["cache_write"] + sub_tok["cache_write"]
    total_fresh = own_tok["fresh_input"] + sub_tok["fresh_input"]
    total_output = own_tok["output"] + sub_tok["output"]
    total_input = own_tok["input"] + sub_tok["input"]
    total_reasoning = own_tok["reasoning"] + sub_tok["reasoning"]
    cache_hit_pct = (
        round(total_cached / (total_cached + total_fresh) * 100, 2)
        if (total_cached + total_fresh) > 0 else 0.0
    )
    context_tokens = int(getattr(client, "last_prompt_tokens", 0) or 0) \
        if client is not None else 0
    if context_tokens <= 0:
        context_tokens = own_tok["input"]
    context_window = 0
    if client is not None:
        try:
            context_window = int(getattr(client, "context_tokens", 0) or 0)
        except Exception:
            context_window = 0
    if context_window <= 0 and cfg is not None:
        try:
            context_window = int(getattr(cfg, "context_tokens", 0) or 0)
        except Exception:
            context_window = 0
    context_fill_pct = (
        round(context_tokens / context_window * 100, 2)
        if context_window > 0 else 0.0
    )
    tok_per_s = 0.0
    if client is not None:
        for attr in ("last_tok_per_s", "last_decode_tok_per_s",
                     "avg_tok_per_s"):
            try:
                val = float(getattr(client, attr, 0.0) or 0.0)
            except (TypeError, ValueError):
                val = 0.0
            if val > 0.0:
                tok_per_s = val
                break
    if tok_per_s <= 0.0 and job is not None:
        try:
            tok_per_s = max(0.0, float(
                getattr(job, "_live_tok_per_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            tok_per_s = 0.0
    tok_per_s = round(tok_per_s, 1)
    prior_tok = (prior.get("tokens")
                 if isinstance(prior.get("tokens"), dict) else {})
    prior_input = max(0, int(prior_tok.get("input") or 0))
    prior_cached = max(0, int(prior_tok.get("cached") or 0))
    prior_write = max(0, int(prior_tok.get("cache_write") or 0))
    prior_output = max(0, int(prior_tok.get("output") or 0))
    prior_reasoning = max(0, int(prior_tok.get("reasoning") or 0))
    prior_total = int(prior_tok.get("total") or 0) or (
        prior_input + prior_output)
    prior_fresh = _fresh_from_counts(
        prior_input, prior_cached, prior_write,
        prior_tok.get("fresh_input") if "fresh_input" in prior_tok else None)
    prior_calls = max(0, int(prior.get("call_count") or 0))
    session_tokens = {
        "input": prior_input + total_input,
        "cached": prior_cached + total_cached,
        "cache_write": prior_write + total_write,
        "fresh_input": prior_fresh + total_fresh,
        "output": prior_output + total_output,
        "reasoning": prior_reasoning + total_reasoning,
        "total": prior_total + own_tok["total"] + sub_tok["total"],
    }
    active_subagents = _active_subagents_count(job)
    session = {
        "cost_usd": inclusive,
        "call_count": prior_calls + int(call_count or 0),
        "tokens": session_tokens,
    }
    session_cap = (
        round(cap_usd + prior_cost, 9) if cap_usd is not None else None)
    remaining_session = (
        max(0.0, round(cap_usd - own_cost - sub_cost, 6))
        if cap_usd is not None else None)
    snap = {
        "running": running,
        "tokens": own_tok,
        "subagent_tokens": sub_tok,
        "cost_usd": own_cost,
        "subagent_cost_usd": sub_cost,
        "inclusive_cost_usd": inclusive,
        "cap_usd": cap_usd,
        "remaining_usd": remaining,
        "prior_spend_usd": prior_cost,
        "prior_cost_usd": prior_cost,
        "session_cost_usd": round(prior_cost + own_cost, 6),
        "inclusive_session_cost_usd": inclusive,
        "session_cap_usd": session_cap,
        "remaining_session_budget_usd": remaining_session,
        "session_tokens": session_tokens,
        "turn": turn_out,
        "fresh_input_tokens": total_fresh,
        "cached_tokens": total_cached,
        "cache_write_tokens": total_write,
        "output_tokens": total_output,
        "reasoning_tokens": total_reasoning,
        "cache_hit_pct": cache_hit_pct,
        "context_tokens": context_tokens,
        "context_window": context_window,
        "context_fill_pct": context_fill_pct,
        "call_count": int(call_count or 0),
        "model_calls": int(call_count or 0),
        "calls": int(call_count or 0),
        "active_subagents": active_subagents,
        "active_subagent_count": active_subagents,
        "tok_per_s": tok_per_s,
        "tok_per_sec": tok_per_s,
        "session": session,
    }
    if job is not None:
        try:
            job.live_telemetry = dict(snap)
            job._live_telemetry = dict(snap)
            job._live_telemetry_at = time.time()
        except Exception:
            pass
    return snap


def _subagent_event_key(f: dict) -> str:
    run_id = str(f.get("run_id") or "").strip()
    child = str(f.get("child_id") or "").strip()
    attempt = str(f.get("attempt_id") or "").strip()
    if child:
        return f"{run_id}|{child}|{attempt}"
    sess = str(f.get("session_id") or f.get("parent_session_id") or "").strip()
    return f"{run_id}|{sess or 'unknown'}|{attempt}"


def _live_subagent_started(job, f: dict) -> None:
    with _LIVE_TELEMETRY_LOCK:
        active = getattr(job, "_live_active_subagents", None)
        if not isinstance(active, dict):
            active = {}
            try:
                job._live_active_subagents = active
            except Exception:
                return
        terminal = getattr(job, "_live_terminal_subagents", None)
        if not isinstance(terminal, set):
            terminal = set()
            try:
                job._live_terminal_subagents = terminal
            except Exception:
                pass
        key = _subagent_event_key(f)
        if key in terminal:
            return
        active[key] = {
            "child_id": str(f.get("child_id") or ""),
            "run_id": str(f.get("run_id") or ""),
            "attempt_id": str(f.get("attempt_id") or ""),
        }


def _live_subagent_ended(job, f: dict) -> None:
    with _LIVE_TELEMETRY_LOCK:
        active = getattr(job, "_live_active_subagents", None)
        if not isinstance(active, dict):
            active = {}
            try:
                job._live_active_subagents = active
            except Exception:
                return
        terminal = getattr(job, "_live_terminal_subagents", None)
        if not isinstance(terminal, set):
            terminal = set()
            try:
                job._live_terminal_subagents = terminal
            except Exception:
                pass
        key = _subagent_event_key(f)
        run_id = str(f.get("run_id") or "").strip()
        child = str(f.get("child_id") or "").strip()
        if key in active:
            active.pop(key, None)
        elif child:
            prefix = f"{run_id}|{child}|"
            for existing in list(active):
                if existing == key or existing.startswith(prefix):
                    active.pop(existing, None)
        terminal.add(key)
        if child and key.split("|")[2] == "":
            terminal.add(f"{run_id}|{child}|")


def update_live_telemetry_event(state, kind: str, fields: dict | None = None,
                                *, job=None) -> dict:
    """Fold one live event into job-local turn/subagent accumulators."""
    job = job or (getattr(state, "job", None) if state is not None else None)
    if job is None:
        return live_telemetry_snapshot(state, None)
    f = dict(fields or {})
    if kind == "call":
        is_child = bool(str(f.get("child_id") or "").strip()) \
            or str(f.get("site") or "").strip().lower() == "subagent"
        try:
            inp = int(f.get("prompt_tokens")
                      or f.get("input_tokens") or 0)
            out = int(f.get("completion_tokens")
                      or f.get("output_tokens") or 0)
            cached = int(f.get("cached_tokens") or 0)
            written = int(f.get("cache_write_tokens")
                          or f.get("cache_write") or 0)
            reasoning = int(f.get("reasoning_tokens") or 0)
            cost = float(f.get("cost")
                         if f.get("cost") is not None
                         else f.get("cost_usd") or 0.0)
            fresh_explicit = (f.get("fresh_input_tokens")
                              if "fresh_input_tokens" in f
                              else f.get("fresh_input"))
        except (TypeError, ValueError):
            inp = out = cached = written = reasoning = 0
            fresh_explicit = None
            cost = 0.0
        fresh = _fresh_from_counts(inp, cached, written, fresh_explicit)
        try:
            tok_s = float(f.get("tok_per_s")
                          if f.get("tok_per_s") is not None
                          else f.get("tok_per_sec") or 0.0)
        except (TypeError, ValueError):
            tok_s = 0.0
        with _LIVE_TELEMETRY_LOCK:
            try:
                job._live_call_count = int(
                    getattr(job, "_live_call_count", 0) or 0) + 1
                if tok_s > 0:
                    job._live_tok_per_s = tok_s
            except Exception:
                pass
            if not is_child:
                try:
                    job._live_turn = {
                        "tokens_in": inp,
                        "tokens_out": out,
                        "cost_usd": cost,
                    }
                    prev = getattr(job, "_live_own_usage", None)
                    if not isinstance(prev, dict):
                        prev = {}
                    job._live_own_usage = {
                        "input": int(prev.get("input") or 0) + inp,
                        "cached": int(prev.get("cached") or 0) + cached,
                        "cache_write": int(prev.get("cache_write") or 0)
                        + written,
                        "fresh_input": int(prev.get("fresh_input") or 0)
                        + fresh,
                        "output": int(prev.get("output") or 0) + out,
                        "reasoning": int(prev.get("reasoning") or 0)
                        + reasoning,
                        "total": int(prev.get("total") or 0) + inp + out,
                        "cost_usd": float(prev.get("cost_usd") or 0.0)
                        + cost,
                    }
                except Exception:
                    pass
            else:
                try:
                    prev = getattr(job, "_live_subagent_usage", None)
                    if not isinstance(prev, dict):
                        prev = {}
                    job._live_subagent_usage = {
                        "tokens_in": int(prev.get("tokens_in") or 0) + inp,
                        "tokens_out": int(prev.get("tokens_out") or 0) + out,
                        "cached_tokens": int(prev.get("cached_tokens") or 0)
                        + cached,
                        "cache_write_tokens": int(
                            prev.get("cache_write_tokens") or 0) + written,
                        "fresh_input_tokens": int(
                            prev.get("fresh_input_tokens") or 0) + fresh,
                        "reasoning_tokens": int(
                            prev.get("reasoning_tokens") or 0) + reasoning,
                        "cost_usd": float(prev.get("cost_usd") or 0.0)
                        + cost,
                    }
                except Exception:
                    pass
    elif kind in ("subagent_start", "subagent_started"):
        _live_subagent_started(job, f)
    elif kind in ("subagent_finished", "subagent_failed",
                  "subagent_cancel", "subagent_cancelled",
                  "subagent_error"):
        _live_subagent_ended(job, f)
        try:
            if any(k in f for k in ("tokens_in", "tokens_out", "cost_usd")):
                with _LIVE_TELEMETRY_LOCK:
                    prev = getattr(job, "_live_subagent_usage", None)
                    if not isinstance(prev, dict):
                        prev = {}
                    job._live_subagent_usage = {
                        "tokens_in": max(int(prev.get("tokens_in") or 0),
                                         int(f.get("tokens_in") or 0)),
                        "tokens_out": max(int(prev.get("tokens_out") or 0),
                                          int(f.get("tokens_out") or 0)),
                        "cached_tokens": int(prev.get("cached_tokens") or 0),
                        "cache_write_tokens": int(
                            prev.get("cache_write_tokens") or 0),
                        "fresh_input_tokens": int(
                            prev.get("fresh_input_tokens") or 0),
                        "reasoning_tokens": int(
                            prev.get("reasoning_tokens") or 0),
                        "cost_usd": max(float(prev.get("cost_usd") or 0.0),
                                        float(f.get("cost_usd") or 0.0)),
                    }
        except Exception:
            pass
    elif kind == "subagent_step":
        try:
            if any(k in f for k in ("tokens_in", "tokens_out", "cost_usd")):
                with _LIVE_TELEMETRY_LOCK:
                    prev = getattr(job, "_live_subagent_usage", None)
                    if not isinstance(prev, dict):
                        prev = {}
                    job._live_subagent_usage = {
                        "tokens_in": max(int(prev.get("tokens_in") or 0),
                                         int(f.get("tokens_in") or 0)),
                        "tokens_out": max(int(prev.get("tokens_out") or 0),
                                          int(f.get("tokens_out") or 0)),
                        "cached_tokens": int(prev.get("cached_tokens") or 0),
                        "cache_write_tokens": int(
                            prev.get("cache_write_tokens") or 0),
                        "fresh_input_tokens": int(
                            prev.get("fresh_input_tokens") or 0),
                        "reasoning_tokens": int(
                            prev.get("reasoning_tokens") or 0),
                        "cost_usd": max(float(prev.get("cost_usd") or 0.0),
                                        float(f.get("cost_usd") or 0.0)),
                    }
        except Exception:
            pass
    return live_telemetry_snapshot(state, job)


def publish_live_telemetry(state, *, job=None, kind: str = "live_telemetry") -> dict:
    """Publish one additive live telemetry snapshot onto the SSE bus."""
    snap = update_live_telemetry_event(state, kind, None, job=job) \
        if kind != "live_telemetry" else live_telemetry_snapshot(state, job)
    bus = getattr(state, "bus", None) if state is not None else None
    if bus is not None:
        try:
            bus.publish(
                "live_telemetry",
                job=int(getattr(job or getattr(state, "job", None), "id", 0) or 0),
                live_telemetry=dict(snap),
                **snap,
            )
        except Exception:
            pass
    return snap


def _usage_stats(client) -> dict:
    """Result-card statistics plus the frozen WP-9619 evidence projection.

    This completion path may refresh the current ledger once.  Routine state
    polls only read the compact cached object installed here and by the scope.
    """
    stats_lock = getattr(client, "_stats_lock", None) or threading.RLock()
    with stats_lock:
        s = dict(getattr(client, "stats", None) or {}) if client is not None else {}
    out = {"calls": int(s.get("calls") or 0),
           "tokens_out": int(s.get("completion_tokens") or 0),
           "tokens_in": int(s.get("prompt_tokens") or 0),
           "cost": float(s.get("cost") or 0.0),
           "seconds": float(s.get("seconds") or 0.0)}
    run = events_mod.current_run()
    if run is not None and run.calls:
        out.update(run.summary())
    report = getattr(client, "_wp9619_usage_report", None) if client is not None else None
    root_id = ""
    sid = ""
    try:
        from .. import billing, usage_reporting as ur
        sess = session_ctx.current_session()
        cfg = (getattr(client, "cfg", None) if client is not None else None) \
            or getattr(sess, "cfg", None)
        ident = session_ctx.usage_lineage_identity(cfg) \
            if cfg is not None else {}
        sid = str(ident.get("session_id") or "")
        root_id = str(ident.get("root_task_id") or "")
        ledger = billing.current_ledger(cfg) if cfg is not None else None
        if ledger is not None:
            report = ur.project_usage(
                ledger, ur.UsageQuery(root_task_id=root_id, scope="tree"))
    except Exception as exc:  # noqa: BLE001 - retain visible uncertainty
        if client is not None:
            client._wp9619_usage_error = f"{type(exc).__name__}: {exc}"
    from .core import _legacy_cost_display, usage_summary_projection
    projected = usage_summary_projection(report)
    if client is not None:
        client._wp9619_usage_report = projected
    out["usage_evidence"] = projected
    out["usage_evidence_error"] = str(
        getattr(client, "_wp9619_usage_error", "") or "")
    out["usage_session_id"] = sid
    out["usage_root_task_id"] = root_id
    out["usage_ledger_revision"] = ((projected or {}).get("identity") or {}).get(
        "ledger_revision")
    known = ((report or {}).get("summary") or {}).get("known_cost") or {}
    out["cost_micro_usd"] = known.get("amount_micro_usd")
    coverage = (report or {}).get("coverage") or {}
    incomplete = bool(coverage.get("missing") or coverage.get("partial"))
    settled = int(known.get("settled_attempts") or 0)
    complete = int(coverage.get("complete") or 0)
    if isinstance(known, dict) and known.get("amount_micro_usd") is not None:
        micro = int(known.get("amount_micro_usd") or 0)
        if micro == 0 and settled > 0 and complete > 0 and not incomplete:
            out["cost_display"] = "$0.000000 [confirmed zero]"
        elif micro == 0 and settled == 0:
            out["cost_display"] = "unknown"
        else:
            source = str(known.get("source") or "calculated")
            label = "calculated" if "calculated" in source else "reported"
            out["cost_display"] = (
                f"{'at least ' if incomplete or not complete else ''}"
                f"${micro / 1_000_000:.6f} [{label}]")
    else:
        out["cost_display"] = _legacy_cost_display(
            float(out.get("cost") or 0.0), s)
    return out


def _committed_files_from_result(tr, *, reviewing: bool = False) -> list[str]:
    """Files a completed task result reports as successfully written.

    In review mode only files the human actually applied count; staged,
    dry-run and not-written results never count in any mode. The fallback to
    ``tr.changed`` is reserved for results that actually applied or settled.
    """
    files: list[str] = []
    for r in (getattr(tr, "results", None) or []):
        if not getattr(r, "ok", False):
            continue
        msg = str(getattr(r, "message", "") or "")
        low = msg.strip().lower()
        if low.startswith(("not written", "staged", "dry run")):
            continue
        if reviewing and not msg.startswith("applied via review"):
            continue
        name = str(getattr(r, "file", "") or "")
        if name and name not in files:
            files.append(name)
    if not files and (getattr(tr, "applied", False)
                      or getattr(tr, "settled", False)):
        for name in (getattr(tr, "changed", None) or []):
            name = str(name or "")
            if name and name not in files:
                files.append(name)
    return files


def _note_cancelled_after_commit(job: Job, files: list[str] | None = None,
                                 reviewing: bool = False) -> None:
    """Record an honest cancelled outcome after a commit already finished.

    The atomic batch is never interrupted mid-transaction; when Stop lands in
    its commit window we let it complete safely and then report cancelled,
    naming committed files Restore can undo."""
    job.terminal_status = "cancelled"
    job.stop_reason = job.stop_reason or "Stopped by user"
    job.stream_phase = "stopped"
    names = [str(f) for f in (files or []) if str(f)]
    shown = ", ".join(names[:8])
    if len(names) > 8:
        shown += f", ... (+{len(names) - 8} more)"
    if names:
        note = (
            f"Cancelled after the atomic edit batch committed "
            f"{len(names)} file(s) ({shown}). Nothing further was applied; "
            "the committed files can be undone with Restore (project menu).")
    elif reviewing:
        note = (
            "Stopped by user. The staged review was not applied; no files "
            "were changed.")
    else:
        note = "Stopped by user. No files were changed."
    if _owns_state(STATE, job):
        STATE.add_message("system", note, kind="cancelled")


def _is_predispatch_failure(text) -> bool:
    """WP-9701 Slice 1B: True when `text` describes a refusal that blocked the
    run BEFORE any network dispatch (model policy, spend cap, credential)."""
    from .. import predispatch as pd
    return pd.is_predispatch_text(text)


def _predispatch_error_fields(exc: BaseException | None = None,
                              err_text: str = "") -> dict:
    """Banner fields for a blocked-before-dispatch refusal, else {}.

    Used by the generic job-wrapper exception handlers so a refused run's
    error message carries `predispatch` / `predispatch_telemetry` / hint /
    zeroed `stats` server-side (not just via the frontend text fallback).
    Post-dispatch failures return {} and keep their real telemetry."""
    from .. import predispatch as pd
    if pd.is_predispatch_failure(exc, text=err_text):
        return pd.banner_fields()
    return {}


def _predispatch_result_error(tr) -> str:
    """The blocked-before-dispatch refusal a finished result carries, if any.

    The interleaved engine adapts pre-dispatch refusals (ModelPolicyError,
    budget/credential refusals) into a normal TaskResult whose reply is the
    auto summary ("No files were changed.") plus a bracketed error tail. That
    must surface as an error -- never as an info result card -- so classify
    the refusal fields here, WP-9701 Slice 1B.

    A completed run that already dispatched LLM calls/tokens/turns (or
    explicitly succeeded with ok=True and no error/budget refusal) is never
    reclassified as blocked-before-dispatch, even if its prose discusses
    credentials, budgets, or model policies."""
    from .. import predispatch as pd
    if pd.result_has_dispatch_activity(tr):
        return ""
    typed_errors = [
        str(getattr(tr, "terminal_error", "") or "").strip(),
        str(getattr(tr, "error", "") or "").strip(),
        str(getattr(tr, "budget_reason", "") or "").strip(),
    ]
    for text in typed_errors:
        if text and pd.is_predispatch_text(text):
            return text[:800]
    if getattr(tr, "ok", None) is True and not getattr(tr, "budget_hit", False):
        return ""
    reply = str(getattr(tr, "reply", "") or "").strip()
    if not reply:
        return ""
    # Interleaved engine adapted refusal: "No files were changed.\n\n[...]"
    segments = [seg.strip() for seg in reply.split("\n\n") if seg.strip()]
    if (len(segments) >= 2
            and segments[0].lower() == "no files were changed."
            and segments[-1].startswith("[")
            and segments[-1].endswith("]")
            and pd.is_predispatch_text(segments[-1])):
        return segments[-1][:800]
    # Short bare refusal reply (not multi-section assistant prose).
    if len(reply) <= 600 and len(segments) <= 2 and pd.is_predispatch_text(reply):
        for seg in reversed(segments):
            if pd.is_predispatch_text(seg):
                return seg[:800]
        return reply[:800]
    return ""


def _post_task_result(tr, client, reviewing: bool, opts: dict | None = None,
                      *, job: Job | None = None, stop_reason: str = "",
                      feed=None, aborted: bool = False) -> None:
    results = [{"file": r.file, "ok": r.ok, "message": r.message}
               for r in tr.results
               if r.ok or "renamed" not in (r.message or "")]
    ok_n = sum(1 for r in tr.results if r.ok)
    if reviewing:
        written = sum(1 for r in tr.results
                      if r.ok and (r.message or "").startswith("applied via review"))
    else:
        written = ok_n if tr.applied else 0
    prose = _prose(tr.reply)
    # WP-9701 Slice 1B: a refusal that blocked BEFORE any network dispatch is
    # an error banner with zeroed telemetry, never an info "No files were
    # changed." result card.
    pd_error = _predispatch_result_error(tr)
    if pd_error and not written:
        from .. import predispatch as pd
        detail = pd_error.strip("[]").strip() or pd_error
        STATE.add_message("error", detail, **pd.banner_fields(),
                          **_job_inline_meta(job), **_route_fields(opts or {}))
        return
    if written:
        level, head = "ok", f"Wrote {written} file(s)."
    elif reviewing and ok_n:
        level, head = "info", "Nothing was written."
    elif tr.results:
        level, head = "warn", "No edit was applied."
    else:
        level, head = "info", ""
    if not prose:
        # A reply made only of edit blocks still needs a visible result card.
        prose = head or "The task finished. See the diff and activity panes."
    stats = tr.stats or _usage_stats(client)
    extra = dict(kind="result", level=level, head=head, results=results,
                 **_job_inline_meta(job), **_route_fields(opts or {}))
    if stop_reason:
        extra["stop_reason"] = str(stop_reason)
    if aborted:
        extra["aborted"] = True
        mid = _finalize_aborted_assistant(
            STATE, job, text=prose, stop_reason=stop_reason, feed=feed,
            stats=stats, extra=extra)
        if mid:
            return
    STATE.add_message("assistant", prose, **extra)


SCRATCH_SYSTEM = """\
You are a helpful coding assistant answering a standalone question. No project
folder is open, so there is no source tree to inspect: answer from the question
itself, and say plainly when you would need the user to open a project or paste
the relevant code. Keep the answer focused and do not emit edit blocks."""


def run_explain(job: Job, opts: dict) -> None:
    """`explain`: a prose answer about the code, streamed into the chat.

    With no project open this becomes the standalone Ask: answer the prompt
    directly with the selected global profile instead of refusing. The state
    payload marks the session as the scratchpad until a project is opened."""
    from .. import conversation_ctx as conv_ctx_mod
    from .. import session_store as session_store_mod

    images = _extract_images(opts)
    allow_truncate = bool(opts.get("allow_truncate") or opts.get("confirm_truncate")
                          or opts.get("acknowledge_truncation"))
    question = compose(opts.get("text", ""), opts.get("attachments"),
                       allow_truncate=allow_truncate)
    if not question and images:
        question = "Describe the attached image(s)."
    if not question:
        raise ConfigError("Ask a question first.")
    with STATE.lock:
        root = STATE.root
    if root is None:
        p = _global_project(str(opts.get("profile") or ""))
    else:
        _ensure_index(job)
        p = _project()
    current_turn_id = _echo_user(
        "explain", opts.get("text", "") or question,
        opts.get("attachments"), opts, images=images, job=job)
    _apply_budget_options(p.cfg, opts)
    _set_pinned_refs(p.cfg, opts)
    if p.agent is not None:
        _report_pin_preflight(question, p.idx or p.root, p.cfg)
    _record_resolved_route(p.cfg, "ask")
    _align_default_thinking(p.cfg, question, route="ask")
    # E-03: a follow-up question in the same thread sees the prior failure.
    prior_note = _begin_turn(p.cfg)
    if prior_note:
        question = question + "\n\n[Prior turn outcome]\n" + prior_note
    if p.agent is not None:
        _attach_conversation_context(
            p.cfg, root=p.root, current_turn_id=current_turn_id,
            purpose="prompt", client=p.client, opts=opts)
    from .. import leases as leases_mod
    sess = session_ctx.current_session()
    sid = sess.session_id if sess is not None else "gui-default"
    # LH2: reserve the cross-process GPU lease BEFORE any eviction — a sibling
    # process must never steal the GPU between an eviction and this answer.
    lease = leases_mod.default_lease_manager().acquire(
        sid, p.cfg.base_url, p.cfg.model, cfg=p.cfg,
        priority=leases_mod.LeasePriority.NORMAL,
        cancel_event=job.cancel_event)
    try:
        _evict_other_servers(p.cfg)
        with session(p, job, interactive=False, lock=False) as feed, \
                _JobBudgetScope(job, p.cfg, p.root) as budget:
            budget.guard()
            if not _budget_active(p.cfg):
                p.client.warmup()
            if p.agent is not None:
                answer = explain_mod.answer(
                    p.agent, question, verbose=True, stream=True,
                    images=images or None,
                    conversation_context=getattr(
                        p.cfg, "_conversation_context", ""))
            else:
                p.client.site = "answer"
                # LH1: build a single bounded active-branch context BEFORE the
                # current submission, deduplicated strictly by turn ID (never by
                # text), and append the new multimodal user turn ONCE.
                sid, branch = _active_session_store_ref()
                sid = str(opts.get("session_store_id") or sid or "").strip()
                branch = str(opts.get("branch_name") or branch or "").strip()
                prior_snap = STATE.messages_snapshot()
                messages = None
                if sid:
                    try:
                        with session_store_mod.SessionStore(None, read_only=True) as store:
                            messages, _ctx = conv_ctx_mod.build_scratchpad_messages(
                                SCRATCH_SYSTEM, question,
                                images=images,
                                prior_messages=prior_snap,
                                store=store,
                                session_id=sid,
                                branch_name=branch,
                                current_turn_id=current_turn_id,
                                cfg=p.cfg,
                                client=p.client,
                            )
                    except Exception:
                        messages = None
                if messages is None:
                    messages, _ctx = conv_ctx_mod.build_scratchpad_messages(
                        SCRATCH_SYSTEM, question,
                        images=images,
                        prior_messages=prior_snap,
                        branch_name=branch,
                        current_turn_id=current_turn_id,
                        cfg=p.cfg,
                        client=p.client,
                    )
                answer = p.client.chat(
                    messages,
                    max_tokens=p.cfg.max_tokens_answer, stream=True)
            detail = budget.check_refusal(answer)
            if detail:
                raise BudgetExceeded(detail)
    finally:
        lease.release()
    text = (answer or "").strip()
    if not text and feed.stream_mid:
        text = STATE.message_text(feed.stream_mid).strip()
    if not text:
        text = "The model finished without returning an answer."
    feed.finish(text, kind="answer", stats=_usage_stats(p.client),
                **_route_fields(opts))


def auto_plan_only(opts: dict) -> bool:
    """True only when the user explicitly chose the Auto "Plan only" option.

    The default is to apply changes (the GUI mirrors `pedacito auto --apply`).
    The `run` alias keeps older clients that sent run="plan" working."""
    if "plan_only" in opts:
        value = opts.get("plan_only")
        if isinstance(value, str):
            return value.strip().lower() in (
                "1", "true", "yes", "on", "plan", "plan-only", "plan_only")
        return bool(value)
    run = str(opts.get("run") or "").strip().lower()
    return run in ("plan", "plan-only", "plan_only")


def _plan_issue_dict(issue) -> dict:
    """A `plan.PlanIssue` (or duck-typed struct) as a JSON-safe dict."""
    return {
        "code": getattr(issue, "code", ""),
        "severity": getattr(issue, "severity", ""),
        "task_index": getattr(issue, "task_index", 0),
        "file": getattr(issue, "file", ""),
        "symbol": getattr(issue, "symbol", ""),
        "message": getattr(issue, "message", ""),
    }


def _plan_issue_line(issue) -> str:
    """One human-readable blocker line for the chat result card."""
    where = getattr(issue, "file", "") or ""
    if where and getattr(issue, "symbol", ""):
        where += ":" + getattr(issue, "symbol", "")
    prefix = f"task {issue.task_index}: " if getattr(issue, "task_index", 0) else ""
    middle = f"{where}: " if where else ""
    return f"- {prefix}{middle}{getattr(issue, 'message', '')}"


def _files_in_backups(dirs) -> list[str]:
    """Relative paths a set of backup snapshots recorded as written/created."""
    names: set[str] = set()
    for d in dirs:
        try:
            names.update(p.relative_to(d).as_posix()
                         for p in d.rglob("*") if p.is_file())
        except OSError:
            continue
        try:
            manifest = fileio.created_manifest(d)
            names.update(line.strip() for line in
                         manifest.read_text(encoding="utf-8",
                                            errors="replace").splitlines()
                         if line.strip())
        except OSError:
            pass
    return sorted(names)


def _auto_changed_files(root: Path, before_backups: set,
                        before_git: dict, after_git: dict) -> list[str]:
    """The files this auto run wrote.

    Names come from the task backup snapshots created this run; when the run
    took no snapshots (a custom runner, or a gate-blocked run that executed
    nothing), fall back to the *diff* of the repository's dirty/untracked sets
    before vs after -- never the whole pre-existing dirty list, so a stale
    `.gitignore` edit is not blamed on a run that changed nothing (B-03)."""
    new_dirs = [d for d in workspace.list_backups(root)
                if d not in before_backups]
    names = _files_in_backups(new_dirs)
    if names:
        return sorted(names)
    before_dirty = (set(before_git.get("dirty") or [])
                    | set(before_git.get("untracked") or []))
    after_dirty = (set(after_git.get("dirty") or [])
                   | set(after_git.get("untracked") or []))
    return sorted(after_dirty - before_dirty)


def run_auto(job: Job, opts: dict) -> None:
    """`auto`: turn a goal into a task list, then implement it task by task.

    Applying is the default -- each step writes its changes and runs the
    configured verification, like `pedacito auto --apply`. The user opts out
    explicitly with the "Plan only" option (or run="plan" from older clients).

    An applying Auto run is also an explicit acceptance of the tool trust
    boundary: the gather phase gets `allow_write` (move/write/delete/rename)
    and `allow_shell` (run/diagnose) for the run, even when the global config
    leaves those opt-ins off. The original values are restored afterwards;
    Plan-only keeps the user's real settings."""
    try:
        job._run_opts = dict(opts or {})
    except Exception:
        pass
    _ensure_index(job)
    p = _project()
    images = _extract_images(opts)
    allow_truncate = bool(opts.get("allow_truncate") or opts.get("confirm_truncate")
                          or opts.get("acknowledge_truncation"))
    goal = compose(opts.get("text", ""), opts.get("attachments"),
                   allow_truncate=allow_truncate)
    plan_file = (opts.get("plan_file") or "").strip()
    if not goal and not plan_file:
        raise ConfigError("Give a goal, attach a spec, or choose a plan file.")
    cfg, client, root = p.cfg, p.client, p.root
    plan_target = plan_file or cfg.auto_plan_file
    try:
        plan_path = security_mod.resolve_safe_path(root, plan_target)
    except (security_mod.SecurityError, OSError, ValueError) as exc:
        raise ConfigError(f"Invalid plan file path `{plan_target}`: {exc}") from exc
    if (security_mod.is_sensitive_path(plan_path)
            or security_mod.is_sensitive_rel(root, plan_target)):
        raise ConfigError(
            f"Refusing sensitive plan file `{plan_target}` (secret/credential "
            "material cannot be used as a plan).")
    current_turn_id = _echo_user(
        "auto", opts.get("text", "") or goal or f"plan: {plan_file}",
        opts.get("attachments"), opts, job=job)
    # Applying is the default: the GUI behaves like `pedacito auto --apply`
    # unless the user explicitly ticked "Plan only".
    apply = not auto_plan_only(opts)
    ns = SimpleNamespace(
        task=goal or None, spec=None,
        plan=str(plan_path) if plan_file else None, apply=apply,
        verify=(opts.get("verify") or None),
        repair=_int_or_none(opts.get("repair")),
        diagnostics=bool(opts.get("diagnostics")),
        worktree=(opts.get("worktree") or "").strip(),
        max_tasks=_int_or_none(opts.get("max_tasks")),
        max_minutes=_int_or_none(opts.get("max_minutes")),
        keep_going=bool(opts.get("keep_going")),
        auto_install=bool(opts.get("auto_install")),
        force=bool(opts.get("force")),
        # The GUI's pre-run choice: "Run Auto Anyway" confirms the multi-step
        # loop for a single-pass-looking prompt (the CLI's --force-auto).
        force_auto=bool(opts.get("force_auto")))
    with STATE.lock:
        STATE.last_auto = {"text": opts.get("text", ""), "plan_file": plan_file}
        STATE.plan_path = plan_path
    _apply_budget_options(cfg, opts)
    _apply_security_choices(cfg, opts)
    _set_pinned_refs(cfg, opts)
    if goal:
        _report_pin_preflight(goal, p.idx or root, cfg)
    _apply_execution_mode(cfg, opts)
    _align_default_thinking(cfg, goal or plan_file, route="auto" if apply else "plan")
    # E-03 + LH1: carry prior failure ledger AND bounded active-branch history.
    _begin_turn(cfg)
    _attach_conversation_context(
        cfg, root=root, current_turn_id=current_turn_id,
        purpose="prompt", client=client, opts=opts)
    if apply:
        blocked = _escalation_blocked(cfg, root, opts, "auto")
        if blocked:
            job.terminal_status = "blocked"
            STATE.add_message("assistant", blocked, kind="error", level="warn",
                              **_route_fields(opts))
            return
        _record_resolved_route(cfg, "auto")
    else:
        _record_resolved_route(cfg, "plan")
    # LH2: reserve the cross-process GPU lease BEFORE any eviction (matching
    # run_task) — never evict before acquiring, or a sibling process can steal
    # the GPU mid-race.
    from .. import leases as leases_mod
    sess = session_ctx.current_session()
    sid = sess.session_id if sess is not None else "gui-default"
    saved_backup = getattr(cfg, "backup", True)
    saved_creative = cfg.creative_mode
    auto_optins = ("allow_write", "allow_shell")
    saved_optins = {name: cfg.__dict__.get(name, _MISSING)
                    for name in auto_optins}
    saved_allow_subagents = cfg.__dict__.get("allow_subagents", _MISSING)
    has_delegation_grants = (
        opts.get("_delegation_plan") is not None
        or opts.get("_delegation_grants") is not None
        or opts.get("approved_grants") is not None
        or opts.get("delegation_grants") is not None
        or getattr(cfg, "_delegation_plan", None) is not None
    )
    perm_mode = str(getattr(cfg, "permission_mode", "") or "").strip().lower()
    pol = getattr(cfg, "policy", None)
    pol_mode = str(getattr(pol, "mode", "") or "").strip().lower() if pol is not None else ""
    pol_sandbox = str(getattr(pol, "sandbox_mode", "") or "").strip().lower() if pol is not None else ""
    read_only_posture = (
        bool(getattr(cfg, "safe_mode", False))
        or perm_mode in ("plan", "read_only", "readonly")
        or pol_mode in ("plan", "read_only", "readonly")
        or pol_sandbox == "read-only"
    )
    # An applying Auto run without explicit preflight grant / read-only posture
    # accepts the legacy tool trust boundary for the run; when a
    # DelegationRunPlan / preflight grant or read-only/plan/safe_mode posture
    # is active, preserve the isolated preflight grants instead of forcing
    # allow_write=True / allow_shell=True (WP-9110 item 1.5).
    force_auto_optins = apply and not has_delegation_grants and not read_only_posture
    explicit_delegation = (
        apply and not has_delegation_grants and not read_only_posture
        and not bool(getattr(cfg, "safe_mode", False))
        and _prompt_requests_turn1_delegation(goal or plan_file)
    )
    prev_lease = getattr(sess, "model_lease", None) if sess is not None else None
    lease = leases_mod.default_lease_manager().acquire(
        sid, cfg.base_url, cfg.model, cfg=cfg,
        priority=leases_mod.LeasePriority.NORMAL,
        cancel_event=job.cancel_event)
    try:
        if sess is not None:
            sess.model_lease = lease
        _evict_other_servers(cfg)
        # Snapshot the backup names before the run so the files this run writes
        # can be reported afterwards. Forcing cfg.backup on while applying makes
        # the loop take its usual pre-edit snapshot of every file it touches,
        # even if the user normally turns backups off -- otherwise Restore would
        # have nothing to roll back to.
        before_backups = set(workspace.list_backups(root)) if apply else set()
        # B-03: snapshot git status BEFORE the run so a gate-blocked run (0 tasks,
        # 0 backups) never blames pre-existing dirty files.
        before_git = gitinfo.status(root) if apply else {}
        if "creative" in opts:
            cfg.creative_mode = bool(opts.get("creative"))
        if apply:
            cfg.backup = True
            if force_auto_optins:
                for name in auto_optins:
                    setattr(cfg, name, True)
            if explicit_delegation:
                # The prompt explicitly requested multi-model Turn-1
                # delegation: grant run-only allow_subagents so the approved
                # write-capable `general` roster attaches and executes.
                cfg.allow_subagents = True
        if images:
            cfg._task_images = list(images)
        with session(p, job, interactive=False, lock=apply) as feed, \
                _JobBudgetScope(job, cfg, root) as budget:
            budget.guard()
            client = p.client      # per-job client installed by session()
            if not _budget_active(cfg):
                client.warmup()
            code = None
            for _sec_try in range(2):
                try:
                    code = cli_mod._cmd_auto(ns, cfg, client, STATE.idx, root)
                    break
                except SecretConfirmationRequired as _sec_exc:
                    handle_job_secret_confirmation(
                        job, cfg, _sec_exc, root=root)
                    if _sec_try:
                        raise
            detail = budget.check_refusal()
            if detail:
                stop = _budget_abort_stop_reason(
                    detail, getattr(job, "stop_reason", ""),
                    getattr(job, "last_task_stop_reason", ""),
                    getattr(job, "last_task_error", "")) or "budget_stop"
                job.terminal_status = job.terminal_status or "failed"
                job.stop_reason = job.stop_reason or stop
                _finalize_aborted_assistant(
                    STATE, job, text=detail, stop_reason=stop, feed=feed,
                    stats=_usage_stats(client),
                    extra={"kind": "result", "level": "warn", "auto": True,
                           **_route_fields(opts)})
                raise BudgetExceeded(detail)
            feed.end_stream()
    finally:
        if images and hasattr(cfg, "_task_images"):
            delattr(cfg, "_task_images")
        cfg.creative_mode = saved_creative
        active_lease = getattr(sess, "model_lease", None) if sess is not None else lease
        if sess is not None:
            sess.model_lease = prev_lease
        try:
            if active_lease is not None:
                active_lease.release()
        finally:
            if active_lease is not lease:
                lease.release()
        if apply:
            cfg.backup = saved_backup
            if force_auto_optins:
                for name, value in saved_optins.items():
                    if value is _MISSING:
                        cfg.__dict__.pop(name, None)
                    else:
                        setattr(cfg, name, value)
            if explicit_delegation:
                if saved_allow_subagents is _MISSING:
                    cfg.__dict__.pop("allow_subagents", None)
                else:
                    cfg.allow_subagents = saved_allow_subagents
    git_status: dict = {}
    changed: list[str] = []
    if apply:
        _refresh_index(p)
        git_status = gitinfo.status(root)
        changed = _auto_changed_files(root, before_backups, before_git, git_status)
    if apply and changed and (job.cancel_event.is_set() or job.cancelled):
        _note_cancelled_after_commit(job, changed)
        if _owns_state(STATE, job):
            _security_post_run(root, cfg, files=changed or None)
        return
    done, total = plan_progress(plan_path)
    # U-03: surface the exact `gate_plan()` blockers in the result card (and
    # the Plan tab banner) instead of a bare "see the Plan tab and terminal".
    gate_issues = list(getattr(cfg, "_last_gate_issues", None) or [])
    # W089: a nonzero Auto exit is a FAILED run -- never reported (or queued)
    # as success. Record the canonical verdict before the worker settles, even
    # when the worker has lost its slot (the verdict belongs to the job, not
    # the shared STATE).
    auto_stop_reason = ""
    if code != 0:
        job.terminal_status = "failed"
        auto_own_reason = (
            str(getattr(job, "last_task_stop_reason", "") or "")
            or str(getattr(job, "last_task_error", "") or ""))
        auto_stop_reason = _budget_abort_stop_reason(
            getattr(job, "stop_reason", ""),
            getattr(job, "last_task_stop_reason", ""),
            getattr(job, "last_task_error", ""))
        if auto_stop_reason:
            job.stop_reason = auto_stop_reason
        elif auto_own_reason and not _budget_abort_stop_reason(
                getattr(job, "stop_reason", "")):
            job.stop_reason = auto_own_reason
        elif not job.stop_reason:
            job.stop_reason = (
                str(getattr(job, "last_task_stop_reason", "") or "")
                or "failed")
    elif apply and done and total and done < total:
        job.terminal_status = "partial"
    # WP-9103 3A-B2: a force-detached worker (job A) must never overwrite a
    # newer job's (B) plan issues, transcript, failure ledger or security
    # banner once it has lost the single job slot.
    if _owns_state(STATE, job):
        with STATE.lock:
            STATE.plan_issues = [_plan_issue_dict(i) for i in gate_issues]
        if not apply and code == 0:
            STATE.add_message(
                "assistant", f"Plan ready: {total} task(s). Review or edit it in "
                "the Plan tab, then run it.", kind="plan_ready", level="info",
                auto=True, files=[], **_route_fields(opts))
        else:
            text = (f"Auto finished: {done}/{total} task(s) done."
                    if code == 0 else
                    f"Auto stopped: {done}/{total} task(s) done; see the Plan "
                    "tab and terminal.")
            if gate_issues and code != 0:
                shown_issues = gate_issues[:6]
                lines = []
                for i in shown_issues:
                    lines.append(_plan_issue_line(i))
                text += ("\n\nPlan check blocked execution:\n"
                         + "\n".join(lines))
                if len(gate_issues) > len(shown_issues):
                    text += f"\n- ... and {len(gate_issues) - len(shown_issues)} more"
            if changed:
                shown = changed[:40]
                text += (f"\n\nApplied changes to {len(changed)} file(s):\n"
                         + "\n".join(f"- {name}" for name in shown))
                if len(changed) > len(shown):
                    text += f"\n- ... and {len(changed) - len(shown)} more"
            elif apply and code == 0:
                text += "\n\nNo files were changed."
            # WP-9701 Slice 1B: a refusal that blocked BEFORE any network
            # dispatch (model policy, spend cap, missing credential) is an
            # error banner with zeroed telemetry -- never a warn result card
            # that looks like a partial success.
            if code != 0 and not changed and _is_predispatch_failure(text):
                from .. import predispatch as pd
                STATE.add_message("error", text, auto=True, files=[],
                                  **pd.banner_fields(), **_job_inline_meta(job),
                                  **_route_fields(opts))
            else:
                card = dict(
                    kind="result",
                    level="ok" if code == 0 else "warn", auto=True,
                    files=changed, changed=changed, git=git_status,
                    stats=_usage_stats(client), **_job_inline_meta(job),
                    **_route_fields(opts))
                if code != 0 and job.stop_reason:
                    card["stop_reason"] = str(job.stop_reason)
                STATE.add_message("assistant", text, **card)
        # E-03: persist a compact turn-failure ledger (exit code + gate blockers)
        # so a follow-up question in the same thread sees exactly why Auto stopped.
        if code != 0:
            record_turn_failure(
                exit_code=code, plan_issues=gate_issues,
                error=f"Auto stopped: {done}/{total} task(s) done.")
        _security_post_run(root, cfg, files=changed or None)


def _int_or_none(value) -> int | None:
    try:
        return None if value in (None, "") else int(value)
    except (TypeError, ValueError):
        return None


def _int_or(value, default: int) -> int:
    got = _int_or_none(value)
    return default if got is None else got


def run_new(job: Job, opts: dict) -> None:
    """`new`: plan a project from a description and build it from scratch.

    A real build switches the workspace FIRST: the target folder becomes the
    active project (fresh session, empty index) before scaffolding starts, so
    every progress event and streamed token lands in the new project's
    session while it is being built. A preview writes nothing, stays unbound,
    and keeps the old workspace."""
    images = _extract_images(opts)
    spec_text = compose(opts.get("text", ""), opts.get("attachments"))
    project = (opts.get("project") or "").strip()
    if not project:
        raise ConfigError("Choose a directory for the new project.")
    if not spec_text:
        raise ConfigError("Describe the project (or attach a spec file).")
    target = Path(project).expanduser().resolve()
    _echo_user("new", opts.get("text", "") or spec_text,
               opts.get("attachments"), opts, images=images)
    mode = opts.get("build", "build")         # build | preview | plan | review
    # The composer's profile picker wins for a no-project New; fall back to
    # the topbar's remembered selection when the request omits it.
    with STATE.lock:
        profile = str(opts.get("profile") or "").strip() \
            or STATE.profile_request
    if profile:
        STATE.set_profile(profile)
    if mode == "preview":
        # Nothing is written: a throwaway client on the nearest existing
        # ancestor's config, and the current workspace stays active.
        parent = target
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        args = args_for(str(parent), profile)
        cfg = cli_mod._config(args)
        with STATE.lock:
            override = getattr(STATE, "thinking_override", None)
        if override is not None:
            apply_thinking_override(cfg, override)
        _apply_budget_options(cfg, opts)
        _apply_security_choices(cfg, opts)
        if "creative" in opts:
            cfg.creative_mode = bool(opts.get("creative"))
        client = LLMClient(cfg)
        client.check(warn=False)
    else:
        # A real build owns its target: create it up front (parents included),
        # then switch the GUI's active root AND session before scaffolding.
        # The creation turn travels with the switch, so the new project's
        # session log opens on the very conversation that builds it.
        target.mkdir(parents=True, exist_ok=True)
        transcript = STATE.messages_snapshot()
        open_project(str(target), profile, announce=False, job=job)
        STATE.carry_transcript(transcript, title=spec_text)
        job.project_root = str(target)
        with STATE.lock:
            cfg, client = session_ctx.clone_config(STATE.cfg), STATE.client
        _apply_budget_options(cfg, opts)
        _apply_security_choices(cfg, opts)
        if "creative" in opts:
            cfg.creative_mode = bool(opts.get("creative"))
        client.check(warn=False)
        # An empty index right now (0 files is valid): the page lands on an
        # indexed workspace immediately, and the post-build refresh picks up
        # every file the scaffold writes. Built inline because the job slot
        # is taken (empty_workspace_index would defer to a background job).
        idx = index_mod.build(STATE.args.paths, cfg, client=None, root=target,
                              summarise=False,
                              matcher=cli_mod._matcher(STATE.args, target))
        with STATE.lock:
            STATE.idx = idx
            STATE.agent = Agent(idx, client, cfg)
            STATE.index_gen += 1
        STATE.apply_index(idx)
    spec = scaffold.load_spec(prompt=spec_text, max_chars=cfg.max_spec_chars)
    p = SimpleNamespace(cfg=cfg, client=client, root=target)
    # Preview uses the per-user capture directory; a real build uses its new
    # project.  Neither path may fall back to the process CWD.
    budget_root = None if mode == "preview" else target
    with session(p, job, interactive=False, lock=False) as feed, \
            _JobBudgetScope(job, cfg, budget_root) as budget:
        budget.guard()
        client = p.client          # per-job client installed by session()
        client.warmup()
        if images:
            cfg._task_images = list(images)
        # The scaffold's interface and plan calls are not token-streamed, so
        # without this the page shows an empty phase and 0 tokens for minutes.
        with STATE.lock:
            job.stream_phase = "scaffold"
            job.live_updated = time.time()
        STATE.bus.publish("status")
        try:
            code = scaffold.run_new(
                target, cfg, client, spec,
                apply=mode in ("build",), review=mode == "review",
                plan_only=mode == "plan", force=bool(opts.get("force")),
                verbose=True, complex=bool(opts.get("complex")),
                verify=opts.get("verify") or cfg.auto_verify,
                repair_rounds=_int_or(opts.get("repair"), cfg.auto_repair_rounds),
                max_tasks=_int_or(opts.get("max_tasks"), cfg.auto_max_tasks),
                max_minutes=_int_or(opts.get("max_minutes"), cfg.auto_max_minutes),
                keep_going=bool(opts.get("keep_going")),
                auto_install=bool(opts.get("auto_install") or cfg.auto_install_deps),
                log_command="" if mode == "preview" else "command: gui new")
        finally:
            if images and hasattr(cfg, "_task_images"):
                delattr(cfg, "_task_images")
        feed.end_stream()
    if mode == "preview":
        STATE.add_message(
            "assistant", "That was a preview: nothing was written. Pick "
            "\u201cBuild\u201d to create the project.", kind="result",
            level="info", stats=_usage_stats(client))
    elif code != 0:
        job.terminal_status = "failed"
        STATE.add_message(
            "assistant", "The build finished with failures \u2014 see the "
            "terminal.", kind="result", level="warn",
            stats=_usage_stats(client))
    else:
        STATE.add_message("assistant", f"Project created at {target}.",
                          kind="result", level="ok",
                          stats=_usage_stats(client))
    # The workspace switched before the build; bring the index in line with
    # what was actually written (the build persists its own index too) and
    # report the landed state. The completed job reports the root so the page
    # can follow without a manual refresh (mode drops back to Task).
    if mode != "preview" and target.is_dir():
        idx = cli_mod._refresh(STATE.idx, STATE.args, STATE.cfg, target,
                               verbose=False)
        _swap_index(idx)
        state = (f"index: {len(idx.files)} files" if idx is not None
                 else "no index yet")
        STATE.add_message("system", f"Opened {target} \u2014 {state}.",
                          kind="opened", needs_index=idx is None)
    _security_post_run(target, cfg)


# --- plan files -----------------------------------------------------------------

_PLAN_LINE = re.compile(r"^\s*[-*]\s*\[(.)\]\s*(.*\S)?\s*$")
_STATUS = {" ": "todo", "x": "done", "X": "done", "!": "failed", "-": "skipped",
           "~": "skipped", "?": "unverified"}


def parse_plan(text: str) -> list[dict]:
    out = []
    for i, line in enumerate(text.splitlines()):
        m = _PLAN_LINE.match(line)
        if m:
            out.append({"line": i, "status": _STATUS.get(m.group(1), "todo"),
                        "title": (m.group(2) or "").strip()})
    return out


def plan_progress(path: Path) -> tuple[int, int]:
    try:
        tasks = parse_plan(Path(path).read_text(encoding="utf-8",
                                                errors="replace"))
    except OSError:
        return 0, 0
    return sum(1 for t in tasks if t["status"] == "done"), len(tasks)
