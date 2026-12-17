"""Session controls shared by HTTP owners and terminal clients.

The owner admits work once, under the plane's idempotency lock. Clients keep
only the last *observed* snapshot; a conflict never silently rebases a command.
"""

from __future__ import annotations

import json
import re
import uuid

from .steering import CONTROL_EXTENDED_KINDS, ControlCommand


def snapshot(plane, *, cfg=None, progress=None, tokens=None, queued=0,
             branch="", checkpoint="", blockers=(), approvals=()):
    state = plane.snapshot()
    state.update(
        boundary="atomic operation" if state["in_flight"] else "safe step",
        progress=progress or {},
        context={"model": str(getattr(cfg, "model", "") or ""),
                 "profile": str(getattr(cfg, "active_profile", "") or ""),
                 "tokens": tokens or {}},
        queued=queued,
        pending_approvals=[a for a in state["approvals"] if a["status"] == "pending"]
        + [a for a in approvals if a],
        blockers=[str(b) for b in blockers if b],
        active_branch=state["active_branch"] or branch or "main",
        checkpoint_id=state["checkpoint_id"] or checkpoint,
    )
    return state


def submit(plane, sid, body, *, cfg, enqueue, cancel, retry, branch=None):
    """Called with the session slot locked. Queue admission can fail, in
    which case we must store a rejection, not a successful phantom enqueue."""
    cmd = ControlCommand.from_dict(body)
    if cmd.kind not in CONTROL_EXTENDED_KINDS:
        return 400, {"ok": False, "detail": "Unknown control command",
                     "allowed": list(CONTROL_EXTENDED_KINDS)}
    cmd.root_task_id = cmd.root_task_id or plane.root_task_id
    extra = {}
    fresh = False

    def admit(command):
        nonlocal fresh
        fresh = True
        data = command.payload
        if command.kind == "steer":
            if not getattr(cfg, "allow_steering", True):
                return "Steering is disabled"
            if not str(data.get("text") or data.get("note") or "").strip():
                return "A steering note is required"
        if command.kind == "queue_next":
            text = str(data.get("text") or data.get("prompt") or "").strip()
            if not text and not data.get("attachments"):
                return "A prompt is required"
            try:
                extra["item"] = enqueue({**data, "text": text})
            except ValueError as exc:
                return str(exc)
        if command.kind == "revise_hunk" and not (
                data.get("hunk_id") and "revised" in data and "base_revision" in data):
            return "Provide a hunk id, base revision and replacement"
        if command.kind == "branch":
            if not data.get("branch"):
                return "Provide a branch name"
            if branch:
                return branch(data)
        if command.kind == "retry":
            if plane.in_flight or plane.paused:
                return "Finish the current attempt before retrying"
            if data.get("route") or data.get("model") not in (
                    None, "", getattr(cfg, "model", "")):
                return "Select an available profile before retrying on that model"
            return retry(str(data.get("strategy") or "").strip())
        return ""

    result = plane.submit(cmd, expected_version=body.get("expected_version"), admit=admit)
    if fresh and result.ok and cmd.kind == "cancel":
        cancel()
    if fresh and result.ok and cmd.kind == "retry":
        plane.take_retries()
    return (200 if result.ok else 409), {
        "ok": result.ok, "session_id": sid, "status": result.status,
        "command_id": result.command_id, "detail": result.detail,
        "result": result.to_dict(), **extra}


def command(state, action, text="", *, command_id=""):
    """Construct a version-bound command from the CLI/TUI action syntax."""
    kind = action.replace("-", "_")
    text = text.strip()
    payload = {}
    if kind in ("steer", "queue_next"):
        if not text:
            raise ValueError(f"{action} requires a message")
        payload = {"text": text}
    elif kind == "retry":
        if not text:
            raise ValueError("retry requires an explicit strategy")
        payload = {"strategy": text, "model": state["context"]["model"],
                   "from_checkpoint": state["checkpoint_id"]}
    elif kind == "revise_hunk":
        parts = text.split(maxsplit=2)
        if len(parts) != 3:
            raise ValueError("revise-hunk HUNK_ID BASE_REVISION REPLACEMENT")
        payload = {"hunk_id": parts[0], "base_revision": int(parts[1]),
                   "revised": parts[2]}
        previous = state["hunks"].get(parts[0])
        if previous:
            payload.update(original=previous[-1]["revised"], file=previous[-1]["file"])
    elif kind == "branch":
        name, _, checkpoint = text.partition(" ")
        payload = {"branch": name, "checkpoint_id": checkpoint}
    elif kind == "compare":
        payload = {"attempts": [int(n) for n in text.split()]}
    elif kind == "update_criteria":
        payload = {"criteria": text.splitlines()}
    elif kind not in ("pause", "resume", "cancel"):
        raise ValueError(f"Unknown control action: {action}")
    return {"kind": kind, "command_id": command_id or uuid.uuid4().hex,
            "expected_version": state["version"], "attempt_id": state["attempt_id"],
            "root_task_id": state["root_task_id"], "revision": state["revision"],
            "payload": payload}


def remote(sid, body=None, *, state_dir=None):
    from .daemon import daemon_request
    if not re.fullmatch(r"[\w.-]{1,96}", sid, re.ASCII) or ".." in sid:
        raise ValueError("Invalid session id")
    return daemon_request("GET" if body is None else "POST",
                          f"/v1/sessions/{sid}/control", body,
                          state_dir=state_dir, timeout=3.0)


def describe(state):
    phase = "cancelled" if state["fenced"] else "paused" if state["paused"] else "ready"
    if phase == "ready" and state["in_flight"]:
        phase = "running"
    lines = [
        f"{phase} · {state['boundary']} · pending {len(state['pending'])} · "
        f"queued {state['queued']} · version {state['version']}",
        f"Branch {state['active_branch']} · checkpoint {state['checkpoint_id'] or '—'}"
        f" · attempt {state['attempt_id']} · criteria v{state['criteria_version']}",
    ]
    for key in ("progress", "context", "pending_approvals", "blockers",
                "criteria_diff", "attempts", "comparison", "hunks"):
        if state.get(key):
            lines.append(f"{key.replace('_', ' ').capitalize()}: "
                         + json.dumps(state[key], ensure_ascii=False, default=str))
    for row in sorted(state["commands"], key=lambda r: r["seq"])[-5:]:
        lines.append(f"{row['kind']} · {row['status']} · {row['detail']}")
    return "\n".join(lines)
