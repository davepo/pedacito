# ruff: noqa: F405, F821
"""Cmd Run CLI implementation."""

from __future__ import annotations

import contextlib

from . import common as _common  # noqa: F401
from .common import *  # noqa: F401, F403
globals().update({key: value for key, value in vars(_common).items()
                  if not (key.startswith("__") and key.endswith("__"))})


# ---------------------------------------------------------------------------
# WP-9208: per-run durable billing ledger, strict-budget guard, receipt export
# ---------------------------------------------------------------------------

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


def _localized(key: str, fallback: str, **kwargs) -> str:
    """`i18n.t(key)` with an English fallback when a catalog lacks the key."""
    try:
        text = i18n.t(key, **kwargs)
    except Exception:
        text = key
    if text == key:
        try:
            return fallback.format(**kwargs) if kwargs else fallback
        except (KeyError, ValueError):
            return fallback
    return text


def _select_loop_decision(cfg, task: str = "", override=None):
    """Resolve the canonical LoopDecision without side effects (or None)."""
    try:
        from ..config import select_execution_loop
        return select_execution_loop(cfg, task=task, override=override)
    except Exception:
        return None


def _loop_summary_line(decision) -> str:
    """One concise human line: selected loop plus why it was chosen."""
    if decision is None:
        return ""
    mode = str(getattr(decision, "mode", "")
               or getattr(decision, "selected_loop", "") or "").strip()
    if not mode:
        return ""
    if bool(getattr(decision, "override_applied", False)):
        reason = _localized("cli.loop.manual_override", "manual override")
    else:
        rationale = " ".join(str(getattr(decision, "rationale", "") or "").split())
        reason = f"auto \u2014 {rationale}" if rationale else "auto"
    return _localized("cli.loop.selected", "Loop: {loop} ({reason})",
                      loop=mode, reason=reason)


def _loop_decision_dict(decision) -> dict:
    if decision is None:
        return {}
    mode = str(getattr(decision, "mode", "")
               or getattr(decision, "selected_loop", "") or "").strip()
    return {
        "mode": mode,
        "selected_loop": mode,
        "rationale": str(getattr(decision, "rationale", "") or ""),
        "signals": dict(getattr(decision, "signals", None) or {}),
        "override_applied": bool(getattr(decision, "override_applied", False)),
        "fallback_from": str(getattr(decision, "fallback_from", "") or ""),
    }


def _attach_loop_json_fields(payload: dict, decision) -> dict:
    """Add the canonical loop decision fields to a `--json` payload."""
    if not isinstance(payload, dict) or decision is None:
        return payload
    info = _loop_decision_dict(decision)
    if not info.get("selected_loop"):
        return payload
    payload["selected_loop"] = info["selected_loop"]
    payload["loop_selected"] = info["selected_loop"]
    payload["loop_rationale"] = info["rationale"]
    payload["execution_decision"] = info
    return payload


def _should_expose_loop_fields(args, decision) -> bool:
    """Keep the legacy default-ask JSON key set stable while exposing loop
    selection whenever the loop is explicit or differs from the legacy
    two_phase fallback."""
    if (getattr(args, "loop", None) is not None
            or getattr(args, "execution_mode", None) is not None):
        return True
    if decision is None:
        return False
    mode = str(getattr(decision, "mode", "") or "")
    return bool(mode and (mode != "two_phase"
                          or bool(getattr(decision, "override_applied", False))))


def _dry_run_apply_hint() -> str:
    return _localized(
        "cli.dry_run.hint",
        "Dry run \u2014 no files were modified. Re-run with --apply to write "
        "these changes.",
    )


def _dry_run_apply_hint_needed(args, cfg, tr) -> bool:
    """True when a dry-run `ask` proposed at least one editable change."""
    if getattr(args, "apply", False) or _wants_review(args, cfg):
        return False
    if tr is None:
        return False
    return any(getattr(r, "ok", False)
               for r in (getattr(tr, "results", None) or []))


def _receipt_file_valid(path) -> bool:
    """True only for an existing, parseable receipt with the core fields."""
    try:
        p = Path(path)
        if not p.is_file():
            return False
        data = json.loads(p.read_text(encoding="utf-8"))
        return (
            isinstance(data, dict)
            and isinstance(data.get("totals"), dict)
            and bool(str(data.get("root_task_id") or ""))
        )
    except (OSError, ValueError, TypeError):
        return False


class _BudgetScope:
    """A per-run billing ledger + receipt path bound to ``cfg``."""

    def __init__(self, args, cfg, root, label: str = "run"):
        from .. import billing
        self.billing = billing
        self.args = args
        self.cfg = cfg
        self.label = str(label or "run")
        self.root = Path(root).expanduser() if root is not None else Path.cwd()
        self.ledger = None
        self.receipt_path: Path | None = None
        self.receipt_explicit = False
        self.root_task_id = ""
        self.preflight_error = ""
        self._ctx = None
        self._bound = False
        self._closed = False
        self._exported = None
        self._export_error = ""
        self._export_failed = False
        self._receipt_valid = False

    def _daily_cap(self) -> float:
        from .. import billing
        return billing.configured_daily_limit_usd(self.cfg)

    @property
    def active(self) -> bool:
        try:
            cap = float(getattr(self.cfg, "max_cost", 0.0) or 0.0)
        except (TypeError, ValueError):
            cap = 0.0
        return bool(
            getattr(self.cfg, "strict_cost_budget", False)
            or cap > 0.0
            or self._daily_cap() > 0.0
            or getattr(self.args, "receipt", None)
        )

    @property
    def mode(self) -> str:
        from .. import billing
        if bool(getattr(self.cfg, "strict_cost_budget", False)
                or self._daily_cap() > 0.0):
            return billing.BUDGET_MODE_STRICT
        try:
            cap = float(getattr(self.cfg, "max_cost", 0.0) or 0.0)
        except (TypeError, ValueError):
            cap = 0.0
        if cap > 0.0:
            return billing.BUDGET_MODE_ADVISORY
        return "uncapped"

    @property
    def label_text(self) -> str:
        try:
            cap = float(getattr(self.cfg, "max_cost", 0.0) or 0.0)
        except (TypeError, ValueError):
            cap = 0.0
        cap_text = f"{cap:g}"
        if self.mode == "strict":
            return i18n.t("cli.budget.label.strict", cap=cap_text)
        if self.mode == "advisory":
            return i18n.t("cli.budget.label.advisory", cap=cap_text)
        return i18n.t("cli.budget.label.uncapped")

    def _preflight_strict_unknown_pricing(self) -> str:
        """Strict mode without a numeric cap still refuses unknown pricing."""
        from .. import billing
        if not bool(getattr(self.cfg, "strict_cost_budget", False)
                    or self._daily_cap() > 0.0):
            return ""
        try:
            cap = float(getattr(self.cfg, "max_cost", 0.0) or 0.0)
        except (TypeError, ValueError):
            cap = 0.0
        if cap > 0.0:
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

    def enter(self):
        from .. import billing
        self.ledger = billing.current_ledger(self.cfg)
        existed = self.ledger is not None
        if self.ledger is None:
            daily_cap = billing.configured_daily_limit_usd(self.cfg)
            strict = bool(
                getattr(self.cfg, "strict_cost_budget", False)
                or daily_cap > 0.0)
            try:
                max_cost = float(getattr(self.cfg, "max_cost", 0.0) or 0.0)
            except (TypeError, ValueError):
                max_cost = 0.0
            try:
                env_root = str(
                    os.environ.get("PEDACITO_USAGE_ROOT_TASK_ID", "") or "").strip()
                self.ledger = billing.create_task_ledger(
                    env_root or None,
                    strict=strict,
                    max_cost_usd=max_cost,
                    daily_limit_usd=daily_cap,
                    workspace_root=self.root,
                )
            except OSError:
                if strict:
                    raise
                self.ledger = None
        if self.ledger is not None:
            # R14-F4: reopen/refresh authoritative persisted spend and caps
            # before a retry can dispatch (PEDACITO_USAGE_ROOT_TASK_ID or a
            # reused root ledger keeps the same task boundary).
            try:
                self.ledger.refresh()
            except Exception:
                pass
        if self.ledger is not None and not existed:
            self._ctx = billing.use_ledger(self.ledger, self.cfg)
            self._ctx.__enter__()
            self._bound = True
        try:
            setattr(self.cfg, "_pedacito_budget_scope", self)
        except Exception:
            pass
        self.root_task_id = str(
            getattr(self.ledger, "root_task_id", "") or "")
        if self.ledger is not None:
            try:
                from .. import session_ctx as _sctx
                _sctx.bind_usage_ledger(
                    self.cfg, self.ledger,
                    root_task_id=str(os.environ.get(
                        "PEDACITO_USAGE_ROOT_TASK_ID", "") or self.root_task_id),
                    session_id=str(os.environ.get(
                        "PEDACITO_USAGE_SESSION_ID", "")
                        or getattr(self.cfg, "_session_id", "") or ""),
                    parent_task_id=str(getattr(self.cfg, "_parent_task_id", "") or ""),
                    campaign_id=str(os.environ.get(
                        "PEDACITO_USAGE_CAMPAIGN_ID", "")
                        or getattr(self.cfg, "_campaign_id", "") or ""),
                    actor=str(os.environ.get(
                        "PEDACITO_USAGE_ACTOR", "") or self.label or "run"),
                    role=str(os.environ.get(
                        "PEDACITO_USAGE_ROLE", "") or "coordinator"),
                    scheduled_task_id=str(os.environ.get(
                        "PEDACITO_USAGE_SCHEDULED_TASK_ID", "")
                        or getattr(self.cfg, "_scheduled_task_id", "") or ""),
                    retry_of=str(getattr(self.cfg, "_retry_of", "") or ""),
                    attempt_index=int(getattr(self.cfg, "_attempt_id", 1) or 1),
                    model_version=str(getattr(self.cfg, "model_version", "") or ""),
                )
            except Exception:
                pass
        explicit = getattr(self.args, "receipt", None)
        if explicit:
            rp = Path(str(explicit)).expanduser()
            if not rp.is_absolute():
                rp = (Path.cwd() / rp).resolve()
            self.receipt_path = rp
            self.receipt_explicit = True
        elif self.root_task_id:
            from .. import instance_paths
            self.receipt_path = (
                instance_paths.project_state_dir(self.root) / "receipts"
                / f"{self.root_task_id}.json")
        self.preflight_error = self._preflight_strict_unknown_pricing()
        return self

    @property
    def explicit_export_failed(self) -> bool:
        return bool(self.receipt_explicit and self._export_failed)

    def export(self) -> dict:
        """Build the receipt, then write it when a path is bound.

        The in-memory receipt is retained even when the atomic write fails so
        billing evidence (totals) still reaches JSON output and stderr.
        """
        if self.ledger is None:
            if self.receipt_explicit:
                self._export_failed = True
                self._export_error = (
                    self._export_error or "billing ledger unavailable")
                self._receipt_valid = False
            return {}
        try:
            receipt = self.billing.export_receipt(self.ledger) or {}
        except Exception as exc:
            self._export_failed = bool(self.receipt_explicit)
            self._export_error = str(exc)
            self._receipt_valid = False
            if isinstance(self._exported, dict):
                return self._exported
            return {}
        self._exported = receipt
        if self.receipt_path is None:
            self._export_failed = False
            self._export_error = ""
            self._receipt_valid = False
            return receipt
        try:
            self.billing.export_receipt(
                self.ledger, output_path=self.receipt_path)
        except Exception as exc:
            self._export_failed = True
            self._export_error = str(exc)
            self._receipt_valid = False
            return receipt
        if not _receipt_file_valid(self.receipt_path):
            self._export_failed = True
            self._export_error = (
                "receipt file is missing or invalid: "
                f"{self.receipt_path}")
            self._receipt_valid = False
            return receipt
        self._export_failed = False
        self._export_error = ""
        self._receipt_valid = True
        return receipt

    def meta(self) -> dict:
        try:
            receipt = self.export()
        except Exception as exc:
            receipt = {}
            self._export_failed = bool(self.receipt_explicit)
            self._export_error = str(exc)
        if not receipt and isinstance(self._exported, dict):
            receipt = self._exported
        try:
            snapshot = self.ledger.snapshot() if self.ledger is not None else {}
        except Exception:
            snapshot = {}
        out = {
            "receipt": receipt,
            "totals": receipt.get("totals") or {},
            "snapshot": snapshot,
            "budget_mode": self.mode,
            "receipt_path": (str(self.receipt_path)
                             if (self.receipt_path and self._receipt_valid)
                             else ""),
            "root_task_id": self.root_task_id,
        }
        if self._export_error:
            out["receipt_export_error"] = self._export_error
            out["receipt_export_failed"] = bool(self._export_failed)
        return out

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.ledger is not None or self.receipt_explicit:
            try:
                self.export()
            except Exception as exc:
                self._export_failed = bool(self.receipt_explicit)
                self._export_error = str(exc)
        if self._bound and self._ctx is not None:
            try:
                self._ctx.__exit__(None, None, None)
            except Exception:
                pass
            self._bound = False
        try:
            if getattr(self.cfg, "_pedacito_budget_scope", None) is self:
                delattr(self.cfg, "_pedacito_budget_scope")
        except Exception:
            pass
        if not self.active:
            return
        receipt = self._exported if isinstance(self._exported, dict) else {}
        receipt_ok = bool(
            self._receipt_valid
            and self.receipt_path is not None
            and not self._export_failed
            and _receipt_file_valid(self.receipt_path)
        )
        if self.receipt_explicit and not receipt_ok and not self._export_error:
            self._export_failed = True
            self._export_error = (
                "receipt file was not written or is invalid: "
                f"{self.receipt_path}")
        try:
            print(self.label_text, file=sys.stderr)
            if receipt:
                totals = receipt.get("totals") or {}
                print(i18n.t(
                    "cli.budget.totals",
                    metered_api=float(totals.get("metered_api_usd") or 0.0),
                    flat_calls=int(totals.get("flat_rate_quota_calls") or 0),
                    flat_tokens=int(totals.get("flat_rate_quota_tokens") or 0),
                    local_calls=int(totals.get("local_gpu_calls") or 0),
                    local_seconds=float(totals.get("local_gpu_seconds") or 0.0),
                    electricity=float(totals.get("electricity_usd_est") or 0.0),
                ), file=sys.stderr)
            if receipt:
                try:
                    from .. import usage_reporting as _ur
                    if self.ledger is not None:
                        rep = _ur.project_usage(
                            self.ledger, _ur.UsageQuery(scope="project"))
                        cost = (rep.get("summary") or {}).get("known_cost") or {}
                        micro = cost.get("amount_micro_usd")
                        cov = rep.get("coverage") or {}
                        from decimal import Decimal as _D
                        settled = int(cost.get("settled_attempts") or 0)
                        missing_n = int(cov.get("missing") or 0)
                        partial_n = int(cov.get("partial") or 0)
                        incomplete = missing_n > 0 or partial_n > 0
                        source = str(cost.get("source")
                                     or cost.get("amount_source") or "")
                        source_label = {
                            "calculated_from_reported_usage": "calculated",
                            "provider_reported": "reported",
                            "provider_corrected": "provider-corrected",
                            "invoice_matched": "invoice-matched",
                            "pending": "pending",
                            "usage_estimated": "at least (estimated)",
                        }.get(source, "unknown")
                        if micro is None or (not settled
                                             and not (cost.get("amount_usd"))):
                            cost_txt = "unknown [unknown]"
                        elif incomplete:
                            cost_txt = (
                                f"${_D(int(micro))/_D(1_000_000):.6f}"
                                f" [{source_label}] [at least]")
                        else:
                            cost_txt = (
                                f"${_D(int(micro))/_D(1_000_000):.6f}"
                                f" [{source_label}]")
                        label = ("unknown" if missing_n
                                 else ("partial" if partial_n else "confirmed"))
                        print(
                            "Usage evidence: known cost " + cost_txt
                            + f", dispatched={int(cov.get('dispatched_attempts') or 0)}"
                            + f", complete={int(cov.get('complete') or 0)}"
                            + f", partial={partial_n}"
                            + f", missing={missing_n}"
                            + f", coverage={label}",
                            file=sys.stderr)
                except Exception:
                    pass
            if receipt_ok and not self._export_failed:
                print(i18n.t("cli.budget.receipt",
                             path=str(self.receipt_path)), file=sys.stderr)
            if self._export_error:
                print(i18n.t(
                    "cli.budget.receipt_export_failed",
                    path=str(self.receipt_path), error=self._export_error),
                    file=sys.stderr)
        except Exception:
            pass


def _ledger_refused_attempts(scope) -> int:
    if not isinstance(scope, _BudgetScope) or scope.ledger is None:
        return 0
    try:
        receipt = scope.billing.export_receipt(scope.ledger)
        return int((receipt.get("totals") or {}).get("refused_attempts") or 0)
    except Exception:
        return 0


def _is_budget_refusal_text(text) -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _BUDGET_REFUSAL_MARKERS)


def _is_budget_refusal_result(result, *, refused_delta: bool = False) -> bool:
    if refused_delta:
        return True
    if result is None:
        return False
    for attr in ("reply", "error", "budget_reason"):
        if _is_budget_refusal_text(getattr(result, attr, "") or ""):
            return True
    return False


def _budget_refusal_detail(result=None, scope=None) -> str:
    if result is not None:
        reply = str(getattr(result, "reply", "") or "").strip()
        if reply:
            for segment in reply.split("\n\n"):
                seg = segment.strip()
                if seg and _is_budget_refusal_text(seg):
                    return seg.strip("[]").strip()
            return reply[:800]
        for attr in ("error", "budget_reason"):
            text = str(getattr(result, attr, "") or "").strip()
            if text:
                return text[:800]
    if isinstance(scope, _BudgetScope) and scope.preflight_error:
        return scope.preflight_error
    if isinstance(scope, _BudgetScope) and scope.ledger is not None:
        try:
            receipt = scope.billing.export_receipt(scope.ledger) or {}
            refused = [e for e in (receipt.get("entries") or [])
                       if isinstance(e, dict) and e.get("status") == "refused"]
            if refused:
                last = refused[-1]
                msg = str(last.get("message") or "").strip()
                if msg:
                    return msg[:800]
                if str(last.get("reason") or "") == "max_reservation_exceeded":
                    bound = float(
                        receipt.get("max_reservation_usd")
                        or scope.billing.MAX_LIABILITY_RESERVATION_USD)
                    return (
                        "Strict cost cap: maximum liability reservation "
                        f"exceeds per-call bound ${bound:.4f} (hard per-call "
                        "safety ceiling; --max-cost does not raise it).")
        except Exception:
            pass
    return "cost budget refused the run"


def _budget_refusal_banner(cfg, detail: str) -> str:
    strict = bool(getattr(cfg, "strict_cost_budget", False))
    key = ("cli.budget.refusal.strict" if strict
           else "cli.budget.refusal.advisory")
    return i18n.t(key, message=str(detail or ""))


def _attach_budget_json_fields(payload: dict, scope, cfg=None,
                               args=None) -> dict:
    if not isinstance(scope, _BudgetScope) or not isinstance(payload, dict):
        return payload
    if not scope.active:
        return payload
    meta = scope.meta()
    totals = meta.get("totals") or {}
    snapshot = meta.get("snapshot") or {}
    totals_out = {
        "metered_api_usd": float(totals.get("metered_api_usd") or 0.0),
        "flat_rate_quota_calls": int(totals.get("flat_rate_quota_calls") or 0),
        "flat_rate_quota_tokens": int(totals.get("flat_rate_quota_tokens") or 0),
        "local_gpu_calls": int(totals.get("local_gpu_calls") or 0),
        "local_gpu_seconds": float(totals.get("local_gpu_seconds") or 0.0),
        "electricity_kwh_est": float(totals.get("electricity_kwh_est") or 0.0),
        "electricity_usd_est": float(totals.get("electricity_usd_est") or 0.0),
        "ambiguous_liability_usd": float(
            totals.get("ambiguous_liability_usd") or 0.0),
        "total_committed_usd": float(totals.get("total_committed_usd") or 0.0),
        "refused_attempts": int(totals.get("refused_attempts") or 0),
    }
    mode = meta.get("budget_mode") or scope.mode
    payload["budget_mode"] = mode
    payload["budget_label"] = scope.label_text
    payload["receipt_path"] = meta.get("receipt_path", "")
    payload["receipt"] = meta.get("receipt_path", "")
    payload["cost_totals"] = totals_out
    effective_limits = dict(snapshot.get("effective_limits") or {})
    payload["budget"] = {
        "strict": bool(snapshot.get("strict")),
        "budget_mode": str(snapshot.get("budget_mode") or mode),
        "scope": str(snapshot.get("budget_scope") or "task"),
        "max_cost_usd": float(snapshot.get("max_cost_usd") or 0.0),
        "per_call_liability_bound_usd": float(
            effective_limits.get("per_call_liability_bound_usd")
            or snapshot.get("max_reservation_usd") or 0.0),
        "hard_liability_ceiling_usd": float(
            effective_limits.get("hard_liability_ceiling_usd") or 0.0),
        "max_cost_raises_per_call_bound": False,
        "effective_limits": effective_limits,
        "spent_usd": float(snapshot.get("spent_usd") or 0.0),
        "reserved_usd": float(snapshot.get("reserved_usd") or 0.0),
        "committed_usd": float(snapshot.get("committed_usd") or 0.0),
        "remaining_usd": snapshot.get("remaining_usd"),
        "refused_attempts": totals_out["refused_attempts"],
        "poisoned": bool(snapshot.get("poisoned")),
    }
    payload["effective_limits"] = effective_limits
    payload["budget_scope"] = str(snapshot.get("budget_scope") or "task")
    payload["metered_api_usd"] = totals_out["metered_api_usd"]
    payload["flat_rate_quota_calls"] = totals_out["flat_rate_quota_calls"]
    payload["flat_rate_quota_tokens"] = totals_out["flat_rate_quota_tokens"]
    payload["local_gpu_calls"] = totals_out["local_gpu_calls"]
    payload["local_gpu_seconds"] = totals_out["local_gpu_seconds"]
    payload["electricity_usd_est"] = totals_out["electricity_usd_est"]
    if meta.get("receipt_export_error"):
        payload["receipt_export_error"] = str(meta["receipt_export_error"])
        payload["receipt_export_failed"] = bool(
            meta.get("receipt_export_failed"))
    if scope.explicit_export_failed:
        payload["ok"] = False
        if not str(payload.get("error") or "").strip():
            payload["error"] = (
                "cost receipt export failed: "
                + str(meta.get("receipt_export_error")
                      or scope._export_error
                      or "could not write the requested receipt"))
    try:
        from .. import usage_reporting as _ur
        if scope.ledger is not None:
            rep = _ur.project_usage(scope.ledger,
                                    _ur.UsageQuery(scope="project"))
            payload["usage_evidence"] = {
                "contract": rep.get("contract"),
                "schema_version": rep.get("schema_version"),
                "identity": {
                    "ledger_revision": (rep.get("identity") or {}).get(
                        "ledger_revision"),
                    "freshness": (rep.get("identity") or {}).get("freshness"),
                },
                "coverage": dict(rep.get("coverage") or {}),
                "summary": {
                    "known_cost": (rep.get("summary") or {}).get("known_cost"),
                    "pending_maximum_liability": (
                        rep.get("summary") or {}).get(
                            "pending_maximum_liability"),
                    "cumulative": (rep.get("summary") or {}).get("cumulative"),
                    "missing_receipts": (rep.get("summary") or {}).get(
                        "missing_receipts"),
                },
                "rule_counters": rep.get("rule_counters"),
                "headroom": rep.get("headroom"),
            }
    except Exception:
        pass
    return payload


def _begin_budget_scope(args, cfg, root, label: str = "run"):
    existing = getattr(cfg, "_pedacito_budget_scope", None)
    if isinstance(existing, _BudgetScope):
        return existing, False
    scope = _BudgetScope(args, cfg, root, label=label).enter()
    return scope, True


def _end_budget_scope(scope, owned: bool) -> bool:
    """Close the run's budget scope; report an explicit receipt failure."""
    if owned and isinstance(scope, _BudgetScope):
        scope.close()
        return bool(scope.explicit_export_failed)
    return False


@contextlib.contextmanager
def _task_budget_scope(args, cfg, root, label: str = "run"):
    existing = getattr(cfg, "_pedacito_budget_scope", None)
    if isinstance(existing, _BudgetScope):
        yield existing
        return
    scope = _BudgetScope(args, cfg, root, label=label).enter()
    try:
        yield scope
    finally:
        scope.close()


# ---------------------------------------------------------------------------
# WP05 (R05): WP06's authoritative terminal result -> CLI completion reporting
# ---------------------------------------------------------------------------

_TERMINAL_RESULT_EVENTS = ("two_phase_status", "repair_status")
_TERMINAL_OK_STATUSES = ("complete", "no_op_after_completion")


@contextlib.contextmanager
def _capture_terminal_results(root, cfg):
    """Collect WP06's grounded terminal status events for one task/loop."""
    captured: list[dict] = []
    log = None
    listener = None
    try:
        log = events_mod.get(root, cfg)
        def _listener(kind, fields):
            if kind in _TERMINAL_RESULT_EVENTS:
                row = {"kind": str(kind)}
                row.update(dict(fields or {}))
                captured.append(row)
        listener = _listener
        log.listeners.append(listener)
    except Exception:
        log = None
        listener = None
    try:
        yield captured
    finally:
        if log is not None and listener is not None:
            try:
                log.listeners.remove(listener)
            except Exception:
                pass


def _tracker_for_task(agent, task: str):
    tracker = getattr(agent, "requirements", None) if agent is not None else None
    if tracker is None:
        return None
    try:
        from .. import verify as verify_mod
        wanted = verify_mod.clean_task_for_coverage(str(task or ""))
        have = str(getattr(tracker, "task", "") or "")
        if have and wanted and have != wanted:
            return None
    except Exception:
        pass
    return tracker


def _task_external_effects(tr, agent=None) -> list[str]:
    """Surviving external-effect targets for one completed TaskResult.

    Accepts the task's separate external-effect receipt/target fields and the
    live task ledger on `cfg`; each candidate must still match disk content
    before it can count as an accepted effect."""
    from ..tools import write as write_mod
    root = None
    idx = getattr(tr, "idx", None) if tr is not None else None
    root = getattr(idx, "root", None)
    if root is None and agent is not None:
        root = getattr(getattr(agent, "index", None), "root", None)
    out: list[str] = []
    seen: set[str] = set()

    def _add_path(path: str) -> None:
        path = str(path or "").strip()
        if not path:
            return
        try:
            p = Path(path)
            if not p.is_file():
                return
            key = str(p.resolve())
        except (OSError, TypeError, ValueError):
            return
        if key not in seen:
            seen.add(key)
            out.append(key)

    def _add_item(item) -> None:
        if isinstance(item, str):
            _add_path(item)
        elif isinstance(item, dict):
            if write_mod._external_effect_survives(item):
                _add_path(str(item.get("path") or item.get("resolved")
                              or item.get("target") or ""))

    if tr is not None:
        for attr in ("external_effects", "accepted_external_effects",
                     "external_effect_receipts"):
            for item in (getattr(tr, attr, None) or ()):
                _add_item(item)
    cfg = getattr(agent, "cfg", None) if agent is not None else None
    if cfg is not None:
        for effect in write_mod._surviving_external_effects(cfg, root=root):
            _add_item(effect)
    return out


def _wp06_terminal_truth(tr, agent=None, events=(), task: str = "") -> dict:
    """Resolve WP06's authoritative terminal result for one task.

    An emitted ``two_phase_status``/``repair_status`` event wins; when the
    engine emitted none (e.g. a zero-edit two-phase task) the truth is derived
    from the same WP06 ``two_phase_result_truth`` function over the tracker,
    accepted results and test verdict.
    """
    last_event = None
    for ev in list(events or ()):
        if isinstance(ev, dict) and ev.get("kind") in _TERMINAL_RESULT_EVENTS:
            last_event = dict(ev)
    base: dict = {}
    external_effects = _task_external_effects(tr, agent)
    try:
        from ..loop import repair as loop_repair
        tracker = _tracker_for_task(agent, task)
        base = loop_repair.two_phase_result_truth(
            tracker=tracker,
            results=list(getattr(tr, "results", None) or ()),
            tests_ok=getattr(tr, "tests_ok", None),
            error_findings=list(getattr(tr, "findings", None) or ()),
            external_effects=external_effects,
        ) or {}
    except Exception:
        base = {}
    if last_event is not None:
        truth = dict(base)
        truth.update({k: v for k, v in last_event.items() if k != "kind"})
        status = str(truth.get("status") or "")
        if truth.get("ok") is None:
            truth["ok"] = status in _TERMINAL_OK_STATUSES
        truth["event"] = str(last_event.get("kind") or "")
        return truth
    if not base:
        return {
            "status": "complete", "ok": True, "necessary": False,
            "verification_red": False,
            "accepted_effects": list(external_effects),
            "external_effects": list(external_effects),
            "outstanding_count": 0, "outstanding_obligations": [],
            "reason": "no terminal evidence was recorded",
        }
    return base


def _terminal_truth_error(args, truth: dict, *,
                          apply: bool, review: bool = False,
                          settled: bool = True) -> str:
    if not apply or review or not isinstance(truth, dict):
        return ""
    if truth.get("ok", True) is not False:
        return ""
    status = str(truth.get("status") or "incomplete")
    reason = str(truth.get("reason") or truth.get("detail") or "").strip()
    # --allow-red keeps the historical soft-red contract for verification.
    if status == "verification_failed" and bool(
            getattr(args, "allow_red", False)):
        return ""
    # An outstanding verdict on a task whose edit DID land is left to the
    # existing accepted-effects/strict/partial gates: WP06's requirement
    # attribution/verification can lag a landed gather edit. A failed repair,
    # red verification, or a zero-effect completion claim are authoritative
    # failures.
    if status == "outstanding" and settled:
        return ""
    detail = f"terminal result '{status}' is not complete"
    if reason:
        detail += f": {reason}"
    return detail


def _consume_terminal_result(tr, agent=None, events=(), *,
                             args=None, apply: bool = False,
                             review: bool = False, task: str = ""):
    """Store WP06's terminal truth on ``tr`` and report a completion error."""
    truth = _wp06_terminal_truth(tr, agent, events=events, task=task)
    try:
        setattr(tr, "terminal_result", truth)
    except Exception:
        pass
    settled = bool(
        getattr(tr, "applied", False)
        or getattr(tr, "settled", False)
        or list(getattr(tr, "changed", None) or ())
        or _task_external_effects(tr, agent)
        or any(getattr(r, "ok", False)
               for r in (getattr(tr, "results", None) or ())))
    err = _terminal_truth_error(
        args, truth, apply=bool(apply), review=bool(review),
        settled=settled)
    if err:
        try:
            setattr(tr, "terminal_error", err)
        except Exception:
            pass
    return truth, err


def _apply_auto_terminal_failure(tr, truth: dict, err: str) -> None:
    """Make the coordinator treat a false completion as a failed task."""
    try:
        setattr(tr, "ok", False)
        setattr(tr, "no_change_needed", False)
    except Exception:
        pass
    status = str(truth.get("status") or "")
    if status == "verification_failed":
        try:
            tr.tests_ok = False
        except Exception:
            pass
    settled = bool(
        getattr(tr, "settled", getattr(tr, "applied", False))
        and (list(getattr(tr, "changed", None) or ())
             or _task_external_effects(tr)
             or any(getattr(r, "ok", False)
                    for r in (getattr(tr, "results", None) or ()))))
    if not settled:
        reply = str(getattr(tr, "reply", "") or "")
        if "Unable to complete" not in reply:
            note = f"Unable to complete: {err}"
            try:
                tr.reply = (reply.rstrip() + "\n\n" if reply.strip() else "") + note
            except Exception:
                pass
        return
    if status == "verification_failed":
        return
    try:
        from ..edits import Result as _EditResult
        results = list(getattr(tr, "results", None) or ())
        results.append(_EditResult(
            False, "",
            f"terminal result not complete: {status or 'incomplete'}: "
            f"{truth.get('reason', '')}"))
        tr.results = results
    except Exception:
        pass


class _AutoBudgetStop(RuntimeError):
    """Raised when a strict/cost budget refusal must abort the auto loop."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = str(detail or "cost budget refused the run")


@contextlib.contextmanager
def _auto_strict_budget_guard(cfg, scope):
    """Turn a budget-refused task result into a terminal loop abort.

    The interleaved engine adapts ``BudgetExceeded`` into a normal TaskResult
    whose reply contains the refusal text. That text includes "already" and
    can be mistaken for a model "nothing to change" no-op, marking the plan
    task ``[x]``. Wrapping the loop's ``run_task`` boundary lets strict/cost
    refusals abort BEFORE the coordinator ticks any box or prints completion.
    """
    from .. import billing
    from .. import loop as loop_mod
    from ..llm import BudgetExceeded
    import functools

    orig_run = getattr(loop_mod, "run_task", None)
    orig_inv = getattr(loop_mod, "run_investigation_task", None)

    def _wrap(orig):
        @functools.wraps(orig)
        def _wrapped(*a, **kw):
            before = _ledger_refused_attempts(scope)
            try:
                result = orig(*a, **kw)
            except (BudgetExceeded, billing.StrictBudgetRefusal) as exc:
                detail = str(exc)
                if isinstance(exc, billing.StrictBudgetRefusal) \
                        or _is_budget_refusal_text(detail):
                    raise _AutoBudgetStop(detail) from exc
                raise
            after = _ledger_refused_attempts(scope)
            if _is_budget_refusal_result(result, refused_delta=after > before):
                raise _AutoBudgetStop(_budget_refusal_detail(result, scope))
            return result
        return _wrapped

    installed = []
    try:
        if callable(orig_run):
            setattr(loop_mod, "run_task", _wrap(orig_run))
            installed.append(("run_task", orig_run))
        if callable(orig_inv):
            setattr(loop_mod, "run_investigation_task", _wrap(orig_inv))
            installed.append(("run_investigation_task", orig_inv))
        yield
    finally:
        for name, orig in installed:
            try:
                setattr(loop_mod, name, orig)
            except Exception:
                pass


def _auto_budget_guard_active(cfg) -> bool:
    try:
        cap = float(getattr(cfg, "max_cost", 0.0) or 0.0)
    except (TypeError, ValueError):
        cap = 0.0
    try:
        daily = float(getattr(cfg, "daily_max_cost", 0.0) or 0.0)
    except (TypeError, ValueError):
        daily = 0.0
    return bool(getattr(cfg, "strict_cost_budget", False)
                or cap > 0.0 or daily > 0.0)


@contextlib.contextmanager
def _auto_terminal_result_guard(args, cfg, root):
    """Consume WP06's authoritative terminal result on every auto task."""
    from .. import loop as loop_mod
    import functools

    orig_run = getattr(loop_mod, "run_task", None)
    failures: list[str] = []
    records: list[dict] = []
    if not callable(orig_run):
        yield failures
        return

    def _task_key(task: str) -> str:
        text = str(task or "").strip()
        if not text:
            return ""
        try:
            from .. import verify as verify_mod
            cleaned = verify_mod.clean_task_for_coverage(text)
        except Exception:
            cleaned = ""
        return cleaned or text

    def _guard_success(truth: dict) -> bool:
        if not isinstance(truth, dict) or truth.get("ok") is not True:
            return False
        # Require an emitted authoritative terminal event, not a heuristic
        # fallback for a zero-edit attempt that the coordinator may still
        # reject as failed.
        if truth.get("event") not in _TERMINAL_RESULT_EVENTS:
            return False
        if str(truth.get("status") or "") not in _TERMINAL_OK_STATUSES:
            return False
        if truth.get("verification_red") is not False:
            return False
        try:
            return int(truth.get("outstanding_count", 0) or 0) == 0
        except (TypeError, ValueError):
            return False

    def _retire_same_task(task: str, truth: dict) -> None:
        key = _task_key(task)
        if key and _guard_success(truth):
            # A later verified completion of the same task supersedes its
            # earlier failed attempt's terminal result. Never retire another
            # task's failure; an unrecovered refusal keeps its record.
            records[:] = [rec for rec in records if rec["task"] != key]

    def _wrap(orig):
        @functools.wraps(orig)
        def _wrapped(*a, **kw):
            agent = a[3] if len(a) > 3 else kw.get("agent")
            task = ""
            if len(a) > 5:
                task = str(a[5] or "")
            elif "task" in kw:
                task = str(kw.get("task") or "")
            is_repair = bool(kw.get("is_repair", False))
            apply_flag = bool(kw.get("apply", True))
            review_flag = bool(kw.get("review", False))
            with _capture_terminal_results(root, cfg) as events:
                tr = orig(*a, **kw)
            truth, err = _consume_terminal_result(
                tr, agent, events, args=args, apply=apply_flag,
                review=review_flag, task=task)
            if err and not is_repair:
                deferred = bool(
                    truth.get("status") == "outstanding"
                    and getattr(tr, "no_change_needed", False)
                    and getattr(tr, "ok", None) is not False)
                if deferred:
                    truth["resolved_by_recheck"] = False
                records.append({
                    "task": _task_key(task),
                    "truth": truth,
                    "err": err,
                    "deferred": deferred,
                })
                _apply_auto_terminal_failure(tr, truth, err)
            elif not is_repair:
                _retire_same_task(task, truth)
            return tr
        return _wrapped

    try:
        setattr(loop_mod, "run_task", _wrap(orig_run))
        yield failures
    finally:
        # Keep errors attached to their exact attempt. Only a successful
        # coordinator recheck of that attempt's deferred suite retires one;
        # a successful same-task retry retires an earlier failed attempt.
        failures[:] = [
            rec["err"] for rec in records
            if not (rec["deferred"]
                    and rec["truth"].get("resolved_by_recheck"))
        ]
        try:
            setattr(loop_mod, "run_task", orig_run)
        except Exception:
            pass


def _switch_profile(args, ref, arg: str, kind: str = "profile") -> str:
    """Switch the live session to another profile/model WITHOUT rebuilding the
    index - the whole point of `chat` and `rpc`. Mutates `ref` (cfg/client/
    agent re-resolve, `idx` stays). Returns a human label of what is now in
    use. Raises `ConfigError`/`LLMError` - having restored `args` and left
    `ref` untouched - when the new profile does not work."""
    cfg = ref["cfg"]
    prev_profile, prev_model = args.profile, args.model
    if kind == "profile":
        args.profile, args.model = arg, None
    else:
        args.model = arg
    try:
        new_cfg = _config(args)
    except ConfigError:
        args.profile, args.model = prev_profile, prev_model
        raise
    new_client = LLMClient(new_cfg)
    try:
        new_client.check(warn=False)
        _evict_other_local_servers(new_cfg)
        new_client.warmup()
    except LLMError:
        args.profile, args.model = prev_profile, prev_model
        raise
    # Live session choices survive a model switch: terminal/steering hooks,
    # the scout selection (independent of the active profile), role routing,
    # and hosts a human allowed from the permission broker this session.
    for keep in ("_interactive", "_ask_user", "_steer", "scout_profile",
                 "roles", "fetch_allowed_hosts"):
        if keep in cfg.__dict__:
            new_cfg.__dict__[keep] = cfg.__dict__[keep]
    ref["cfg"], ref["client"] = new_cfg, new_client
    ref["agent"] = Agent(ref["idx"], new_client, new_cfg)
    _mirror = ref.get("mirror")
    if _mirror is not None and hasattr(_mirror, "set_identity"):
        _mirror.set_identity(new_cfg)
    # the new client's per-call usage must reach the same event log (and, in
    # rpc mode, the same stdout tee) as the old one's did
    events_mod.attach(new_client, events_mod.get(_root(args), new_cfg))
    label = ""
    if new_cfg.active_profile:
        label = f"profile {new_cfg.active_profile}"
        if new_cfg.active_tier:
            label += f" [{new_cfg.active_tier} limits]"
        label += ", "
    return f"{label}model {new_cfg.model}"


def _chat_command(line: str, args, cfg, ref) -> bool:
    """Handle a /command typed in `pedacito chat`; returns False to end the
    session. Profile switching keeps the index warm between models."""
    parts = line[1:].split(None, 1)
    cmd = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("quit", "exit", "q"):
        return False

    if cmd in ("help", "h", "?"):
        print(CHAT_HELP, file=sys.stderr)
        return True

    if cmd == "profiles":
        if not cfg.profiles:
            print(_profiles_empty_note(), end="", file=sys.stderr)
        else:
            print(profiles_mod.render(profiles_mod.list_profiles(cfg)),
                  file=sys.stderr)
        return True

    if cmd == "status":
        print(f"  profile : {cfg.active_profile or '(none)'}", file=sys.stderr)
        print(f"  model   : {cfg.model}", file=sys.stderr)
        print(f"  steps   : {cfg.max_steps}", file=sys.stderr)
        from .. import sandbox
        print(f"  sandbox : {sandbox.status(cfg)[0]}", file=sys.stderr)
        print(f"  writes  : {'ON' if args.apply else 'off (dry run)'}", file=sys.stderr)
        print(f"  prompts : pack {prompts_pack(cfg)}, answer "
              f"{ref['agent']._answer_mode()}, verify {cfg.verify_answer}"
              f", best_of {cfg.best_of}", file=sys.stderr)
        print(f"  window  : {cfg.context_tokens:,} tokens "
              f"(map budget {cfg.flat_map_token_budget:,}, gathered source "
              f"{cfg.max_gathered_chars:,} chars)", file=sys.stderr)
        c = ref["client"]
        if hasattr(c, "telemetry"):
            t = c.telemetry()
            print(f"  context : {_ascii_bar(t['context_utilization_pct'])} "
                  f"{t['context_utilization_pct']}% "
                  f"({t['last_prompt_tokens']:,}/{t['context_tokens']:,})",
                  file=sys.stderr)
            print(f"  speed   : {t['last_tok_per_s']:.1f} tok/s last turn, "
                  f"{t['avg_tok_per_s']:.1f} tok/s session avg",
                  file=sys.stderr)
        card = getattr(cfg, "_card", None)
        print(f"  card    : {'calibrated ' + format(card['measured'].get('overall', '?')) if card else 'none (run `pedacito calibrate`)'}",
              file=sys.stderr)
        if cfg.max_total_tokens or cfg.max_cost:
            print(f"  budget  : {cfg.max_total_tokens or 'no'} tokens / "
                  f"${cfg.max_cost or 0:.2f}", file=sys.stderr)
        return True

    if cmd == "cost":
        c = ref["client"]
        print("  " + _usage_line(c), file=sys.stderr)
        if hasattr(c, "telemetry"):
            t = c.telemetry()
            print(f"  context : {_ascii_bar(t['context_utilization_pct'])} "
                  f"{t['context_utilization_pct']}% "
                  f"({t['last_prompt_tokens']:,}/{t['context_tokens']:,})"
                  f"  |  speed: {t['last_tok_per_s']:.1f} tok/s last, "
                  f"{t['avg_tok_per_s']:.1f} tok/s avg", file=sys.stderr)
        for site, row in sorted(c.stats.get("by_site", {}).items()):
            print(f"    {site:<12} {row['calls']:>3} calls  "
                  f"{row['prompt_tokens']:>8,} in  "
                  f"{row['completion_tokens']:>7,} out  "
                  f"{row['cached_tokens']:>8,} cached"
                  + (f"  {row['cache_write_tokens']:>8,} written"
                     if row.get("cache_write_tokens") else ""),
                  file=sys.stderr)
        sstats = getattr(c, "stats", {}) or {}
        if sstats.get("usage_missing_calls"):
            print(f"    evidence: {sstats['usage_missing_calls']} call(s) "
                  "missing usage — cost unknown", file=sys.stderr)
        if sstats.get("usage_partial_calls"):
            print(f"    evidence: {sstats['usage_partial_calls']} call(s) "
                  "partial usage — provisional / at least", file=sys.stderr)
        if (sstats.get("usage_complete_calls") and not sstats.get("cost")
                and not sstats.get("usage_missing_calls")
                and not sstats.get("usage_partial_calls")):
            print("    evidence: $0.0000 confirmed zero", file=sys.stderr)
        return True

    if cmd == "memory":
        from .. import memory
        rows = memory.entries(_root(args))
        if not rows:
            print("  (nothing remembered yet)", file=sys.stderr)
        for sc, cat, text in rows:
            print(f"  [{sc}/{cat}] {text}", file=sys.stderr)
        return True

    if cmd == "skills":
        from .. import skills
        for name, info in sorted(skills._scan(_root(args), cfg).items()):
            print(f"  {name:<22} {info['description']}", file=sys.stderr)
        return True

    if cmd in ("consolidate", "compact"):
        from .. import memory
        try:
            res = memory.consolidate_session(_root(args), ref["cfg"])
        except OSError as e:
            print(f"  consolidate failed: {e}", file=sys.stderr)
            return True
        # The live buffer between chat tasks is the resume seed: the next
        # task starts from the handoff alone, not the full transcript.
        ref["resume_context"] = memory.handoff_prompt(res["summary"],
                                                      _root(args))
        print(f"  consolidated: ~{res['before_tokens']:,} -> "
              f"~{res['after_tokens']:,} tokens; the next task starts from "
              f"the handoff ({res['path']})", file=sys.stderr)
        return True

    if cmd == "apply":
        if arg.lower() in ("on", "true", "yes"):
            args.apply = True
        elif arg.lower() in ("off", "false", "no"):
            args.apply = False
        else:
            print("  Usage: /apply on   or   /apply off", file=sys.stderr)
            return True
        print(f"  writes {'ON' if args.apply else 'off (dry run)'}", file=sys.stderr)
        return True

    if cmd == "steps":
        try:
            n = max(1, int(arg))
        except ValueError:
            print("  Usage: /steps 8", file=sys.stderr)
            return True
        # Also update args: a later `/profile` re-resolves config via
        # `_config(args)`, which applies args.steps on top.
        args.steps = n
        ref["cfg"].max_steps = n
        ref["agent"].cfg = ref["cfg"]
        print(f"  max_steps = {n}", file=sys.stderr)
        return True

    if cmd in ("profile", "model"):
        if not arg:
            print(f"  Usage: /{cmd} NAME", file=sys.stderr)
            return True
        try:
            label = _switch_profile(args, ref, arg,
                                    "profile" if cmd == "profile" else "model")
        except ConfigError as e:
            print(f"  {e}", file=sys.stderr)
            return True
        except LLMError as e:
            print(f"  Could not switch: {e}", file=sys.stderr)
            print(f"  Staying on {cfg.model}.", file=sys.stderr)
            return True
        print(f"  now using {label}", file=sys.stderr)
        return True

    print(f"  Unknown command '/{cmd}'. Try /help.", file=sys.stderr)
    return True


def prompts_pack(cfg) -> str:
    from .. import prompts
    return prompts.pack_for(cfg)


def prompts_fingerprint(cfg) -> str:
    from .. import prompts
    return prompts.fingerprint(cfg)


def _confirm_plan(plan_path) -> bool:
    """`--review-plan`: let the user read/edit the plan file, then continue."""
    try:
        ans = input(f"\nEdit {plan_path} if you like, then press Enter to run "
                    "it (n to cancel): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return ans not in ("n", "no", "q")


def _auto_mode_nudge(args, root: Path) -> bool:
    """Task-vs-Auto suitability nudge for `pedacito auto -t ...`.

    Returns True when the caller should run the prompt as a single-pass
    Task (ask) instead of the multi-step loop. A TTY gets the recommendation
    and a [Y/n] question (default Yes); a non-TTY stdin (CI pipe, automated
    test) is NEVER blocked on input() -- it logs a one-line note and keeps
    Auto. `--force-auto` / `--yes` bypass the check entirely."""
    if getattr(args, "force_auto", False) or getattr(args, "yes", False):
        return False
    prompt = str(getattr(args, "task", None) or "").strip()
    if not prompt:
        return False
    verdict = loop.evaluate_mode_suitability(prompt, root, "auto")
    if not verdict["mismatch"]:
        return False
    if not sys.stdin.isatty():
        print("\U0001f4a1 [pedacito] note: this looks like a single-pass "
              "Task edit; continuing with Auto (run `pedacito ask` for one "
              "pass, or --force-auto to silence this note).",
              file=sys.stderr)
        return False
    print("\U0001f4a1 [pedacito] This request looks better suited for "
          "single-pass Task mode than multi-step Auto mode:",
          file=sys.stderr)
    print(f"   {verdict['reason']}", file=sys.stderr)
    try:
        answer = input("Run as a single-pass Task instead? [Y/n]: ")
    except EOFError:
        return False
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)
    return answer.strip().lower() in ("", "y", "yes")


def _wants_review(args, cfg) -> bool:
    """--review or config `review`, unless --no-review overrides it."""
    if getattr(args, "no_review", False):
        return False
    return bool(getattr(args, "review", False) or cfg.review)


def _strict_replay_error(args, client) -> str:
    """The strict-replay failure text, or '' when the gate passes/disabled."""
    if not getattr(args, "strict_replay", False):
        return ""
    from .. import replay as replay_mod
    if isinstance(client, replay_mod.Replayer) and client.diverged:
        return ("strict replay: the harness's prompts differed from the "
                f"recording at call(s) {client.diverged[:8]}")
    return ""


def _ask_verify_command(args, cfg) -> str:
    """Apply `--verify-cmd` to the live config for THIS run only and return
    the effective command. The override carries a `sources` entry like any
    other flag; no config file is ever written. Also installs the SIGINT/
    SIGTERM handler that keeps a killed `pdc ask` from stranding its project
    lock (TUI-11)."""
    cmd = getattr(args, "verify_cmd", None)
    if cmd is not None:
        cfg.auto_verify = str(cmd)
        cfg.sources["auto_verify"] = "--verify-cmd"
    try:
        _install_ask_signal_handlers(_root(args))
    except Exception:
        pass
    if (not getattr(args, "json", False)
            and not getattr(args, "jsonl", False)
            and not getattr(args, "rpc", False)):
        _install_redacting_stdout(cfg)
    _revalidate_cli_policy_and_grants(cfg)
    return str(getattr(cfg, "auto_verify", "") or "").strip()


# TUI-11: the project roots a `pdc ask` run holds the run.lock for. A killed
# background ask (SIGTERM, whose default handler skips main()'s finally) must
# release them before the process dies; the handler also raises
# KeyboardInterrupt so SIGINT/SIGTERM unwind through the same clean path.
_ASK_LOCK_ROOTS: list = []


def _ask_signal_handler(signum, _frame):
    for root in list(_ASK_LOCK_ROOTS):
        try:
            workspace.release_lock(root)
        except Exception:
            pass
    raise KeyboardInterrupt


def _install_ask_signal_handlers(root) -> None:
    """Route SIGINT/SIGTERM through `_ask_signal_handler` for a `pdc ask` run.

    `pdc tui` already does this (WP-8415); a killed `pdc ask` used to leave
    `.pedacito/run.lock` behind naming a dead pid, so the next run exited 2."""
    import signal as _signal

    try:
        if root not in _ASK_LOCK_ROOTS:
            _ASK_LOCK_ROOTS.append(root)
    except Exception:
        pass
    for sig in (getattr(_signal, "SIGINT", None),
                getattr(_signal, "SIGTERM", None)):
        if sig is None:
            continue
        try:
            _signal.signal(sig, _ask_signal_handler)
        except (ValueError, OSError, RuntimeError):
            pass


def _ask_workspace_snapshot(root):
    """A temporary copy of the snapshot-tracked workspace for `--json`.

    Returns a `TemporaryDirectory` (caller cleans it up) or None. The
    checkpoint walker already excludes `.pedacito`, `.git`, dependency trees
    and build output, so the resulting diff is exactly the project's source;
    the copy lives under `.pedacito/` and therefore never appears in it.
    """
    import shutil
    import tempfile
    holder = None
    try:
        files = checkpoints_mod.iter_workspace_files(root)
        state = index_mod.state_dir(root)
        state.mkdir(parents=True, exist_ok=True)
        holder = tempfile.TemporaryDirectory(prefix="ask-json-",
                                             dir=str(state))
        base = Path(holder.name)
        for rel, src in files:
            dest = base / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        return holder
    except Exception:                        # reporting must never fail a run
        if holder is not None:
            holder.cleanup()
        return None


def _ask_result_changes(tr, applied: bool) -> tuple[list[str], str]:
    """Files and unified diffs from a TaskResult's applied edit results.
    Empty for a dry run or a result shape without edit records."""
    if not applied or tr is None:
        return [], ""
    files, diffs = [], []
    root = getattr(getattr(tr, "idx", None), "root", None)
    try:
        from ..edits.validate_targets import is_external_edit_target
        root_resolved = Path(root).resolve() if root is not None else None
    except Exception:
        is_external_edit_target = None
        root_resolved = None
    for r in (getattr(tr, "results", None) or []):
        if not getattr(r, "ok", False):
            continue
        rel = str(getattr(r, "file", "") or "")
        if (root_resolved is not None and is_external_edit_target is not None
                and rel and is_external_edit_target(root_resolved, rel)):
            # External effects are tracked separately from workspace-relative
            # changed-file collection and repository diff reporting.
            continue
        if rel:
            files.append(rel)
        text = str(getattr(r, "diff", "") or "")
        if text:
            diffs.append(text)
    if not files:
        files = [str(f) for f in (getattr(tr, "changed", []) or [])
                 if str(f).strip()]
    return files, "\n".join(diffs)


def _ask_diff_since(root, holder) -> tuple[list[str], str]:
    """(changed paths, combined unified diff) since the snapshot `holder`.
    Best-effort: reporting must never turn a finished task into a failed one."""
    if holder is None:
        return [], ""
    try:
        before = checkpoints_mod._snapshot_map(Path(holder.name))
        after = dict(checkpoints_mod.iter_workspace_files(root))
        changed = checkpoints_mod._changed_paths(before, after)
        parts = []
        for rel in changed:
            rec = checkpoints_mod._diff_pair(rel, before.get(rel),
                                             after.get(rel))
            if rec.get("diff"):
                parts.append(rec["diff"])
        return changed, "\n".join(parts)
    except Exception:
        return [], ""


def _schema_rejection_note(cfg, tr) -> str:
    """One concise, redacted line explaining why no structured edit landed.

    The validator already emits `schema_rejection` events; without this the CLI
    only showed `[no edit blocks in the reply]` and the model's actual refusal
    reason (read-gate, unknown symbol, syntax, ...) was invisible.
    """
    reasons = [str(r).strip()
               for r in (getattr(tr, "schema_rejections", None) or [])
               if str(r).strip()]
    if not reasons:
        return ""
    reason = loop.safe_text(" ".join(reasons[-1].split()), cfg)
    return f"  [last edit rejection: {reason[:400]}]"


def _ask_task_ok(args, cfg, tr, verify_passed, verify_ran: bool) -> bool:
    """Task success for the JSON verdict. It is deliberately not the process
    exit code: without `--strict` a red impacted-test gate still exits 0 but
    is not a successful task."""
    if tr is None:
        return False
    if getattr(tr, "terminal_error", ""):
        return False
    if getattr(tr, "ok", None) is False:
        return False
    if getattr(tr, "fabricated", False):
        return False
    if (getattr(tr, "tests_ok", None) is False
            and not getattr(tr, "tests_preexisting_only", False)):
        return False
    if verify_ran and verify_passed is False:
        return False
    landed = bool(getattr(tr, "applied", False)
                  or getattr(tr, "settled", False)
                  or _task_external_effects(tr))
    if (getattr(args, "apply", False) and not _wants_review(args, cfg)
            and not landed
            and not loop._is_noop(getattr(tr, "reply", "") or "")):
        if (getattr(tr, "results", []) or getattr(tr, "unaccepted", None)):
            return False
    return True


def _safe_mode_policy_refusal(cfg, tr) -> bool:
    """Whether safe mode blocked a user-requested apply with a policy denial."""
    return (bool(getattr(cfg, "safe_mode", False))
            and bool(getattr(cfg, "_safe_mode_requested_apply", False))
            and loop._policy_denied(tr))


def _grounding_warning_for_answer(answer, root, index, evidence=None) -> str:
    """WP-9019: the stderr grounding banner for one non-edit answer.

    Returns '' when the answer is fully grounded (zero output change on
    clean runs), and never raises: a grounding failure must not sink the
    answer itself. Material flags block auto-acceptance downstream.
    """
    try:
        from .. import grounding_gate
        report = grounding_gate.verify_deliverable(
            answer or "", root=root, index=index, evidence=evidence)
        return report.format_banner()
    except Exception:
        return ""


def _ask_verify_outcome(root, cfg, command: str, tr, *,
                        applied: bool) -> tuple[bool | None, bool]:
    """Run the effective verify command once after an applied task.
    Returns (verify_passed, ran). With no command, the run's own impacted-test
    verdict is the verification outcome -- None when no check ran."""
    # WP-9019: a non-applied (prose) answer is a non-edit deliverable --
    # surface material hallucination flags on stderr before the verdict.
    if not applied and tr is not None:
        banner = _grounding_warning_for_answer(
            getattr(tr, "reply", "") or "", root, getattr(tr, "idx", None))
        if banner:
            print("\n" + banner, file=sys.stderr)
    landed = bool(applied or getattr(tr, "settled", False))
    if not command or not landed:
        return getattr(tr, "tests_ok", None), False
    print(f"\n[verify: running `{command}`]", file=sys.stderr)
    try:
        ok, out = loop.run_verify(root, command, cfg=cfg)
    except Exception as e:                   # a bad command is a failed check
        print(f"  [verify: could not run ({type(e).__name__}: {e})]",
              file=sys.stderr)
        try:
            tr._verify_red = True            # CLI-05: a failed check exits non-zero
        except Exception:
            pass
        return False, True
    print(f"[verify: {'passed' if ok else 'FAILED'}]", file=sys.stderr)
    if not ok and out:
        tail = "\n".join(f"    {ln}" for ln in out.splitlines()[-8:])
        print(tail, file=sys.stderr)
    if not ok:
        try:
            tr._verify_red = True            # CLI-05: a RED check is a failure
        except Exception:
            pass
    return bool(ok), True


def _tests_status(tr, verify_passed=None, verify_ran: bool = False) -> str:
    """Verdict for CI consumers.

    An explicit verify command takes precedence when it ran; otherwise use the
    impacted-test verdict. One of:

    * ``"passed"``           -- impacted tests ran and were green;
    * ``"failed"``           -- impacted tests ran and this task left them red;
    * ``"preexisting_only"`` -- the suite was red before this task touched it;
    * ``"not_run"``          -- neither explicit verify nor impacted tests ran.
    """
    if verify_ran:
        return "passed" if verify_passed is True else "failed"
    if tr is None:
        return "not_run"
    # WP-8104: an infrastructure stop (missing binary, timeout, runner setup
    # error) produced no test verdict: not_run, never a failed test.
    if getattr(tr, "tests_infra", ""):
        return "not_run"
    ok = getattr(tr, "tests_ok", None)
    if ok is None:
        return "not_run"
    if ok:
        return "passed"
    if getattr(tr, "tests_preexisting_only", False):
        return "preexisting_only"
    return "failed"


def _strict_task_error(args, tr) -> str:
    """The --strict failure text for one task result, or '' when the gate
    passes or is disabled: a failed edit block (a partial application) or
    impacted tests still red after the repair rounds. A purely pre-existing
    red suite (R2, BUG-220) is not this task's failure -- same exemption the
    loop's own strict gate uses.

    CLI-05/CLI-14: a PARTIAL batch (some blocks applied, some failed) or a RED
    ``--verify-cmd`` is also a process failure by default -- the run exits 1
    unless ``--allow-red`` is passed. This is gated on the ``allow_red``
    attribute existing (argparse always sets it), so a bare ``SimpleNamespace``
    in a unit test keeps the historical --strict-only behaviour."""
    if tr is None:
        return ""
    strict = bool(getattr(args, "strict", False))
    allow_red = bool(getattr(args, "allow_red", False))
    results = list(getattr(tr, "results", []) or [])
    bad = [r for r in results if not r.ok]
    ok = [r for r in results if r.ok]
    # CLI-05: a partial application is never a clean finish.
    if bad and ok and hasattr(args, "allow_red") and not allow_red:
        detail = "; ".join(f"{r.file}: {r.message}" for r in bad)
        return (f"{len(bad)} of {len(results)} edit block(s) failed: "
                f"{detail[:300]}")
    # CLI-14: a RED --verify-cmd is a failed check, not a clean run.
    if getattr(tr, "_verify_red", False) and hasattr(args, "allow_red") \
            and not allow_red:
        return "verification failed: the --verify-cmd check was RED"
    if strict and bad:
        detail = "; ".join(f"{r.file}: {r.message}" for r in bad)
        return f"strict: {len(bad)} edit block(s) failed: {detail[:300]}"
    if (strict and getattr(tr, "tests_ok", None) is False
            and not getattr(tr, "tests_preexisting_only", False)):
        return "strict: impacted tests still fail after the repair rounds"
    if strict and getattr(tr, "unaccepted", None):
        clauses = ", ".join(str(c) for c in tr.unaccepted[:8])
        return (f"strict: {len(tr.unaccepted)} task clause(s) left "
                f"unaccepted: {clauses}")
    return ""


def _refine_task_text(cfg, client, root: Path, text: str, mode: str) -> str:
    """`--refine`: one Prompt/Spec Architect pass over a brief idea before it
    drives any pipeline. Prints the expanded, sectioned spec (objective /
    files / interface contracts / requirements / verification) to stderr and
    returns it; the original text comes back untouched if even the architect's
    deterministic fallback cannot run, so --refine never dead-ends a command."""
    from .. import spec as spec_mod
    try:
        got = spec_mod.refine_prompt(
            text, root, cfg, roles_mod.client_for(cfg, "planner", client),
            mode=mode)
    except Exception as e:                       # must not lose the task
        print(f"  [refine failed ({e}); using the original prompt]",
              file=sys.stderr)
        return text
    print("  [prompt refined by the spec architect -- the run below uses "
          "this spec]", file=sys.stderr)
    print(got["refined"], file=sys.stderr)
    return got["refined"]


def _plan_previously_blocked(root: Path, plan_path: Path, idx, cfg) -> bool:
    """True when the existing plan would fail `gate_plan` (definite errors).

    B-08: a plan with zero completed tasks that previously failed validation is
    not resumeable. This is a cheap static `check_plan` pass (no model call), so
    it only runs when there is an existing plan with nothing ticked done.
    """
    from .. import plan as plan_mod
    try:
        issues, _impact = plan_mod.check_plan(root, plan_path, idx, cfg=cfg)
    except Exception:
        return False
    return bool([i for i in plan_mod.blocking_issues(issues)
                 if i.code != "invalid_plan"])


def _cmd_auto(args, cfg, client, idx, root: Path, *,
              mirror=None) -> int:
    """`pedacito auto` with a bound durable billing ledger + strict guard."""
    root_path = Path(root)
    with _task_budget_scope(args, cfg, root_path, "auto") as scope:
        if scope.preflight_error:
            msg = _budget_refusal_banner(cfg, scope.preflight_error)
            print(f"\nERROR: {msg}", file=sys.stderr)
            # WP-9701 Slice 1B: honest zeroed telemetry + fix hint for a
            # refusal that blocked before any network dispatch.
            from .dispatch import _predispatch_cli_lines
            for _line in _predispatch_cli_lines(msg):
                print(_line, file=sys.stderr)
            try:
                workspace.log_event(root_path, msg, "ERROR")
            except Exception:
                pass
            return 1
        return _cmd_auto_body(args, cfg, client, idx, root, mirror=mirror,
                              budget_scope=scope)


def _cmd_auto_body(args, cfg, client, idx, root: Path, *,
                   mirror=None, budget_scope=None) -> int:
    """`pedacito auto`: generate a task list from a goal (or reuse a plan
    file), then implement every unchecked task in a fresh context window,
    optionally verifying each with --verify. Without --apply it only
    generates and prints the plan."""
    from .. import scaffold

    workspace.log_event(root, "command: " + " ".join(sys.argv))

    wt_name = str(getattr(args, "worktree", "") or "")
    wt_orig_root = Path(root)
    wt_created_here = False
    wt_branch_existed = False

    def _cleanup_startup_worktree() -> None:
        """R8-NEW-08: remove a worktree/branch created by THIS invocation when
        startup fails (e.g. untracked PLAN.md is absent inside the new
        worktree), preserving pre-existing worktrees and the dirty root."""
        if not wt_created_here or not wt_name:
            return
        from .. import worktree
        try:
            worktree.remove(wt_orig_root, wt_name, force=True,
                            delete_branch=not wt_branch_existed)
        except Exception:
            try:
                worktree.remove(wt_orig_root, wt_name, force=True,
                                delete_branch=False)
            except Exception:
                pass

    if wt_name:
        from .. import worktree
        try:
            try:
                existing_paths = {
                    Path(p).resolve()
                    for p, _branch in worktree.list_paths(wt_orig_root)
                }
            except Exception:
                existing_paths = set()
            try:
                wt_branch_existed = bool(
                    worktree.branch_exists(wt_orig_root, wt_name))
            except Exception:
                wt_branch_existed = False
            new_root = worktree.create(wt_orig_root, wt_name)
            wt_created_here = Path(new_root).resolve() not in existing_paths
            root = new_root
        except worktree.WorktreeError as e:
            print(f"worktree error: {e}", file=sys.stderr)
            return 2
        print(f"  [running in git worktree {root}]", file=sys.stderr)
        idx = index_mod.build([str(root)], cfg, client=client, root=root,
                              summarise=False, verbose=True)

    plan_path = Path(args.plan) if getattr(args, "plan", None) else \
        (root / cfg.auto_plan_file)
    if not plan_path.is_absolute():
        plan_path = (root / plan_path).resolve()

    if args.task or args.spec:
        spec = scaffold.load_spec(
            prompt=args.task, spec_file=args.spec,
            max_chars=cfg.max_spec_chars)
        if getattr(args, "refine", False):
            spec.text = _refine_task_text(cfg, client, root, spec.text, "auto")
        # The full spec travels with every task prompt so constraints dropped
        # from the title still bind the worker.
        spec_text = spec.text
        # A new goal starts a NEW plan. Resume only when this very goal is
        # already stored in the plan file AND unchecked work remains; a
        # finished checklist (every box `[x]`) or a different goal archives
        # the old plan and regenerates immediately, before Task 1 starts.
        existing_plan = loop.read_plan(plan_path)
        existing_goal = loop.read_plan_goal(plan_path)
        goal_changed = bool(existing_goal.strip()) and \
            existing_goal.strip() != spec.text.strip()
        # B-08: a plan that has zero completed tasks AND would fail `gate_plan`
        # (e.g. blocked on an external path) is not a resumeable run -- it loops
        # forever on a broken checklist. Regenerate it cleanly instead.
        zero_done = not any(ln.strip().startswith(("- [x]", "- [X]"))
                            for ln in existing_plan)
        previously_blocked = zero_done and _plan_previously_blocked(
            root, plan_path, idx, cfg)
        regenerate = (args.force
                      or loop.next_task(existing_plan) is None
                      or goal_changed
                      or previously_blocked
                      or (plan_path.exists() and not existing_goal.strip()))
        if regenerate:
            if plan_path.exists():
                archive_reason = ("force" if args.force
                                  else "blocked plan regenerated"
                                  if previously_blocked
                                  else "new goal or completed")
                archived = loop.archive_plan(plan_path, root,
                                             reason=archive_reason)
                if archived is not None:
                    print(f"  [archived the previous plan to "
                          f"{archived.relative_to(root)}; generating a new "
                          f"one from the goal]", file=sys.stderr)
                else:
                    if previously_blocked:
                        print("  [existing plan has 0 completed tasks and is "
                              "blocked by plan validation; regenerating from "
                              "the goal]", file=sys.stderr)
                    else:
                        print("  [existing plan has no open tasks or the goal "
                              "changed; generating a new one from the goal]",
                              file=sys.stderr)
            titles = loop.generate_tasks(
                spec.text, roles_mod.client_for(cfg, "planner", client), cfg,
                root=root, auto_delegation=bool(args.apply))
            # Persist the FULL spec, not just the title: a later `auto` resume
            # without -t/--spec reads the goal back from the plan file
            # (read_plan_goal) so workers still see every constraint.
            loop.write_plan(plan_path, spec.text, titles, generated=True)
            # The checklist exists NOW: tell the GUI so its Plan panel fills
            # before the first task's lookup starts.
            loop.emit_plan_updated(plan_path, root=root, cfg=cfg,
                                   reason="created")
        if not args.apply:
            _auto_loop_line = _loop_summary_line(
                _select_loop_decision(cfg, task=spec_text))
            if _auto_loop_line:
                print(_auto_loop_line, file=sys.stderr)
            print(plan_path.read_text(encoding="utf-8"), file=sys.stderr)
            print(f"Plan: {plan_path}", file=sys.stderr)
            print("Run with --apply to implement it. Edit the checklist to "
                  "reorder, add, or remove tasks first if you like.",
                  file=sys.stderr)
            return 0
    else:
        if not plan_path.exists():
            print(f"No plan file at {plan_path}.\n"
                  "  Give -t \"goal\" or --spec FILE to generate one, or\n"
                  "  --plan FILE to point at an existing task checklist.",
                  file=sys.stderr)
            _cleanup_startup_worktree()
            return 2
        # Resume of an existing plan with no fresh -t/--spec: the workers must
        # still see the ORIGINAL goal, or every constraint that was never
        # repeated in a task title is silently lost on the resumed run.
        spec_text = loop.read_plan_goal(plan_path)

    # Print one final effective Loop line for the auto run: prefer the first
    # unchecked task (what the first worker will actually run), falling back
    # to the goal text only when the checklist has no readable task title.
    _auto_task_for_loop = spec_text
    try:
        _auto_next_task = loop.next_task(loop.read_plan(plan_path)) or ""
        if _auto_next_task:
            _auto_task_for_loop = _auto_next_task
    except Exception:
        pass
    _auto_loop_line = _loop_summary_line(
        _select_loop_decision(cfg, task=_auto_task_for_loop))
    if _auto_loop_line:
        print(_auto_loop_line, file=sys.stderr)

    verify = args.verify if getattr(args, "verify", None) is not None \
        else cfg.auto_verify
    if verify and loop._task_named_tests(verify):
        # BUG-1006: a test command the user typed at the CLI (or kept in
        # trusted config) is consent to EXECUTE it -- the final gate already
        # runs it every task; the per-step ladder must not claim "no test
        # evidence" while the same pytest runs two sections away.
        cfg._tests_user_consent = True
    verify_final = bool(getattr(args, "verify_final", False)
                        or getattr(cfg, "auto_verify_final", False))
    repair = args.repair if getattr(args, "repair", None) is not None \
        else cfg.auto_repair_rounds
    max_tasks = args.max_tasks if getattr(args, "max_tasks", None) is not None \
        else cfg.auto_max_tasks
    max_minutes = args.max_minutes \
        if getattr(args, "max_minutes", None) is not None \
        else cfg.auto_max_minutes
    auto_install = bool(getattr(args, "auto_install", False)
                        or cfg.auto_install_deps)
    if getattr(args, "diagnostics", False):
        cfg.auto_diagnostics = True

    # WP-4104C: validate the checklist at the CLI boundary too, so a caller
    # that replaces run_loop still gets the same gate. The loop's own default
    # stays on for direct run_loop users.
    if args.apply:
        from .. import plan as plan_mod
        gate_code = plan_mod.gate_plan(root, plan_path, idx, cfg=cfg)
        if gate_code is not None:
            _cleanup_startup_worktree()
            return gate_code

    # BUG-5106/5107: record each completed task the moment the plan advances,
    # with the checkpoint head that task left behind.
    def _on_task_done(task_title: str) -> None:
        if mirror is None:
            return
        cp = ""
        try:
            from .. import checkpoints as checkpoints_mod
            cp = checkpoints_mod.head_id(root)
        except Exception:
            cp = ""
        mirror.task_done(str(task_title or ""), cp)

    budget_stop = None
    terminal_failures: list[str] = []
    try:
        with _auto_terminal_result_guard(args, cfg, root) as terminal_failures:
            def _run_auto_loop_once():
                _kw = dict(
                    apply=args.apply, verify=verify, repair_rounds=repair,
                    max_tasks=max_tasks, max_minutes=max_minutes,
                    stop_on_fail=not args.keep_going,
                    auto_install=auto_install, goal=spec_text,
                    strict=bool(getattr(args, "strict", False)),
                    verify_final=verify_final, validate_plan=False,
                    on_task=_on_task_done if mirror is not None else None)
                if _auto_budget_guard_active(cfg):
                    with _auto_strict_budget_guard(cfg, budget_scope):
                        return loop.run_loop(
                            root, cfg, client, idx, plan_path, **_kw)
                return loop.run_loop(
                    root, cfg, client, idx, plan_path, **_kw)

            from ..llm.errors import SecretConfirmationRequired as _SecReq
            code = None
            for _sec_try in range(2):
                try:
                    code = _run_auto_loop_once()
                    break
                except _SecReq as _sec_exc:
                    _sec_action = loop.handle_auto_secret_confirmation(
                        cfg, _sec_exc, root=root)
                    if _sec_try:
                        raise
                    print(f"  [outbound secret confirmation handled: "
                          f"{_sec_action}; retrying Auto]", file=sys.stderr)
    except _AutoBudgetStop as exc:
        budget_stop = exc
        code = 1
    finally:
        _flush_redacting_stdout()
        _clear_cli_grants(cfg, clear_session=False)
    if budget_stop is not None:
        msg = _budget_refusal_banner(cfg, budget_stop.detail)
        print(f"\nERROR: {msg}", file=sys.stderr)
        try:
            workspace.log_event(root, f"auto stopped: {msg}", "ERROR")
        except Exception:
            pass
        return 1
    if terminal_failures and code == 0:
        msg = ("auto completion is not clean: "
               + "; ".join(terminal_failures[:3]))
        print(f"\nERROR: {msg}", file=sys.stderr)
        try:
            workspace.log_event(root, f"auto terminal result: {msg}", "ERROR")
        except Exception:
            pass
        code = 1

    # Post-run verification: exercise the project once (--verify and/or a smoke
    # run of main.py) and feed a failure back for repair. With --verify-final
    # the loop already ran that exact command once after the last task and fed
    # any failure to its repair rounds: when it ended green, run it no more.
    # A RED final check keeps this pass -- including a run stopped before the
    # check came due, where the loop only ran it "for the record" without
    # repair and left repair and exit-code responsibility here. The smoke run
    # is a separate check and survives either way.
    smoke = bool(cfg.auto_smoke)
    final_ran = bool(verify_final
                     and getattr(cfg, "_verify_final_ran", False))
    final_ok = bool(getattr(cfg, "_verify_final_ok", False))
    post_verify = "" if (final_ran and final_ok) else verify
    if args.apply and (post_verify or smoke):
        skip = {".pedacito", "__pycache__", ".venv", "venv",
                "node_modules", ".git"}
        # Prune skipped dirs and virtualenvs (any name, via pyvenv.cfg) while
        # walking so their contents are never traversed.
        py_rels = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip
                           and not is_venv_dir(Path(dirpath, d))]
            py_rels.extend(Path(dirpath, f).relative_to(root).as_posix()
                           for f in filenames if f.endswith(".py"))
        py_rels.sort()
        v_ok, v_out = scaffold.verify_and_fix(
            client, cfg, idx, py_rels, root.name, None,
            explicit_cmd=post_verify,
            rounds=int(cfg.auto_verify_rounds or 0),
            smoke=smoke,
            smoke_timeout=int(cfg.auto_smoke_timeout or 20),
            verbose=True)
        if v_ok:
            note, ran = scaffold.verify_receipt(root, post_verify, smoke,
                                                v_ok, v_out)
            if final_ran and final_ok:
                final_note = (
                    "verify: passed (--verify-final ran once inside the loop)"
                )
                if not ran:
                    note = final_note
                    ran = True
                else:
                    print(f"  {final_note}", file=sys.stderr)
                    workspace.log_event(root, final_note, "INFO")
            print(f"  {note}", file=sys.stderr)
            workspace.log_event(root, note, "INFO" if ran else "WARN")
        else:
            print("\n  [warning] runtime verification failed after repair:\n"
                  + "\n".join(f"    {ln}" for ln in v_out.splitlines()[:10]),
                  file=sys.stderr)
            workspace.log_event(root, f"verify failed: {v_out[:200]}", "ERROR")
            if code == 0:
                code = 1
    elif args.apply and final_ran and final_ok:
        # The whole-goal check ran (and passed) inside the loop: say so
        # instead of silently dropping the post-run verify line.
        final_note = "verify: passed (--verify-final ran once inside the loop)"
        print(f"  {final_note}", file=sys.stderr)
        workspace.log_event(root, final_note, "INFO")
    if args.apply:
        # The run wrote files (tasks, repairs, installs): leave the saved
        # index in line with the tree so the next session -- and a GUI
        # watching this project -- sees every new file immediately.
        fresh = index_mod.Index.load(root)
        if fresh is not None:
            _refresh(fresh, args, cfg, root)
    return code


def _cmd_goal(args, cfg, client, idx, root: Path, *, mirror=None) -> int:
    """`pedacito goal` with a bound durable billing ledger + receipt export."""
    root_path = Path(root)
    with _task_budget_scope(args, cfg, root_path, "goal") as scope:
        if scope.preflight_error:
            msg = _budget_refusal_banner(cfg, scope.preflight_error)
            print(f"\nERROR: {msg}", file=sys.stderr)
            # WP-9701 Slice 1B: honest zeroed telemetry + fix hint for a
            # refusal that blocked before any network dispatch.
            from .dispatch import _predispatch_cli_lines
            for _line in _predispatch_cli_lines(msg):
                print(_line, file=sys.stderr)
            return 1
        return _cmd_goal_body(args, cfg, client, idx, root, mirror=mirror,
                              budget_scope=scope)


def _cmd_goal_body(args, cfg, client, idx, root: Path, *,
                   mirror=None, budget_scope=None) -> int:
    """`pedacito goal`: continuous `/goal` loop with deterministic gates and an
    optional fast scout/verifier check, bounded by iterations/cost/minutes."""
    from .. import goal_loop

    condition = str(getattr(args, "condition", "") or "").strip()
    if not condition:
        print("ERROR: -c/--condition is required.", file=sys.stderr)
        return 2

    spec = goal_loop.GoalSpec(
        condition=condition,
        verify_cmd=str(getattr(args, "verify", None) or "").strip(),
        max_iterations=(args.max_iterations
                        if getattr(args, "max_iterations", None) is not None
                        else int(cfg.goal_max_iterations or 10)),
        max_cost_usd=(args.max_cost
                      if getattr(args, "max_cost", None) is not None else 0.0),
        max_minutes=(args.max_minutes
                     if getattr(args, "max_minutes", None) is not None
                     else float(cfg.goal_max_minutes or 30.0)),
        use_scout_verifier=not bool(getattr(args, "no_verifier", False)),
    )
    goal_loop_decision = _select_loop_decision(cfg, task=condition)
    goal_loop_line = _loop_summary_line(goal_loop_decision)
    if goal_loop_line:
        print(goal_loop_line, file=sys.stderr)

    try:
        result = goal_loop.run_goal_loop(
            root, cfg, client, idx, spec,
            session_store=(mirror.store if mirror is not None else None),
            session_id=(mirror.session_id if mirror is not None else ""))
    except Exception as exc:  # SandboxRefused and other fail-closed errors
        if _is_budget_refusal_text(str(exc)):
            msg = _budget_refusal_banner(cfg, str(exc))
            print(f"\nERROR: {msg}", file=sys.stderr)
            return 1
        print(f"goal error: {exc}", file=sys.stderr)
        return 2
    finally:
        _flush_redacting_stdout()
        _clear_cli_grants(cfg, clear_session=False)
    if mirror is not None:
        # One assistant turn closes the transcript and links the last
        # ratchet checkpoint so /rewind can restore its files (BUG-5107).
        mirror.turn("assistant", f"goal {result.stop_reason} "
                                 f"(met: {str(result.met).lower()})",
                    checkpoint_id=str(getattr(result, "final_checkpoint_id", "")
                                      or ""))

    if getattr(args, "json", False):
        import json as _json
        iter_rows = []
        net_changed: list[str] = []
        all_rolled_back: list[str] = []
        any_rolled_back = False
        for i in result.iterations:
            rb = bool(getattr(i, "rolled_back", False))
            rb_files = list(getattr(i, "rolled_back_files", ()) or ())
            ch_files = list(i.changed_files)
            if rb:
                any_rolled_back = True
                for f in rb_files:
                    if f not in all_rolled_back:
                        all_rolled_back.append(f)
            for f in ch_files:
                if f not in net_changed:
                    net_changed.append(f)
            iter_rows.append({
                "iteration": i.iteration,
                "task_ok": i.task_ok,
                "deterministic_green": i.deterministic_green,
                "verifier_met": i.verifier_met,
                "verifier_reason": i.verifier_reason,
                "changed_files": ch_files,
                "rolled_back": rb,
                "rolled_back_files": rb_files,
                "cost_usd": i.cost_usd,
                "elapsed_s": i.elapsed_s,
                "failure_fingerprint": i.failure_fingerprint,
                "gate_report": i.gate_report,
            })
        payload = {
            "met": result.met,
            "stop_reason": result.stop_reason,
            "iterations": iter_rows,
            "changed_files": net_changed,
            "rolled_back": any_rolled_back,
            "rolled_back_files": all_rolled_back,
            "total_cost_usd": result.total_cost_usd,
            "total_elapsed_s": result.total_elapsed_s,
            "final_checkpoint_id": result.final_checkpoint_id,
        }
        payload = _attach_loop_json_fields(payload, goal_loop_decision)
        payload = _attach_budget_json_fields(
            payload, budget_scope, cfg, args)
        out = getattr(args, "_json_stdout", None) or sys.stdout
        out.write(_json.dumps(payload, ensure_ascii=False) + "\n")
        out.flush()
    else:
        print(f"goal: {'MET' if result.met else result.stop_reason} "
              f"after {len(result.iterations)} iteration(s), "
              f"${result.total_cost_usd:.4f}, "
              f"{result.total_elapsed_s:.1f}s", file=sys.stderr)
        for it in result.iterations:
            gate = "green" if it.deterministic_green else "red"
            verifier = ("verifier "
                        f"{'met' if it.verifier_met else 'not met'}"
                        if it.verifier_met is not None else "verifier skipped")
            rb_files = list(getattr(it, "rolled_back_files", ()) or ())
            line = (f"  [{it.iteration}] gates {gate}, {verifier}, "
                    f"{len(it.changed_files)} file(s) changed")
            if getattr(it, "rolled_back", False):
                line += f", {len(rb_files)} rolled back"
            if not it.deterministic_green and it.gate_report:
                # F-10: a red gate must say WHY. A declarative existence check
                # that found the file missing reports `path: ... does not
                # exist` instead of leaving the user with a bare "gates red".
                reason = it.gate_report.strip().splitlines()[0].strip()
                if reason:
                    line += f" ({reason[:200]})"
            print(line, file=sys.stderr)
    return 0 if result.met else 1


def _looks_like_plan_arg(path: Path) -> bool:
    """Whether the first positional names a checklist rather than a project."""
    try:
        if path.is_dir():
            return False
        if path.exists():
            return path.is_file()
    except OSError:
        pass
    return (path.suffix.lower() in (".md", ".markdown", ".txt")
            or "plan" in path.name.lower())


def _plan_cli_targets(args) -> tuple[Path, Path | None]:
    """Resolve `[PLAN] [PROJECT]` (and `--plan FILE`) without guessing roots."""
    paths = [str(p) for p in (getattr(args, "paths", None) or []) if str(p)]
    explicit = getattr(args, "plan_file", None)
    plan_arg = explicit
    project: str | None = None
    if paths:
        if plan_arg is None and _looks_like_plan_arg(Path(paths[0])):
            plan_arg = paths[0]
            project = paths[1] if len(paths) > 1 else None
        else:
            project = paths[0]
            if (plan_arg is None and len(paths) > 1
                    and _looks_like_plan_arg(Path(paths[1]))):
                plan_arg = paths[1]
    root_hint = getattr(args, "root", None)
    if project is not None:
        root = Path(project).expanduser().resolve()
    elif root_hint:
        root = Path(root_hint).expanduser().resolve()
    elif plan_arg and Path(plan_arg).expanduser().is_absolute():
        # A plan passed by absolute path without a PROJECT lives in that
        # project's root (the common "check this checklist" invocation).
        root = Path(plan_arg).expanduser().resolve().parent
    else:
        root = Path(".").resolve()
    if plan_arg is None:
        return root, None
    plan_path = Path(plan_arg).expanduser()
    if not plan_path.is_absolute():
        plan_path = root / plan_path
    return root, plan_path


def _load_plan_index(root: Path, cfg):
    """Load or build a static index for a plan check (no model, no summaries)."""
    try:
        idx = index_mod.Index.load(root)
    except Exception:
        idx = None
    if idx is None:
        # No ignore-file or config mutation: a check only needs the static
        # index cache, and `Index.save` creates just `.pedacito/index.db`.
        return index_mod.build([str(root)], cfg, client=None, root=root,
                               summarise=False, verbose=False)
    try:
        changed, missing = idx.stale()
        for rel in missing:
            idx.forget(rel)
        for rel in changed:
            idx = index_mod.reindex_file(idx, rel, cfg, save=False)
    except Exception:
        pass
    return idx


def _init_plan(args) -> int:
    """`pedacito plan --init`: write a starter checklist, never silently
    overwriting an existing plan unless --force is passed."""
    root, plan_arg = _plan_cli_targets(args)
    if not root.is_dir():
        print(i18n.t("cli.plan.invalid", message=f"not a directory: {root}"),
              file=sys.stderr)
        return 2
    args.root = str(root)
    cfg = _light_config(args)
    plan_path = plan_arg or (root / cfg.auto_plan_file)
    try:
        rel = plan_path.resolve().relative_to(root.resolve()).as_posix()
        target = security.resolve_safe_path(root, rel)
    except (ValueError, security.SecurityError) as exc:
        print(i18n.t("cli.plan.invalid", message=str(exc)), file=sys.stderr)
        return 2
    shown = plan_path.relative_to(root).as_posix() \
        if plan_path.is_relative_to(root) else str(plan_path)
    if target.exists() and not getattr(args, "force", False):
        print(i18n.t("cli.plan.init.exists", plan=shown), file=sys.stderr)
        return 1
    allowed, reason = security.check_sensitive_write(
        root, rel, action="plan init")
    if not allowed:
        print(i18n.t("cli.plan.init.refused", reason=reason), file=sys.stderr)
        return 2
    try:
        fileio.write(target, PLAN_STARTER)
    except OSError as exc:
        print(i18n.t("cli.plan.init.error", error=str(exc)), file=sys.stderr)
        return 2
    print(i18n.t("cli.plan.init.created", plan=shown))
    return 0


def _clear_plan(args) -> int:
    """`pedacito plan --clear [--purge]`: archive (or delete) the active plan."""
    from .. import plan as plan_mod

    root, plan_arg = _plan_cli_targets(args)
    if not root.is_dir():
        print(i18n.t("cli.plan.invalid", message=f"not a directory: {root}"),
              file=sys.stderr)
        return 2
    args.root = str(root)
    cfg = _light_config(args)
    plan_path = plan_arg or (root / cfg.auto_plan_file)
    archive = not bool(getattr(args, "purge", False))
    try:
        result = plan_mod.clear_plan(root, plan_path, archive=archive)
    except Exception as exc:
        print(i18n.t("cli.plan.invalid", message=str(exc)), file=sys.stderr)
        return 2
    try:
        shown = plan_path.relative_to(root).as_posix() \
            if plan_path.is_relative_to(root) else str(plan_path)
    except ValueError:
        shown = str(plan_path)
    if not result.get("cleared"):
        print(i18n.t("cli.plan.clear_missing", plan=shown), file=sys.stderr)
        return 1
    if result.get("archived"):
        try:
            archive_shown = Path(result["archived"]).relative_to(root).as_posix()
        except ValueError:
            archive_shown = str(result["archived"])
        print(i18n.t("cli.plan.cleared_archived", plan=shown,
                     archive=archive_shown), file=sys.stderr)
    else:
        print(i18n.t("cli.plan.cleared_purged", plan=shown), file=sys.stderr)
    return 0


def _cmd_plan(args) -> int:
    """`pedacito plan --check`: validate a checklist and preview its impact."""
    from dataclasses import asdict

    from .. import plan as plan_mod

    if getattr(args, "clear", False) or getattr(args, "purge", False):
        return _clear_plan(args)
    if getattr(args, "init", False):
        return _init_plan(args)
    if not getattr(args, "check", False) and not getattr(args, "impact", False):
        print(i18n.t("cli.plan.usage"), file=sys.stderr)
        return 2
    root, plan_arg = _plan_cli_targets(args)
    if not root.is_dir():
        print(i18n.t("cli.plan.invalid", message=f"not a directory: {root}"),
              file=sys.stderr)
        return 2
    args.root = str(root)
    cfg = _light_config(args)
    plan_path = plan_arg or (root / cfg.auto_plan_file)
    try:
        idx = _load_plan_index(root, cfg)
        issues, impact = plan_mod.check_plan(root, plan_path, idx)
    except Exception as exc:
        print(i18n.t("cli.plan.invalid", message=str(exc)), file=sys.stderr)
        return 2
    code = plan_mod.check_plan_exit_code(issues)
    try:
        shown_plan = plan_path.relative_to(root).as_posix()
    except ValueError:
        shown_plan = str(plan_path)
    hint = "" if plan_path.is_file() else i18n.t("cli.plan.missing_hint")

    if getattr(args, "json", False):
        print(json.dumps({
            "plan": shown_plan,
            "issues": [asdict(i) for i in issues],
            "impact": asdict(impact),
            "exit_code": code,
            "hint": hint,
        }, ensure_ascii=False, indent=2))
        return code

    print(i18n.t("cli.plan.header", plan=shown_plan))
    for issue in issues:
        print(plan_mod.render_issue(issue))
    if hint:
        print(hint)
    if getattr(args, "impact", False):
        print(i18n.t("cli.plan.impact.header"))
        for line in plan_mod.render_impact(impact):
            print(line)
    if code == 2:
        print(i18n.t("cli.plan.invalid_result"))
    elif code == 1:
        print(i18n.t("cli.plan.errors", count=len(plan_mod.blocking_issues(
            issues))))
    else:
        warnings = sum(1 for i in issues if i.severity == plan_mod.WARNING)
        if warnings:
            print(i18n.t("cli.plan.warnings", count=warnings))
        else:
            print(i18n.t("cli.plan.clean"))
    return code


def _cmd_explain(args, client, agent, images: list[dict] | None = None) -> int:
    """`pedacito explain` with a bound durable billing ledger + receipt."""
    cfg = getattr(agent, "cfg", None) or getattr(client, "cfg", None)
    if cfg is None:
        return _cmd_explain_body(args, client, agent, images=images,
                                 budget_scope=None)
    idx = getattr(agent, "index", None)
    root = getattr(idx, "root", None) or _root(args)
    with _task_budget_scope(args, cfg, Path(root), "explain") as scope:
        if scope.preflight_error:
            msg = _budget_refusal_banner(cfg, scope.preflight_error)
            print(f"\nERROR: {msg}", file=sys.stderr)
            # WP-9701 Slice 1B: honest zeroed telemetry + fix hint for a
            # refusal that blocked before any network dispatch.
            from .dispatch import _predispatch_cli_lines
            for _line in _predispatch_cli_lines(msg):
                print(_line, file=sys.stderr)
            return 1
        try:
            return _cmd_explain_body(args, client, agent, images=images,
                                     budget_scope=scope)
        except LLMError as exc:
            if _is_budget_refusal_text(str(exc)):
                msg = _budget_refusal_banner(cfg, str(exc))
                print(f"\nERROR: {msg}", file=sys.stderr)
                return 1
            raise


def _cmd_explain_body(args, client, agent, images: list[dict] | None = None,
                      budget_scope=None) -> int:
    """`pedacito explain`: answer questions about the indexed project in prose
    (no edits). `main()` has already checked that an index exists."""
    from .. import explain

    question = (getattr(args, "question_opt", None) or "").strip()

    def ask(q: str) -> str:
        print("\n--- looking things up ---", file=sys.stderr)
        answer = explain.answer(agent, q, images=images)
        # WP-9019: ground the prose answer; the banner is stderr-only, so a
        # grounded answer's stdout stays byte-identical.
        idx = getattr(agent, "index", None)
        banner = _grounding_warning_for_answer(
            answer, getattr(idx, "root", None), idx)
        if banner:
            print("\n" + banner, file=sys.stderr)
        return answer

    try:
        if question:
            print(ask(question))
        elif not sys.stdin.isatty():
            piped = sys.stdin.read().strip()
            if not piped:
                print('Usage: pedacito explain PROJECT -q "your question"',
                      file=sys.stderr)
                return 2
            print(ask(piped))
        else:
            print("Ask about this project's code. Type /quit to leave.",
                  file=sys.stderr)
            while True:
                try:
                    line = input("\nexplain> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print(file=sys.stderr)
                    break
                if not line:
                    continue
                if line.lower() in {"/quit", "/exit", "quit", "exit"}:
                    break
                if line.lower() in {"/help", "help", "?"}:
                    print("  Ask anything about this project's code: how a "
                          "function works,\n  what a file does, or how data or "
                          "control flows between parts.\n  Examples: \"how does the "
                          "sync client retry?\", \"what does src/app.py do?\",\n"
                          "  \"trace the flow from request to response\".",
                          file=sys.stderr)
                    continue
                print()
                print(ask(line))
    finally:
        _flush_redacting_stdout()
        _clear_cli_grants(getattr(agent, "cfg", None), clear_session=False)

    print("\n" + _usage_line(client), file=sys.stderr)
    return 0


def _recipe_payload(recipe, *, prompt: bool = False) -> dict:
    data = {
        "name": recipe.name,
        "description": recipe.description,
        "mode": recipe.mode,
        "params": list(recipe.params),
        "source": recipe.source,
    }
    if prompt:
        data["prompt_template"] = recipe.prompt_template
    return data


def _recipe_variables(raw) -> dict[str, str]:
    from .. import recipes as recipes_mod

    variables: dict[str, str] = {}
    for spec in raw or ():
        name, sep, value = str(spec or "").partition("=")
        name = name.strip()
        if not sep or not name:
            raise recipes_mod.RecipeError(
                f"--var must be K=V, got {spec!r}")
        variables[name] = value
    return variables


def _cmd_recipe(args) -> int:
    """`pdc recipe list|show|run --dry-run`: the offline recipe surface."""
    from .. import recipes as recipes_mod

    action = str(getattr(args, "recipe_action", "list") or "list")
    try:
        root = _root(args)
        if action == "list":
            items = recipes_mod.list_recipes(root)
            if getattr(args, "json", False):
                print(json.dumps({
                    "ok": True,
                    "recipes": [_recipe_payload(r) for r in items],
                    "safe_mode": bool(getattr(args, "safe_mode", False)),
                }, ensure_ascii=False, indent=2))
                return 0
            print(i18n.t("cli.recipe.list.header", count=len(items)))
            for recipe in items:
                params = ", ".join(recipe.params) or "-"
                print(i18n.t(
                    "cli.recipe.list.item", name=recipe.name,
                    source=recipe.source, mode=recipe.mode,
                    description=recipe.description, params=params))
            return 0
        recipe = recipes_mod.get_recipe(str(getattr(args, "name", "")), root)
        if action == "show":
            if getattr(args, "json", False):
                print(json.dumps({
                    "ok": True,
                    "recipe": _recipe_payload(recipe, prompt=True),
                    "safe_mode": bool(getattr(args, "safe_mode", False)),
                }, ensure_ascii=False, indent=2))
                return 0
            print(i18n.t("cli.recipe.show.header", name=recipe.name,
                         source=recipe.source))
            print(i18n.t("cli.recipe.show.mode", mode=recipe.mode))
            print(i18n.t("cli.recipe.show.description",
                         description=recipe.description or "-"))
            print(i18n.t("cli.recipe.show.params",
                         params=", ".join(recipe.params) or "-"))
            print()
            print(recipe.prompt_template)
            return 0
        if action == "run":
            variables = _recipe_variables(getattr(args, "var", []))
            rendered = recipes_mod.render_recipe(recipe, variables)
            if getattr(args, "json", False):
                print(json.dumps({
                    "ok": True,
                    "dry_run": True,
                    "recipe": _recipe_payload(recipe),
                    "variables": variables,
                    "prompt": rendered,
                    "safe_mode": bool(getattr(args, "safe_mode", False)),
                }, ensure_ascii=False, indent=2))
            else:
                print(rendered)
            return 0
        print(i18n.t("cli.recipe.unknown_action", action=action),
              file=sys.stderr)
        return 2
    except recipes_mod.RecipeError as exc:
        print(i18n.t("cli.error", message=str(exc)), file=sys.stderr)
        return 2


def _prepare_recipe_run(args):
    """Render the recipe and rewrite `args` into an ordinary `ask` run."""
    from .. import recipes as recipes_mod

    root = _root(args)
    recipe = recipes_mod.get_recipe(str(getattr(args, "name", "")), root)
    variables = _recipe_variables(getattr(args, "var", []))
    task = recipes_mod.render_recipe(recipe, variables)
    args.task = task
    args.paths = [str(root)]
    args.cmd = "ask"
    if recipe.mode == "plan":
        args.plan = True
        args.no_plan = False
    elif recipe.mode == "apply":
        args.apply = True
    return recipe, task



__all__ = ['_switch_profile', '_chat_command', 'prompts_pack', 'prompts_fingerprint', '_confirm_plan', '_auto_mode_nudge', '_wants_review', '_strict_replay_error', '_ask_verify_command', '_ask_workspace_snapshot', '_ask_result_changes', '_ask_diff_since', '_schema_rejection_note', '_ask_task_ok', '_safe_mode_policy_refusal', '_ask_verify_outcome', '_grounding_warning_for_answer', '_tests_status', '_strict_task_error', '_refine_task_text', '_cmd_auto', '_cmd_goal', '_looks_like_plan_arg', '_plan_cli_targets', '_load_plan_index', '_init_plan', '_cmd_plan', '_cmd_explain', '_recipe_payload', '_recipe_variables', '_cmd_recipe', '_prepare_recipe_run', '_ask_signal_handler', '_install_ask_signal_handlers', '_localized', '_select_loop_decision', '_loop_summary_line', '_loop_decision_dict', '_attach_loop_json_fields', '_should_expose_loop_fields', '_dry_run_apply_hint', '_dry_run_apply_hint_needed']

_common.forward_handlers(globals(), __all__)
