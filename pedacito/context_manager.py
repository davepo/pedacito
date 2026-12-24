"""Unified conversation compaction and provider cache metadata.

The first two messages are the stable prompt prefix. Compaction only rewrites
the history after that prefix, and provider metadata is added to copied
messages so neither the caller's transcript nor message bodies are changed.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


def serialized_prefix_bytes(
    messages: list[dict] | tuple[dict, ...] | None,
    tools: Any = None,
) -> bytes:
    """Canonical serialized UTF-8 bytes of the immutable prompt prefix.

    Covers ``messages[0:2]`` (and ``tools`` when provided). When ``tools`` is
    ``None``, returns the exact canonical JSON byte sequence hashed by
    :func:`prefix_hash` so existing KV-cache and compaction callers stay
    byte-identical. Volatile IDs, workspace revisions, timestamps, and
    diagnostics must never be interpolated into ``messages[0:2]`` or tool
    schemas mid-run.
    """
    prefix_msgs = list(messages or ())[:2]
    payload: Any = (
        prefix_msgs
        if tools is None
        else {
            "messages": prefix_msgs,
            "tools": list(tools) if isinstance(tools, (list, tuple)) else tools,
        }
    )
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def prefix_sha256(
    messages: list[dict] | tuple[dict, ...] | None,
    tools: Any = None,
) -> str:
    """SHA-256 hex digest of :func:`serialized_prefix_bytes`."""
    return hashlib.sha256(serialized_prefix_bytes(messages, tools=tools)).hexdigest()


def prefix_hash(messages: list[dict]) -> str:
    """The one canonical SHA-256 of the immutable ``messages[0:2]`` prefix.

    Compact canonical JSON (sorted keys, no whitespace, UTF-8 verbatim) so
    compaction, folding and KV persistence all correlate on the same digest,
    including non-ASCII prompts. Every other ``prefix_hash`` in the codebase
    delegates here.
    """
    return prefix_sha256(messages, tools=None)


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


def _coerce_root_task(value: Any) -> Any:
    """Normalize a RootTaskRecord/mapping without importing session_store at
    module load time."""
    if value is None:
        return None
    from .session_store import RootTaskRecord
    if isinstance(value, RootTaskRecord):
        return value
    return RootTaskRecord.from_dict(value)


def _root_task_has_content(value: Any) -> bool:
    if value is None:
        return False
    rec = _coerce_root_task(value)
    return bool(
        rec.root_task_id or rec.objective or rec.objectives or rec.decisions
        or rec.constraints or rec.remaining_work or rec.failing_checks
        or rec.ownership or rec.pending_approvals or rec.receipts
        or rec.spend not in ({}, None, 0, 0.0)
    )


def format_root_task_block(value: Any, *, max_chars: int = 0) -> str:
    """Render a bounded, deterministic durable root-task block preserving
    decisions, objectives, constraints, remaining work, failing checks,
    ownership, pending approvals, receipts and spend."""
    rec = _coerce_root_task(value)
    if rec is None or not _root_task_has_content(rec):
        return ""
    lines = ["ROOT TASK (durable root-task continuity):"]
    if rec.root_task_id:
        lines.append(f"- root_task_id: {rec.root_task_id}")
    if rec.objective:
        lines.append(f"- objective: {rec.objective}")
    fields = (
        ("objectives", rec.objectives),
        ("decisions", rec.decisions),
        ("constraints", rec.constraints),
        ("remaining_work", rec.remaining_work),
        ("failing_checks", rec.failing_checks),
        ("ownership", rec.ownership),
        ("pending_approvals", rec.pending_approvals),
        ("receipts", rec.receipts),
        ("spend", rec.spend),
        ("attempt_id", rec.attempt_id),
        ("workspace_revision", rec.workspace_revision),
        ("worktree_path", rec.worktree_path),
        ("worktree_branch", rec.worktree_branch),
        ("met_objectives", rec.met_objectives),
    )
    for name, val in fields:
        if val in (None, "", [], {}):
            continue
        rendered = json.dumps(val, sort_keys=True, ensure_ascii=False, default=str)
        lines.append(f"- {name}: {rendered}")
    body = "\n".join(lines)
    if max_chars and len(body) > int(max_chars):
        body = body[:max(120, int(max_chars))].rstrip() + "\u2026"
    return body


class ContextManager:
    """Compact old conversational turns and track cache-use statistics."""

    def __init__(self, cfg: Any, *, provider_kind: str = "") -> None:
        self.cfg = cfg
        self.provider_kind = str(provider_kind or "").strip().lower()
        self._metrics_lock = threading.Lock()
        self._cache_input_tokens = 0
        self._cache_hit_tokens = 0
        self._cache_write_tokens = 0
        self._diagnostic_store = DiagnosticRefStore()
        self._last_allocation: ContextAllocation | None = None
        self._last_occupancy: dict[str, Any] | None = None
        self._compactions = 0
        self.requirements: list[str] = []
        self.root_task: Any = None

    # -- durable root-task state -------------------------------------------
    def set_root_task(self, root_task: Any) -> Any:
        """Bind the durable root-task record carried across compaction."""
        self.root_task = _coerce_root_task(root_task)
        return self.root_task

    def get_root_task(self) -> Any:
        return self.root_task

    def restore_root_task(self, root_task: Any) -> Any:
        return self.set_root_task(root_task)

    def set_requirements(self, requirements: Any) -> list[str]:
        """Record requirements that must survive every compaction.

        Additive and opt-in: no requirements means compaction output is
        byte-for-byte unchanged, and the stable ``messages[0:2]`` prefix is
        never touched.
        """
        out: list[str] = []

        def _add(value: Any) -> None:
            if value is None:
                return
            if isinstance(value, dict):
                text = json.dumps(value, sort_keys=True, ensure_ascii=False,
                                  default=str)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    _add(item)
                return
            else:
                text = str(value).strip()
            if text and text not in out:
                out.append(text)

        if isinstance(requirements, (list, tuple, set)):
            for item in requirements:
                _add(item)
        else:
            _add(requirements)
        self.requirements = out
        return list(self.requirements)

    def get_requirements(self) -> list[str]:
        return list(self.requirements)

    def _ensure_requirements_block(self, messages: list[dict]) -> None:
        if not self.requirements:
            return
        from . import fold as _fold_mod
        state_head = _fold_mod.STATE_HEAD
        eocc_head = _fold_mod.EOCC_HANDOFF_HEAD
        sac_head = getattr(_fold_mod, "SAC_STATE_HEAD",
                           "STATE:\nSingle-action")
        head = "REQUIREMENTS (preserved across compaction):"
        block = head + "\n" + "\n".join(f"- {r}" for r in self.requirements)
        tail = list(messages or ())[2:]
        # Already present anywhere after the immutable prefix: never duplicate.
        for msg in tail:
            if isinstance(msg, dict) and isinstance(msg.get("content"), str) \
                    and head in msg["content"]:
                return
        # Fold/EoCC state messages accept the block as trailing text.  The SAC
        # state payload is JSON, so never append non-JSON text to it.
        for msg in tail:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if not isinstance(content, str) or content.startswith(sac_head):
                continue
            if content.startswith(state_head) or content.startswith(eocc_head):
                msg["content"] = content.rstrip() + "\n\n" + block
                return
        last = messages[-1] if messages else None
        last_content = last.get("content") if isinstance(last, dict) else None
        if (len(messages) > 2 and isinstance(last, dict)
                and last.get("role") == "user"
                and isinstance(last_content, str)
                and not last_content.startswith(sac_head)):
            last["content"] = last_content.rstrip() + "\n\n" + block
        else:
            messages.append({"role": "user", "content": block})

    def adaptive_enabled(self) -> bool:
        """Whether the opt-in adaptive local context hook is enabled."""
        return bool(getattr(self.cfg, "adaptive_context", False))

    def cache_metrics_snapshot(self) -> dict[str, Any]:
        """Current cache-reuse counters (no mutation)."""
        with self._metrics_lock:
            total = self._cache_input_tokens
            hits = self._cache_hit_tokens
            writes = self._cache_write_tokens
        return {
            "cache_hit_ratio": float(hits / total) if total else 0.0,
            "cache_hit_tokens": float(hits),
            "cache_input_tokens": float(total),
            "cache_write_tokens": float(writes),
        }

    def occupancy(
        self,
        messages: list[dict] | None = None,
        *,
        task: str = "",
        tools: Any = None,
        evidence: list[dict] | None = None,
        pins: list[dict] | None = None,
        seen: Any = None,
        measured_tokens: dict | None = None,
        current_content_shas: dict | None = None,
        current_workspace_revision: Any = None,
        generation_reserve: int | None = None,
        tool_result_reserve: int | None = None,
        compactions: int | None = None,
        cache_reuse: dict | None = None,
        token_estimator: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Structured adaptive occupancy diagnostics for this conversation."""
        from . import adaptive_context
        provided_window = kwargs.pop("context_window", None)
        window = int(getattr(self.cfg, "context_tokens", 0) or 0)
        if provided_window is not None:
            window = int(provided_window)
        diag = adaptive_context.assemble_adaptive_context(
            messages,
            context_window=window or None,
            cfg=self.cfg,
            task=task,
            tools=tools,
            evidence=evidence,
            pins=pins,
            seen=seen,
            current_content_shas=current_content_shas,
            current_workspace_revision=current_workspace_revision,
            generation_reserve=generation_reserve,
            tool_result_reserve=tool_result_reserve,
            measured_tokens=measured_tokens,
            compactions=(self._compactions if compactions is None
                         else compactions),
            cache_reuse=(cache_reuse if cache_reuse is not None
                         else self.cache_metrics_snapshot()),
            requirements=self.requirements,
            token_estimator=token_estimator,
            **kwargs,
        )
        self._last_occupancy = diag
        return diag

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "root_task": (
                self.root_task.to_dict() if self.root_task is not None else {}
            ),
            "diagnostics": self._diagnostic_store.to_dict(),
            "requirements": list(self.requirements),
            "compactions": int(self._compactions),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None,
                  cfg: Any = None, *, provider_kind: str = "") -> "ContextManager":
        data = data if isinstance(data, dict) else {}
        manager = cls(cfg, provider_kind=provider_kind)
        root = data.get("root_task")
        if isinstance(root, dict) and root:
            manager.root_task = _coerce_root_task(root)
        diag = data.get("diagnostics")
        if isinstance(diag, dict):
            manager._diagnostic_store = DiagnosticRefStore.from_dict(diag)
        reqs = data.get("requirements")
        if isinstance(reqs, (list, tuple)):
            manager.set_requirements(reqs)
        try:
            manager._compactions = max(0, int(data.get("compactions") or 0))
        except (TypeError, ValueError):
            manager._compactions = 0
        return manager

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str, cfg: Any = None, *,
                  provider_kind: str = "") -> "ContextManager":
        data = json.loads(raw) if raw else {}
        return cls.from_dict(data if isinstance(data, dict) else {}, cfg,
                             provider_kind=provider_kind)

    def prefix_hash(self, messages: list[dict]) -> str:
        """SHA-256 of canonical JSON for the immutable ``messages[0:2]``."""
        return prefix_hash(messages)

    def serialized_prefix_bytes(
        self,
        messages: list[dict] | tuple[dict, ...] | None,
        tools: Any = None,
    ) -> bytes:
        """Canonical UTF-8 bytes for ``messages[0:2]`` (+ optional ``tools``)."""
        return serialized_prefix_bytes(messages, tools=tools)

    def prefix_sha256(
        self,
        messages: list[dict] | tuple[dict, ...] | None,
        tools: Any = None,
    ) -> str:
        """SHA-256 hex digest of :meth:`serialized_prefix_bytes`."""
        return prefix_sha256(messages, tools=tools)

    def budget_v2_enabled(self) -> bool:
        """Whether ``cfg.context_budget_v2`` is enabled (default False)."""
        return bool(getattr(self.cfg, "context_budget_v2", False))

    def record_diagnostic(
        self,
        text: str,
        *,
        path: str = "",
        line_start: int = 0,
        line_end: int = 0,
        content_sha: str = "",
        workspace_revision: Any = None,
    ) -> dict[str, Any]:
        """Compress and record a diagnostic reference into the v2 store."""
        if not self.budget_v2_enabled():
            return {}
        return self._diagnostic_store.add(
            text,
            path=path,
            line_start=line_start,
            line_end=line_end,
            content_sha=content_sha,
            workspace_revision=workspace_revision,
        )

    def invalidate_diagnostics(
        self,
        *,
        path: str = "",
        content_sha: str | None = None,
        workspace_revision: Any = None,
        reason: str = "",
    ) -> int:
        """Invalidate matching diagnostic refs in the v2 store."""
        if not self.budget_v2_enabled():
            return 0
        return self._diagnostic_store.invalidate(
            path=path,
            content_sha=content_sha,
            workspace_revision=workspace_revision,
            reason=reason,
        )

    def rehydrate_diagnostics(
        self,
        *,
        root: str | Path | None = None,
        content_shas: dict[str, str] | None = None,
        current_workspace_revision: Any = None,
        resolver: Callable[[dict[str, Any]], str] | None = None,
    ) -> list[dict[str, Any]]:
        """Rehydrate non-stale diagnostic refs from disk or resolver."""
        if not self.budget_v2_enabled():
            return []
        return rehydrate_diagnostic_refs(
            self._diagnostic_store,
            root=root,
            content_shas=content_shas,
            current_workspace_revision=current_workspace_revision,
            resolver=resolver,
        )

    def allocate_budget(
        self,
        messages: list[dict],
        *,
        tools: Any = None,
        pins: list[dict] | None = None,
        candidates: list[dict] | None = None,
    ) -> ContextAllocation | None:
        """Allocate bucketed v2 context budget when ``context_budget_v2`` is on."""
        if not self.budget_v2_enabled():
            return None
        window = max(2048, int(getattr(self.cfg, "context_tokens", 0) or 8192))
        stable_tok = self._tokens(list(messages or ())[:1])
        task_tok = self._tokens(list(messages or ())[1:2])
        tool_tok = 0
        if tools is not None:
            try:
                tool_tok = max(0, int(math.ceil(
                    len(json.dumps(tools, sort_keys=True, default=str)) / 3.6
                )))
            except Exception:
                tool_tok = 0
        gen_reserve = max(
            256,
            int(getattr(self.cfg, "max_tokens_answer", 0)
                or getattr(self.cfg, "reserve_tokens", 0)
                or 1024),
        )
        if candidates is None:
            derived: list[dict[str, Any]] = []
            for idx, msg in enumerate(list(messages or ())[2:]):
                if not isinstance(msg, dict):
                    continue
                content = str(msg.get("content") or "")
                is_check = bool(re.search(
                    r"\b(?:FAILED|ERROR|Traceback|AssertionError|diagnostic|lint|syntax)\b",
                    content,
                ))
                derived.append({
                    "source": f"turn:{idx + 2}:{msg.get('role') or 'user'}",
                    "bucket": "checks" if is_check else "source",
                    "tokens": max(1, self._tokens([msg])),
                    "priority": idx,
                    "reason": "recent check output" if is_check else "conversation history",
                })
            candidates = derived
        alloc = allocate_context_budget(
            window,
            stable_prefix_tokens=stable_tok,
            tool_tokens=tool_tok,
            task_tokens=task_tok,
            generation_reserve=gen_reserve,
            pins=pins,
            candidates=candidates,
        )
        self._last_allocation = alloc
        return alloc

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
            summary_client: Any = None,
            root_task: Any = None) -> "CompactionResult | None":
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
            summary_client=summary_client, root_task=root_task)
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
                sac_state: dict | None = None,
                root_task: Any = None) -> CompactionResult:
        """Fold the older band, write an EoCC handoff brief, or reset to a SAC
        semantic state -- always preserving the stable ``messages[0:2]``
        prefix."""
        from . import fold as fold_mod

        strategy = str(mode or "auto").strip().lower()
        if strategy not in ("auto", "fold_middle", "idle_compact",
                            "consolidate", "none", "eocc", "sac"):
            raise ValueError(f"unknown compaction mode {mode!r}")
        anchors = dict(anchors) if isinstance(anchors, dict) else {}
        if root_task is not None:
            self.set_root_task(root_task)
        if "root_task" in anchors and anchors.get("root_task") is not None:
            self.set_root_task(anchors.get("root_task"))
        effective_root = self.root_task
        if effective_root is not None:
            anchors["root_task"] = effective_root
        before_count = len(messages)
        before_tokens = self._tokens(messages)
        prefix_before = self.prefix_hash(messages)
        v2_active = self.budget_v2_enabled()
        v2_alloc: ContextAllocation | None = None
        if v2_active:
            v2_alloc = self.allocate_budget(messages)
            if strategy != "none":
                self._sync_v2_diagnostics(messages, anchors=anchors)
        compacted = False
        effective_max_chars = max_chars
        if v2_active and v2_alloc is not None and v2_alloc.feasible:
            dyn_budget = v2_alloc.source + v2_alloc.checks
            if dyn_budget > 0 and max_chars == 1400:
                effective_max_chars = max(600, min(max_chars, int(dyn_budget * 3.6)))
        if strategy == "eocc":
            compacted = self._compact_eocc(messages, anchors=anchors,
                                           summary_client=summary_client,
                                           max_chars=effective_max_chars,
                                           root_task=effective_root)
        elif strategy == "sac":
            compacted = self._compact_sac(
                messages, sac_state=sac_state, root_task=effective_root)
        elif strategy != "none":
            if keep_pairs is None:
                keep_pairs = (2 if strategy in ("idle_compact", "consolidate")
                              else fold_mod.tail_pairs_for(self.cfg))
            compacted = fold_mod.fold_middle(
                messages, max(1, int(keep_pairs)), max(120, int(effective_max_chars)),
                hypotheses=hypotheses,
            )
            if compacted and _root_task_has_content(effective_root):
                block = format_root_task_block(
                    effective_root,
                    max_chars=max(240, min(int(effective_max_chars), 1600)),
                )
                if block:
                    for msg in messages[2:]:
                        if (isinstance(msg.get("content"), str)
                                and msg["content"].startswith(fold_mod.STATE_HEAD)):
                            msg["content"] = msg["content"].rstrip() + "\n\n" + block
                            break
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
        if compacted and self.requirements:
            self._ensure_requirements_block(messages)
        if compacted:
            self._compactions += 1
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
        if v2_active and v2_alloc is not None:
            root_dir = getattr(self.cfg, "_root", None)
            if root_dir and getattr(self.cfg, "log_events", True):
                try:
                    from . import events
                    events.get(root_dir, self.cfg).emit(
                        "context_inspector",
                        context_inspector=build_context_inspector(v2_alloc, redact=True),
                    )
                except Exception:
                    pass
        result = CompactionResult(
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
        if self.adaptive_enabled():
            try:
                diag = self.occupancy(messages)
                diag["compactions"] = int(self._compactions)
                self._last_occupancy = diag
            except Exception:
                pass
        return result

    def _sync_v2_diagnostics(
        self,
        messages: list[dict],
        *,
        anchors: dict | None = None,
    ) -> list[dict[str, Any]]:
        """Compress history diagnostics, invalidate stale refs, and rehydrate valid ones."""
        anchors = anchors if isinstance(anchors, dict) else {}
        ws_rev = anchors.get("workspace_revision")
        content_shas = anchors.get("content_shas")
        if not isinstance(content_shas, dict):
            content_shas = None
        root_dir = anchors.get("root") or getattr(self.cfg, "_root", None) or None

        existing_shas = {
            r.get("diagnostic_sha") for r in self._diagnostic_store.refs
        }
        for msg in list(messages or ())[2:]:
            if not isinstance(msg, dict):
                continue
            content = str(msg.get("content") or "")
            if not content or not re.search(
                r"\b(?:FAILED|ERROR|Traceback|AssertionError|diagnostic)\b", content
            ):
                continue
            ref = compress_diagnostic_ref(content, workspace_revision=ws_rev)
            if ref["diagnostic_sha"] not in existing_shas:
                self._diagnostic_store.add(content, workspace_revision=ws_rev)
                existing_shas.add(ref["diagnostic_sha"])

        for failure in anchors.get("recent_failures") or ():
            if isinstance(failure, dict):
                if failure.get("valid") is False:
                    invalidate_diagnostic_ref(failure, reason="anchor_invalidated")
                    continue
                if not is_diagnostic_ref_valid(
                    failure,
                    current_workspace_revision=ws_rev,
                ):
                    continue
                text = str(failure.get("summary") or failure.get("text") or "")
                path = str(failure.get("path") or "")
                line_start = int(failure.get("line_start") or 0)
                line_end = int(failure.get("line_end") or 0)
                csha = str(failure.get("content_sha") or "")
            else:
                text = str(failure or "")
                path = ""
                line_start = 0
                line_end = 0
                csha = ""
            if not text:
                continue
            probe = compress_diagnostic_ref(
                text,
                path=path,
                line_start=line_start,
                line_end=line_end,
                content_sha=csha,
                workspace_revision=ws_rev,
            )
            if probe["diagnostic_sha"] not in existing_shas:
                self._diagnostic_store.add(
                    text,
                    path=path,
                    line_start=line_start,
                    line_end=line_end,
                    content_sha=csha,
                    workspace_revision=ws_rev,
                )
                existing_shas.add(probe["diagnostic_sha"])

        if content_shas is not None:
            for rel, sha in content_shas.items():
                self._diagnostic_store.invalidate(
                    path=rel,
                    content_sha=sha,
                    workspace_revision=ws_rev,
                )
        elif ws_rev is not None:
            self._diagnostic_store.invalidate(workspace_revision=ws_rev)

        return rehydrate_diagnostic_refs(
            self._diagnostic_store,
            root=root_dir,
            content_shas=content_shas,
            current_workspace_revision=ws_rev,
        )

    def _compact_eocc(self, messages: list[dict], *, anchors: dict | None,
                      summary_client: Any, max_chars: int,
                      root_task: Any = None) -> bool:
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
        root_task = _coerce_root_task(
            root_task if root_task is not None else anchors.get("root_task"))
        has_anchors = any((
            anchors.get("user_goal"), anchors.get("plan_progress"),
            anchors.get("micro_facts"), anchors.get("modified_files"),
            anchors.get("diff_stat"), anchors.get("recent_failures"),
            _root_task_has_content(root_task),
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
                root_task=root_task,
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

    def _compact_sac(self, messages: list[dict], *, sac_state: dict | None,
                     root_task: Any = None) -> bool:
        """Reset ``messages[2:]`` to a single SAC semantic-state message.

        The static ``messages[0:2]`` prefix is never touched.
        """
        from . import fold as fold_mod
        if len(messages) < 3 or messages[0].get("role") != "system":
            return False
        state = dict(sac_state) if isinstance(sac_state, dict) else {}
        rec = _coerce_root_task(
            root_task if root_task is not None
            else state.get("root_task"))
        if rec is not None and _root_task_has_content(rec):
            state["root_task"] = rec.to_dict()
        compactor = SingleActionCompactor(state=state)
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
    root_task: Any = None,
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
    root_block = format_root_task_block(
        root_task, max_chars=max(240, min(int(max_chars), 1600)))
    if root_block:
        lines.append("\n" + root_block)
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
    _OPTIONAL_FIELDS = ("root_task",)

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
            for key in self._OPTIONAL_FIELDS:
                if key in state and state[key] not in (None, {}, ""):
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
        out = {key: (list(self._state[key]) if isinstance(
            self._state[key], list) else self._state[key])
                for key in self._FIELDS}
        for key in self._OPTIONAL_FIELDS:
            if key in self._state and self._state[key] not in (None, {}, ""):
                out[key] = self._state[key]
        return out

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


# ---------------------------------------------------------------------------
# WP-9311 11B: 8K / 16K context budget allocator & redacted inspector
# ---------------------------------------------------------------------------

_CHECKS_BUCKETS = frozenset({
    "check", "checks", "diagnostic", "diagnostics", "test", "tests",
    "verify", "lint", "typecheck",
})
_HIDDEN_REASONING_BLOCK_RE = re.compile(
    r"<\s*(?:think|reasoning|thought)\b[^>]*>.*?(?:<\s*/\s*(?:think|reasoning|thought)\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_WS_COLLAPSE_RE = re.compile(r"\s+")
_MAX_INSPECTOR_ITEMS = 200
_MAX_INSPECTOR_STR = 240
_MAX_INSPECTOR_SOURCE = 200


def _scrub_inspector_text(value: Any, cap: int = _MAX_INSPECTOR_STR) -> str:
    """Unconditionally strip hidden reasoning and scrub secrets (N0-C4)."""
    from . import safety
    raw = str(value or "")
    no_think = _HIDDEN_REASONING_BLOCK_RE.sub("", raw)
    cleaned = safety.strip_control(no_think)
    cleaned = _WS_COLLAPSE_RE.sub(" ", cleaned).strip()
    scrubbed = safety.scrub(cleaned, redact_acknowledged=True)
    scrubbed = _WS_COLLAPSE_RE.sub(" ", str(scrubbed or "")).strip()
    return scrubbed[:cap]


def _normalize_bucket(raw: Any) -> str:
    kind = str(raw or "").strip().lower()
    if kind in _CHECKS_BUCKETS:
        return "checks"
    return "source"


def _item_source(item: dict[str, Any]) -> str:
    for key in ("source", "path", "name", "id", "target"):
        val = item.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return "unknown"


def _item_tokens(item: dict[str, Any]) -> int:
    for key in ("tokens", "token_count"):
        if key in item and item[key] is not None:
            try:
                return max(0, int(item[key]))
            except (TypeError, ValueError):
                pass
    for key in ("text", "content"):
        if item.get(key):
            return max(1, int(math.ceil(len(str(item[key])) / 3.6)))
    return 0


def _item_priority(item: dict[str, Any]) -> float:
    for key in ("priority", "score"):
        if key in item and item[key] is not None:
            try:
                return float(item[key])
            except (TypeError, ValueError):
                pass
    return 0.0


@dataclass(frozen=True)
class ContextAllocation:
    """Bucketed context budget allocation for 8K / 16K+ windows."""

    context_window: int
    stable_prefix: int
    tools: int
    task: int
    source: int
    checks: int
    generation_headroom: int
    source_used: int = 0
    checks_used: int = 0
    total_allocated: int = 0
    remaining_tokens: int = 0
    feasible: bool = True
    infeasible_reason: str = ""
    infeasible_pins: tuple[dict[str, Any], ...] = ()
    included: tuple[dict[str, Any], ...] = ()
    omitted: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "context_window": int(self.context_window),
            "stable_prefix": int(self.stable_prefix),
            "tools": int(self.tools),
            "task": int(self.task),
            "source": int(self.source),
            "checks": int(self.checks),
            "generation_headroom": int(self.generation_headroom),
            "source_used": int(self.source_used),
            "checks_used": int(self.checks_used),
            "total_allocated": int(self.total_allocated),
            "remaining_tokens": int(self.remaining_tokens),
            "feasible": bool(self.feasible),
            "infeasible_reason": str(self.infeasible_reason or ""),
            "infeasible_pins": [dict(p) for p in self.infeasible_pins],
            "included": [dict(i) for i in self.included],
            "omitted": [dict(o) for o in self.omitted],
        }


def allocate_context_budget(
    context_window: int,
    *,
    stable_prefix_tokens: int,
    tool_tokens: int,
    task_tokens: int,
    generation_reserve: int,
    pins: list[dict] | None = None,
    candidates: list[dict] | None = None,
) -> ContextAllocation:
    """Allocate separate token budgets across prefix, tools, task, source,
    checks, and generation headroom (usable at 8K and 16K windows).

    Explicit ``pins`` are preserved first; if any pin cannot fit in the
    remaining window, ``feasible`` becomes ``False`` and ``infeasible_pins``
    records the exact reason rather than silently dropping the pin.
    """
    window = max(0, int(context_window))
    stable_prefix = max(0, int(stable_prefix_tokens))
    tools = max(0, int(tool_tokens))
    task = max(0, int(task_tokens))
    generation_headroom = max(0, int(generation_reserve))

    fixed_total = stable_prefix + tools + task + generation_headroom
    available_dynamic = max(0, window - fixed_total)
    remaining = available_dynamic

    feasible = fixed_total <= window
    infeasible_reasons: list[str] = []
    if not feasible:
        infeasible_reasons.append(
            f"fixed allocations ({fixed_total}) exceed context_window ({window})"
        )

    pin_entries: list[dict[str, Any]] = []
    for raw in pins or ():
        if isinstance(raw, dict):
            pin_entries.append(raw)

    unpinned_entries: list[tuple[int, dict[str, Any]]] = []
    for idx, raw in enumerate(candidates or ()):
        if not isinstance(raw, dict):
            continue
        if raw.get("pinned"):
            pin_entries.append(raw)
        else:
            unpinned_entries.append((idx, raw))

    included: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []
    infeasible_pins: list[dict[str, Any]] = []
    source_used = 0
    checks_used = 0

    # 1. Explicit pins are honored first and never silently dropped.
    for raw in pin_entries:
        src = _item_source(raw)
        tok = _item_tokens(raw)
        bucket = _normalize_bucket(
            raw.get("bucket") or raw.get("kind") or raw.get("category")
        )
        raw_reason = str(raw.get("reason") or "explicit pin")
        if feasible and tok <= remaining:
            remaining -= tok
            if bucket == "checks":
                checks_used += tok
            else:
                source_used += tok
            included.append({
                "source": src,
                "reason": raw_reason,
                "tokens": tok,
                "pinned": True,
                "bucket": bucket,
            })
        else:
            feasible = False
            if fixed_total > window:
                why = (
                    f"fixed allocations ({fixed_total}) exceed context_window "
                    f"({window}); 0 tokens remaining for pin '{src}' ({tok} tokens)"
                )
            else:
                why = (
                    f"pin '{src}' requires {tok} tokens, only {remaining} "
                    f"tokens remain in {window}-token window"
                )
            infeasible_reasons.append(why)
            pin_err = {
                "source": src,
                "tokens": tok,
                "bucket": bucket,
                "reason": why,
            }
            infeasible_pins.append(pin_err)
            omitted.append({
                "source": src,
                "reason": f"infeasible_pin: {why}",
                "tokens": tok,
                "pinned": True,
                "bucket": bucket,
            })

    # 2. Partition dynamic budget between source (75%) and checks (25%),
    # respecting tokens already claimed by explicit pins.
    if available_dynamic > 0:
        default_checks = available_dynamic // 4
        checks_target = max(
            checks_used,
            min(available_dynamic - source_used, default_checks),
        )
        source_target = max(source_used, available_dynamic - checks_target)
    else:
        checks_target = 0
        source_target = 0

    source_headroom = max(0, source_target - source_used)
    checks_headroom = max(0, checks_target - checks_used)

    # Sort candidates by descending priority (preserving input order on ties).
    ordered_candidates = sorted(
        unpinned_entries,
        key=lambda pair: (-_item_priority(pair[1]), pair[0]),
    )

    # Pass 1: admit each candidate into its bucket's dedicated allocation.
    deferred: list[dict[str, Any]] = []
    for _idx, raw in ordered_candidates:
        src = _item_source(raw)
        tok = _item_tokens(raw)
        bucket = _normalize_bucket(
            raw.get("bucket") or raw.get("kind") or raw.get("category")
        )
        raw_reason = str(raw.get("reason") or f"{bucket} candidate")
        item_norm = {
            "source": src,
            "reason": raw_reason,
            "tokens": tok,
            "pinned": False,
            "bucket": bucket,
        }
        if bucket == "checks":
            if tok <= checks_headroom and tok <= remaining:
                checks_headroom -= tok
                remaining -= tok
                checks_used += tok
                included.append(item_norm)
            else:
                deferred.append(item_norm)
        else:
            if tok <= source_headroom and tok <= remaining:
                source_headroom -= tok
                remaining -= tok
                source_used += tok
                included.append(item_norm)
            else:
                deferred.append(item_norm)

    # Pass 2: reclaim unused dynamic slack across buckets without ever
    # violating fixed allocations, pins, or generation headroom.
    for item_norm in deferred:
        tok = item_norm["tokens"]
        bucket = item_norm["bucket"]
        if tok <= remaining and available_dynamic > 0 and fixed_total <= window:
            remaining -= tok
            if bucket == "checks":
                checks_used += tok
            else:
                source_used += tok
            included.append(item_norm)
        else:
            omitted.append({
                "source": item_norm["source"],
                "reason": (
                    f"exceeds remaining {bucket} budget "
                    f"(needs {tok}, {remaining} remaining)"
                ),
                "tokens": tok,
                "pinned": False,
                "bucket": bucket,
            })

    # Reconcile final compartment allocations so source >= source_used,
    # checks >= checks_used, and all 6 buckets sum to context_window when
    # fixed_total <= window.
    if fixed_total > window:
        source_alloc = 0
        checks_alloc = 0
    elif checks_used > checks_target:
        checks_alloc = checks_used
        source_alloc = max(source_used, available_dynamic - checks_alloc)
    elif source_used > source_target:
        source_alloc = source_used
        checks_alloc = max(checks_used, available_dynamic - source_alloc)
    else:
        source_alloc = source_target
        checks_alloc = checks_target

    total_allocated = fixed_total + source_used + checks_used
    remaining_tokens = max(0, window - total_allocated)

    return ContextAllocation(
        context_window=window,
        stable_prefix=stable_prefix,
        tools=tools,
        task=task,
        source=source_alloc,
        checks=checks_alloc,
        generation_headroom=generation_headroom,
        source_used=source_used,
        checks_used=checks_used,
        total_allocated=total_allocated,
        remaining_tokens=remaining_tokens,
        feasible=feasible,
        infeasible_reason="; ".join(infeasible_reasons),
        infeasible_pins=tuple(infeasible_pins),
        included=tuple(included),
        omitted=tuple(omitted),
    )


def build_context_inspector(
    allocation: ContextAllocation | dict[str, Any] | None,
    *,
    redact: bool = True,
) -> dict[str, Any]:
    """Build a redacted Context Inspector payload (N0-C4).

    Lists ``included`` (``source``, ``reason``, ``tokens``, ``pinned``) and
    ``omitted`` (``source``, ``reason``, ``tokens``). Every string is
    unconditionally scrubbed via ``safety.scrub`` / ``security.redact_secrets_in_text``
    regardless of ``redact``, and hidden reasoning / raw text is never emitted.
    """
    _ = redact  # Redaction is unconditional per N0-C4.
    if allocation is None:
        return {}
    data = (
        allocation.to_dict()
        if isinstance(allocation, ContextAllocation)
        else (dict(allocation) if isinstance(allocation, dict) else {})
    )
    if not data:
        return {}

    raw_included = list(data.get("included") or ())[:_MAX_INSPECTOR_ITEMS]
    raw_omitted = list(data.get("omitted") or ())[:_MAX_INSPECTOR_ITEMS]
    raw_infeasible = list(data.get("infeasible_pins") or ())[:_MAX_INSPECTOR_ITEMS]

    included_out: list[dict[str, Any]] = []
    for item in raw_included:
        if not isinstance(item, dict):
            continue
        included_out.append({
            "source": _scrub_inspector_text(
                _item_source(item), _MAX_INSPECTOR_SOURCE
            ) or "unknown",
            "reason": _scrub_inspector_text(
                item.get("reason") or "included", _MAX_INSPECTOR_STR
            ),
            "tokens": _item_tokens(item),
            "pinned": bool(item.get("pinned", False)),
        })

    omitted_out: list[dict[str, Any]] = []
    for item in raw_omitted:
        if not isinstance(item, dict):
            continue
        omitted_out.append({
            "source": _scrub_inspector_text(
                _item_source(item), _MAX_INSPECTOR_SOURCE
            ) or "unknown",
            "reason": _scrub_inspector_text(
                item.get("reason") or "omitted", _MAX_INSPECTOR_STR
            ),
            "tokens": _item_tokens(item),
        })

    infeasible_out: list[dict[str, Any]] = []
    for item in raw_infeasible:
        if not isinstance(item, dict):
            continue
        infeasible_out.append({
            "source": _scrub_inspector_text(
                _item_source(item), _MAX_INSPECTOR_SOURCE
            ) or "unknown",
            "tokens": _item_tokens(item),
            "reason": _scrub_inspector_text(
                item.get("reason") or "infeasible_pin", _MAX_INSPECTOR_STR
            ),
        })

    buckets_raw = data.get("buckets") if isinstance(data.get("buckets"), dict) else data
    buckets = {
        "stable_prefix": max(0, int(buckets_raw.get("stable_prefix") or 0)),
        "tools": max(0, int(buckets_raw.get("tools") or 0)),
        "task": max(0, int(buckets_raw.get("task") or 0)),
        "source": max(0, int(buckets_raw.get("source") or 0)),
        "checks": max(0, int(buckets_raw.get("checks") or 0)),
        "generation_headroom": max(
            0, int(buckets_raw.get("generation_headroom") or 0)
        ),
    }

    return {
        "context_window": max(0, int(data.get("context_window") or 0)),
        "buckets": buckets,
        "source_used": max(0, int(data.get("source_used") or 0)),
        "checks_used": max(0, int(data.get("checks_used") or 0)),
        "total_allocated": max(0, int(data.get("total_allocated") or 0)),
        "remaining_tokens": max(0, int(data.get("remaining_tokens") or 0)),
        "feasible": bool(data.get("feasible", True)),
        "infeasible_reason": _scrub_inspector_text(
            data.get("infeasible_reason") or "", _MAX_INSPECTOR_STR
        ),
        "infeasible_pins": infeasible_out,
        "included": included_out,
        "omitted": omitted_out,
        "redacted": True,
    }


# ---------------------------------------------------------------------------
# WP-9311 11B: Diagnostic compression, invalidation & rehydration
# ---------------------------------------------------------------------------

def _normalize_workspace_rev(raw: Any) -> dict[str, Any] | str | int | None:
    if raw is None or raw == "":
        return None
    if hasattr(raw, "to_dict") and callable(raw.to_dict):
        try:
            raw = raw.to_dict()
        except Exception:
            raw = str(raw)
    if isinstance(raw, dict):
        return {
            "index_generation": int(raw.get("index_generation") or 0),
            "git_head": str(raw.get("git_head") or "")[:64],
            "mutation_seq": int(raw.get("mutation_seq") or 0),
        }
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return str(raw).strip()[:120]


def _norm_diag_path(path: str) -> str:
    norm = str(path or "").strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def compress_diagnostic_ref(
    text: str,
    *,
    path: str = "",
    line_start: int = 0,
    line_end: int = 0,
    content_sha: str = "",
    workspace_revision: Any = None,
) -> dict[str, Any]:
    """Compress raw diagnostic text into a range + SHA-256 reference dict.

    Never stores the full raw diagnostic dump; keeps the file path, normalized
    1-based line range, ``content_sha``, ``diagnostic_sha`` (SHA-256 of the
    raw diagnostic text), ``workspace_revision``, byte/line counts, and a
    bounded scrubbed one-line summary.
    """
    raw_text = str(text or "")
    diag_sha = hashlib.sha256(raw_text.encode("utf-8", "replace")).hexdigest()
    start = max(0, int(line_start or 0))
    end = max(0, int(line_end or 0))
    if start > 0 and end == 0:
        end = start
    elif end > 0 and start > end:
        start, end = end, start

    first_line = ""
    for line in raw_text.splitlines():
        stripped = line.strip()
        if stripped:
            first_line = stripped
            break
    summary = _scrub_inspector_text(first_line, 160)

    return {
        "kind": "diagnostic_ref",
        "path": _norm_diag_path(path),
        "line_start": start,
        "line_end": end,
        "content_sha": str(content_sha or "").strip(),
        "diagnostic_sha": diag_sha,
        "workspace_revision": _normalize_workspace_rev(workspace_revision),
        "summary": summary,
        "raw_bytes": len(raw_text.encode("utf-8", "replace")),
        "line_count": len(raw_text.splitlines()) if raw_text else 0,
        "valid": True,
        "invalidated_reason": "",
    }


def invalidate_diagnostic_ref(
    ref: dict[str, Any],
    *,
    reason: str = "mutated",
) -> dict[str, Any]:
    """Return a copy of ``ref`` marked invalid with a scrubbed reason."""
    out = dict(ref or {})
    out["valid"] = False
    out["invalidated_reason"] = _scrub_inspector_text(reason or "mutated", 120)
    return out


def is_diagnostic_ref_valid(
    ref: dict[str, Any] | None,
    *,
    current_content_sha: str | None = None,
    current_workspace_revision: Any = None,
) -> bool:
    """Return ``True`` only when ``ref`` is still valid against current state."""
    if not isinstance(ref, dict) or ref.get("valid") is False:
        return False
    expected_sha = str(ref.get("content_sha") or "").strip()
    if current_content_sha is not None and expected_sha:
        if str(current_content_sha).strip() != expected_sha:
            return False
    expected_rev = _normalize_workspace_rev(ref.get("workspace_revision"))
    if current_workspace_revision is not None and expected_rev is not None:
        if _normalize_workspace_rev(current_workspace_revision) != expected_rev:
            return False
    return True


def _read_span_for_ref(
    root: Path,
    ref: dict[str, Any],
) -> tuple[bool, str, str, str]:
    """Safely read file and span text for a diagnostic ref under ``root``."""
    from . import security
    rel = str(ref.get("path") or "").strip()
    if not rel:
        return False, "", "", ""
    try:
        safe = security.resolve_safe_path(root, rel)
    except (security.SecurityError, OSError, ValueError):
        return False, "", "", ""
    if not safe.is_file():
        return False, "", "", ""
    try:
        file_text = safe.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, "", "", ""
    file_sha = hashlib.sha256(file_text.encode("utf-8", "replace")).hexdigest()
    start = max(0, int(ref.get("line_start") or 0))
    end = max(0, int(ref.get("line_end") or 0))
    lines = file_text.splitlines()
    if start > 0 and end >= start:
        span_lines = lines[start - 1 : end]
        span_text = "\n".join(span_lines)
    else:
        span_text = file_text
    span_sha = hashlib.sha256(span_text.encode("utf-8", "replace")).hexdigest()
    return True, file_sha, span_sha, span_text


def rehydrate_diagnostic_refs(
    refs: list[dict[str, Any]] | tuple[dict[str, Any], ...] | "DiagnosticRefStore",
    *,
    root: str | Path | None = None,
    content_shas: dict[str, str] | None = None,
    current_workspace_revision: Any = None,
    resolver: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """Verify compressed diagnostic refs and rehydrate only non-stale entries.

    Invalidates entries whose ``content_sha`` or ``workspace_revision``
    mutated, and supports rehydration from disk (``root``) or a caller-supplied
    ``resolver`` after compaction, process restart, or model profile switch.
    """
    if isinstance(refs, DiagnosticRefStore):
        return refs.rehydrate(
            root=root,
            content_shas=content_shas,
            current_workspace_revision=current_workspace_revision,
            resolver=resolver,
        )

    root_path = Path(root).expanduser() if root is not None else None
    norm_shas = {
        _norm_diag_path(k): str(v or "").strip()
        for k, v in (content_shas or {}).items()
    }
    rehydrated: list[dict[str, Any]] = []

    for raw_ref in refs or ():
        if not isinstance(raw_ref, dict) or raw_ref.get("valid") is False:
            continue
        ref_path = _norm_diag_path(str(raw_ref.get("path") or ""))
        expected_sha = str(raw_ref.get("content_sha") or "").strip()

        if not is_diagnostic_ref_valid(
            raw_ref,
            current_workspace_revision=current_workspace_revision,
        ):
            continue

        span_text = ""
        if ref_path and ref_path in norm_shas:
            if not is_diagnostic_ref_valid(
                raw_ref,
                current_content_sha=norm_shas[ref_path],
                current_workspace_revision=current_workspace_revision,
            ):
                continue
        elif root_path is not None and ref_path:
            ok, file_sha, span_sha, span_text = _read_span_for_ref(root_path, raw_ref)
            if not ok:
                continue
            if expected_sha and expected_sha not in (file_sha, span_sha):
                continue

        entry = dict(raw_ref)
        entry["rehydrated"] = True
        if resolver is not None:
            resolved = resolver(dict(raw_ref))
            if resolved is None:
                continue
            entry["rehydrated_text"] = str(resolved)
        elif span_text:
            entry["rehydrated_text"] = span_text
        rehydrated.append(entry)

    return rehydrated


class DiagnosticRefStore:
    """Serializable store of compressed diagnostic references across compaction,
    process restart, and model profile switches."""

    def __init__(self, refs: list[dict[str, Any]] | None = None) -> None:
        self._refs: list[dict[str, Any]] = [
            dict(r) for r in (refs or ()) if isinstance(r, dict)
        ]

    @property
    def refs(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._refs]

    def add(
        self,
        text: str,
        *,
        path: str = "",
        line_start: int = 0,
        line_end: int = 0,
        content_sha: str = "",
        workspace_revision: Any = None,
    ) -> dict[str, Any]:
        ref = compress_diagnostic_ref(
            text,
            path=path,
            line_start=line_start,
            line_end=line_end,
            content_sha=content_sha,
            workspace_revision=workspace_revision,
        )
        self._refs.append(ref)
        return dict(ref)

    def invalidate(
        self,
        *,
        path: str = "",
        content_sha: str | None = None,
        workspace_revision: Any = None,
        reason: str = "",
    ) -> int:
        target_path = _norm_diag_path(path) if path else ""
        count = 0
        updated: list[dict[str, Any]] = []
        for ref in self._refs:
            if ref.get("valid") is False:
                updated.append(ref)
                continue
            ref_path = _norm_diag_path(str(ref.get("path") or ""))
            if target_path and ref_path != target_path:
                updated.append(ref)
                continue
            # Explicit path mutation invalidation when neither sha nor rev passed.
            if target_path and content_sha is None and workspace_revision is None:
                updated.append(
                    invalidate_diagnostic_ref(
                        ref, reason=reason or "path_mutated"
                    )
                )
                count += 1
                continue
            if not is_diagnostic_ref_valid(
                ref,
                current_content_sha=content_sha,
                current_workspace_revision=workspace_revision,
            ):
                why = reason
                if not why:
                    if (
                        content_sha is not None
                        and ref.get("content_sha")
                        and str(content_sha).strip() != str(ref.get("content_sha")).strip()
                    ):
                        why = "content_sha_mutated"
                    else:
                        why = "workspace_revision_mutated"
                updated.append(invalidate_diagnostic_ref(ref, reason=why))
                count += 1
            else:
                updated.append(ref)
        self._refs = updated
        return count

    def valid_refs(
        self,
        *,
        content_shas: dict[str, str] | None = None,
        current_workspace_revision: Any = None,
    ) -> list[dict[str, Any]]:
        norm_shas = {
            _norm_diag_path(k): str(v or "").strip()
            for k, v in (content_shas or {}).items()
        }
        out: list[dict[str, Any]] = []
        for ref in self._refs:
            ref_path = _norm_diag_path(str(ref.get("path") or ""))
            curr_sha = norm_shas.get(ref_path)
            if is_diagnostic_ref_valid(
                ref,
                current_content_sha=curr_sha,
                current_workspace_revision=current_workspace_revision,
            ):
                out.append(dict(ref))
        return out

    def rehydrate(
        self,
        *,
        root: str | Path | None = None,
        content_shas: dict[str, str] | None = None,
        current_workspace_revision: Any = None,
        resolver: Callable[[dict[str, Any]], str] | None = None,
    ) -> list[dict[str, Any]]:
        root_path = Path(root).expanduser() if root is not None else None
        norm_shas = {
            _norm_diag_path(k): str(v or "").strip()
            for k, v in (content_shas or {}).items()
        }
        rehydrated: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []

        for ref in self._refs:
            if ref.get("valid") is False:
                updated.append(ref)
                continue
            ref_path = _norm_diag_path(str(ref.get("path") or ""))
            expected_sha = str(ref.get("content_sha") or "").strip()

            if not is_diagnostic_ref_valid(
                ref,
                current_workspace_revision=current_workspace_revision,
            ):
                updated.append(
                    invalidate_diagnostic_ref(ref, reason="workspace_revision_mutated")
                )
                continue

            span_text = ""
            if ref_path and ref_path in norm_shas:
                if not is_diagnostic_ref_valid(
                    ref,
                    current_content_sha=norm_shas[ref_path],
                    current_workspace_revision=current_workspace_revision,
                ):
                    updated.append(
                        invalidate_diagnostic_ref(ref, reason="content_sha_mutated")
                    )
                    continue
            elif root_path is not None and ref_path:
                ok, file_sha, span_sha, span_text = _read_span_for_ref(root_path, ref)
                if not ok:
                    updated.append(
                        invalidate_diagnostic_ref(ref, reason="source_unavailable")
                    )
                    continue
                if expected_sha and expected_sha not in (file_sha, span_sha):
                    updated.append(
                        invalidate_diagnostic_ref(ref, reason="content_sha_mutated")
                    )
                    continue

            updated.append(ref)
            entry = dict(ref)
            entry["rehydrated"] = True
            if resolver is not None:
                resolved = resolver(dict(ref))
                if resolved is None:
                    continue
                entry["rehydrated_text"] = str(resolved)
            elif span_text:
                entry["rehydrated_text"] = span_text
            rehydrated.append(entry)

        self._refs = updated
        return rehydrated

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "refs": [dict(r) for r in self._refs]}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "DiagnosticRefStore":
        if not isinstance(data, dict):
            return cls()
        return cls(list(data.get("refs") or ()))

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "DiagnosticRefStore":
        data = json.loads(raw) if raw else {}
        return cls.from_dict(data if isinstance(data, dict) else {})


def __getattr__(name):
    if name in (
        "RootTaskRecord", "RootTaskState", "RootTask",
        "root_task_from_dict", "root_task_to_dict", "objective_met",
        "evaluate_objective_evidence",
    ):
        from . import session_store
        return getattr(session_store, name)
    raise AttributeError(name)
