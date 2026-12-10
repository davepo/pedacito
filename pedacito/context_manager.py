"""Unified conversation compaction and provider cache metadata.

The first two messages are the stable prompt prefix. Compaction only rewrites
the history after that prefix, and provider metadata is added to copied
messages so neither the caller's transcript nor message bodies are changed.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
from dataclasses import dataclass
from typing import Any


def prefix_hash(messages: list[dict]) -> str:
    """The one canonical SHA-256 of the immutable ``messages[0:2]`` prefix.

    Compact canonical JSON (sorted keys, no whitespace, UTF-8 verbatim) so
    compaction, folding and KV persistence all correlate on the same digest,
    including non-ASCII prompts. Every other ``prefix_hash`` in the codebase
    delegates here.
    """
    payload = json.dumps(
        list(messages or [])[:2], sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class CompactionResult:
    compacted: bool
    strategy: str
    messages_before: int
    messages_after: int
    tokens_before: int
    tokens_after: int
    tokens_reclaimed: int
    prefix_hash_before: str
    prefix_hash_after: str
    prefix_preserved: bool
    cache_breakpoints: tuple[int, ...]


class ContextManager:
    """Compact old conversational turns and track cache-use statistics."""

    def __init__(self, cfg: Any, *, provider_kind: str = "") -> None:
        self.cfg = cfg
        self.provider_kind = str(provider_kind or "").strip().lower()
        self._metrics_lock = threading.Lock()
        self._cache_input_tokens = 0
        self._cache_hit_tokens = 0
        self._cache_write_tokens = 0

    def prefix_hash(self, messages: list[dict]) -> str:
        """SHA-256 of canonical JSON for the immutable ``messages[0:2]``."""
        return prefix_hash(messages)

    @staticmethod
    def _tokens(messages: list[dict]) -> int:
        try:
            from . import llm as llm_mod
            estimate = getattr(llm_mod, "estimate_messages", None)
            if callable(estimate):
                return max(0, int(estimate(messages)))
        except (ImportError, TypeError, ValueError):
            pass
        chars = sum(len(str(m.get("content") or "")) for m in messages
                    if isinstance(m, dict))
        return int(math.ceil(chars / 3.6))

    def should_compact(self, messages: list[dict], *, window_tokens: int,
                       pressure_ratio: float = 0.78) -> bool:
        """Whether the estimated prompt has reached its configured pressure."""
        try:
            window = int(window_tokens)
            ratio = float(pressure_ratio)
        except (TypeError, ValueError):
            return False
        if window <= 0 or not 0.0 < ratio <= 1.0:
            return False
        if pressure_ratio == 0.78:
            ratio = float(getattr(self.cfg, "context_compaction_ratio", ratio))
        return self._tokens(messages) >= window * ratio

    def _economics(self):
        """This endpoint's hosted economics entry (never raises)."""
        try:
            from . import providers
            return providers.provider_for(
                str(getattr(self.cfg, "base_url", "") or ""),
                str(getattr(self.cfg, "model", "") or "")).economics
        except Exception:
            from .providers import ProviderEconomics
            return ProviderEconomics()

    def _is_hosted(self) -> bool:
        try:
            from .config import is_hosted
            return bool(is_hosted(self.cfg))
        except Exception:
            return False

    def context_cliff_warning(self, prompt_tokens: int = 0) -> str:
        """A non-empty warning at >= 85% of a provider's context price cliff."""
        if not self._is_hosted():
            return ""
        try:
            cliff = int(self._economics().context_cliff_tokens or 0)
        except (TypeError, ValueError):
            cliff = 0
        if cliff <= 0:
            return ""
        threshold = int(cliff * 0.85)
        if int(prompt_tokens or 0) < threshold:
            return ""
        return (f"prompt is {prompt_tokens:,} tokens, >= 85% of the "
                f"{cliff:,}-token provider context cliff")

    def maybe_context_cliff_compact(
            self, messages: list[dict], prompt_tokens: int = 0, *,
            anchors: dict | None = None,
            summary_client: Any = None) -> "CompactionResult | None":
        """Proactively EoCC-compact a hosted prompt before a price cliff.

        Returns the compaction result when it fired, else ``None``. The
        static ``messages[0:2]`` prefix stays byte-identical; the
        ``context_cliff_guard`` event is emitted for the GUI/autopsy stream.
        """
        if str(getattr(self.cfg, "cost_optimization", "auto")
               or "auto").strip().lower() == "off":
            return None
        tokens = int(prompt_tokens or 0) or self._tokens(messages)
        warning = self.context_cliff_warning(tokens)
        if not warning:
            return None
        result = self.compact(
            messages, mode="eocc", anchors=anchors,
            summary_client=summary_client)
        try:
            from . import events
            events.get(getattr(self.cfg, "_root", None), self.cfg).emit(
                "context_cliff_guard",
                provider_id=self._provider(),
                prompt_tokens=tokens,
                cliff_tokens=int(self._economics().context_cliff_tokens or 0),
                compacted=bool(result.compacted),
                tokens_reclaimed=int(result.tokens_reclaimed),
                prefix_preserved=bool(result.prefix_preserved),
                message=warning)
        except Exception:
            pass
        return result

    def _provider(self, provider: str = "") -> str:
        kind = str(provider or self.provider_kind
                   or getattr(self.cfg, "provider", "") or "").lower()
        if kind:
            return kind.replace("_", "-")
        base_url = str(getattr(self.cfg, "base_url", "") or "").lower()
        if "anthropic" in base_url or "claude" in base_url:
            return "anthropic"
        if "generativelanguage.googleapis.com" in base_url or "gemini" in base_url:
            return "gemini"
        if "openai" in base_url or "responses" in base_url:
            return "openai"
        return "local"

    def _project_hash(self) -> str:
        project = (getattr(self.cfg, "project_hash", "")
                   or getattr(self.cfg, "project_root", "")
                   or getattr(self.cfg, "root", "")
                   or getattr(self.cfg, "_root", ""))
        if not project:
            project = getattr(self.cfg, "base_url", "") or "pedacito"
        return hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:24]

    def apply_cache_breakpoints(self, messages: list[dict], *,
                                provider: str = "",
                                ttl: str = "5m") -> list[dict]:
        """Return copied messages tagged with cache hints for the provider.

        The private metadata is consumed by provider transports; content and
        the original message objects are left untouched.
        """
        copied = [dict(message) for message in messages]
        if not copied:
            return copied
        kind = self._provider(provider)
        prefix = self.prefix_hash(messages)
        if "anthropic" in kind or "claude" in kind:
            indexes: list[int] = []
            system = [i for i, m in enumerate(copied)
                      if m.get("role") == "system"]
            if system:
                indexes.append(system[-1])
            if len(copied) > 1 and copied[1].get("role") == "user":
                indexes.append(1)
            state_head = ""
            try:
                from . import fold as fold_mod
                state_head = fold_mod.STATE_HEAD
            except (ImportError, AttributeError):
                pass
            folded = [i for i, m in enumerate(copied)
                      if isinstance(m.get("content"), str)
                      and state_head and m["content"].startswith(state_head)]
            if folded:
                indexes.append(folded[-1])
            if len(copied) > 2:
                indexes.append(len(copied) - 2)
            cc = ({"type": "ephemeral", "ttl": "1h"} if ttl == "1h"
                  else {"type": "ephemeral"})
            for index in list(dict.fromkeys(indexes))[:4]:
                copied[index]["cache_control"] = dict(cc)
        elif "openai" in kind or "responses" in kind:
            key_material = f"{self._project_hash()}:{prefix}".encode("utf-8")
            key = hashlib.sha256(key_material).hexdigest()
            copied[0]["_pedacito_cache"] = {"prompt_cache_key": key}
        elif "gemini" in kind or "google" in kind:
            for index, message in enumerate(copied[:2]):
                message["_pedacito_cache"] = {
                    "prefix_segment": prefix,
                    "segment_index": index,
                }
        else:
            copied[0]["_pedacito_cache"] = {
                "cache_prompt": True,
                "prefix_hash": prefix,
            }
        return copied

    def compact(self, messages: list[dict], *, mode: str = "auto",
                keep_pairs: int | None = None, max_chars: int = 1400,
                hypotheses: list[tuple[str, str]] | None = None,
                summary_client: Any = None, anchors: dict | None = None,
                sac_state: dict | None = None) -> CompactionResult:
        """Fold the older band, write an EoCC handoff brief, or reset to a SAC
        semantic state -- always preserving the stable ``messages[0:2]``
        prefix."""
        from . import fold as fold_mod

        strategy = str(mode or "auto").strip().lower()
        if strategy not in ("auto", "fold_middle", "idle_compact",
                            "consolidate", "none", "eocc", "sac"):
            raise ValueError(f"unknown compaction mode {mode!r}")
        before_count = len(messages)
        before_tokens = self._tokens(messages)
        prefix_before = self.prefix_hash(messages)
        compacted = False
        if strategy == "eocc":
            compacted = self._compact_eocc(messages, anchors=anchors,
                                           summary_client=summary_client,
                                           max_chars=max_chars)
        elif strategy == "sac":
            compacted = self._compact_sac(messages, sac_state=sac_state)
        elif strategy != "none":
            if keep_pairs is None:
                keep_pairs = (2 if strategy in ("idle_compact", "consolidate")
                              else fold_mod.tail_pairs_for(self.cfg))
            compacted = fold_mod.fold_middle(
                messages, max(1, int(keep_pairs)), max(120, int(max_chars)),
                hypotheses=hypotheses,
            )
        if compacted and summary_client is not None and len(messages) > 3 \
                and strategy not in ("eocc", "sac"):
            # Optional model-written summary stays within the just-created
            # STATE slot and is best-effort; the deterministic digest survives
            # any client or response failure.
            state = messages[3].get("content", "")
            if isinstance(state, str) and state.startswith(fold_mod.STATE_HEAD):
                try:
                    response = summary_client.chat(
                        [{"role": "system", "content":
                          "Summarize this coding lookup history in at most "
                          "8 concise lines. Preserve exact file paths and "
                          "line numbers; omit preamble."},
                         {"role": "user", "content": state}],
                        max_tokens=max(128, int(getattr(
                            self.cfg, "max_tokens_summary", 220) or 220)),
                    )
                    text = str(response or "").strip()
                    if text:
                        messages[3] = {
                            "role": "user",
                            "content": fold_mod.STATE_HEAD + "\n" + text[:max_chars],
                        }
                except Exception:
                    pass
        prefix_after = self.prefix_hash(messages)
        after_tokens = self._tokens(messages)
        provider_messages = self.apply_cache_breakpoints(
            messages, provider=self.provider_kind,
            ttl=str(getattr(self.cfg, "prompt_cache_ttl", "5m") or "5m"),
        )
        breakpoints = tuple(
            i for i, message in enumerate(provider_messages)
            if "cache_control" in message
        )
        return CompactionResult(
            compacted=compacted,
            strategy=(("fold_middle" if strategy == "auto" else strategy)
                      if compacted else "none"),
            messages_before=before_count,
            messages_after=len(messages),
            tokens_before=before_tokens,
            tokens_after=after_tokens,
            tokens_reclaimed=max(0, before_tokens - after_tokens),
            prefix_hash_before=prefix_before,
            prefix_hash_after=prefix_after,
            prefix_preserved=prefix_before == prefix_after,
            cache_breakpoints=breakpoints,
        )

    def _compact_eocc(self, messages: list[dict], *, anchors: dict | None,
                      summary_client: Any, max_chars: int) -> bool:
        """Replace ``messages[2:]`` with a hybrid-deterministic handoff brief.

        The static ``messages[0:2]`` prefix is never touched; the brief carries
        harness-injected anchors plus an optional bounded model continuation
        block, never security state.
        """
        from . import fold as fold_mod
        # Safety floor: never wipe a single just-read step 1 observation. We
        # need at least 2 assistant/user pairs after messages[0:2] before a
        # handoff brief can possibly be worth writing.
        if len(messages) <= 4 or messages[0].get("role") != "system":
            return False
        anchors = anchors if isinstance(anchors, dict) else {}
        continuation = anchors.get("continuation")
        if continuation is None and summary_client is not None:
            continuation = _model_continuation(self.cfg, summary_client)
        budget = max(600, int(max_chars or 2400))
        has_anchors = any((
            anchors.get("user_goal"), anchors.get("plan_progress"),
            anchors.get("micro_facts"), anchors.get("modified_files"),
            anchors.get("diff_stat"), anchors.get("recent_failures"),
        ))
        if not has_anchors and continuation is None:
            # No harness anchors and no summary client: never collapse the
            # caller's history to "(no prior context)". Keep a deterministic
            # bounded excerpt of the recent turns instead.
            brief = self._recent_excerpt(messages, max_chars=budget)
        else:
            brief = build_eocc_handoff_brief(
                self.cfg,
                user_goal=anchors.get("user_goal", ""),
                plan_progress=anchors.get("plan_progress", ""),
                micro_facts=anchors.get("micro_facts"),
                modified_files=anchors.get("modified_files", ()),
                diff_stat=anchors.get("diff_stat", ""),
                recent_failures=anchors.get("recent_failures", ()),
                continuation=continuation,
                max_chars=budget,
            )
        candidate = list(messages[:2]) + [
            {"role": "assistant", "content": fold_mod._FOLDED_ACTION},
            {"role": "user",
             "content": fold_mod.EOCC_HANDOFF_HEAD + "\n" + brief},
        ]
        # Only commit the rewrite when it actually shrinks the prompt: a
        # compaction that nets zero or negative savings must leave the
        # conversation byte-identical (the caller then reports
        # compacted=False, strategy="none").
        if self._tokens(candidate) >= self._tokens(messages):
            return False
        messages[2:] = candidate[2:]
        return True

    def _recent_excerpt(self, messages: list[dict], *, max_chars: int) -> str:
        """Deterministic bounded excerpt of the recent history (zero LLM calls).

        Used when EoCC compaction fires without harness anchors or a summary
        client. Keeps the most recent turns verbatim, newest first in the
        budget, so the conversation never collapses to "(no prior context)".
        The budget is capped at half the current tail so the rewrite still
        nets a real shrink and passes the commit gate.
        """
        tail = messages[2:]
        tail_chars = sum(len(str(m.get("content") or "")) for m in tail)
        budget = max(200, min(int(max_chars), tail_chars // 2))
        pieces: list[str] = []
        used = 0
        for m in reversed(tail):
            content = str(m.get("content") or "").strip()
            if not content:
                continue
            room = budget - used
            if room <= 0:
                break
            if len(content) > room:
                content = content[-room:]      # keep the most recent text
            role = str(m.get("role") or "user")
            pieces.append(f"[{role}] {content}")
            used += len(content)
        if not pieces:
            return "(no prior context)"
        return "\n".join(reversed(pieces))

    def _compact_sac(self, messages: list[dict], *, sac_state: dict | None) -> bool:
        """Reset ``messages[2:]`` to a single SAC semantic-state message.

        The static ``messages[0:2]`` prefix is never touched.
        """
        from . import fold as fold_mod
        if len(messages) < 3 or messages[0].get("role") != "system":
            return False
        compactor = SingleActionCompactor(state=sac_state)
        messages[2:] = [
            {"role": "assistant", "content": fold_mod._FOLDED_ACTION},
            compactor.semantic_state_message(),
        ]
        return True

    def record_cache_metrics(self, usage: dict[str, Any]) -> dict[str, float]:
        """Accumulate cache usage and return the current hit-ratio snapshot."""
        usage = usage if isinstance(usage, dict) else {}
        prompt = _usage_int(usage, "input_tokens", "prompt_tokens",
                            "total_input_tokens")
        hit = _usage_int(
            usage, "cache_read_input_tokens", "cached_tokens",
            "prompt_cache_hit_tokens", "cache_read_tokens",
        )
        if not hit:
            hit = _usage_int(
                usage.get("prompt_tokens_details") or {},
                "cached_tokens", "cache_read_input_tokens",
            )
        if not hit:
            hit = _usage_int(
                usage.get("input_tokens_details") or {},
                "cached_tokens", "cache_read_input_tokens",
            )
        written = _usage_int(
            usage, "cache_creation_input_tokens", "cache_write_tokens",
            "cache_creation_tokens",
        )
        if not written:
            written = _usage_int(
                usage.get("input_tokens_details") or {},
                "cache_creation_input_tokens", "cache_write_tokens",
            )
        if not prompt:
            prompt = hit + written
        with self._metrics_lock:
            self._cache_input_tokens += max(prompt, hit + written)
            self._cache_hit_tokens += hit
            self._cache_write_tokens += written
            total = self._cache_input_tokens
            hits = self._cache_hit_tokens
            writes = self._cache_write_tokens
        return {
            "cache_hit_ratio": float(hits / total) if total else 0.0,
            "cache_hit_tokens": float(hits),
            "cache_input_tokens": float(total),
            "cache_write_tokens": float(writes),
        }


def _usage_int(usage: dict[str, Any], *keys: str) -> int:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, dict):
            nested = _usage_int(value, "cached_tokens", "cache_read_input_tokens")
            if nested:
                return nested
        try:
            number = int(value or 0)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return 0


def eocc_thresholds(cfg) -> tuple[int, int]:
    """``(ceiling, trigger)`` for End-of-Conversation Compaction from the
    model's open-ended band (``tiers.resolve_model_band``)."""
    from . import tiers
    band = tiers.resolve_model_band(cfg)
    return band.eocc_ceiling_tokens, band.eocc_trigger_tokens


def _bounded_continuation(continuation: dict | None) -> str:
    """Render a model continuation block bounded to ~320 tokens."""
    if not isinstance(continuation, dict):
        return ""
    out: list[str] = []
    for key in ("current_hypothesis", "discarded_paths", "immediate_next_step"):
        value = continuation.get(key)
        if value:
            out.append(f"{key}: {str(value).strip()}")
    if not out:
        return ""
    return "\n".join(out)[:1280]


def _model_continuation(cfg, summary_client) -> dict:
    """Best-effort bounded continuation block; {} on any failure so the
    deterministic anchors survive offline / no-client paths."""
    if summary_client is None:
        return {}
    try:
        response = summary_client.chat(
            [{"role": "system", "content":
              "You compress a coding task's state. Reply with JSON only, keys "
              "current_hypothesis, discarded_paths (array), "
              "immediate_next_step. No preamble."},
             {"role": "user", "content": str(getattr(cfg, "_task_text", "") or "")}],
            max_tokens=int(getattr(cfg, "max_tokens_summary", 220) or 220))
        text = str(response or "").strip()
        data = json.loads(text) if text else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def build_eocc_handoff_brief(
    cfg,
    *,
    user_goal: str = "",
    plan_progress: str = "",
    micro_facts: dict | None = None,
    modified_files: list[str] | tuple[str, ...] = (),
    diff_stat: str = "",
    recent_failures: list[str] | tuple[str, ...] = (),
    continuation: dict | None = None,
    max_chars: int = 2400,
) -> str:
    """Deterministic End-of-Conversation handoff brief.

    Harness-injected anchors (verbatim user goal, PLAN.md progress,
    micro-facts, modified files + diff stat, recent failures) plus an optional
    bounded model continuation block. Zero LLM calls here; ``continuation`` is
    already computed by the caller. Security state is never included.
    """
    lines: list[str] = []
    if user_goal:
        lines.append("GOAL (verbatim):")
        lines.append(str(user_goal).strip())
    if plan_progress:
        lines.append("\nPLAN PROGRESS:")
        lines.append(str(plan_progress).strip())
    facts = micro_facts if isinstance(micro_facts, dict) else {}
    if facts:
        lines.append("\nMICRO FACTS:")
        for key in sorted(facts):
            lines.append(f"- {key}: {facts[key]}")
    files = list(modified_files or ())
    if files or diff_stat:
        lines.append("\nMODIFIED FILES:")
        if diff_stat:
            lines.append(str(diff_stat).strip())
        for name in files:
            lines.append(f"- {name}")
    failures = list(recent_failures or ())
    if failures:
        lines.append("\nRECENT FAILURES:")
        for failure in failures:
            lines.append(f"- {failure}")
    cont = _bounded_continuation(continuation)
    if cont:
        lines.append("\nCONTINUATION (model-written):")
        lines.append(cont)
    body = "\n".join(lines).strip()
    if not body:
        body = "(no prior context)"
    if len(body) > max(600, int(max_chars)):
        body = body[:max(600, int(max_chars))].rstrip() + "…"
    return body


class SingleActionCompactor:
    """Maintains compact JSON semantic state across tool steps (opt-in SAC).

    The state (``goal``, ``known_facts``, ``open_questions``,
    ``last_action_outcome``, ``next_step``) is updated after each tool step and
    re-emitted as one bounded ``SAC_STATE_HEAD`` message. :meth:`reset_messages`
    keeps ``messages[0:2]`` byte-identical.
    """

    _FIELDS = ("goal", "known_facts", "open_questions", "last_action_outcome",
               "next_step")

    def __init__(self, *, goal: str = "", state: dict | None = None) -> None:
        self._state: dict[str, Any] = {
            "goal": str(goal or ""),
            "known_facts": [],
            "open_questions": [],
            "last_action_outcome": "",
            "next_step": "",
        }
        if isinstance(state, dict):
            for key in self._FIELDS:
                if key in state:
                    self._state[key] = state[key]

    def update(self, *, goal: str | None = None,
               known_facts: list[str] | tuple[str, ...] | None = None,
               open_questions: list[str] | tuple[str, ...] | None = None,
               last_action_outcome: str = "",
               next_step: str = "") -> None:
        if goal is not None:
            self._state["goal"] = str(goal)
        if known_facts is not None:
            self._state["known_facts"] = list(known_facts)
        if open_questions is not None:
            self._state["open_questions"] = list(open_questions)
        if last_action_outcome:
            self._state["last_action_outcome"] = str(last_action_outcome)
        if next_step:
            self._state["next_step"] = str(next_step)

    def state(self) -> dict:
        return {key: (list(self._state[key]) if isinstance(
            self._state[key], list) else self._state[key])
                for key in self._FIELDS}

    def semantic_state_message(self) -> dict:
        from . import fold as fold_mod
        return {
            "role": "user",
            "content": fold_mod.SAC_STATE_HEAD + "\n"
                       + json.dumps(self._state, ensure_ascii=False),
        }

    def reset_messages(self, messages: list[dict]) -> None:
        """Reset ``messages`` to the static prefix + one semantic state msg."""
        from . import fold as fold_mod
        messages[2:] = [
            {"role": "assistant", "content": fold_mod._FOLDED_ACTION},
            self.semantic_state_message(),
        ]
