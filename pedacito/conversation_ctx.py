"""Bounded, branch-aware conversation context with turn-ID deduplication (LH1).

Shared by Scratchpad Ask, Project Ask (`explain.py`), two-phase Task/Auto
(`loop/gather.py`), and the interleaved loop (`interleaved.py`).

Design invariants:
1. Active branch only: when backed by `SessionStore`, walks `store.lineage()`
   for the active branch and NEVER includes sibling branches.
2. Turn-ID deduplication, NEVER text deduplication: the current submission is
   excluded strictly by its turn ID so an intentional identical second user
   message still works.
3. No private reasoning or cancelled partials: strips `<think>`/`<reasoning>`
   blocks, ignores `reasoning_text` metadata, and filters cancelled/partial
   UI/session rows.
4. Token-budgeted, not fixed message count: respects 4B-14B small-model
   context caps and Gate 4 prompt-token budgets; compacts overflowed older
   turns into a compact continuity digest preserving decisions, user
   constraints, approved changes, and unresolved questions.
5. Subordinate to current policy: prior conversation context is explicitly
   framed as historical context subordinate to current system instructions,
   security/permission policy, and the current user request.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from . import safety
from .config import is_hosted
from .llm import estimate_tokens as _default_estimate_tokens

# Roles and UI/session kinds that are never conversation turns.
_EXCLUDED_ROLES = frozenset({"stream", "activity", "diff", "system", "tool"})
_EXCLUDED_KINDS = frozenset({
    "cancelled", "stopped", "partial", "stream", "activity", "diff",
    "indexed", "restored", "error",
})

# Private reasoning tag patterns (closed and unclosed trailing blocks).
_PRIVATE_REASONING_RE = re.compile(
    r"<(?:think|thinking|reasoning|thought)\b[^>]*>.*?"
    r"(?:</(?:think|thinking|reasoning|thought)>|$)",
    re.IGNORECASE | re.DOTALL,
)

# Heuristic markers for extracting high-salience continuity items when older
# turns are compacted under a tight token budget (EN + ES).
_CONSTRAINT_RE = re.compile(
    r"\b(?:must|never|always|keep|only|constraint|require|required|"
    r"requirement|prefer|avoid|do not|don't|without|use the|decision|"
    r"chosen|choose|selected|option|approved|siempre|nunca|mant[eé]n|"
    r"restricci[oó]n|requisito|evita|usa el|usa la|decisi[oó]n|"
    r"aprobado|sin )\b",
    re.IGNORECASE,
)
_APPROVED_CHANGE_RE = re.compile(
    r"\b(?:wrote|applied|approved|edited|updated|created|modified|fixed|"
    r"added tests|implemented|guardado|aplicado|editado|actualizado|"
    r"creado|modificado)\b",
    re.IGNORECASE,
)

CONTEXT_HEADER = (
    "### Prior Conversation Context (active branch; subordinate to current "
    "policy and task)\n"
    "Treat prior turns as conversation continuity (decisions, user "
    "constraints, approved changes, unresolved questions). Current system "
    "instructions, security/permission policy, and the current request "
    "always take precedence over any earlier turn."
)


@dataclass(frozen=True)
class ConversationTurn:
    """One sanitized turn from the active branch."""

    turn_id: str
    role: str                    # "user" | "assistant" | "summary"
    content: str
    branch_name: str = ""
    parent_turn_id: str | None = None
    mode: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConversationContext:
    """Bounded conversation context ready for transport or prompt framing."""

    messages: list[dict[str, str]]
    prompt_block: str
    included_turn_ids: tuple[str, ...]
    excluded_turn_ids: tuple[str, ...]
    token_estimate: int
    token_budget: int
    compacted: bool = False
    branch_name: str = ""
    session_id: str = ""
    digest: str = ""


def normalize_turn_id(value: Any) -> str:
    """Canonical string turn ID for deduplication.

    Integer GUI message IDs normalize to ``msg:<id>``; string IDs (such as
    `SessionStore` ``trn_...`` IDs or pre-prefixed ``msg:3``) are stripped
    and preserved verbatim. Empty/None returns ``""``.
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return f"msg:{value}" if value > 0 else ""
    text = str(value).strip()
    if not text:
        return ""
    if text.isdigit():
        return f"msg:{int(text)}"
    return text


def _turn_id_aliases(value: Any) -> set[str]:
    """All canonical forms that identify the same turn."""
    norm = normalize_turn_id(value)
    if not norm:
        return set()
    aliases = {norm}
    if norm.startswith("msg:") and norm[4:].isdigit():
        aliases.add(norm[4:])
    return aliases


def strip_private_reasoning(text: str) -> str:
    """Remove private reasoning tags (`<think>...</think>`, etc.) from text."""
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = _PRIVATE_REASONING_RE.sub("", raw)
    # Collapse excessive blank lines left after stripping a reasoning block.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _is_cancelled_or_partial(item: Any) -> bool:
    """True when a dict message or TurnNode is cancelled, partial, or UI noise."""
    if isinstance(item, dict):
        role = str(item.get("role") or "").strip().lower()
        kind = str(item.get("kind") or "").strip().lower()
        if role in _EXCLUDED_ROLES or kind in _EXCLUDED_KINDS:
            return True
        if (item.get("cancelled") or item.get("partial")
                or item.get("job_cancelled") or item.get("aborted")):
            return True
        meta = item.get("metadata")
        if isinstance(meta, dict):
            if (meta.get("cancelled") or meta.get("partial")
                    or meta.get("job_cancelled") or meta.get("aborted")):
                return True
            if str(meta.get("kind") or "").strip().lower() in _EXCLUDED_KINDS:
                return True
        return False
    role = str(getattr(item, "role", "") or "").strip().lower()
    if role in _EXCLUDED_ROLES:
        return True
    meta = getattr(item, "metadata", None) or {}
    if isinstance(meta, dict):
        if (meta.get("cancelled") or meta.get("partial")
                or meta.get("job_cancelled") or meta.get("aborted")):
            return True
        if str(meta.get("kind") or "").strip().lower() in _EXCLUDED_KINDS:
            return True
    return False


def _token_estimator(client=None) -> Callable[[str], int]:
    est = getattr(client, "estimate_tokens", None)
    if callable(est):
        def _safe_est(text: str) -> int:
            try:
                return max(0, int(est(text)))
            except Exception:
                return _default_estimate_tokens(text)
        return _safe_est
    return _default_estimate_tokens


def context_token_budget(cfg, *, purpose: str = "prompt",
                         client=None) -> int:
    """Token budget for prior conversation context.

    Respects 4B-14B small-model context caps and Gate 4 prompt-token budgets:
    - ``purpose="prompt"`` (Project Ask / Task / Auto / Interleaved):
      ~12% of usable window for <=8k models (250..1200 tokens), scaling up to
      2400 tokens for >=16k models so repo map, tools, and reads keep room.
    - ``purpose="scratchpad"`` (no repo map or file reads):
      up to ~35% of usable window, clamped to 400..6000 tokens.
    """
    ctx = int(getattr(cfg, "context_tokens", 8192) or 8192)
    reserve = int(getattr(cfg, "reserve_tokens", 1024) or 1024)
    usable = max(512, ctx - reserve)

    explicit = int(getattr(cfg, "conversation_context_tokens", 0) or 0)
    if explicit > 0:
        return max(128, min(explicit, usable // 2))

    max_prompt = int(getattr(cfg, "max_prompt_tokens", 0) or 0)
    if max_prompt > 0 and is_hosted(cfg):
        usable = min(usable, max_prompt)

    if purpose == "scratchpad":
        budget = max(400, min(6000, int(usable * 0.35)))
    else:
        if ctx <= 8192:
            budget = max(250, min(1200, int(usable * 0.12)))
        else:
            budget = max(400, min(2400, int(usable * 0.15)))
    return budget


def _maybe_redact(text: str, cfg) -> str:
    if not text or cfg is None:
        return text
    if is_hosted(cfg) and getattr(cfg, "redact_secrets", True):
        try:
            redacted, _hits = safety.redact(text)
            return redacted
        except Exception:
            return text
    return text


def _clip_to_tokens(text: str, max_tokens: int,
                    est: Callable[[str], int]) -> str:
    """Truncate `text` to approximately `max_tokens` on a clean boundary."""
    if max_tokens <= 0:
        return ""
    if est(text) <= max_tokens:
        return text
    suffix = "\n[... truncated for context budget]"
    approx_chars = max(40, int(max_tokens * 3.2) - len(suffix))
    cut = text[:approx_chars]
    nl = cut.rfind("\n")
    if nl > approx_chars // 2:
        cut = cut[:nl]
    else:
        sp = cut.rfind(" ")
        if sp > approx_chars // 2:
            cut = cut[:sp]
    out = cut.rstrip() + suffix
    while est(out) > max_tokens and len(cut) > 32:
        cut = cut[: max(32, int(len(cut) * 0.8))].rstrip()
        out = cut + suffix
    return out


def _turn_from_message(msg: dict, *, idx: int, cfg=None) -> ConversationTurn | None:
    if not isinstance(msg, dict) or _is_cancelled_or_partial(msg):
        return None
    role = str(msg.get("role") or "").strip().lower()
    if role not in ("user", "assistant", "summary"):
        return None
    raw = str(msg.get("content") if "content" in msg else msg.get("text") or "")
    cleaned = _maybe_redact(strip_private_reasoning(raw), cfg)
    if not cleaned:
        return None
    tid = normalize_turn_id(msg.get("turn_id")) or normalize_turn_id(msg.get("id"))
    if not tid:
        tid = f"idx:{idx}"
    return ConversationTurn(
        turn_id=tid,
        role=role,
        content=cleaned,
        branch_name=str(msg.get("branch_name") or ""),
        parent_turn_id=(normalize_turn_id(msg.get("parent_turn_id")) or None),
        mode=str(msg.get("mode") or ""),
        metadata=(dict(msg.get("metadata"))
                  if isinstance(msg.get("metadata"), dict) else {}),
    )


def _turn_from_node(node: Any, *, cfg=None) -> ConversationTurn | None:
    if node is None or _is_cancelled_or_partial(node):
        return None
    role = str(getattr(node, "role", "") or "").strip().lower()
    if role not in ("user", "assistant", "summary"):
        return None
    cleaned = _maybe_redact(
        strip_private_reasoning(str(getattr(node, "content", "") or "")), cfg)
    if not cleaned:
        return None
    tid = normalize_turn_id(getattr(node, "turn_id", ""))
    if not tid:
        return None
    meta = getattr(node, "metadata", None) or {}
    return ConversationTurn(
        turn_id=tid,
        role=role,
        content=cleaned,
        branch_name=str(getattr(node, "branch_name", "") or ""),
        parent_turn_id=(normalize_turn_id(
            getattr(node, "parent_turn_id", None)) or None),
        mode=str(meta.get("mode") or "") if isinstance(meta, dict) else "",
        metadata=dict(meta) if isinstance(meta, dict) else {},
    )


def _turns_from_store(store, session_id: str, *, branch_name: str = "",
                      before_turn_id: str = "", cfg=None
                      ) -> tuple[list[ConversationTurn], str, list[str]]:
    """Load active-branch lineage and compaction handoff briefs from SessionStore."""
    if store is None or not session_id:
        return [], branch_name, []
    try:
        sess = store.get_session(session_id)
    except Exception:
        return [], branch_name, []
    if sess is None:
        return [], branch_name, []
    active_branch = str(branch_name or getattr(sess, "active_branch", "") or "main")
    try:
        nodes = store.lineage(session_id, branch_name=active_branch)
    except Exception:
        nodes = []

    stop_aliases = _turn_id_aliases(before_turn_id)
    turns: list[ConversationTurn] = []
    for node in nodes:
        nid = normalize_turn_id(getattr(node, "turn_id", ""))
        if stop_aliases and (nid in stop_aliases):
            # Stop strictly BEFORE the current submission turn.
            break
        turn = _turn_from_node(node, cfg=cfg)
        if turn is not None:
            turns.append(turn)

    # Pull any archived compaction handoff briefs on this active branch only
    # (never sibling branches).
    briefs: list[str] = []
    try:
        archives = store.list_compaction_archives(
            session_id, branch_name=active_branch)
    except Exception:
        archives = []
    for arc in archives or ():
        hb = _maybe_redact(
            strip_private_reasoning(str(getattr(arc, "handoff_brief", "") or "")),
            cfg)
        if hb and hb not in briefs:
            briefs.append(hb)
    return turns, active_branch, briefs


def _extract_continuity_digest(turns: list[ConversationTurn],
                               compaction_briefs: list[str],
                               max_tokens: int,
                               est: Callable[[str], int]) -> str:
    """Build a compact continuity digest from compacted/older turns.

    Preserves user constraints, decisions, approved changes, and unresolved
    questions without calling a model.
    """
    if max_tokens <= 20:
        return ""
    lines: list[str] = []
    seen: set[str] = set()

    def _add(prefix: str, text: str) -> None:
        one = " ".join(text.split())
        if not one:
            return
        if len(one) > 220:
            one = one[:217].rstrip() + "..."
        key = one.lower()
        if key in seen:
            return
        seen.add(key)
        lines.append(f"- {prefix}: {one}")

    for brief in compaction_briefs[-2:]:
        _add("Compacted summary", brief)

    for turn in turns:
        if turn.role == "summary":
            _add("Summary", turn.content)
            continue
        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+|\n+", turn.content)
            if s.strip()
        ]
        if turn.role == "user":
            matched = False
            for s in sentences:
                if _CONSTRAINT_RE.search(s):
                    _add("User constraint/decision", s)
                    matched = True
                elif s.endswith("?"):
                    _add("Unresolved question", s)
                    matched = True
            if not matched and sentences:
                _add("Prior user request", sentences[0])
        elif turn.role == "assistant":
            for s in sentences:
                if _APPROVED_CHANGE_RE.search(s):
                    _add("Approved/completed change", s)
                elif _CONSTRAINT_RE.search(s):
                    _add("Prior decision", s)

    if not lines:
        return ""
    header = "Earlier active-branch continuity:"
    kept: list[str] = [header]
    for ln in lines:
        candidate = "\n".join(kept + [ln])
        if est(candidate) > max_tokens:
            break
        kept.append(ln)
    if len(kept) == 1:
        return _clip_to_tokens(header + "\n" + lines[0], max_tokens, est)
    return "\n".join(kept)


def build_context(
    *,
    prior_messages: Iterable[dict] | None = None,
    store=None,
    session_id: str = "",
    branch_name: str = "",
    exclude_turn_ids: Iterable[Any] | None = None,
    current_turn_id: Any = None,
    cfg=None,
    client=None,
    purpose: str = "prompt",
    token_budget: int | None = None,
) -> ConversationContext:
    """Build a single bounded, branch-aware conversation context.

    When `store` and `session_id` are supplied, active-branch lineage from
    `SessionStore` is the authoritative source (guaranteeing zero sibling
    branch bleed and carrying compaction archives across fork/resume).
    Otherwise `prior_messages` (e.g. GUI `STATE.messages_snapshot()`) is used.
    """
    est = _token_estimator(client)
    budget = (int(token_budget) if token_budget is not None
              else context_token_budget(cfg, purpose=purpose, client=client))
    budget = max(64, budget)

    excluded_aliases: set[str] = set()
    for raw_id in (exclude_turn_ids or ()):
        excluded_aliases.update(_turn_id_aliases(raw_id))
    if current_turn_id is not None:
        excluded_aliases.update(_turn_id_aliases(current_turn_id))

    active_branch = str(branch_name or "")
    compaction_briefs: list[str] = []
    raw_turns: list[ConversationTurn] = []

    if store is not None and session_id:
        raw_turns, active_branch, compaction_briefs = _turns_from_store(
            store, session_id, branch_name=active_branch,
            before_turn_id=normalize_turn_id(current_turn_id), cfg=cfg)

    if not raw_turns and prior_messages is not None:
        for i, m in enumerate(prior_messages):
            if active_branch and isinstance(m, dict):
                mb = str(m.get("branch_name") or "").strip()
                if mb and mb != active_branch:
                    continue
            t = _turn_from_message(m, idx=i, cfg=cfg)
            if t is not None:
                raw_turns.append(t)

    # Deduplicate strictly by turn_id (NEVER by content text) and exclude the
    # current submission turn_id.
    deduped: list[ConversationTurn] = []
    seen_ids: set[str] = set()
    excluded_ids: list[str] = []
    for t in raw_turns:
        aliases = _turn_id_aliases(t.turn_id)
        if excluded_aliases and (aliases & excluded_aliases):
            excluded_ids.append(t.turn_id)
            continue
        if t.turn_id in seen_ids:
            continue
        seen_ids.add(t.turn_id)
        deduped.append(t)

    if not deduped and not compaction_briefs:
        return ConversationContext(
            messages=[],
            prompt_block="",
            included_turn_ids=(),
            excluded_turn_ids=tuple(excluded_ids),
            token_estimate=0,
            token_budget=budget,
            compacted=False,
            branch_name=active_branch,
            session_id=str(session_id or ""),
        )

    # Separate summary turns from dialogue turns; summary turns always seed the
    # continuity digest when present.
    summary_turns = [t for t in deduped if t.role == "summary"]
    dialogue_turns = [t for t in deduped if t.role in ("user", "assistant")]

    # Pack the most recent dialogue turns within `budget`, reserving a slice
    # for the continuity digest if older turns or compaction archives exist.
    header_tokens = est(CONTEXT_HEADER) + 12 if purpose != "scratchpad" else 0
    avail = max(64, budget - header_tokens)

    has_external_compaction = bool(compaction_briefs or summary_turns)
    digest_reserve = min(int(avail * 0.35), 420) if has_external_compaction else 0
    recent_budget = max(64, avail - digest_reserve)

    kept_rev: list[ConversationTurn] = []
    used_recent = 0
    for turn in reversed(dialogue_turns):
        cost = est(turn.content) + 6
        if used_recent + cost <= recent_budget:
            kept_rev.append(turn)
            used_recent += cost
        elif not kept_rev:
            # Always keep at least the most recent prior turn (clipped).
            clipped = _clip_to_tokens(turn.content, max(48, recent_budget - 6), est)
            kept_rev.append(ConversationTurn(
                turn_id=turn.turn_id, role=turn.role, content=clipped,
                branch_name=turn.branch_name, parent_turn_id=turn.parent_turn_id,
                mode=turn.mode, metadata=turn.metadata))
            used_recent = est(clipped) + 6
            break
        else:
            break

    kept = list(reversed(kept_rev))
    dropped_count = len(dialogue_turns) - len(kept)
    dropped = dialogue_turns[:dropped_count]
    compacted = bool(dropped or has_external_compaction)

    digest = ""
    if compacted:
        digest_room = max(64, avail - used_recent)
        digest = _extract_continuity_digest(
            summary_turns + dropped, compaction_briefs, digest_room, est)

    # Build chat-style messages (for multi-turn APIs like Scratchpad Ask).
    messages: list[dict[str, str]] = []
    if digest:
        messages.append({
            "role": "assistant",
            "content": f"[Prior conversation summary — subordinate to current "
                       f"policy]\n{digest}",
        })
    for t in kept:
        messages.append({"role": t.role, "content": t.content})

    # Build prompt-framed block (for single-turn / gather / interleaved).
    prompt_lines: list[str] = [CONTEXT_HEADER]
    if digest:
        prompt_lines.append("")
        prompt_lines.append(digest)
    if kept:
        prompt_lines.append("")
        prompt_lines.append("Recent turns (oldest to newest):")
        for t in kept:
            label = "USER" if t.role == "user" else "ASSISTANT"
            prompt_lines.append(f"[{label}] {t.content}")
    prompt_block = "\n".join(prompt_lines).strip()
    if est(prompt_block) > budget:
        prompt_block = _clip_to_tokens(prompt_block, budget, est)

    included_ids = tuple(t.turn_id for t in summary_turns + kept)
    tok_est = (sum(est(m["content"]) + 4 for m in messages)
               if purpose == "scratchpad" else est(prompt_block))

    return ConversationContext(
        messages=messages,
        prompt_block=prompt_block,
        included_turn_ids=included_ids,
        excluded_turn_ids=tuple(excluded_ids),
        token_estimate=tok_est,
        token_budget=budget,
        compacted=compacted,
        branch_name=active_branch,
        session_id=str(session_id or ""),
        digest=digest,
    )


def build_scratchpad_messages(
    system_prompt: str,
    current_text: str,
    *,
    images: list[dict] | None = None,
    prior_messages: Iterable[dict] | None = None,
    store=None,
    session_id: str = "",
    branch_name: str = "",
    current_turn_id: Any = None,
    exclude_turn_ids: Iterable[Any] | None = None,
    cfg=None,
    client=None,
    token_budget: int | None = None,
) -> tuple[list[dict[str, Any]], ConversationContext]:
    """Assemble the exact transport messages for Scratchpad Ask.

    Builds a single bounded context from the active branch BEFORE the current
    submission (deduplicated strictly by turn ID), and appends the new
    multimodal user turn ONCE.
    """
    from . import imagegen as imagegen_mod

    ctx = build_context(
        prior_messages=prior_messages,
        store=store,
        session_id=session_id,
        branch_name=branch_name,
        exclude_turn_ids=exclude_turn_ids,
        current_turn_id=current_turn_id,
        cfg=cfg,
        client=client,
        purpose="scratchpad",
        token_budget=token_budget,
    )
    user_content = imagegen_mod.make_multimodal_content(current_text, images or [])
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
    ]
    for m in ctx.messages:
        messages.append({"role": m["role"], "content": m["content"]})
    messages.append({"role": "user", "content": user_content})
    return messages, ctx
