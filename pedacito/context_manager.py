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
        payload = json.dumps(
            list(messages[:2]), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, default=str,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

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
                   or getattr(self.cfg, "root", ""))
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
                summary_client: Any = None) -> CompactionResult:
        """Fold the older message band while preserving the stable prefix."""
        from . import fold as fold_mod

        strategy = str(mode or "auto").strip().lower()
        if strategy not in ("auto", "fold_middle", "idle_compact",
                            "consolidate", "none"):
            raise ValueError(f"unknown compaction mode {mode!r}")
        before_count = len(messages)
        before_tokens = self._tokens(messages)
        prefix_before = self.prefix_hash(messages)
        if keep_pairs is None:
            keep_pairs = (2 if strategy in ("idle_compact", "consolidate")
                          else fold_mod.tail_pairs_for(self.cfg))
        compacted = False
        if strategy != "none":
            compacted = fold_mod.fold_middle(
                messages, max(1, int(keep_pairs)), max(120, int(max_chars)),
                hypotheses=hypotheses,
            )
        if compacted and summary_client is not None and len(messages) > 3:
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
