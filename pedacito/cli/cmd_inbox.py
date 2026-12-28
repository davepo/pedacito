"""CLI handlers for the Unified Project Inbox, supervision and compare (WP-9902B)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .common import _light_config


def _root_from_args(args) -> Path:
    raw = (getattr(args, "root", None)
           or getattr(args, "project", None)
           or getattr(args, "project_root", None))
    return Path(str(raw)).expanduser().resolve() if raw else Path(".").resolve()


def _json_flag(args) -> bool:
    return bool(getattr(args, "json", False))


def _out(args, payload, human: str = "") -> None:
    if _json_flag(args):
        print(json.dumps(payload, ensure_ascii=False, default=str))
    else:
        print(human or json.dumps(payload, ensure_ascii=False, indent=2,
                                  default=str))


def _error(args, detail: str, code: int = 1, **extra) -> int:
    payload = {"ok": False, "detail": str(detail or "error"), **extra}
    if _json_flag(args):
        print(json.dumps(payload, ensure_ascii=False, default=str))
    else:
        print(f"error: {detail}", file=sys.stderr)
    return code


def _target_text(args) -> str:
    target = str(getattr(args, "target", "") or "").strip()
    extra = str(getattr(args, "extra", "") or "").strip()
    if target and extra:
        return target, extra
    return target, ""


def _inbox_human(snap: dict) -> str:
    counts = snap.get("counts") or {}
    lines = [
        f"Project inbox: {snap.get('root') or ''}",
        "  " + " · ".join(f"{k}={v}" for k, v in counts.items()),
    ]
    groups = snap.get("groups") or []
    if not groups:
        lines.append("  (empty)")
    for group in groups:
        lines.append(f"[{group.get('label') or 'Unfiled'}] "
                     f"({group.get('count', 0)})")
        for item in (group.get("items") or [])[:20]:
            lines.append(f"  - {item.get('id')}  {item.get('title')}  "
                         f"{item.get('summary')}")
    reqs = snap.get("requirements") or []
    if reqs:
        lines.append("Requirements:")
        for r in reqs:
            lines.append(f"  - {r.get('requirement_id')}: {r.get('status')} "
                         f"{r.get('summary')}")
    return "\n".join(lines)


def _cmd_inbox(args) -> int:
    """`pedacito inbox list|show|locate|revise|resume` (unified Project Inbox)."""
    from .. import inbox

    root = _root_from_args(args)
    action = str(getattr(args, "action", "list") or "list").strip().lower()
    target, extra = _target_text(args)
    json_out = _json_flag(args)

    if action in ("list", "ls", "snapshot"):
        folder = getattr(args, "folder", None)
        payload = inbox.snapshot(
            root, folder=folder,
            group_by=str(getattr(args, "group_by", "folder") or "folder"))
        _out(args, payload, _inbox_human(payload))
        return 0

    if action == "show":
        item_id = str(getattr(args, "item_id", "") or target or "").strip()
        kind = str(getattr(args, "kind", "") or "").strip()
        review_id = str(getattr(args, "review_id", "") or "").strip()
        session_id = str(getattr(args, "session_id", "") or "").strip()
        requirement_id = str(getattr(args, "requirement_id", "") or "").strip()
        rel = str(getattr(args, "rel", "") or "").strip()
        if target and not item_id:
            if target.upper().startswith("R") and target[1:].isdigit():
                requirement_id = requirement_id or target
            elif target.startswith("rev_"):
                review_id = review_id or target
            elif target.startswith("ses_"):
                session_id = session_id or target
            else:
                item_id = target
        if not item_id and not review_id and not requirement_id and not session_id:
            return _error(args, "inbox show needs an item id, --review, "
                                "--requirement or --session", 2)
        if target.startswith("approval:") and not review_id:
            parts = target.split(":")
            if len(parts) >= 3:
                session_id = session_id or parts[1]
                review_id = review_id or parts[2]
            item_id = target
        payload = inbox.detail(
            root, item_id=item_id, kind=kind, review_id=review_id,
            session_id=session_id, requirement_id=requirement_id, rel=rel)
        if not payload.get("ok"):
            if json_out:
                print(json.dumps(payload, ensure_ascii=False, default=str))
            else:
                print(f"inbox show: {payload.get('detail') or 'not found'}",
                      file=sys.stderr)
            return 1
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(f"{payload.get('kind')}: {payload.get('item_id')}")
            if payload.get("summary"):
                print(payload.get("summary"))
            if payload.get("diff"):
                print(payload.get("diff"))
            elif payload.get("files"):
                for f in payload.get("files") or []:
                    print(f.get("diff") or f.get("rel") or "")
            if payload.get("logs"):
                print(f"logs: {len(payload.get('logs') or [])} record(s)")
            if payload.get("events"):
                print(f"events: {len(payload.get('events') or [])} record(s)")
        return 0

    if action == "locate":
        requirement_id = str(getattr(args, "requirement_id", "")
                             or getattr(args, "clause", "") or "").strip()
        review_id = str(getattr(args, "review_id", "") or "").strip()
        session_id = str(getattr(args, "session_id", "") or "").strip()
        if target:
            if target.startswith("rev_"):
                review_id = review_id or target
            elif target.startswith("ses_"):
                session_id = session_id or target
            elif not requirement_id:
                requirement_id = target
        if not (requirement_id or review_id or session_id):
            return _error(args, "inbox locate needs --requirement, "
                                "--session, --review or a target", 2)
        payload = inbox.locate(
            root, requirement_id=requirement_id, review_id=review_id,
            session_id=session_id)
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            if not payload.get("found"):
                print("requirement not found")
            else:
                print(f"found {payload.get('match_count')} match(es)")
                for m in payload.get("matches") or []:
                    print(f"  - {m.get('kind')}: "
                          f"{m.get('requirement_id') or m.get('review_id') or m.get('session_id')} "
                          f"{m.get('summary') or m.get('title') or ''}")
                if payload.get("detail_ref"):
                    print(f"detail: {payload['detail_ref'].get('endpoint')} "
                          f"{payload['detail_ref'].get('query')}")
        return 0

    if action == "revise":
        review_id = str(getattr(args, "review_id", "")
                        or getattr(args, "item_id", "") or "").strip()
        session_id = str(getattr(args, "session_id", "") or "").strip()
        if target and not review_id:
            if target.startswith("approval:"):
                parts = target.split(":")
                if len(parts) >= 3:
                    session_id = session_id or parts[1]
                    review_id = parts[2]
            else:
                review_id = target
        if not review_id:
            return _error(args, "inbox revise needs --review or a target review id", 2)
        replacement = getattr(args, "replacement", None)
        text = getattr(args, "text", None)
        repl = replacement if replacement not in (None, "") else (text or "")
        hunk_index = getattr(args, "hunk_index", None)
        hunk_val = getattr(args, "hunk", None)
        if hunk_index is None and hunk_val not in (None, ""):
            try:
                hunk_index = int(hunk_val)
            except (TypeError, ValueError):
                hunk_index = None
        hunk_id = str(getattr(args, "hunk_id", "") or "").strip()
        if hunk_id.isdigit() and hunk_index is None:
            hunk_index = int(hunk_id)
            hunk_id = ""
        if not hunk_id and isinstance(hunk_val, str) and not hunk_val.isdigit():
            hunk_id = hunk_val
        payload = inbox.revise_hunk(
            root, review_id, session_id=session_id,
            hunk_id=hunk_id, rel=str(getattr(args, "rel", "") or ""),
            hunk_index=hunk_index, replacement=repl,
            base_revision=getattr(args, "base_revision", None))
        if not payload.get("ok"):
            return _error(args, payload.get("detail") or "revision failed", 1,
                          **{k: v for k, v in payload.items() if k not in ("ok", "detail")})
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(f"revised {payload.get('review_id')} "
                  f"hunk {payload.get('hunk_index')} -> revision "
                  f"{payload.get('revision')}")
        return 0

    if action == "resume":
        session_id = str(getattr(args, "session_id", "") or "").strip()
        requirement_id = str(getattr(args, "requirement_id", "")
                             or getattr(args, "clause", "") or "").strip()
        review_id = str(getattr(args, "review_id", "") or "").strip()
        item_id = str(getattr(args, "item_id", "") or "").strip()
        if target:
            if target.startswith("ses_"):
                session_id = session_id or target
            elif target.startswith("rev_"):
                review_id = review_id or target
            elif target.upper().startswith("R") and target[1:].isdigit():
                requirement_id = requirement_id or target
            else:
                item_id = item_id or target
        payload = inbox.resume(
            root, session_id=session_id, requirement_id=requirement_id,
            review_id=review_id, item_id=item_id)
        if not payload.get("ok"):
            return _error(args, payload.get("detail") or "nothing to resume", 1)
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(f"resume descriptor for {payload.get('session_id') or '(session)'}")
            print(f"  mode: {payload.get('mode')}  side effects: 0")
            print(f"  task: {payload.get('task') or ''}")
            for step in payload.get("next_steps") or []:
                print(f"  - {step}")
        return 0

    return _error(args, f"unknown inbox action {action!r}", 2)


def _supervision_store_path(args):
    raw = getattr(args, "state_dir", None)
    if raw:
        return Path(str(raw)).expanduser().resolve() / "observe.json"
    return None


def _cmd_supervision(args) -> int:
    """`pedacito supervision status|mode|promote|observe|log` (attention-preserving)."""
    from .. import supervision

    root = _root_from_args(args)
    action = str(getattr(args, "action", "status") or "status").strip().lower()
    target, value = _target_text(args)
    trigger = str(getattr(args, "trigger_id", "") or "").strip()
    kind = str(getattr(args, "kind", "") or "").strip()
    mode = str(getattr(args, "set_mode", "")
               or getattr(args, "mode", "") or value or "").strip().lower()
    store_path = _supervision_store_path(args)
    json_out = _json_flag(args)
    limit = getattr(args, "limit", 50)
    if action in ("observe-log", "observe_log"):
        action = "log"

    if getattr(args, "clear", False) or action == "clear":
        payload = supervision.clear_observe_log(store_path=store_path)
        if action == "clear":
            _out(args, payload, f"cleared {payload.get('cleared', 0)} observe record(s)")
            return 0
        # clear + show status
    if action in ("log", "observe", "list", "records", "observe-log"):
        rows = supervision.observe_log(
            trigger_id=trigger or (target if target not in
                                   (supervision.OBSERVE_MODE, supervision.ACTIVE_MODE)
                                   else ""),
            trigger_kind=kind, limit=limit, store_path=store_path)
        status = supervision.supervision_status(
            root=root, trigger_id=trigger or target, observe_limit=limit,
            store_path=store_path)
        payload = {
            "ok": True,
            "records": rows,
            "observe_log": rows,
            "entries": rows,
            "count": len(rows),
            "status": status,
        }
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            if not rows:
                print("no observe-mode records")
            for r in rows:
                print(f"{r.get('observe_id')}  {r.get('trigger_id')}  "
                      f"{r.get('task') or r.get('proposed_action')}")
        return 0

    if action == "promote":
        trig = trigger or (target if target not in
                           (supervision.OBSERVE_MODE, supervision.ACTIVE_MODE)
                           else "*")
        if not trigger and target in (supervision.OBSERVE_MODE,
                                      supervision.ACTIVE_MODE) and value:
            trig = value
        if not trig:
            trig = "*"
        payload = supervision.promote_trigger(
            trig, kind=kind, root=root, store_path=store_path)
        if not payload.get("ok"):
            return _error(args, payload.get("detail") or "promotion failed", 2)
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(f"promoted {payload.get('trigger_id')} -> {payload.get('mode')}")
        return 0

    if action in ("demote", "mode", "set-mode", "set_mode"):
        if action == "demote":
            mode = supervision.OBSERVE_MODE
        trig = trigger or target
        if not mode:
            # `supervision mode observe` sets the global default mode.
            if trig in (supervision.OBSERVE_MODE, supervision.ACTIVE_MODE):
                mode, trig = trig, ""
            else:
                mode = supervision.OBSERVE_MODE
        if not trig:
            trig = "*"
        payload = supervision.set_trigger_mode(
            trig, mode or supervision.OBSERVE_MODE, kind=kind,
            root=root, store_path=store_path)
        if not payload.get("ok"):
            return _error(args, payload.get("detail") or "mode update failed", 2)
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(f"{payload.get('trigger_id') or '*'} mode = "
                  f"{payload.get('mode')}")
        return 0

    # default: status
    payload = supervision.supervision_status(
        root=root, trigger_id=trigger or target, observe_limit=limit,
        store_path=store_path)
    if json_out:
        print(json.dumps(payload, ensure_ascii=False, default=str))
    else:
        print(f"supervision: default_mode={payload.get('default_mode')} "
              f"active_triggers={len(payload.get('active_triggers') or [])} "
              f"observed={payload.get('observe_count')}")
        for trig in payload.get("active_triggers") or []:
            print(f"  promoted: {trig}")
    return 0


def _parse_attempt_specs(args):
    raw = str(getattr(args, "attempts_json", "") or "").strip()
    if raw:
        try:
            if raw.startswith("[") or raw.startswith("{"):
                data = json.loads(raw)
            else:
                path = Path(raw).expanduser()
                data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid attempt spec: {exc}") from exc
        if isinstance(data, dict) and "attempts" in data:
            data = data["attempts"]
        return data
    models = [str(m) for m in (getattr(args, "model", None) or []) if str(m).strip()]
    count = int(getattr(args, "count", 0) or 0)
    if models or count:
        return {
            "attempts": None,
            "models": models or None,
            "count": count or len(models),
        }
    return None


def _compare_ids(args):
    target, extra = _target_text(args)
    compare_id = str(getattr(args, "compare_id", "") or "").strip()
    attempt_id = str(getattr(args, "attempt_id", "") or "").strip()
    if target and extra:
        compare_id = compare_id or target
        attempt_id = attempt_id or extra
    elif target:
        if compare_id and not attempt_id:
            attempt_id = target
        elif not compare_id:
            if attempt_id:
                compare_id = target
            else:
                compare_id = target
    return compare_id, attempt_id


def _compare_human(payload: dict) -> str:
    if "side_by_side" in payload:
        lines = [
            f"compare {payload.get('compare_id')} "
            f"(combined max spend ${float(payload.get('combined_max_spend_usd') or 0):.4f} "
            f"BEFORE dispatch; actual ${float(payload.get('combined_cost_usd') or 0):.4f})",
        ]
        for row in payload.get("side_by_side") or []:
            tests = row.get("tests_passed")
            test_s = "pass" if tests is True else "fail" if tests is False else "n/a"
            lines.append(
                f"  {row.get('attempt_id')} ({row.get('model') or '-'})  "
                f"{row.get('status')}  cost=${float(row.get('cost_usd') or 0):.4f}"
                f"/${float(row.get('max_cost_usd') or 0):.4f}  tests={test_s}  "
                f"interventions={row.get('interventions')}  "
                f"files={','.join(row.get('changed_files') or [])}")
        return "\n".join(lines)
    if payload.get("preview"):
        prev = payload["preview"]
        lines = [
            f"preview: {prev.get('attempt_count')} attempt(s), "
            f"combined max spend BEFORE dispatch: "
            f"${float(prev.get('combined_max_spend_usd') or 0):.4f}",
        ]
        for att in prev.get("attempts") or []:
            lines.append(f"  {att.get('attempt_id')}: max "
                         f"${float(att.get('ceiling_usd') or 0):.4f}")
        return "\n".join(lines)
    if payload.get("comparisons") is not None:
        rows = payload.get("comparisons") or []
        if not rows:
            return "no attempt comparisons"
        return "\n".join(
            f"{r.get('compare_id')}  {r.get('status')}  "
            f"attempts={r.get('attempt_count')}  "
            f"max=${float(r.get('combined_max_spend_usd') or 0):.4f}  "
            f"{r.get('task') or ''}" for r in rows)
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


def _cmd_compare(args) -> int:
    """`pedacito compare preview|run|status|select|integrate` (isolated attempts)."""
    from .. import attempt_compare as ac

    root = _root_from_args(args)
    action = str(getattr(args, "action", "status") or "status").strip().lower()
    if action in ("dispatch", "dispatch-run"):
        action = "run"
    if action == "list":
        action = "status"
    target, extra = _target_text(args)
    json_out = _json_flag(args)
    try:
        cfg = _light_config(args)
    except Exception:
        cfg = None
    task = str(getattr(args, "task", "") or "").strip()
    max_cost = getattr(args, "max_cost_per_attempt", None)
    max_combined = getattr(args, "max_combined_usd", None)
    try:
        spec_data = _parse_attempt_specs(args)
    except ValueError as exc:
        return _error(args, str(exc), 2)
    attempts = None
    count = int(getattr(args, "count", 0) or 0)
    models = None
    if isinstance(spec_data, dict) and "attempts" in spec_data:
        attempts = spec_data.get("attempts")
        count = int(spec_data.get("count") or 0)
        models = spec_data.get("models")
    else:
        attempts = spec_data

    if action == "preview":
        payload = ac.preview_attempts(
            root, attempts, cfg=cfg, task=task,
            max_cost_per_attempt=max_cost, max_combined_usd=max_combined,
            count=count, models=models)
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(_compare_human({"preview": payload}))
        return 0 if payload.get("within_budget", True) else 1

    if action == "run":
        payload = ac.run_compare(
            root, attempts, task=task, cfg=cfg,
            max_cost_per_attempt=max_cost, max_combined_usd=max_combined,
            count=count, models=models,
            compare_id=str(getattr(args, "compare_id", "") or ""))
        if not payload.get("ok"):
            return _error(args, payload.get("detail") or "comparison failed", 1,
                          **{k: v for k, v in payload.items()
                             if k not in ("ok", "detail")})
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(_compare_human(payload))
        return 0

    if action == "status":
        compare_id = str(getattr(args, "compare_id", "") or target or "").strip()
        payload = ac.compare_status(root, compare_id)
        if not payload.get("ok"):
            return _error(args, payload.get("detail") or "not found", 1)
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(_compare_human(payload))
        return 0

    if action == "select":
        compare_id, attempt_id = _compare_ids(args)
        if not compare_id or not attempt_id:
            return _error(args, "compare select needs COMPARE_ID and ATTEMPT_ID "
                                "(or --compare-id/--attempt-id)", 2)
        payload = ac.select_winner(
            root, compare_id, attempt_id,
            note=str(getattr(args, "note", "") or ""))
        if not payload.get("ok"):
            return _error(args, payload.get("detail") or "select failed", 1)
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(f"selected winner {payload.get('selected_attempt_id')} "
                  f"for {payload.get('compare_id')}")
        return 0

    if action == "integrate":
        compare_id, attempt_id = _compare_ids(args)
        if not compare_id:
            return _error(args, "compare integrate needs COMPARE_ID", 2)
        verify = not bool(getattr(args, "no_verify", False))
        payload = ac.integrate(
            root, compare_id, attempt_id,
            apply=bool(getattr(args, "apply", False)),
            verify=verify,
            verify_command=(getattr(args, "verify_command", "") or None),
            note=str(getattr(args, "note", "") or ""))
        if json_out:
            print(json.dumps(payload, ensure_ascii=False, default=str))
        else:
            print(f"integrate {payload.get('integration_id')} "
                  f"{payload.get('attempt_id')}: {payload.get('status')} "
                  f"verified={payload.get('verified')} applied={payload.get('applied')}")
            if payload.get("detail"):
                print(payload["detail"])
        return 0 if payload.get("ok") else 1

    return _error(args, f"unknown compare action {action!r}", 2)
