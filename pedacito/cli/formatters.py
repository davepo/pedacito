# ruff: noqa: F405, F821
"""Formatters CLI implementation."""

from __future__ import annotations

from . import common as _common  # noqa: F401
from .common import *  # noqa: F401, F403
globals().update({key: value for key, value in vars(_common).items()
                  if not (key.startswith("__") and key.endswith("__"))})

def _ask_reply_for_stdout(reply: str, applied: bool, cfg=None) -> str:
    """Drop edit-protocol output after application, retaining redacted prose."""
    text = str(reply or "")
    out = text.split("--- FILE:", 1)[0].rstrip() if applied else text
    if not out:
        return out
    return _scrub_cli_stdout(out, cfg)


def _usage_line(client) -> str:
    """The closing `[N calls ...]` line: tokens, cache hit, cost."""
    s = client.stats
    bits = [f"{s['calls']} calls", f"{s['completion_tokens']} tokens out"]
    if s.get("prompt_tokens"):
        bits.append(f"{s['prompt_tokens']:,} in")
        if s.get("cached_tokens"):
            bits.append(f"cache hit "
                        f"{events_mod.cache_hit_ratio(s):.0%}")
        if s.get("cache_write_tokens"):
            bits.append(f"{s['cache_write_tokens']:,} written to cache")
    missing = int(s.get("usage_missing_calls") or 0)
    partial = int(s.get("usage_partial_calls") or 0)
    complete = int(s.get("usage_complete_calls") or 0)
    if missing:
        if s.get("cost"):
            bits.append(
                f"cost at least ${s.get('cost', 0):.4f} (incomplete)")
        else:
            bits.append("cost unknown")
    elif partial:
        bits.append(f"cost at least ${s.get('cost', 0):.4f} (provisional)")
    elif s.get("cost"):
        bits.append(f"${s['cost']:.4f}")
    elif complete:
        bits.append("$0.0000 confirmed zero")
    if missing:
        bits.append(f"{missing} missing-usage")
    if partial:
        bits.append(f"{partial} provisional")
    bits.append(f"{s['seconds']:.0f}s")
    return "[" + ", ".join(bits) + "]"


def _ascii_bar(pct: float, width: int = 10) -> str:
    """ASCII context-utilization bar for `/status` and rpc: [####------]."""
    filled = max(0, min(width, int(round(float(pct) / 100 * width))))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _telemetry_ribbon(client) -> str:
    """The one-line stderr ribbon printed after each task: context bar,
    turn tokens, generation speed, session cache hit -- plus the WP-91103B
    additive counters (fresh input, cached, inclusive cache-write, reasoning
    subset, call count, active subagents, cost) when the client reports
    them. Missing counters are omitted, never faked."""
    t = client.telemetry()
    pct = t["context_utilization_pct"]
    filled = max(0, min(10, int(round(pct / 10))))
    bar = "\u2588" * filled + "\u2591" * (10 - filled)
    stats = getattr(client, "stats", {}) or {}

    def _n(key, default=0):
        try:
            v = t.get(key, stats.get(key, default))
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    fresh = t.get("fresh_input_tokens", stats.get("fresh_input_tokens"))
    cached = _n("session_cached_tokens", _n("cached_tokens"))
    cache_write = _n("session_cache_write_tokens", _n("cache_write_tokens"))
    if fresh is None:
        pt_all = _n("session_prompt_tokens", _n("prompt_tokens"))
        # Canonical fresh read: prompt minus cached MINUS cache-write
        # (same contract as the billing/GUI snapshots), never a guess.
        fresh = max(0, pt_all - cached - cache_write) \
            if (cached or cache_write) else pt_all
    reasoning = _n("session_reasoning_tokens", _n("reasoning_tokens"))
    calls = _n("call_count", _n("calls"))
    agents = _n("active_subagent_count")
    cost = t.get("session_cost_usd", stats.get("cost", 0.0))
    try:
        cost = float(cost or 0.0)
    except (TypeError, ValueError):
        cost = 0.0
    extra = ""
    if fresh:
        extra += f" | fresh: {fresh:,} in"
    if cached:
        extra += f" · {cached:,} cached"
    if cache_write:
        extra += f" · {cache_write:,} c-write"
    if reasoning:
        extra += f" · {reasoning:,} reasoning"
    if calls:
        extra += f" | {calls:,} calls"
        if agents:
            extra += f" · {agents} active agents"
    if cost:
        extra += f" | ${cost:.4f}"
    return (f"[telemetry | ctx: {bar} {pct:.0f}% "
            f"({t['last_prompt_tokens']:,}/{t['context_tokens']:,}) | turn: "
            f"{t['last_prompt_tokens']:,} in / "
            f"{t['last_completion_tokens']:,} out | "
            f"{t['last_tok_per_s']:.1f} tok/s | "
            f"cache: {t['cache_hit_pct']:.0f}%"
            + extra + "]")


def _print_telemetry_ribbon(args, locals_ref: dict) -> None:
    """Print the ribbon unless the user turned it off (`show_telemetry`)
    or the transport is machine-facing (--jsonl / rpc). Never raises:
    telemetry must not break a finished task."""
    try:
        cfg = locals_ref.get("cfg")
        client = locals_ref.get("client")
        if cfg is None or client is None:
            return
        if not getattr(cfg, "show_telemetry", True):
            return
        if getattr(args, "jsonl", False) or getattr(args, "rpc", False) \
                or getattr(args, "cmd", "") in ("rpc", "acp"):
            return
        if not hasattr(client, "telemetry"):
            return
        # WP-8106: --quiet silences the ribbon; PEDACITO_TELEMETRY picks the
        # stream (stderr default, stdout, or off) so a PowerShell pipeline can
        # keep stderr clean and avoid a false NativeCommandError.
        if getattr(args, "quiet", False):
            return
        mode = str(os.environ.get("PEDACITO_TELEMETRY", "stderr")
                   or "stderr").strip().lower()
        if mode == "off":
            return
        if mode == "stdout":
            _flush_redacting_stdout()
        stream = sys.stdout if mode == "stdout" else sys.stderr
        print(_telemetry_ribbon(client), file=stream)
    except Exception:
        pass


def _ask_json_report(cfg, summary, *, ok: bool, files_changed, diff: str,
                     verify_passed, tests_status: str = "not_run") -> dict:
    """The exact `pdc ask --json` object. Every string passes the same
    redaction as logs/session files, so a secret the task text carried into
    an applied edit cannot come back out on stdout.

    `verify_passed` is the explicit `--verify-cmd` outcome (``None`` when no
    verify command ran); `tests_status` uses that outcome when it ran and falls
    back to impacted tests otherwise."""
    summary = summary or {}

    def clean(value) -> str:
        return loop.safe_text(str(value or ""), cfg)

    diff_text = clean(diff)
    truncated = len(diff_text) > ASK_JSON_DIFF_LIMIT
    provider = (summary.get("provider")
                or getattr(cfg, "active_profile", "")
                or str(getattr(cfg, "provider", "") or ""))
    sandbox_effective = False
    try:
        from .. import sandbox
        sandbox_effective = sandbox.status(cfg)[0] == "active"
    except Exception:
        pass
    payload = {
        "ok": bool(ok),
        "model": clean(summary.get("model") or getattr(cfg, "model", "")),
        "provider": clean(provider),
        "sandbox_effective": bool(sandbox_effective),
        # Turns = model calls, exactly `events.RunTelemetry.summary()["calls"]`:
        # every gather step, answer, planning and repair request counts once.
        "turns": int(summary.get("calls") or 0),
        "elapsed_sec": float(summary.get("elapsed_s") or 0.0),
        "tokens": {
            "prompt": int(summary.get("prompt_tokens") or 0),
            "completion": int(summary.get("completion_tokens") or 0),
            "tok_per_sec": float(summary.get("tok_per_sec") or 0.0),
        },
        "files_changed": sorted({clean(f) for f in (files_changed or [])
                                 if str(f).strip()}),
        "verify_passed": None if verify_passed is None
        else bool(verify_passed),
        "tests_status": tests_status if tests_status in (
            "passed", "failed", "preexisting_only", "not_run") else "not_run",
        "diff": diff_text[:ASK_JSON_DIFF_LIMIT],
        "diff_truncated": truncated,
    }
    if getattr(cfg, "safe_mode", False):
        # Only present when the run really is in safe mode, so the ordinary
        # --json contract keeps its exact key set.
        payload["safe_mode"] = True
    return payload


def _red_verdict_note(args, tr) -> str:
    """BUG-808: without --strict, an `ask --apply` that ended with the last
    verification gate RED exits 0 by contract -- but silence made the run
    read as clean while the page could not even link. The gate lines above
    said "skipped until they are fixed"; nothing ever said whether they were
    fixed. Say what the last round ended on, naming the blockers the repair
    could not clear (the same honesty RPC got via findings in BUG-322/323).
    A purely pre-existing red suite is not this task's verdict (BUG-220),
    and --strict already fails the exit code with its own ERROR line."""
    if getattr(args, "strict", False) or tr is None:
        return ""
    if getattr(tr, "tests_ok", None) is not False:
        return ""
    if getattr(tr, "tests_preexisting_only", False):
        return ""
    errs = [f for f in (getattr(tr, "findings", None) or [])
            if getattr(f, "severity", "error") == "error"]
    parts = []
    for f in errs[:3]:
        head = str(getattr(f, "message", f)).strip().splitlines()
        kind = getattr(f, "kind", "") or "check"
        parts.append(f"{kind}: {head[0][:160] if head else ''}")
    more = f" (+{len(errs) - 3} more blocker(s))" if len(errs) > 3 else ""
    detail = f" What the run ended on -- {'; '.join(parts)}{more}." if parts \
        else " No test or gate subprocess reported green."
    return ("[verification: RED -- the last gate round ended red. Without "
            "--strict this does not fail the exit code, but the task is NOT "
            "verified clean and the edits stand as written." + detail +
            " Re-run the same ask to keep repairing, or `pedacito domcheck`"
            " / the project's own tests to see the current state.]")


def _codemod_fail(message: str, code: int = 1) -> int:
    """Print a codemod refusal on stderr and return its exit code."""
    print(i18n.t("cli.codemod.refused", error=message), file=sys.stderr)
    return code


def _print_codemod_result(result, recipe: str, *, applied: bool,
                          root: Path) -> int:
    """Print one codemod result as a bounded human report."""
    if not result.ok:
        return _codemod_fail(result.error or i18n.t("cli.codemod.unknown"))
    warnings = list(dict.fromkeys(str(w) for w in (result.warnings or ())))
    if not result.changed:
        detail = "; ".join(w for w in warnings if w) \
            or i18n.t("cli.codemod.no_change")
        print(i18n.t("cli.codemod.noop", recipe=recipe, detail=detail))
        return 0
    header = ("cli.codemod.apply.header" if applied
              else "cli.codemod.preview.header")
    print(i18n.t(header, recipe=recipe, project=str(root)))
    print(i18n.t("cli.codemod.changed", count=len(result.changed),
                 files=", ".join(result.changed)))
    if warnings:
        print(i18n.t("cli.codemod.warnings", warnings="; ".join(warnings)))
    for rel in result.changed:
        diff = result.diffs.get(rel, "")
        if diff:
            print()
            print(diff.rstrip())
    if not applied:
        print(i18n.t("cli.codemod.preview_note"))
    else:
        print(i18n.t("cli.codemod.apply_note"))
    return 0



__all__ = ['_ask_reply_for_stdout', '_usage_line', '_ascii_bar', '_telemetry_ribbon', '_print_telemetry_ribbon', '_ask_json_report', '_red_verdict_note', '_codemod_fail', '_print_codemod_result']

_common.forward_handlers(globals(), __all__)
