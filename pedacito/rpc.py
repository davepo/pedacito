"""Interactive bidirectional JSONL-RPC over stdio - the machine-client transport.

This is the same socket protocol the GUI and IDE extensions speak, but riding
on the CLI process's stdin/stdout so *any* client (editor, IDE, Web UI, another
agent) can drive one warm ``pedacito`` session over a process boundary:
newline-delimited JSON requests in, newline-delimited JSON events out, all
human-facing diagnostics on stderr so stdout stays 100% parseable.

The win over ``pedacito ask`` is what survives between requests: the project
index (symbols, call graph, embeddings), the session's token/cost ledger and
the conversation history all stay in memory, so a client can hold one process
open and issue many ``ask``/``explain`` calls with no per-request warm-up.

Wire protocol (stdin, one JSON object per line)::

    {"id": 1, "method": "ask", "params": {"task": "...", "apply": true,
                                          "refine": true}}
    {"id": 2, "method": "steer", "params": {"text": "..."}}
    {"id": 3, "method": "permission_reply",
     "params": {"request_id": "a1b2c3d4", "decision": "allow_run"}}
    {"id": 4, "method": "cancel"}
    {"id": 5, "method": "status"}

Every stdout line is a JSON event. Events streamed while a task runs carry
``"req_id"`` (the string form of the request id) and ``"id"`` (the caller's
original id, unchanged) of the request that produced them, so both legacy
``req_id`` streamers and JSON-RPC 2.0 clients can pair updates with a request.
Every request gets exactly one terminal ``{"kind": "rpc_response", "id": ...}``
frame carrying that same original id. ``ask`` additionally streams the
engine's live events and ends with a compact ``{"kind": "result"}`` summary
frame (reply, applied files, steps, cost, and any `blockers:` gate findings
the run ended on) before its ``rpc_response``. ``--events off`` (or
``params.events = false``) keeps only the terminal frames.

Methods:

* ``ask`` / ``explain`` - run one agent turn with the warm index; ``ask``
  params: ``task`` (required), ``apply`` (default off - the safe default for
  machine clients), ``refine`` (expand the brief into a sectioned spec before
  planning), ``plan`` (true forces planning, false skips it),
  ``execution_mode`` (or its ``loop`` alias: ``auto``, ``two_phase``,
  ``interleaved``, ``direct``, ``micro_step`` or ``deep_refactor``; overrides
  the session loop for this request only), ``events``
  (default true; false = terminal frames only). ``explain`` accepts the
  question as ``question`` (also ``task``/``symbol``/``message``/``query``).
* ``steer`` - push a mid-run steering message into the active task's queue;
  drained at a step boundary, which never rewrites already-sent history, so
  the provider's prompt cache is preserved.
* ``permission_reply`` - answer a ``permission_request`` event the server
  emitted on stdout (mirrors the GUI's decision broker; ``params.request_id``
  + ``params.decision`` of ``allow_once|allow_run|always_allow|deny``).
* ``cancel`` - abort the active task; the process stays warm.
* ``consolidate`` (alias ``compact``) - compact the session history into a
  structured handoff checkpoint and reset the resume buffer to it; the next
  ``ask`` starts from the handoff alone. Refused while a task is running.
* ``switch_profile`` - change the model profile for subsequent requests,
  keeping the index.
* ``status`` - active profile, scout profile, session ledger, index health.

The server runs each task on a worker thread while the main thread keeps
reading stdin - that is what makes ``steer``/``permission_reply``/``cancel``
able to reach a busy task, exactly like the GUI's socket client.
"""
from __future__ import annotations

import contextvars
import inspect
import json
import queue
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

from . import llm, security, session_ctx

# Default cap on a single stdin line - one JSON object per line; a longer
# line is refused rather than trusted to fit memory.
MAX_LINE = 10_000_000

# WP-4006 / D11-D12: the Pedacito session protocol version and the features a
# client may rely on across `rpc`, `acp` and the daemon.
PROTOCOL_VERSION = "0.5.2"
CAPABILITIES = {
    "sessions": True,
    "event_seq_replay": True,
    "permission_session_keyed": True,
    "policy_engine": True,
    # Additive 0.5.2 capability: `pedacito.sdk` ships a versioned conformance
    # suite (tests/fixtures/rpc_conformance_v052.json) that exercises every
    # method and frame below. Older 0.4.0 clients keep working unchanged
    # because only this capability key was added; no envelope or method changed.
    "sdk_conformance": True,
    # WP-9621 workstream B adds owner-only session cutover methods
    # (`cutover_status`/`cutover_preview`/`cutover_save`/`cutover_edit`/
    # `cutover_disable`/`cutover_resume`), advertised through `describe()`'s
    # method docs. No new capability key: the pinned v0.5.2 conformance
    # fixture must enumerate every advertised capability and stays untouched.
}

# How long a worker waits for a permission decision before the request is
# denied as if nobody answered (same policy as the GUI's broker).
PERMISSION_TIMEOUT = 120.0

# stdin closed while a task runs: how long its worker gets to finish and
# flush its frames, and how long after a forced cancel before the process
# stops waiting on it regardless.
EOF_JOIN_GRACE = 120.0
EOF_CANCEL_GRACE = 10.0

_TASK_METHODS = ("ask", "explain")
_RPC_LOOP_MODES = ("auto", "two_phase", "interleaved", "direct",
                   "micro_step", "deep_refactor")


def _resolve_loop_override(params: dict | None) -> tuple[str, str]:
    """Validate a per-request ``execution_mode`` / ``loop`` override.

    Uses the shared precedence rule: canonical ``execution_mode`` (also
    accepting camelCase ``executionMode``) wins when explicitly supplied,
    otherwise the ``loop`` alias applies. Unknown values are refused with
    the valid-mode list instead of silently running another loop.
    """
    from .loop.modes import resolve_loop_override
    data = params if isinstance(params, dict) else {}
    canonical = data.get("execution_mode")
    if canonical is None or (
            isinstance(canonical, str) and not canonical.strip()):
        canonical = data.get("executionMode")
    return resolve_loop_override(
        execution_mode=canonical, loop=data.get("loop"))


def _call_rpc_run(run: Callable[..., Any], task: str, *, apply: bool,
                  refine: Any, plan: Any,
                  execution_mode: str = "") -> Any:
    """Invoke an RPC run callback, passing ``execution_mode`` only when the
    callback accepts it (legacy test/embed callbacks keep working)."""
    base = {"apply": apply, "refine": refine, "plan": plan}
    if not execution_mode:
        return run(task, **base)
    sig = None
    for candidate in (run, getattr(run, "__call__", None)):
        if candidate is None:
            continue
        try:
            sig = inspect.signature(candidate)
            break
        except (TypeError, ValueError):
            continue
    if sig is None:
        # Introspection unavailable: preserve legacy behaviour rather than
        # retrying on a TypeError (which could mask a genuine internal bug).
        return run(task, **base)
    params = sig.parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD
                     for p in params.values())
    key = None
    for candidate in ("execution_mode", "loop", "executionMode"):
        p = params.get(candidate)
        if p is not None and p.kind is not inspect.Parameter.POSITIONAL_ONLY:
            key = candidate
            break
    if key is None:
        if has_var_kw:
            key = "execution_mode"
        else:
            return run(task, **base)
    return run(task, **base, **{key: execution_mode})


def _loop_fields_from_decision(decision: Any) -> dict[str, Any]:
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

# WP-9208: the CLI dispatch binds one context for its warm RPC process so each
# request can open a durable BillingLedger + export its own receipt without
# touching the shared warm cfg after the request finishes.
_RPC_RUN_CONTEXT: contextvars.ContextVar[Optional[dict]] = (
    contextvars.ContextVar("pedacito_rpc_run_context", default=None))
_MISSING = object()


def bind_run_context(*, cfg=None, root=None, args=None):
    """Publish the live cfg/root/args for RPC request-scoped billing."""
    return _RPC_RUN_CONTEXT.set({"cfg": cfg, "root": root, "args": args})


def reset_run_context(token) -> None:
    try:
        _RPC_RUN_CONTEXT.reset(token)
    except Exception:
        pass


def _rpc_budget_settings(cfg, params: dict, args=None):
    """Resolve per-request strict/cap mode, never weakening a strict cfg."""
    from . import billing
    strict_raw = params.get("strict_cost",
                            params.get("strict_cost_budget"))
    cfg_daily = billing.configured_daily_limit_usd(cfg)
    cfg_strict = bool(getattr(cfg, "strict_cost_budget", False))
    req_strict = (_flag(strict_raw, default=False)
                  if strict_raw is not None else False)
    strict = bool(cfg_strict or req_strict or cfg_daily > 0.0)
    raw_max = params.get("max_cost", params.get("max_cost_usd"))
    if raw_max is None:
        try:
            max_cost = float(getattr(cfg, "max_cost", 0.0) or 0.0)
        except (TypeError, ValueError):
            max_cost = 0.0
    else:
        try:
            max_cost = max(0.0, float(raw_max))
        except (TypeError, ValueError):
            raise ValueError(f"invalid max_cost: {raw_max!r}") from None
    try:
        max_cost = max(0.0, max_cost)
    except (TypeError, ValueError):
        max_cost = 0.0
    if strict:
        mode = billing.BUDGET_MODE_STRICT
    elif max_cost > 0.0:
        mode = billing.BUDGET_MODE_ADVISORY
    else:
        mode = "uncapped"
    return strict, max_cost, mode


def _rpc_budget_label(mode: str, max_cost: float) -> str:
    from . import i18n
    cap = f"{float(max_cost or 0.0):g}"
    if mode == "strict":
        return i18n.t("cli.budget.label.strict", cap=cap)
    if mode == "advisory":
        return i18n.t("cli.budget.label.advisory", cap=cap)
    return i18n.t("cli.budget.label.uncapped")


class _RpcRunBudget:
    """Per-request durable BillingLedger + receipt export for RPC runs."""

    def __init__(self, context: Optional[dict], params: dict,
                 req_id: Any = None):
        self.enabled = False
        self.cfg = None
        self.ledger = None
        self.receipt_path: Optional[Path] = None
        self.root_task_id = ""
        self.strict = False
        self.max_cost = 0.0
        self.mode = "uncapped"
        self._ctx = None
        self._old: dict[str, Any] = {}
        self._context = context or {}
        self._params = dict(params or {})
        self.req_id = req_id
        self._exported = False

    def start(self):
        cfg = self._context.get("cfg")
        root = self._context.get("root")
        args = self._context.get("args")
        params = dict(self._params)
        if cfg is None or root is None:
            return self
        from . import billing
        self.cfg = cfg
        self.strict, self.max_cost, self.mode = _rpc_budget_settings(
            cfg, params, args)
        for name in ("strict_cost_budget", "max_cost"):
            self._old[name] = getattr(cfg, name, _MISSING)
        try:
            cfg.strict_cost_budget = bool(self.strict)
            cfg.max_cost = float(self.max_cost)
        except Exception:
            pass
        task_id = params.get("root_task_id") or params.get("task_id") or None
        daily_cap = billing.configured_daily_limit_usd(cfg)
        try:
            self.ledger = billing.create_task_ledger(
                task_id,
                strict=bool(self.strict),
                max_cost_usd=float(self.max_cost),
                daily_limit_usd=daily_cap,
                workspace_root=root,
            )
        except OSError:
            if self.strict:
                raise
            self.ledger = None
        if self.ledger is not None:
            self._ctx = billing.use_ledger(self.ledger, cfg)
            self._ctx.__enter__()
            self.root_task_id = str(
                getattr(self.ledger, "root_task_id", "") or "")
            try:
                from . import session_ctx as _sctx
                sess = _sctx.current_session()
                sid = str(params.get("session_id") or
                          getattr(cfg, "_session_id", "") or
                          (sess.session_id if sess is not None else "") or
                          params.get("root_task_id") or params.get("task_id") or "")
                _sctx.bind_usage_ledger(
                    cfg, self.ledger,
                    root_task_id=self.root_task_id,
                    session_id=sid,
                    parent_task_id=str(getattr(cfg, "_parent_task_id", "") or ""),
                    campaign_id=str(params.get("campaign_id") or
                                    getattr(cfg, "_campaign_id", "") or ""),
                    actor="rpc",
                    role="coordinator",
                    scheduled_task_id=str(getattr(cfg, "_scheduled_task_id", "") or ""),
                    retry_of=str(getattr(cfg, "_retry_of", "") or ""),
                    attempt_index=int(getattr(cfg, "_attempt_id", 1) or 1),
                    model_version=str(getattr(cfg, "model_version", "") or ""),
                )
            except Exception:
                pass
        explicit = params.get("receipt")
        if not explicit and args is not None:
            explicit = getattr(args, "receipt", None)
        if explicit:
            rp = Path(str(explicit)).expanduser()
            if not rp.is_absolute():
                rp = (Path.cwd() / rp).resolve()
            self.receipt_path = rp
        elif self.root_task_id:
            from . import instance_paths
            self.receipt_path = (
                instance_paths.project_state_dir(Path(root)) / "receipts"
                / f"{self.root_task_id}.json")
        self.enabled = True
        return self

    def meta(self) -> dict:
        if not self.enabled or self.ledger is None:
            return {}
        from . import billing
        try:
            receipt = billing.export_receipt(
                self.ledger, output_path=self.receipt_path)
            self._exported = True
        except Exception:
            receipt = {"totals": {}, "root_task_id": self.root_task_id}
        try:
            snapshot = self.ledger.snapshot()
        except Exception:
            snapshot = {}
        meta = {
            "budget_mode": self.mode,
            "budget_label": _rpc_budget_label(self.mode, self.max_cost),
            "receipt_path": (str(self.receipt_path)
                             if self.receipt_path else ""),
            "totals": receipt.get("totals") or {},
            "snapshot": snapshot,
            "root_task_id": self.root_task_id,
        }
        try:
            from . import usage_reporting as _ur
            rep = _ur.project_usage(self.ledger,
                                    _ur.UsageQuery(scope="project"))
            meta["usage_evidence"] = {
                "contract": rep.get("contract"),
                "schema_version": rep.get("schema_version"),
                "identity": {
                    "ledger_revision": (rep.get("identity") or {}).get(
                        "ledger_revision"),
                    "freshness": (rep.get("identity") or {}).get("freshness"),
                },
                "coverage": dict(rep.get("coverage") or {}),
                "known_cost": (rep.get("summary") or {}).get("known_cost"),
                "pending_maximum_liability": (
                    rep.get("summary") or {}).get("pending_maximum_liability"),
                "rule_counters": rep.get("rule_counters"),
                "headroom": rep.get("headroom"),
            }
        except Exception:
            pass
        return meta

    def close(self) -> None:
        if self.ledger is not None and not self._exported:
            try:
                from . import billing
                billing.export_receipt(
                    self.ledger, output_path=self.receipt_path)
                self._exported = True
            except Exception:
                pass
        if self._ctx is not None:
            try:
                self._ctx.__exit__(None, None, None)
            except Exception:
                pass
            self._ctx = None
        if self.cfg is not None:
            for name, old in self._old.items():
                try:
                    if old is _MISSING:
                        self.cfg.__dict__.pop(name, None)
                    else:
                        setattr(self.cfg, name, old)
                except Exception:
                    pass
            self._old = {}

    def refusal_raised(self) -> bool:
        if self.ledger is None:
            return False
        try:
            receipt = self.ledger.export_receipt()
            return int((receipt.get("totals") or {}).get(
                "refused_attempts") or 0) > 0
        except Exception:
            return False


def _attach_rpc_budget(payload: dict, meta: dict) -> dict:
    if not isinstance(payload, dict) or not isinstance(meta, dict) or not meta:
        return payload
    totals = dict(meta.get("totals") or {})
    snapshot = dict(meta.get("snapshot") or {})
    payload["budget_mode"] = meta.get("budget_mode", "uncapped")
    payload["budget_label"] = meta.get("budget_label", "")
    payload["receipt_path"] = meta.get("receipt_path", "")
    payload["receipt"] = meta.get("receipt_path", "")
    payload["cost_totals"] = totals
    payload["budget"] = {
        "strict": bool(snapshot.get("strict")),
        "budget_mode": str(snapshot.get("budget_mode")
                           or meta.get("budget_mode", "uncapped")),
        "max_cost_usd": float(snapshot.get("max_cost_usd") or 0.0),
        "spent_usd": float(snapshot.get("spent_usd") or 0.0),
        "reserved_usd": float(snapshot.get("reserved_usd") or 0.0),
        "committed_usd": float(snapshot.get("committed_usd") or 0.0),
        "remaining_usd": snapshot.get("remaining_usd"),
        "poisoned": bool(snapshot.get("poisoned")),
        "refused_attempts": int(totals.get("refused_attempts") or 0),
    }
    cost = dict(payload.get("cost") or {})
    for key in (
        "metered_api_usd", "flat_rate_quota_calls",
        "flat_rate_quota_tokens", "local_gpu_calls", "local_gpu_seconds",
        "electricity_kwh_est", "electricity_usd_est",
        "ambiguous_liability_usd", "total_committed_usd",
        "refused_attempts",
    ):
        if key in totals:
            cost[key] = totals[key]
    cost["budget_mode"] = meta.get("budget_mode", "uncapped")
    cost["receipt_path"] = meta.get("receipt_path", "")
    cost["receipt"] = meta.get("receipt_path", "")
    cost["strict"] = bool(snapshot.get("strict"))
    cost["max_cost_usd"] = float(snapshot.get("max_cost_usd") or 0.0)
    cost["committed_usd"] = float(snapshot.get("committed_usd") or 0.0)
    cost["remaining_usd"] = snapshot.get("remaining_usd")
    if isinstance(meta.get("usage_evidence"), dict):
        payload["usage_evidence"] = meta["usage_evidence"]
        cost["usage_evidence"] = meta["usage_evidence"]
    payload["cost"] = cost
    payload["metered_api_usd"] = float(totals.get("metered_api_usd") or 0.0)
    payload["flat_rate_quota_calls"] = int(
        totals.get("flat_rate_quota_calls") or 0)
    payload["local_gpu_calls"] = int(totals.get("local_gpu_calls") or 0)
    return payload


def _result_budget_refused(res: Any) -> bool:
    if res is None:
        return False
    low = str(getattr(res, "reply", "") or "").lower()
    return any(marker in low for marker in (
        "strict cost cap", "cost budget exhausted", "cost budget spent",
        "token budget spent", "strict budget", "budget ceiling",
        "budget refused",
    ))

# The decision vocabulary, identical to the GUI's modal except `always_allow`
# accepted as an alias of `allow_always` (both spellings feel natural to
# clients that read our `permission_request` events).
_DECISIONS = ("allow_once", "allow_run", "allow_session",
              "allow_always", "always_allow", "deny")


def _external_read_covered(allowed, key: str) -> bool:
    """True when `key` (a resolved external directory path) is already covered
    by a session grant for `CAT_EXTERNAL_READ`: it equals a granted directory
    root or sits inside one. An overly broad granted root only ever matches
    exactly, never as a prefix, and symlinks are resolved before comparing."""
    if not key:
        return False
    for cat, k in allowed:
        if cat != security.CAT_EXTERNAL_READ:
            continue
        if security._external_read_grant_matches(key, k):
            return True
    return False


def _external_write_covered(allowed, key: str) -> bool:
    """True when `key` (a resolved external write target or folder) is covered
    by a session grant for `CAT_EXTERNAL_WRITE`. Overly broad or host-denylisted
    granted roots never prefix-match."""
    if not key:
        return False
    for cat, k in allowed:
        if cat != security.CAT_EXTERNAL_WRITE:
            continue
        if security._external_write_grant_matches(key, k):
            return True
    return False

_METHODS = _TASK_METHODS + ("steer", "permission_reply", "cancel",
                            "consolidate", "switch_profile", "status",
                            "usage", "hello",
                            # WP-9621 workstream B machine surface
                            "cutover_status", "cutover_preview",
                            "cutover_save", "cutover_edit",
                            "cutover_disable", "cutover_resume")

#: Per-method documentation for `pedacito rpc --describe`. Kept next to the
#: dispatcher so a machine client can discover the wire without scraping help.
_METHOD_DOCS: dict[str, dict] = {
    "ask": {
        "params": {"task": "string (required; aliases: message, query)",
                   "apply": "bool (default false)",
                   "refine": "bool",
                   "plan": "bool (null = engine decides)",
                   "execution_mode": "string (auto|two_phase|interleaved|"
                                     "direct|micro_step|deep_refactor)",
                   "loop": "string (alias for execution_mode; wins if both "
                           "are sent)",
                   "events": "bool (default true; false = terminal frames only)",
                   "strict_cost": "bool (bind a strict reservation ceiling)",
                   "max_cost": "number (USD cap for this run)",
                   "receipt": "string (write this run's receipt JSON here)"},
        "result": "reply, applied, changed, edits, clauses, blockers, steps, "
                  "tests_ok, cost, budget_mode, receipt_path, cost_totals, "
                  "session, selected_loop, loop_rationale, execution_decision",
    },
    "explain": {
        "params": {"question": "string (required; aliases: task, symbol, "
                               "message, query)"},
        "result": "reply",
    },
    "steer": {"params": {"text": "string (required)"},
              "result": "queued"},
    "permission_reply": {
        "params": {"request_id": "string from a permission_request event",
                   "decision": "one of " + ", ".join(_DECISIONS)},
        "result": "request_id, decision",
    },
    "cancel": {"params": {}, "result": "cancelled, active"},
    "consolidate": {"params": {}, "result": "session handoff summary "
                                               "(alias: compact)"},
    "switch_profile": {
        "params": {"profile": "string (required)", "kind": "main|scout"},
        "result": "profile, kind",
    },
    "status": {"params": {}, "result": "pid, profile, model, tier, scout, "
                                       "steps, writes, index, session, "
                                       "cache_hit, context_utilization_pct, "
                                       "budget_mode, max_cost, busy, "
                                       "protocol_version, capabilities, "
                                       "instance"},
    "usage": {
        "params": {"scope": "session|tree|project|campaign|day",
                   "session_id": "string (authorized session only)",
                   "root_task_id": "string (or tree alias)",
                   "project_id": "string",
                   "campaign_id": "string",
                   "day": "YYYY-MM-DD",
                   "timezone": "IANA timezone (default UTC)",
                   "breakdowns": "string[]"},
        "result": "versioned wp9619.usage-report.v1 read-only projection "
                  "(schema_version, contract, identity, coverage, summary, "
                  "detail, rule_counters, headroom, statement_comparison, "
                  "warnings); never mutates the ledger or calls a model",
    },
    "cutover_status": {
        "params": {"actor": "string (authenticated actor id, optional)",
                   "authority": "object (optional caller-declared posture; "
                                "delegated/read_only/project_controlled flags "
                                "are honored and never downgraded; an "
                                "explicit owner:false fails closed)",
                   "session_id": "string (optional; resolve only this "
                                 "session's own canonical ledger/ref - a "
                                 "fresh session never inherits another "
                                 "session's chain)"},
        "result": "versioned wp9621.status.v1 read-only projection (stage, "
                  "policy_revision, stage_revision, active route, exact "
                  "counters with evidence, next trigger, pending pause, "
                  "independent caps); zero inference, zero mutation",
    },
    "cutover_preview": {
        "params": {"policy": "object (required; wp9621.policy.v1 document)",
                   "actor": "string", "authority": "object"},
        "result": "versioned wp9621.preview.v1 (ok, errors, destinations with "
                  "credential readiness/prices/context, consequences); "
                  "owner-only dry run; zero inference",
    },
    "cutover_save": {
        "params": {"policy": "object (required)",
                   "expected_revision": "int (required; compare-and-swap)",
                   "explicit_stage": "int|null (optional explicit stage)",
                   "actor": "string", "authority": "object",
                   "session_id": "string (optional; the only action allowed "
                                 "to create a ledger - it creates/opens this "
                                 "session's own canonical ledger, never "
                                 "another session's)"},
        "result": "wp9621.status.v1-shaped save receipt; owner-only; invalid "
                  "edits leave the previous policy untouched",
    },
    "cutover_edit": {
        "params": {"policy": "object (required)",
                   "expected_revision": "int (required)",
                   "resulting_stage": "int (required; explicit owner stage)",
                   "actor": "string", "authority": "object",
                   "session_id": "string (optional; session-scoped ledger "
                                 "resolution; structured stale error when "
                                 "this session has no ledger)"},
        "result": "wp9621.status.v1-shaped edit receipt with consequences",
    },
    "cutover_disable": {
        "params": {"expected_revision": "int (required)",
                   "actor": "string", "authority": "object",
                   "session_id": "string (optional; session-scoped ledger "
                                 "resolution; structured stale error when "
                                 "this session has no ledger)"},
        "result": "disable receipt preserving history, liability and hard caps",
    },
    "cutover_resume": {
        "params": {"expected_revision": "int|null",
                   "expected_stage_revision": "int|null",
                   "resume_stage": "int|null (monotonic; may only advance)",
                   "actor": "string", "authority": "object",
                   "session_id": "string (optional; session-scoped ledger "
                                 "resolution; structured stale error when "
                                 "this session has no ledger)"},
        "result": "resume receipt or a structured resumable pause; owner-only",
    },
    "hello": {"params": {}, "result": "protocol_version, capabilities, "
                                      "instance"},
}


def describe() -> dict:
    """The machine-readable protocol description printed by `--describe`."""
    return {
        "protocol": "pedacito-jsonl-rpc",
        "protocol_version": PROTOCOL_VERSION,
        "capabilities": dict(CAPABILITIES),
        "transport": {
            "request": "stdin, one JSON object per line",
            "event": "stdout, one JSON object per line; diagnostics on stderr",
            "eof": "stdin EOF flushes the active task's terminal frame, then "
                   "the process exits 0",
        },
        "envelope": {
            "request": {"id": "int|string (optional)",
                        "method": "string",
                        "params": "object (optional)"},
            "event": {"kind": "string", "req_id": "string",
                      "id": "original request id (int|string)",
                      "t": "seconds since the session started"},
            "response": {"kind": "rpc_response", "id": "int|string",
                         "method": "string", "ok": "bool",
                         "result": "object (when ok)", "error": "string"},
            "result": {"kind": "result", "id": "int|string",
                       "req_id": "string", "reply": "string|null",
                       "applied": "bool", "changed": "string[]",
                       "blockers": "string[]", "cost": "object"},
            "permission_request": {
                "kind": "permission_request", "request_id": "string",
                "req_id": "string", "turn_id": "int|null",
                "category": "string", "key": "string",
                "decision_vocabulary": list(_DECISIONS),
                "timeout_seconds": "float",
                "deadline": "unix epoch seconds",
                "expires_at": "unix epoch seconds"},
        },
        "events": {"flag": "--events on|off (default on)",
                   "per_request": "params.events = false disables the "
                                  "incremental engine events for that request"},
        "methods": _METHOD_DOCS,
    }


def _flag(value: Any, *, default: bool = True) -> bool:
    """A per-request boolean that also accepts the JSON-ish spellings a
    shell/CLI client may send ("off", "false", 0, ...)."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "off", "no")
    return bool(value)


def _bounded_readline(stream) -> str:
    """Read one line with a hard size bound (``readline(MAX_LINE + 1)``), so an
    oversized frame is refused before it is buffered whole. Queue-backed test
    inputs (no ``size`` argument) fall back to an unbounded ``readline()``."""
    try:
        return stream.readline(MAX_LINE + 1)
    except TypeError:
        return stream.readline()


def _turn_id(value: Any) -> Optional[int]:
    """The numeric turn id a client's request maps to, when it carries one.

    The GUI keys permission popups and live rows by an integer turn id; RPC
    clients either send plain int ids or prefixed ones (``"r11"``, ``"req11"``)
    - both spellings resolve here so a permission event can name its turn.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    for prefix in ("req", "turn", "r"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    try:
        return int(s)
    except (TypeError, ValueError):
        return None



def _usage_report_for_context(params: dict, context: Optional[dict]) -> dict:
    """Authorized read-only UsageReport for an RPC/ACP usage request.

    WP-9619 F08: arbitrary paths are refused; explicit session/project/tree/
    campaign scopes are checked against the authorized context identity;
    default session scope is pinned to the authorized session (never the
    whole ledger); outputs are the redacted allowlisted projection.
    """
    from . import billing, session_ctx as _sctx, usage_reporting as ur
    ctx = context or {}
    cfg = ctx.get("cfg")
    root = ctx.get("root")
    if root is None and cfg is not None:
        raw_root = getattr(cfg, "_root", None)
        if raw_root:
            root = Path(str(raw_root)).expanduser()
    if root is None:
        raise ur.UsageAuthorizationError(
            "usage requires an authorized project root")
    root_path = Path(str(root)).expanduser().resolve()
    if not root_path.is_dir():
        raise ur.UsageAuthorizationError("authorized project root not found")
    for key in ("ledger_path", "path", "receipt_path"):
        if str(params.get(key) or "").strip():
            raise ur.UsageAuthorizationError(
                f"arbitrary {key} is not authorized")
    scope = str(params.get("scope") or "session").strip().lower()
    if scope not in ("session", "tree", "project", "campaign", "day"):
        raise ur.UsageReportError(f"invalid usage scope: {scope!r}")

    def _ident(name: str) -> str:
        val = str(params.get(name) or "").strip()
        if not val:
            return ""
        if ("/" in val or "\\" in val or "\x00" in val
                or val.startswith(".") or ".." in val):
            raise ur.UsageAuthorizationError(f"unsafe {name} identifier")
        return val

    project_id = _ident("project_id") or _ident("project")
    root_task_id = _ident("root_task_id") or _ident("tree")
    campaign_id = _ident("campaign_id") or _ident("campaign")
    session_id = _ident("session_id") or _ident("session")
    sess = None
    try:
        sess = _sctx.current_session()
    except Exception:
        sess = None
    lineage = _sctx.usage_lineage_identity(cfg) if cfg is not None else {}
    authorized_sid = str(getattr(cfg, "_session_id", "") or "") \
        if cfg is not None else ""
    if not authorized_sid and sess is not None:
        authorized_sid = str(getattr(sess, "session_id", "") or "")
    if not authorized_sid:
        authorized_sid = str(lineage.get("session_id") or "")
    if session_id and authorized_sid and session_id != authorized_sid:
        raise ur.UsageAuthorizationError(
            "requested session is not authorized for this context")
    authorized_roots: set[str] = set()
    for value in (authorized_sid,
                  lineage.get("root_task_id", ""),
                  getattr(cfg, "_root_task_id", "") if cfg is not None else ""):
        text = str(value or "").strip()
        if text:
            authorized_roots.add(text)
    authorized_campaigns: set[str] = set()
    for value in (lineage.get("campaign_id", ""),
                  getattr(cfg, "_campaign_id", "") if cfg is not None else ""):
        text = str(value or "").strip()
        if text:
            authorized_campaigns.add(text)
    authorized_projects: set[str] = set()

    def _absorb_info(info: dict[str, Any]) -> None:
        nonlocal authorized_sid
        top_root = str(info.get("top_root") or "").strip()
        top_session = str(info.get("top_session") or "").strip()
        if not authorized_sid and top_session:
            authorized_sid = top_session
        top_associated = bool(
            (authorized_sid and top_session == authorized_sid)
            or (top_root and top_root in authorized_roots)
            or (not authorized_sid and not authorized_roots
                and not authorized_campaigns))
        if top_associated:
            if top_root:
                authorized_roots.add(top_root)
            authorized_projects.update(
                str(p) for p in (info.get("top_projects") or ()) if str(p))
            authorized_campaigns.update(
                str(c) for c in (info.get("top_campaigns") or ()) if str(c))
        for ent in info.get("entries") or ():
            if not isinstance(ent, dict):
                continue
            if not _sctx.usage_entry_owned(
                    ent, session_id=authorized_sid,
                    root_ids=authorized_roots | authorized_campaigns):
                continue
            for value, bucket in (
                (ent.get("project_id"), authorized_projects),
                (ent.get("campaign_id"), authorized_campaigns),
                (ent.get("root_task_id"), authorized_roots),
            ):
                text = str(value or "").strip()
                if text:
                    bucket.add(text)

    timezone = str(params.get("timezone") or "UTC").strip()
    ur._tz(timezone)
    day = str(params.get("day") or "").strip() or None
    raw_breakdowns = params.get("breakdowns") or params.get("breakdown") or []
    if isinstance(raw_breakdowns, str):
        raw_breakdowns = [raw_breakdowns]
    breakdowns: list[str] = []
    for item in raw_breakdowns if isinstance(raw_breakdowns, (list, tuple)) else []:
        name = str(item or "").strip()
        if name and name not in breakdowns:
            breakdowns.append(name)

    # Locate the authorized base ledger (bound or resolved from the
    # authorized session/root lineage) before validating explicit scopes.
    base_ledger = None
    if cfg is not None:
        try:
            bound = billing.current_ledger(cfg)
            if isinstance(bound, billing.BillingLedger):
                auth_dir = _sctx.authorized_billing_dir(root_path)
                cand = Path(bound.ledger_path).resolve()
                if cand.is_relative_to(auth_dir):
                    base_ledger = bound
        except Exception:
            base_ledger = None
    if base_ledger is None and authorized_sid:
        for rid in (str(lineage.get("root_task_id") or ""), authorized_sid):
            if not rid:
                continue
            try:
                base_ledger = _sctx.resolve_read_only_ledger(
                    root_path, root_task_id=rid)
                break
            except ur.UsageAuthorizationError:
                continue
        if base_ledger is None:
            try:
                base_ledger = _rpc_find_usage_ledger(
                    root_path, "session_id", authorized_sid)
            except ur.UsageAuthorizationError:
                base_ledger = None
    auth_ctx_present = bool(
        authorized_sid or authorized_roots or authorized_campaigns)
    if base_ledger is not None:
        _absorb_info(_sctx.usage_ledger_authorization_info(base_ledger))

    # Validate caller-selected scopes before narrowing to a target ledger.
    allowed_tree_roots = authorized_roots | authorized_campaigns
    if root_task_id and auth_ctx_present \
            and root_task_id not in allowed_tree_roots:
        raise ur.UsageAuthorizationError(
            "requested tree/root is not authorized for this context")
    if campaign_id and auth_ctx_present \
            and campaign_id not in authorized_campaigns:
        raise ur.UsageAuthorizationError(
            "requested campaign is not authorized for this context")
    if project_id and auth_ctx_present \
            and project_id not in authorized_projects:
        raise ur.UsageAuthorizationError(
            "requested project is not authorized for this context")

    ledger = base_ledger if not (
        project_id or root_task_id or campaign_id or session_id) else None
    if ledger is None:
        if project_id:
            try:
                ledger = _sctx.resolve_read_only_ledger(
                    root_path, project_id=project_id)
            except ur.UsageAuthorizationError:
                if base_ledger is not None and project_id in authorized_projects:
                    ledger = base_ledger
                else:
                    raise
        elif root_task_id:
            ledger = _sctx.resolve_read_only_ledger(
                root_path, root_task_id=root_task_id)
        elif campaign_id:
            try:
                ledger = _sctx.resolve_read_only_ledger(
                    root_path, root_task_id=campaign_id)
            except ur.UsageAuthorizationError:
                ledger = _rpc_find_usage_ledger(
                    root_path, "campaign_id", campaign_id)
        elif session_id:
            try:
                ledger = _sctx.resolve_read_only_ledger(
                    root_path, root_task_id=session_id)
            except ur.UsageAuthorizationError:
                ledger = _rpc_find_usage_ledger(
                    root_path, "session_id", session_id)
        else:
            ledger = _rpc_latest_usage_ledger(root_path)
    ledger_info = _sctx.usage_ledger_authorization_info(ledger)
    if ledger is not base_ledger:
        _absorb_info(ledger_info)

    if scope == "session":
        if not session_id:
            session_id = authorized_sid
        if not session_id:
            sids = sorted({
                str(ent.get("session_id") or "")
                for ent in ledger_info.get("entries") or ()
                if isinstance(ent, dict) and str(ent.get("session_id") or "")
            })
            if len(sids) == 1:
                session_id = sids[0]
            elif len(sids) > 1:
                raise ur.UsageAuthorizationError(
                    "session scope requires an authorized session id")
            else:
                session_id = str(ledger_info.get("top_session") or "")
    if scope == "tree" and not root_task_id:
        candidate = (str(lineage.get("root_task_id") or "")
                     or (str(ledger_info.get("top_root") or "")
                         if ledger_info.get("top_session") == authorized_sid
                         or not auth_ctx_present else "")
                     or authorized_sid)
        root_task_id = candidate
    query = ur.UsageQuery(
        project_id=project_id,
        root_task_id=root_task_id,
        session_id=session_id,
        campaign_id=campaign_id,
        scope=scope,
        timezone=timezone,
        day=day,
        breakdowns=tuple(breakdowns),
    )
    report = ur.project_usage(ledger, query)
    if auth_ctx_present and scope not in ("session", "tree"):
        allowed_roots = authorized_roots | authorized_campaigns
        for row in (report.get("detail") or {}).get("attempts") or ():
            if not _sctx.usage_entry_owned(
                    row, session_id=authorized_sid or session_id,
                    root_ids=allowed_roots):
                raise ur.UsageAuthorizationError(
                    "usage scope includes rows not authorized for this "
                    "session")
    safe_report = json.loads(ur.export_usage_json(report, indent=None))
    return _sctx.scrub_usage_payload(safe_report)


def _rpc_billing_dir(root: Path):
    from . import session_ctx
    return session_ctx.authorized_billing_dir(root)


def _rpc_latest_usage_ledger(root: Path):
    from . import usage_reporting as ur
    bdir = _rpc_billing_dir(root)
    rows = []
    for path in bdir.glob("*.json"):
        try:
            real = path.resolve()
            if real.is_relative_to(bdir) and real.is_file():
                rows.append((real.stat().st_mtime, real))
        except OSError:
            continue
    if not rows:
        raise ur.UsageAuthorizationError("no authorized billing ledger found")
    rows.sort()
    return _sctx_read_only_ledger(rows[-1][1])


def _sctx_read_only_ledger(path: Path):
    from . import session_ctx as _sctx
    return _sctx.read_only_ledger(path)


def _rpc_find_usage_ledger(root: Path, field: str, ident: str):
    from . import usage_reporting as ur
    bdir = _rpc_billing_dir(root)
    for path in sorted(bdir.glob("*.json")):
        try:
            real = path.resolve()
        except OSError:
            continue
        if not real.is_relative_to(bdir) or not real.is_file():
            continue
        try:
            data = json.loads(real.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        entries = data.get("entries") or []
        if str(data.get(field) or "") == ident or any(
                isinstance(e, dict) and str(e.get(field) or "") == ident
                for e in entries):
            return _sctx_read_only_ledger(real)
    raise ur.UsageAuthorizationError(
        "no authorized ledger found for the requested scope")


# --------------------------------------------------------------------------
# WP-9621 workstream B: owner-only session cutover machine surface.
#
# Authority is fail closed.  Caller-declared delegated/read_only/
# project_controlled postures are always honored and never downgraded, and a
# lineage identity marking a descendant or worker context (subagent child,
# scheduled task, campaign worker, retry, parented session) is presented as
# delegated so the frozen core refuses every policy write and inspection from
# it.  Trusted session/root lineage identity still propagates through the
# existing WP-9619 bindings; it never grants policy-write rights.
# --------------------------------------------------------------------------

_CUTOVER_DESCENDANT_ENV_KEYS = (
    "PEDACITO_USAGE_CHILD_ID",
    "PEDACITO_USAGE_ROLE",
    "PEDACITO_USAGE_SITE",
    "PEDACITO_USAGE_SCHEDULED_TASK_ID",
    "PEDACITO_USAGE_ACTOR",
    "PEDACITO_USAGE_PARENT_TASK_ID",
)
_CUTOVER_DESCENDANT_ROLES = frozenset({
    "subagent", "scheduled", "scheduler", "campaign_worker", "campaign",
    "worker", "child",
})
_CUTOVER_DESCENDANT_SITES = frozenset({
    "subagent", "scheduler", "campaign", "child",
})

#: The WP-9621 machine-surface methods (owner-only policy management plus
#: zero-inference reads).
_CUTOVER_METHODS = frozenset({
    "cutover_status", "cutover_preview", "cutover_save", "cutover_edit",
    "cutover_disable", "cutover_resume",
})


def cutover_lineage_posture(cfg=None, env=None):
    """Return ``(delegated, reasons, lineage_identity)`` for this context.

    ``reasons`` names every descendant marker found (environment lineage,
    cfg lineage identity fields or an explicit ``_cutover_delegated``
    posture).  Any reason makes the context delegated: the frozen core then
    refuses cutover policy writes (and inspection) with a structured
    ``wp9621.error.v1`` authorization error.
    """
    import os
    env = os.environ if env is None else env
    reasons: list[str] = []
    for key in _CUTOVER_DESCENDANT_ENV_KEYS:
        if str(env.get(key, "") or "").strip():
            reasons.append(f"lineage_env:{key}")
    ident: dict = {}
    try:
        from . import session_ctx as _sctx
        if cfg is not None:
            ident = dict(_sctx.usage_lineage_identity(cfg) or {})
    except Exception:
        ident = {}
    if bool(getattr(cfg, "_cutover_delegated", False)):
        reasons.append("cutover_delegated_posture")
    if str(ident.get("child_id") or "").strip():
        reasons.append("lineage_child")
    if str(ident.get("parent_task_id") or "").strip():
        reasons.append("lineage_parent")
    role = str(ident.get("role") or "").strip().lower()
    site = str(ident.get("site") or "").strip().lower()
    if role in _CUTOVER_DESCENDANT_ROLES:
        reasons.append(f"lineage_role:{role}")
    if site in _CUTOVER_DESCENDANT_SITES:
        reasons.append(f"lineage_site:{site}")
    if str(ident.get("scheduled_task_id") or "").strip():
        reasons.append("lineage_scheduled")
    if str(ident.get("retry_of") or "").strip():
        reasons.append("lineage_retry")
    return bool(reasons), reasons, ident


def cutover_authority(params: dict | None = None, cfg=None,
                      ident_name: str = "") -> dict:
    """Build the WP-9621 authority payload for one machine-surface call.

    Local owner surfaces (CLI, warm RPC process) act with owner authority
    under an authenticated actor id (explicit ``actor`` param, the instance
    identity name or ``"owner"``).  Declared non-owner postures and descendant
    lineage always win, so delegated/read-only/project-controlled callers are
    rejected by :mod:`pedacito.session_cutover` instead of being trusted.

    WP9621-F08: an explicit non-owner declaration fails closed.  When the
    declared ``authority`` object (or the flat params) carries ``owner`` with
    a false value, the payload reports ``owner: False`` - never an upgrade to
    owner - so the frozen core refuses the call with a structured
    ``owner_required`` error.
    """
    params = params if isinstance(params, dict) else {}
    declared = params.get("authority")
    if not isinstance(declared, dict):
        declared = {}
    delegated_ctx, reasons, _ident = cutover_lineage_posture(cfg)
    delegated = (delegated_ctx
                 or bool(declared.get("delegated"))
                 or bool(params.get("delegated")))
    read_only = bool(declared.get("read_only")) or bool(params.get("read_only"))
    project_controlled = (bool(declared.get("project_controlled"))
                          or bool(params.get("project_controlled")))
    # Fail closed on an explicit owner denial in either the declared authority
    # object or the flat params (WP9621-F08): ``{"owner": False}`` (or any
    # present-but-false value) is a non-owner declaration, never ignored.
    owner_denied = (("owner" in declared and not declared.get("owner"))
                    or ("owner" in params and not params.get("owner")))
    actor = str(params.get("actor") or declared.get("actor") or "").strip()
    if not actor:
        actor = str(ident_name or "").strip() or "owner"
    return {
        "owner": not (delegated or read_only or project_controlled
                      or owner_denied),
        "actor": actor,
        "delegated": delegated,
        "project_controlled": project_controlled,
        "read_only": read_only,
        "lineage_reasons": reasons,
    }


def _cutover_require_owner(authority: dict) -> None:
    """Fail closed on every non-owner posture before any ledger work, with
    the same structured codes the frozen core raises (WP9621-F08)."""
    from . import session_cutover as sc
    if authority.get("read_only"):
        raise sc.CutoverAuthorizationError(
            "read_only",
            "read-only handle cannot mutate or inspect cutover state")
    if authority.get("delegated"):
        raise sc.CutoverAuthorizationError(
            "delegated_not_owner",
            "delegated workers cannot manage cutover policy")
    if authority.get("project_controlled"):
        raise sc.CutoverAuthorizationError(
            "project_controlled_not_owner",
            "project-controlled mutations cannot manage cutover policy")
    if (not authority.get("owner")
            or str(authority.get("actor") or "") == "delegated"):
        raise sc.CutoverAuthorizationError(
            "owner_required", "cutover operation is owner-only")


def _cutover_error_payload(exc) -> dict:
    """Structured ``wp9621.error.v1`` payload, including a pause record."""
    payload = exc.to_dict()
    pause = getattr(exc, "pause", None)
    if isinstance(pause, dict) and pause:
        payload["pause"] = dict(pause)
    return payload


def _cutover_billing_dir(root: Path) -> Path:
    return _rpc_billing_dir(root)


_CUTOVER_PROJECT_REF_SCHEMA = "wp9621.project-ref.v1"


def _cutover_billing_root(root: Path) -> tuple[Path, Path]:
    from . import instance_paths
    state_dir = instance_paths.project_state_dir(Path(root))
    return state_dir, state_dir / "billing"


def _cutover_project_ref_path(root: Path) -> Path:
    """Durable project-level reference for the default cutover chain ledger."""
    state_dir, _bdir = _cutover_billing_root(root)
    return state_dir / "cutover_ref.json"


def _cutover_load_project_ref(root: Path) -> Path | None:
    """Resolve the durable project-level cutover ledger reference.

    The reference records the ledger that owns the project's default cutover
    chain, so resolution never depends on whichever billing ledger happens
    to have the newest mtime.  Any target outside the authorized billing
    directory (or a malformed/missing target) is ignored, never trusted.
    """
    _state_dir, bdir = _cutover_billing_root(root)
    ref_path = _cutover_project_ref_path(root)
    try:
        if not ref_path.is_file():
            return None
        data = json.loads(ref_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema") not in (None, _CUTOVER_PROJECT_REF_SCHEMA):
        return None
    raw = str(data.get("ledger_path") or "").strip()
    if not raw:
        return None
    try:
        real_bdir = bdir.resolve()
        real = Path(raw).expanduser().resolve()
    except OSError:
        return None
    if (not bdir.is_dir() or not real.is_relative_to(real_bdir)
            or real.suffix != ".json" or not real.is_file()):
        return None
    return real


def _cutover_remember_project_ref(root: Path, ledger: Any,
                                  payload: Any = None) -> None:
    """Persist the project-level reference to ``ledger`` after a successful
    default (non-session-scoped) chain mutation.  Best-effort: the policy is
    already committed on the canonical ledger."""
    from . import billing
    path = getattr(ledger, "ledger_path", None)
    if path is None:
        return
    try:
        _state_dir, bdir = _cutover_billing_root(root)
        if not bdir.is_dir():
            return
        real_bdir = bdir.resolve()
        real = Path(path).expanduser().resolve()
        if not real.is_relative_to(real_bdir) or real.suffix != ".json":
            return
        info = payload if isinstance(payload, dict) else {}
        ref = {
            "schema": _CUTOVER_PROJECT_REF_SCHEMA,
            "ledger_path": str(real),
            "root_task_id": str(getattr(ledger, "root_task_id", "") or ""),
            "policy_revision": int(info.get("policy_revision") or 0),
            "source_revision": int(info.get("source_revision") or 0),
        }
        billing._atomic_write_json(_cutover_project_ref_path(root), ref)
    except (OSError, ValueError, TypeError):
        return


def _cutover_ledger_has_policy(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    routing = data.get("routing")
    if not isinstance(routing, dict):
        return False
    if isinstance(routing.get("policy"), dict):
        return True
    try:
        return int(routing.get("policy_revision") or 0) > 0
    except (TypeError, ValueError):
        return False


def _cutover_policy_ledger_paths(root: Path) -> list[Path]:
    """Every authorized billing ledger that holds a cutover policy document."""
    _state_dir, bdir = _cutover_billing_root(root)
    if not bdir.is_dir():
        return []
    try:
        real_bdir = bdir.resolve()
    except OSError:
        return []
    found: dict[str, Path] = {}
    for path in bdir.glob("*.json"):
        try:
            real = path.resolve()
            if not real.is_relative_to(real_bdir) or not real.is_file():
                continue
            data = json.loads(real.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if _cutover_ledger_has_policy(data):
            found[str(real)] = real
    return sorted(found.values())


def _cutover_ledger_path(root: Path) -> Path | None:
    """Resolve the canonical default cutover ledger without trusting mtime.

    Resolution order: durable project reference, then legacy migration from
    the unique policy-bearing ledger (or the CLI's canonical
    ``cutover_session.json`` if several policies exist and it is present).
    ``None`` when no chain exists yet.  Ambiguous legacy migrations raise a
    structured error instead of silently picking a ledger.
    """
    from . import session_cutover as sc
    ref = _cutover_load_project_ref(root)
    if ref is not None:
        return ref
    candidates = _cutover_policy_ledger_paths(root)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        canonical = [p for p in candidates
                     if p.name == "cutover_session.json"]
        if len(canonical) == 1:
            return canonical[0]
        raise sc.CutoverError(
            "ambiguous_ledger",
            "multiple cutover policy ledgers exist; use --session to select "
            "one explicitly",
            reasons=["ambiguous_policy_ledger"],
            details={"candidates": [p.name for p in candidates]})
    return None


def _cutover_open_ledger(root: Path, *, mutate: bool,
                         create: bool = False):
    """Open the canonical ledger writer/read-only (or create it on first
    owner authorization).  Returns ``None`` when nothing exists and creation
    is not allowed."""
    from . import billing
    path = _cutover_ledger_path(root)
    if path is None:
        if not create:
            return None
        _state_dir, bdir = _cutover_billing_root(root)
        ledger = billing.create_task_ledger(
            "cutover_session", budget_dir=bdir)
        return ledger
    if mutate:
        # Reopen through the durable path: persisted root/project identities
        # and caps survive; nothing is reset.
        return billing.BillingLedger(path)
    return _sctx_read_only_ledger(path)


#: Session ids the machine cutover surface accepts (same shape the GUI/TUI
#: validate before touching a session-scoped ledger; the 64-char bound keeps
#: the sanitized ledger filename identical to the id so lineage matching is
#: exact).
_CUTOVER_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _cutover_session_billing_dir(root: Path):
    """The authorized billing directory for session-scoped resolution.

    ``None`` when the billing directory does not exist yet (a fresh project:
    no session can have a chain there).  A directory that resolves outside
    the authorized project state raises a structured authorization error
    instead of being trusted.
    """
    from . import instance_paths, session_ctx
    from .usage_reporting import UsageAuthorizationError
    billing_dir = instance_paths.project_state_dir(root) / "billing"
    if not billing_dir.is_dir():
        return None
    try:
        return session_ctx.authorized_billing_dir(root)
    except UsageAuthorizationError as exc:
        from . import session_cutover as sc
        raise sc.CutoverAuthorizationError(
            "owner_required", str(exc),
            reasons=["billing_dir_unauthorized"]) from exc


def _cutover_ledger_identities(data: dict) -> set:
    """Every session/root identity a ledger JSON claims (top-level and
    per-entry), used for lineage matching (WP9621-F08)."""
    identities = {
        str(data.get("session_id") or ""),
        str(data.get("root_task_id") or ""),
    }
    for entry in data.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        identities.update(str(entry.get(key) or "") for key in (
            "session_id", "child_id", "root_task_id"))
    identities.discard("")
    return identities


def _cutover_open_session_ledger(root: Path, session_id: str, *,
                                 mutate: bool, create: bool = False):
    """Open only the requested session's own canonical ledger (WP9621-F08).

    Resolution mirrors the GUI/TUI isolation semantics:

    1. the durable ``SessionStore.load_cutover_ref`` reference for this
       session, validated against the authorized billing directory AND the
       referenced ledger's own lineage (a ref for another session, a
       sibling ledger or an unauthorized path is refused with a structured
       error, never opened);
    2. a ledger lineage match (top-level ``session_id``/``root_task_id`` or
       per-entry ``session_id``/``child_id``/``root_task_id`` identities);
    3. fresh-session behavior: reads see no chain (``None``), and only an
       authorized ``save`` (``mutate and create``) makes a brand-new ledger
       named for this session that inherits no other session's chain.

    An empty ``session_id`` keeps the legacy newest-ledger behavior of
    :func:`_cutover_open_ledger`.  A fresh session therefore never inherits
    another session's chain, and an explicit session selects only its own
    ledger/ref.
    """
    from . import billing, session_cutover as sc, session_store
    sid = str(session_id or "").strip()
    if not sid:
        return _cutover_open_ledger(root, mutate=mutate, create=create)
    if not _CUTOVER_SESSION_ID_RE.fullmatch(sid) or ".." in sid:
        raise sc.CutoverValidationError(
            "invalid session id", reasons=["invalid_session"])
    billing_dir = _cutover_session_billing_dir(root)

    def open_real(real: Path):
        return (billing.BillingLedger(real) if mutate
                else _sctx_read_only_ledger(real))

    # 1. Validated durable cutover ref (written by the GUI/TUI surfaces).
    ref = None
    try:
        with session_store.SessionStore(root, read_only=True) as store:
            ref = store.load_cutover_ref(sid)
    except Exception:
        ref = None
    if isinstance(ref, dict):
        ref_sid = str(ref.get("session_id") or "").strip()
        if ref_sid and ref_sid != sid:
            raise sc.CutoverAuthorizationError(
                "owner_required",
                "durable cutover reference belongs to another session",
                reasons=["session_ref_foreign"],
                details={"session_id": sid})
        ref_path = str(ref.get("ledger_path") or "").strip()
        if ref_path:
            try:
                real = Path(ref_path).expanduser().resolve()
            except OSError as exc:
                raise sc.CutoverAuthorizationError(
                    "owner_required",
                    "cutover ledger reference is not authorized",
                    reasons=["ledger_ref_unauthorized"],
                    details={"session_id": sid}) from exc
            if (billing_dir is None
                    or not real.is_relative_to(billing_dir)
                    or real.suffix != ".json" or not real.is_file()):
                raise sc.CutoverAuthorizationError(
                    "owner_required",
                    "cutover ledger reference is not authorized",
                    reasons=["ledger_ref_unauthorized"],
                    details={"session_id": sid})
            # Cross-check the reference against the ledger's own lineage:
            # only this session's ledger (or a GUI/TUI ``cutover_<sid>``
            # ledger for it) may be opened through the ref.
            try:
                data = json.loads(real.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError) as exc:
                raise sc.CutoverAuthorizationError(
                    "owner_required",
                    "cutover ledger reference could not be validated",
                    reasons=["ledger_ref_unvalidated"],
                    details={"session_id": sid}) from exc
            if not isinstance(data, dict):
                raise sc.CutoverAuthorizationError(
                    "owner_required",
                    "cutover ledger reference could not be validated",
                    reasons=["ledger_ref_unvalidated"],
                    details={"session_id": sid})
            if (sid not in _cutover_ledger_identities(data)
                    and str(data.get("root_task_id") or "") != "cutover_" + sid):
                raise sc.CutoverAuthorizationError(
                    "owner_required",
                    "cutover ledger reference does not belong to this session",
                    reasons=["ledger_ref_foreign"],
                    details={"session_id": sid})
            return open_real(real)
        # A ref without a ledger path falls through to lineage matching
        # (same semantics as the GUI/TUI resolution order).

    # 2. Lineage match: never a sibling ledger.
    candidates: list[tuple[int, Path]] = []
    if billing_dir is not None and billing_dir.is_dir():
        for path in billing_dir.glob("*.json"):
            try:
                real = path.resolve()
                if not real.is_relative_to(billing_dir) or not real.is_file():
                    continue
                data = json.loads(real.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                if sid in _cutover_ledger_identities(data):
                    candidates.append((real.stat().st_mtime_ns, real))
            except (OSError, ValueError, TypeError):
                continue
    if candidates:
        return open_real(sorted(candidates)[-1][1])

    # 3. Fresh-session behavior: nothing to inherit.  Reads stay empty; only
    # an authorized save creates this session's own canonical ledger.
    if not (mutate and create):
        return None
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", sid)[:64] or "session"
    return billing.create_task_ledger(safe, workspace_root=root)


class RpcOut:
    """Thread-safe JSONL writer for stdout - the one stream every frame obeys.

    Doubles as ``EventLog.tee``'s consumer: the engine writes each event as a
    JSON line, we parse it back, tag it with the active request's ``req_id``
    and forward it, counting terminal ``result`` events so the server knows
    whether the engine already spoke for itself. A line we cannot round-trip
    is dropped to stderr, never written raw onto stdout.
    """

    def __init__(self, real_out: TextIO,
                 tag: Callable[[], Optional[str]] = lambda: None,
                 suppress: tuple = (),
                 id_tag: Optional[Callable[[], Any]] = None):
        self._out = real_out
        self._tag = tag
        # Optional companion to `tag`: it returns the caller's ORIGINAL
        # request id (int or str), which every streamed event frame carries
        # as `"id"` so a JSON-RPC 2.0 transport can pair updates with the
        # request that produced them without re-parsing `req_id`.
        self._id_tag = id_tag
        self._suppress = tuple(suppress)
        self._lock = threading.Lock()
        self._buf_lock = threading.Lock()
        self._buf = ""
        self._closed = False
        # Live event streaming. ``False`` still writes terminal frames
        # (rpc_response/result/reply/permission_request) but drops the
        # engine's incremental events - `pedacito rpc --events off`.
        self.events = True
        self._results = 0  # `kind:"result"` events let through - see _task_worker

    @property
    def results(self) -> int:
        with self._lock:
            return self._results

    @results.setter
    def results(self, value: int) -> None:
        with self._lock:
            self._results = value

    # -- EventLog.tee duck-type ------------------------------------------ #
    def write(self, s: str) -> Optional[int]:
        if self._closed:
            return 0
        n = len(s)
        # Buffer assembly is under its own lock so two producers cannot
        # interleave byte fragments into a malformed JSON line; complete
        # lines are emitted through the ordinary per-frame lock.
        with self._buf_lock:
            self._buf += s
            lines: list[str] = []
            while True:
                nl = self._buf.find("\n")
                if nl < 0:
                    break
                line, self._buf = self._buf[:nl], self._buf[nl + 1:]
                lines.append(line)
        for line in lines:
            self._emit_line(line)
        return n

    def flush(self) -> None:
        pass  # frames go out whole; the buffer holds at most one partial line

    def close(self) -> None:
        self._closed = True

    @property
    def closed(self) -> bool:
        return self._closed

    def _emit_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            self._to_stderr(line)
            return
        if not isinstance(event, dict):
            self._to_stderr(line)
            return
        if event.get("kind") in self._suppress:
            return
        if not self.events:
            return
        req = self._tag()
        if req is not None:
            event["req_id"] = req
            original = self._id_tag() if self._id_tag is not None else None
            if original is not None:
                event["id"] = original
        if event.get("kind") == "result":
            with self._lock:
                self._results += 1
        self.emit(event)

    def emit(self, obj: dict) -> None:
        """Serialize + write one frame under the lock (atomic JSONL line)."""
        try:
            line = json.dumps(obj, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return
        with self._lock:
            if self._closed:
                return
            try:
                self._out.write(line + "\n")
                self._out.flush()
            except (ValueError, OSError):
                self._closed = True

    def _to_stderr(self, line: str) -> None:
        with self._lock:
            try:
                sys.stderr.write(f"[rpc:dropped] {line[:500]}\n")
            except (ValueError, OSError):
                pass


class RpcServer:
    """The stdin loop + the method dispatcher.

    All engine/CLI knowledge arrives as injected callables so the dispatch,
    tagging and permission-broker logic is unit-testable with plain fakes -
    the transport is the product here, not the task execution.
    """

    def __init__(
        self,
        *,
        run: Callable[..., Any],            # (task, apply, refine, plan) -> TaskResult
        explain: Callable[[str], str],      # symbol -> human report
        status: Callable[[], dict],         # -> status payload
        switch: Callable[[str, str], str],  # (ref, kind) -> profile name for the session
        input_stream: Optional[TextIO] = None,
        output: Optional[RpcOut] = None,
        ensure_lock: Optional[Callable[[], Any]] = None,
        save_checkpoint: Optional[Callable[[], None]] = None,
        always_apply: Optional[Callable[[str, str, str], None]] = None,
        consolidate: Optional[Callable[[], dict]] = None,
        permission_timeout: float = PERMISSION_TIMEOUT,
        events: bool = True,
    ):
        self._run = run
        self._explain = explain
        self._status = status
        self._switch = switch
        self._ensure_lock = ensure_lock
        self._save_checkpoint = save_checkpoint
        self._consolidate = consolidate
        self._in = input_stream if input_stream is not None else sys.stdin
        self._perm_timeout = max(1.0, float(permission_timeout))
        self._events = bool(events)
        self.out = output or RpcOut(sys.stdout, lambda: self._tag_for(None),
                                    id_tag=lambda: self._id_for(None))
        self._mu = threading.Lock()
        self._active: Optional[str] = None      # req_id of the running task
        self._active_raw: Any = None            # caller's original id value
        self._seq = 0
        self._busy = threading.Event()
        self._cancel = threading.Event()
        self._ready = threading.Event()          # serve() has installed its hook
        self._client = None                     # LLMClient, for mid-stream cancel
        self._worker: Optional[threading.Thread] = None
        self._steer_q: "queue.Queue[str]" = queue.Queue()

        # -- permission broker state (mirrors gui/core.py STATE) ------------
        # one slot per outstanding request; the worker parks on its event, the
        # stdin thread fills it from permission_reply
        self._perm: dict[str, dict] = {}
        self._perm_seq = 0
        # R15-F3: deadline/timeout supervision for headless JSONL/ACP clients.
        self._perm_timed_out: dict[str, dict] = {}
        self._perm_timeouts: list[dict] = []
        self._allowed: set = set()          # (category, key) -> session-allowed
        # WP-9009: run-scoped grants (`allow_run`) live apart from session-scoped
        # ones so a new run clears only the run grants, never `allow_session`.
        self._run_allowed: set = set()       # (category, key) -> run-allowed
        self._local_service_ports: set[int] = set()
        # glue callback: (category, key, setting_key) -> flip live cfg knobs
        self._always_apply = always_apply

    def active_local_service_ports(self) -> tuple[int, ...]:
        with self._mu:
            return tuple(sorted(self._local_service_ports))

    def active_external_write_roots(self) -> tuple[Path, ...]:
        out: dict[str, Path] = {}
        with self._mu:
            allowed = list(self._allowed | self._run_allowed)
        for cat, k in allowed:
            if cat != security.CAT_EXTERNAL_WRITE:
                continue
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

    # ------------------------------------------------------------------ #
    # event tagging
    # ------------------------------------------------------------------ #
    def _tag_for(self, explicit: Optional[str]) -> Optional[str]:
        if explicit is not None:
            return explicit
        with self._mu:
            return self._active

    def _id_for(self, explicit: Any = None) -> Any:
        """The original request id (int or str), for ACP/JSON-RPC pairing."""
        if explicit is not None:
            return explicit
        with self._mu:
            return self._active_raw

    def _set_active(self, req_id: Optional[str], *,
                    expected: Optional[str] = None,
                    raw: Any = None) -> None:
        with self._mu:
            if expected is not None and self._active != expected:
                return
            self._active = req_id
            self._active_raw = req_id if raw is None else raw
            if req_id is None:
                self._busy.clear()
            else:
                self._busy.set()

    def bind_input(self, stream: TextIO) -> None:
        """Point the request loop at another stream.

        Transports that own stdin themselves (the ACP bridge) feed requests
        through a queue and let `serve()` do the dispatching, tagging and
        permission brokerage exactly as it does for a raw JSONL client.
        """
        self._in = stream

    def wait_ready(self, timeout: Optional[float] = None) -> bool:
        """Block until `serve()` has installed the permission broker (or the
        timeout expires). Transports that dispatch from their own thread use
        this so a first request cannot race the hook installation."""
        return self._ready.wait(timeout)

    def _frame(self, req_id: Any, method: str, *, result: Any = None,
               error: Any = None) -> dict:
        frame = {"kind": "rpc_response", "id": req_id, "method": method,
                 "ok": error is None}
        if result is not None:
            frame["result"] = result
        if error is not None:
            frame["error"] = str(error)
        if result is None and error is None:
            frame["result"] = {"ok": True}
        return frame

    # ------------------------------------------------------------------ #
    # dispatch (runs on the stdin thread)
    # ------------------------------------------------------------------ #
    def dispatch(self, msg: dict) -> Optional[dict]:
        """Handle one decoded request; return the frame to emit, or None when
        the method streams its own frames from a worker thread."""
        req_id = msg.get("id")
        if req_id is None or req_id == "":
            self._seq += 1
            req_id = f"srv-{uuid.uuid4().hex[:8]}-{self._seq}"
        method = str(msg.get("method") or msg.get("op") or "")
        if method == "compact":       # OpenCode-style alias
            method = "consolidate"
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}

        # Fail closed on an instance-identity mismatch instead of serving a
        # request under the process's default identity.
        try:
            from . import instance_paths as _instance_paths
            _instance_paths.check_requested_instance(
                params.get("instance"), source="rpc request")
        except Exception as exc:
            return self._frame(req_id, method, error=str(exc))

        if method in _TASK_METHODS:
            if self._busy.is_set():
                return self._frame(req_id, method,
                                   error="busy: one task at a time; steer or "
                                         "cancel the active one first")
            return self._start_task(req_id, method, params)

        if method == "switch_profile":
            if self._busy.is_set():
                return self._frame(req_id, method,
                                   error="busy: cannot switch profiles mid-task")
            ref = str(params.get("profile") or params.get("ref") or "")
            kind = str(params.get("kind") or "main")
            if kind not in ("main", "scout"):
                return self._frame(req_id, method,
                                   error="kind must be 'main' or 'scout'")
            if not ref:
                return self._frame(req_id, method, error="missing params.profile")
            try:
                name = self._switch(ref, kind)
            except SystemExit:
                return self._frame(req_id, method,
                                   error=f"unknown {kind} profile {ref!r}")
            except (ValueError, KeyError, OSError) as exc:
                return self._frame(req_id, method, error=str(exc))
            return self._frame(req_id, method,
                               result={"profile": name, "kind": kind})

        if method == "usage":
            try:
                payload = _usage_report_for_context(params, _RPC_RUN_CONTEXT.get())
            except Exception as exc:
                from . import usage_reporting as _ur
                if isinstance(exc, (_ur.UsageAuthorizationError,
                                    _ur.UsageReportError,
                                    ValueError, OSError)):
                    return self._frame(req_id, method, error=str(exc))
                return self._frame(req_id, method, error=str(exc))
            return self._frame(req_id, method, result=payload)

        if method in _CUTOVER_METHODS:
            return self._cutover_dispatch(req_id, method, params)

        if method == "status":
            try:
                payload = dict(self._status())
            except (ValueError, KeyError, OSError) as exc:
                return self._frame(req_id, method, error=str(exc))
            ctx = _RPC_RUN_CONTEXT.get() or {}
            cfg = ctx.get("cfg")
            if cfg is not None:
                try:
                    strict, max_cost, mode = _rpc_budget_settings(cfg, {})
                    payload.setdefault("budget_mode", mode)
                    payload["strict_cost_budget"] = bool(strict)
                    payload["max_cost"] = float(max_cost)
                    payload["budget_label"] = _rpc_budget_label(mode, max_cost)
                except Exception:
                    pass
            payload["busy"] = self._busy.is_set()
            payload["protocol_version"] = PROTOCOL_VERSION
            payload["capabilities"] = dict(CAPABILITIES)
            from . import instance_paths as _instance_paths
            ident = _instance_paths.current_identity()
            payload["instance"] = _instance_paths.identity_payload(ident)
            payload["instance_name"] = ident.name
            payload["instance_kind"] = ident.kind
            return self._frame(req_id, method, result=payload)

        if method == "hello":
            from . import instance_paths as _instance_paths
            ident = _instance_paths.current_identity()
            return self._frame(req_id, method, result={
                "protocol_version": PROTOCOL_VERSION,
                "capabilities": dict(CAPABILITIES),
                "instance": _instance_paths.identity_payload(ident),
                "instance_name": ident.name,
                "instance_kind": ident.kind,
            })

        if method == "consolidate":
            if self._busy.is_set():
                return self._frame(req_id, method,
                                   error="busy: cannot consolidate mid-task")
            if self._consolidate is None:
                return self._frame(req_id, method,
                                   error="consolidate is not wired in this "
                                         "session")
            try:
                payload = dict(self._consolidate())
            except (ValueError, KeyError, OSError) as exc:
                return self._frame(req_id, method, error=str(exc))
            return self._frame(req_id, method, result=payload)

        if method == "permission_reply":
            rid = str(params.get("request_id") or params.get("id") or "")
            decision = str(params.get("decision") or "")
            if decision not in _DECISIONS:
                # Validate before looking up the slot: an invalid decision
                # must never consume a pending request.
                return self._frame(req_id, method,
                                   error=f"decision must be one of {list(_DECISIONS)}")
            with self._mu:
                slot = self._perm.get(rid)
                if slot is None:
                    return self._frame(
                        req_id, method,
                        error=f"no pending permission request {rid!r}")
                if slot["decision"]:
                    return self._frame(
                        req_id, method,
                        error=f"permission request {rid!r} was already answered")
                slot["decision"] = decision
                slot["event"].set()
            return self._frame(req_id, method,
                               result={"request_id": rid, "decision": decision})

        if method == "steer":
            if not self._busy.is_set():
                return self._frame(req_id, method,
                                   error="no active task to steer")
            text = str(params.get("text") or "")
            if not text.strip():
                return self._frame(req_id, method, error="missing params.text")
            with self._mu:
                q = self._steer_q
            q.put(text)
            return self._frame(req_id, method, result={"queued": True})

        if method == "cancel":
            active = self._tag_for(None)
            self._cancel.set()
            # nudge a mid-stream LLM call so it raises CancelledError now
            # rather than at the next step boundary
            with self._mu:
                client = self._client
            if client is not None:
                try:
                    client.cancel()
                except Exception:
                    pass
            with self._mu:
                for slot in self._perm.values():
                    if not slot["decision"]:
                        slot["decision"] = "deny"
                        slot["event"].set()
            return self._frame(req_id, method,
                               result={"cancelled": True,
                                       "active": active is not None})

        return self._frame(req_id, method,
                           error=f"unknown method {method!r}; expected one of "
                                 f"{list(_METHODS)}")

    # ------------------------------------------------------------------ #
    # WP-9621 workstream B: owner-only session cutover machine surface
    # ------------------------------------------------------------------ #
    def _cutover_dispatch(self, req_id: Any, method: str,
                          params: dict) -> dict:
        """Serve one cutover request with structured ``wp9621.error.v1``
        payloads.  Every branch is zero inference: no model, no provider call,
        no network.  Failures carry the typed core error next to the standard
        ``error`` string so SDKs can branch on ``code``/``reasons``/``pause``.
        """
        from . import session_cutover as sc
        ctx = _RPC_RUN_CONTEXT.get() or {}
        cfg = ctx.get("cfg")
        root = ctx.get("root")
        if root is None and cfg is not None:
            root = getattr(cfg, "_root", None) or getattr(cfg, "root", None)
        if root is None:
            return self._frame(req_id, method,
                               error="cutover requires a bound project root")
        try:
            root = Path(str(root)).expanduser().resolve()
        except OSError as exc:
            return self._frame(req_id, method, error=str(exc))
        ident_name = ""
        try:
            from . import instance_paths as _ip
            ident_name = str(_ip.current_identity().name or "")
        except Exception:
            ident_name = ""
        authority = cutover_authority(params, cfg, ident_name)
        # WP9621-F08: an explicit session_id (or the ``session`` alias) scopes
        # every ledger resolution to that session's own canonical ledger;
        # without it the legacy newest-ledger behavior is preserved.
        session_id = str(params.get("session_id")
                         or params.get("session") or "").strip()
        try:
            _cutover_require_owner(authority)
            if method == "cutover_status":
                ledger = _cutover_open_session_ledger(
                    root, session_id, mutate=False)
                if ledger is None:
                    # No chain has ever been authorized here: the legacy
                    # dispatch path stays in charge.  Read-only, zero calls.
                    result = {
                        "schema": sc.STATUS_SCHEMA, "policy": None,
                        "policy_revision": 0, "stage": 0, "stage_revision": 0,
                        "policy_enabled": False, "no_chain_enabled": True,
                        "active_route": "", "active_route_fingerprint": "",
                        "source_revision": 0, "ledger_revision": 0,
                        "last_decision": None, "pending_pause": None,
                        "next_trigger": None, "remaining_rules": [],
                        "history_count": 0, "read_only": False,
                        "inference_calls": 0,
                    }
                else:
                    result = sc.get_status(ledger, cfg, authority=authority)
                if session_id:
                    # Observability: the client sees which session this
                    # status was resolved for (never another session's chain).
                    result["session_id"] = session_id
            elif method == "cutover_preview":
                policy = params.get("policy")
                if not isinstance(policy, dict):
                    return self._frame(
                        req_id, method,
                        error="missing params.policy (wp9621.policy.v1 object)")
                if cfg is None:
                    return self._frame(
                        req_id, method,
                        error="cutover preview requires a bound config")
                result = sc.preview_policy(cfg, policy, authority=authority)
            elif method in ("cutover_save", "cutover_edit",
                            "cutover_disable", "cutover_resume"):
                if cfg is None:
                    return self._frame(
                        req_id, method,
                        error="cutover mutation requires a bound config")
                ledger = _cutover_open_session_ledger(
                    root, session_id, mutate=True,
                    create=(method == "cutover_save"))
                if ledger is None:
                    raise sc.CutoverStaleError(
                        "no canonical cutover ledger exists yet; save a "
                        "policy first",
                        details={"no_ledger": True,
                                 **({"session_id": session_id}
                                    if session_id else {})})
                if method == "cutover_save":
                    policy = params.get("policy")
                    if not isinstance(policy, dict):
                        return self._frame(
                            req_id, method,
                            error="missing params.policy (wp9621.policy.v1 "
                                  "object)")
                    result = sc.save_policy(
                        ledger, cfg, policy,
                        expected_revision=params.get("expected_revision"),
                        explicit_stage=params.get("explicit_stage"),
                        authority=authority)
                elif method == "cutover_edit":
                    policy = params.get("policy")
                    if not isinstance(policy, dict):
                        return self._frame(
                            req_id, method,
                            error="missing params.policy (wp9621.policy.v1 "
                                  "object)")
                    result = sc.edit_policy(
                        ledger, cfg, policy,
                        expected_revision=params.get("expected_revision"),
                        resulting_stage=params.get("resulting_stage"),
                        authority=authority)
                elif method == "cutover_disable":
                    result = sc.disable_policy(
                        ledger, cfg,
                        expected_revision=params.get("expected_revision"),
                        authority=authority)
                else:  # cutover_resume
                    result = sc.resume_cutover(
                        ledger, cfg,
                        expected_revision=params.get("expected_revision"),
                        expected_stage_revision=params.get(
                            "expected_stage_revision"),
                        resume_stage=params.get("resume_stage"),
                        authority=authority)
                if not session_id:
                    _cutover_remember_project_ref(root, ledger, result)
            else:  # pragma: no cover - guarded by _CUTOVER_METHODS
                return self._frame(req_id, method, error=f"unknown {method}")
        except sc.CutoverError as exc:
            frame = self._frame(req_id, method, error=str(exc))
            frame["cutover_error"] = _cutover_error_payload(exc)
            return frame
        except (TypeError, ValueError, OSError) as exc:
            frame = self._frame(req_id, method, error=str(exc))
            frame["cutover_error"] = {
                "schema": sc.ERROR_SCHEMA, "code": "request_invalid",
                "message": str(exc), "reasons": [], "details": {},
            }
            return frame
        return self._frame(req_id, method, result=result)

    # ------------------------------------------------------------------ #
    # task worker
    # ------------------------------------------------------------------ #
    def _start_task(self, req_id: Any, method: str, params: dict) -> Optional[dict]:
        """Launch the worker thread; it emits all frames for this request.
        Returns a frame only when the request is refused before launching."""
        task = params.get("task") or params.get("message") or params.get("query")
        if method == "explain":
            task = params.get("symbol") or task or params.get("question")
        if not str(task or "").strip():
            return self._frame(req_id, method, error="missing params.task")
        execution_mode, mode_error = _resolve_loop_override(params)
        if mode_error:
            return self._frame(req_id, method, error=mode_error)
        apply_ = bool(params.get("apply", False))
        refine = params.get("refine")
        plan = params.get("plan")
        if apply_ and self._ensure_lock is not None:
            try:
                self._ensure_lock()
            except SystemExit as exc:
                return self._frame(req_id, method, error=str(exc))
        self._cancel.clear()
        with self._mu:
            client = self._client
            self._steer_q = queue.Queue()
            # WP-9009: a new run clears only the run-scoped `allow_run` grants;
            # `allow_session`/`allow_always` grants survive across turns.
            self._run_allowed = set()
            self._perm_timed_out = {}
            self._perm_timeouts = []
        # A previous cancel sets the shared client's own `_cancel` flag;
        # clear it so a warm server does not abort the next ask before its
        # transport starts (R9-2-13 / R9-3-11).
        if client is not None:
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
        # Per-request `events` lets a client ask for a quiet turn (only the
        # terminal frames); the server-wide `--events off` is the floor.
        if hasattr(self.out, "events"):
            self.out.events = (self._events
                               and _flag(params.get("events"), default=True))
        self._set_active(str(req_id), raw=req_id)
        # WP-9009 (ARCH-21): spawn the worker through the session-context
        # propagator so the bound `SessionContext` (ACP/daemon/GUI) follows the
        # task into its thread; `threading.Thread` alone dropped the contextvars
        # and left `set_mode`/policy/taint scoping a no-op.
        worker = session_ctx.spawn_thread_with_context(
            self._task_worker,
            args=(req_id, method, str(task), apply_, refine, plan, params,
                  execution_mode),
            name="pedacito-rpc")
        self._worker = worker
        return None

    def _task_worker(self, req_id: Any, method: str, task: str,
                     apply_: bool, refine: Any, plan: Any,
                     params: Any = None,
                     execution_mode: str = "") -> None:
        terminal_frames: list[dict] = []
        budget = _RpcRunBudget(
            _RPC_RUN_CONTEXT.get(),
            params if isinstance(params, dict) else {},
            req_id)
        try:
            budget.start()
            if method == "explain":
                reply = self._explain(task)
                result_payload = _attach_rpc_budget(
                    {"reply": reply}, budget.meta())
                terminal_frames.append({"kind": "reply", "id": req_id,
                                        "req_id": str(req_id),
                                        "reply": reply})
                terminal_frames.append(
                    self._frame(req_id, method, result=result_payload))
                return
            before = self.out.results
            res = _call_rpc_run(
                self._run, task, apply=apply_, refine=refine, plan=plan,
                execution_mode=execution_mode)
            cancelled = self._cancel.is_set()
            payload = self._summary(res)
            decision = getattr(res, "_loop_decision", None)
            if decision is None:
                _ctx = _RPC_RUN_CONTEXT.get() or {}
                decision = getattr(_ctx.get("cfg"), "_last_loop_decision",
                                   None)
            if decision is not None:
                payload.update(_loop_fields_from_decision(decision))
            elif execution_mode:
                payload["execution_mode"] = execution_mode
            if execution_mode:
                payload["requested_execution_mode"] = execution_mode
            with self._mu:
                timeouts = list(self._perm_timeouts)
            if timeouts:
                last_timeout = timeouts[-1]
                payload.setdefault("permission_timeout", last_timeout)
                if not payload.get("error"):
                    payload["error"] = str(
                        last_timeout.get("message")
                        or "permission request timed out")
            meta = budget.meta()
            payload = _attach_rpc_budget(payload, meta)
            if meta:
                payload["budget_refused"] = bool(
                    budget.refusal_raised()
                    or _result_budget_refused(res))
                if payload["budget_refused"] and not payload.get("error"):
                    reply = str(getattr(res, "reply", "") or "").strip()
                    detail = ""
                    for segment in reply.split("\n\n"):
                        seg = segment.strip()
                        if seg and _result_budget_refused(
                                type("R", (), {"reply": seg})()):
                            detail = seg.strip("[]").strip()
                            break
                    payload["error"] = detail or "cost budget refused the run"
            if not cancelled and payload["applied"] and self._save_checkpoint:
                self._save_checkpoint(task)
            # the engine's own `result` event already streamed through the
            # tee (tagged, full detail) unless the run ended before it spoke
            # (planned path, early error, cancel) - only duplicate then
            if self.out.results == before:
                frame = {"kind": "result", "id": req_id, "req_id": str(req_id),
                         **payload}
                if cancelled:
                    frame["cancelled"] = True
                terminal_frames.append(frame)
            if cancelled:
                terminal_frames.append(
                    self._frame(req_id, method, error="cancelled",
                                result=payload))
                return
            terminal_frames.append(self._frame(req_id, method, result=payload))
        except (llm.LLMError, llm.CancelledError, llm.BudgetExceeded) as exc:
            frame = self._frame(req_id, method, error=str(exc))
            meta = budget.meta()
            if meta:
                frame["budget"] = _attach_rpc_budget({}, meta).get("budget")
                frame["receipt_path"] = meta.get("receipt_path", "")
                frame["receipt"] = meta.get("receipt_path", "")
                frame["budget_mode"] = meta.get("budget_mode", "uncapped")
            terminal_frames.append(frame)
        except OSError as exc:
            terminal_frames.append(self._frame(req_id, method, error=str(exc)))
        except Exception as exc:  # a crashed worker must not kill the session
            terminal_frames.append(
                self._frame(req_id, method, error=f"internal error: {exc!r}"))
        finally:
            budget.close()
            self._set_active(None, expected=str(req_id))
            with self._mu:
                for slot in self._perm.values():
                    if not slot["decision"]:
                        slot["decision"] = "deny"
                        slot["event"].set()
            for frame in terminal_frames:
                self.out.emit(frame)

    @staticmethod
    def _summary(res: Any) -> dict:
        stats = getattr(res, "stats", None) or {}
        applied_flag = bool(getattr(res, "applied", False))
        settled = bool(getattr(res, "settled", False))
        results = getattr(res, "results", None) or []
        # `edits.Result` spells the fields `file`/`ok`; test doubles and
        # other result shapes use `path`/`applied`. Accept both so a real
        # apply reports its changed files instead of an empty list.
        result_changed = {
            str(getattr(r, "file", "") or getattr(r, "path", ""))
            for r in results
            if getattr(r, "ok", getattr(r, "applied", False))
            and (getattr(r, "file", "") or getattr(r, "path", ""))
        }
        res_changed = {
            str(f) for f in (getattr(res, "changed", None) or [])
            if str(f).strip()
        }
        # WP-8103 splits TaskResult.applied (edit blocks) from settled
        # (gather-phase writes / tool edits / external effects). The RPC/SDK
        # consumer only has `applied` and `changed`: surface every path that
        # actually landed and report applied=True when work settled so a
        # gather-phase write is not invisible on the wire.
        if applied_flag or settled or res_changed:
            changed = sorted(result_changed | res_changed)
        else:
            changed = []
        applied = bool(applied_flag or settled or changed)
        # Gate findings the run ended on: the edits landed, so `applied` is
        # honestly true, but "applied" alone let one RPC `ask` answer a
        # feature whose module graph could not link. A caller that only reads
        # `applied` cannot tell delivered from broken; these lines can.
        blocks = []
        for f in (getattr(res, "findings", None) or []):
            if getattr(f, "severity", "error") != "error":
                continue
            kind = str(getattr(f, "kind", "finding") or "finding")
            text = str(getattr(f, "message", f) or "").strip()
            where = str(getattr(f, "file", "") or "")
            blocks.append(f"{kind}: {where}: {text}"[:400] if where
                          else f"{kind}: {text}"[:400])
        # R8 provenance (BUG-215): the clause map, its legend, and the edit
        # clauses no patch evidenced used to reach only the review page and
        # the JSONL result frame. Carry them in the RPC summary too, so a
        # machine client can show which requirement each edit serves and
        # which requirements went unaccepted -- not just bare changed files.
        from . import fileio
        clauses = getattr(res, "clauses", None) or {}
        edits = []
        for r in results:
            f = str(getattr(r, "file", "") or getattr(r, "path", ""))
            if not f:
                continue
            edits.append({
                "file": f,
                "ok": bool(getattr(r, "ok", getattr(r, "applied", False))),
                "clauses": list(clauses.get(fileio.normalise_rel(f), ())),
            })
        return {
            "reply": getattr(res, "reply", None),
            "applied": applied,
            "changed": changed,
            "edits": edits,
            "clause_texts": getattr(res, "clause_texts", None) or {},
            "unaccepted": list(getattr(res, "unaccepted", None) or []),
            "blockers": sorted(set(blocks))[:20],
            "ok": bool(getattr(res, "ok", True)),
            "steps": getattr(res, "steps", None),
            "tests_ok": getattr(res, "tests_ok", None),
            "cost": {k: stats.get(k) for k in
                     ("calls", "prompt_tokens", "completion_tokens",
                      "cached_tokens", "cost", "seconds") if k in stats},
            "session": stats.get("session"),
        }

    # ------------------------------------------------------------------ #
    # permission broker (called from the worker thread via the tee)
    # ------------------------------------------------------------------ #
    def _record_local_service_ports(self, ports) -> None:
        with self._mu:
            for port in (ports or ()):
                if (isinstance(port, int) and not isinstance(port, bool)
                        and 1 <= port <= 65535):
                    self._local_service_ports.add(port)

    @staticmethod
    def _taint_quarantined(capability: str, detail: str = "") -> bool:
        try:
            from . import taint
            quarantined, _ = taint.quarantine_gate(capability, detail or "")
            return bool(quarantined)
        except Exception:
            return False

    @staticmethod
    def _is_external_write_blocked(key: str, target_path: str = "",
                                   flagged: bool = False) -> bool:
        if flagged:
            return True
        for cand in (key, target_path):
            text = str(cand or "").strip()
            if not text:
                continue
            try:
                if security.is_external_always_allow_blocked(Path(text))[0]:
                    return True
            except (OSError, ValueError):
                return True
        return False

    def _permission_request(self, info: dict) -> tuple[bool, str]:
        """The `security.install_permission_hook` broker: publish one
        ``permission_request`` event, park, and answer the gated call.

        Mirrors `gui/core.py`'s `STATE.request_permission` check order: the
        run/session allow cache first, then the live ask. The worker thread
        parks; the stdin thread stays free to deliver ``permission_reply`` or
        ``cancel``. Timeout / cancel / closed stream all deny in the safe
        direction - "no answer is no".
        """
        category = str(info.get("category") or "")
        key = str(info.get("key") or info.get("detail") or "")
        setting_key = str(info.get("setting_key") or "")
        project_root = str(info.get("project_root") or "")
        diff_preview = str(info.get("diff_preview") or "")[:4000]
        target_path = str(info.get("target_path") or "")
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
        strict_ext = category in (getattr(security, "CAT_EXTERNAL_MOVE",
                                          "external_move"),
                                  getattr(security, "CAT_EXTERNAL_DELETE",
                                          "external_delete"))
        ext_fields: dict = {}
        if strict_ext:
            targets = info.get("targets")
            targets = [dict(t) for t in targets
                       if isinstance(t, dict)] \
                if isinstance(targets, (list, tuple)) else []
            canonical = info.get("canonical_paths")
            canonical = [str(p) for p in canonical
                         if str(p or "").strip()] \
                if isinstance(canonical, (list, tuple)) else []
            hits = info.get("denylist_hits")
            hits = [str(h) for h in hits if str(h or "").strip()] \
                if isinstance(hits, (list, tuple)) else []
            try:
                item_count = int(info.get("item_count") or len(targets))
            except (TypeError, ValueError):
                item_count = len(targets)
            try:
                total_size = int(info.get("total_size") or 0)
            except (TypeError, ValueError):
                total_size = 0
            ext_fields = {
                "two_step": True,
                "one_shot": True,
                "targets": targets,
                "item_count": max(0, item_count),
                "total_size": max(0, total_size),
                "canonical_paths": canonical,
                "operation": str(info.get("operation") or (
                    "move" if "move" in category else "delete")),
                "permanent_delete": bool(info.get("permanent_delete")),
                "undo_available": bool(info.get("undo_available", True)),
                "warning": str(info.get("warning") or ""),
                "review_label": str(info.get("review_label") or ""),
                "hard_denied": bool(info.get("hard_denied")),
                "protected_host": bool(info.get("protected_host")),
                "zero_override": bool(info.get("zero_override")),
                "denylist_hits": hits,
                "override_allowed": bool(info.get("override_allowed", True)),
            }
            # One-shot approval is mandatory: no Always Allow / session tier.
            always_allow_blocked = True
            if not always_allow_block_reason:
                always_allow_block_reason = (
                    "One-shot approval is mandatory; external move/delete "
                    "cannot be remembered or allowed always.")
            ext_fields["always_allow_blocked"] = True
            ext_fields["always_allow_block_reason"] = always_allow_block_reason
        with self._mu:
            cached_timeout = self._perm_timed_out.get(key)
        if cached_timeout is not None:
            deadline_cached = float(cached_timeout.get("deadline") or 0.0)
            self.out.emit({
                "kind": "permission_decision",
                "id": self._id_for(None),
                "req_id": self._tag_for(None),
                "request_id": str(
                    cached_timeout.get("request_id") or ""),
                "category": category, "key": key,
                "decision": "deny", "reason": "timeout",
                "timed_out": True, "reused": True,
                "deadline": deadline_cached,
                "expires_at": deadline_cached,
                "timeout_seconds": self._perm_timeout,
            })
            return False, str(
                cached_timeout.get("message") or security.DENIED_MESSAGE)
        with self._mu:
            granted = self._allowed | self._run_allowed
            if strict_ext:
                # Strictly one-shot: cached run/session grants are never
                # consulted for external move/delete.
                pass
            elif category == security.CAT_EXTERNAL_WRITE:
                check_target = target_path or key
                if not self._taint_quarantined("external_write", check_target):
                    if (not always_allow_blocked
                            and ((category, key) in granted
                                 or _external_write_covered(
                                     granted, check_target))):
                        return True, ""
            elif category == security.CAT_LOCAL_SERVICE:
                if (category, key) in granted:
                    if not self._taint_quarantined("local_service", key):
                        self._record_local_service_ports(service_ports)
                        return True, ""
            else:
                if (category, key) in granted:
                    # A cached mutating grant (shell/test/mcp/web/install/…) is
                    # refused while the turn is taint-quarantined: a prior allow
                    # must never silently auto-approve a later quarantined
                    # action through the session allow cache (SEC-03 / WP-9001a).
                    capability = security._CATEGORY_CAPABILITY.get(category)
                    if capability is None or not self._taint_quarantined(
                            capability, key):
                        return True, ""
                if category == security.CAT_EXTERNAL_READ and _external_read_covered(
                        granted, key):
                    return True, ""
            self._perm_seq += 1
            rid = f"perm-{self._perm_seq}"
            ev = threading.Event()
            self._perm[rid] = {"event": ev, "decision": "", "info": info}
        req_id = self._tag_for(None)
        wall_deadline = time.time() + max(0.0, float(self._perm_timeout))
        self.out.emit({
            "kind": "permission_request",
            "id": self._id_for(None),
            "req_id": req_id, "request_id": rid,
            "turn_id": _turn_id(req_id), "category": category, "key": key,
            "action_summary": str(info.get("action_summary") or ""),
            "detail": str(info.get("detail") or ""),
            "risk_level": str(info.get("risk_level") or "medium"),
            "reason": str(info.get("reason") or ""),
            "setting_key": setting_key,
            "diff_preview": diff_preview,
            "target_path": target_path,
            "always_allow_blocked": always_allow_blocked,
            "always_allow_block_reason": always_allow_block_reason,
            "service_ports": list(service_ports),
            "service_cli": service_cli,
            "decision_vocabulary": list(_DECISIONS),
            "timeout_seconds": self._perm_timeout,
            "deadline": wall_deadline,
            "expires_at": wall_deadline,
            **ext_fields,
        })
        deadline = time.monotonic() + self._perm_timeout
        timed_out = False
        # 0.5s beats keep the wait interruptible by cancel, same rhythm as
        # the GUI's broker.
        while not ev.wait(0.5):
            if self._cancel.is_set():
                break
            if time.monotonic() > deadline:
                timed_out = True
                break
        with self._mu:
            slot = self._perm.pop(rid, None)
        decision = (slot or {}).get("decision") or ""
        if not decision and not self._cancel.is_set():
            timed_out = True
        timeout_message = (
            "[PERMISSION TIMEOUT: no decision for "
            f"`{info.get('action_summary') or info.get('detail') or category}` "
            f"(request {rid}) timed out before the deadline ({wall_deadline:.3f}, "
            f"{self._perm_timeout:.0f}s). The action was NOT allowed. Approve "
            "pending permissions before their deadline; do not retry this "
            "action.]") if timed_out else ""
        if timed_out:
            record = {
                "request_id": rid, "category": category, "key": key,
                "decision": "deny", "reason": "timeout",
                "deadline": wall_deadline, "expires_at": wall_deadline,
                "timeout_seconds": float(self._perm_timeout),
                "action_summary": str(info.get("action_summary") or ""),
                "message": timeout_message,
            }
            with self._mu:
                self._perm_timed_out[key] = record
                self._perm_timeouts.append(record)
            self.out.emit({
                "kind": "permission_decision",
                "id": self._id_for(None),
                "req_id": req_id,
                "request_id": rid, "category": category, "key": key,
                "decision": "deny", "reason": "timeout",
                "timed_out": True,
                "deadline": wall_deadline, "expires_at": wall_deadline,
                "timeout_seconds": float(self._perm_timeout),
                "action_summary": str(info.get("action_summary") or ""),
            })
        elif decision:
            self.out.emit({
                "kind": "permission_decision",
                "id": self._id_for(None),
                "req_id": req_id,
                "request_id": rid, "category": category, "key": key,
                "decision": decision, "reason": "user",
                "action_summary": str(info.get("action_summary") or ""),
                "detail": str(info.get("detail") or ""),
                "diff_preview": diff_preview,
                "target_path": target_path,
                "always_allow_blocked": always_allow_blocked,
                "always_allow_block_reason": always_allow_block_reason,
                "service_ports": list(service_ports),
                "service_cli": service_cli,
                "deadline": wall_deadline, "expires_at": wall_deadline,
                "timeout_seconds": float(self._perm_timeout),
            })
        if strict_ext and decision and decision not in (
                "allow_once", "allow", "once", "deny"):
            return False, (
                f"ERROR: external {ext_fields.get('operation') or category} "
                "requires one-shot approval; session/project/always grants "
                "are not permitted.")
        if decision in ("allow_once", "allow", "once"):
            if category == security.CAT_LOCAL_SERVICE:
                self._record_local_service_ports(service_ports)
            return True, ""
        if decision in ("allow_run", "allow_session",
                        "allow_always", "always_allow"):
            if strict_ext:
                return False, (
                    "ERROR: external move/delete requires one-shot approval; "
                    "session/project/always grants are not permitted.")
            # `allow_run` grants are run-scoped and cleared between runs;
            # `allow_session`/`allow_always` persist for the session.
            run_scope = decision == "allow_run"
            if category == security.CAT_EXTERNAL_WRITE:
                blocked = self._is_external_write_blocked(
                    key, target_path, always_allow_blocked)
                if not blocked:
                    with self._mu:
                        (self._run_allowed if run_scope
                         else self._allowed).add((category, key))
                    if decision in ("allow_always", "always_allow"):
                        try:
                            security.save_trusted_external_write_root(
                                project_root, Path(key))
                        except (OSError, ValueError):
                            pass
                return True, ""
            if category == security.CAT_LOCAL_SERVICE:
                with self._mu:
                    (self._run_allowed if run_scope
                     else self._allowed).add((category, key))
                self._record_local_service_ports(service_ports)
                return True, ""
            with self._mu:
                (self._run_allowed if run_scope
                 else self._allowed).add((category, key))
            if decision not in ("allow_run", "allow_session") \
                    and self._always_apply is not None:
                try:
                    self._always_apply(category, key, setting_key)
                except Exception:
                    pass  # in-memory grant already recorded still stands
            if category == security.CAT_EXTERNAL_READ \
                    and decision not in ("allow_run", "allow_session"):
                # Persist the resolved external directory root as an
                # Always-Allow for this project (overly broad roots are
                # refused by save_trusted_external_root).
                try:
                    security.save_trusted_external_root(project_root, Path(key))
                except (OSError, ValueError):
                    pass
            return True, ""
        return False, security.DENIED_MESSAGE

    def was_allowed(self, category: str, key: str) -> bool:
        """True when this (category, key) is in the session/run allow cache."""
        with self._mu:
            return (category, key) in self._allowed \
                or (category, key) in self._run_allowed

    def set_client(self, client) -> None:
        """The live LLMClient, so `cancel` can interrupt a streamed call (and
        a profile switch can re-point it)."""
        with self._mu:
            self._client = client

    def steer_queue(self) -> "queue.Queue[str]":
        """The queue the active task drains at step boundaries; the wiring
        assigns it to `cfg._steer` when a task starts (`steer` puts into it)."""
        with self._mu:
            return self._steer_q

    # ------------------------------------------------------------------ #
    # main loop
    # ------------------------------------------------------------------ #
    def serve(self) -> int:
        """Read stdin until EOF / a broken pipe. Returns the process exit code."""
        self._ready.clear()
        prev_hook = security.permission_handler()
        my_hook = self._permission_request
        security.install_permission_hook(my_hook)
        security.set_active_grant_providers(
            external_write_roots=self.active_external_write_roots,
            local_service_ports=self.active_local_service_ports,
        )
        self._set_active(None)
        self._ready.set()
        try:
            while True:
                try:
                    line = _bounded_readline(self._in)
                except (EOFError, KeyboardInterrupt, ValueError):
                    break
                if line == "":
                    break  # stdin closed
                if len(line) > MAX_LINE:
                    self.out.emit(self._frame(None, None,
                                              error=f"request line exceeds "
                                                    f"{MAX_LINE} characters"))
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError as exc:
                    self.out.emit(self._frame(None, None,
                                              error=f"invalid JSON: {exc}"))
                    continue
                if not isinstance(msg, dict):
                    self.out.emit(self._frame(None, None,
                                              error="request must be a JSON object"))
                    continue
                try:
                    frame = self.dispatch(msg)
                except Exception as exc:  # dispatcher bug != dead session
                    frame = self._frame(msg.get("id"),
                                        str(msg.get("method")
                                            or msg.get("op") or ""),
                                        error=f"internal error: {exc!r}")
                if frame is not None:
                    self.out.emit(frame)
        finally:
            # EOF: stdin is gone, but the active task's reply still belongs on
            # stdout. Let the worker run out (any permission it parks on is
            # denied -- nobody is left to answer it) and flush its frames
            # before closing the stream. A task that outstays EOF_JOIN_GRACE
            # is cancelled so the process can still exit.
            deadline = time.monotonic() + EOF_JOIN_GRACE
            forced = False
            worker = self._worker
            while worker is not None and worker.is_alive():
                with self._mu:
                    for slot in self._perm.values():
                        if not slot["decision"]:
                            slot["decision"] = "deny"
                            slot["event"].set()
                if time.monotonic() > deadline:
                    if forced:
                        break                 # wedged worker: let the process go
                    self._cancel.set()        # grace spent: wind the task down
                    with self._mu:
                        client = self._client
                    if client is not None:
                        try:
                            client.cancel()
                        except Exception:
                            pass
                    forced = True
                    deadline = time.monotonic() + EOF_CANCEL_GRACE
                worker.join(timeout=0.5)
            self._cancel.set()
            with self._mu:
                for slot in self._perm.values():
                    if not slot["decision"]:
                        slot["decision"] = "deny"
                        slot["event"].set()
            if security.permission_handler() == my_hook:
                security.install_permission_hook(prev_hook)
            self.out.close()
        return 0


__all__ = ["RpcOut", "RpcServer", "MAX_LINE", "PERMISSION_TIMEOUT",
           "EOF_JOIN_GRACE", "EOF_CANCEL_GRACE", "describe"]
