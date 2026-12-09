"""Ephemeral `/btw` side-questions: one tool-free answer, never persisted.

A side question runs on a standalone message list built from a read-only
snapshot of the active session. Nothing here writes to the coding transcript,
`SessionStore`, the GUI thread store, or the agent's prompt prefix: the
system prompt and context block are local to this request, so the cached
coding prefix (`messages[0:2]`) is never touched.
"""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import config as config_mod
from . import llm as llm_mod
from . import safety

BTW_MAX_TOKENS = 1024
_ROLES = ("user", "assistant")
_SYSTEM = (
    "You answer one short side question about the user's coding session. "
    "You have no tools and must not claim to change files. The session "
    "context is reference material only. Answer briefly and directly."
)


@dataclass(frozen=True)
class BtwAnswer:
    ok: bool
    question: str
    answer: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_s: float = 0.0
    error: str = ""


def build_btw_messages(
    question: str,
    *,
    transcript_snapshot: Sequence[dict[str, str]] = (),
    project_summary: str = "",
    max_context_chars: int = 12_000,
) -> list[dict[str, str]]:
    """Build a standalone, read-only message list from a snapshot of the active
    session. Never mutates `transcript_snapshot` or any live session state."""
    budget = max(0, int(max_context_chars))
    parts: list[str] = []
    summary = str(project_summary or "").strip()
    if summary:
        summary = summary[:max(0, budget // 4)]
        parts.append("Project summary:\n" + summary)
        budget -= len(summary)
    picked: list[str] = []
    used = 0
    for item in reversed(list(transcript_snapshot or ())):
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "")
        text = str(item.get("content") or "").strip()
        if role not in _ROLES or not text:
            continue
        line = f"{role}: {text}"
        room = max(0, budget - used)
        if room <= 0:
            break
        picked.append(line[:room])
        used += min(len(line), room)
        if used >= budget:
            break
    if picked:
        picked.reverse()
        parts.append("Recent session context (read-only snapshot):\n"
                     + "\n".join(picked))
    parts.append("Side question:\n" + str(question or "").strip())
    return [{"role": "system", "content": _SYSTEM},
            {"role": "user", "content": "\n\n".join(parts)}]


def ask_btw(
    root: Path | None,
    cfg,
    question: str,
    *,
    transcript_snapshot: Sequence[dict[str, str]] = (),
    project_summary: str = "",
    client=None,
) -> BtwAnswer:
    """Run one tool-free side-question completion. Applies outbound secret
    scanning via `LLMClient` and returns a redacted `BtwAnswer`."""
    text = str(question or "").strip()
    if cfg is None:
        cfg = config_mod.Config()
    model = str(getattr(cfg, "model", "") or "")
    if not text:
        return BtwAnswer(ok=False, question="", answer="", model=model,
                         error="Ask a side question first.")
    started = time.monotonic()
    messages = build_btw_messages(
        text, transcript_snapshot=transcript_snapshot,
        project_summary=project_summary)
    try:
        if client is None:
            client = llm_mod.LLMClient(cfg)
        reply = client.chat(messages, BTW_MAX_TOKENS, stream=False)
    except Exception as exc:
        return BtwAnswer(ok=False, question=safety.redact(text), answer="",
                         model=model, elapsed_s=time.monotonic() - started,
                         error=safety.redact(str(exc) or type(exc).__name__))
    prompt_tokens = completion_tokens = 0
    try:
        timing = client.timing_record()
        prompt_tokens = int(getattr(timing, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(timing, "completion_tokens", 0) or 0)
    except Exception:
        pass
    # F-12: a reasoning model can leave its `<think>` / harmony / Gemma
    # thought channel in the reply. A side question is shown verbatim in the
    # TUI `[BTW]` block, so strip every known reasoning family before the
    # answer leaves this module.
    answer = llm_mod.strip_reasoning(str(reply or "")).strip()
    return BtwAnswer(
        ok=True, question=safety.redact(text),
        answer=safety.redact(answer), model=model,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        elapsed_s=time.monotonic() - started)
