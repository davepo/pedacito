"""User-command hooks: run your own program at well-defined moments.

    hooks = { post_edit = ["ruff format {file}"], pre_edit = ["./scripts/guard.sh"] }

Events: session_start, pre_task, post_task, pre_tool, post_tool, pre_edit,
post_edit, pre_run, post_run, pre_compact, post_compact, notification.

Protocol (no plugin ABI): the hook receives ONE JSON object on stdin
(`{"event", "cwd", ...event fields}`) and may answer on stdout with JSON:

    {"decision": "allow" | "deny", "message": "...", "context": "..."}

`pre_*` hooks can deny (a `deny` decision, or exit status 2 with the reason on
stderr); text a hook prints (the `context` field, or plain stdout) is fed back
to the model after `post_*` events. Hooks run as an argv -- never through a
shell -- in the project root, with the scrubbed environment, a timeout
(`hook_timeout`), and `{file}` / `{files}` placeholders expanded from the
event. A hook that fails or times out is a warning, not an error. Hooks from a
project's own `.pedacito.toml` only run after `pedacito trust` (config.py).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

from . import proc, safety

EVENTS = ("session_start", "pre_task", "post_task", "pre_tool", "post_tool",
          "pre_edit", "post_edit", "pre_run", "post_run", "pre_compact",
          "post_compact", "notification")


@dataclass
class HookResult:
    decision: str = "allow"        # allow | deny
    message: str = ""
    context: str = ""

    @property
    def denied(self) -> bool:
        return self.decision == "deny"


def _commands(cfg, event: str, root=None) -> list[str]:
    table = getattr(cfg, "hooks", None) or {}
    raw = table.get(event)
    out = ([raw] if isinstance(raw, str) else
           [str(c) for c in (raw or ()) if str(c).strip()])
    # Package hooks are data-only JSON, and require both an unchanged trust
    # pin and the explicit config opt-in in package_asset_paths.
    try:
        from . import packages as packages_mod
        roots = [None]
        if root is not None:
            roots.append(Path(root) / ".pedacito" / "packages")
        for package_root in roots:
            for asset in packages_mod.package_asset_paths(
                    "hooks", root=package_root, cfg=cfg):
                files = ([asset] if asset.is_file() else
                         sorted(asset.glob("*.json")) if asset.is_dir() else [])
                for path in files:
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    commands = data.get(event, []) if isinstance(data, dict) else []
                    if isinstance(commands, str):
                        out.append(commands)
                    elif isinstance(commands, list):
                        out.extend(str(command) for command in commands
                                   if str(command).strip())
    except (OSError, ValueError):
        pass
    return out


def _argv(command: str, payload: dict) -> list[str]:
    try:
        parts = proc.split_command(command)
    except ValueError:
        return []
    files = payload.get("files") or ([payload["file"]] if payload.get("file") else [])
    out: list[str] = []
    for p in parts:
        if p == "{files}":
            out.extend(files)
        else:
            out.append(p.replace("{file}", str(payload.get("file") or
                                               (files[0] if files else "")))
                        .replace("{event}", str(payload.get("event", ""))))
    return out


def has_hooks(cfg, event: str, root=None) -> bool:
    return bool(_commands(cfg, event, root))


def fire(cfg, root, event: str, **fields) -> HookResult:
    """Run every command registered for `event`; the first deny wins, and
    contexts are concatenated. Never raises."""
    result = HookResult()
    cmds = _commands(cfg, event, root)
    if not cmds:
        return result
    try:
        from . import policy as policy_mod
        decision = policy_mod.enforce(cfg, "hook", event, root=root)
    except Exception as exc:
        # FAIL CLOSED: a policy evaluation error refuses the hook, never runs it.
        return HookResult("deny",
                          f"denied by policy: policy evaluation error: {exc}")
    if decision is not None and decision.decision == "deny":
        return HookResult("deny",
                          f"denied by policy ({decision.matched_rule}): "
                          f"{decision.reason}")
    # A `taint:quarantined` `"ask"` must never be silently allowed (ARCH-05 /
    # WP-9001a): prompt the live broker, else fail closed.
    try:
        from . import security as security_mod
    except Exception:                 # pragma: no cover - import cycle guard
        security_mod = None
    if security_mod is not None:
        refusal = security_mod.resolve_quarantine_ask(decision, "hook", event)
        if refusal:
            return HookResult("deny", refusal)
    payload = {"event": event, "cwd": str(root), **fields}
    stdin = safety.redact(json.dumps(payload, default=str))
    timeout = max(1, int(getattr(cfg, "hook_timeout", 10) or 10))
    contexts: list[str] = []
    is_pre = event.startswith("pre_")
    for command in cmds:
        argv = _argv(command, payload)
        if not argv:
            if is_pre:
                # A pre-hook we cannot even parse must fail closed: the
                # protected operation is refused rather than run unguarded.
                return HookResult("deny",
                                  f"denied: could not parse pre-hook "
                                  f"`{safety.redact(command)}`")
            print(f"[hook] {event}: could not parse `{safety.redact(command)}`",
                  file=sys.stderr)
            continue
        try:
            rc, out, stopped, _el = proc.run(
                argv, cwd=Path(root), timeout=timeout, idle_timeout=0,
                max_output=4000, stdin_text=stdin,
                env=dict(safety.child_env(cfg), PEDACITO_EVENT=event))
        except Exception as e:              # a hook must never kill a run
            if is_pre:
                # FAIL CLOSED (W071): a pre-hook that fails to spawn must
                # refuse the protected operation, never allow it unguarded.
                return HookResult(
                    "deny",
                    f"denied: pre-hook `{safety.redact(command)}` failed to "
                    f"start ({safety.redact(str(e))})")
            print(f"[hook] {event}: `{safety.redact(command)}` failed "
                  f"({safety.redact(str(e))})", file=sys.stderr)
            continue
        if stopped:
            if is_pre:
                # FAIL CLOSED (W071): a pre-hook that times out (or is
                # otherwise stopped) must refuse the protected operation.
                return HookResult(
                    "deny",
                    f"denied: pre-hook `{safety.redact(command)}` stopped "
                    f"({stopped}) after {timeout}s")
            print(f"[hook] {event}: `{safety.redact(command)}` stopped ({stopped}) after "
                  f"{timeout}s", file=sys.stderr)
            continue
        text = safety.redact((out or "").strip())
        decision, message, context = "allow", "", ""
        if text.startswith("{") or text.endswith("}"):
            obj = None
            for candidate in (text, text.splitlines()[-1] if text else ""):
                try:
                    obj = json.loads(candidate)
                    break
                except ValueError:
                    continue
            if isinstance(obj, dict):
                decision = str(obj.get("decision") or "allow").lower()
                message = str(obj.get("message") or "")
                context = str(obj.get("context") or "")
                text = ""
        if rc == 2 and event.startswith("pre_"):
            decision, message = "deny", message or text or "denied by hook"
            text = ""
        elif rc not in (0, 2) and rc is not None:
            print(f"[hook] {event}: `{safety.redact(command)}` exited {rc}",
                  file=sys.stderr)
        if text and event.startswith("post_"):
            context = context or text
        if decision == "deny" and event.startswith("pre_"):
            return HookResult("deny", message or "denied by hook",
                              "\n".join(contexts))
        if context:
            contexts.append(context[:800])
    result.context = "\n".join(contexts)
    return result
