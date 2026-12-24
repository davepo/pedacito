# ruff: noqa: F405, F821
"""`pdc campaign` CLI: plan, approve, run, resume, status, report.

The campaign substrate lives in :mod:`pedacito.campaign`,
:mod:`pedacito.campaign_gates` and :mod:`pedacito.campaign_journal`; every
heavy import stays inside a command handler so ``import pedacito`` and
``pdc --help`` cold startup are unaffected.
"""

from __future__ import annotations

import contextlib

from . import common as _common  # noqa: F401
from .common import *  # noqa: F401, F403

globals().update({key: value for key, value in vars(_common).items()
                  if not (key.startswith("__") and key.endswith("__"))})


class CampaignSpecError(ValueError):
    """A `--spec` file could not be interpreted as campaign work packages."""


# --------------------------------------------------------------------------- #
# arguments / journal helpers
# --------------------------------------------------------------------------- #

def _campaign_root(args) -> Path:
    raw = getattr(args, "root", None)
    return Path(raw).expanduser().resolve() if raw else Path(".").resolve()


def _campaign_load_journal(root: Path, campaign_id: str):
    from ..campaign_journal import CampaignJournalError, load_campaign_journal
    try:
        return load_campaign_journal(root, campaign_id), None
    except CampaignJournalError as exc:
        print(f"campaign: {exc}", file=sys.stderr)
        return None, 2


def _campaign_json_out(args) -> bool:
    return bool(getattr(args, "json", False))


def _campaign_print_json(payload) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


# --------------------------------------------------------------------------- #
# campaign spec parsing
# --------------------------------------------------------------------------- #

def _campaign_new_spec_wp(order: int, raw_title: str) -> dict:
    from ..campaign import _spec_new_wp
    return _spec_new_wp(order, raw_title)


def _campaign_spec_from_json(data) -> tuple[str, list[dict]]:
    goal = ""
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        goal = str(data.get("goal") or data.get("title") or "").strip()
        items = (data.get("work_packages") or data.get("wps")
                 or data.get("packages") or [])
        if isinstance(items, dict):
            items = [
                (dict(value, wp_id=value.get("wp_id") or str(key))
                 if isinstance(value, dict)
                 else {"wp_id": str(key), "title": str(value)})
                for key, value in items.items()
            ]
    else:
        raise CampaignSpecError(
            "a JSON campaign spec must be an object or a list of work packages")
    if not isinstance(items, list):
        raise CampaignSpecError("'work_packages' must be a list")
    work_packages: list[dict] = []
    for index, item in enumerate(items, 1):
        if isinstance(item, str):
            work_packages.append(_campaign_new_spec_wp(index, item))
            continue
        if not isinstance(item, dict):
            raise CampaignSpecError(
                f"work package #{index} must be a string or an object")
        wp = dict(item)
        wp.setdefault("wp_id", f"WP-{index}")
        wp.setdefault("title", str(wp.get("wp_id") or f"WP-{index}"))
        work_packages.append(wp)
    return goal, work_packages


def _campaign_spec_from_text(text: str) -> tuple[str, list[dict]]:
    from ..campaign import parse_spec
    return parse_spec(text)


def _load_campaign_spec(path: str) -> tuple[str, list[dict]]:
    """Read a JSON or Markdown/text campaign spec.

    JSON accepts a list of work packages or an object with ``goal`` and
    ``work_packages``/``wps``/``packages``. Text accepts ``# goal`` plus
    ``## WP-ID Title`` headings or ``- [ ] task`` items, with ``files:``,
    ``deps:``, ``tier:`` and ``test:`` lines inside each block.
    """
    spec_path = Path(path).expanduser()
    try:
        text = spec_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CampaignSpecError(f"cannot read --spec {path}: {exc}") from exc
    stripped = text.lstrip()
    if spec_path.suffix.lower() == ".json" or stripped.startswith(("{", "[")):
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise CampaignSpecError(
                f"--spec {path} is not valid JSON: {exc}") from exc
        return _campaign_spec_from_json(data)
    return _campaign_spec_from_text(text)


# --------------------------------------------------------------------------- #
# payload / rendering helpers
# --------------------------------------------------------------------------- #

def _campaign_verdicts(journal):
    """WP-9627: campaign-wide verdict payload plus per-WP verdict rows.

    The single bridge every campaign surface (CLI, TUI, GUI) uses, so all
    clients render the same six-state verdict contract.
    """
    from ..campaign_cockpit import campaign_verdict_payload
    payload = campaign_verdict_payload(journal.project_root,
                                       journal.campaign_id, journal=journal)
    return payload, {row["wp_id"]: row for row in payload["work_packages"]}


def _campaign_wp_rows(journal, verdicts=None) -> list[dict]:
    plan = journal.plan
    ordered: list[str] = []
    titles: dict[str, str] = {}
    if plan is not None:
        ordered = [wp.wp_id for wp in plan.work_packages]
        titles = {wp.wp_id: wp.title for wp in plan.work_packages}
    rows: list[dict] = []
    seen: set[str] = set()
    if verdicts is None:
        _, verdicts = _campaign_verdicts(journal)
    for wid in [*ordered, *sorted(journal.wp_records)]:
        if wid in seen:
            continue
        seen.add(wid)
        record = journal.wp_records.get(wid) or {}
        rows.append({
            "wp_id": wid,
            "title": titles.get(wid, ""),
            "status": str(record.get("status") or "pending"),
            "checkpoint_id": record.get("checkpoint_id"),
            "repair_attempts": int(record.get("repair_attempts") or 0),
            "escalated": bool(record.get("escalated") or False),
            "error": record.get("error"),
            "verdict": verdicts.get(wid, {}),
        })
    return rows


def _campaign_status_payload(journal) -> dict:
    import time as _time
    plan = journal.plan
    cooldown = max(0.0, float(journal.ledger.cooldown_until or 0.0) - _time.time())
    # F-07: a live `campaign status` during an in-flight WP must report the
    # wall-clock elapsed so far, not the pre-completion persisted value (0.0s).
    ledger = journal.ledger.to_dict()
    ledger["elapsed_seconds"] = journal.live_elapsed_seconds()
    from ..campaign_cockpit import (canonical_campaign_status,
                                    campaign_usage_summary)
    verdict_payload = _campaign_verdicts(journal)[0]
    try:
        usage_summary = campaign_usage_summary(
            journal.project_root, journal.campaign_id, journal=journal)
    except Exception:
        usage_summary = {}
    return {
        "campaign_id": journal.campaign_id,
        "status": canonical_campaign_status(journal, verdict_payload),
        "approved": bool(plan is not None and plan.approved),
        "goal": str(plan.goal if plan is not None else ""),
        "project_root": str(journal.project_root),
        "is_git": bool(plan.is_git if plan is not None else False),
        "use_worktrees": bool(plan.use_worktrees if plan is not None else False),
        "journal_path": str(journal.path),
        "work_packages": _campaign_wp_rows(journal),
        "verdict": verdict_payload,
        "ledger": ledger,
        "usage": usage_summary,
        "cooldown_seconds": round(cooldown, 3),
        "resume_reason": journal.ledger.resume_reason,
    }


def _campaign_plan_payload(plan, journal) -> dict:
    order = _campaign_topological_ids(plan)
    return {
        "campaign_id": plan.campaign_id,
        "goal": plan.goal,
        "project_root": plan.project_root,
        "is_git": bool(plan.is_git),
        "use_worktrees": bool(plan.use_worktrees),
        "approved": bool(plan.approved),
        "max_cost": plan.max_cost,
        "max_minutes": plan.max_minutes,
        "mutex_locks": {key: list(value) for key, value in plan.mutex_locks.items()},
        "order": order,
        "work_packages": [wp.to_dict() for wp in plan.work_packages],
        "journal_path": str(journal.path),
        "next": [f"pdc campaign approve {plan.campaign_id}",
                 f"pdc campaign run {plan.campaign_id}"],
    }


def _campaign_topological_ids(plan) -> list[str]:
    from ..campaign import topological_order
    return topological_order(plan.work_packages)


def _campaign_print_plan(plan, journal, cfg=None) -> None:
    from ..campaign import briefing_header
    by_id = {wp.wp_id: wp for wp in plan.work_packages}
    order = _campaign_topological_ids(plan)
    mode = ("git worktree/branch" if plan.is_git and plan.use_worktrees
            else "serial overlay")
    header = briefing_header(cfg, "Campaign")
    print(f"{header} {plan.campaign_id} planned (NOT approved)")
    print(f"  goal:    {plan.goal}")
    print(f"  project: {plan.project_root}  ({mode})")
    budget = []
    if plan.max_cost is not None:
        budget.append(f"cost ${float(plan.max_cost):.4f}")
    if plan.max_minutes is not None:
        budget.append(f"time {float(plan.max_minutes):.1f}m")
    print(f"  budget:  {', '.join(budget) if budget else 'unbounded'}")
    print(f"  journal: {journal.path}")
    print(f"Work packages ({len(order)}), in dependency order:")
    for wid in order:
        wp = by_id[wid]
        print(f"  {wid:<14} {wp.title}")
        bits: list[str] = []
        if wp.dependencies:
            bits.append("deps: " + ", ".join(wp.dependencies))
        if wp.mutex_groups:
            bits.append("locks: " + ", ".join(wp.mutex_groups))
        bits.append(f"tier: {wp.profile_tier}")
        if wp.thinking_level:
            bits.append(f"thinking: {wp.thinking_level}")
        if wp.test_command:
            bits.append(f"test: {wp.test_command}")
        print("                 " + " | ".join(bits))
    if plan.mutex_locks:
        print("Mutex locks (never run together):")
        for name, members in sorted(plan.mutex_locks.items()):
            print(f"  {name}: {', '.join(members)}")
    print("Approve the plan before running it:")
    print(f"  pdc campaign approve {plan.campaign_id}")
    print(f"  pdc campaign run {plan.campaign_id}")


def _campaign_print_status(journal) -> None:
    payload = _campaign_status_payload(journal)
    print(f"Campaign {payload['campaign_id']}  [{payload['status']}]  "
          f"approved={'yes' if payload['approved'] else 'no'}")
    print(f"  goal:    {payload['goal'] or '(none)'}")
    print(f"  project: {payload['project_root']}")
    if payload["cooldown_seconds"]:
        print(f"  cooldown: resume in {payload['cooldown_seconds']:.1f}s "
              f"({payload['resume_reason'] or 'rate limit'})")
    print("Work packages:")
    for row in payload["work_packages"]:
        checkpoint = row["checkpoint_id"] or "-"
        line = (f"  {row['wp_id']:<14} {row['status']:<8} "
                f"checkpoint={checkpoint}")
        if row["repair_attempts"]:
            line += f" repairs={row['repair_attempts']}"
        if row["escalated"]:
            line += " ESCALATED"
        verdict = row.get("verdict") or {}
        if verdict.get("state"):
            line += f" verdict={verdict['state']}"
        print(line)
        if row["error"]:
            print(f"                 {row['error']}")
    verdict = payload.get("verdict") or {}
    if verdict.get("state"):
        print(f"Verdict: {verdict['state']} (exit {verdict.get('exit_code')}) "
              f"-- {verdict.get('reason', '')}")
    ledger = payload["ledger"]
    cost_cap = (f"${float(ledger['max_cost']):.4f}"
                if ledger.get("max_cost") is not None else "unbounded")
    time_cap = (f"{float(ledger['max_minutes']):.1f}m"
                if ledger.get("max_minutes") is not None else "unbounded")
    print(f"Ledger: cost ${float(ledger.get('cost_usd') or 0.0):.4f} / {cost_cap}; "
          f"elapsed {float(ledger.get('elapsed_seconds') or 0.0):.1f}s / "
          f"{time_cap}; tokens in/out "
          f"{int(ledger.get('tokens_in') or 0)}/"
          f"{int(ledger.get('tokens_out') or 0)}")
    usage = payload.get("usage") or {}
    if usage:
        cov = usage.get("coverage") or {}
        print(f"Usage evidence: {usage.get('evidence_source') or 'unknown'}"
              f" complete={'yes' if usage.get('complete') else 'no'}"
              f" dispatched={int(cov.get('dispatched_attempts') or 0)}"
              f" complete={int(cov.get('complete') or 0)}"
              f" partial={int(cov.get('partial') or 0)}"
              f" missing={int(cov.get('missing') or 0)}"
              + (" [legacy fallback INCOMPLETE]"
                 if usage.get("legacy_incomplete") else ""))


def _campaign_handoff_report(journal, verdict_payload=None):
    from ..campaign_journal import HandoffReport
    plan = journal.plan
    if verdict_payload is None:
        verdict_payload = _campaign_verdicts(journal)[0]
    rows = _campaign_wp_rows(journal, {
        r["wp_id"]: r for r in verdict_payload["work_packages"]})
    statuses = {row["wp_id"]: row["status"] for row in rows}
    checkpoints = [row["checkpoint_id"] for row in rows if row["checkpoint_id"]]
    caveats: list[str] = []
    if plan is None:
        caveats.append("the campaign plan is unavailable")
    else:
        if not plan.approved:
            caveats.append("the plan was never approved")
    if any(status != "applied" for status in statuses.values()):
        caveats.append("not every work package reached the applied state")
    branch = ""
    if plan is not None:
        branch = str((plan.metadata or {}).get("branch") or "")
        # CAM-07: resolve the real checked-out git branch so a git campaign
        # never reports "(none / non-git)".
        if not branch and plan.is_git:
            from ..campaign_journal import current_git_branch
            branch = current_git_branch(journal.project_root)
    from ..campaign_cockpit import (canonical_campaign_status,
                                    campaign_usage_summary)
    try:
        usage_summary = campaign_usage_summary(
            journal.project_root, journal.campaign_id, journal=journal)
    except Exception:
        usage_summary = {}
    return HandoffReport(
        campaign_id=journal.campaign_id,
        branch=branch,
        is_git=bool(plan is not None and plan.is_git),
        checkpoints=checkpoints,
        wp_statuses=statuses,
        ledger=journal.ledger.to_dict(),
        usage=usage_summary,
        caveats=caveats,
        status=canonical_campaign_status(journal, verdict_payload),
    )


def _campaign_print_summary(summary: dict, journal) -> None:
    print(f"Campaign {summary.get('campaign_id') or journal.campaign_id}: "
          f"{summary.get('status', 'done')}")
    statuses = summary.get("statuses") or {}
    for row in _campaign_wp_rows(journal):
        status = statuses.get(row["wp_id"], row["status"])
        print(f"  {row['wp_id']:<14} {status}")
    if summary.get("blocked"):
        print("  blocked: " + ", ".join(summary["blocked"]))
    if summary.get("failed"):
        print("  failed:  " + ", ".join(summary["failed"]))
    if summary.get("gated"):
        print("  gated:   " + ", ".join(summary["gated"]))
    print(f"Handoff report: pdc campaign report {journal.campaign_id}")


# --------------------------------------------------------------------------- #
# alert hooks
# --------------------------------------------------------------------------- #

def _campaign_notify(channels_spec, cfg, event: str, payload: dict) -> None:
    if not channels_spec:
        return
    try:
        from ..channels import notify_campaign_event
        notify_campaign_event(channels_spec, event, payload, cfg=cfg)
    except Exception:  # noqa: BLE001 - alerts never break a campaign
        pass


def _campaign_make_alert_callback(channels_spec, cfg, journal):
    if not channels_spec:
        return None
    state = {"budget_sent": False}

    def _budget_payload(reason: str) -> dict:
        return {
            "campaign_id": journal.campaign_id,
            "reason": reason,
            "cost_usd": journal.ledger.cost_usd,
            "max_cost": journal.ledger.max_cost,
            "elapsed_seconds": journal.ledger.elapsed_seconds,
            "max_minutes": journal.ledger.max_minutes,
        }

    def _cb(name: str, wp, data) -> None:
        if name == "wp_end" and wp is not None:
            status = str(getattr(wp, "status", "") or "")
            event = {"gated": "gate_pending", "blocked": "wp_blocked",
                     "failed": ("wp_escalated"
                                if getattr(wp, "escalated", False)
                                else "wp_failed")}.get(status)
            if event:
                _campaign_notify(channels_spec, cfg, event, {
                    "campaign_id": journal.campaign_id,
                    "wp_id": str(getattr(wp, "wp_id", "") or ""),
                    "wp_title": str(getattr(wp, "title", "") or ""),
                    "status": status,
                    "reason": str(getattr(wp, "error", "") or ""),
                    "repair_attempts": int(
                        getattr(wp, "repair_attempts", 0) or 0),
                })
            check = journal.check_budget()
            if check.exceeded and not state["budget_sent"]:
                state["budget_sent"] = True
                _campaign_notify(channels_spec, cfg, "budget_paused",
                        _budget_payload(check.reason))
        elif name == "campaign_end":
            summary = data if isinstance(data, dict) else {}
            check = journal.check_budget()
            if check.exceeded:
                if not state["budget_sent"]:
                    state["budget_sent"] = True
                    _campaign_notify(channels_spec, cfg, "budget_paused",
                            _budget_payload(check.reason))
                return
            if summary.get("ok"):
                _campaign_notify(channels_spec, cfg, "campaign_completed", {
                    "campaign_id": journal.campaign_id,
                    "status": "verified_at_dispatch",
                    "reason": "Acceptance checks passed at dispatch; final status follows delivery.",
                    "applied": len(summary.get("applied") or ()),
                    "failed": len(summary.get("failed") or ()),
                    "blocked": len(summary.get("blocked") or ()),
                })

    return _cb


# --------------------------------------------------------------------------- #
# plan / approve
# --------------------------------------------------------------------------- #

def _campaign_cmd_plan(args) -> int:
    from ..campaign import (CampaignError, load_or_build_index, plan_campaign)
    from ..campaign_journal import CampaignJournal, CampaignJournalError

    # The persona-pack briefing header is resolved from the active profile
    # (best effort; planning stays fully offline without a config).
    try:
        plan_cfg = _light_config(args)
    except ConfigError:
        plan_cfg = None

    root = _campaign_root(args)
    spec_path = getattr(args, "spec", None)
    spec_goal = ""
    spec_wps: list[dict] = []
    if spec_path:
        try:
            spec_goal, spec_wps = _load_campaign_spec(str(spec_path))
        except CampaignSpecError as exc:
            print(f"campaign plan: {exc}", file=sys.stderr)
            return 2
    goal = " ".join(str(part) for part in
                    (getattr(args, "goal", None) or ())).strip() or spec_goal
    if not goal:
        print("campaign plan: give a goal, or a --spec file that names one",
              file=sys.stderr)
        return 2
    work_packages = spec_wps or [{"wp_id": "WP-1", "title": goal}]

    # F-06: remember the planning `--profile` on the plan metadata so a later
    # `campaign run` / `campaign resume` (without an explicit --profile) can
    # inherit it instead of falling back to the active profile.
    profile = str(getattr(args, "profile", "") or "").strip()
    plan_metadata = {"profile": profile} if profile else None

    try:
        plan = plan_campaign(
            goal,
            work_packages,
            project_root=root,
            index=load_or_build_index(root),
            use_worktrees=not bool(getattr(args, "no_worktrees", False)),
            max_cost=getattr(args, "max_cost", None),
            max_minutes=getattr(args, "max_minutes", None),
            metadata=plan_metadata,
        )
    except (CampaignError, ValueError, TypeError) as exc:
        print(f"campaign plan: {exc}", file=sys.stderr)
        return 2

    try:
        journal = CampaignJournal(root, plan.campaign_id, plan=plan)
        journal.save()
    except (CampaignJournalError, OSError) as exc:
        print(f"campaign plan: could not save the journal: {exc}",
              file=sys.stderr)
        return 2

    # CLI-12: surface the deterministic inferred-cycle breaks instead of
    # leaving them only in the journal metadata.
    for warning in (plan.metadata or {}).get("dag_warnings") or []:
        print(f"campaign plan: warning: {warning}", file=sys.stderr)

    # CAM-06: surface the plan-time protected-branch warning so the operator
    # branches off before running.
    branch_warning = (plan.metadata or {}).get("branch_warning")
    if branch_warning:
        print(f"campaign plan: warning: {branch_warning}", file=sys.stderr)

    if _campaign_json_out(args):
        _campaign_print_json(_campaign_plan_payload(plan, journal))
    else:
        _campaign_print_plan(plan, journal, plan_cfg)
    return 0


def _campaign_cmd_approve(args) -> int:
    from ..campaign import approve_plan
    from ..campaign_journal import CampaignJournalError

    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    if not campaign_id:
        print("campaign approve: a campaign_id is required", file=sys.stderr)
        return 2
    journal, code = _campaign_load_journal(_campaign_root(args), campaign_id)
    if journal is None:
        return code
    if journal.plan is None:
        print(f"campaign approve: {campaign_id} has no plan to approve",
              file=sys.stderr)
        return 2
    approve_plan(journal.plan)
    journal.sync_plan(journal.plan)
    try:
        journal.save()
    except (CampaignJournalError, OSError) as exc:
        print(f"campaign approve: could not save the journal: {exc}",
              file=sys.stderr)
        return 2
    if _campaign_json_out(args):
        _campaign_print_json({
            "campaign_id": journal.campaign_id,
            "approved": True,
            "journal_path": str(journal.path),
            "next": f"pdc campaign run {journal.campaign_id}",
        })
    else:
        print(f"Campaign {journal.campaign_id} approved.")
        print(f"Run it with: pdc campaign run {journal.campaign_id}")
    return 0


# --------------------------------------------------------------------------- #
# run / resume
# --------------------------------------------------------------------------- #

def _campaign_cfg(args):
    try:
        return _light_config(args), None
    except ConfigError as exc:
        print(f"campaign: {exc}", file=sys.stderr)
        return None, 2


def _campaign_resolve_profile(args, journal) -> str:
    """The worker profile for a run/resume: an explicit ``--profile`` wins;
    otherwise fall back to the profile persisted on the plan at ``campaign
    plan`` time (F-06)."""
    explicit = str(getattr(args, "profile", "") or "").strip()
    if explicit:
        return explicit
    plan = journal.plan
    if plan is None:
        return ""
    return str((plan.metadata or {}).get("profile") or "").strip()


def _campaign_gate_stack(root: Path, cfg):
    """Resolve the production gate hook, policy enforcer and repair policy.

    ``ProfilePolicyEnforcer`` is always built so the hard local-only boundary
    is checked on the live worker/gate paths. The single-turn tiered gate hook
    is attached whenever the config resolves a gate profile -- explicitly via
    ``roles.gate`` / ``roles.verifier`` / ``gate_profile``, or (CLI-11) by
    falling back cleanly to the active local profile when one is configured.
    Only a truly profile-less config (e.g. a bare ``Config()`` in a unit test)
    leaves gates unavailable, so review gates run instead of always printing
    "no gate profile configured".
    """
    from ..campaign_gates import (HostedRoutingBlockedError,
                                  ProfilePolicyEnforcer,
                                  RepairEscalationController,
                                  TieredGateEvaluator, make_gate_hook)

    enforcer = ProfilePolicyEnforcer(cfg)
    controller = RepairEscalationController(
        root, cfg=cfg, enforcer=enforcer, max_repair_attempts=2)
    gate_profile = str(enforcer.resolve_role_name("gate") or "").strip()
    if not gate_profile:
        # No explicit gate role: fall back to the active local profile when a
        # live one is configured, so review gates still run.
        gate_profile = str(getattr(cfg, "active_profile", "") or "").strip()
    if not gate_profile:
        gate_profile = str(enforcer.local_fallback("gate") or "").strip()
    if not gate_profile:
        return None, enforcer, controller
    try:
        # Strictly respect auto_route_allow_hosted=False: a hosted gate profile
        # is refused (or falls back to a local profile) before any dispatch.
        gate_profile = enforcer.enforce_local_profile(
            "gate", gate_profile) or gate_profile
    except HostedRoutingBlockedError:
        return None, enforcer, controller
    evaluator = TieredGateEvaluator(cfg=cfg, enforcer=enforcer,
                                    profile_used=gate_profile)
    return (make_gate_hook(evaluator, cfg=cfg, enforcer=enforcer),
            enforcer, controller)


def _campaign_self_hosting_result(root: Path, allow_unsafe: bool):
    from ..campaign_journal import (SelfHostingGuardError,
                                    check_self_hosting_safety)
    try:
        return check_self_hosting_safety(
            root, allow_unsafe_self_edit=allow_unsafe), None
    except SelfHostingGuardError as exc:
        return None, exc


def _campaign_resume_pending(runner, plan, event_cb) -> dict:
    """Run every non-applied WP in dependency order (resume path)."""
    from ..campaign import topological_order

    order = topological_order(plan.work_packages)
    by_id = {wp.wp_id: wp for wp in plan.work_packages}
    summary = {
        "ok": True,
        "campaign_id": plan.campaign_id,
        "status": "done",
        "statuses": {},
        "applied": [],
        "failed": [],
        "blocked": [],
        "gated": [],
    }
    for idx, wid in enumerate(order):
        wp = by_id[wid]
        if wp.status == "applied":
            summary["statuses"][wid] = "applied"
            summary["applied"].append(wid)
            continue
        budget_reason = (runner._budget_stop_reason()
                         if hasattr(runner, "_budget_stop_reason") else "")
        if budget_reason:
            summary["budget"] = budget_reason
            detail = f"campaign budget exhausted ({budget_reason})"
            for rem_wid in order[idx:]:
                rem_wp = by_id[rem_wid]
                if rem_wp.status == "applied":
                    continue
                rem_wp.status = "paused"
                rem_wp.error = detail
                if hasattr(runner, "record_wp_budget_exhausted"):
                    runner.record_wp_budget_exhausted(rem_wp, detail)
                if runner.journal_hook is not None:
                    runner.journal_hook(plan, rem_wp, "failed")
                summary["statuses"][rem_wid] = rem_wp.status
            break
        missing = [dep for dep in wp.dependencies
                   if by_id[dep].status != "applied"]
        if missing:
            wp.status = "blocked"
            wp.error = ("a dependency failed or was not applied: "
                        + ", ".join(missing))
            if hasattr(runner, "record_wp_blocked"):
                runner.record_wp_blocked(wp, wp.error)
            if runner.journal_hook is not None:
                runner.journal_hook(plan, wp, "failed")
        else:
            res = runner.execute_wp(wp)
            if isinstance(res, dict) and res.get("budget"):
                summary["budget"] = str(res["budget"])
        summary["statuses"][wid] = wp.status
        if wp.status == "applied":
            summary["applied"].append(wid)
        elif wp.status == "failed":
            summary["failed"].append(wid)
        elif wp.status == "blocked":
            summary["blocked"].append(wid)
        elif wp.status == "gated":
            summary["gated"].append(wid)

    if hasattr(runner, "sync_verdict_states"):
        reverify_failed = runner.sync_verdict_states() or []
        for wid in reverify_failed:
            if wid in summary["applied"]:
                summary["applied"].remove(wid)
            if wid not in summary["failed"]:
                summary["failed"].append(wid)
            summary["statuses"][wid] = "failed"
    if summary.get("budget"):
        summary["ok"] = False
        summary["status"] = "budget_exhausted"
    elif summary["blocked"]:
        summary["ok"] = False
        summary["status"] = "blocked"
    elif summary["failed"]:
        summary["ok"] = False
        summary["status"] = "failed"
    # Deferred when a verdict store is wired: the canonical verdict alignment
    # in _campaign_execute decides ``ok``/status, and campaign_end is emitted
    # only after that alignment so a non-verified resume never emits a false
    # completion notification. Legacy store-less callers keep the old event.
    if event_cb is not None and getattr(runner, "verdict_store", None) is None:
        event_cb("campaign_end", None, summary)
    return summary


def _campaign_run_conflict(args, journal, exc) -> int:
    """Surface a concurrent campaign run as an actionable 409 conflict."""
    detail = str(getattr(exc, "detail", "") or exc)
    holder = dict(getattr(exc, "holder", {}) or {})
    payload = {
        "ok": False,
        "campaign_id": journal.campaign_id,
        "status": 409,
        "http_status": 409,
        "code": "campaign_run_conflict",
        "detail": detail,
        "holder": holder,
        "next": f"pdc campaign status {journal.campaign_id}",
    }
    print(f"campaign: {detail}", file=sys.stderr)
    if _campaign_json_out(args):
        _campaign_print_json(payload)
    return 2


def _campaign_execute(args, journal, *, resume: bool) -> int:
    from ..campaign_journal import CampaignRunConflict, campaign_run_lease
    root = _campaign_root(args)
    try:
        with campaign_run_lease(root, journal.campaign_id):
            return _campaign_execute_locked(args, journal, resume=resume)
    except CampaignRunConflict as exc:
        return _campaign_run_conflict(args, journal, exc)


def _campaign_execute_locked(args, journal, *, resume: bool) -> int:
    from ..campaign import (CampaignApprovalRequiredError, CampaignDAGError,
                            CampaignError, CampaignRunner,
                            build_agent_wp_executor, load_or_build_index)
    from ..campaign_journal import (CampaignJournalError,
                                    make_journal_event_callback,
                                    make_journal_hook, prepare_resume)

    root = _campaign_root(args)
    plan = journal.plan
    if plan is None:
        print(f"campaign: {journal.campaign_id} has no plan", file=sys.stderr)
        return 2

    # F-06: apply the planning profile (persisted at `campaign plan`) when the
    # user did not pass an explicit --profile override on run/resume.
    profile = _campaign_resolve_profile(args, journal)
    if profile:
        try:
            args.profile = profile
        except (AttributeError, TypeError):  # pragma: no cover - defensive
            pass

    allow_unsafe = bool(getattr(args, "allow_unsafe_self_edit", False))
    safety, guard_error = _campaign_self_hosting_result(root, allow_unsafe)
    if guard_error is not None:
        print(f"campaign: {guard_error}", file=sys.stderr)
        return 2
    if safety is not None and safety.warning and not _campaign_json_out(args):
        print(f"campaign: warning: {safety.warning}", file=sys.stderr)

    if not plan.approved:
        print(f"campaign: plan {journal.campaign_id} is not approved; run "
              f"`pdc campaign approve {journal.campaign_id}` first",
              file=sys.stderr)
        return 2

    recovered: dict = {}
    if resume:
        try:
            recovered = prepare_resume(journal)
        except (CampaignJournalError, OSError) as exc:
            print(f"campaign resume: could not prepare: {exc}", file=sys.stderr)
            return 2

    budget = journal.check_budget()
    if budget.exceeded:
        cfg, _code = _campaign_cfg(args)
        if cfg is not None:
            _campaign_notify(getattr(args, "channels", None), cfg, "budget_paused", {
                "campaign_id": journal.campaign_id,
                "reason": budget.reason,
                "cost_usd": journal.ledger.cost_usd,
                "max_cost": journal.ledger.max_cost,
                "elapsed_seconds": journal.ledger.elapsed_seconds,
                "max_minutes": journal.ledger.max_minutes,
            })
        print(f"campaign: paused; {budget.reason}", file=sys.stderr)
        from ..completion_verdict import exit_code_for
        return exit_code_for(_campaign_verdicts(journal)[0]["state"])
    if journal.status == "paused":
        if not resume:
            print(f"campaign: {journal.campaign_id} is paused; run "
                  f"`pdc campaign resume {journal.campaign_id}` to continue",
                  file=sys.stderr)
            from ..completion_verdict import exit_code_for
            code = exit_code_for(_campaign_verdicts(journal)[0]["state"])
            return code if code != 0 else 1
        journal.status = "pending"
    if journal.in_cooldown():
        import time as _time
        wait = max(0.0, journal.ledger.cooldown_until - _time.time())
        print(f"campaign: cooling down for {wait:.1f}s "
              f"({journal.ledger.resume_reason or 'rate limit'})",
              file=sys.stderr)
        return 1

    cfg, code = _campaign_cfg(args)
    if cfg is None:
        return code

    gate_hook, enforcer, repair_controller = _campaign_gate_stack(root, cfg)
    try:
        enforcer.enforce_local_profile("worker")
    except Exception as exc:  # GateError / HostedRoutingBlockedError
        print(f"campaign: {exc}", file=sys.stderr)
        return 2

    channels = getattr(args, "channels", None)
    journal_events = make_journal_event_callback(journal)
    alert_cb = _campaign_make_alert_callback(channels, cfg, journal)

    def event_cb(name: str, wp, data=None) -> None:
        if name == "campaign_end":
            # Both run and resume finalize here after elapsed time is charged.
            return
        journal_events(name, wp, data)
        if alert_cb is not None:
            alert_cb(name, wp, data)

    from ..campaign_cockpit import align_run_with_verdict, verdict_store
    from ..completion_verdict import CompletionVerdictError
    store = None
    store_error = ""
    try:
        store = verdict_store(root, journal.campaign_id)
    except CompletionVerdictError as exc:
        store_error = f"{type(exc).__name__}: {exc}"

    # --json owns stdout for its single closing object (DF-092): every
    # human/progress line the indexer, executor or agent loop prints during the
    # run must go to stderr, so the JSON document on stdout stays parseable.
    want_json = _campaign_json_out(args)
    _run_stdout = (contextlib.redirect_stdout(sys.stderr) if want_json
                   else contextlib.nullcontext())
    if store_error:
        summary = {
            "ok": False,
            "campaign_id": plan.campaign_id,
            "status": "failed",
            "statuses": {},
            "applied": [],
            "failed": [],
            "blocked": [],
            "gated": [],
            "verdict_error": store_error,
        }
        print(f"campaign: completion verdict store error: {store_error}",
              file=sys.stderr)
    else:
        # A prior completion belongs to an earlier execution. In particular,
        # resume may skip every WP and therefore emit no wp_start event.
        if journal.status == "completed":
            journal.status = "running"
            journal.save()
        with _run_stdout:
            index = load_or_build_index(root, cfg)
            wp_executor = build_agent_wp_executor(cfg, index=index)
            runner = CampaignRunner(
                plan,
                cfg=cfg,
                index=index,
                wp_executor=wp_executor,
                gate_hook=gate_hook,
                journal_hook=make_journal_hook(journal),
                event_callback=event_cb,
                repair_controller=repair_controller,
                max_repair_attempts=repair_controller.max_repair_attempts,
                run_test_commands=True,
                verdict_store=store,
            )

            import time as _time
            started = _time.monotonic()
            try:
                if resume:
                    summary = _campaign_resume_pending(runner, plan, event_cb)
                else:
                    summary = runner.run()
            except CampaignApprovalRequiredError as exc:
                print(f"campaign: {exc}", file=sys.stderr)
                return 2
            except CampaignDAGError as exc:
                print(f"campaign: invalid plan: {exc}", file=sys.stderr)
                return 2
            except CampaignError as exc:
                print(f"campaign: {exc}", file=sys.stderr)
                return 1
            finally:
                journal.add_elapsed(_time.monotonic() - started)
                try:
                    journal.save()
                except Exception:  # noqa: BLE001 - reporting follows either way
                    pass

    budget = journal.check_budget()
    if budget.exceeded and journal.status == "paused":
        print(f"campaign: paused; {budget.reason}", file=sys.stderr)
    verdict_payload, _verdict_rows = _campaign_verdicts(journal)
    paused = bool((summary or {}).get("paused")
                  or (journal.status == "paused"
                      and not budget.exceeded
                      and not (summary or {}).get("budget")))
    if alert_cb is not None and not paused:
        # Dispatch only for a canonical pass (or a budget alert). The
        # transport itself may modify files, so never reuse its input as the
        # returned verdict or publish a completed journal before it returns.
        try:
            alert_cb("campaign_end", None, {
                **summary, "ok": verdict_payload["verified"]})
        except Exception:  # noqa: BLE001
            pass
        verdict_payload, _verdict_rows = _campaign_verdicts(journal)
    align_run_with_verdict(summary, journal, verdict_payload, paused=paused)
    try:
        journal.save()
    except Exception:  # noqa: BLE001 - reporting follows either way
        pass
    report = _campaign_handoff_report(journal, verdict_payload)
    gates_enabled = gate_hook is not None
    if _campaign_json_out(args):
        payload = {
            "campaign_id": journal.campaign_id,
            "status": (summary or {}).get("status"),
            "ok": bool((summary or {}).get("ok")),
            "summary": summary or {},
            "report": report.to_dict(),
            "usage": report.to_dict().get("usage", {}),
            "verdict": verdict_payload,
            "journal_path": str(journal.path),
            "gates_enabled": gates_enabled,
            "max_repair_attempts": repair_controller.max_repair_attempts,
        }
        if resume:
            payload["recovered"] = recovered
        _campaign_print_json(payload)
    else:
        if resume:
            print(f"Resume: {len(recovered.get('resumed') or [])} resumed, "
                  f"{len(recovered.get('rolled_back') or [])} rolled back.")
        if not gates_enabled:
            print("campaign: review gates: no gate profile configured")
        _campaign_print_summary(summary or {}, journal)
        if verdict_payload.get("state"):
            print(f"Verdict: {verdict_payload['state']} "
                  f"(exit {verdict_payload['exit_code']}) "
                  f"-- {verdict_payload.get('reason', '')}")
        if safety is not None and safety.is_self_target:
            print("Self-host note: " + (
                "editable in-place edit allowed by --allow-unsafe-self-edit"
                if allow_unsafe and safety.is_editable_in_place
                else "running from outside the target tree"))
    # WP-9627: exit code always follows the canonical verdict contract for
    # all six states (Verified=0, Partial=2, Implemented=3, Blocked=4,
    # Budget exhausted=5, Failed=1). Only authoritative Verified exits 0.
    from ..completion_verdict import exit_code_for
    return exit_code_for(verdict_payload["state"])


def _campaign_cmd_run(args) -> int:
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    if not campaign_id:
        print("campaign run: a campaign_id is required", file=sys.stderr)
        return 2
    journal, code = _campaign_load_journal(_campaign_root(args), campaign_id)
    if journal is None:
        return code
    return _campaign_execute(args, journal, resume=False)


def _campaign_cmd_resume(args) -> int:
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    if not campaign_id:
        print("campaign resume: a campaign_id is required", file=sys.stderr)
        return 2
    journal, code = _campaign_load_journal(_campaign_root(args), campaign_id)
    if journal is None:
        return code
    return _campaign_execute(args, journal, resume=True)


# --------------------------------------------------------------------------- #
# status / list / report / self-check
# --------------------------------------------------------------------------- #

def _campaign_cmd_status(args) -> int:
    root = _campaign_root(args)
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    if not campaign_id:
        return _campaign_cmd_list(args)
    journal, code = _campaign_load_journal(root, campaign_id)
    if journal is None:
        return code
    payload = _campaign_status_payload(journal)
    if _campaign_json_out(args):
        _campaign_print_json(payload)
    else:
        _campaign_print_status(journal)
    verdict = payload.get("verdict") or {}
    if verdict.get("store_error"):
        from ..completion_verdict import exit_code_for
        return exit_code_for(verdict.get("state") or "Failed")
    return 0


def _campaign_cmd_list(args) -> int:
    from ..campaign_cockpit import list_payload
    rows = list_payload(_campaign_root(args))["campaigns"]
    if _campaign_json_out(args):
        _campaign_print_json({"campaigns": rows})
        return 0
    if not rows:
        print("No campaigns. Plan one with `pdc campaign plan \"GOAL\"`.")
        return 0
    for row in rows:
        verdict = row.get("verdict") or {}
        vstate = f" verdict={verdict['state']}" if verdict.get("state") else ""
        print(f"{row['campaign_id']:<28} {row['status']:<10} "
              f"{row.get('updated_at') or row.get('created_at', '')}{vstate}")
    return 0


def _campaign_review_packets(journal) -> dict:
    """Build one scrubbed review packet per applied/gated work package.

    Review packets are bounded and fully redacted by
    :mod:`pedacito.campaign_gates`, so a handoff report can carry the same
    evidence the gate saw without leaking secrets or unbounded diffs."""
    from ..campaign_gates import build_review_packet, classify_tier

    if journal.plan is None:
        return {}
    packets: dict = {}
    for wp in journal.plan.work_packages:
        if str(getattr(wp, "status", "") or "") not in ("applied", "gated"):
            continue
        # CAMPAIGN-03: a package that never actually changed any files has no
        # diff to review -- skip its packet instead of fabricating evidence.
        if not list(getattr(wp, "changed_files", None) or []):
            continue
        try:
            packet = build_review_packet(
                journal.project_root,
                wp=wp,
                checkpoint_id=str(getattr(wp, "checkpoint_id", "") or ""),
                tier=classify_tier(wp),
                test_output=str((wp.micro_facts or {}).get("_test_output")
                                or ""),
            )
        except Exception:  # noqa: BLE001 - a report never fails on evidence
            continue
        packets[wp.wp_id] = packet.to_dict()
    return packets


def _campaign_grounding(journal) -> dict:
    """B-18 / H5-13: the Source-Grounded Material Hallucination Gate verdict
    for the handoff report -- one grounding check per applied/gated work
    package, aggregated into a top-level ``grounding`` payload. Works for
    git and non-git campaigns alike (the check is deterministic, zero LLM)."""
    from ..campaign import verify_handoff_grounding

    plan = journal.plan
    statuses = {row["wp_id"]: row["status"] for row in _campaign_wp_rows(journal)}
    per_wp: dict = {}
    material = minor = 0
    findings: list = []
    if plan is not None:
        for wp in plan.work_packages:
            status = statuses.get(wp.wp_id) or str(getattr(wp, "status", "") or "")
            if status not in ("applied", "gated"):
                continue
            try:
                report = verify_handoff_grounding(wp, journal.project_root)
                data = report.to_dict()
            except Exception:  # noqa: BLE001 - a report never fails on evidence
                continue
            per_wp[wp.wp_id] = data
            material += int(data.get("material_count") or 0)
            minor += int(data.get("minor_count") or 0)
            for finding in data.get("findings") or []:
                entry = dict(finding)
                entry["wp_id"] = wp.wp_id
                findings.append(entry)
    ok = material == 0
    if not per_wp:
        summary = "no applied work packages to ground"
    elif ok:
        summary = (f"grounded: {len(per_wp)} work package(s) checked, "
                   "0 material findings"
                   + (f", {minor} minor" if minor else ""))
    else:
        summary = (f"{material} material finding(s) across {len(per_wp)} "
                   "work package(s); verify the flagged claims before "
                   "relying on this handoff")
    return {
        "ok": ok,
        "material_count": material,
        "minor_count": minor,
        "summary": summary,
        "findings": findings,
        "work_packages": per_wp,
    }


def _campaign_cmd_report(args) -> int:
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    if not campaign_id:
        print("campaign report: a campaign_id is required", file=sys.stderr)
        return 2
    journal, code = _campaign_load_journal(_campaign_root(args), campaign_id)
    if journal is None:
        return code
    report = _campaign_handoff_report(journal)
    packets = _campaign_review_packets(journal)
    grounding = _campaign_grounding(journal)
    verdict_payload, _verdict_rows = _campaign_verdicts(journal)
    if _campaign_json_out(args):
        payload = report.to_dict()
        payload["review_packets"] = packets
        payload["grounding"] = grounding
        payload["verdict"] = verdict_payload
        _campaign_print_json(payload)
    else:
        print(report.to_markdown())
        print(f"\nCompletion verdict: {verdict_payload['state']} "
              f"(exit {verdict_payload['exit_code']}) "
              f"-- {verdict_payload.get('reason', '')}")
        for row in verdict_payload["work_packages"]:
            print(f"  {row['wp_id']:<14} {row['state']} "
                  f"[{row['evidence']}]")
        print("\nGrounding check:")
        print(f"  {grounding['summary']}")
        for finding in grounding["findings"][:10]:
            print(f"  - [{finding.get('severity', '?')}] "
                  f"{finding.get('wp_id', '?')} {finding.get('kind', '?')}: "
                  f"{finding.get('claim', '')}")
        if grounding["material_count"]:
            print("  Material flags block auto-acceptance of this handoff; "
                  "verify the claims above before relying on them.")
        if packets:
            hits = sum(int(p.get("redaction_hits") or 0)
                       for p in packets.values())
            print(f"\nReview packets: {len(packets)} "
                  f"(redaction hits: {hits})")
    if verdict_payload.get("store_error"):
        from ..completion_verdict import exit_code_for
        return exit_code_for(verdict_payload.get("state") or "Failed")
    return 0


def _campaign_cmd_self_check(args) -> int:
    from ..campaign_journal import (
        SelfHostingGuardError,
        _active_package_dir,
        check_self_hosting_safety,
    )
    root = _campaign_root(args)
    try:
        result = check_self_hosting_safety(root, allow_unsafe_self_edit=False)
        error = ""
    except SelfHostingGuardError as exc:
        error = str(exc)
        try:
            result = check_self_hosting_safety(root, allow_unsafe_self_edit=True)
        except Exception:
            result = None
    active_pkg = (
        str(getattr(result, "active_package_path", "") or "").strip()
        if result is not None else ""
    ) or _active_package_dir()
    if result is not None:
        safe = bool(result.safe) and not error
        rec_cmd = str(getattr(result, "recommended_command", "") or "").strip()
        if not safe and not rec_cmd:
            _, _, sug = error.partition("Suggestion:")
            rec_cmd = sug.strip()
        if not safe and not rec_cmd:
            rec_cmd = (
                "run the campaign from an isolated builder venv or a separate "
                "git worktree, e.g. `git worktree add ../pedacito-build "
                "-b feature/self-host`, or `python -m venv .venv-builder && "
                ".venv-builder/bin/pip install .` and run from outside "
                "target_root"
            )
        if safe and not rec_cmd:
            rec_cmd = f"pdc campaign plan --root {result.target_root}"
        payload = {
            "target_root": result.target_root,
            "is_self_target": bool(result.is_self_target),
            "is_editable_in_place": bool(result.is_editable_in_place),
            "active_package_path": active_pkg,
            "safe": safe,
            "warning": str(result.warning or error),
            "recommended_command": rec_cmd,
        }
    else:
        _, _, sug = error.partition("Suggestion:")
        rec_cmd = sug.strip() or (
            "run the campaign from an isolated builder venv or a separate "
            "git worktree, e.g. `git worktree add ../pedacito-build "
            "-b feature/self-host`, or `python -m venv .venv-builder && "
            ".venv-builder/bin/pip install .` and run from outside "
            "target_root"
        )
        payload = {
            "target_root": str(root),
            "is_self_target": True,
            "is_editable_in_place": True,
            "active_package_path": active_pkg,
            "safe": False,
            "warning": error,
            "recommended_command": rec_cmd,
        }
    if _campaign_json_out(args):
        _campaign_print_json(payload)
    elif payload["safe"]:
        print(f"Self-hosting check: safe ({payload['target_root']})")
        if payload["warning"]:
            print(payload["warning"])
    else:
        print(f"Self-hosting check: UNSAFE ({payload['target_root']})",
              file=sys.stderr)
        if payload["warning"]:
            print(payload["warning"], file=sys.stderr)
        if payload["recommended_command"]:
            print(f"Suggested: {payload['recommended_command']}",
                  file=sys.stderr)
    return 0 if payload["safe"] else 1


# --------------------------------------------------------------------------- #
# operator actions (CLI-10): gate / pause / takeover / restore
# --------------------------------------------------------------------------- #

def _campaign_cockpit_error(exc, action: str) -> int:
    print(f"campaign {action}: {exc.detail}", file=sys.stderr)
    return 1 if getattr(exc, "status", 400) >= 500 else 2


def _campaign_cmd_gate(args) -> int:
    from ..campaign_cockpit import CockpitError, gate_campaign
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    wp_id = str(getattr(args, "wp_id", "") or "").strip()
    decision = str(getattr(args, "decision", "") or "").strip()
    if not campaign_id or not wp_id:
        print("campaign gate: campaign_id and wp_id are required",
              file=sys.stderr)
        return 2
    reason = str(getattr(args, "reason", "") or "").strip()
    try:
        result = gate_campaign(
            _campaign_root(args), campaign_id, wp_id, decision, reason=reason)
    except CockpitError as exc:
        return _campaign_cockpit_error(exc, "gate")
    if _campaign_json_out(args):
        _campaign_print_json(result)
    else:
        print(f"Campaign {result['campaign_id']} {result['wp_id']}: "
              f"{result['decision']} ({result['status']})")
    return 0


def _campaign_cmd_pause(args) -> int:
    from ..campaign_cockpit import CockpitError, pause_campaign
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    if not campaign_id:
        print("campaign pause: a campaign_id is required", file=sys.stderr)
        return 2
    try:
        result = pause_campaign(_campaign_root(args), campaign_id)
    except CockpitError as exc:
        return _campaign_cockpit_error(exc, "pause")
    if _campaign_json_out(args):
        _campaign_print_json(result)
    else:
        print(f"Campaign {result['campaign_id']} paused.")
    return 0


def _campaign_cmd_takeover(args) -> int:
    from ..campaign_cockpit import CockpitError, takeover_campaign
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    wp_id = str(getattr(args, "wp_id", "") or "").strip()
    if not campaign_id or not wp_id:
        print("campaign takeover: campaign_id and wp_id are required",
              file=sys.stderr)
        return 2
    try:
        result = takeover_campaign(_campaign_root(args), campaign_id, wp_id)
    except CockpitError as exc:
        return _campaign_cockpit_error(exc, "takeover")
    if _campaign_json_out(args):
        _campaign_print_json(result)
    else:
        print(f"Campaign {result['campaign_id']} paused; work package "
              f"{result['takeover_wp_id']} handed to the operator.")
    return 0


def _campaign_cmd_restore(args) -> int:
    from ..campaign_cockpit import CockpitError, restore_campaign_checkpoint
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    wp_id = str(getattr(args, "wp_id", "") or "").strip()
    if not campaign_id or not wp_id:
        print("campaign restore: campaign_id and wp_id are required",
              file=sys.stderr)
        return 2
    try:
        result = restore_campaign_checkpoint(
            _campaign_root(args), campaign_id, wp_id)
    except CockpitError as exc:
        return _campaign_cockpit_error(exc, "restore")
    if _campaign_json_out(args):
        _campaign_print_json(result)
    else:
        print(f"Campaign {result['campaign_id']} {result['wp_id']} restored "
              f"from checkpoint {result['checkpoint_id']} ({result['status']}).")
    return 0


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #

def _campaign_cmd_rescue(args) -> int:
    """`pdc campaign rescue ACTION [--spec FILE]` -- WP-9613 bounded workflow."""
    from .. import campaign_cockpit as cockpit
    from .. import hybrid_routing as rescue
    root = _campaign_root(args)
    cfg, code = _campaign_cfg(args)
    if cfg is None:
        return code
    params: dict = {}
    spec = getattr(args, "spec", None)
    if spec:
        try:
            raw = json.loads(Path(spec).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"campaign rescue: cannot read --spec {spec}: {exc}",
                  file=sys.stderr)
            return 2
        if not isinstance(raw, dict):
            print("campaign rescue: --spec must be a JSON object",
                  file=sys.stderr)
            return 2
        params.update(raw)
    for key in ("preview_id", "nonce", "consultation_id", "verify_command",
                "max_cost_usd", "model"):
        val = getattr(args, key, None)
        if val not in (None, ""):
            params[key] = val
    if getattr(args, "run_local", False):
        params["run_local"] = True
    action = str(getattr(args, "rescue_action", "") or "")
    try:
        out = cockpit.rescue_action(root, cfg, action, params)
    except cockpit.CockpitError as exc:
        if _campaign_json_out(args):
            _campaign_print_json({"ok": False, "status": "refused",
                                  "detail": exc.detail})
        else:
            print(f"campaign rescue: {exc.detail}", file=sys.stderr)
        return 2
    except rescue.RescueError as exc:
        payload = {"ok": False, "status": exc.kind,
                   "reasons": list(exc.reasons)}
        if _campaign_json_out(args):
            _campaign_print_json(payload)
        else:
            print("campaign rescue: " + ", ".join(exc.reasons or
                  (str(exc),)), file=sys.stderr)
        return 2
    if _campaign_json_out(args):
        _campaign_print_json(out)
    else:
        print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0 if out.get("ok", True) else 1


_CAMPAIGN_ACTIONS = {
    "plan": _campaign_cmd_plan,
    "approve": _campaign_cmd_approve,
    "run": _campaign_cmd_run,
    "resume": _campaign_cmd_resume,
    "status": _campaign_cmd_status,
    "list": _campaign_cmd_list,
    "report": _campaign_cmd_report,
    "self-check": _campaign_cmd_self_check,
    "gate": _campaign_cmd_gate,
    "pause": _campaign_cmd_pause,
    "takeover": _campaign_cmd_takeover,
    "restore": _campaign_cmd_restore,
    "rescue": _campaign_cmd_rescue,
}


def _cmd_campaign(args) -> int:
    """`pedacito campaign plan|approve|run|resume|status|list|report|self-check|gate|pause|takeover|restore`."""
    action = str(getattr(args, "campaign_action", "") or "").strip()
    handler = _CAMPAIGN_ACTIONS.get(action)
    if handler is None:
        print(f"campaign: unknown action {action!r}", file=sys.stderr)
        return 2
    return handler(args)
