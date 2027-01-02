"""Header, sidebar, transcript, telemetry and scrollbar painting."""
from __future__ import annotations

from bisect import bisect_right
import json
import re
import textwrap
import threading
import time
from pathlib import Path
from .. import gitinfo
from .. import i18n
from .. import modelcard
from .. import personas as personas_mod
from .. import roles as roles_mod
from .. import servers as servers_mod
from .. import themes as themes_mod
from .common import MAX_PROMPT_ROWS, _CLEAR, _HIDE_CURSOR, _HOME, _PLAN_RE, _SHOW_CURSOR, _SYNC_OFF, _SYNC_ON, _active_label, _as_float, _as_int, _char_width, _compact_tokens, _display_width, _headless_rows, _meter, _safe_glyph, _untrusted_text, _wrap_ansi_text, sr_encode, sr_plain, sr_rows, sr_tag
from .diff import apply_semantic_style, resolve_semantic_style, style_unified_diff_line

# Scripted (--headless) rows wrap at --width when one is given, else at this
# fixed width, so a piped run prints the same lines wherever it runs.
_HEADLESS_WIDTH = 120
_RENDER_LOCK_INIT = threading.Lock()
_EMPTY_GIT_STATE = {"branch": "", "dirty": [], "untracked": [], "conflicts": []}
_ANSI_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
_ANSI_TOKEN_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_USAGE_CACHE_TTL_S = 1.5
_USAGE_EVIDENCE_KEYS = {
    "unknown": "unknown",
    "missing": "unknown",
    "unavailable": "unknown",
    "exact": "confirmed",
    "confirmed": "confirmed",
    "defensible_upper_bound": "at_least",
    "at_least": "at_least",
    "estimated": "provisional",
    "partial": "provisional",
    "provisional": "provisional",
    "usage_estimated": "provisional",
    "pending": "pending",
    "calculated": "calculated",
    "calculated_from_reported_usage": "calculated",
    "reported": "reported",
    "provider_reported": "reported",
    "provider_corrected": "provider_corrected",
    "provider-corrected": "provider_corrected",
    "invoice_matched": "invoice_matched",
    "invoice-matched": "invoice_matched",
    "flat_rate": "flat_rate",
    "flat-rate": "flat_rate",
    "token_plan": "flat_rate",
    "subscription": "flat_rate",
    "flat_rate_quota": "flat_rate",
    "local": "local",
    "local_gpu": "local",
    "confirmed_zero": "confirmed_zero",
    "confirmed zero": "confirmed_zero",
    "legacy_unverified": "legacy_unverified",
    "legacy_journal_unverified": "legacy_unverified",
    "legacy/unverified": "legacy_unverified",
}


def _split_clusters(text: str) -> list[tuple[str, int, int, int]]:
    """Split plain `text` into grapheme-safe `(cluster, cell_w, start, end)`."""
    s = str(text or "")
    clusters: list[tuple[str, int, int, int]] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        cw = _char_width(ch)
        if cw == 0 and clusters:
            p_str, p_w, p_start, _p_end = clusters[-1]
            clusters[-1] = (p_str + ch, p_w, p_start, i + 1)
        else:
            clusters.append((ch, cw, i, i + 1))
        i += 1
    return clusters


def _clip_cell(text: str, width: int) -> str:
    """Clip `text` to at most `width` terminal cells without splitting ANSI
    escapes, wide/CJK characters, or detaching combining marks."""
    width = max(0, int(width))
    s = str(text or "")
    if width == 0:
        return ""
    out: list[str] = []
    used = 0
    i = 0
    n = len(s)
    dropped_any = False
    while i < n:
        match = _ANSI_TOKEN_RE.match(s, i)
        if match:
            out.append(match.group(0))
            i = match.end()
            continue
        ch = s[i]
        cw = _char_width(ch)
        if cw == 0:
            # Attach combining marks to the preceding kept character.
            if not dropped_any:
                out.append(ch)
            i += 1
            continue
        if used + cw > width:
            dropped_any = True
            break
        out.append(ch)
        used += cw
        i += 1
    result = "".join(out)
    if "\x1b[" in result and not result.endswith("\x1b[0m"):
        result += "\x1b[0m"
    return result


def _ellipsis_cell(text: str, width: int) -> str:
    """Cell-aware truncation with trailing ellipsis when clipped."""
    width = max(0, int(width))
    s = str(text or "")
    if _display_width(s) <= width:
        return s
    if width <= 0:
        return ""
    if width == 1:
        return "\u2026"
    return _clip_cell(s, width - 1) + "\u2026"


def _fit_cell(text: str, width: int) -> str:
    """Truncate (cell/combining-mark/ANSI aware) and pad to `width` cells."""
    width = max(0, int(width))
    cut = _clip_cell(str(text or ""), width)
    pad = width - _display_width(cut)
    return cut + (" " * max(0, pad))


def _slice_cell_window(text: str, cursor_pos: int,
                       avail_cells: int) -> tuple[str, int, int]:
    """Slice plain `text` around `cursor_pos` to fit `avail_cells` columns.

    Preserves combining marks attached to their base character and never
    splits wide/CJK glyphs. Returns `(shown, view_start_char, cursor_cells)`.
    """
    avail = max(1, int(avail_cells))
    s = str(text or "")
    cursor = max(0, min(int(cursor_pos), len(s)))
    clusters = _split_clusters(s)
    if not clusters:
        return "", 0, 0
    total_w = sum(c[1] for c in clusters)
    # Find cluster boundary index for cursor_pos.
    cursor_ci = len(clusters)
    for idx, (_cstr, _cw, start_c, end_c) in enumerate(clusters):
        if cursor <= start_c:
            cursor_ci = idx
            break
        if start_c < cursor < end_c:
            cursor_ci = idx + 1
            break
    if total_w <= avail:
        return s, 0, sum(c[1] for c in clusters[:cursor_ci])

    end_ci = min(len(clusters), cursor_ci + (1 if cursor_ci < len(clusters) else 0))
    if end_ci == 0:
        end_ci = 1
    used = 0
    start_ci = end_ci
    while start_ci > 0:
        w = clusters[start_ci - 1][1]
        if used + w > avail and start_ci < end_ci:
            break
        if used + w > avail:
            # Even a single 2-cell glyph exceeds 1-col terminal; keep empty.
            return "", clusters[start_ci - 1][2], 0
        used += w
        start_ci -= 1
    while end_ci < len(clusters):
        w = clusters[end_ci][1]
        if used + w > avail:
            break
        used += w
        end_ci += 1
    # If cursor is right at end_ci and we have trailing room, keep it visible;
    # if cursor_ci > end_ci (e.g. narrow 1-cell window on 2-cell glyph), clamp.
    shown = "".join(c[0] for c in clusters[start_ci:end_ci])
    view_start = clusters[start_ci][2] if start_ci < len(clusters) else len(s)
    c_cells = sum(c[1] for c in clusters[start_ci:min(cursor_ci, end_ci)])
    return shown, view_start, c_cells

_HINT_PRIORITY_TOKENS = (
    ("esc/ctrl+c", 110), ("esc/strg+c", 110), ("échap/ctrl+c", 110),
    ("y/s/a/n", 110), ("cancel", 108), ("cancelar", 108),
    ("annuler", 108), ("abbrechen", 108), ("中断", 108), ("取消", 108),
    ("/quit", 100), ("/exit", 100), ("/salir", 100),
    ("/help", 95), ("/ayuda", 95),
    ("f3", 90), ("[en|es]", 90), ("[en|es]", 90),
    ("s+tab", 85), ("shift+tab", 85), ("s/a+enter", 20),
    ("tab", 70), ("complet", 70), ("vervoll", 70),
    ("pgup", 40), ("pgdn", 40), ("wheel", 40), ("scroll", 40),
    ("rueda", 40), ("desplaz", 40), ("molette", 40), ("défiler", 40),
    ("滚轮", 40), ("rular", 40), ("rolar", 40), ("défilar", 40),
    ("alt+enter", 30), ("nova linha", 30), ("newline", 30),
    ("nl", 30), ("改行", 30), ("saut", 30),
)


def _hint_segment_priority(segment: str) -> int:
    low = str(segment or "").lower()
    for token, rank in _HINT_PRIORITY_TOKENS:
        if token in low:
            return rank
    if low.startswith(("enter", "entrée", "hágalo", "hagalo", "make it so")):
        return 80
    return 60


_FENCE_OPEN_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")


def _fence_open(raw: str):
    """CommonMark opening fence: ``(char, length, info)`` or None."""
    m = _FENCE_OPEN_RE.match(raw)
    if not m:
        return None
    marker, info = m.group(2), m.group(3)
    if marker[0] == "`" and "`" in info:
        return None
    return marker[0], len(marker), info.strip().lower()


def _fence_closes(raw: str, char: str, length: int) -> bool:
    """CommonMark closing fence: same char, at least opening length, only
    trailing spaces/tabs allowed (inner triple fences inside a four-backtick
    outer fence therefore stay content)."""
    m = re.match(
        r"^ {0,3}" + re.escape(char) + "{" + str(int(length)) + r",}[ \t]*$",
        raw)
    return m is not None


def _responsive_hint_bar(hint: str, width: int) -> str:
    """Fit the localized key-hint bar by dropping low-priority hints first so
    cancel/decision cues and F3 / S+Tab / /help / /quit are never clipped."""
    width = max(1, int(width))
    parts = [p.strip() for p in str(hint or "").split(" | ") if p.strip()]
    if not parts:
        return _ellipsis_cell(str(hint or ""), width)
    selected = list(parts)
    sep = " | "

    def joined(items):
        return sep.join(items)

    while selected and _display_width(joined(selected)) > width:
        # Drop the lowest-priority optional hint, keeping the highest one.
        drop_i = min(
            range(len(selected)),
            key=lambda i: (_hint_segment_priority(selected[i]),
                           -len(selected[i])))
        if len(selected) == 1:
            break
        selected.pop(drop_i)
    return _ellipsis_cell(joined(selected), width)


def _control_pending(state):
    """Prefer separate queues: the compatibility approvals list includes reviews."""
    permissions = state.get("pending_permissions")
    reviews = state.get("pending_reviews")
    if permissions is None or reviews is None:
        gates, staged = [], []
        for item in state.get("pending_approvals", []):
            if item == "waiting_review" or (
                    isinstance(item, dict) and item.get("kind") == "review"):
                staged.append(item)
            else:
                gates.append(item)
        if permissions is None:
            permissions = state.get("pending_permission_ids", gates)
        if reviews is None:
            reviews = state.get("pending_review_ids", staged)
    return (permissions, reviews,
            state.get("pending_permission_count", len(permissions)),
            state.get("pending_review_count", len(reviews)))


class RenderMixin:
    """Header, sidebar, transcript, telemetry and scrollbar painting."""

    def _get_telemetry_lock(self) -> threading.Lock:
        lock = getattr(self, "_telemetry_lock", None)
        if lock is None:
            with _RENDER_LOCK_INIT:
                lock = getattr(self, "_telemetry_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._telemetry_lock = lock
        return lock

    def _get_redraw_lock(self) -> threading.Lock:
        lock = getattr(self, "_redraw_lock", None)
        if lock is None:
            with _RENDER_LOCK_INIT:
                lock = getattr(self, "_redraw_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._redraw_lock = lock
        return lock

    def _tt(self, key: str, default: str, **kw) -> str:
        """Translate `key` in `self.lang`, falling back to `default`."""
        val = i18n.t(key, lang=getattr(self, "lang", "en"), **kw)
        if val == key:
            return default.format(**kw) if kw else default
        return val

    # --- WP-9619 read-only usage projection -------------------------------
    def _usage_text(self, key: str, fallback: str, **kw) -> str:
        """Translate a TUI usage label, reusing the CLI catalog when useful."""
        lang = getattr(self, "lang", "en")
        tui_key = f"tui.usage.{key}"
        value = i18n.t(tui_key, lang=lang, **kw)
        if value == tui_key:
            cli_key = f"cli.usage.{key}"
            value = i18n.t(cli_key, lang=lang, **kw)
            if value == cli_key:
                try:
                    return fallback.format(**kw)
                except (KeyError, ValueError):
                    return fallback
        return value

    # --- WP-9621 accessible cutover rendering -----------------------------
    def _cutover_wrap_text(self, text: str, width: int | None = None) -> str:
        """Wrap plain cutover evidence without ANSI or box-drawing characters."""
        if width is None:
            try:
                width = int(self._size()[0])
            except (AttributeError, TypeError, ValueError):
                width = 120
        width = max(20, int(width or 120))
        lines: list[str] = []
        for raw in str(text or "").splitlines() or [""]:
            wrapped = textwrap.wrap(
                raw, width=width, subsequent_indent="  ",
                break_long_words=True, break_on_hyphens=False,
                replace_whitespace=False, drop_whitespace=True)
            lines.extend(wrapped or [""])
        return "\n".join(lines)

    def _cutover_status_text(self, payload: dict, *, width: int | None = None) -> str:
        """Render stage, exact counters/confidence, trigger, reasons and caps."""
        lines = [self._tt("tui.cutover.title", "Session cutover")]
        if payload.get("no_chain_enabled"):
            lines.append(self._tt(
                "cli.cutover.status.no_chain",
                "No session cutover chain is enabled; the legacy dispatch path "
                "is in charge (zero inference)."))
            lines.append(self._tt(
                "cli.cutover.status.inference",
                "Inference calls: {n} (viewing/refresh is zero inference)",
                n=payload.get("inference_calls", 0)))
            return self._cutover_wrap_text("\n".join(lines), width)
        policy = payload.get("policy") or {}
        state = ("enabled" if payload.get("policy_enabled") else "disabled")
        lines.append(self._tt(
            "cli.cutover.status.header",
            "Session cutover chain: {state} (policy revision {rev}, stage "
            "{stage}/{stage_rev})", state=state,
            rev=payload.get("policy_revision"), stage=payload.get("stage"),
            stage_rev=payload.get("stage_revision")))
        lines.append(self._tt(
            "tui.cutover.current_stage",
            "Current stage: {stage} (stage revision {stage_rev}); active route: {route}",
            stage=payload.get("stage"), stage_rev=payload.get("stage_revision"),
            route=payload.get("active_route") or "-"))
        if policy.get("initial_route"):
            lines.append(self._tt(
                "cli.cutover.status.initial", "Initial route: {route}",
                route=policy.get("initial_route")))
        counters = payload.get("counters") or {}
        if counters:
            lines.append(self._tt("cli.cutover.status.counters", "Counters:"))
            for name, item in counters.items():
                if not isinstance(item, dict):
                    continue
                value = item.get("value")
                shown = (self._usage_money(value)
                         if item.get("unit") == "micro_usd" and value is not None
                         else self._usage_number(value))
                evidence = str(item.get("evidence") or "unknown")
                reasons = item.get("blocking_reasons") or []
                suffix = f"; reasons={','.join(map(str, reasons))}" if reasons else ""
                lines.append(
                    f"  {name}: {shown} [evidence={evidence}; "
                    f"confidence={evidence}{suffix}]")
        trigger = payload.get("next_trigger")
        remaining = payload.get("remaining_rules") or []
        upcoming = trigger or (remaining[0] if remaining else None)
        if isinstance(upcoming, dict):
            lines.append(self._tt(
                "cli.cutover.status.next_trigger",
                "Next trigger: rule {rule} on {metric} {op} {threshold} -> "
                "{dest} (current {current}, evidence {evidence})",
                rule=upcoming.get("rule_id"), metric=upcoming.get("metric"),
                op=upcoming.get("operator"), threshold=upcoming.get("threshold"),
                dest=upcoming.get("destination"),
                current=upcoming.get("current_value"),
                evidence=upcoming.get("evidence")))
            lines.append(self._tt(
                "tui.cutover.trigger_eligible", "Trigger eligible now: {eligible}",
                eligible=bool(upcoming.get("eligible"))))
        else:
            lines.append(self._tt(
                "cli.cutover.status.no_trigger", "Next trigger: none eligible yet."))
        pause = payload.get("pending_pause")
        decision = payload.get("last_decision")
        if isinstance(pause, dict) and pause:
            lines.append(self._tt(
                "cli.cutover.status.pause",
                "Paused: {reason} — {message} (resumable: {resumable})",
                reason=pause.get("reason_code"), message=pause.get("message"),
                resumable=bool(pause.get("resumable"))))
            blocking = pause.get("blocking_reasons") or []
            if blocking:
                lines.append(self._tt(
                    "tui.cutover.reason", "Reason: {reason}",
                    reason=", ".join(map(str, blocking))))
        elif isinstance(decision, dict) and decision:
            lines.append(self._tt(
                "cli.cutover.status.last_decision",
                "Last decision: {code} ({src} -> {dst}, max liability {liab})",
                code=decision.get("reason_code"),
                src=decision.get("source_route"),
                dst=decision.get("destination_route"),
                liab=self._usage_money(decision.get("maximum_liability_micro_usd"))))
        caps = payload.get("independent_caps") or {}
        lines.append(self._tt(
            "cli.cutover.status.caps",
            "Independent caps (always enforced, even after cutover):"))
        if caps:
            for name, value in sorted(caps.items()):
                if name.endswith("_usd"):
                    try:
                        shown = self._usage_money(int(float(value or 0) * 1_000_000))
                    except (TypeError, ValueError, OverflowError):
                        shown = self._usage_label("unknown")
                else:
                    shown = str(value)
                lines.append(f"  {name}: {shown}")
        else:
            lines.append("  " + self._usage_label("unknown"))
        lines.append(self._tt(
            "cli.cutover.status.inference",
            "Inference calls: {n} (viewing/refresh is zero inference)",
            n=payload.get("inference_calls", 0)))
        return self._cutover_wrap_text("\n".join(lines), width)

    def _cutover_preview_text(self, payload: dict, *, width: int | None = None) -> str:
        """Render permitted data, readiness, context/prices and handoff cost."""
        lines = [self._tt("tui.cutover.title", "Session cutover")]
        lines.append(self._tt(
            "cli.cutover.preview.ok" if payload.get("ok")
            else "cli.cutover.preview.invalid",
            "Policy preview: valid. Consequences:" if payload.get("ok")
            else "Policy preview: INVALID — no state was changed."))
        for error in payload.get("errors") or []:
            lines.append(f"  [{error.get('code')}]: {error.get('message')}")
            for reason in error.get("reasons") or []:
                lines.append(f"    reason: {reason}")
        lines.append(self._tt(
            "tui.cutover.permitted_data",
            "Permitted data: only the approved wp9621.handoff.v1 allowlisted projection; "
            "credentials, private reasoning and provider response/cache/continuation IDs "
            "are excluded; authority_granted=false."))
        consequences = payload.get("consequences") or {}
        if consequences:
            lines.append(self._tt(
                "cli.cutover.preview.stages",
                "Initial stage {stage} on route {route}; rules advance stages monotonically:",
                stage=consequences.get("initial_stage"),
                route=consequences.get("initial_route")))
            for rule in consequences.get("rules") or []:
                lines.append(
                    f"  stage {rule.get('stage')}: {rule.get('metric')} "
                    f"{rule.get('operator')} {rule.get('threshold')}"
                    f"{(' (' + str(rule.get('mode')) + ')') if rule.get('mode') else ''}"
                    f" -> {rule.get('destination')}")
        for dest in payload.get("destinations") or []:
            prices = dest.get("prices") or {}
            lines.append(self._tt(
                "cli.cutover.preview.destination",
                "Destination {route}: {provider}/{model} @ {endpoint} "
                "(local: {local}, credential ready: {ready}, in ${pin}/Mtok, "
                "out ${pout}/Mtok, context {ctx}, max output {maxout})",
                route=dest.get("route"), provider=dest.get("provider"),
                model=dest.get("model"), endpoint=dest.get("endpoint"),
                local=dest.get("local"), ready=dest.get("credential_ready"),
                pin=prices.get("input_per_mtok"),
                pout=prices.get("output_per_mtok"),
                ctx=dest.get("context_tokens"),
                maxout=dest.get("max_output_tokens")))
            lines.append(self._tt(
                "tui.cutover.handoff_cost",
                "Handoff cost for {route}: unknown until the approved projection is "
                "assembled at dispatch; input price ${price}/Mtok, context {context} "
                "tokens; preview sends no payload and calls no model.",
                route=dest.get("route"), price=prices.get("input_per_mtok"),
                context=dest.get("context_tokens")))
        if consequences.get("previously_incurred_spend_preserved"):
            lines.append(self._tt(
                "cli.cutover.preview.spend_preserved",
                "Previously incurred spend and liability are preserved."))
        if consequences.get("hard_caps_preserved"):
            lines.append(self._tt(
                "cli.cutover.preview.caps_preserved",
                "Independent hard caps remain enforced on every destination."))
        lines.append(self._tt(
            "cli.cutover.preview.inference",
            "Inference calls: {n} (preview is zero inference)",
            n=payload.get("inference_calls", 0)))
        return self._cutover_wrap_text("\n".join(lines), width)

    def _usage_label(self, value: str) -> str:
        """Translate a canonical evidence key, never its localized display text."""
        raw = str(value or "unknown").strip().lower()
        key = _USAGE_EVIDENCE_KEYS.get(raw, "unknown")
        fallbacks = {
            "unknown": "unknown",
            "at_least": "at least",
            "provisional": "provisional",
            "pending": "pending",
            "calculated": "calculated",
            "reported": "reported",
            "provider_corrected": "provider-corrected",
            "invoice_matched": "invoice-matched",
            "flat_rate": "flat-rate",
            "local": "local",
            "confirmed_zero": "confirmed zero",
            "confirmed": "confirmed",
            "legacy_unverified": "legacy/unverified",
        }
        return self._tt(f"usage.evidence.{key}", fallbacks[key])

    def _usage_money(self, micro) -> str:
        if micro is None:
            return self._usage_label("unknown")
        try:
            from decimal import Decimal
            amount = Decimal(int(micro)) / Decimal(1_000_000)
            return f"${amount:.6f}"
        except (TypeError, ValueError, ArithmeticError):
            return self._usage_label("unknown")

    def _usage_usd(self, value) -> str:
        """Format an optional USD value without turning absence into zero."""
        if value is None:
            return self._usage_label("unknown")
        try:
            from decimal import Decimal
            return f"${Decimal(str(value)):.6f}"
        except (TypeError, ValueError, ArithmeticError):
            return self._usage_label("unknown")

    def _usage_number(self, value) -> str:
        if value is None:
            return self._usage_label("unknown")
        try:
            return f"{int(value):,}"
        except (TypeError, ValueError, OverflowError):
            return self._usage_label("unknown")

    def _usage_field(self, mapping, key: str) -> str:
        if not isinstance(mapping, dict) or key not in mapping:
            return self._usage_label("unknown")
        return self._usage_number(mapping.get(key))

    def _usage_current_session_id(self) -> str:
        cfg = getattr(self, "cfg", None)
        stored = getattr(cfg, "_usage_lineage", None)
        stored = stored if isinstance(stored, dict) else {}
        candidates = (
            getattr(self, "_store_sid", ""),
            getattr(cfg, "_usage_session_id", ""),
            getattr(cfg, "_session_id", ""),
            stored.get("session_id", ""),
            getattr(self, "_usage_session_id", ""),
        )
        for value in candidates:
            text = str(value or "").strip()
            if text:
                return text
        active = str(getattr(self, "_active_session_id", "") or "").strip()
        if active and active != "tui-current":
            return active
        return ""

    def _usage_current_root_id(self) -> str:
        cfg = getattr(self, "cfg", None)
        stored = getattr(cfg, "_usage_lineage", None)
        stored = stored if isinstance(stored, dict) else {}
        budget = getattr(self, "last_budget", None)
        budget = budget if isinstance(budget, dict) else {}
        for value in (
            getattr(self, "_usage_root_task_id", ""),
            budget.get("root_task_id", ""),
            getattr(cfg, "_root_task_id", ""),
            stored.get("root_task_id", ""),
        ):
            text = str(value or "").strip()
            if text:
                return text
        return ""

    def _usage_ledger_candidates(self, *, root_task_id: str = "",
                                 session_id: str = "") -> list:
        """Open only authorized, read-only ledgers inside this project state."""
        from .. import instance_paths
        from .. import session_ctx
        from .. import usage_reporting as ur

        root = getattr(self, "root", None)
        if root is None:
            raise ur.UsageAuthorizationError("usage ledger unavailable")
        if not root_task_id and not session_id:
            raise ur.UsageAuthorizationError(
                "no active session or root binding for usage report")
        if root_task_id:
            return [session_ctx.resolve_read_only_ledger(
                root, root_task_id=root_task_id)]
        if session_id and ("/" in session_id or "\\" in session_id
                           or "\x00" in session_id or session_id.startswith(".")
                           or ".." in session_id):
            raise ur.UsageAuthorizationError("unsafe session identifier")
        billing_dir = instance_paths.project_state_dir(Path(root)) / "billing"
        if not billing_dir.is_dir():
            raise ur.UsageAuthorizationError("no authorized billing ledger found")
        real_dir = billing_dir.resolve()
        candidates: list[tuple[int, Path]] = []
        for path in billing_dir.glob("*.json"):
            try:
                real = path.resolve()
                if not real.is_relative_to(real_dir) or not real.is_file():
                    continue
                if session_id:
                    data = json.loads(real.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        continue
                    entries = data.get("entries") or []
                    matched = str(data.get("session_id") or "") == session_id
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        if session_id in tuple(str(entry.get(key) or "") for key in (
                                "session_id", "child_id", "root_task_id")):
                            matched = True
                            break
                    if not matched:
                        continue
                candidates.append((int(real.stat().st_mtime_ns), real))
            except (OSError, ValueError, TypeError):
                continue
        if not candidates:
            raise ur.UsageAuthorizationError(
                "no authorized ledger found for the requested scope")
        candidates.sort(key=lambda item: (item[0], str(item[1])))
        return [session_ctx.read_only_ledger(path) for _mtime, path in candidates]

    def _usage_sanitize(self, value):
        """Scrub dynamic UsageReport strings with the shared export rules."""
        from .. import usage_reporting as ur
        return ur.scrub_usage_report(value)

    def _usage_report(self, *, scope: str = "session",
                      session_id: str | None = None,
                      root_task_id: str | None = None,
                      refresh: bool = False) -> dict | None:
        """Return a cached UsageReport; explicit refreshes stay read-only.

        No client, config loader, index or model is constructed here. Session
        drill-down selects the latest authorized ledger containing that session,
        matching the CLI, so all displayed totals share one coherent revision.
        Unbound default reports never select an arbitrary latest/sibling
        ledger: they reuse the explicitly opened /cost report or fail closed.
        """
        from .. import instance_paths
        from .. import usage_reporting as ur

        scope = str(scope or "session").strip().lower()
        if scope not in ("session", "tree"):
            self._usage_last_error = f"unsupported usage scope: {scope}"
            return None
        explicit_session = session_id is not None
        explicit_root = root_task_id is not None
        actual_session = (
            self._usage_current_session_id() if session_id is None
            else str(session_id or "").strip())
        actual_root = (
            self._usage_current_root_id() if root_task_id is None
            else str(root_task_id or "").strip())
        if scope == "tree":
            actual_session = ""
        # A current root selects the active run's ledger for a default session
        # report. Explicit session drill-down passes root_task_id="" instead.
        selector_root = actual_root if scope == "tree" or root_task_id is None else ""
        query_root = actual_root if scope == "tree" else ""
        query_session = actual_session if scope == "session" else ""
        root_name = str(getattr(self, "root", "") or "")
        cache_key = (root_name, scope, query_session, query_root, selector_root)
        now = time.monotonic()
        cache = getattr(self, "_usage_report_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._usage_report_cache = cache
        unbound = not actual_session and not actual_root
        if unbound:
            # No active session/root binding: never silently choose one ledger
            # (for example the newest sibling).  A default report may reuse the
            # explicit /cost report the user just opened; otherwise fail closed.
            default_call = not explicit_session and not explicit_root
            opened = getattr(self, "_usage_opened_report", None)
            opened_root = str(getattr(self, "_usage_opened_report_root", "") or "")
            if (default_call and isinstance(opened, dict)
                    and opened_root == root_name):
                self._usage_last_error = ""
                self._usage_unbound_fail_closed = False
                return self._usage_sanitize(opened)
            ledger_present = False
            root_obj = getattr(self, "root", None)
            if root_obj is not None:
                try:
                    billing_dir = (
                        instance_paths.project_state_dir(Path(root_obj))
                        / "billing")
                    ledger_present = (
                        billing_dir.is_dir() and bool(list(billing_dir.glob("*.json"))))
                except Exception:
                    ledger_present = False
            error = ("no active session or root binding for usage report"
                     if ledger_present else "no authorized billing ledger found")
            cache[cache_key] = (now, None, error)
            self._usage_last_error = error
            self._usage_unbound_fail_closed = ledger_present
            return None
        self._usage_unbound_fail_closed = False
        cached = cache.get(cache_key)
        if not refresh and isinstance(cached, tuple) and len(cached) == 3:
            fetched, report, error = cached
            if now - float(fetched) < _USAGE_CACHE_TTL_S:
                self._usage_last_error = str(error or "")
                return report if isinstance(report, dict) else None
        report = None
        error = ""
        try:
            ledgers = self._usage_ledger_candidates(
                root_task_id=selector_root, session_id=actual_session)
            query = ur.UsageQuery(
                scope=scope,
                session_id=query_session,
                root_task_id=query_root,
                timezone="UTC",
            )
            # Keep one publication revision and one authoritative summary.
            # This mirrors the CLI's latest-authorized-ledger session lookup;
            # never combine a primary summary with rows from other ledgers.
            report = self._usage_sanitize(ur.project_usage(ledgers[-1], query))
        except Exception as exc:  # visible uncertainty, never a zero report
            error = ur.scrub_usage_text(str(exc) or type(exc).__name__)
        cache[cache_key] = (now, report, error)
        self._usage_last_error = error
        return report

    def _usage_cost_text(self, report: dict) -> str:
        """Evidence-aware known-cost text aligned with the CLI human format."""
        summary = report.get("summary") if isinstance(report, dict) else None
        summary = summary if isinstance(summary, dict) else {}
        known = summary.get("known_cost")
        known = known if isinstance(known, dict) else {}
        coverage = report.get("coverage")
        coverage = coverage if isinstance(coverage, dict) else {}
        unknown = self._usage_label("unknown")
        micro = known.get("amount_micro_usd")
        if micro is None:
            return f"{unknown} [{unknown}]"
        try:
            amount = int(micro)
            settled = int(known.get("settled_attempts") or 0)
            missing = int(coverage.get("missing") or 0)
            partial = int(coverage.get("partial") or 0)
        except (TypeError, ValueError, OverflowError):
            return f"{unknown} [{unknown}]"
        if min(settled, missing, partial) < 0:
            return f"{unknown} [{unknown}]"
        source = str(known.get("amount_source")
                     or known.get("source") or "unknown")
        source_label = self._usage_label(source)
        incomplete = missing > 0 or partial > 0
        if incomplete:
            if settled == 0 and amount == 0:
                return (f"{unknown} (no settled attempts; incomplete coverage; "
                        f"pending exposure below)")
            return (f"{self._usage_money(amount)} [{source_label}] "
                    f"[{self._usage_label('at_least')}]")
        if amount == 0 and settled == 0:
            return f"{unknown} [{unknown}]"
        if amount == 0:
            return f"{self._usage_money(0)} [{self._usage_label('confirmed_zero')}]"
        return f"{self._usage_money(amount)} [{source_label}]"

    def _usage_evidence_fields(self, report: dict | None,
                               error: str = "") -> dict:
        """Add evidence without removing or reinterpreting legacy fields."""
        if not isinstance(report, dict):
            return {
                "available": False,
                "error": str(error or self._usage_label("unknown")),
                "cost_evidence": "unknown",
                "token_evidence": "unknown",
                "usage_status": "unavailable",
                "coverage": {},
                "summary": {},
                "headroom": {},
            }
        report = self._usage_sanitize(report)
        identity = report.get("identity") or {}
        summary = report.get("summary") or {}
        coverage = report.get("coverage") or {}
        cumulative = (summary.get("cumulative") or {})
        known = (summary.get("known_cost") or {})
        dispatched = int(coverage.get("dispatched_attempts") or 0)
        partial = int(coverage.get("partial") or 0)
        missing = int(coverage.get("missing") or 0)
        status = ("unknown" if not dispatched else
                  "missing" if missing else
                  "partial" if partial else "complete")
        return {
            "available": True,
            "contract": report.get("contract"),
            "schema_version": report.get("schema_version"),
            "revision": identity.get("ledger_revision"),
            "revision_vector": identity.get("revision_vector"),
            "freshness": identity.get("freshness", "unknown"),
            "scope": (identity.get("query") or {}).get("scope", "unknown"),
            "coverage": dict(coverage),
            "summary": dict(summary),
            "detail": dict(report.get("detail") or {}),
            "headroom": dict(report.get("headroom") or {}),
            "known_cost": dict(known),
            "pending_maximum_liability": dict(
                summary.get("pending_maximum_liability") or {}),
            "cost_evidence": str(known.get("amount_source")
                                 or known.get("source") or "unknown"),
            "token_evidence": str(cumulative.get("evidence") or "unknown"),
            "usage_status": status,
            "error": "",
        }

    def _usage_telemetry_key(self, snapshot: dict) -> tuple:
        """Revision/evidence changes also invalidate the painted footer."""
        return (
            snapshot.get("usage_revision"),
            snapshot.get("usage_freshness"),
            snapshot.get("usage_status"),
            snapshot.get("cost_evidence"),
            snapshot.get("token_evidence"),
            snapshot.get("usage_missing_receipts"),
        )

    def _truecolor_on(self) -> bool:
        val = getattr(self, "truecolor", None)
        if val is not None:
            return bool(val)
        return True

    def _is_high_contrast(self) -> bool:
        return bool(
            getattr(self, "theme_name", "") in (
                "high_contrast_dark", "high_contrast_light")
        )

    def _theme_roles(self) -> dict[str, str]:
        theme = getattr(self, "theme", None)
        if not isinstance(theme, dict):
            theme = dict(themes_mod.BUILTIN_THEMES[themes_mod.DEFAULT_THEME])
        try:
            return themes_mod.derive_theme_roles(
                theme, high_contrast=self._is_high_contrast())
        except Exception:
            return themes_mod.derive_theme_roles(
                themes_mod.BUILTIN_THEMES[themes_mod.DEFAULT_THEME])

    def _surface_bg_hex(self, token: str = "bg") -> str:
        theme = getattr(self, "theme", None) or themes_mod.BUILTIN_THEMES[
            themes_mod.DEFAULT_THEME]
        return str(theme.get(token) or theme.get("bg") or "#0d1117")

    def _paint_theme_bg(self) -> bool:
        """True in full-screen interactive color mode unless inherited bg."""
        colors_on = getattr(self, "_colors_on", None)
        if callable(colors_on) and not colors_on():
            return False
        if getattr(self, "screen_reader", False):
            return False
        if not getattr(self, "interactive", False):
            return False
        return not bool(getattr(self, "inherit_background", False))

    def _paint_surface(self, text: str, width: int, *,
                       bg_token: str = "bg",
                       fg_token: str = "text") -> str:
        """Pad `text` to `width` cells and paint matching theme bg/fg through
        row padding and any nested SGR resets (`\\x1b[0m`)."""
        fitted = _fit_cell(text, width)
        if not self._paint_theme_bg():
            return fitted
        tc = self._truecolor_on()
        bg_hex = self._surface_bg_hex(bg_token)
        spec = resolve_semantic_style(
            fg_token, theme=getattr(self, "theme", None),
            roles=self._theme_roles(), bg=bg_hex,
            truecolor=tc, high_contrast=self._is_high_contrast())
        if tc:
            bg_sgr = themes_mod.ansi_bg(bg_hex, truecolor=True)
            fg_sgr = themes_mod.ansi_fg(spec["fg"], truecolor=True)
        else:
            bg_idx = themes_mod.nearest_ansi256(bg_hex)
            bg_sgr = f"\x1b[48;5;{bg_idx}m"
            fg_sgr = f"\x1b[38;5;{spec['ansi256_idx']}m"
        base_sgr = bg_sgr + fg_sgr

        # Re-apply base_sgr after any nested reset that is not at the very end.
        out: list[str] = [base_sgr]
        pos = 0
        n = len(fitted)
        ended_with_reset = False
        for m in _ANSI_SGR_RE.finditer(fitted):
            out.append(fitted[pos:m.start()])
            params = m.group(1)
            seq = m.group(0)
            is_end = m.end() == n
            if params in ("", "0"):
                if is_end:
                    out.append("\x1b[0m")
                    ended_with_reset = True
                else:
                    out.append("\x1b[0m" + base_sgr)
            else:
                parts = params.split(";")
                if parts[0] == "0" and len(parts) > 1:
                    out.append("\x1b[0m" + base_sgr + "\x1b[" + ";".join(parts[1:]) + "m")
                else:
                    out.append(seq)
            pos = m.end()
        if pos < n:
            out.append(fitted[pos:])
        if not ended_with_reset:
            out.append("\x1b[0m")
        return "".join(out)

    def _diff_style_kwargs(self, *, bg_token: str = "bg") -> dict:
        return {
            "color": bool(self._colors_on()),
            "theme": getattr(self, "theme", None),
            "roles": self._theme_roles(),
            "truecolor": self._truecolor_on(),
            "bg": self._surface_bg_hex(bg_token),
            "high_contrast": self._is_high_contrast(),
        }

    def _style_semantic(self, text: str, role: str, *, bold: bool = False,
                        underline: bool = False, bg_token: str = "bg") -> str:
        if not self._colors_on():
            return str(text)
        return apply_semantic_style(
            str(text), role,
            theme=getattr(self, "theme", None),
            roles=self._theme_roles(),
            truecolor=self._truecolor_on(),
            bg=self._surface_bg_hex(bg_token),
            high_contrast=self._is_high_contrast(),
            bold=bold, underline=underline)

    # --- telemetry ---------------------------------------------------------
    def telemetry(self) -> dict:
        """A tolerant snapshot of the client's live telemetry.

        Real `LLMClient` instances expose `telemetry()`; lightweight test
        doubles may expose only the fields. Both are accepted, and a missing
        field never raises while the UI is painting.
        """
        raw: dict = {}
        client = self.client
        if client is not None:
            fn = getattr(client, "telemetry", None)
            if callable(fn):
                try:
                    got = fn()
                    if isinstance(got, dict):
                        raw.update(got)
                except Exception:
                    pass
            for key in ("last_prompt_tokens", "last_completion_tokens",
                        "last_tok_per_s", "avg_tok_per_s", "context_tokens",
                        "context_utilization_pct", "cache_hit_pct",
                        "active_model_role", "stats", "last_elapsed_s"):
                if key in raw:
                    continue
                try:
                    raw[key] = getattr(client, key)
                except Exception:
                    continue

        stats = raw.get("stats")
        if not isinstance(stats, dict):
            try:
                stats = getattr(client, "stats", {}) or {}
            except Exception:
                stats = {}
        if not isinstance(stats, dict):
            stats = {}

        prompt = _as_int(raw.get("last_prompt_tokens"))
        completion = _as_int(raw.get("last_completion_tokens"))
        context = _as_int(raw.get("context_tokens"))
        if not context:
            context = _as_int(getattr(self.cfg, "context_tokens", 0))
        # Events are the live source of truth while a task runs; a test double
        # that only emits `call` events still moves the meter.
        if not prompt:
            prompt = self._event_prompt
        if not completion:
            completion = self._event_completion
        if self._context_override is not None:
            prompt = self._context_override
        raw_pct = raw.get("context_utilization_pct")
        pct = _as_float(raw_pct)
        if self._context_override is not None:
            pct = (prompt / context * 100) if context else 0.0
        elif context and (prompt and pct <= 0 or not isinstance(
                raw_pct, (int, float))):
            pct = prompt / context * 100
        pct = round(max(0.0, min(100.0, pct)), 1)

        avg = _as_float(raw.get("avg_tok_per_s"))
        if "avg_tok_per_s" not in raw:
            seconds = _as_float(stats.get("seconds"))
            avg = (_as_int(stats.get("completion_tokens")) / seconds
                   if seconds > 0 else 0.0)

        session_prompt = _as_int(raw.get("session_prompt_tokens"),
                                 _as_int(stats.get("prompt_tokens")))
        session_completion = _as_int(
            raw.get("session_completion_tokens"),
            _as_int(stats.get("completion_tokens")))
        if not session_prompt:
            session_prompt = self._event_session_prompt
        if not session_completion:
            session_completion = self._event_session_completion
        if not session_prompt and prompt:
            session_prompt = prompt
        if not session_completion and completion:
            session_completion = completion

        cache = raw.get("cache_hit_pct")
        if cache is None:
            total = _as_int(stats.get("prompt_tokens"))
            cached = _as_int(stats.get("cached_tokens"))
            if not total and self._event_session_prompt:
                total = self._event_session_prompt
                cached = self._event_cached
            cache = (cached / total * 100) if total else 0.0
        last_speed = _as_float(raw.get("last_tok_per_s"))
        if not last_speed:
            last_speed = self._event_speed
        cost = _as_float(stats.get("cost")) or self._event_cost
        active = self._event_active or raw.get("active_model_role", "worker")

        # ARCH-27: TTFT / prefill / decode / cache-write, from the client's
        # rich telemetry (WP-9005) or the per-call stats.
        ttft = _as_float(raw.get("ttft_s"))
        prefill = _as_float(raw.get("prefill_tok_per_sec"))
        decode = _as_float(raw.get("decode_tok_per_sec"))
        cache_write = _as_int(stats.get("cache_write_tokens"))

        result = {
            "last_prompt_tokens": prompt,
            "last_completion_tokens": completion,
            "context_tokens": context,
            "context_utilization_pct": pct,
            "last_tok_per_s": last_speed,
            "avg_tok_per_s": round(avg, 1),
            "session_prompt_tokens": session_prompt,
            "session_completion_tokens": session_completion,
            "cache_hit_pct": round(_as_float(cache), 1),
            "cost": cost,
            "active_model_role": active,
            "folds": int(self.folds),
            "ttft_s": round(ttft, 3),
            "prefill_tok_per_sec": round(prefill, 1),
            "decode_tok_per_sec": round(decode, 1),
            "cache_write_tokens": cache_write,
            "stats": stats,
        }
        # WP-9619: legacy numeric fields remain untouched for compatibility;
        # authoritative receipt evidence travels beside them explicitly.
        report = self._usage_report()
        evidence = self._usage_evidence_fields(
            report, getattr(self, "_usage_last_error", ""))
        identity = (report or {}).get("identity") or {}
        summary = (report or {}).get("summary") or {}
        result.update({
            "usage_report": report,
            "usage_evidence": evidence,
            "usage_revision": identity.get("ledger_revision"),
            "usage_freshness": identity.get("freshness", "unknown"),
            "usage_coverage": evidence.get("coverage") or {},
            "usage_known_cost": evidence.get("known_cost") or {},
            "usage_pending_maximum_liability": evidence.get(
                "pending_maximum_liability") or {},
            "usage_missing_receipts": summary.get("missing_receipts"),
            "usage_headroom": evidence.get("headroom") or {},
            "usage_status": evidence.get("usage_status", "unavailable"),
            "usage_error": evidence.get("error", ""),
            "usage_fail_closed": bool(
                getattr(self, "_usage_unbound_fail_closed", False)),
            "cost_evidence": evidence.get("cost_evidence", "unknown"),
            "token_evidence": evidence.get("token_evidence", "unknown"),
        })
        # WP-9902 Part A: live running usage while a task executes. Client
        # `stats` are session-cumulative and update as calls settle; the
        # per-event counters (`_event_*`) fill the gaps for lightweight test
        # doubles that never expose a client. Inclusive subagent spend and the
        # remaining strict-cap headroom come from the same usage report
        # revision already fetched above — never a second read, never a guess.
        headroom = result.get("usage_headroom")
        headroom = headroom if isinstance(headroom, dict) else {}
        constraints = [c for c in (headroom.get("constraints") or [])
                       if isinstance(c, dict)]
        remaining_usd = headroom.get("amount_usd")
        if remaining_usd is None:
            caps = [c for c in constraints
                    if c.get("remaining_usd") is not None]
            if caps:
                try:
                    remaining_usd = min(float(c.get("remaining_usd") or 0.0)
                                        for c in caps)
                except (TypeError, ValueError):
                    remaining_usd = None
        inclusive_usd = None
        for c in constraints:
            if str(c.get("name") or "").startswith("task_cap"):
                try:
                    inclusive_usd = float(c.get("committed_usd") or 0.0)
                except (TypeError, ValueError):
                    inclusive_usd = None
                break
        live_prompt = (_as_int(stats.get("prompt_tokens"))
                       or self._event_session_prompt)
        live_completion = (_as_int(stats.get("completion_tokens"))
                           or self._event_session_completion)
        result.update({
            "live_running": bool(getattr(self, "_task_running", False)),
            "live_tokens_in": live_prompt,
            "live_tokens_cached": (_as_int(stats.get("cached_tokens"))
                                   or self._event_cached),
            "live_tokens_out": live_completion,
            "live_tokens_reasoning": _as_int(stats.get("reasoning_tokens")),
            "live_tokens_total": (_as_int(stats.get("total_tokens"))
                                  or (live_prompt + live_completion)),
            "live_cost_usd": float(_as_float(stats.get("cost"))
                                   or self._event_cost),
            "live_inclusive_cost_usd": inclusive_usd,
            "live_headroom_usd": remaining_usd,
        })
        # WP-91103B: additive live counters shared with the GUI strip and the
        # CLI ribbon. Fresh input prefers an explicit stat; otherwise it is
        # the honest prompt-minus-cached-minus-cache-write read of the same
        # totals (never a guess beyond that, never double-counted with
        # cached or cache-write).
        live_cached = (_as_int(stats.get("cached_tokens")) or self._event_cached)
        live_write_fb = _as_int(stats.get("cache_write_tokens"))
        live_fresh = stats.get("fresh_input_tokens")
        if live_fresh is None:
            live_fresh = max(0, live_prompt - live_cached - live_write_fb) \
                if (live_cached or live_write_fb) else live_prompt
        result.update({
            "live_tokens_fresh": _as_int(live_fresh),
            "live_cache_write_tokens": _as_int(stats.get("cache_write_tokens")),
            "live_call_count": (_as_int(stats.get("call_count"))
                                or _as_int(stats.get("calls"))
                                # RenderMixin consumers (test doubles,
                                # embedders) need not own the TuiSession
                                # event counters -- degrade to 0, never crash.
                                or getattr(self, "_event_calls", 0)),
            "live_active_subagent_count": max(
                _as_int(stats.get("active_subagent_count")),
                getattr(self, "_event_active_subagents", 0)),
        })
        return result

    def _usage_token_text(self, tokens: dict, evidence: str,
                          missing_components=()) -> str:
        label = self._usage_label(evidence)
        if not isinstance(tokens, dict) or not tokens:
            return f"{self._usage_label('unknown')} [{label}]"
        prompt = tokens.get("prompt")
        completion = tokens.get("completion")
        total = tokens.get("total")
        if total is None:
            total = tokens.get("provider_total")
        if total is None and prompt is not None and completion is not None:
            try:
                total = int(prompt) + int(completion)
            except (TypeError, ValueError, OverflowError):
                total = None
        if evidence in ("unknown", "legacy_unverified"):
            # Numeric legacy subtotals may be useful, but are not confirmed
            # counts and must never be presented as an explicit zero.
            if any(isinstance(tokens.get(key), (int, float)) and tokens.get(key)
                   for key in ("prompt", "completion", "cached", "cache_write",
                               "reasoning", "provider_total")):
                subtotal = (f"{self._usage_number(prompt)} in / "
                            f"{self._usage_number(completion)} out")
                text = f"{self._usage_label('unknown')} (reported subtotal {subtotal})"
            else:
                text = self._usage_label("unknown")
        else:
            prefix = (self._usage_label("defensible_upper_bound") + " "
                      if evidence in ("estimated", "defensible_upper_bound") else "")
            text = (
                f"{prefix}{self._usage_number(prompt)} in / "
                f"{self._usage_number(completion)} out / "
                f"{self._usage_number(total)} total / "
                f"{self._usage_number(tokens.get('cached'))} cached / "
                f"{self._usage_number(tokens.get('cache_write'))} cache-write / "
                f"{self._usage_number(tokens.get('reasoning'))} reasoning"
            )
        missing = [str(item) for item in (missing_components or ()) if item]
        if missing:
            text += "; missing=" + ", ".join(missing)
        return f"{text} [{label}]"

    def _usage_pending_text(self, report: dict) -> str:
        summary = report.get("summary") or {}
        pending = summary.get("pending_maximum_liability")
        if not isinstance(pending, dict):
            return self._usage_label("unknown")
        micro = pending.get("amount_micro_usd")
        if micro is None:
            return self._usage_label("unknown")
        try:
            amount = int(micro)
        except (TypeError, ValueError, OverflowError):
            return self._usage_label("unknown")
        coverage = report.get("coverage") or {}
        incomplete = bool(summary.get("missing_receipts")
                          or coverage.get("missing"))
        reserved = pending.get("reserved_outstanding_micro_usd")
        try:
            reserved_amount = int(reserved or 0)
        except (TypeError, ValueError, OverflowError):
            reserved_amount = 0
        if amount == 0 and reserved_amount > 0:
            # Active holds are not settled charges. Never advertise their
            # absence as confirmed zero, and never add them to covered cost.
            return (f"{self._usage_money(reserved_amount)} "
                    f"[{self._usage_label('pending')}] "
                    f"(reserved outstanding; covered charges are separate)")
        if amount == 0:
            if incomplete:
                return self._usage_label("unknown")
            return f"{self._usage_money(0)} [{self._usage_label('confirmed_zero')}]"
        suffix = ""
        if reserved is not None:
            suffix = (f"; reserved outstanding {self._usage_money(reserved)} "
                      f"[{self._usage_label('pending')}]")
        return f"{self._usage_money(amount)} [{self._usage_label('pending')}]{suffix}"

    def _usage_protected_lines(self, report: dict) -> list[str]:
        summary = report.get("summary") or {}
        headroom = report.get("headroom") or {}
        protected = summary.get("protected_allocations")
        if not isinstance(protected, dict) or not protected:
            protected = headroom.get("protected_allocations")
        categories = protected.get("categories") if isinstance(protected, dict) else None
        if not isinstance(categories, dict) or not categories:
            categories = protected if isinstance(protected, dict) else {}
        label = self._usage_text("protected", "Protected allocations")
        if not categories:
            return [f"{label}: {self._usage_label('unknown')} "
                    f"[{self._usage_label('unknown')}]"]
        lines = []
        for name, raw in sorted(categories.items()):
            if isinstance(raw, dict):
                value = raw.get("remaining_usd")
                is_protected = bool(raw.get("protected", True))
            else:
                value = raw
                is_protected = True
            suffix = " [protected]" if is_protected else ""
            lines.append(f"  {name}: {self._usage_usd(value)}{suffix}")
        if isinstance(protected, dict) and protected.get("note"):
            lines.append(f"  {protected['note']}")
        return [label + ":", *lines]

    def _usage_report_text(self, report: dict | None, *,
                           detail: bool = True) -> str:
        """Render a UsageReport with explicit evidence and no zero defaults."""
        if not isinstance(report, dict):
            error = str(getattr(self, "_usage_last_error", "") or
                        self._usage_label("unknown"))
            error = self._usage_sanitize(error)
            message = self._usage_text(
                "error", "Usage evidence unavailable: {error}", error=error)
            return (f"{self._usage_text('title', 'Usage report')}: "
                    f"{self._usage_label('unknown')} [{self._usage_label('unknown')}]\n"
                    f"{message}")
        report = self._usage_sanitize(report)
        identity = report.get("identity") or {}
        query = identity.get("query") or {}
        revision = identity.get("ledger_revision")
        if revision is None and identity.get("revision_vector"):
            revision = "vector"
        revision_text = (str(revision) if revision == "vector"
                         else self._usage_number(revision))
        lines = [self._usage_text(
            "header",
            "Usage report [{contract}] revision {revision} scope={scope} "
            "timezone={tz} freshness={freshness}",
            contract=report.get("contract") or self._usage_label("unknown"),
            revision=revision_text,
            scope=query.get("scope") or self._usage_label("unknown"),
            tz=identity.get("timezone_reporting") or "UTC",
            freshness=identity.get("freshness") or self._usage_label("unknown"))]
        lines.append(self._usage_text("summary", "Summary"))
        coverage = report.get("coverage") or {}
        detail_block = report.get("detail") or {}
        unattributed = detail_block.get("unattributed")
        unattributed_text = (self._usage_number(len(unattributed))
                             if isinstance(unattributed, list)
                             else self._usage_label("unknown"))
        lines.append(self._usage_text(
            "coverage",
            "Coverage: dispatched={dispatched} complete={complete} "
            "partial={partial} missing={missing} unattributed={unattributed} "
            "pre_dispatch_refusals_excluded={excluded}",
            dispatched=self._usage_field(coverage, "dispatched_attempts"),
            complete=self._usage_field(coverage, "complete"),
            partial=self._usage_field(coverage, "partial"),
            missing=self._usage_field(coverage, "missing"),
            unattributed=unattributed_text,
            excluded=self._usage_field(
                coverage, "pre_dispatch_refusals_excluded")))
        summary = report.get("summary") or {}
        context = summary.get("context") or {}
        occupancy = context.get("occupancy_tokens")
        occupancy_text = (self._usage_label("unknown") if occupancy is None else
                          f"{self._usage_number(occupancy)} "
                          f"[{self._usage_label(context.get('occupancy_evidence'))}]")
        capacity = context.get("capacity_tokens")
        capacity_text = (self._usage_label("unknown") if capacity is None else
                         self._usage_number(capacity))
        lines.append(f"{self._usage_text('context', 'Context occupancy')}: "
                     f"{occupancy_text}; capacity={capacity_text}; "
                     f"source={context.get('source') or self._usage_label('unknown')}")
        cumulative = summary.get("cumulative") or {}
        cumulative_evidence = self._usage_label(
            str(cumulative.get("evidence") or "unknown"))
        lines.append(
            f"{self._usage_text('cumulative', 'Cumulative tokens')}: "
            f"{self._usage_number(cumulative.get('prompt_tokens'))} in / "
            f"{self._usage_number(cumulative.get('completion_tokens'))} out / "
            f"{self._usage_number(cumulative.get('cached_tokens'))} cached / "
            f"{self._usage_number(cumulative.get('cache_write_tokens'))} cache-write "
            f"[{cumulative_evidence}]")
        lines.append(f"{self._usage_text('cost', 'Known cost')}: "
                     f"{self._usage_cost_text(report)}")
        lines.append(f"{self._usage_text('pending', 'Pending maximum liability')}: "
                     f"{self._usage_pending_text(report)}")
        provisional = summary.get("provisional")
        if isinstance(provisional, dict):
            provisional_text = (
                f"{self._usage_field(provisional, 'partial_usage_attempts')} "
                f"partial attempt(s) [{self._usage_label('provisional')}]")
        else:
            provisional_text = (f"{self._usage_label('unknown')} "
                                f"[{self._usage_label('provisional')}]")
        lines.append(f"{self._usage_text('provisional', 'Provisional')}: "
                     f"{provisional_text}")
        flat = summary.get("flat_rate_quota")
        if isinstance(flat, dict):
            flat_text = (f"{self._usage_field(flat, 'calls')} calls / "
                         f"{self._usage_field(flat, 'tokens')} tokens "
                         f"[{self._usage_label('flat-rate')}]")
        else:
            flat_text = (f"{self._usage_label('unknown')} "
                         f"[{self._usage_label('flat-rate')}]")
        lines.append(f"{self._usage_text('flat_rate', 'Flat-rate quota')}: {flat_text}")
        local = summary.get("local_usage")
        if isinstance(local, dict):
            local_text = (f"{self._usage_field(local, 'calls')} calls / "
                          f"{self._usage_number(local.get('seconds'))} seconds "
                          f"[{self._usage_label('local')}]")
        else:
            local_text = (f"{self._usage_label('unknown')} "
                          f"[{self._usage_label('local')}]")
        lines.append(f"{self._usage_text('local', 'Local usage')}: {local_text}")
        electricity = summary.get("electricity_estimate")
        if isinstance(electricity, dict):
            electricity_text = (
                f"{self._usage_number(electricity.get('kwh'))} kWh / "
                f"{self._usage_usd(electricity.get('usd'))} "
                f"[{self._usage_label('provisional')}]")
        else:
            electricity_text = (f"{self._usage_label('unknown')} "
                                f"[{self._usage_label('provisional')}]")
        lines.append(f"{self._usage_text('electricity', 'Electricity estimate')}: "
                     f"{electricity_text}")
        if "missing_receipts" in summary:
            missing_receipts = summary.get("missing_receipts")
            receipt_text = self._usage_number(missing_receipts)
            try:
                if int(missing_receipts or 0) > 0:
                    receipt_text += f" [{self._usage_label('pending')}]"
            except (TypeError, ValueError):
                pass
        else:
            receipt_text = self._usage_label("unknown")
        lines.append(f"{self._usage_text('missing_receipts', 'Missing receipts')}: "
                     f"{receipt_text}")
        lines.extend(self._usage_protected_lines(report))
        headroom = report.get("headroom") or {}
        hr_status = str(headroom.get("status") or self._usage_label("unknown"))
        hr_amount = headroom.get("amount_micro_usd")
        if hr_amount is not None:
            if "guarantee" in headroom:
                hr_label = self._usage_label(
                    "confirmed" if bool(headroom.get("guarantee")) else "estimated")
            else:
                hr_label = self._usage_label("unknown")
            hr_text = f"{self._usage_money(hr_amount)} [{hr_label}]"
        else:
            hr_text = (f"{self._usage_label('unknown')} "
                       f"[{self._usage_label('unknown')}]")
        lines.append(
            f"{self._usage_text('headroom', 'Headroom')}: {hr_status} {hr_text}; "
            f"enforcement={headroom.get('enforcement') or self._usage_label('unknown')}; "
            f"guarantee={headroom.get('guarantee') if 'guarantee' in headroom else self._usage_label('unknown')}"
            + (f"; reason={headroom['reason']}" if headroom.get("reason") else ""))
        adjustments = detail_block.get("adjustments")
        correction_count = (self._usage_number(len(adjustments))
                            if isinstance(adjustments, list)
                            else self._usage_label("unknown"))
        lines.append(self._usage_text(
            "corrections", "Corrections: {count}", count=correction_count))
        known = summary.get("known_cost") or {}
        money_evidence = str(known.get("amount_source")
                             or known.get("source") or "unknown")
        lines.append(
            f"{self._usage_text('evidence', 'Evidence')}: "
            f"tokens={self._usage_label(str((summary.get('cumulative') or {}).get('evidence') or 'unknown'))}; "
            f"money={self._usage_label(money_evidence)}; "
            f"revision={revision if revision is not None else self._usage_label('unknown')}; "
            f"freshness={identity.get('freshness') or self._usage_label('unknown')}")
        updated = summary.get("last_update", identity.get("last_sync"))
        if updated is None:
            updated_text = self._usage_label("unknown")
        else:
            try:
                updated_text = time.strftime(
                    "%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(updated)))
            except (TypeError, ValueError, OverflowError, OSError):
                updated_text = self._usage_label("unknown")
        lines.append(f"{self._usage_text('last_update', 'Last update')}: {updated_text}")
        for warning in report.get("warnings") or []:
            lines.append(f"{self._usage_text('warning', 'Warning')}: {warning}")
        if detail:
            lines.extend(self._usage_detail_lines(report))
        return "\n".join(lines)

    def _usage_attempt_cost_text(self, row: dict) -> str:
        mode = str(row.get("billing_mode") or "")
        cost = row.get("cost") or {}
        money = row.get("money_evidence") or {}
        source = str(cost.get("amount_source")
                     or money.get("amount_source") or "")
        if mode in ("flat_rate_quota", "token_plan", "subscription"):
            return self._usage_label("flat-rate") + f" [{self._usage_label('flat-rate')}]"
        if mode == "local_gpu":
            return self._usage_label("local") + f" [{self._usage_label('local')}]"
        actual = cost.get("actual_micro_usd")
        if actual is not None:
            try:
                if int(actual) == 0:
                    return (f"{self._usage_money(0)} "
                            f"[{self._usage_label('confirmed_zero')}] "
                            f"[{self._usage_label(source)}]")
            except (TypeError, ValueError):
                return self._usage_label("unknown")
            return f"{self._usage_money(actual)} [{self._usage_label(source)}]"
        retained = cost.get("retained_liability_micro_usd")
        if retained is not None:
            try:
                if int(retained) > 0:
                    return (f"{self._usage_money(retained)} "
                            f"[{self._usage_label('pending')}]")
            except (TypeError, ValueError):
                return self._usage_label("unknown")
        estimated = cost.get("estimated_usd")
        if estimated is not None:
            return (f"{self._usage_label('defensible_upper_bound')} "
                    f"{self._usage_usd(estimated)} "
                    f"[{self._usage_label('usage_estimated')}] "
                    f"[{self._usage_label('provisional')}]")
        return self._usage_label("unknown")

    def _usage_detail_lines(self, report: dict) -> list[str]:
        report = self._usage_sanitize(report)
        detail = report.get("detail") or {}
        lines = [self._usage_text("detail", "Detail")]
        attempts = detail.get("attempts")
        if not isinstance(attempts, list):
            lines.append(f"{self._usage_text('attempts', 'Attempts')}: "
                         f"{self._usage_label('unknown')}")
            attempts = []
        else:
            lines.append(self._usage_text(
                "attempts", "Attempts: {count}", count=len(attempts)))
        for row in attempts:
            if not isinstance(row, dict):
                lines.append(f"  {self._usage_label('unknown')}")
                continue
            tokens = row.get("tokens") or {}
            cost = row.get("cost") or {}
            money = row.get("money_evidence") or {}
            source = str(cost.get("amount_source")
                         or money.get("amount_source") or "unknown")
            mode = str(row.get("billing_mode") or "unknown")
            mode_label = (self._usage_label("flat-rate") if mode in (
                "flat_rate_quota", "token_plan", "subscription") else
                self._usage_label("local") if mode == "local_gpu" else
                self._usage_label("calculated") if mode == "metered_api" else
                self._usage_label("unknown"))
            lines.append(
                f"  - attempt={row.get('attempt_id') or '-'} "
                f"entry={row.get('entry_id') or '-'} "
                f"status={row.get('status') or '-'} mode={mode_label}")
            lines.append(
                "    lineage: "
                f"root={row.get('root_task_id') or '-'} "
                f"child={row.get('child_id') or '-'} "
                f"parent={row.get('parent_task_id') or '-'} "
                f"session={row.get('session_id') or '-'} "
                f"campaign={row.get('campaign_id') or '-'} "
                f"actor={row.get('actor') or '-'} "
                f"role={row.get('role') or '-'} site={row.get('site') or '-'}")
            lines.append(
                f"    model={row.get('model') or '-'} "
                f"version={row.get('model_version') or '-'} "
                f"provider={row.get('provider') or '-'} "
                f"upstream={row.get('upstream') or '-'}")
            lines.append(
                "    tokens: " + self._usage_token_text(
                    tokens, str(row.get("token_evidence") or "unknown"),
                    row.get("missing_usage_components") or ()))
            lines.append(f"    cost: {self._usage_attempt_cost_text(row)}")
            lines.append(
                f"    evidence: tokens={self._usage_label(str(row.get('token_evidence') or 'unknown'))}; "
                f"money={self._usage_label(source)}; "
                f"usage_status={row.get('usage_status') or self._usage_label('unknown')}; "
                f"price_status={row.get('price_status') or self._usage_label('unknown')}")
            corrections = row.get("corrections")
            if isinstance(corrections, list) and corrections:
                lines.append("    corrections: " + ", ".join(
                    str(item) for item in corrections))
        own = detail.get("own") or {}
        inclusive = detail.get("inclusive") or {}
        lines.append(
            f"{self._usage_text('own', 'Own')}: "
            f"attempts={self._usage_field(own, 'attempts')} "
            f"settled={self._usage_money(own.get('settled_micro_usd'))} "
            f"[{self._usage_label('calculated')}]; "
            f"{self._usage_text('inclusive', 'Inclusive')}: "
            f"attempts={self._usage_field(inclusive, 'attempts')} "
            f"settled={self._usage_money(inclusive.get('settled_micro_usd'))} "
            f"[{self._usage_label('calculated')}]")
        unattributed = detail.get("unattributed")
        lines.append(f"{self._usage_text('unattributed', 'Unattributed')}: "
                     + (", ".join(str(item) for item in unattributed)
                        if isinstance(unattributed, list) and unattributed else
                        "0" if isinstance(unattributed, list) else
                        self._usage_label("unknown")))
        lineage = detail.get("lineage") or {}
        if lineage:
            lines.append(
                f"{self._usage_text('lineage', 'Lineage')}: "
                f"descendants={self._usage_number(len(lineage.get('descendant_children') or []))} "
                f"grandchildren={self._usage_number(len(lineage.get('grandchildren') or []))} "
                f"cycles={self._usage_number(len(lineage.get('cycles') or []))} "
                f"orphans={self._usage_number(len(lineage.get('orphans') or []))} "
                f"unavailable={self._usage_number(len(lineage.get('unavailable_evidence') or []))}")
        lines.extend(self._usage_rollup_lines(report))
        adjustments = detail.get("adjustments")
        if isinstance(adjustments, list):
            for adjustment in adjustments:
                if not isinstance(adjustment, dict):
                    continue
                lines.append(
                    f"  correction={adjustment.get('adjustment_id') or '-'} "
                    f"source={adjustment.get('source_id') or '-'} "
                    f"sequence={adjustment.get('sequence') if adjustment.get('sequence') is not None else self._usage_label('unknown')} "
                    f"version={adjustment.get('version') if adjustment.get('version') is not None else self._usage_label('unknown')} "
                    f"target={adjustment.get('target_entry_id') or adjustment.get('reservation_id') or '-'} "
                    f"[{self._usage_label('reported')}]")
        comparison = report.get("statement_comparison")
        if isinstance(comparison, dict):
            lines.append(self._usage_text("statement", "Statement comparison"))
            for key in ("matched", "differing", "unmatched_ledger", "account_only"):
                values = comparison.get(key)
                count = (len(values) if isinstance(values, list)
                         else self._usage_label("unknown"))
                label = (self._usage_label("invoice-matched") if key == "matched"
                         else self._usage_label("pending") if key == "differing"
                         else self._usage_label("unknown"))
                lines.append(f"  {key}: {count} [{label}]")
            if comparison.get("note"):
                lines.append(f"  {comparison['note']}")
        return lines

    def _usage_rollup_lines(self, report: dict) -> list[str]:
        detail = report.get("detail") or {}
        rollups = detail.get("rollups")
        lines = []
        if not isinstance(rollups, dict):
            return [f"{self._usage_text('rollups', 'Rollups')}: "
                    f"{self._usage_label('unknown')}"]
        for key in sorted(rollups):
            buckets = rollups.get(key)
            lines.append(f"{key}:")
            if not isinstance(buckets, dict):
                lines.append(f"  {self._usage_label('unknown')}")
                continue
            if not buckets:
                lines.append("  (none)")
                continue
            for name, row in sorted(buckets.items()):
                row = row if isinstance(row, dict) else {}
                lines.append(
                    f"  {name}: attempts={self._usage_field(row, 'attempts')} "
                    f"complete={self._usage_field(row, 'complete')} "
                    f"partial={self._usage_field(row, 'partial')} "
                    f"missing={self._usage_field(row, 'missing')} "
                    f"settled={self._usage_money(row.get('settled_micro_usd'))} "
                    f"[{self._usage_label('calculated')}] "
                    f"pending={self._usage_money(row.get('retained_liability_micro_usd'))} "
                    f"[{self._usage_label('pending')}]")
        # The shared schema groups by model; add the model-version drill-down
        # from the same canonical attempt rows without inventing another total.
        attempts = detail.get("attempts") or []
        versions: dict[str, dict[str, int]] = {}
        for row in attempts:
            if not isinstance(row, dict):
                continue
            name = (f"{row.get('model') or 'unknown'}@"
                    f"{row.get('model_version') or 'unknown'}")
            bucket = versions.setdefault(name, {
                "attempts": 0, "settled": 0, "pending": 0})
            bucket["attempts"] += 1
            cost = row.get("cost") or {}
            bucket["settled"] += int(cost.get("actual_micro_usd") or 0)
            bucket["pending"] += int(cost.get("retained_liability_micro_usd") or 0)
        if versions:
            lines.append("by_model_version:")
            for name, row in sorted(versions.items()):
                lines.append(
                    f"  {name}: attempts={row['attempts']} "
                    f"settled={self._usage_money(row['settled'])} "
                    f"[{self._usage_label('calculated')}] "
                    f"pending={self._usage_money(row['pending'])} "
                    f"[{self._usage_label('pending')}]")
        return lines

    def _append_usage_text(self, text: str) -> None:
        """Append bounded transcript entries without cutting evidence away."""
        remaining = str(text or "")
        while len(remaining) > 8000:
            cut = remaining.rfind("\n", 0, 8000)
            if cut < 4000:
                cut = 8000
            self._append(remaining[:cut], "usage")
            remaining = remaining[cut:].lstrip("\n")
        if remaining:
            self._append(remaining, "usage")

    def context_bar(self, pct: float | None = None, width: int = 16) -> str:
        """The plain `[████░░░░]` meter, useful to tests and callers."""
        if pct is None:
            pct = self.telemetry()["context_utilization_pct"]
        return _meter(pct, width)[0]

    def _footer_row_count(self, height: int | None = None) -> int:
        h = height if height is not None else self._size()[1]
        if int(h) < 15 or getattr(self, "interactive", False):
            return 1
        return 2

    def _usage_telemetry_cost(self, telemetry: dict) -> str:
        report = telemetry.get("usage_report")
        if isinstance(report, dict):
            return self._usage_cost_text(report)
        if telemetry.get("usage_fail_closed"):
            return self._usage_label("unknown")
        stats = telemetry.get("stats")
        stats = stats if isinstance(stats, dict) else {}
        cost = _as_float(telemetry.get("cost"))
        missing = bool(stats.get("usage_missing_calls")) or str(
            stats.get("usage_status") or "") in ("missing", "partial")
        if stats.get("usage_reported") is False:
            missing = True
        if missing:
            if cost > 0 and stats.get("estimated"):
                return (f"{self._usage_label('defensible_upper_bound')} ${cost:.4f} "
                        f"[{self._usage_label('provisional')}]")
            return f"cost {self._usage_label('unknown')}"
        if cost == 0 and stats.get("usage_complete_calls"):
            return f"$0.0000 [{self._usage_label('confirmed_zero')}]"
        if cost or stats.get("usage_complete_calls"):
            return f"${cost:.4f}"
        return ""

    def telemetry_lines(self, width: int | None = None,
                        height: int | None = None) -> list[str]:
        """The footer rows, scaled by viewport width and height."""
        def_w, def_h = self._size()
        width = width or def_w
        height = height or def_h
        footer_rows = self._footer_row_count(height)
        if self._control_remote:
            state = self._control_snapshot or {}
            info = self._control_lines(state)
            footer = [info[2]]
            _, _, permissions, reviews = _control_pending(state)
            if permissions or reviews:
                footer[0] = f"Permissions {permissions} · reviews {reviews} · {footer[0]}"
            if footer_rows > 1:
                footer.append(info[3])
            return [_ellipsis_cell(line, width) for line in footer]
        t = self.telemetry()
        pct = t["context_utilization_pct"]
        bar, _color, state = _meter(pct, 16)
        meter_token = ("danger" if state == "high"
                       else "warning" if state == "warn" else "success")
        painted = self._style(bar, meter_token)
        prompt = t["last_prompt_tokens"]
        completion = t["last_completion_tokens"]
        context = t["context_tokens"]
        speed = t["last_tok_per_s"]
        avg = t["avg_tok_per_s"]
        cache = t["cache_hit_pct"]
        folds = t["folds"]
        active = _active_label(t["active_model_role"])
        cost = t["cost"]
        cost_text = self._usage_telemetry_cost(t)
        if cost_text and not getattr(self, "interactive", False):
            active += f" ({cost_text})"
        state_note = (self._style(" !HIGH", "danger", bold=True)
                      if state == "high" else
                      self._style(" !WARN", "warning", bold=True)
                      if state == "warn" else "")
        active_text = self._style(active, "accent")
        label = lambda text: self._style(text, "muted")  # noqa: E731
        # WP-9902 Part A: live running usage segments — only while a task
        # executes, width-budgeted so narrow terminals fall back to the
        # compact variant or none (never overflow, never clipped mid-glyph).
        def _live_segments():
            if not t.get("live_running"):
                return []
            t_in = t.get("live_tokens_in") or 0
            t_out = t.get("live_tokens_out") or 0
            t_cached = t.get("live_tokens_cached") or 0
            t_fresh = t.get("live_tokens_fresh") or 0
            t_cw = t.get("live_cache_write_tokens") or 0
            t_reason = t.get("live_tokens_reasoning") or 0
            t_total = t.get("live_tokens_total") or 0
            t_cost = float(t.get("live_cost_usd") or 0.0)
            t_calls = t.get("live_call_count") or 0
            t_subs = t.get("live_active_subagent_count") or 0
            if not (t_total or t_out):
                return []
            headroom = t.get("live_headroom_usd")
            head = (f" left ${headroom:.4f}"
                    if isinstance(headroom, (int, float)) and headroom > 0
                    else "")
            inclusive = t.get("live_inclusive_cost_usd")
            cost = f"${t_cost:.4f}"
            if (isinstance(inclusive, (int, float)) and inclusive > t_cost):
                cost += f" (incl ${inclusive:.4f})"
            full = (f"{t_in:,}" + (f"+{t_cached:,}c" if t_cached else "")
                    + (f"+{t_fresh:,}f" if t_fresh else "")
                    + (f"+{t_cw:,}w" if t_cw else "")
                    + f"/{t_out:,}o" + (f"+{t_reason:,}r" if t_reason else ""))
            calls_txt = (f" {t_calls:,} calls"
                         + (f" · {t_subs} agents" if t_subs else "")
                         if (t_calls or t_subs) else "")
            live_lbl = self._tt("tui.footer.live", "Live")
            compact = (
                f"{live_lbl} {_compact_tokens(t_total)} tok "
                f"${t_cost:.4f}"
                + (f"/${inclusive:.4f}"
                   if isinstance(inclusive, (int, float)) and inclusive > 0
                   else "")
                + (f" {t_calls:,}c" if t_calls else "")
                + (f"·{t_subs}a" if t_subs else "")
                + head)
            mid = (f"{live_lbl} {_compact_tokens(t_total)} tok"
                   + (f" {_compact_tokens(t_fresh)}f" if t_fresh else "")
                   + (f" {_compact_tokens(t_cached)}c" if t_cached else "")
                   + (f" {_compact_tokens(t_cw)}w" if t_cw else "")
                   + f" ${t_cost:.4f}"
                   + (f"/${inclusive:.4f}"
                      if isinstance(inclusive, (int, float)) and inclusive > 0
                      else "")
                   + calls_txt + head)
            return [f"{live_lbl} {full}{calls_txt} {cost}" + head, mid, compact]

        turn_label = label(i18n.t("tui.footer.turn", lang=self.lang))
        session_label = label(i18n.t("tui.footer.session", lang=self.lang))
        sess_label = label(i18n.t("tui.footer.sess", lang=self.lang))
        input_label = i18n.t("tui.footer.in", lang=self.lang)
        output_label = i18n.t("tui.footer.out", lang=self.lang)
        ctx_label = label(self._tt("tui.footer.ctx", "Ctx:"))
        speed_label = label(self._tt("tui.footer.speed", "Speed:"))
        kv_label = label(self._tt("tui.footer.kv", "KV Cache:"))
        kv_short = label(self._tt("tui.footer.kv_short", "KV:"))
        folds_label = label(self._tt("tui.footer.folds", "Folds:"))
        active_label_t = label(self._tt("tui.footer.active", "Active:"))

        if getattr(self, "interactive", False):
            self._hardware_snapshot()  # Keep /status warm without blocking paint.
            status = self._session_attention().upper()
            if status == "WAITING_PERMISSION":
                status = "APPROVAL"
            left = self._tt("gui.tele.left", "left")
            remaining = f"{100 - pct:.1f}% {left}" if context else "—"
            shown_cost = cost_text or f"${cost:.4f}"
            fixed = f"{ctx_label} {remaining}{state_note} | {shown_cost} | {status} | "
            if width - _display_width(fixed) < 17:
                fixed = f"{remaining}{state_note} {shown_cost} {status} "
            more = "  /status"
            # Live running usage only when it fits without squeezing the
            # identity column below 12 cells.
            for seg in _live_segments():
                cand = f"{fixed}{self._style(seg, 'muted')} | "
                if width - _display_width(cand + more) >= 12:
                    fixed = cand
                    break
            room = width - _display_width(fixed + more)
            identity = self.profile
            if active and _display_width(f"{identity} · {active}") <= room:
                identity += f" · {active}"
            profile = _ellipsis_cell(identity, max(1, room))
            return [fixed + self._style(profile, "accent") + more]

        if footer_rows == 1:
            line1 = (f"{ctx_label} {pct:.1f}%{state_note} | "
                     f"{turn_label} +{prompt:,}/+{completion:,} | "
                     f"{active_text}")
            for seg in _live_segments():
                cand = f"{line1} | {self._style(seg, 'muted')}"
                if _display_width(cand) <= width:
                    line1 = cand
                    break
            return [_ellipsis_cell(line1, width)]

        if width >= 120:
            loop_badge = self._loop_badge()
            line1 = (
                f"{ctx_label} {painted} {prompt:,} / {context:,} "
                f"({pct:.1f}%) | {turn_label} +{prompt:,} {input_label} / "
                f"+{completion:,} {output_label} | "
                f"{speed_label} {speed:.1f} tok/s "
                f"(avg {avg:.1f} tok/s){state_note}")
            line2 = (
                f"{session_label} "
                f"{_compact_tokens(t['session_prompt_tokens'])} "
                f"{input_label} / "
                f"{_compact_tokens(t['session_completion_tokens'])} "
                f"{output_label} | "
                f"{kv_label} {cache:.0f}% | "
                f"{folds_label} {folds} | {active_label_t} "
                f"{active_text}"
                + (f" | {loop_badge}" if loop_badge else ""))
            for seg in _live_segments():
                cand = f"{line1} | {self._style(seg, 'muted')}"
                if _display_width(cand) <= width:
                    line1 = cand
                    break
        else:
            line1 = (f"{ctx_label} {prompt:,} / {context:,} ({pct:.1f}%) "
                     f"{painted} {speed:.1f} tok/s{state_note}")
            line2 = (f"{turn_label} +{prompt:,}/+{completion:,} | "
                     f"{sess_label} "
                     f"{_compact_tokens(t['session_prompt_tokens'])}/"
                     f"{_compact_tokens(t['session_completion_tokens'])} | "
                     f"{kv_short} {cache:.0f}% | {active_text}")
            for seg in _live_segments():
                cand = f"{line2} | {self._style(seg, 'muted')}"
                if _display_width(cand) <= width:
                    line2 = cand
                    break
        return [line1, line2]

    def _hardware_snapshot(self) -> dict:
        """Return cached VRAM/RAM from `servers.get_hardware_memory`, refreshing
        on a background poller so sysfs/nvidia-smi/rocm-smi reads never block
        `render_frame()`."""
        now = time.monotonic()
        lock = self._get_telemetry_lock()
        with lock:
            cached = getattr(self, "_hw_mem", None)
            ts = float(getattr(self, "_hw_mem_ts", 0.0) or 0.0)
            inflight = bool(getattr(self, "_hw_inflight", False))
            closed = bool(getattr(self, "_closed", False))
            need_refresh = (
                (cached is None or (now - ts) >= 3.0)
                and not inflight
                and not closed
            )
            if need_refresh:
                self._hw_inflight = True
        if need_refresh:
            self._start_hw_poll()
        return cached if isinstance(cached, dict) else {}

    def _start_hw_poll(self) -> None:
        def _worker() -> None:
            try:
                mem = servers_mod.get_hardware_memory()
                if not isinstance(mem, dict):
                    mem = {}
            except Exception:
                mem = {}
            lock = self._get_telemetry_lock()
            with lock:
                self._hw_inflight = False
                if getattr(self, "_closed", False):
                    return
                prev = getattr(self, "_hw_mem", None)
                self._hw_mem = mem
                self._hw_mem_ts = time.monotonic()
                if prev != mem:
                    self._dirty = True

        threading.Thread(
            target=_worker, name="pdc-tui-hw-poll", daemon=True
        ).start()

    def _hardware_perf_line(self, t: dict, width: int) -> str:
        label = lambda text: self._style(text, "muted")  # noqa: E731
        mem = self._hardware_snapshot()
        vram = (mem.get("vram") or {}) if isinstance(mem, dict) else {}
        ram = (mem.get("ram") or {}) if isinstance(mem, dict) else {}
        hw = (f"VRAM: {vram.get('used_gb', 0):.1f}/{vram.get('total_gb', 0):.1f}G "
              f"RAM: {ram.get('used_gb', 0):.1f}/{ram.get('total_gb', 0):.1f}G")
        perf = (f"TTFT {t['ttft_s']:.2f}s \u00b7 prefill "
                f"{t['prefill_tok_per_sec']:.0f} tok/s \u00b7 decode "
                f"{t['decode_tok_per_sec']:.0f} tok/s \u00b7 cache-write "
                f"{_compact_tokens(t['cache_write_tokens'])}")
        if width >= 120:
            return (f"{label(self._tt('tui.footer.hw', 'HW:'))} {hw} | "
                    f"{label(self._tt('tui.footer.perf', 'Perf:'))} {perf}")
        compact = (f"TTFT {t['ttft_s']:.2f}s \u00b7 "
                   f"decode {t['decode_tok_per_sec']:.0f} tok/s")
        return (f"{label(self._tt('tui.footer.hw', 'HW:'))} {hw} \u00b7 "
                f"{compact}")

    # --- header ------------------------------------------------------------
    def _git_state(self) -> dict:
        """Return cached git status, refreshing on a background poller so
        `git status` never blocks `render_frame()`."""
        now = time.time()
        lock = self._get_telemetry_lock()
        with lock:
            raw_cache = getattr(self, "_git_cache", (0.0, {}))
            if isinstance(raw_cache, tuple) and len(raw_cache) == 2:
                fetched, cached = raw_cache
            else:
                fetched, cached = 0.0, {}
            inflight = bool(getattr(self, "_git_inflight", False))
            closed = bool(getattr(self, "_closed", False))
            need_refresh = (
                (not fetched or (now - float(fetched)) >= 2.0)
                and not inflight
                and not closed
            )
            if need_refresh:
                self._git_inflight = True
        if need_refresh:
            self._start_git_poll()
        return dict(cached) if isinstance(cached, dict) and cached else dict(_EMPTY_GIT_STATE)

    def _start_git_poll(self) -> None:
        root = getattr(self, "root", None)

        def _worker() -> None:
            if root is None:
                state = dict(_EMPTY_GIT_STATE)
            else:
                try:
                    state = gitinfo.status(root)
                    if not isinstance(state, dict):
                        state = dict(_EMPTY_GIT_STATE)
                except Exception:
                    state = dict(_EMPTY_GIT_STATE)
            lock = self._get_telemetry_lock()
            with lock:
                self._git_inflight = False
                if getattr(self, "_closed", False):
                    return
                prev_raw = getattr(self, "_git_cache", (0.0, {}))
                prev = (prev_raw[1]
                        if isinstance(prev_raw, tuple) and len(prev_raw) == 2
                        else {})
                self._git_cache = (time.time(), state)
                if prev != state:
                    self._dirty = True

        threading.Thread(
            target=_worker, name="pdc-tui-git-poll", daemon=True
        ).start()

    def _calibration_progress_badge(self) -> str:
        """WP-9900A: live local-calibration progress badge, or "" when idle.

        Consumes the {phase, step, total, message, percent, profile, done}
        progress contract; every field is optional and read defensively, so
        an older emitter (or a callback not yet wired) leaves the classic
        badge untouched instead of showing a silent wait."""
        prog = getattr(self, "_calibration_progress", None)
        if not isinstance(prog, dict) or prog.get("done"):
            return ""
        step = _as_int(prog.get("step"), 0)
        total = _as_int(prog.get("total"), 0)
        pct = _as_float(prog.get("percent"), 0.0)
        message = str(prog.get("message") or "").strip()
        phase = str(prog.get("phase") or "").strip()
        parts = []
        if step > 0:
            parts.append(f"step {step}" + (f"/{total}" if total > 0 else ""))
        if pct > 0:
            parts.append(f"{min(100.0, max(0.0, pct)):.0f}%")
        if message:
            parts.append(message[:48])
        elif phase:
            parts.append(phase[:24])
        return "\u2699 Calibrating" + (
            " \u00b7 " + " \u00b7 ".join(parts) if parts else "")

    def _chat_intent_label(self) -> str:
        """WP-9900A: two primary composer intents on the default surface.

        `auto-route` reads as the smart default Build/Edit and `ask` as the
        strictly read-only Plan/Ask; every advanced mode (task, auto, plan)
        keeps its raw name so the header stays honest about what will run."""
        mode = str(getattr(self, "chat_mode", "auto-route") or "auto-route")
        labels = {
            "auto-route": self._tt("tui.chat_intent.build", "Build/Edit"),
            "ask": self._tt("tui.chat_intent.plan", "Plan/Ask"),
        }
        return labels.get(mode, mode)

    def _calibration_badge(self) -> str:
        # WP-9900A: a running local calibration shows live progress in the
        # header instead of a silent wait (or a stale Uncalibrated badge).
        live = self._calibration_progress_badge()
        if live:
            return live
        try:
            from .. import imagegen
            if imagegen.profile_is_image_model(self.cfg):
                card = None
                try:
                    card = modelcard.load(self.cfg)
                except Exception:
                    card = None
                if not isinstance(card, dict):
                    card = getattr(self.cfg, "_card", None)
                if isinstance(card, dict):
                    try:
                        meta = modelcard.card_meta(card)
                    except Exception:
                        meta = {}
                    if isinstance(meta, dict) and meta.get("image_ok") is True:
                        return "\U0001f3a8 Image \u2713"
                    measured = card.get("measured") if isinstance(
                        card.get("measured"), dict) else {}
                    failed = (
                        measured.get("image_ok") is False
                        or bool(card.get("image_error"))
                        or bool(card.get("notes"))
                        or bool(isinstance(meta, dict) and meta.get("image_error"))
                    )
                    if failed:
                        return "\U0001f3a8 Image \u2717"
                return "\U0001f3a8 Image"
        except Exception:
            pass
        try:
            hosted = bool(getattr(self.cfg, "_hosted_server", False))
            if not hosted and hasattr(roles_mod, "profile_is_hosted"):
                hosted = roles_mod.profile_is_hosted(
                    self.cfg, getattr(self.cfg, "active_profile", "") or "")
        except Exception:
            hosted = False
        if not hosted:
            # B-38/H5-36: `profile_is_hosted` inherits the config's local
            # provider label, so a remote URL under `provider = "lemonade"`
            # can read as local. The session's host-first check is stricter.
            try:
                local_check = getattr(self, "_current_target_is_local", None)
                if callable(local_check) and not local_check():
                    hosted = True
            except Exception:
                pass
        if hosted:
            return "\u2601 [HOSTED]"
        # ARCH-27: reflect calibration honestly — check the saved card (and a
        # card already applied onto the config) instead of claiming every local
        # model is "✓ Calibrated".
        card = None
        try:
            card = modelcard.load(self.cfg)
        except Exception:
            card = None
        if not isinstance(card, dict):
            card = getattr(self.cfg, "_card", None)
        if not isinstance(card, dict) or not card.get("measured"):
            return "\u2717 Uncalibrated"
        if card.get("_needs_recalibrate"):
            return "\u26a0 Recalibrate"
        return "\u2713 Calibrated"

    def _compose_header_line(self, segments: list[dict], width: int) -> str:
        """Join styled header segments within `width`.

        Flexible segments shrink first with an ellipsis; optional segments are
        dropped lowest-priority-first; pinned segments (brand/mode badge) stay.
        """
        sep = self._style(" \u2502 ", "muted")
        sep_w = _display_width(sep)
        segs = [dict(seg) for seg in segments if str(seg.get("text", "")) != ""]
        width = max(1, int(width))

        def total_width(items):
            if not items:
                return 0
            return sum(_display_width(item["text"]) for item in items) \
                + sep_w * (len(items) - 1)

        while segs and total_width(segs) > width:
            excess = total_width(segs) - width
            flex = [item for item in segs
                    if item.get("flex") and _display_width(item["text"])
                    > int(item.get("min_width", 0))]
            if flex:
                item = min(flex, key=lambda x: (int(x.get("priority", 50)),
                                                -_display_width(x["text"])))
                cur_w = _display_width(item["text"])
                target = max(int(item.get("min_width", 0)),
                             cur_w - max(1, excess))
                new_text = _ellipsis_cell(item["text"], target)
                if _display_width(new_text) >= cur_w:
                    target = max(1, cur_w - 1)
                    new_text = _ellipsis_cell(item["text"], target)
                item["text"] = new_text
                continue
            droppable = [item for item in segs if not item.get("fixed")]
            if not droppable:
                break
            victim = min(droppable,
                         key=lambda x: int(x.get("priority", 50)))
            segs.remove(victim)

        line = sep.join(item["text"] for item in segs)
        return _ellipsis_cell(line, width)

    @staticmethod
    def _control_phase(state):
        if state.get("stale"):
            return "stale"
        if state.get("fenced"):
            return "cancelled"
        _, _, permissions, reviews = _control_pending(state)
        if permissions:
            return "waiting_permission"
        if reviews:
            return "waiting_review"
        if state.get("paused"):
            return "paused"
        if state.get("blockers"):
            return "blocked"
        return (state.get("session_state") or state.get("progress", {}).get("phase")
                or ("running" if state.get("in_flight") else "ready"))

    def _control_lines(self, state):
        """A compact return summary shared by /status and the attached frame."""
        phase = self._control_phase(state)
        approvals, reviews, permission_count, review_count = _control_pending(state)
        if phase == "waiting_permission" or self._perm_waiting:
            phase = "APPROVAL"
        elif phase == "waiting_review":
            phase = "REVIEW"
        paused = " paused" if state.get("paused") and phase != "paused" else ""
        tokens = state.get("context", {}).get("tokens", {})
        total = tokens.get("total")
        if total is None:
            total = (_as_int(tokens.get("prompt", tokens.get("session_prompt_tokens")))
                     + _as_int(tokens.get("completion", tokens.get("session_completion_tokens"))))
        sid = state.get("session_id") or self._store_sid or self._active_session_id
        task = state.get("task", self._current_task_text) or "—"
        diff = state.get("criteria_diff") or {}
        criteria = state.get("criteria") or [
            *diff.get("added", []), *diff.get("unchanged", []),
            *(row["new"] for row in diff.get("changed", []))]
        items = [str(c.get("text", c) if isinstance(c, dict) else c) for c in criteria]
        lines = [
            f"[{phase}]{paused} {sid} · {state.get('boundary', '—')}",
            f"Task: {task}",
            f"{total} tokens · Branch {state.get('active_branch', '—')} · "
            f"criteria v{state.get('criteria_version', '—')}",
            f"Pending {len(state.get('pending', []))} · queued {state.get('queued', 0)}"
            f" · permissions {permission_count} · reviews {review_count}",
        ]
        if state.get("stale"):
            lines.append(f"Blocked: {state['stale']}")
        for approval in approvals:
            if isinstance(approval, dict):
                approval = (f"{approval.get('id', '')} "
                            f"{approval.get('action_summary') or approval.get('action') or ''}")
            lines.append(f"Pending permission: {approval}")
        for review in reviews:
            if isinstance(review, dict):
                review = review.get("review_id") or review.get("id")
            lines.append(f"Pending review: {review}")
        lines.extend(f"Blocked: {b}" for b in state.get("blockers", []))
        if items:
            lines.append("Criteria: " + "; ".join(items))
        return [" ".join(_untrusted_text(line).split()) for line in lines]

    def _control_report(self, state):
        lines = self._control_lines(state)
        lines.append(f"Checkpoint {state.get('checkpoint_id') or '—'} · "
                     f"attempt {state.get('attempt_id')} · version {state.get('version')}")
        context = state.get("context", {})
        if context.get("model") or context.get("profile"):
            lines.append(f"Profile {context.get('profile')} · model {context.get('model')}")
        for key in ("progress", "attempts", "comparison", "changed_files"):
            if state.get(key):
                lines.append(f"{key.replace('_', ' ').capitalize()}: {state[key]}")
        for row in state.get("commands", [])[-5:]:
            lines.append(f"{row['kind']} · {row['status']} · {row['detail']}")
        lines.append("/hunks: list staged changes · /revise-hunk ID BASE REPLACEMENT")
        lines.append("/inbox: project inbox (detail/locate/revise/resume, "
                     "supervision, compare) — lazy detail on demand")
        return "\n".join(lines)

    def _loop_badge(self) -> str:
        """`Loop: <resolved>` (or `<configured> -> <resolved>`) or "".

        Rendered in the telemetry footer (width >= 120 two-row layout), never
        in the header: header space belongs to the project name first, and a
        header badge squeezed longer project names into ellipsis on 120-col
        frames. The `/status` loop line carries the rationale."""
        from .. import config as config_mod
        try:
            configured = str(
                getattr(self.cfg, "execution_mode", "") or "").strip().lower()
            resolved = config_mod.resolve_execution_mode(self.cfg)
        except Exception:
            return ""
        resolved = str(resolved or "").strip().lower()
        if not resolved or resolved == "?":
            return ""
        label = i18n.t("tui.header.loop", lang=self.lang)
        arrow = _safe_glyph("\u2192", "->")
        if configured == "auto" and resolved != "auto":
            text = f"{label}: auto{arrow}{resolved}"
        elif configured and configured != resolved:
            text = f"{label}: {configured}{arrow}{resolved}"
        else:
            text = f"{label}: {resolved}"
        return self._style(text, "accent")

    def header_lines(self, width: int | None = None) -> list[str]:
        width = width or self._size()[0]
        if self._control_remote:
            return [_ellipsis_cell(line, width)
                    for line in self._control_lines(self._control_snapshot or {})[:2]]
        layout = self._layout_metrics(width=width)
        profile = self.profile
        model = str(getattr(self.cfg, "model", "") or "?")
        badge = self._calibration_badge()
        state = self._git_state()
        branch = state.get("branch") or "no-git"
        dirty = bool(state.get("dirty") or state.get("untracked")
                     or state.get("conflicts"))
        scout = str(getattr(self.cfg, "scout_profile", "") or "none")
        # WP-8106: "ON (local only)" when delegation stays on local profiles.
        if getattr(self.cfg, "auto_route_specialties", False):
            routing = ("ON" if getattr(self.cfg, "auto_route_allow_hosted",
                                       False) else "ON (local only)")
        else:
            routing = "OFF"
        right_mode = layout["right_mode"]
        sidebar = ("diff" if right_mode == "diff"
                   else "on" if right_mode == "sidebar" else "off")
        project = self.root.name or str(self.root)
        brand = self._style(" pdc tui", "accent", bold=True)
        profile_text = self._style(profile, "accent")
        model_text = self._style(model, "text")
        badge_tone = (
            "success" if badge.endswith("\u2713")
            else "warning" if badge.endswith("\u2717")
            else "accent" if badge.startswith("\U0001f3a8")
            else "warning" if badge.startswith("\u2601")
            else "success"
        )
        badge_text = self._style(badge, badge_tone)
        permission_mode = str(getattr(self.cfg, "permission_mode", "ask")
                              or "ask").strip().lower()
        mode_label = i18n.t(
            "tui.header.permission_plan" if permission_mode == "plan"
            else "tui.header.permission_code",
            lang=self.lang,
        )
        line1_profile = i18n.t("tui.header.profile", lang=self.lang)
        line1_model = i18n.t("tui.header.model", lang=self.lang)
        line2_auto_route = i18n.t("tui.header.auto_route", lang=self.lang)
        line2_scout = i18n.t("tui.header.scout", lang=self.lang)
        line2_sidebar = i18n.t("tui.header.sidebar", lang=self.lang)
        lang_label = i18n.t("tui.header.lang", lang=self.lang)
        # WP-9701 Slice 1B: dynamic-vs-explicit control indicator. An
        # explicit user profile selection is AUTHORITATIVE over
        # model_policy_mode, so the profile segment says "Explicit profile"
        # whenever the marker is set (the mode then only appears in the
        # dynamic segment's absence); line2 shows the policy-managed dynamic
        # routing label only when NO explicit profile controls dispatch.
        from .. import model_policy as model_policy_mod
        explicit_profile = ""
        try:
            explicit_profile = str(
                model_policy_mod.explicit_profile_selection(self.cfg) or "")
        except Exception:
            explicit_profile = ""
        policy_mode = "" if explicit_profile else str(
            getattr(self.cfg, "model_policy_mode", "") or "").strip()
        profile_label = (line1_profile if not explicit_profile
                         else i18n.t("tui.header.explicit_profile",
                                     lang=self.lang))
        lang_pill = "[en|ES]" if self.lang == "es" else "[EN|es]"
        project_text = self._style(project, "text")
        profile_seg = (f"{self._style(profile_label + ':', 'muted')} "
                       f"{profile_text}")
        model_seg = (f"{self._style(line1_model + ':', 'muted')} "
                     f"{model_text}")
        mode_seg = self._style(
            mode_label,
            "warning" if permission_mode == "plan" else "muted",
            bold=permission_mode == "plan")
        modal_ready = getattr(self, "_modal_ready", None)
        has_approval = bool(
            getattr(self, "_perm_waiting", False)
            or getattr(self, "_prompt_banner", "")
            or (modal_ready is not None and modal_ready.is_set())
        )
        is_running = bool(getattr(self, "_task_running", False))
        line1_segs = [
            {"id": "brand", "text": brand, "priority": 100, "fixed": True},
        ]
        if has_approval:
            app_lbl = self._tt("tui.header.approval", "[APPROVAL]")
            line1_segs.append({
                "id": "state",
                "text": self._style(app_lbl, "danger", bold=True),
                "priority": 98,
                "fixed": True,
            })
        elif is_running:
            run_lbl = self._tt("tui.header.running", "[RUNNING]")
            line1_segs.append({
                "id": "state",
                "text": self._style(run_lbl, "warning", bold=True),
                "priority": 95,
                "fixed": True,
            })
        line1_segs.extend([
            {"id": "project", "text": project_text, "priority": 35,
             "flex": True, "min_width": 4},
            {"id": "profile", "text": profile_seg, "priority": 55,
             "flex": True,
             "min_width": _display_width(line1_profile + ": ") + 11},
            {"id": "model", "text": model_seg, "priority": 75,
             "flex": True,
             "min_width": max(12, _display_width(line1_model + ":") + 4)},
            {"id": "badge", "text": badge_text, "priority": 40},
            {"id": "mode", "text": mode_seg, "priority": 100, "fixed": True},
        ])
        line1 = self._compose_header_line(line1_segs, width)

        from ..instance_ui import label
        inst_text = label(compact=True)
        inst_w = _display_width(inst_text)
        line2_parts = [
            {"id": "instance", "text": self._style(inst_text, "accent"),
             "priority": 100, "flex": True,
             "min_width": min(inst_w, max(16, width - 20))},
            {"id": "auto", "text": (f"{self._style(line2_auto_route + ':', 'muted')} "
                                    f"{self._style(routing, 'success' if routing.startswith('ON') else 'muted')}"),
             "priority": 55, "flex": True,
             "min_width": _display_width(line2_auto_route + ": ON")},
            {"id": "scout", "text": (f"{self._style(line2_scout + ':', 'muted')} "
                                     f"{self._style(scout, 'text')}"),
             "priority": 25},
            {"id": "git", "text": (f"{self._style('git:', 'muted')} "
                                   f"{self._style(branch + ('*' if dirty else ''), 'warning' if dirty else 'text')}"),
             "priority": 80},
            {"id": "sidebar", "text": (f"{self._style(line2_sidebar + ':', 'muted')} "
                                       f"{self._style(sidebar, 'text')}"),
             "priority": 78},
            {"id": "chat", "text": (f"{self._style('chat:', 'muted')} "
                                    f"{self._style('[' + self._chat_intent_label() + ']', 'accent')}"),
             "priority": 84},
            {"id": "lang", "text": (f"{self._style(lang_label + ':', 'muted')} "
                                    f"{self._style(lang_pill, 'accent')}"),
             "priority": 70},
        ]
        cur_task = str(getattr(self, "_current_task_text", "") or "").strip()
        if cur_task:
            task_lbl = self._tt("tui.header.task", "task")
            line2_parts.append({
                "id": "task",
                "text": (f"{self._style(task_lbl + ':', 'muted')} "
                         f"{self._style(cur_task, 'text')}"),
                "priority": 89 if (is_running or width < 100) else 65,
                "flex": True,
                "min_width": max(10, _display_width(task_lbl + ":") + 5),
            })
        if self.pending_images:
            img_label = i18n.t("tui.header.images",
                               lang=self.lang,
                               n=len(self.pending_images))
            line2_parts.append({
                "id": "images",
                "text": self._style(img_label, 'accent'),
                "priority": 85,
            })
        if policy_mode:
            # WP-9701 Slice 1B: policy-managed dynamic routing is in control.
            dyn_lbl = i18n.t("tui.header.dynamic_routing", lang=self.lang,
                             mode=policy_mode)
            line2_parts.append({
                "id": "policy",
                "text": self._style(dyn_lbl, "warning", bold=True),
                "priority": 60,
            })
        badge_label = personas_mod.persona_label(
            self.cfg, "badge", "", lang=self.lang)
        if badge_label:
            line2_parts.append({
                "id": "persona",
                "text": self._style('[' + badge_label + ']', 'accent', bold=True),
                "priority": 85,
            })
        lease_badge = self._lease_wait_badge()
        queue_badge = self._queue_badge()
        plane = getattr(self, "_control_planes", {}).get(self._active_session_id)
        if plane and plane.paused:
            line2_parts.append({"id": "controls", "text": "Paused · /control resume",
                                "priority": 98})
        btw_badge = ""
        if self.btw_unread and not self.btw_open:
            btw_tag = "[btw \u2022]"
            btw_badge = f" {self._style(btw_tag, 'accent', bold=True)}"
        if lease_badge:
            line2_parts.append({"id": "lease", "text": lease_badge.strip(),
                                "priority": 88})
        if queue_badge:
            line2_parts.append({"id": "queue", "text": queue_badge.strip(),
                                "priority": 88})
        if btw_badge:
            line2_parts.append({"id": "btw", "text": btw_badge.strip(),
                                "priority": 88})
        composed2 = self._compose_header_line(
            line2_parts, max(1, width - 1))
        line2 = (" " + composed2) if composed2 else ""
        return [line1, line2]

    def _lease_wait_badge(self) -> str:
        """`[GPU wait: <holder>]` while this session queues on a GPU lease."""
        try:
            from .. import leases as leases_mod
            info = leases_mod.default_lease_manager().wait_state(
                self._active_session_id)
        except Exception:
            return ""
        if info is None:
            return ""
        holder = info.holder_session_id or info.holder_model or "another session"
        return f" {self._style(f'[GPU wait: {holder}]', 'warning')}"

    def _queue_badge(self) -> str:
        """`[Q:N]` while prompts are queued for the next clean finish."""
        n = len(getattr(self, "_prompt_queue", ()) or ())
        if not n:
            return ""
        return f" {self._style(f'[Q:{n}]', 'accent')}"

    # --- sidebar -----------------------------------------------------------
    def _plan_path(self) -> Path:
        active = getattr(self, "_active_plan_path", None)
        if active is not None:
            return Path(active)
        plans_dir = self.root / ".pedacito" / "plans"
        try:
            plans = sorted(
                (path for path in plans_dir.glob("*.md") if path.is_file()),
                key=lambda path: (path.stat().st_mtime_ns, path.name),
            )
        except OSError:
            plans = []
        if plans:
            return plans[-1]
        raw = str(getattr(self.cfg, "auto_plan_file", "") or "PLAN.md")
        path = Path(raw)
        return path if path.is_absolute() else self.root / path

    def plan_items(self) -> list[tuple[str, str]]:
        """`[(box, text)]` from the active PLAN.md, in file order. `box` is
        the literal checkbox character: ' ' unchecked, 'x' done, '!' failed,
        '?' unverified (WP-8104)."""
        path = self._plan_path()
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[tuple[str, str]] = []
        for line in lines:
            match = _PLAN_RE.match(line)
            if match:
                out.append((match.group(1).lower(),
                            match.group(2).strip()))
        return out

    def _sidebar_sections(self) -> tuple[list[str], list[str]]:
        if self._control_remote:
            state = self._control_snapshot or {}
            return (["Daemon · /control status", *self._control_lines(state)[3:]],
                    [" ".join(_untrusted_text(path).splitlines())
                     for path in state.get("changed_files", [])])
        tab = str(getattr(self, "sidebar_tab", "all") or "all").lower()
        title = i18n.t("tui.sidebar.title", lang=self.lang)
        rows: list[str] = [title]
        items = self.plan_items()
        show_plan = tab in ("all", "plan")
        show_activity = tab in ("all", "activity")
        show_files = tab in ("all", "files", "modified")
        if tab == "all":
            if self._perm_waiting:
                rows.append("[APPROVAL]")
            if self.activity:
                rows.append(f"› {self.activity[-1]}")
            next_step = next((text for box, text in items if box == " "), None)
            if next_step:
                rows.append(f"{self._tt('gui.plan.next', 'Next')}: {next_step}")
            show_plan = bool(items)
            show_activity = bool(self.activity)
            show_files = bool(self.modified)
        summary, rows = rows, []
        if show_plan:
            rows.append(f"PLAN: {self._plan_path().name}")
            if items:
                for box, text in items:
                    rows.append(f"[{box}] {text}")
            else:
                rows.append(i18n.t("tui.sidebar.no_plan", lang=self.lang))
        if show_activity:
            if rows:
                rows.append("")
            rows.append(i18n.t("tui.sidebar.activity", lang=self.lang))
            activity = list(getattr(self, "activity", ()) or ())
            if activity:
                for row in activity:
                    rows.append(row if row.startswith("\u00b7 ") else f"\u00b7 {row}")
            else:
                rows.append(i18n.t("tui.sidebar.waiting", lang=self.lang))
        if show_files:
            if rows:
                rows.append("")
            rows.append(i18n.t("tui.sidebar.modified", lang=self.lang))
            modified = list(getattr(self, "modified", ()) or ())
            if modified:
                for rel in modified:
                    rows.append(f"~ {rel}")
            else:
                rows.append(i18n.t("tui.sidebar.none_yet", lang=self.lang))
        return summary, rows

    def _sidebar_row_count(self) -> int:
        summary, rows = self._sidebar_sections()
        return len(summary) + len(rows)

    def _sidebar_lines(self, width: int, height: int) -> list[str]:
        summary, rows = self._sidebar_sections()
        # Reserve at least one row for scrollable history, even on short PTYs.
        pinned = min(len(summary), max(0, height - 1))
        rows = summary[pinned:] + rows
        viewport = max(1, height - pinned)
        limit = max(0, len(rows) - viewport)
        self.sidebar_scroll_offset = max(0, min(int(self.sidebar_scroll_offset), limit))
        end = len(rows) - self.sidebar_scroll_offset
        heading = summary[:pinned]
        if self.sidebar_scroll_offset and heading:
            heading[0] = f"[ ↑ sidebar {self.sidebar_scroll_offset} lines — Alt+PgDn ]"
        return heading + rows[max(0, end - viewport):end]

    # --- geometry (unified single calculation) -----------------------------
    def _layout_metrics(self, width: int | None = None,
                        height: int | None = None,
                        *, sidebar: bool | None = None) -> dict:
        """Single source of truth for side-pane painting, header state,
        mouse hit-testing, scrolling and cursor positioning."""
        def_w, def_h = self._size()
        w = max(40, int(width if width else def_w))
        h = max(12, int(height if height else def_h))
        show_diff = bool(getattr(self, "diff_pane_open", False)) and w >= 100
        want_sidebar = (bool(getattr(self, "sidebar", True))
                        if sidebar is None else bool(sidebar))
        show_sidebar = want_sidebar and w >= 100 and not show_diff
        right_mode = ("diff" if show_diff
                      else "sidebar" if show_sidebar else "none")
        if right_mode == "diff":
            side_width = max(48, w // 2)
        elif right_mode == "sidebar":
            side_width = min(46, max(32, w // 3))
        else:
            side_width = 0
        left_width = (w - side_width - 1) if right_mode != "none" else w
        header_rows = 2
        footer_rows = self._footer_row_count(h)
        hint_rows = 1
        max_prompt_rows = max(
            1, min(MAX_PROMPT_ROWS,
                   h - header_rows - footer_rows - hint_rows - 2))
        prompt_rows = self._prompt_row_count(h, max_rows=max_prompt_rows)
        body_height = max(
            2, h - header_rows - footer_rows - hint_rows - prompt_rows)
        body_top = header_rows + 1
        body_bottom = body_top + body_height - 1
        return {
            "width": w,
            "height": h,
            "show_diff": show_diff,
            "show_sidebar": show_sidebar,
            "right_mode": right_mode,
            "side_width": side_width,
            "left_width": left_width,
            "transcript_width": max(1, left_width - 1),
            "side_inner_width": max(10, side_width - 1) if side_width else 0,
            "header_rows": header_rows,
            "footer_rows": footer_rows,
            "hint_rows": hint_rows,
            "max_prompt_rows": max_prompt_rows,
            "prompt_rows": prompt_rows,
            "body_height": body_height,
            "body_top": body_top,
            "body_bottom": body_bottom,
            "transcript_viewport_height": max(1, body_height - 1),
            "prompt_top": max(1, h - prompt_rows + 1),
            "divider_col": (left_width + 1) if right_mode != "none" else 0,
            "side_col_start": (left_width + 2) if right_mode != "none" else 0,
        }

    def _show_sidebar(self, width: int | None = None) -> bool:
        return bool(self._layout_metrics(width=width)["show_sidebar"])

    def _transcript_width(self, width: int | None = None,
                          *, sidebar: bool | None = None) -> int:
        return int(self._layout_metrics(
            width=width, sidebar=sidebar)["transcript_width"])

    def _prompt_row_count(self, height: int | None = None,
                          *, max_rows: int | None = None) -> int:
        if "\n" not in self.input_buf:
            return 1
        if max_rows is None:
            h = max(12, int(height if height is not None else self._size()[1]))
            footer_rows = self._footer_row_count(h)
            max_rows = max(1, min(MAX_PROMPT_ROWS, h - 2 - footer_rows - 3))
        return min(max(1, int(max_rows)), self.input_buf.count("\n") + 1)

    def _body_height(self, height: int | None = None) -> int:
        return int(self._layout_metrics(height=height)["body_height"])

    def _transcript_viewport_height(self, height: int | None = None) -> int:
        return int(self._layout_metrics(
            height=height)["transcript_viewport_height"])

    # --- tool cards --------------------------------------------------------
    def _format_tool_card_summary(self, card: dict) -> str:
        cid = int(card.get("id", 0))
        mark = "…" if card.get("ok") is None else "✓" if card["ok"] else "✗"
        action = str(card.get("action") or "tool")
        detail = str(card.get("detail") or "").strip()
        dur = int(card.get("duration_ms", 0) or 0)
        head = f"[{cid}] {mark} {action}"
        if card.get("failure") in ("denied", "rejected"):
            head += f" ({card['failure']})"
        if detail:
            head += f" {detail}"
        head += f" \u00b7 {dur}ms"
        return head

    def _render_tool_card_text(self, card: dict) -> str:
        summary = self._format_tool_card_summary(card)
        output = str(card.get("output") or "").replace(
            "\r\n", "\n").replace("\r", "\n").strip()
        if not card.get("expanded", False) or not output:
            return summary
        body_lines = [
            f"    \u2502 {ln}" if ln else "    \u2502"
            for ln in output.splitlines()
        ]
        return "\n".join([summary] + body_lines)

    def add_tool_card(self, action: str, detail: str = "", *,
                      ok: bool | None = True, failure: str = "", duration_ms: int = 0,
                      output: str = "", expanded: bool = False) -> dict:
        """Record a collapsible tool-call card in the transcript and return it."""
        with self._write_lock:
            cid = len(self.tool_cards) + 1
            card = {
                "id": cid,
                "action": _untrusted_text(action).strip() or "tool",
                "detail": _untrusted_text(detail).strip(),
                "ok": ok,
                "failure": failure,
                "duration_ms": max(0, int(duration_ms or 0)),
                "output": _untrusted_text(output),
                "expanded": bool(expanded),
            }
            self.tool_cards.append(card)
            self._append(f"__TOOL_CARD__:{cid}", "tool_card")
            return card

    def get_tool_card(self, card_id: int) -> dict | None:
        for card in list(getattr(self, "tool_cards", ()) or ()):
            if int(card.get("id", 0)) == int(card_id):
                return card
        return None

    def toggle_tool_card(self, target: int | str | None = None,
                         *, expand: bool | None = None) -> list[dict]:
        """Toggle, expand, or collapse tool card(s).

        `target` may be None (the latest tool card), an integer ID (1-based),
        or `"all"`. `expand=True` forces expand, `expand=False` forces
        collapse, and `expand=None` toggles.
        """
        with self._write_lock:
            if not self.tool_cards:
                return []
            if target is None or str(target).strip() == "":
                cards = [self.tool_cards[-1]]
            elif str(target).strip().lower() == "all":
                cards = list(self.tool_cards)
            else:
                try:
                    cid = int(str(target).strip())
                except ValueError:
                    return []
                found = self.get_tool_card(cid)
                cards = [found] if found is not None else []
            for card in cards:
                if expand is None:
                    card["expanded"] = not bool(card.get("expanded", False))
                else:
                    card["expanded"] = bool(expand)
            if cards:
                self._dirty = True
            return cards

    # --- transcript and scrollbar ------------------------------------------
    def _wrap_transcript_line(self, kind: str, text: str,
                             width: int) -> list[str]:
        if kind == "tool_card":
            m = re.match(r"^__TOOL_CARD__:(\d+)$", str(text).strip())
            card = self.get_tool_card(int(m.group(1))) if m else None
            if card is not None:
                rendered = self._render_tool_card_text(card)
                tone = ("muted" if card.get("ok") is None else
                        "success" if card["ok"] else "danger")
                lines = rendered.splitlines() or [rendered]
                chunks: list[str] = []
                for idx_l, raw_ln in enumerate(lines):
                    wrapped = _wrap_ansi_text("  " + raw_ln, max(1, width),
                                              subsequent_indent="    ")
                    if idx_l == 0:
                        chunks.extend(self._style(w, tone) for w in wrapped)
                    else:
                        chunks.extend(self._style(w, "muted") for w in wrapped)
                return chunks
        if kind == "diff":
            body = str(text)
            chunks = []
            in_fence = False
            fence_char = ""
            fence_len = 0
            diff_kw = self._diff_style_kwargs(bg_token="bg")
            w_lim = max(1, width)
            for raw in body.splitlines() or [""]:
                if not fence_char:
                    opened = _fence_open(raw)
                    if opened is not None:
                        fence_char, fence_len, _info = opened
                        in_fence = True
                        continue
                else:
                    if _fence_closes(raw, fence_char, fence_len):
                        fence_char = ""
                        fence_len = 0
                        in_fence = False
                        continue
                if in_fence:
                    # A fenced diff line can still be styled normally below.
                    pass
                styled = style_unified_diff_line("  " + raw, **diff_kw)
                chunks.extend(_wrap_ansi_text(
                    styled, w_lim, subsequent_indent="    "))
            return chunks

        prefixes = {
            "banner": "\u25c6 ",
            "user": "\u00bb ",
            "assistant": "\u25c6 ",
            "reasoning": "\u2502 ",
            "system": "  ",
            "activity": "  ",
            "receipt": "  ",
            "usage": "  ",
            "success": "  ",
            "warn": "! ",
            "diff": "  ",
            "error": "! ",
        }
        tokens = {
            "banner": "accent", "user": "accent", "assistant": "accent",
            "reasoning": "muted",
            "receipt": "success", "success": "success",
            "warn": "warning", "error": "danger",
        }
        role_prefix = prefixes.get(kind, "  ")
        gutter = "  "
        token = tokens.get(kind)
        styled_role = self._style(role_prefix, token, bold=True) \
            if token else role_prefix
        whole_line = kind in ("receipt", "success", "warn", "error")
        body = str(text)
        chunks: list[str] = []
        fence_char = ""
        fence_len = 0
        in_diff_fence = False
        in_code_fence = False
        role_used = False
        raw_lines = body.splitlines() or [""]
        for raw_idx, raw in enumerate(raw_lines):
            stripped_raw = raw.strip()
            if not fence_char:
                opened = _fence_open(raw)
                if opened is not None:
                    fence_char, fence_len, info = opened
                    if fence_char == "`" and info.startswith(("diff", "patch")):
                        in_diff_fence = True
                        continue
                    # A normal code fence: style the delimiter, never stamp
                    # the role glyph on it (or on the rest of the block).
                    in_code_fence = True
                    styled = self._markdown_inline(raw)
                    chunks.extend(_wrap_ansi_text(
                        gutter + styled, max(1, width),
                        subsequent_indent=gutter + "  "))
                    continue
            else:
                if _fence_closes(raw, fence_char, fence_len):
                    closing_diff = in_diff_fence
                    fence_char = ""
                    fence_len = 0
                    in_code_fence = False
                    in_diff_fence = False
                    if not closing_diff:
                        styled = self._markdown_inline(raw)
                        chunks.extend(_wrap_ansi_text(
                            gutter + styled, max(1, width),
                            subsequent_indent=gutter + "  "))
                    continue
                if in_diff_fence:
                    styled = style_unified_diff_line(
                        gutter + raw, **self._diff_style_kwargs(bg_token="bg"))
                    chunks.extend(_wrap_ansi_text(
                        styled, max(1, width),
                        subsequent_indent=gutter + "  "))
                    continue
            if in_diff_fence:
                styled = style_unified_diff_line(
                    gutter + raw, **self._diff_style_kwargs(bg_token="bg"))
                chunks.extend(_wrap_ansi_text(
                    styled, max(1, width),
                    subsequent_indent=gutter + "  "))
                continue
            if not stripped_raw:
                # Blank paragraph separators stay blank — no role glyph and
                # no dangling gutter marker.
                chunks.append("")
                continue
            is_inline_diff = (
                kind in ("assistant", "system")
                and (raw.startswith("diff --git ")
                     or raw.startswith("--- a/")
                     or raw.startswith("+++ b/")
                     or (raw.startswith("@@ ") and " @@" in raw))
            )
            if is_inline_diff:
                styled = style_unified_diff_line(
                    gutter + raw, **self._diff_style_kwargs(bg_token="bg"))
                chunks.extend(_wrap_ansi_text(
                    styled, max(1, width),
                    subsequent_indent=gutter + "  "))
                continue
            # A chevron already carried by user text must not be doubled.
            if kind == "user" and not role_used:
                if raw.startswith("\u00bb "):
                    raw = raw[2:]
                elif raw.startswith("\u00bb"):
                    raw = raw[1:]
            use_role = (not role_used and not in_code_fence)
            prefix_raw = role_prefix if use_role else gutter
            if use_role:
                role_used = True
            lead = len(raw) - len(raw.lstrip(" "))
            rest = raw[lead:]
            marker = re.match(r"(?:[-*+]\s+|\d+[.)]\s+|>\s+)", rest)
            extra = len(marker.group(0)) if marker else 0
            hang_col = lead + extra
            if not marker and lead == 2:
                # Two-column help/keys rows: wrap beneath the description
                # column rather than at the outer gutter. A command row whose
                # description starts on the next explicitly-indented line uses
                # that continuation column.
                gap = re.search(r"(?<=\S)( {2,})(?=\S)", raw)
                if gap:
                    hang_col = gap.end(1)
                elif rest.startswith("/") and raw_idx + 1 < len(raw_lines):
                    nxt = raw_lines[raw_idx + 1]
                    nlead = len(nxt) - len(nxt.lstrip(" "))
                    if nlead > lead and not nxt.lstrip().startswith("/"):
                        hang_col = nlead
            cont_indent = gutter + " " * hang_col
            styled_raw = self._markdown_inline(raw)
            start_idx = len(chunks)
            wrapped = _wrap_ansi_text(
                prefix_raw + styled_raw, max(1, width),
                subsequent_indent=cont_indent)
            chunks.extend(wrapped)
            if whole_line and token:
                chunks[start_idx:] = [self._style(chunk, token)
                                      for chunk in chunks[start_idx:]]
            elif use_role and token and chunks[start_idx].startswith(prefix_raw):
                chunks[start_idx] = (styled_role
                                     + chunks[start_idx][len(prefix_raw):])
        return chunks

    def _markdown_inline(self, text: str) -> str:
        """Minimal clean-ANSI Markdown styling (TUI-06/F-07): bold, inline
        code, ATX headings and fenced-code headers via semantic theme roles.
        No styling when color is off, so headless/screen-reader output stays
        byte-clean."""
        if not self._colors_on():
            return text
        # Fenced code delimiter: ```lang, ~~~, or 4+ backtick/tilde fences.
        m = re.match(r"^(\s*(?:`{3,}|~{3,}))(.*)$", text)
        if m:
            return self._style_semantic(
                m.group(1) + m.group(2), "cyan", bg_token="bg")
        # ATX heading (#, ##, ### ...)
        hm = re.match(r"^(\s{0,3})(#{1,6}\s+)(.*)$", text)
        if hm:
            return hm.group(1) + self._style_semantic(
                hm.group(2) + hm.group(3), "text", bold=True, bg_token="bg")
        out = re.sub(
            r"\*\*([^*\n]+)\*\*",
            lambda mm: self._style_semantic(
                mm.group(1), "text", bold=True, bg_token="bg"),
            text)
        out = re.sub(
            r"`([^`\n]+)`",
            lambda mm: self._style_semantic(
                mm.group(1), "cyan", bg_token="bg"),
            out)
        return out

    def _all_transcript_rows_indexed(
        self, width: int | None = None
    ) -> tuple[list[str], list[tuple[int, int]]]:
        width = width if width is not None else self._transcript_width()
        transcript = list(getattr(self, "transcript", ()) or ())
        if not transcript:
            source = [
                ("banner", f"Pedacito TUI \u2014 {self.root}"),
                ("system", i18n.t("tui.welcome", lang=self.lang)),
                ("system", i18n.t("tui.scroll_hint", lang=self.lang)),
            ]
        else:
            source = transcript
        rows: list[str] = []
        owners: list[tuple[int, int]] = []

        def add_block(entry, block, offset=0):
            # Track a position in the message, not its width-dependent row
            # number. Wrapping adds indentation and drops spaces at breaks.
            for row in block:
                owners.append((entry, offset))
                rows.append(row)
                offset += max(1, len("".join(_ANSI_TOKEN_RE.sub("", row).split())))
            return offset

        prev_kind: str | None = None
        for entry_idx, (kind, text) in enumerate(source):
            block = self._wrap_transcript_line(kind, text, width)
            if not block:
                continue
            need_sep = bool(rows) and (
                kind in ("user", "assistant", "banner", "tool_card")
                or prev_kind in ("user", "assistant", "banner", "tool_card")
            )
            if need_sep and rows and rows[-1].strip():
                rows.append("")
                owners.append((entry_idx, -1))
            add_block(entry_idx, block)
            prev_kind = kind
        # TUI-03: live streaming — delta_content renders into the active
        # assistant entry and delta_reasoning into a collapsible block.
        live_idx = len(source)
        if (getattr(self, "_live_active", False)
                and (getattr(self, "_live_content", "")
                     or getattr(self, "_live_reasoning", ""))):
            reasoning = getattr(self, "_live_reasoning", "")
            content = getattr(self, "_live_content", "")
            if rows and rows[-1].strip():
                rows.append("")
                owners.append((live_idx, -1))
            sub_cursor = 0
            if reasoning:
                if getattr(self, "_live_reasoning_expanded", False):
                    r_block = self._wrap_transcript_line(
                        "reasoning", reasoning, width)
                else:
                    r_block = [self._style(
                        f"  [thinking\u2026 {len(reasoning):,} chars \u2014 "
                        "Ctrl+O to expand]", "muted")]
                sub_cursor = add_block(live_idx, r_block)
            if content:
                add_block(live_idx, self._wrap_transcript_line(
                    "assistant", content, width), sub_cursor)
        return rows, owners

    def _all_transcript_rows(self, width: int | None = None) -> list[str]:
        rows, _owners = self._all_transcript_rows_indexed(width)
        return rows

    def max_scroll(self) -> int:
        """Largest useful transcript scroll_offset for the current size."""
        m = self._layout_metrics()
        total = len(self._all_transcript_rows(m["transcript_width"]))
        return max(0, total - m["transcript_viewport_height"])

    def sidebar_max_scroll(self) -> int:
        m = self._layout_metrics()
        if not m["show_sidebar"]:
            return 0
        total = self._sidebar_row_count()
        return max(0, total - m["body_height"])

    def scroll_transcript(self, delta: int) -> int:
        """Positive = up/back, negative = down/toward live. Returns offset."""
        m = self._layout_metrics()
        self._transcript_rows(m["transcript_width"], m["transcript_viewport_height"],
                              delta=int(delta))
        self._dirty = True
        return self.scroll_offset

    def scroll_sidebar(self, delta: int) -> int:
        self.sidebar_scroll_offset = max(
            0, min(self.sidebar_max_scroll(),
                   int(self.sidebar_scroll_offset) + int(delta)))
        self._dirty = True
        return self.sidebar_scroll_offset

    def scroll_to_top(self) -> int:
        return self.scroll_transcript(self.max_scroll())

    def scroll_to_bottom(self) -> int:
        self._scroll_anchor = None
        self.scroll_offset = 0
        self._dirty = True
        return self.scroll_offset

    def _transcript_rows(self, width: int, height: int, *,
                         delta: int | None = None) -> list[str]:
        """Restore, move and paint from the same wrapped snapshot and bounds."""
        with self._write_lock:
            rows, owners = self._all_transcript_rows_indexed(width)
            total = len(rows)
            self._scroll_seen_width = width
            self._scroll_seen_total = total
            limit = max(0, total - height)
            anchor = self._scroll_anchor
            offset = self.scroll_offset
            if anchor is not None:
                top = max(0, bisect_right(owners, anchor) - 1)
                offset = max(0, limit - top)
            offset = max(0, min(limit, offset + (delta or 0)))
            start = limit - offset
            self.scroll_offset = offset
            # Never quantize the anchor to the new wrap boundary on resize.
            # Even when the whole transcript fits temporarily, remember it.
            if delta is not None or anchor is None:
                self._scroll_anchor = owners[start] if offset else None
            visible = rows[start:start + height]
        if offset > 0:
            pill = f"[ ↑ Scrolled back {offset} lines — PgUp/PgDn / End / Esc ]"
            if _display_width(pill) > width:
                pill = f"↑ Scrolled back {offset} · PgUp/PgDn / End / Esc"
            if _display_width(pill) > width:
                pill = f"PgUp/PgDn · End/Esc live · ↑ {offset}"
            if visible:
                visible[-1] = pill
            else:
                visible = [pill]
        self._last_render_scroll_total = total
        return visible

    # --- prompt painting ---------------------------------------------------
    def _prompt_prefix(self) -> str:
        prefix = f"pdc tui ({self.profile}) > "
        if self._stream_status:
            return f"{self._stream_status} {prefix}"
        return prefix

    def _capped_prompt_prefix(self, raw_prefix: str, width: int) -> str:
        """Keep at least 12 input cells visible even with a long decision banner."""
        w = max(1, int(width))
        if _display_width(raw_prefix) <= max(1, w - 12):
            return raw_prefix
        cap = max(6, w - 12)
        trimmed = _ellipsis_cell(raw_prefix.rstrip(), cap)
        return trimmed + (" " if _display_width(trimmed) + 1 < w else "")

    def _prompt_visible(self, width: int) -> tuple[str, int]:
        """Prompt line plus the cursor's 0-based terminal-cell column inside it.

        Uses grapheme-cluster / display-cell slicing so wide/CJK glyphs and
        combining marks never split or drift the cursor on resize.
        """
        width = max(1, int(width))
        prefix = self._prompt_prefix()
        if self._prompt_banner:
            prefix = self._capped_prompt_prefix(f"{self._prompt_banner} ", width)
        elif _display_width(prefix) > max(1, width - 8):
            prefix = self._capped_prompt_prefix(prefix, width)
        prefix_w = _display_width(prefix)
        avail = max(1, width - prefix_w)
        buf = self.input_buf.replace("\t", " ")
        cursor = max(0, min(int(self.cursor_pos), len(buf)))
        shown, start, cursor_cells = _slice_cell_window(buf, cursor, avail)
        self._prompt_view_start = start
        line = prefix + shown
        col = min(max(0, prefix_w + cursor_cells), max(0, width - 1))
        if self._colors_on():
            if self._prompt_banner:
                token = ("danger" if "denied" in prefix.lower()
                         or "security" in prefix.lower() else "warning")
                display_prefix = self._style(
                    prefix, token, bold=True, bg_token="surface_alt")
            elif self._stream_status:
                display_prefix = self._style(
                    prefix, "muted", bg_token="surface_alt")
            else:
                display_prefix = self._style(
                    prefix, "accent", bold=True, bg_token="surface_alt")
            line = display_prefix + shown
        return line, col

    def _prompt_lines(self, width: int,
                      max_rows: int = MAX_PROMPT_ROWS
                      ) -> tuple[list[str], int, int]:
        """Render the prompt zone (1 to `max_rows` lines) plus cursor pos.

        Returns `(rendered_rows, cursor_row_idx, cursor_col)` where
        `cursor_row_idx` is 0-based within `rendered_rows` and `cursor_col` is
        0-based terminal-cell column within that rendered row.
        """
        if "\n" not in self.input_buf:
            self._prompt_line_offset = 0
            line, col = self._prompt_visible(width)
            return [line], 0, col

        width = max(1, int(width))
        lines = self.input_buf.split("\n")
        total_lines = len(lines)
        cur_line, cur_col, _ = self._cursor_line_col()
        visible_count = min(max(1, int(max_rows)), total_lines)

        offset = int(self._prompt_line_offset)
        if cur_line < offset:
            offset = cur_line
        elif cur_line >= offset + visible_count:
            offset = cur_line - visible_count + 1
        offset = max(0, min(offset, total_lines - visible_count))
        self._prompt_line_offset = offset

        window = lines[offset:offset + visible_count]
        cursor_row_idx = cur_line - offset
        scrolled = total_lines > visible_count

        base_prefix = self._prompt_prefix()
        if self._prompt_banner:
            base_prefix = f"{self._prompt_banner} "
        cont_prefix = "  \u2502 "

        rendered_rows: list[str] = []
        cursor_col = 0
        for idx, text_line in enumerate(window):
            if idx == 0:
                raw_prefix = (f"[L{cur_line + 1}/{total_lines}] {base_prefix}"
                              if scrolled else base_prefix)
                if _display_width(raw_prefix) > max(1, width - 8):
                    raw_prefix = self._capped_prompt_prefix(raw_prefix, width)
            else:
                raw_prefix = cont_prefix
            prefix_w = _display_width(raw_prefix)
            avail = max(1, width - prefix_w)
            safe_line = text_line.replace("\t", " ")
            if idx == cursor_row_idx:
                shown, start, cursor_cells = _slice_cell_window(
                    safe_line, cur_col, avail)
                self._prompt_view_start = start
                cursor_col = min(
                    max(0, prefix_w + cursor_cells),
                    max(0, width - 1))
            else:
                shown = _clip_cell(safe_line, avail)

            if self._colors_on():
                if idx == 0:
                    if self._prompt_banner:
                        token = (
                            "danger" if "denied" in raw_prefix.lower()
                            or "security" in raw_prefix.lower()
                            else "warning")
                        display_prefix = self._style(
                            raw_prefix, token, bold=True, bg_token="surface_alt")
                    elif self._stream_status:
                        display_prefix = self._style(
                            raw_prefix, "muted", bg_token="surface_alt")
                    else:
                        display_prefix = self._style(
                            raw_prefix, "accent", bold=True, bg_token="surface_alt")
                else:
                    display_prefix = self._style(
                        raw_prefix, "muted", bg_token="surface_alt")
                rendered_rows.append(display_prefix + shown)
            else:
                rendered_rows.append(raw_prefix + shown)

        return rendered_rows, cursor_row_idx, cursor_col

    def _cursor_screen_position(self, width: int,
                                height: int) -> tuple[int, int]:
        m = self._layout_metrics(width=width, height=height)
        rows, cursor_row_idx, col = self._prompt_lines(
            m["width"], max_rows=m["max_prompt_rows"])
        prompt_top = max(1, m["height"] - len(rows) + 1)
        screen_row = max(1, min(m["height"], prompt_top + cursor_row_idx))
        screen_col = max(1, min(m["width"], col + 1))
        return screen_row, screen_col

    def _effective_hint_bar(self, width: int) -> str:
        base = personas_mod.persona_label(
            self.cfg, "hint_bar", "", lang=self.lang)
        if not base:
            base = i18n.t("tui.hint_bar", lang=self.lang)
        modal_ready = getattr(self, "_modal_ready", None)
        has_decision = bool(
            getattr(self, "_perm_waiting", False)
            or getattr(self, "_prompt_banner", "")
            or (modal_ready is not None and modal_ready.is_set())
        )
        if has_decision:
            dec_hint = self._tt(
                "tui.hint.decision",
                "y/s/a/n or Enter: decide | Esc/Ctrl+C: deny")
            banner = str(getattr(self, "_prompt_banner", "") or "").strip()
            if banner and _display_width(banner) > max(1, width - 12):
                base = f"{banner} | {dec_hint} | {base}"
            else:
                base = f"{dec_hint} | {base}"
        elif self._control_remote:
            state = self._control_snapshot or {}
            _, _, permissions, reviews = _control_pending(state)
            if state.get("stale"):
                base = "Disconnected · /control status to refresh"
            elif permissions:
                base = "Blocked: pending permission · /control status"
            elif reviews:
                base = "Pending review · /hunks · /control status"
            else:
                base = f"{self._control_lines(state)[3]} · /hunks · /control local"
        elif getattr(self, "_task_running", False):
            cancel_hint = self._tt("tui.hint.cancel", "Esc/Ctrl+C: cancel")
            base = f"{cancel_hint} | {base}"
        return _responsive_hint_bar(base, width)

    # --- frame -------------------------------------------------------------
    def render_frame(self, width: int | None = None,
                     height: int | None = None,
                     sidebar: bool | None = None) -> str:
        """Render one complete frame. The result has exactly `height` lines."""
        m = self._layout_metrics(width=width, height=height, sidebar=sidebar)
        width, height = m["width"], m["height"]
        show_sidebar = m["show_sidebar"]
        show_diff = m["show_diff"]
        if not show_sidebar:
            self.sidebar_scroll_offset = 0

        header = [self._compose_header_line(
            [{"text": ln, "priority": 100, "fixed": True}], width)
            for ln in self.header_lines(width)]
        footer = [_ellipsis_cell(row, width)
                  for row in self.telemetry_lines(width, height)]
        hint = self._effective_hint_bar(width)
        transcript_heading = i18n.t("tui.transcript", lang=self.lang)
        if self.diff_pane_open and not show_diff:
            transcript_heading += "  [/diff pane needs width >= 100]"
        prompt_rows, _cursor_row, _cursor_col = self._prompt_lines(
            width, max_rows=m["max_prompt_rows"])
        body_height = m["body_height"]
        avail_t = m["transcript_viewport_height"]
        left = [transcript_heading] + self._transcript_rows(
            m["transcript_width"], avail_t)

        if show_sidebar or show_diff:
            side_width = m["side_width"]
            left_width = m["left_width"]
            right = (self._diff_pane_rows(m["side_inner_width"], body_height)
                     if show_diff
                     else self._sidebar_lines(m["side_inner_width"], body_height))
            popup = self._overlay_popup_lines(
                m["transcript_width"], max_rows=avail_t)
            if popup:
                while len(left) < avail_t + 1:
                    left.append("")
                for p_i, p_line in enumerate(popup):
                    row_slot = max(1, avail_t + 1 - len(popup) + p_i)
                    if row_slot < len(left):
                        left[row_slot] = p_line
            body: list[str] = []
            for row in range(body_height):
                lt = left[row] if row < len(left) else ""
                rt = right[row] if row < len(right) else ""
                body.append(
                    self._paint_surface(lt, left_width, bg_token="bg")
                    + "\u2502"
                    + self._paint_surface(rt, side_width, bg_token="surface"))
        else:
            body = [self._paint_surface(row, width, bg_token="bg")
                    for row in left[:body_height]]
            while len(body) < body_height:
                body.append(self._paint_surface("", width, bg_token="bg"))
            popup = self._overlay_popup_lines(
                m["transcript_width"], max_rows=avail_t)
            if popup:
                for p_i, p_line in enumerate(popup):
                    row_slot = max(1, body_height - len(popup) + p_i)
                    if row_slot < len(body):
                        body[row_slot] = self._paint_surface(
                            p_line, width, bg_token="bg")

        lines = [self._paint_surface(row, width, bg_token="surface")
                 for row in header]
        lines.extend(body)
        lines.extend(
            self._paint_surface(row, width, bg_token="surface")
            for row in footer)
        lines.append(self._paint_surface(hint, width, bg_token="surface_alt"))
        for prompt_row in prompt_rows:
            lines.append(
                self._paint_surface(prompt_row, width, bg_token="surface_alt"))

        if len(lines) < height:
            lines.extend(
                self._paint_surface("", width, bg_token="bg")
                for _ in range(height - len(lines)))
        return "\n".join(lines[:height])

    def render(self, width: int | None = None,
               height: int | None = None) -> str:
        return self.render_frame(width, height)

    def layout(self, width: int | None = None,
               height: int | None = None) -> str:
        return self.render_frame(width, height)

    # --- output ------------------------------------------------------------
    def _write(self, text: str) -> None:
        with self._write_lock:
            try:
                self.stdout.write(text)
                self.stdout.flush()
            except (OSError, ValueError, AttributeError):
                pass

    def _redraw(self, force: bool = False) -> None:
        if not force and not self._dirty:
            return
        lock = self._get_redraw_lock()
        if force:
            lock.acquire()
        elif not lock.acquire(blocking=False):
            return
        try:
            if not force and not self._dirty:
                return
            # Clear `_dirty` before rendering so any concurrent mutation that
            # arrives mid-frame re-sets `_dirty = True` and is never dropped.
            self._dirty = False
            width, height = self._size()
            if self.screen_reader:
                # Screen-reader mode: no frame and no cursor movement, only the
                # rows appended since the last write, as linear [TAG] lines.
                self._emit_new_rows(width)
                return
            if self.headless and not self.interactive:
                # Scripted runs print each new transcript and activity row once,
                # plus the telemetry line when its numbers move. Repainting the
                # whole frame after every command repeated the transcript many
                # times over, so no frame is written here.
                scripted_width = self._pinned_width or _HEADLESS_WIDTH
                self._emit_new_rows(scripted_width)
                self._emit_telemetry_delta(scripted_width)
                return
            frame = self.render_frame(width, height)
            did_resize = bool(getattr(self, "_resized", False))
            last_sz = getattr(self, "_last_rendered_size", None)
            if last_sz is not None and last_sz != (width, height):
                did_resize = True
            self._resized = False
            self._last_rendered_size = (width, height)
            prefix_seq = _CLEAR if (self.interactive and did_resize) else _HOME
            reset_seq = "\x1b[0m" if self._colors_on() else ""
            write_lock = getattr(self, "_write_lock", None)
            if write_lock is not None:
                with write_lock:
                    if self.interactive:
                        row, col = self._cursor_screen_position(width, height)
                        self._write(_SYNC_ON + prefix_seq + frame + reset_seq
                                    + "\x1b[J" + _HIDE_CURSOR
                                    + f"\x1b[{row};{col}H"
                                    + _SHOW_CURSOR + _SYNC_OFF)
                    else:
                        self._write(frame + "\n")
            else:
                if self.interactive:
                    row, col = self._cursor_screen_position(width, height)
                    self._write(_SYNC_ON + prefix_seq + frame + reset_seq
                                + "\x1b[J" + _HIDE_CURSOR
                                + f"\x1b[{row};{col}H"
                                + _SHOW_CURSOR + _SYNC_OFF)
                else:
                    self._write(frame + "\n")
        finally:
            lock.release()

    def _emit_telemetry_delta(self, width: int) -> None:
        """One `telemetry:` line in scripted output, written only when the
        context and token numbers have changed since the last write."""
        text = " ".join(row.strip() for row in self.telemetry_lines(width)
                        if row.strip())
        if not text or text == self._headless_telemetry:
            return
        self._headless_telemetry = text
        rows = _headless_rows("telemetry", text, width)
        self._write("\n".join(sr_encode(row, self._output_encoding())
                              for row in rows) + "\n")

    def _sr_row_keys(self, kind: str, text: str) -> tuple[set[str], bool]:
        """Canonical identity keys for a screen-reader row, so worker stderr
        lines don't repeat structured `task:` / `ok applied` rows."""
        body = sr_plain(text).strip()
        is_stderr = body.startswith("[stderr] ")
        if body.startswith(("[stderr] ", "[stdout] ")):
            body = body.split("] ", 1)[1].strip()
        keys: set[str] = set()
        m = re.match(r"^=+\s*task(?:\s+\([^)]*\)|\s+\d+)?\s*:\s*(.*?)\s*=+$",
                     body)
        if m:
            keys.add("task:" + " ".join(m.group(1).split()).lower())
        elif body.startswith("task:"):
            title = " ".join(body[len("task:"):].split()).lower()
            if title:
                keys.add("task:" + title)
        m = re.match(r"^\[\s*(ok|FAIL)\s*\]\s*(.+?):\s*(.*)$", body)
        if m:
            status = "ok" if m.group(1) == "ok" else "failed"
            keys.add(f"applied:{status}:{m.group(2).strip().lower()}:"
                     f"{m.group(3).strip()}")
        m = re.match(r"^ok applied\s+(.+?):\s*(.*)$", body)
        if m:
            keys.add(f"applied:ok:{m.group(1).strip().lower()}:"
                     f"{m.group(2).strip()}")
        m = re.match(r"^failed(?: failed)?\s+(.+?):\s*(.*)$", body)
        if m:
            keys.add(f"applied:failed:{m.group(1).strip().lower()}:"
                     f"{m.group(2).strip()}")
        return keys, is_stderr

    def _screen_reader_rows(self, entries, width: int) -> list[str]:
        seen = getattr(self, "_sr_seen_keys", None)
        if seen is None:
            seen = set()
            self._sr_seen_keys = seen
        result: list[dict] = []
        local: dict[str, int] = {}
        for kind, text in entries:
            for row in self._linear_rows(kind, text, width):
                keys, is_stderr = self._sr_row_keys(kind, text)
                if keys:
                    dup_i = next((local[k] for k in keys if k in local), None)
                    if dup_i is not None:
                        prev = result[dup_i]
                        if prev["is_stderr"] and not is_stderr:
                            result[dup_i] = {"row": row, "keys": keys,
                                             "is_stderr": is_stderr}
                            for k in keys:
                                local[k] = dup_i
                        continue
                    if any(k in seen for k in keys):
                        continue
                result.append({"row": row, "keys": keys,
                               "is_stderr": is_stderr})
                for k in keys:
                    local[k] = len(result) - 1
        for item in result:
            seen.update(item["keys"])
        return [item["row"] for item in result]

    def _emit_new_rows(self, width: int) -> None:
        """Write the transcript and activity rows appended since the last call
        as plain text. Headless scripts and screen-reader mode both use it."""
        with self._write_lock:
            new_rows = self.transcript[self._headless_sent:]
            new_activity = self.activity[self._headless_activity_sent:]
            self._headless_sent = len(self.transcript)
            self._headless_activity_sent = len(self.activity)
            chunks: list[str] = []
            if self.screen_reader:
                entries = [(kind, text) for kind, text in new_rows]
                entries += [("activity", item) for item in new_activity]
                rows = self._screen_reader_rows(entries, width)
                if rows:
                    chunks.append("\n".join(rows))
            else:
                if new_rows:
                    chunks.append("\n".join(
                        row for kind, text in new_rows
                        for row in self._linear_rows(kind, text, width)))
                if new_activity:
                    chunks.append("\n".join(
                        row for item in new_activity
                        for row in self._linear_rows("activity", item, width)))
            if chunks:
                self._write("\n" + "\n".join(chunks) + "\n")

    def _linear_rows(self, kind: str, text: str, width: int) -> list[str]:
        if kind == "tool_card":
            m = re.match(r"^__TOOL_CARD__:(\d+)$", str(text).strip())
            card = self.get_tool_card(int(m.group(1))) if m else None
            if card is not None:
                body = self._render_tool_card_text(card)
                if self.screen_reader:
                    return sr_rows("TOOL", body, self._output_encoding())
                return _headless_rows("tool_card", body, width)
        if self.screen_reader:
            return sr_rows(sr_tag(kind, text), text, self._output_encoding())
        return _headless_rows(kind, text, width)

    def _output_encoding(self) -> str:
        return str(getattr(self.stdout, "encoding", None) or "utf-8")

    def _append(self, text: str, kind: str = "system") -> None:
        # Background workers (update check, probes) append while the main
        # thread reads the same transcript for a frame. The write lock keeps
        # the list/counters consistent, and a worker that arrives after
        # close() cannot mutate a torn-down session.
        with self._write_lock:
            if self._closed:
                return
            body = _untrusted_text(text)
            # WP-91002B: the /help block grew past the old 12000-char view
            # cap (the new /profile lora_adapter and /trajectories entries),
            # which clipped whole sections mid-line. 16000 keeps the bounded
            # transcript view while leaving the help's command list intact.
            if len(body) > 16000:
                body = body[:16000] + "\n[truncated in the transcript view]"
            # TUI-06: keep a multi-line message as ONE entry so `_wrap_...`
            # puts the role marker (◆ / ») only on the first line and keeps a
            # ```diff fence spanning the whole block.
            self.transcript.append((kind, body))
            self._dirty = True

    def append(self, text: str, kind: str = "system") -> None:
        """Public log append (keeps a scrolled-back viewport stationary)."""
        self._append(text, kind)

    def log(self, text: str, kind: str = "system") -> None:
        self._append(text, kind)

    def _append_many(self, text: str, kind: str = "system") -> None:
        self._append(text, kind)

    def _set_banner(self, text: str) -> None:
        self._prompt_banner = _untrusted_text(text)

    # --- session switcher and picker overlays -------------------------------
    def _overlay_popup_lines(self, width: int,
                             max_rows: int | None = None) -> list[str]:
        if self._perm_waiting or self._modal_ready.is_set():
            return []
        if getattr(self, "_sessions_browser_open", False):
            return self._sessions_browser_popup_lines(width, max_rows=max_rows)
        if self._switcher_open:
            return self._switcher_popup_lines(width, max_rows=max_rows)
        if self.picker_open and self.picker_items:
            return self._picker_popup_lines(width)
        if getattr(self, "slash_popup_open", False):
            return self._slash_popup_lines(width, max_rows=max_rows)
        if self.btw_open:
            return self._btw_popup_lines(width, max_rows=max_rows)
        if self.how_open:
            return self._how_popup_lines(width, max_rows=max_rows)
        return []

    def _slash_popup_lines(self, width: int,
                           max_rows: int | None = None) -> list[str]:
        """The inline `/` command popup: filtered slash commands (built-in and
        custom `.pedacito/commands/*.md`), with an 8-item scrolling window."""
        cap = max(10, width - 1)
        items = list(getattr(self, "slash_popup_items", ()) or ())
        total = len(items)
        q = str(getattr(self, "slash_popup_query", "") or "")
        if not q.startswith("/"):
            q = "/" + q
        win = 8 if max_rows is None else max(1, min(8, int(max_rows) - 1))
        if not total:
            head = f"  Commands  {q}_   Enter/Tab insert \u00b7 Esc close"
            return [self._style(_clip_cell(head, cap), "accent", bold=True)]
        idx = max(0, min(int(getattr(self, "slash_popup_index", 0) or 0),
                         total - 1))
        scroll_top = int(getattr(self, "_slash_popup_scroll", 0) or 0)
        if idx < scroll_top:
            scroll_top = idx
        elif idx >= scroll_top + win:
            scroll_top = idx - win + 1
        scroll_top = max(0, min(scroll_top, max(0, total - win)))
        self._slash_popup_scroll = scroll_top
        visible = items[scroll_top:scroll_top + win]
        pos_tag = f" ({idx + 1}/{total})" if total > win else ""
        head = f"  Commands  {q}_{pos_tag}   Enter/Tab insert \u00b7 Esc close"
        lines = [self._style(_clip_cell(head, cap), "accent", bold=True)]
        for offset, cmd in enumerate(visible):
            real_idx = scroll_top + offset
            selected = real_idx == idx
            marker = "\u25b8 " if selected else "  "
            cut = _clip_cell(f"  {marker}{cmd}", cap)
            lines.append(self._style(cut, "accent" if selected else "muted",
                                     bold=selected))
        return lines

    # --- /btw overlay and live /diff pane -----------------------------------
    def _overlay_markdown_line(self, raw: str) -> str:
        """Inline Markdown for the ephemeral overlays: strip heading markers,
        bold/code delimiters even with colour off, and style semantically."""
        text = str(raw or "")
        heading = False
        m = re.match(r"^(\s{0,3})#{1,6}\s+(.*)$", text)
        if m:
            text = m.group(1) + m.group(2)
            heading = True
        text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
        if self._colors_on():
            text = re.sub(
                r"\*\*([^*\n]+)\*\*",
                lambda mm: self._style_semantic(
                    mm.group(1), "text", bold=True, bg_token="bg"),
                text)
            text = re.sub(
                r"`([^`\n]+)`",
                lambda mm: self._style_semantic(
                    mm.group(1), "cyan", bg_token="bg"),
                text)
            if heading:
                text = self._style_semantic(
                    text, "text", bold=True, bg_token="bg")
        else:
            text = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text)
            text = re.sub(r"`([^`\n]+)`", r"\1", text)
        return text

    def _side_popup_lines(self, width: int, max_rows: int | None,
                          *, head: str, question: str, answer: str,
                          scroll_attr: str) -> list[str]:
        cap = max(10, width - 1)
        limit_rows = 12 if max_rows is None else max(3, int(max_rows))
        lines = [self._style(_ellipsis_cell(head, cap),
                             "accent", bold=True)]
        q_text = _untrusted_text(question)
        q_line = f"  Q: {q_text}"
        lines.append(self._style(_ellipsis_cell(q_line, cap), "muted"))
        ans_text = _untrusted_text(answer)
        answer_rows: list[str] = []
        if ans_text:
            for raw in ans_text.splitlines() or [""]:
                if not raw.strip():
                    answer_rows.append("")
                    continue
                styled = self._overlay_markdown_line(raw)
                lead = len(raw) - len(raw.lstrip(" "))
                rest = raw[lead:]
                marker = re.match(r"(?:[-*+]\s+|\d+[.)]\s+|>\s+)", rest)
                extra = len(marker.group(0)) if marker else 0
                cont = "  " + " " * (lead + extra)
                answer_rows.extend(_wrap_ansi_text(
                    "  " + styled, max(10, cap),
                    subsequent_indent=cont))
        if not answer_rows and not question and not answer:
            answer_rows = []
        available = max(1, limit_rows - len(lines))
        if len(answer_rows) <= available:
            lines.extend(answer_rows)
            return lines[:limit_rows]
        # Scrollable: reserve the final row for the more/position marker.
        view = max(1, available - 1)
        total = len(answer_rows)
        max_scroll = max(0, total - view)
        scroll = max(0, min(int(getattr(self, scroll_attr, 0) or 0),
                            max_scroll))
        setattr(self, scroll_attr, scroll)
        lines.extend(answer_rows[scroll:scroll + view])
        below = total - (scroll + view)
        if below > 0 and scroll > 0:
            foot = (f"  \u2191 {scroll} above / \u2193 {below} more below"
                    " \u00b7 PgUp/PgDn scroll")
        elif below > 0:
            foot = (f"  \u2193 {below} more line(s) below"
                    " \u00b7 PgDn scroll")
        else:
            foot = (f"  \u2191 {scroll} more line(s) above"
                    " \u00b7 PgUp scroll")
        lines.append(self._style(_ellipsis_cell(foot, cap), "muted"))
        return lines[:limit_rows]

    def _btw_popup_lines(self, width: int,
                         max_rows: int | None = None) -> list[str]:
        """The ephemeral /btw answer: a header, the question and a scrolling
        wrapped Markdown viewport with a more/position marker."""
        busy = "  thinking..." if self.btw_busy else ""
        head = f"  /btw{busy}  Esc close \u00b7 /btw clear"
        return self._side_popup_lines(
            width, max_rows, head=head, question=self.btw_question,
            answer=self.btw_answer, scroll_attr="btw_scroll")

    def _how_popup_lines(self, width: int,
                         max_rows: int | None = None) -> list[str]:
        """The ephemeral /how help answer, never part of the transcript."""
        busy = "  thinking..." if self.how_busy else ""
        head = f"  /how{busy}  Esc close \u00b7 /how clear"
        return self._side_popup_lines(
            width, max_rows, head=head, question=self.how_question,
            answer=self.how_answer, scroll_attr="how_scroll")

    def _diff_pane_rows(self, width: int, height: int) -> list[str]:
        """The live /diff pane for the right split column."""
        body = list(getattr(self, "diff_pane_lines", ()) or ())
        room = max(0, int(height) - 1)
        top = max(0, min(int(self.diff_pane_scroll), max(0, len(body) - room)))
        self.diff_pane_scroll = top
        title = f" /diff live  {len(body)} line(s)  /diff off closes"
        rows = [self._style(_clip_cell(title, max(10, width)),
                            "accent", bold=True, bg_token="surface")]
        diff_kw = self._diff_style_kwargs(bg_token="surface")
        for line in body[top:top + room]:
            rows.append(style_unified_diff_line(
                _untrusted_text(line), **diff_kw))
        return rows

    def _attention_badge(self, state: str) -> str:
        return {"running": "[running]", "waiting_permission": "[perm]",
                "paused": "[paused]", "blocked": "[blocked]", "stale": "[stale]",
                "done": "[done]", "failed": "[failed]"}.get(str(state or ""), "")

    def _switcher_popup_lines(self, width: int,
                              max_rows: int | None = None) -> list[str]:
        """The Ctrl+K session switcher: a filter line and a scrolling window
        (up to 60 items) with attention badges, pin marker, branch and FTS5
        preview."""
        all_items = list(getattr(self, "_switcher_items", ()) or ())[:60]
        total = len(all_items)
        win = 60 if max_rows is None else max(1, min(60, int(max_rows) - 1))
        idx = max(0, min(int(getattr(self, "_switcher_index", 0) or 0),
                         max(0, total - 1)))
        pos_tag = f" ({idx + 1}/{total})" if total > win else ""
        head = (f"  Switch session  /{self._switcher_query}_{pos_tag}   "
                "Enter open \u00b7 Esc close")
        lines = [self._style(_clip_cell(head, max(10, width - 1)),
                             "accent", bold=True)]
        if not all_items:
            lines.append(self._style(_clip_cell(
                "    no matching sessions", max(10, width - 1)), "muted"))
            return lines
        scroll_top = int(getattr(self, "_switcher_scroll", 0) or 0)
        if idx < scroll_top:
            scroll_top = idx
        elif idx >= scroll_top + win:
            scroll_top = idx - win + 1
        scroll_top = max(0, min(scroll_top, max(0, total - win)))
        self._switcher_scroll = scroll_top
        items = all_items[scroll_top:scroll_top + win]
        for offset, row in enumerate(items):
            real_idx = scroll_top + offset
            selected = real_idx == idx
            marker = "\u25b8 " if selected else "  "
            pin = "*" if row.get("pinned") else " "
            branch = f" [{row['git_branch']}]" if row.get("git_branch") else ""
            badge = self._attention_badge(row.get("attention", ""))
            title = _untrusted_text(str(row.get("title") or ""))
            raw = f"  {marker}{pin}{title}{branch}"
            if badge:
                raw += f" {badge}"
            if row.get("preview"):
                raw += f"  {row['preview']}"
            cut = _clip_cell(" ".join(_untrusted_text(raw).splitlines()), max(10, width - 1))
            lines.append(self._style(cut, "accent" if selected else "muted",
                                     bold=selected))
        return lines

    def _sessions_browser_badge(self, row: dict) -> str:
        """One compact status badge per row: archived > store status_badge >
        live attention > FTS hit. Never wider than 14 cells."""
        if row.get("archived"):
            return "[archived]"
        badge = _untrusted_text(str(row.get("status_badge") or "")).strip()
        if badge:
            return f"[{badge[:12]}]"
        attention = str(row.get("attention") or "")
        if attention and attention != "idle":
            mapped = self._attention_badge(attention)
            if mapped:
                return mapped
        if row.get("fts"):
            return "[fts]"
        return ""

    def _sessions_browser_popup_lines(self, width: int,
                                      max_rows: int | None = None) -> list[str]:
        """WP-9705 (Slice 5C): the /sessions grouped browser — a full-height
        overlay over the current project's SessionStore with ordered sections
        (Pinned, folders/tags, Active, Archived last), fork/child indenting,
        badges, a live filter line and a localized footer of controls. Rows
        are column-aligned so badges and turn counts never clip or shift."""
        cap = max(10, int(width) - 1)
        rows_avail = max(4, int(max_rows) if max_rows else 20)
        view_rows = max(1, rows_avail - 2)  # header + footer
        self._sessions_browser_view_rows = view_rows
        items = list(getattr(self, "_sessions_browser_items", ()) or ())
        query = str(getattr(self, "_sessions_browser_query", "") or "")
        mode = str(getattr(self, "_sessions_browser_group_by", "folder") or "folder")
        mode_label = i18n.t(f"tui.sessions.mode.{mode}", lang=self.lang) or mode
        count = int(getattr(self, "_sessions_browser_count", 0) or 0)
        head = i18n.t("tui.sessions.title", lang=self.lang, count=count,
                      mode=mode_label, query=query)

        # --- first pass: shared column widths over every visible row -------
        badge_w = 0
        turns_w = 0
        for item in items:
            if item.get("kind") != "row":
                continue
            badge_w = max(badge_w, _display_width(self._sessions_browser_badge(item)))
            n = _as_int(item.get("turn_count"), -1)
            if n >= 0:
                turns_w = max(turns_w, len(f"{n}t"))

        # --- second pass: one display line per item (items stay parallel) --
        body: list[tuple[bool, str]] = []
        active_sid = str(getattr(self, "_active_session_id", "") or "")
        store_sid = str(getattr(self, "_store_sid", "") or "")
        fork_glyph = _safe_glyph("\u21b3 ", "-> ")
        for pos, item in enumerate(items):
            if item.get("kind") == "header":
                label = " ".join(_untrusted_text(str(item.get("label") or "")).splitlines())
                body.append((False, f"  {label} ({int(item.get('count') or 0)})"))
                continue
            row = item
            selected = pos == int(getattr(self, "_sessions_browser_index", 0) or 0)
            current = str(row.get("session_id") or "") in (active_sid, store_sid)
            marker = ("\u25b8 " if selected
                      else ("\u00b7 " if current else "  "))
            pin = "*" if row.get("pinned") else " "
            lead = "  " + marker + pin + " "
            if _as_int(row.get("depth"), 0):
                lead += "  " + fork_glyph
            badge = self._sessions_browser_badge(row)
            badge_field = (_fit_cell(badge, badge_w) + " ") if badge_w else ""
            n = _as_int(row.get("turn_count"), -1)
            turns_txt = f"{n}t" if n >= 0 else ""
            turns_field = turns_txt.rjust(turns_w) if turns_w else ""
            avail_left = cap - ((turns_w + 1) if turns_w else 0)
            base_w = _display_width(lead + badge_field)
            title_budget = max(8, avail_left - base_w - 1)
            info = ""
            if row.get("git_branch"):
                info += f" [{row['git_branch']}]"
            if row.get("model"):
                info += " {" + str(row["model"])[:18] + "}"
            info_budget = (max(0, min(len(info), title_budget // 3))
                           if info else 0)
            title_text = _ellipsis_cell(
                " ".join(_untrusted_text(str(row.get("title") or "")).splitlines()),
                max(8, title_budget - ((info_budget + 1) if info_budget else 0)))
            text = lead + badge_field + title_text
            info_text = (_ellipsis_cell(_untrusted_text(info), info_budget)
                         if info_budget > 2 else "")
            if info_text:
                text += " " + info_text
            text = _fit_cell(text, avail_left)
            if turns_field:
                text += " " + turns_field
            body.append((True, text))

        # --- scrolling window keeping the selection visible ----------------
        total = len(body)
        idx = max(0, min(int(getattr(self, "_sessions_browser_index", 0) or 0),
                         max(0, total - 1)))
        scroll = int(getattr(self, "_sessions_browser_scroll", 0) or 0)
        if idx < scroll:
            scroll = idx
        elif idx >= scroll + view_rows:
            scroll = idx - view_rows + 1
        scroll = max(0, min(scroll, max(0, total - view_rows)))
        self._sessions_browser_scroll = scroll
        window = body[scroll:scroll + view_rows]

        # --- assemble the full-height overlay ------------------------------
        lines = [self._style(_clip_cell(f"  {head}_", cap), "accent", bold=True)]
        if not items:
            msg = (i18n.t("tui.sessions.no_match", lang=self.lang, query=query)
                   if query.strip()
                   else i18n.t("tui.sessions.empty", lang=self.lang))
            lines.append(self._style(_clip_cell("  " + msg, cap), "muted"))
            view_rows -= 1
        for pos in range(view_rows):
            if pos < len(window):
                is_row, text = window[pos]
                if not is_row:
                    lines.append(self._style(
                        _clip_cell(text, cap), "accent", bold=True))
                else:
                    sel = (scroll + pos) == idx
                    lines.append(self._style(
                        _clip_cell(text, cap),
                        "accent" if sel else "muted", bold=sel))
            else:
                lines.append("")
        footer = i18n.t("tui.sessions.footer", lang=self.lang)
        lines.append(self._style(_ellipsis_cell("  " + footer, cap), "muted"))
        return lines[:rows_avail]

    # --- picker overlay ----------------------------------------------------
    def _picker_popup_lines(self, width: int) -> list[str]:
        """Render the 6-row inline `@` fuzzy dropdown overlay."""
        items = list(getattr(self, "picker_items", ()) or ())[:6]
        lines: list[str] = []
        for idx, item in enumerate(items):
            selected = idx == self.picker_index
            marker = "\u25b8 " if selected else "  "
            kind = str(item.get("kind") or "file")
            badge = {"file": "[file]", "symbol": "[sym]", "image": "[img]"}.get(
                kind, f"[{kind}]")
            val = str(item.get("value") or "")
            raw_row = f"  {marker}{badge:<6} @{val}"
            cut = _clip_cell(raw_row, max(10, width - 1))
            if selected:
                lines.append(self._style(cut, "accent", bold=True))
            else:
                lines.append(self._style(cut, "muted"))
        return lines


def _campaign_cell(value, width: int) -> str:
    text = " ".join(str(value or "-").split()) or "-"
    if len(text) > width:
        text = text[:max(1, width - 1)] + "~"
    return text.ljust(width)


def campaign_dag_lines(detail: dict, tr, *, width: int = 100) -> list[str]:
    """A compact, ASCII-only status table for one campaign snapshot.

    ``tr`` maps an ``tui.campaign.*`` key (with keyword placeholders) to text.
    Plain characters and no box-drawing, so it reads the same on a headless
    console and in high-contrast mode.
    """
    camp = detail.get("campaign") or {}
    bud = detail.get("budget") or {}
    rows = detail.get("work_packages") or []
    cid = str(camp.get("campaign_id") or "")
    lines = [tr("head", id=cid, status=str(camp.get("status") or ""),
                approved="yes" if camp.get("approved") else "no")]
    goal = str(camp.get("goal") or "")
    if goal:
        lines.append("  " + tr("goal", goal=goal[:width]))
    cost_cap = (f"${float(bud['max_cost']):.4f}" if bud.get("max_cost") is not None
                else tr("unbounded"))
    time_cap = (f"{float(bud['max_minutes']):.1f}m"
                if bud.get("max_minutes") is not None else tr("unbounded"))
    lines.append("  " + tr(
        "burn", cost=f"{float(bud.get('cost_usd') or 0.0):.4f}", cost_cap=cost_cap,
        elapsed=f"{float(bud.get('elapsed_seconds') or 0.0):.1f}", time_cap=time_cap,
        tin=int(bud.get("tokens_in") or 0), tout=int(bud.get("tokens_out") or 0)))
    leases = (detail.get("leases") or {}).get("active") or []
    lease_text = ", ".join(
        f"{lease.get('model_id') or '?'}@{lease.get('server_url') or '?'}"
        for lease in leases) or tr("none")
    lines.append("  " + tr("leases", leases=lease_text))
    head = (f"  {_campaign_cell(tr('col_wp'), 12)} {_campaign_cell(tr('col_status'), 9)} "
            f"{_campaign_cell(tr('col_tier'), 13)} {_campaign_cell(tr('col_locks'), 12)} "
            f"{_campaign_cell(tr('col_deps'), 12)} {tr('col_lease')}")
    lines.append(head.rstrip())
    for row in rows:
        lease_bits = [str(lease.get("model_id") or "?")
                      for lease in row.get("leases") or []]
        cells = (
            _campaign_cell(row.get("wp_id"), 12),
            _campaign_cell(row.get("status"), 9),
            _campaign_cell(row.get("profile_tier"), 13),
            _campaign_cell(", ".join(row.get("mutex_groups") or []), 12),
            _campaign_cell(", ".join(row.get("dependencies") or []), 12),
            ", ".join(lease_bits) or "-",
        )
        lines.append(("  " + " ".join(cells)).rstrip())
    takeover = str(camp.get("takeover_wp_id") or "")
    if takeover:
        lines.append(tr("takeover", wp=takeover, id=cid))
    return lines
