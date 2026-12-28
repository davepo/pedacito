"""`pedacito issue`: revision-bound Issue-to-PR workflow CLI adapter."""

from __future__ import annotations

import json
import sys
from pathlib import Path

__all__ = ["_cmd_issue"]


def _issue_root(args) -> Path:
    raw = getattr(args, "project", None) or "."
    return Path(str(raw)).expanduser().resolve()


def _json_out(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, default=str))


def _print_task(task: dict, *, json_out: bool) -> None:
    if json_out:
        _json_out(task)
        return
    if not isinstance(task, dict):
        print(str(task))
        return
    tid = task.get("task_id") or task.get("id") or ""
    print(f"Task: {tid}")
    if task.get("title"):
        print(f"Title: {task['title']}")
    print(f"Status: {task.get('status', '')}  Stage: {task.get('stage', '')}")
    print(f"Revision: {task.get('revision', '')}  "
          f"head: {str(task.get('head_sha', ''))[:12]}")
    if task.get("ci_classification") or task.get("ci_state"):
        print(f"CI: {task.get('ci_classification') or task.get('ci_state')}")
    if task.get("next_action"):
        print(f"Next: {task['next_action']}")
    if task.get("error"):
        print(f"Error: {task['error']}", file=sys.stderr)


def _read_optional_file(value) -> tuple[str | None, str]:
    if value is None:
        return None, ""
    try:
        p = Path(str(value)).expanduser()
        if p.is_file():
            return str(p), p.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    return None, str(value)


def _cmd_issue(args) -> int:
    """`pedacito issue`: online local implementation or durable offline workflow."""
    from .. import issue_workflow as iw

    root = _issue_root(args)
    json_out = bool(getattr(args, "json", False))
    offline = bool(getattr(args, "offline", False)
                   or getattr(args, "no_network", False))
    authority = bool(getattr(args, "authorize", False)
                     or getattr(args, "authority", False))

    # Standalone CI classification (text or local file; never network).
    classify_value = getattr(args, "classify_ci", None)
    if classify_value is not None:
        text = str(classify_value)
        try:
            p = Path(text).expanduser()
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
        cls = iw.classify_ci_state(text)
        payload = {"ok": True, "classification": cls, "ci_state": cls}
        if json_out:
            _json_out(payload)
        else:
            print(cls)
        return 0

    # Stale-approval-safe approval bound to revision + exact head_sha.
    approve_rev = getattr(args, "approve", None)
    if approve_rev is not None:
        task_id = (getattr(args, "resume", None)
                   or getattr(args, "ref", None)
                   or getattr(args, "task_id", None))
        # Tolerate `issue --approve TASK_ID REVITION` where argparse places
        # TASK_ID in --approve and the revision in the optional positional.
        ref_pos = getattr(args, "ref", None)
        try:
            rev_is_int = str(approve_rev).strip().lstrip("-").isdigit()
        except Exception:
            rev_is_int = False
        if not rev_is_int and ref_pos is not None:
            task_id = str(approve_rev)
            approve_rev = ref_pos
        if not task_id:
            tasks = iw.list_tasks(root)
            task_id = tasks[0]["task_id"] if tasks else ""
        if not task_id:
            err = {"ok": False, "stale": True,
                   "detail": "no issue workflow task to approve"}
            if json_out:
                _json_out(err)
            else:
                print(f"issue: {err['detail']}", file=sys.stderr)
            return 1
        head_sha = getattr(args, "head_sha", None)
        result = iw.approve(root, task_id, approve_rev, head_sha,
                            authority=authority)
        if json_out:
            _json_out(result)
        else:
            task = result.get("task") or {}
            _print_task({**task, "ok": result.get("ok")}, json_out=False)
            if not result.get("ok"):
                print(f"issue: {result.get('detail') or 'approval failed'}",
                      file=sys.stderr)
        return 0 if result.get("ok") else 1

    # Resume an interrupted task from disk (fresh process/client safe).
    resume_id = getattr(args, "resume", None)
    if resume_id:
        try:
            result = iw.resume_task(root, str(resume_id))
        except iw.IssueWorkflowError as exc:
            if json_out:
                _json_out({"ok": False, "error": str(exc), "detail": str(exc)})
            else:
                print(f"issue: {exc}", file=sys.stderr)
            return 1
        if json_out:
            _json_out(result)
        else:
            _print_task({**result, "next_action": result.get("next_action")},
                        json_out=False)
        return 0

    # Explicit remote mutations always require --authorize / --authority.
    if getattr(args, "push_branch", False) or getattr(args, "comment", None) is not None:
        task_id = (getattr(args, "ref", None)
                   or getattr(args, "resume", None)
                   or getattr(args, "task_id", None))
        if not task_id:
            err = {"ok": False, "requires_authority": not authority,
                   "error": "a task id is required"}
            if json_out:
                _json_out(err)
            else:
                print(f"issue: {err['error']}", file=sys.stderr)
            return 1
        if getattr(args, "push_branch", False):
            result = iw.push_remote(root, str(task_id), authority=authority)
        else:
            result = iw.comment_remote(root, str(task_id),
                                       body=str(getattr(args, "comment", "") or ""),
                                       authority=authority)
        if json_out:
            _json_out(result)
        else:
            task = result.get("task") or {}
            _print_task(task, json_out=False)
            if not result.get("ok"):
                print(f"issue: {result.get('error') or result.get('detail')}",
                      file=sys.stderr)
        return 0 if result.get("ok") else 1

    brief = getattr(args, "brief", None)
    patch_arg = getattr(args, "patch", None)
    interrupt_after_review = bool(
        getattr(args, "interrupt_after_review", False))

    if offline or brief or patch_arg:
        ref = getattr(args, "ref", None)
        patch_path, patch_text = _read_optional_file(patch_arg)
        check_cmd = getattr(args, "verify_cmd", None)
        try:
            result = iw.run_offline_workflow(
                root, ref if ref else None,
                brief=brief,
                title=str(getattr(args, "title", None) or ""),
                patch=patch_text if patch_arg else None,
                patch_path=patch_path,
                apply_patch=bool(getattr(args, "apply", False))
                and not bool(getattr(args, "dry_run", False)),
                check_cmd=check_cmd,
                base=getattr(args, "base", None),
                interrupt_after_review=interrupt_after_review,
            )
        except iw.IssueWorkflowError as exc:
            if json_out:
                _json_out({"ok": False, "error": str(exc), "detail": str(exc)})
            else:
                print(f"issue: {exc}", file=sys.stderr)
            return 1
        if json_out:
            _json_out(result)
        else:
            _print_task(result, json_out=False)
        return 0 if result.get("ok", True) else 1

    # Preserve the existing bounded online implementation path.
    from .. import ci_workflows
    from . import cmd_ops
    runner = None
    if getattr(args, "no_model", False):
        def runner(*_a, **_kw):  # noqa: ANN001 - local sentinel
            return {"ok": True, "skipped": True}
    writes = (bool(getattr(args, "apply", False))
              and not bool(getattr(args, "dry_run", False))
              and not bool(getattr(args, "no_model", False)))
    if writes and not cmd_ops._ci_sandbox_gate(args, writes=True):
        return 2
    ref = getattr(args, "ref", None)
    if not ref:
        msg = "issue: an issue reference is required (or use --resume/--brief)"
        if json_out:
            _json_out({"ok": False, "error": msg, "detail": msg})
        else:
            print(msg, file=sys.stderr)
        return 2
    try:
        result = ci_workflows.run_issue_to_pr(
            root, ref,
            apply=bool(getattr(args, "apply", False)),
            branch=getattr(args, "branch", None),
            draft=bool(getattr(args, "draft", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            json_out=json_out, runner=runner)
    except ci_workflows.CiError as exc:
        if json_out:
            _json_out({"ok": False, "error": str(exc), "detail": str(exc)})
        else:
            print(f"issue: {exc}", file=sys.stderr)
        return 1
    cmd_ops._print_ci_result(result, json_out=json_out)
    return 0 if result.get("ok") else 1
