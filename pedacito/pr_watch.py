"""Post-PR auto-fix watcher (``pdc pr --watch``).

The watcher polls CI checks and review comments for one pull request with the
argv-only ``gh``/``glab`` CLIs, and when something actionable appears it cuts
an isolated git worktree, runs one bounded fix task inside it, and writes a
redacted proposal under ``.pedacito/pr_watch/<pr>/proposal_<id>.json``.

Hard safety contract:

* it **never** publishes a branch or force-updates a remote; it only stages
  work in the worktree and prints the exact commands a human can review;
* every subprocess is argv-only with ``shell=False``;
* CI/review text is scanned and redacted before it reaches a model or disk;
* the number of cycles and the spend are bounded (``--max-cycles``,
  ``--max-cost``);
* the watcher runs on the caller's thread (the CLI already owns it), so no
  ``SessionContext`` has to be re-bound in a background thread.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from . import ci_workflows as ci

__all__ = ["PrWatchError", "poll_pr", "watch_pr"]

_FAILURE_STATES = {
    "failure", "failed", "cancelled", "canceled", "timed_out", "timeout",
    "action_required", "startup_failure", "error", "stale",
}
_FAILURE_BUCKETS = {"fail", "failing", "failed"}
_ACTION_WORDS = (
    "fix", "must", "should", "please", "nit", "error", "bug", "broken",
    "regression", "change", "missing", "todo", "failing", "test",
)


class PrWatchError(ci.CiError):
    """The watcher could not resolve a PR or read its checks."""


def _gh_json(root: Path, *args: str) -> Any:
    proc = ci._run(["gh", *args], cwd=root)
    if proc.returncode != 0:
        raise PrWatchError(ci._output(proc)
                           or f"`gh {' '.join(args)}` failed")
    try:
        return json.loads(proc.stdout or "null")
    except ValueError as exc:
        raise PrWatchError(f"`gh` returned invalid JSON: {exc}") from exc


def _resolve_pr(root: Path) -> str:
    data = _gh_json(root, "pr", "view", "--json", "number")
    number = data.get("number") if isinstance(data, dict) else None
    if number in (None, ""):
        raise PrWatchError(
            "no pull request for the current branch; pass --pr NUMBER")
    return ci._safe_component(str(number), "pull request number")


def poll_pr(root: str | Path, pr: str) -> dict[str, Any]:
    """Read the PR's checks and review comments with ``gh`` (offline-safe)."""
    base = Path(root).expanduser().resolve()
    checks_raw = _gh_json(base, "pr", "checks", pr, "--json",
                          "name,state,bucket,link,description")
    view_raw = _gh_json(base, "pr", "view", pr, "--json",
                        "number,title,reviews,comments,state,url")
    checks = checks_raw if isinstance(checks_raw, list) else []
    view = view_raw if isinstance(view_raw, dict) else {}
    return {
        "pr": pr,
        "checks": checks,
        "reviews": view.get("reviews") or [],
        "comments": view.get("comments") or [],
        "title": view.get("title") or "",
        "url": view.get("url") or "",
        "state": view.get("state") or "",
    }


def _failed_checks(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    for check in checks:
        if not isinstance(check, dict):
            continue
        state = str(check.get("state") or "").strip().lower()
        bucket = str(check.get("bucket") or "").strip().lower()
        if state in _FAILURE_STATES or bucket in _FAILURE_BUCKETS:
            failures.append({
                "name": check.get("name") or "",
                "state": check.get("state") or "",
                "link": check.get("link") or "",
                "description": check.get("description") or "",
            })
    return failures


def _actionable_reviews(payload: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for review in payload.get("reviews") or []:
        if not isinstance(review, dict):
            continue
        state = str(review.get("state") or "").upper()
        body = str(review.get("body") or "").strip()
        if state == "CHANGES_REQUESTED":
            found.append({"kind": "review", "state": state,
                          "body": ci._bounded(body, 4000)})
        elif state == "COMMENTED" and body and _looks_actionable(body):
            found.append({"kind": "review", "state": state,
                          "body": ci._bounded(body, 4000)})
    for comment in payload.get("comments") or []:
        if not isinstance(comment, dict):
            continue
        body = str(comment.get("body") or "").strip()
        if body and _looks_actionable(body):
            found.append({"kind": "comment", "state": "COMMENTED",
                          "body": ci._bounded(body, 4000)})
    return found[:10]


def _looks_actionable(body: str) -> bool:
    lowered = body.lower()
    return any(word in lowered for word in _ACTION_WORDS)


def _default_fixer(root: Path, pr: str, reasons: list[dict[str, Any]], *,
                   max_cost: float = 0.0,
                   max_minutes: float = 15.0) -> dict[str, Any]:
    """Create a worktree, run one bounded fix, write a redacted proposal."""
    from . import worktree as worktree_mod

    name = f"pr-watch-{pr}"
    try:
        dest = worktree_mod.create(root, name, base="HEAD",
                                   dirty_policy="refuse")
    except worktree_mod.WorktreeError as exc:
        raise PrWatchError(str(exc)) from exc
    safe_reasons = ci.redact_obj(reasons, root)
    task = _fix_task(pr, safe_reasons)
    try:
        outcome = ci._default_agent_runner(
            dest, task, apply=True, max_minutes=max_minutes,
            max_cost=max_cost)
    except Exception as exc:
        outcome = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    diff = ci._worktree_diff(dest)
    proposal = ci.write_proposal(
        root, pr,
        {"action": "pr-watch", "pr": pr, "reasons": safe_reasons,
         "task": task, "runner": outcome, "worktree": str(dest),
         "branch": f"pedacito/{name}", "diff": diff,
         "pushed": False,
         "approval": {
             "required": True,
             "note": ("review this worktree, run the project's tests, then "
                      "commit and push yourself. Pedacito never pushes."),
             "review_commands": [
                 f"git -C {dest} status --short",
                 f"git -C {dest} diff",
             ],
         }},
        proposal_id=f"{int(time.time())}")
    return {
        "ok": bool(outcome.get("ok", True)),
        "worktree": str(dest),
        "branch": f"pedacito/{name}",
        "proposal": str(proposal),
        "diff": diff,
        "runner": outcome,
        "pushed": False,
    }


def _fix_task(pr: str, reasons: list[dict[str, Any]]) -> str:
    lines = [
        f"The pull request #{pr} has actionable CI or review findings.",
        "Make the smallest correct fix, keep public behaviour unchanged,",
        "and run the relevant tests. Do not push or force-push.",
        "",
        "Findings:",
    ]
    for reason in reasons:
        if reason.get("kind") == "check":
            lines.append(
                f"- CI check {reason.get('name')!r} is {reason.get('state')}: "
                f"{reason.get('description') or ''}".rstrip())
        else:
            lines.append(f"- {reason.get('kind')} {reason.get('state')}: "
                         f"{reason.get('body') or ''}")
    return "\n".join(lines)


def watch_pr(
    project: str | Path,
    *,
    pr: str | None = None,
    interval: float = 30.0,
    max_cycles: int = 20,
    max_cost: float = 0.0,
    once: bool = False,
    dry_run: bool = False,
    json_out: bool = False,
    poller: Callable[[str | Path, str], dict[str, Any]] | None = None,
    fixer: Callable[..., dict[str, Any]] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Poll one PR and stage bounded fixes for failures or review comments.

    ``once`` performs exactly one poll. ``dry_run`` records what it *would*
    fix without creating a worktree or running a model. The returned
    ``pushed`` flag is always False.
    """
    root = Path(project).expanduser().resolve()
    if not root.is_dir():
        raise PrWatchError(f"project root is not a directory: {root}")
    pr_ref = ci._safe_component(pr, "pull request number") if pr else _resolve_pr(root)
    poll = poller or poll_pr
    fix = fixer or _default_fixer
    cycles = 0
    proposals: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    actionable: list[dict[str, Any]] = []
    previous_signature: str | None = None
    limit = 1 if once else max(1, int(max_cycles))
    for cycle in range(1, limit + 1):
        cycles = cycle
        payload = poll(root, pr_ref)
        failures = _failed_checks(payload.get("checks") or [])
        actionable = _actionable_reviews(payload)
        reasons = ([{"kind": "check", **item} for item in failures]
                   + actionable)
        if not reasons:
            break
        signature = json.dumps(reasons, sort_keys=True, default=str)
        if signature == previous_signature:
            # The same finding again after a staged fix means the PR has not
            # re-run yet; stop instead of burning cycles and budget.
            break
        previous_signature = signature
        if dry_run:
            proposal = ci.write_proposal(
                root, pr_ref,
                {"action": "pr-watch", "pr": pr_ref, "reasons": reasons,
                 "task": _fix_task(pr_ref, reasons), "dry_run": True,
                 "pushed": False},
                proposal_id=f"{int(time.time())}-dry")
            proposals.append({"proposal": str(proposal), "dry_run": True,
                              "reasons": reasons})
            break
        try:
            result = fix(root, pr_ref, reasons, max_cost=max_cost)
        except PrWatchError as exc:
            proposals.append({"ok": False, "error": str(exc),
                              "reasons": reasons})
            break
        proposals.append(result)
        if not result.get("ok", True):
            break
        if once:
            break
        if cycle < limit:
            sleeper(max(0.0, float(interval)))
    return {
        "ok": all(item.get("ok", True) for item in proposals),
        "action": "pr-watch",
        "pr": pr_ref,
        "cycles": cycles,
        "failures": failures,
        "actionable_reviews": actionable,
        "proposals": proposals,
        "dry_run": bool(dry_run),
        "pushed": False,
        "notes": [
            "Pedacito never pushes or force-pushes; it stages fixes in an "
            "isolated worktree for human review.",
            "Review the proposal, run the tests, then commit and push "
            "yourself.",
        ],
    }
