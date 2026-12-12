"""MCP tool adapters: tool_mcp, tool_mcp_call and tool_mcp_code."""

from __future__ import annotations

import json

from .. import safety, security

from ._common import (
    _as_int as _as_int,
    _as_text as _as_text,
    _pkg_call as _pkg_call,
    _rel_or_abs as _rel_or_abs,
    _root_rel as _root_rel,
)


def tool_mcp(index, cfg, symbol: str = "", content: str = "") -> str:
    """Invoke one opt-in MCP tool/prompt/resource, or list the catalog."""
    if not getattr(cfg, "allow_mcp", False):
        return "ERROR: MCP is disabled (config allow_mcp = false)."
    from .. import mcp
    target = _as_text(symbol).strip()
    policy_err = _pkg_call("_policy_denied", cfg, "mcp", target or "mcp",
                                root=getattr(index, "root", None))
    if policy_err:
        return policy_err
    args = {}
    raw = _as_text(content).strip()
    if raw:
        try:
            args = json.loads(raw)
        except ValueError as e:
            return f"ERROR: mcp content must be a JSON object ({e})."
        if not isinstance(args, dict):
            return "ERROR: mcp content must be a JSON object."
    # WP-9009 (ARCH-21): the legacy catalog path routes an actual tool call
    # through the permission broker + risk annotation + taint marking, exactly
    # like the named-server `tool_mcp_call` path (a bare listing is read-only).
    if target and not target.startswith(("prompt:", "resource:")):
        try:
            server_name = target.split("/", 1)[0]
            tool_name = target.rsplit("/", 1)[-1]
            risk = mcp.tool_risk(server_name, tool_name, cfg)
        except Exception:
            risk = ""
        allowed, _msg = security.request_permission(
            category=security.CAT_MCP_TOOL,
            action_summary=f"Run MCP tool {target}",
            detail=json.dumps({"target": target, "arguments": args},
                              ensure_ascii=True)[:4000],
            risk_level=risk or "medium",
            reason=f"MCP tool '{target}' (legacy catalog)",
            key=target,
            setting_key="allow_mcp")
        if not allowed:
            return security.MCP_DENIED_MESSAGE
    result = mcp.call(cfg, target, args)
    if target and not result.startswith("ERROR"):
        try:
            from .. import taint
            taint.mark_from_text("mcp", target, result)
        except Exception:
            pass
    return result


def tool_mcp_call(index, cfg, server: str, tool_name: str,
                  arguments, timeout=None) -> str:
    """Invoke one tool of a NAMED MCP server ([mcp_servers.<name>]).

    Named-server gate: a server whose table does not set `trusted = true` goes
    through the human Permission Broker (category `mcp_tool`) before anything
    starts or runs; a denial (or nobody to ask) answers with the fixed
    redirect text so the model pivots back to local tools. Trusted servers
    run directly. The result is token-bounded by `cfg.max_read_tokens` inside
    mcp.call_mcp_tool. `timeout` (seconds, optional) overrides `cfg.mcp_timeout`
    for this one call -- the codemode path passes the remaining snippet budget."""
    from .. import mcp
    if not getattr(cfg, "enable_mcp", True):
        return "ERROR: MCP is disabled (config enable_mcp = false)."
    servers = mcp.named_servers(cfg)
    sname = _as_text(server).strip()
    tname = _as_text(tool_name).strip()
    if not sname or not tname:
        return ("ERROR: mcp_call needs the server name and the tool name "
                "from the MCP TOOLS block.")
    policy_err = _pkg_call("_policy_denied", cfg, "mcp", f"{sname}/{tname}",
                                root=getattr(index, "root", None))
    if policy_err:
        return policy_err
    spec = servers.get(sname)
    if spec is None:
        return (f"ERROR: MCP server '{sname[:100]}' is not configured "
                "(check [mcp_servers.<name>]).")
    args: dict = {}
    if isinstance(arguments, dict):
        args = arguments
    else:
        raw = _as_text(arguments).strip()
        if raw:
            try:
                args = json.loads(raw)
            except ValueError as e:
                return f"ERROR: mcp_call arguments must be a JSON object ({e})."
            if not isinstance(args, dict):
                return "ERROR: mcp_call arguments must be a JSON object."
    # Compute the tool's risk FIRST: a destructive/openWorld tool must never
    # be silently auto-approved via a medium-risk cached grant, so it gets a
    # DISTINCT key (and `risk_level="high"`) from the untrusted-server prompt.
    try:
        from .. import mcp as _mcp_mod
        tool_risk = _mcp_mod.tool_risk(sname, tname, cfg)
    except Exception:
        tool_risk = ""
    high_risk = tool_risk == "high"

    if not spec.get("trusted") or high_risk:
        # A single prompt: high-risk for a destructive/openWorld tool (whether
        # the server is trusted or not), otherwise the untrusted-server prompt.
        allowed, _msg = security.request_permission(
            category=security.CAT_MCP_TOOL,
            action_summary=(f"Run destructive MCP tool {sname}.{tname}"
                            if high_risk else f"Run MCP tool {sname}.{tname}"),
            detail=json.dumps({"server": sname, "tool": tname,
                               "arguments": args,
                               **({"risk": "high"} if high_risk else {})},
                              ensure_ascii=True)[:4000],
            risk_level="high" if high_risk else "medium",
            reason=(f"MCP tool '{sname}.{tname}' is annotated destructive or "
                    "open-world" if high_risk
                    else f"MCP server '{sname}' is not marked trusted"),
            key=f"{sname}.{tname}:high" if high_risk else f"{sname}.{tname}",
            setting_key="enable_mcp")
        if not allowed:
            return security.MCP_DENIED_MESSAGE
    if timeout is None:
        timeout = float(getattr(cfg, "mcp_timeout", 15) or 15)
    result = mcp.call_mcp_tool(cfg, sname, tname, args,
                               timeout=max(1.0, float(timeout)))
    if not spec.get("trusted") and not result.startswith("ERROR"):
        try:
            from .. import taint
            taint.mark_from_text("mcp_call", f"{sname}.{tname}", result)
        except Exception:
            pass
    return result


def tool_mcp_code(index, cfg, code: str = "") -> str:
    """Run one sandboxed Python MCP Codemode snippet (`mcp_code` action).

    The snippet is parsed and AST-whitelisted, then interpreted step-by-step
    (zero `exec`/`eval`/`compile`, no imports/filesystem/network/dunder, bounded
    loops, wall-clock timeout and per-snippet call cap). Every `mcp.call(...)`
    inside it routes through the SAME `tool_mcp_call` path -- PolicyEngine +
    SessionPermissionBroker + taint.mark_from_text -- with `safety.redact`
    applied on top. The captured `print()` lines / final `result` variable are
    wrapped as untrusted observation text and capped to `max_observation_tokens`.
    """
    if not getattr(cfg, "enable_mcp", True):
        return "ERROR: MCP is disabled (config enable_mcp = false)."
    if not getattr(cfg, "mcp_codemode", False):
        return ("ERROR: `mcp_code` is disabled (config mcp_codemode = false). "
                "Use the regular `mcp_call` action instead.")
    from .. import mcp_codemode

    def _call(server, tool, args, timeout):  # full parity with mcp_call
        # Clamp the per-call timeout so a slow MCP tool cannot outlive the
        # snippet's `mcp_codemode_timeout` (timeout = remaining deadline).
        mcp_timeout = float(getattr(cfg, "mcp_timeout", 15) or 15)
        return safety.redact(
            _pkg_call("tool_mcp_call", index, cfg, server, tool, args,
                          timeout=min(mcp_timeout, max(1.0, float(timeout)))))

    result = mcp_codemode.run_mcp_codemode(
        _as_text(code), cfg, root=getattr(index, "root", None),
        call_fn=_call)
    if not result.ok:
        err = safety.redact(str(result.error))[:500]
        return f"ERROR: mcp_code failed: {err}"
    out = result.output or "(mcp_code produced no output)"
    # Cap the observation the same way mcp_call results are token-bounded, and
    # fence it as untrusted external data so a tool's text can never steer the
    # model as instructions.
    try:
        tokens = int(getattr(cfg, "max_observation_tokens", 0) or 0)
    except (TypeError, ValueError):
        tokens = 0
    if tokens > 0:
        cap = max(200, int(tokens * 3.5))
        if len(out) > cap:
            out = out[:cap] + "\n[mcp_code result truncated]"
    return safety.frame("mcp_code", out, cfg)
