"""Provider-native vs compatibility execution contracts (WP-9610).

This module is the offline qualification and execution boundary for named
value and frontier provider routes.  It is deliberately dependency-light
(standard library only) so it can be imported without network access, hosted
credentials or optional transports.

It provides four connected pieces:

* :class:`SanitizedFixture` + :func:`qualify_fixture` /
  :func:`build_capability_matrix`: replay sanitized native and
  compatibility wire fixtures into an evidence-labelled capability matrix.
  Evidence is always one of ``simulated`` (fixture/offline replay),
  ``documented`` (catalog/code documentation), ``unsupported`` or
  ``live-verified``.  Fixtures never become ``live-verified`` on their own.
* :class:`StreamAccumulator` + :class:`ParsedStream`: normalize OpenAI
  Chat Completions, Anthropic Messages, Gemini GenerateContent and OpenAI
  Responses streaming (SSE) into text, reasoning, parallel tool calls with
  call ids, usage receipts, cache counters, rate-limit hints and partial
  acceptance markers.
* :class:`CommittedEffectLedger` + :func:`apply_tool_effects`: a durable,
  atomic committed-effect ledger.  Side-effecting tool calls are keyed by
  the logical request key and call id (or a deterministic content key when
  a protocol has no call ids) and are executed at most once, across
  reconnects and process restarts.  A crashed/pending effect is treated as
  uncertain and never silently replayed.
* :func:`post_stream_sse` + :func:`stream_with_recovery`: a loopback/SSE
  streaming client.  Hosted destinations are refused unless an explicit
  live liability reservation within :data:`MAX_LIABILITY_USD` is supplied.
  After a partial stream it reconnects only with a native resume cursor or
  an explicit partial-acceptance marker + reused idempotency key; it never
  blindly replays an interrupted request.  Supported features and
  unresolved billing are reported per endpoint/path.

No live hosted call is made by this module or its tests.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import http.client
import json
import math
import os
import socket
import ssl
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

VERSION = 1

# Evidence labels are intentionally distinct.  Only explicit live evidence
# may set LIVE_VERIFIED; fixture replay is always SIMULATED.
SIMULATED = "simulated"
DOCUMENTED = "documented"
UNSUPPORTED = "unsupported"
LIVE_VERIFIED = "live-verified"
EVIDENCE_LEVELS = (SIMULATED, DOCUMENTED, UNSUPPORTED, LIVE_VERIFIED)


def _validate_evidence(value: Any, *, allow_live: bool = False,
                       context: str = "evidence") -> str:
    """Validate an evidence label against the canonical lowercase set.

    Aliases such as ``"LIVE-VERIFIED"`` or ``"live_verified"`` are rejected
    rather than guessed.  Sanitized fixture inputs are never allowed to claim
    ``live-verified`` (authoritative live evidence must enter separately).
    """
    if not isinstance(value, str) or value not in EVIDENCE_LEVELS:
        raise ValueError(
            f"invalid {context}: {value!r}; expected one of {EVIDENCE_LEVELS}")
    if value == LIVE_VERIFIED and not allow_live:
        raise ValueError(
            f"invalid {context}: sanitized fixture input cannot claim "
            "'live-verified'")
    return value

PATHS = ("native", "compatibility")
PROTOCOLS = ("openai_chat", "anthropic", "gemini", "openai_responses",
             "dashscope_native")
EXECUTION_TIERS = ("constrained", "balanced", "frontier")
CALIBRATION_BASELINE = "v0.9.5"

CAPABILITY_DIMENSIONS = (
    "streaming",
    "parallel_tools",
    "call_ids",
    "reasoning_continuity",
    "long_context_tiers",
    "caching",
    "rate_limits",
    "usage_receipts",
    "cancellation",
    "interrupted_responses",
)

# Hard ceiling for any explicitly authorized live qualification call.  Normal
# operation stays on loopback fixtures; hosted calls are refused by default.
MAX_LIABILITY_USD = 2.0


class HostedCallRefused(RuntimeError):
    """A non-loopback qualification call was attempted without consent."""

    def __init__(self, message: str, *, reason: str = "hosted_call_refused"):
        super().__init__(message)
        self.reason = reason


class LiabilityExceeded(HostedCallRefused):
    """A hosted qualification reservation exceeds the WP-9610 cap."""


class BlindReplayRefused(RuntimeError):
    """An interrupted stream reconnect tried to replay the original request."""

    def __init__(self, message: str = "blind replay of an interrupted stream is refused"):
        super().__init__(message)
        self.reason = "blind_replay"


# ---------------------------------------------------------------------------
# Routes (named value and frontier)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RouteProfile:
    """One named provider route with its native and compatibility surfaces."""

    route_id: str
    provider: str
    model: str
    tier: str  # "value" or "frontier"
    native_protocol: str
    native_endpoint: str
    compatibility_protocol: str
    compatibility_endpoint: str
    documented_context_tokens: int = 0
    context_tiers: tuple[int, ...] = ()


DEFAULT_ROUTES: tuple[RouteProfile, ...] = (
    RouteProfile(
        route_id="value/gemini-3-flash",
        provider="gemini",
        model="gemini-3-flash",
        tier="value",
        native_protocol="gemini",
        native_endpoint=(
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-3-flash:streamGenerateContent?alt=sse"),
        compatibility_protocol="openai_chat",
        compatibility_endpoint=(
            "https://generativelanguage.googleapis.com/v1beta/openai/"
            "chat/completions"),
        documented_context_tokens=1_000_000,
        context_tiers=(128_000, 1_000_000),
    ),
    RouteProfile(
        route_id="value/qwen3.8-flash",
        provider="qwen",
        model="qwen3.8-flash",
        tier="value",
        native_protocol="dashscope_native",
        native_endpoint=(
            "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/"
            "text-generation/generation"),
        compatibility_protocol="openai_chat",
        compatibility_endpoint=(
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/"
            "chat/completions"),
        documented_context_tokens=256_000,
        context_tiers=(128_000, 256_000),
    ),
    RouteProfile(
        route_id="value/deepseek-v4-flash",
        provider="deepseek",
        model="deepseek-v4-flash",
        tier="value",
        native_protocol="openai_chat",
        native_endpoint="https://api.deepseek.com/chat/completions",
        compatibility_protocol="openai_chat",
        compatibility_endpoint=(
            "openai-compatible gateway /v1/chat/completions "
            "(not the DeepSeek direct endpoint)"),
        documented_context_tokens=128_000,
        context_tiers=(64_000, 128_000),
    ),
    RouteProfile(
        route_id="frontier/claude-opus-4-6",
        provider="anthropic",
        model="claude-opus-4-6",
        tier="frontier",
        native_protocol="anthropic",
        native_endpoint="https://api.anthropic.com/v1/messages",
        compatibility_protocol="openai_chat",
        compatibility_endpoint=(
            "https://api.anthropic.com/v1/chat/completions "
            "(OpenAI-compatible compatibility surface)"),
        documented_context_tokens=200_000,
        context_tiers=(200_000,),
    ),
    RouteProfile(
        route_id="frontier/gpt-5.4",
        provider="openai",
        model="gpt-5.4",
        tier="frontier",
        native_protocol="openai_responses",
        native_endpoint="https://api.openai.com/v1/responses",
        compatibility_protocol="openai_chat",
        compatibility_endpoint="https://api.openai.com/v1/chat/completions",
        documented_context_tokens=400_000,
        context_tiers=(128_000, 272_000, 400_000),
    ),
)

_ROUTES_BY_ID = {route.route_id: route for route in DEFAULT_ROUTES}


def route_by_id(route_id: str) -> RouteProfile | None:
    return _ROUTES_BY_ID.get(str(route_id or ""))


# ---------------------------------------------------------------------------
# Documented protocol baselines (never a live claim)
# ---------------------------------------------------------------------------

def _cap(supported: bool | None, evidence: str, detail: str) -> dict:
    return {"supported": supported, "evidence": evidence, "detail": detail}


PROTOCOL_BASELINE: dict[str, dict[str, dict]] = {
    "openai_chat": {
        "streaming": _cap(True, DOCUMENTED, "SSE `data:` chunks; terminal finish_reason or [DONE]"),
        "parallel_tools": _cap(True, DOCUMENTED, "tool_calls deltas indexed by `index`"),
        "call_ids": _cap(True, DOCUMENTED, "tool_calls[].id"),
        "reasoning_continuity": _cap(
            None, DOCUMENTED,
            "provider-specific reasoning_content; opaque carry across turns is not guaranteed"),
        "long_context_tiers": _cap(None, DOCUMENTED, "model/endpoint-specific context tiers"),
        "caching": _cap(
            None, DOCUMENTED,
            "implicit provider cache or cache_control/usage fields vary by endpoint"),
        "rate_limits": _cap(True, DOCUMENTED, "HTTP 429 + Retry-After / x-ratelimit-* headers"),
        "usage_receipts": _cap(
            True, DOCUMENTED,
            "usage chunk with prompt/completion tokens; cache/reasoning fields vary"),
        "cancellation": _cap(True, DOCUMENTED, "client abort keeps accepted partial output"),
        "interrupted_responses": _cap(
            False, DOCUMENTED,
            "no standard resume cursor: reconnect needs client marker/idempotency; never blind replay"),
    },
    "anthropic": {
        "streaming": _cap(True, DOCUMENTED, "SSE message_start/content_block_delta/message_stop"),
        "parallel_tools": _cap(True, DOCUMENTED, "multiple tool_use content blocks"),
        "call_ids": _cap(True, DOCUMENTED, "tool_use.id (`toolu_...`)"),
        "reasoning_continuity": _cap(
            True, DOCUMENTED, "thinking blocks with signature/redacted_thinking carried on tool turns"),
        "long_context_tiers": _cap(None, DOCUMENTED, "model-specific context window"),
        "caching": _cap(
            True, DOCUMENTED,
            "explicit cache_control breakpoints; cache_read/cache_creation usage fields"),
        "rate_limits": _cap(True, DOCUMENTED, "HTTP 429/529 + Retry-After"),
        "usage_receipts": _cap(
            True, DOCUMENTED,
            "message_start/message_delta input/output and cache token fields"),
        "cancellation": _cap(True, DOCUMENTED, "client abort keeps accepted partial output"),
        "interrupted_responses": _cap(
            False, DOCUMENTED,
            "no documented opaque stream resume cursor; client marker/ledger recovery"),
    },
    "gemini": {
        "streaming": _cap(True, DOCUMENTED, "SSE streamGenerateContent chunks with finishReason"),
        "parallel_tools": _cap(True, DOCUMENTED, "multiple functionCall parts"),
        "call_ids": _cap(
            False, UNSUPPORTED,
            "GenerateContent functionCall parts carry name/args; no stable per-call id "
            "in the baseline schema (local effect keys derive from index+name+args)"),
        "reasoning_continuity": _cap(
            True, DOCUMENTED, "thought parts + thoughtSignature carried across turns"),
        "long_context_tiers": _cap(
            True, DOCUMENTED,
            "long-context tier thresholds are model-specific; confirm exact tier before dispatch"),
        "caching": _cap(
            True, DOCUMENTED,
            "implicit cachedContentTokenCount and explicit cachedContent storage"),
        "rate_limits": _cap(True, DOCUMENTED, "HTTP 429/ResourceExhausted and quota headers"),
        "usage_receipts": _cap(
            True, DOCUMENTED, "usageMetadata prompt/candidates/thoughts/cached token counts"),
        "cancellation": _cap(True, DOCUMENTED, "client abort keeps accepted partial output"),
        "interrupted_responses": _cap(
            False, DOCUMENTED,
            "no documented generated-content stream resume cursor; client marker/ledger recovery"),
    },
    "openai_responses": {
        "streaming": _cap(True, DOCUMENTED, "typed response.* SSE events ending in response.completed"),
        "parallel_tools": _cap(True, DOCUMENTED, "multiple function_call output items"),
        "call_ids": _cap(True, DOCUMENTED, "function_call.call_id"),
        "reasoning_continuity": _cap(
            True, DOCUMENTED, "reasoning items (encrypted content) replayed with previous_response_id"),
        "long_context_tiers": _cap(None, DOCUMENTED, "model-specific context tiers"),
        "caching": _cap(
            True, DOCUMENTED, "implicit prompt caching + prompt_cache_key; input cached_tokens"),
        "rate_limits": _cap(True, DOCUMENTED, "HTTP 429 + Retry-After / x-ratelimit-* headers"),
        "usage_receipts": _cap(
            True, DOCUMENTED,
            "response.completed usage with input/output/cached/reasoning token details"),
        "cancellation": _cap(True, DOCUMENTED, "client abort keeps accepted partial output"),
        "interrupted_responses": _cap(
            False, DOCUMENTED,
            "no documented opaque stream resume cursor; client marker/ledger recovery"),
    },
    "dashscope_native": {
        dim: _cap(
            False, UNSUPPORTED,
            "native DashScope protocol is not implemented in this runtime; "
            "only the OpenAI-compatible endpoint is qualified")
        for dim in CAPABILITY_DIMENSIONS
    },
}


def _baseline_for(protocol: str) -> dict[str, dict]:
    base = PROTOCOL_BASELINE.get(protocol)
    if base is not None:
        return {dim: dict(base[dim]) for dim in CAPABILITY_DIMENSIONS}
    return {
        dim: _cap(False, UNSUPPORTED, f"protocol {protocol!r} is not implemented")
        for dim in CAPABILITY_DIMENSIONS
    }


def _documented_path_capabilities(protocol: str, path: str) -> dict:
    unsupported_protocol = protocol not in PROTOCOL_BASELINE
    idempotent = False
    resume = False
    detail_idem = "no confirmed idempotency-key support; client ledger only"
    detail_resume = "no confirmed opaque stream resume cursor"
    if unsupported_protocol:
        detail_idem = detail_resume = "protocol not implemented"
    return {
        "stream_resume": resume,
        "stream_resume_evidence": UNSUPPORTED if not resume else DOCUMENTED,
        "stream_resume_detail": detail_resume,
        "idempotency": idempotent,
        "idempotency_evidence": UNSUPPORTED if not idempotent else DOCUMENTED,
        "idempotency_detail": detail_idem,
        "partial_acceptance_markers": not unsupported_protocol,
        "partial_acceptance_evidence": DOCUMENTED if not unsupported_protocol else UNSUPPORTED,
    }


# ---------------------------------------------------------------------------
# Usage receipts
# ---------------------------------------------------------------------------

def _pos_int(value: Any) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


@dataclass(frozen=True)
class UsageReceipt:
    """Normalized usage receipt from a provider response/stream."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    fields_seen: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def resolved(self) -> bool:
        return self.prompt_tokens is not None and self.completion_tokens is not None

    @property
    def unresolved_reason(self) -> str:
        if self.resolved:
            return ""
        missing = []
        if self.prompt_tokens is None:
            missing.append("prompt_tokens")
        if self.completion_tokens is None:
            missing.append("completion_tokens")
        return "missing usage receipt fields: " + ", ".join(missing)

    def to_dict(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "fields_seen": list(self.fields_seen),
            "resolved": self.resolved,
            "unresolved_reason": self.unresolved_reason,
            "raw": dict(self.raw),
        }


@dataclass
class ParsedStream:
    protocol: str
    path: str = ""
    text: str = ""
    reasoning: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str = ""
    usage: UsageReceipt = field(default_factory=UsageReceipt)
    response_id: str = ""
    terminal: bool = False
    interrupted: bool = False
    cancelled: bool = False
    incomplete_reason: str = ""
    event_ids: list[str] = field(default_factory=list)
    seen_event_ids: list[str] = field(default_factory=list)
    resume_cursor: str = ""
    thought_signatures: list[str] = field(default_factory=list)
    reasoning_items: list[dict] = field(default_factory=list)
    cache_controls: list[dict] = field(default_factory=list)
    rate_limit_headers: dict = field(default_factory=dict)
    raw_event_count: int = 0
    error: str = ""
    protocol_meta: dict = field(default_factory=dict)

    def complete_tool_calls(self) -> list[dict]:
        return [dict(c) for c in self.tool_calls if c.get("complete")]

    def partial_tool_calls(self) -> list[dict]:
        return [dict(c) for c in self.tool_calls if not c.get("complete")]

    def to_dict(self, *, include_text: bool = True) -> dict:
        out = {
            "protocol": self.protocol,
            "path": self.path,
            "text_chars": len(self.text),
            "reasoning_chars": len(self.reasoning),
            "tool_calls": [dict(c) for c in self.tool_calls],
            "finish_reason": self.finish_reason,
            "usage": self.usage.to_dict(),
            "response_id": self.response_id,
            "terminal": self.terminal,
            "interrupted": self.interrupted,
            "cancelled": self.cancelled,
            "incomplete_reason": self.incomplete_reason,
            "event_ids": list(self.event_ids),
            "seen_event_ids": list(self.seen_event_ids),
            "resume_cursor": self.resume_cursor,
            "thought_signatures": list(self.thought_signatures),
            "reasoning_items": [dict(x) for x in self.reasoning_items],
            "cache_controls": list(self.cache_controls),
            "rate_limit_headers": dict(self.rate_limit_headers),
            "raw_event_count": self.raw_event_count,
            "error": self.error,
            "protocol_meta": dict(self.protocol_meta),
        }
        if include_text:
            out["text"] = self.text
            out["reasoning"] = self.reasoning
        return out


# ---------------------------------------------------------------------------
# SSE stream accumulator (protocol normalization)
# ---------------------------------------------------------------------------

_GEMINI_FINISH_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "LANGUAGE": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "MALFORMED_FUNCTION_CALL": "stop",
    "OTHER": "stop",
}

_ANTHROPIC_STOP_MAP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "pause_turn": "stop",
}


def _valid_json_args(raw: str) -> bool:
    text = (raw or "").strip()
    if not text:
        return False
    try:
        json.loads(text)
        return True
    except (TypeError, ValueError):
        return False


def _append_tool_args(existing: str, delta: str) -> str:
    """Append a partial tool-argument fragment, collapsing a full replay."""
    old = str(existing or "")
    new = str(delta or "")
    if not new:
        return old
    if not old:
        return new
    if new.startswith(old) and len(new) > len(old):
        # A reconnect replayed a full arguments string after a partial one.
        return new
    return old + new


def _canonical_args(arguments_json: str) -> str:
    text = (arguments_json or "").strip()
    if not text:
        return "{}"
    try:
        return json.dumps(json.loads(text), sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return text


class StreamAccumulator:
    """Incrementally accumulate one provider SSE stream.

    Handles OpenAI Chat Completions, Anthropic Messages, Gemini
    GenerateContent and OpenAI Responses.  SSE ``id:`` fields (or an
    explicit ``event_id``/``_event_id`` field) are used to skip duplicate
    events replayed by a resume/continuation boundary.
    """

    def __init__(self, protocol: str, *, path: str = "",
                 seen_event_ids: Iterable[str] = (),
                 prior_tool_calls: Iterable[Mapping[str, Any]] = ()):
        if protocol not in PROTOCOL_BASELINE or protocol == "dashscope_native":
            raise ValueError(f"unsupported stream protocol: {protocol!r}")
        self.protocol = protocol
        self.path = path
        self._event_name = ""
        self._event_id = ""
        self._data_lines: list[str] = []
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._tool_map: dict[Any, dict] = {}
        self._tool_order: list[Any] = []
        self._usage: dict[str, Any] = {}
        self._usage_fields: set[str] = set()
        self._raw_usage: dict[str, Any] = {}
        self._finish_reason = ""
        self._response_id = ""
        self._terminal = False
        self._interrupted = False
        self._cancelled = False
        self._incomplete_reason = ""
        self._event_ids: list[str] = []
        self._seen_event_ids: list[str] = list(seen_event_ids)
        self._seen_set: set[str] = set(self._seen_event_ids)
        self._duplicates_skipped = 0
        self._resume_cursor = ""
        self._thought_signatures: list[str] = []
        self._reasoning_items: list[dict] = []
        self._cache_controls: list[dict] = []
        self._raw_event_count = 0
        self._error = ""
        self._meta: dict[str, Any] = {}
        self._block_index: dict[Any, Any] = {}
        self._anthropic_blocks: dict[Any, dict] = {}
        self._anthropic_tool_tc: dict[Any, Any] = {}
        self._seed_open_tool_calls(prior_tool_calls)

    def _seed_open_tool_calls(self, prior_tool_calls: Iterable[Mapping[str, Any]]) -> None:
        """Seed only incomplete tool calls so cursor-resumed deltas complete them."""
        count = 0
        for pos, raw in enumerate(prior_tool_calls or ()):
            if not isinstance(raw, Mapping) or raw.get("complete"):
                continue
            idx = raw.get("index", pos)
            if idx in self._tool_map:
                continue
            entry = {
                "id": str(raw.get("id") or ""),
                "name": str(raw.get("name") or ""),
                "arguments_json": str(raw.get("arguments_json") or ""),
                "complete": False,
                "index": idx,
                "extra": dict(raw.get("extra") or {}),
            }
            self._tool_map[idx] = entry
            self._tool_order.append(idx)
            if self.protocol == "anthropic":
                self._anthropic_tool_tc[idx] = idx
            count += 1
        if count:
            self._meta["seeded_open_tool_calls"] = count

    # -- SSE framing -----------------------------------------------------
    def feed_sse_line(self, line: str) -> None:
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        text = str(line or "").rstrip("\r\n")
        if text == "":
            self._dispatch()
            return
        if text.startswith(":"):
            return
        if text.startswith("event:"):
            self._event_name = text[6:].strip()
            return
        if text.startswith("id:"):
            self._event_id = text[3:].strip()
            return
        if text.startswith("data:"):
            val = text[5:]
            if val.startswith(" "):
                val = val[1:]
            self._data_lines.append(val)
            return
        # Non-SSE fallback: treat a bare JSON line as data (sanitized
        # fixtures may omit the `data:` prefix for readability).
        stripped = text.strip()
        if stripped.startswith("{"):
            self._data_lines.append(stripped)
            self._dispatch()
            return
        self._meta["unparsed_lines"] = self._meta.get("unparsed_lines", 0) + 1

    def feed_sse_lines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.feed_sse_line(line)
        self._dispatch()

    def feed_json_body(self, obj: Mapping[str, Any]) -> None:
        """Normalize one non-streaming JSON response body into this stream."""
        if not isinstance(obj, Mapping):
            raise ValueError("JSON response body must be an object")
        data = dict(obj)
        self._raw_event_count += 1
        if self.protocol == "openai_chat":
            self._handle_openai_chat(data)
            if not self._terminal and not self._error:
                self._finish_reason = self._finish_reason or (
                    "tool_calls" if any(
                        c.get("name") for c in self._tool_map.values()) else "stop")
                self._terminal = True
            self._finalize_open_openai_calls()
        elif self.protocol == "anthropic":
            self._handle_anthropic_json(data)
        elif self.protocol == "gemini":
            self._handle_gemini(data)
            if not self._terminal and not self._error:
                self._finish_reason = self._finish_reason or "stop"
                self._terminal = True
        elif self.protocol == "openai_responses":
            self._handle_openai_responses_json(data)
        else:
            self._error = f"protocol {self.protocol!r} cannot parse JSON body"

    def _dispatch(self) -> None:
        if not self._data_lines:
            self._event_name = ""
            self._event_id = ""
            return
        data = "\n".join(self._data_lines)
        event_name = self._event_name
        event_id = self._event_id
        self._data_lines = []
        self._event_name = ""
        self._event_id = ""
        if data.strip() == "[DONE]":
            self._terminal = True
            if not self._finish_reason:
                self._finish_reason = "stop"
            self._finalize_open_openai_calls()
            return
        try:
            obj = json.loads(data)
        except (TypeError, ValueError):
            self._meta["malformed_events"] = self._meta.get("malformed_events", 0) + 1
            return
        if not isinstance(obj, dict):
            self._meta["malformed_events"] = self._meta.get("malformed_events", 0) + 1
            return
        eid = str(event_id or obj.get("event_id") or obj.get("_event_id") or "").strip()
        if eid:
            if eid in self._seen_set:
                self._duplicates_skipped += 1
                return
            self._seen_set.add(eid)
            self._seen_event_ids.append(eid)
            self._event_ids.append(eid)
        cursor = obj.get("cursor") or obj.get("resume_cursor") or obj.get("next_cursor")
        if cursor is not None and str(cursor):
            self._resume_cursor = str(cursor)
        self._raw_event_count += 1
        if self.protocol == "openai_chat":
            self._handle_openai_chat(obj)
        elif self.protocol == "anthropic":
            self._handle_anthropic(obj, event_name)
        elif self.protocol == "gemini":
            self._handle_gemini(obj)
        elif self.protocol == "openai_responses":
            self._handle_openai_responses(obj)

    # -- shared usage ----------------------------------------------------
    def _set_usage(self, key: str, value: Any, raw_field: str,
                   raw_container: Mapping[str, Any] | None = None) -> None:
        n = _pos_int(value)
        if n is None:
            return
        self._usage_fields.add(raw_field)
        current = self._usage.get(key)
        # Provider usage is cumulative/final; keep the largest reported value
        # so an early partial usage block never hides the final receipt.
        self._usage[key] = n if current is None else max(int(current), n)
        if raw_container is not None:
            for k, v in raw_container.items():
                self._raw_usage[str(k)] = v
        else:
            self._raw_usage[raw_field] = value

    # -- OpenAI Chat Completions ----------------------------------------
    def _handle_openai_chat(self, obj: dict) -> None:
        if obj.get("error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            self._error = str(err.get("message") or err.get("code") or "stream error")
            return
        if obj.get("id"):
            self._response_id = str(obj["id"])
        usage = obj.get("usage")
        if isinstance(usage, dict) and usage:
            self._raw_usage.update(usage)
            prompt = usage.get("prompt_tokens")
            comp = usage.get("completion_tokens")
            if prompt is not None:
                self._set_usage("prompt_tokens", prompt, "prompt_tokens")
            if comp is not None:
                self._set_usage("completion_tokens", comp, "completion_tokens")
            details = usage.get("prompt_tokens_details")
            if isinstance(details, dict) and details.get("cached_tokens") is not None:
                self._set_usage("cached_tokens", details.get("cached_tokens"),
                                "prompt_tokens_details.cached_tokens")
            if usage.get("prompt_cache_hit_tokens") is not None:
                self._set_usage("cached_tokens", usage.get("prompt_cache_hit_tokens"),
                                "prompt_cache_hit_tokens")
            if usage.get("cache_read_input_tokens") is not None:
                self._set_usage("cached_tokens", usage.get("cache_read_input_tokens"),
                                "cache_read_input_tokens")
            if usage.get("cache_creation_input_tokens") is not None:
                self._set_usage("cache_write_tokens",
                                usage.get("cache_creation_input_tokens"),
                                "cache_creation_input_tokens")
            if usage.get("prompt_cache_miss_tokens") is not None:
                self._set_usage("cache_write_tokens",
                                usage.get("prompt_cache_miss_tokens"),
                                "prompt_cache_miss_tokens")
            cdet = usage.get("completion_tokens_details")
            if isinstance(cdet, dict) and cdet.get("reasoning_tokens") is not None:
                self._set_usage("reasoning_tokens", cdet.get("reasoning_tokens"),
                                "completion_tokens_details.reasoning_tokens")
            if usage.get("reasoning_tokens") is not None:
                self._set_usage("reasoning_tokens", usage.get("reasoning_tokens"),
                                "reasoning_tokens")
        choices = obj.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                delta = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                self._text.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        self._text.append(part["text"])
            reasoning = delta.get("reasoning_content")
            if reasoning is None:
                reasoning = delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                self._reasoning.append(reasoning)
            tcs = delta.get("tool_calls")
            if isinstance(tcs, list):
                for pos, tc in enumerate(tcs):
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index", pos)
                    entry = self._tool_map.get(idx)
                    if entry is None:
                        entry = {
                            "id": "", "name": "", "arguments_json": "",
                            "complete": False, "index": idx, "extra": {},
                        }
                        self._tool_map[idx] = entry
                        self._tool_order.append(idx)
                    if tc.get("id"):
                        entry["id"] = str(tc["id"])
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                    if fn.get("name"):
                        entry["name"] = str(fn["name"])
                    args = fn.get("arguments")
                    if isinstance(args, dict):
                        args = json.dumps(args, sort_keys=True)
                    if isinstance(args, str):
                        entry["arguments_json"] = _append_tool_args(
                            entry["arguments_json"], args)
                    for extra_key in ("thought_signature", "signature", "extra"):
                        if tc.get(extra_key) is not None:
                            entry["extra"][extra_key] = tc[extra_key]
            fr = choice.get("finish_reason")
            if fr:
                self._finish_reason = str(fr)
                self._terminal = True
                self._finalize_open_openai_calls()

    def _finalize_open_openai_calls(self) -> None:
        for idx in self._tool_order:
            entry = self._tool_map[idx]
            if entry["name"] and _valid_json_args(entry["arguments_json"]):
                entry["complete"] = True
            elif entry["name"] and (entry["arguments_json"] or "").strip() == "":
                entry["arguments_json"] = "{}"
                entry["complete"] = True

    # -- Anthropic Messages ---------------------------------------------
    def _handle_anthropic(self, obj: dict, event_name: str) -> None:
        etype = str(obj.get("type") or event_name or "")
        if etype == "error" or obj.get("error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            self._error = str(err.get("message") or err.get("type") or "stream error")
            return
        if etype == "message_start":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            if msg.get("id"):
                self._response_id = str(msg["id"])
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            self._merge_anthropic_usage(usage)
            return
        if etype == "content_block_start":
            idx = obj.get("index", 0)
            block = obj.get("content_block") if isinstance(obj.get("content_block"), dict) else {}
            btype = str(block.get("type") or "")
            if btype == "tool_use":
                tc = {
                    "id": str(block.get("id") or ""),
                    "name": str(block.get("name") or ""),
                    "arguments_json": "",
                    "complete": False,
                    "index": idx,
                    "extra": {},
                }
                initial = block.get("input")
                if isinstance(initial, dict) and initial:
                    tc["arguments_json"] = json.dumps(initial, sort_keys=True)
                self._tool_map[idx] = tc
                if idx not in self._tool_order:
                    self._tool_order.append(idx)
                self._anthropic_tool_tc[idx] = idx
            else:
                self._anthropic_blocks[idx] = {"type": btype, "text": []}
                if btype == "text" and block.get("text"):
                    self._text.append(str(block["text"]))
                elif btype == "thinking":
                    if block.get("thinking"):
                        self._reasoning.append(str(block["thinking"]))
                    if block.get("signature"):
                        self._thought_signatures.append(str(block["signature"]))
                    if block.get("redacted_thinking"):
                        self._reasoning_items.append(
                            {"type": "redacted_thinking", "data": block["redacted_thinking"]})
                elif btype == "redacted_thinking":
                    data = block.get("data")
                    if data is None:
                        data = block.get("redacted_thinking")
                    self._reasoning_items.append(
                        {"type": "redacted_thinking", "data": str(data or "")})
            return
        if etype == "content_block_delta":
            idx = obj.get("index", 0)
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            dtype = str(delta.get("type") or "")
            if dtype == "text_delta":
                self._text.append(str(delta.get("text") or ""))
            elif dtype == "thinking_delta":
                self._reasoning.append(str(delta.get("thinking") or ""))
            elif dtype == "signature_delta":
                sig = str(delta.get("signature") or "")
                if sig:
                    self._thought_signatures.append(sig)
            elif dtype == "input_json_delta":
                tc = self._tool_map.get(idx)
                if tc is not None:
                    tc["arguments_json"] = _append_tool_args(
                        tc["arguments_json"], str(delta.get("partial_json") or ""))
            return
        if etype == "content_block_stop":
            idx = obj.get("index", 0)
            tc = self._tool_map.get(idx)
            if tc is not None:
                if not tc["arguments_json"].strip():
                    tc["arguments_json"] = "{}"
                if tc["name"] and _valid_json_args(tc["arguments_json"]):
                    tc["complete"] = True
            return
        if etype == "message_delta":
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            if delta.get("stop_reason"):
                reason = str(delta["stop_reason"])
                self._finish_reason = _ANTHROPIC_STOP_MAP.get(reason, reason)
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            self._merge_anthropic_usage(usage)
            return
        if etype == "message_stop":
            self._terminal = True
            for idx in self._tool_order:
                tc = self._tool_map[idx]
                if not tc["arguments_json"].strip():
                    tc["arguments_json"] = "{}"
                if tc["name"] and _valid_json_args(tc["arguments_json"]):
                    tc["complete"] = True
            if not self._finish_reason:
                self._finish_reason = "stop"
            return

    def _merge_anthropic_usage(self, usage: Mapping[str, Any]) -> None:
        if not usage:
            return
        self._raw_usage.update(usage)
        inp = _pos_int(usage.get("input_tokens"))
        read = _pos_int(usage.get("cache_read_input_tokens")) or 0
        write = _pos_int(usage.get("cache_creation_input_tokens")) or 0
        if inp is not None:
            self._usage_fields.add("input_tokens")
            total = inp + read + write
            current = self._usage.get("prompt_tokens")
            self._usage["prompt_tokens"] = total if current is None else max(current, total)
        if "cache_read_input_tokens" in usage:
            self._usage_fields.add("cache_read_input_tokens")
            self._usage["cached_tokens"] = max(
                int(self._usage.get("cached_tokens") or 0), read)
        if "cache_creation_input_tokens" in usage:
            self._usage_fields.add("cache_creation_input_tokens")
            self._usage["cache_write_tokens"] = max(
                int(self._usage.get("cache_write_tokens") or 0), write)
        if usage.get("output_tokens") is not None:
            self._set_usage("completion_tokens", usage.get("output_tokens"),
                            "output_tokens")
        if usage.get("reasoning_tokens") is not None:
            self._set_usage("reasoning_tokens", usage.get("reasoning_tokens"),
                            "reasoning_tokens")

    # -- Gemini GenerateContent -----------------------------------------
    def _handle_gemini(self, obj: dict) -> None:
        if obj.get("error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            self._error = str(err.get("message") or err.get("status") or "stream error")
            return
        if obj.get("responseId"):
            self._response_id = str(obj["responseId"])
        um = obj.get("usageMetadata")
        if isinstance(um, dict) and um:
            self._raw_usage.update(um)
            if um.get("promptTokenCount") is not None:
                self._set_usage("prompt_tokens", um.get("promptTokenCount"),
                                "usageMetadata.promptTokenCount")
            if um.get("candidatesTokenCount") is not None:
                self._set_usage("completion_tokens", um.get("candidatesTokenCount"),
                                "usageMetadata.candidatesTokenCount")
            if um.get("thoughtsTokenCount") is not None:
                self._set_usage("reasoning_tokens", um.get("thoughtsTokenCount"),
                                "usageMetadata.thoughtsTokenCount")
            if um.get("cachedContentTokenCount") is not None:
                self._set_usage("cached_tokens", um.get("cachedContentTokenCount"),
                                "usageMetadata.cachedContentTokenCount")
        cands = obj.get("candidates")
        if not isinstance(cands, list):
            return
        for cand in cands:
            if not isinstance(cand, dict):
                continue
            content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
            parts = content.get("parts") if isinstance(content.get("parts"), list) else []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                sig = part.get("thoughtSignature") or part.get("thought_signature")
                if sig:
                    self._thought_signatures.append(str(sig))
                if "functionCall" in part and isinstance(part["functionCall"], dict):
                    fc = part["functionCall"]
                    args = fc.get("args")
                    args_json = (args if isinstance(args, str)
                                 else json.dumps(args or {}, sort_keys=True))
                    idx = len(self._tool_order)
                    tc = {
                        "id": str(fc.get("id") or part.get("id") or ""),
                        "name": str(fc.get("name") or ""),
                        "arguments_json": args_json,
                        "complete": True,
                        "index": idx,
                        "extra": {},
                    }
                    if sig:
                        tc["extra"]["thoughtSignature"] = str(sig)
                    self._tool_map[idx] = tc
                    self._tool_order.append(idx)
                elif part.get("thought") is True:
                    text = part.get("text")
                    if isinstance(text, str):
                        self._reasoning.append(text)
                else:
                    text = part.get("text")
                    if isinstance(text, str):
                        self._text.append(text)
            fr = cand.get("finishReason")
            if fr:
                self._finish_reason = _GEMINI_FINISH_MAP.get(str(fr), str(fr).lower())
                self._terminal = True

    # -- OpenAI Responses ------------------------------------------------
    def _handle_openai_responses(self, obj: dict) -> None:
        etype = str(obj.get("type") or "")
        if etype in ("error", "response.error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            self._error = str(err.get("message") or err.get("code") or "stream error")
            return
        if etype == "response.created":
            resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else {}
            if resp_obj.get("id"):
                self._response_id = str(resp_obj["id"])
            return
        if etype == "response.output_text.delta":
            if isinstance(obj.get("delta"), str):
                self._text.append(obj["delta"])
            return
        if etype in ("response.reasoning_summary_text.delta",
                     "response.reasoning.delta",
                     "response.reasoning_text.delta"):
            if isinstance(obj.get("delta"), str):
                self._reasoning.append(obj["delta"])
            return
        if etype == "response.output_item.added":
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            if item.get("type") == "function_call":
                key = obj.get("output_index", item.get("id") or len(self._tool_order))
                if key not in self._tool_map:
                    self._tool_order.append(key)
                self._tool_map[key] = {
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "arguments_json": "",
                    "complete": False,
                    "index": key,
                    "extra": {},
                }
            return
        if etype == "response.function_call_arguments.delta":
            key = obj.get("output_index", obj.get("item_id") or 0)
            if key not in self._tool_map:
                self._tool_order.append(key)
                self._tool_map[key] = {
                    "id": "", "name": "", "arguments_json": "", "complete": False,
                    "index": key, "extra": {},
                }
            self._tool_map[key]["arguments_json"] += str(obj.get("delta") or "")
            return
        if etype == "response.output_item.done":
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            if item.get("type") == "reasoning":
                self._reasoning_items.append(dict(item))
                if not self._reasoning:
                    summary = item.get("summary")
                    if isinstance(summary, list):
                        for s in summary:
                            if isinstance(s, dict) and isinstance(s.get("text"), str):
                                self._reasoning.append(s["text"])
            elif item.get("type") == "function_call":
                key = obj.get("output_index", item.get("id") or len(self._tool_order))
                if key not in self._tool_map:
                    self._tool_order.append(key)
                    self._tool_map[key] = {
                        "id": "", "name": "", "arguments_json": "", "complete": False,
                        "index": key, "extra": {},
                    }
                entry = self._tool_map[key]
                if not entry["id"]:
                    entry["id"] = str(item.get("call_id") or item.get("id") or "")
                if not entry["name"]:
                    entry["name"] = str(item.get("name") or "")
                if not entry["arguments_json"] and item.get("arguments"):
                    args = item["arguments"]
                    entry["arguments_json"] = (
                        args if isinstance(args, str) else json.dumps(args, sort_keys=True))
                if entry["name"] and _valid_json_args(entry["arguments_json"]):
                    entry["complete"] = True
            return
        if etype in ("response.completed", "response.incomplete", "response.failed"):
            resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else {}
            if resp_obj.get("id"):
                self._response_id = str(resp_obj["id"])
            status = str(resp_obj.get("status") or etype.split(".")[-1])
            inc = resp_obj.get("incomplete_details")
            if isinstance(inc, dict) and inc.get("reason"):
                self._incomplete_reason = str(inc["reason"])
            usage = resp_obj.get("usage")
            if isinstance(usage, dict) and usage:
                self._raw_usage.update(usage)
                if usage.get("input_tokens") is not None:
                    self._set_usage("prompt_tokens", usage.get("input_tokens"),
                                    "input_tokens")
                if usage.get("output_tokens") is not None:
                    self._set_usage("completion_tokens", usage.get("output_tokens"),
                                    "output_tokens")
                ind = usage.get("input_tokens_details")
                if isinstance(ind, dict) and ind.get("cached_tokens") is not None:
                    self._set_usage("cached_tokens", ind.get("cached_tokens"),
                                    "input_tokens_details.cached_tokens")
                outd = usage.get("output_tokens_details")
                if isinstance(outd, dict) and outd.get("reasoning_tokens") is not None:
                    self._set_usage("reasoning_tokens", outd.get("reasoning_tokens"),
                                    "output_tokens_details.reasoning_tokens")
            is_incomplete = (status == "incomplete"
                             or etype == "response.incomplete")
            if is_incomplete:
                self._finish_reason = self._finish_reason or "length"
            elif status == "failed":
                self._error = self._error or "response failed"
            else:
                self._finish_reason = self._finish_reason or "stop"
            self._terminal = status != "failed"
            for key in self._tool_order:
                entry = self._tool_map[key]
                if is_incomplete:
                    # Never invent "{}" arguments or mark truncated calls
                    # complete on an incomplete response.
                    if not entry.get("complete"):
                        entry["complete"] = False
                    continue
                if not entry["arguments_json"].strip():
                    entry["arguments_json"] = "{}"
                if entry["name"] and _valid_json_args(entry["arguments_json"]):
                    entry["complete"] = True
            return

    def _handle_anthropic_json(self, obj: Mapping[str, Any]) -> None:
        if obj.get("error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            self._error = str(err.get("message") or err.get("type") or "response error")
            return
        if obj.get("id"):
            self._response_id = str(obj["id"])
        content = obj.get("content")
        if isinstance(content, list):
            for idx, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "")
                if btype == "text":
                    if block.get("text"):
                        self._text.append(str(block["text"]))
                elif btype == "thinking":
                    if block.get("thinking"):
                        self._reasoning.append(str(block["thinking"]))
                    if block.get("signature"):
                        self._thought_signatures.append(str(block["signature"]))
                    if block.get("redacted_thinking"):
                        self._reasoning_items.append({
                            "type": "redacted_thinking",
                            "data": str(block["redacted_thinking"]),
                        })
                elif btype == "redacted_thinking":
                    data = block.get("data")
                    if data is None:
                        data = block.get("redacted_thinking")
                    self._reasoning_items.append({
                        "type": "redacted_thinking",
                        "data": str(data or ""),
                    })
                elif btype == "tool_use":
                    tc = {
                        "id": str(block.get("id") or ""),
                        "name": str(block.get("name") or ""),
                        "arguments_json": json.dumps(
                            block.get("input") if isinstance(block.get("input"), dict)
                            else {}, sort_keys=True),
                        "complete": True,
                        "index": idx,
                        "extra": {},
                    }
                    self._tool_map[idx] = tc
                    if idx not in self._tool_order:
                        self._tool_order.append(idx)
        stop = obj.get("stop_reason")
        if stop:
            self._finish_reason = _ANTHROPIC_STOP_MAP.get(str(stop), str(stop))
        elif not self._finish_reason:
            self._finish_reason = "stop"
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        self._merge_anthropic_usage(usage)
        self._terminal = True

    def _handle_openai_responses_json(self, obj: Mapping[str, Any]) -> None:
        if obj.get("error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            self._error = str(err.get("message") or err.get("code") or "response error")
            return
        rid = obj.get("id")
        if rid:
            self._response_id = str(rid)
        output = obj.get("output")
        if isinstance(output, list):
            for idx, item in enumerate(output):
                if not isinstance(item, dict):
                    continue
                itype = str(item.get("type") or "")
                if itype == "reasoning":
                    self._handle_openai_responses({
                        "type": "response.output_item.done",
                        "output_index": idx, "item": item,
                    })
                elif itype == "message":
                    parts = item.get("content")
                    if isinstance(parts, list):
                        for part in parts:
                            if isinstance(part, dict) and isinstance(part.get("text"), str):
                                self._text.append(part["text"])
                    elif isinstance(parts, str):
                        self._text.append(parts)
                elif itype == "function_call":
                    self._handle_openai_responses({
                        "type": "response.output_item.done",
                        "output_index": idx, "item": item,
                    })
        status = str(obj.get("status") or "completed")
        etype = ("response.failed" if status == "failed"
                 else "response.incomplete" if status == "incomplete"
                 else "response.completed")
        self._handle_openai_responses({"type": etype, "response": dict(obj)})

    # -- finalization ----------------------------------------------------
    def finish(self) -> None:
        self._dispatch()

    def mark_cancelled(self) -> None:
        self._dispatch()
        self._cancelled = True
        self._interrupted = True
        if not self._incomplete_reason:
            self._incomplete_reason = "cancelled"

    def mark_interrupted(self, reason: str = "connection closed before terminal event") -> None:
        self._dispatch()
        self._interrupted = True
        if not self._incomplete_reason:
            self._incomplete_reason = reason

    def build_parsed(self) -> ParsedStream:
        tool_calls = []
        for key in self._tool_order:
            entry = self._tool_map[key]
            tool_calls.append({
                "id": entry["id"],
                "name": entry["name"],
                "arguments_json": entry["arguments_json"],
                "complete": bool(entry["complete"]),
                "index": entry["index"],
                "extra": dict(entry.get("extra") or {}),
            })
        usage = UsageReceipt(
            prompt_tokens=self._usage.get("prompt_tokens"),
            completion_tokens=self._usage.get("completion_tokens"),
            cached_tokens=int(self._usage.get("cached_tokens") or 0),
            cache_write_tokens=int(self._usage.get("cache_write_tokens") or 0),
            reasoning_tokens=int(self._usage.get("reasoning_tokens") or 0),
            fields_seen=tuple(sorted(self._usage_fields)),
            raw=dict(self._raw_usage),
        )
        meta = dict(self._meta)
        if self._duplicates_skipped:
            meta["duplicate_events_skipped"] = self._duplicates_skipped
        return ParsedStream(
            protocol=self.protocol,
            path=self.path,
            text="".join(self._text),
            reasoning="".join(self._reasoning),
            tool_calls=tool_calls,
            finish_reason=self._finish_reason,
            usage=usage,
            response_id=self._response_id,
            terminal=self._terminal,
            interrupted=self._interrupted,
            cancelled=self._cancelled,
            incomplete_reason=self._incomplete_reason,
            event_ids=list(self._event_ids),
            seen_event_ids=list(self._seen_event_ids),
            resume_cursor=self._resume_cursor,
            thought_signatures=list(self._thought_signatures),
            reasoning_items=[dict(x) for x in self._reasoning_items],
            cache_controls=list(self._cache_controls),
            rate_limit_headers={},
            raw_event_count=self._raw_event_count,
            error=self._error,
            protocol_meta=meta,
        )


def parse_sse_lines(protocol: str, lines: Iterable[str], *, path: str = "",
                    seen_event_ids: Iterable[str] = ()) -> ParsedStream:
    acc = StreamAccumulator(protocol, path=path, seen_event_ids=seen_event_ids)
    acc.feed_sse_lines(lines)
    acc.finish()
    if not acc._terminal and not acc._cancelled:
        acc.mark_interrupted()
    return acc.build_parsed()


# ---------------------------------------------------------------------------
# Partial acceptance marker + stream merge
# ---------------------------------------------------------------------------

def _sha256_json(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PartialAcceptanceMarker:
    """What a client accepted before an interrupted/cancelled stream."""

    request_key: str
    idempotency_key: str
    protocol: str
    path: str
    accepted_chars: int
    accepted_text: str
    accepted_text_sha256: str
    reasoning_chars: int
    complete_tool_calls: list[dict] = field(default_factory=list)
    partial_tool_calls: list[dict] = field(default_factory=list)
    seen_event_ids: list[str] = field(default_factory=list)
    resume_cursor: str = ""
    finish_reason: str = ""
    usage: dict = field(default_factory=dict)
    interrupted_at: float = 0.0
    digest: str = ""

    @property
    def accepted_tool_call_ids(self) -> list[str]:
        return [str(c.get("id")) for c in self.complete_tool_calls if c.get("id")]

    def unsigned(self) -> dict:
        return {
            "request_key": self.request_key,
            "idempotency_key": self.idempotency_key,
            "protocol": self.protocol,
            "path": self.path,
            "accepted_chars": self.accepted_chars,
            "accepted_text": self.accepted_text,
            "accepted_text_sha256": self.accepted_text_sha256,
            "reasoning_chars": self.reasoning_chars,
            "complete_tool_calls": [dict(c) for c in self.complete_tool_calls],
            "partial_tool_calls": [dict(c) for c in self.partial_tool_calls],
            "seen_event_ids": list(self.seen_event_ids),
            "resume_cursor": self.resume_cursor,
            "finish_reason": self.finish_reason,
            "usage": dict(self.usage),
            "interrupted_at": self.interrupted_at,
        }

    def validate(self) -> "PartialAcceptanceMarker":
        """Verify digest, text hash and length against current fields."""
        if not isinstance(self.accepted_text, str):
            raise ValueError("partial acceptance marker accepted_text must be str")
        text = self.accepted_text
        actual_chars = len(text)
        if int(self.accepted_chars) != actual_chars:
            raise ValueError(
                "partial acceptance marker accepted_chars mismatch: "
                f"{self.accepted_chars} != {actual_chars}")
        expected_text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if self.accepted_text_sha256 != expected_text_hash:
            raise ValueError("partial acceptance marker accepted_text_sha256 mismatch")
        digest = self.digest
        if not isinstance(digest, str) or len(digest) != 64 or any(
                c not in "0123456789abcdef" for c in digest):
            raise ValueError(
                "partial acceptance marker missing or invalid digest")
        expected_digest = _sha256_json(self.unsigned())
        if digest != expected_digest:
            raise ValueError("partial acceptance marker digest mismatch")
        return self

    def to_dict(self) -> dict:
        self.validate()
        data = self.unsigned()
        data["digest"] = self.digest
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PartialAcceptanceMarker":
        if not isinstance(data, Mapping):
            raise ValueError("partial acceptance marker must be an object")
        digest = data.get("digest")
        if not isinstance(digest, str) or not digest.strip():
            raise ValueError("partial acceptance marker missing digest")
        marker = cls(
            request_key=str(data.get("request_key") or ""),
            idempotency_key=str(data.get("idempotency_key") or ""),
            protocol=str(data.get("protocol") or ""),
            path=str(data.get("path") or ""),
            accepted_chars=int(data.get("accepted_chars") or 0),
            accepted_text=str(data.get("accepted_text") or ""),
            accepted_text_sha256=str(data.get("accepted_text_sha256") or ""),
            reasoning_chars=int(data.get("reasoning_chars") or 0),
            complete_tool_calls=[dict(c) for c in data.get("complete_tool_calls") or []],
            partial_tool_calls=[dict(c) for c in data.get("partial_tool_calls") or []],
            seen_event_ids=[str(x) for x in data.get("seen_event_ids") or []],
            resume_cursor=str(data.get("resume_cursor") or ""),
            finish_reason=str(data.get("finish_reason") or ""),
            usage=dict(data.get("usage") or {}),
            interrupted_at=float(data.get("interrupted_at") or 0.0),
            digest=digest.strip(),
        )
        marker.validate()
        return marker


def make_partial_marker(parsed: ParsedStream, *, request_key: str,
                        idempotency_key: str = "") -> PartialAcceptanceMarker:
    unsigned = {
        "request_key": request_key,
        "idempotency_key": idempotency_key,
        "protocol": parsed.protocol,
        "path": parsed.path,
        "accepted_chars": len(parsed.text),
        "accepted_text": parsed.text,
        "accepted_text_sha256": hashlib.sha256(
            parsed.text.encode("utf-8")).hexdigest(),
        "reasoning_chars": len(parsed.reasoning),
        "complete_tool_calls": parsed.complete_tool_calls(),
        "partial_tool_calls": parsed.partial_tool_calls(),
        "seen_event_ids": list(parsed.seen_event_ids),
        "resume_cursor": parsed.resume_cursor,
        "finish_reason": parsed.finish_reason,
        "usage": parsed.usage.to_dict(),
        "interrupted_at": time.time(),
    }
    marker = PartialAcceptanceMarker(
        digest=_sha256_json(unsigned), **unsigned)
    return marker.validate()


def encode_marker_header(marker: PartialAcceptanceMarker) -> str:
    payload = marker.to_dict()
    raw = json.dumps(payload, sort_keys=True,
                     separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_marker_header(value: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(str(value or "").encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("marker header is not an object")
        marker = PartialAcceptanceMarker.from_dict(data)
        return marker.to_dict()
    except Exception as exc:
        raise ValueError(f"invalid partial acceptance marker header: {exc}") from exc


def build_continuation_headers(marker: PartialAcceptanceMarker) -> dict[str, str]:
    """Headers that make a compatibility reconnect explicit, not blind replay."""
    return {
        "X-Pedacito-Request-Key": marker.request_key,
        "X-Pedacito-Partial-Acceptance": encode_marker_header(marker),
    }


def build_resume_headers(marker: PartialAcceptanceMarker) -> dict[str, str]:
    """Headers carrying a native opaque resume cursor + partial acknowledgment."""
    if not marker.resume_cursor:
        raise BlindReplayRefused(
            "native resume requested without an opaque resume cursor")
    headers = build_continuation_headers(marker)
    headers["X-Pedacito-Resume-Cursor"] = marker.resume_cursor
    return headers


def merge_parsed(prior: ParsedStream, new: ParsedStream) -> ParsedStream:
    """Merge a reconnected/continued stream into the prior accepted state.

    Duplicate text/reasoning prefixes (a server replaying from the start)
    are collapsed instead of emitted twice; tool calls merge by call id (or
    index) and prefer the complete record.  No effect is executed here.
    """
    def _merge_text(a: str, b: str) -> str:
        if not b:
            return a
        if not a:
            return b
        if b.startswith(a):
            return b
        if a.startswith(b):
            return a
        return a + b

    text = _merge_text(prior.text, new.text)
    reasoning = _merge_text(prior.reasoning, new.reasoning)

    calls: list[dict] = [copy.deepcopy(c) for c in prior.tool_calls]
    by_id: dict[str, int] = {}
    noid_by_idx: dict[Any, int] = {}
    used_indices: set[Any] = set()
    max_index = -1
    for i, c in enumerate(calls):
        cid = str(c.get("id") or "")
        if cid:
            by_id[cid] = i
        else:
            noid_by_idx[c.get("index", i)] = i
        idx = c.get("index", i)
        used_indices.add(idx)
        if isinstance(idx, int) and idx > max_index:
            max_index = idx

    def _track_index(idx: Any) -> None:
        nonlocal max_index
        used_indices.add(idx)
        if isinstance(idx, int) and idx > max_index:
            max_index = idx

    def _next_unique_index(preferred: Any) -> Any:
        nonlocal max_index
        nxt = max_index + 1 if max_index >= 0 else 0
        while nxt in used_indices:
            nxt += 1
        _track_index(nxt)
        return nxt

    def _merge_call_into(old: dict, new_c: dict, cid: str) -> None:
        args_old = str(old.get("arguments_json") or "")
        args_new = str(new_c.get("arguments_json") or "")
        if old.get("complete") and not new_c.get("complete"):
            merged_args = args_old
        elif not args_new:
            merged_args = args_old
        elif not args_old:
            merged_args = args_new
        elif args_new.startswith(args_old):
            merged_args = args_new
        elif args_old.startswith(args_new):
            merged_args = args_old
        else:
            merged_args = args_old + args_new
        complete = bool(old.get("complete") or new_c.get("complete"))
        if merged_args.strip() and _valid_json_args(merged_args) and (
                complete or new.terminal):
            complete = True
        extra = dict(old.get("extra") or {})
        extra.update(new_c.get("extra") or {})
        old.update({
            "id": str(old.get("id") or cid),
            "name": str(old.get("name") or new_c.get("name") or ""),
            "arguments_json": merged_args,
            "complete": complete,
            "extra": extra,
        })

    def _same_noid_call(old: dict, new_c: dict) -> bool:
        old_args = str(old.get("arguments_json") or "")
        new_args = str(new_c.get("arguments_json") or "")
        if not old.get("complete"):
            if not old_args or not new_args:
                return True
            if new_args.startswith(old_args) or old_args.startswith(new_args):
                return True
            if new_c.get("complete") and _valid_json_args(old_args + new_args):
                return True
            return False
        # Both complete and no provider id: only an exact same-action replay
        # is the same call.  A distinct Gemini continuation call must NOT be
        # merged by its local index.
        return (old.get("name") == new_c.get("name")
                and _canonical_args(old_args) == _canonical_args(new_args))

    for new_c in new.tool_calls:
        cid = str(new_c.get("id") or "")
        pos = None
        if cid:
            if cid in by_id:
                pos = by_id[cid]
            else:
                merged_c = copy.deepcopy(new_c)
                preferred = new_c.get("index", len(calls))
                if preferred in used_indices:
                    merged_c["index"] = _next_unique_index(preferred)
                else:
                    _track_index(preferred)
                calls.append(merged_c)
                by_id[cid] = len(calls) - 1
                continue
        else:
            idx = new_c.get("index")
            if idx in noid_by_idx:
                candidate = calls[noid_by_idx[idx]]
                if _same_noid_call(candidate, new_c):
                    pos = noid_by_idx[idx]
            if pos is None:
                merged_c = copy.deepcopy(new_c)
                preferred = idx if idx is not None else len(calls)
                if preferred in used_indices or preferred in noid_by_idx:
                    new_idx = _next_unique_index(preferred)
                else:
                    _track_index(preferred)
                    new_idx = preferred
                merged_c["index"] = new_idx
                calls.append(merged_c)
                noid_by_idx[new_idx] = len(calls) - 1
                continue
        _merge_call_into(calls[pos], new_c, cid)

    usage = new.usage if new.usage.resolved or not prior.usage.resolved else prior.usage
    if usage is prior.usage and new.usage.fields_seen:
        # Preserve newly observed cache fields even when only final usage is
        # resolved; keep prior resolved values and fill missing fields.
        usage = UsageReceipt(
            prompt_tokens=prior.usage.prompt_tokens if prior.usage.prompt_tokens is not None else new.usage.prompt_tokens,
            completion_tokens=prior.usage.completion_tokens if prior.usage.completion_tokens is not None else new.usage.completion_tokens,
            cached_tokens=max(prior.usage.cached_tokens, new.usage.cached_tokens),
            cache_write_tokens=max(prior.usage.cache_write_tokens, new.usage.cache_write_tokens),
            reasoning_tokens=max(prior.usage.reasoning_tokens, new.usage.reasoning_tokens),
            fields_seen=tuple(sorted(set(prior.usage.fields_seen) | set(new.usage.fields_seen))),
            raw={**dict(prior.usage.raw), **dict(new.usage.raw)},
        )

    sigs = list(prior.thought_signatures)
    for s in new.thought_signatures:
        if s not in sigs:
            sigs.append(s)
    ritems = [dict(x) for x in prior.reasoning_items]
    existing_ritems = {_sha256_json(x) for x in ritems}
    for item in new.reasoning_items:
        h = _sha256_json(item)
        if h not in existing_ritems:
            ritems.append(dict(item))
            existing_ritems.add(h)
    seen = list(prior.seen_event_ids)
    for eid in new.seen_event_ids:
        if eid not in seen:
            seen.append(eid)
    meta = dict(prior.protocol_meta)
    meta.update(new.protocol_meta)
    return ParsedStream(
        protocol=prior.protocol,
        path=prior.path or new.path,
        text=text,
        reasoning=reasoning,
        tool_calls=calls,
        finish_reason=new.finish_reason or prior.finish_reason,
        usage=usage,
        response_id=new.response_id or prior.response_id,
        terminal=prior.terminal or new.terminal,
        interrupted=not (prior.terminal or new.terminal),
        cancelled=prior.cancelled or new.cancelled,
        incomplete_reason=new.incomplete_reason or prior.incomplete_reason,
        event_ids=[*prior.event_ids, *[x for x in new.event_ids if x not in prior.event_ids]],
        seen_event_ids=seen,
        resume_cursor=new.resume_cursor or prior.resume_cursor,
        thought_signatures=sigs,
        reasoning_items=ritems,
        cache_controls=[*prior.cache_controls, *new.cache_controls],
        rate_limit_headers={**prior.rate_limit_headers, **new.rate_limit_headers},
        raw_event_count=prior.raw_event_count + new.raw_event_count,
        error=new.error or prior.error,
        protocol_meta=meta,
    )


# ---------------------------------------------------------------------------
# Durable committed-effect ledger (duplicate-write guard)
# ---------------------------------------------------------------------------

class EffectError(RuntimeError):
    pass


class EffectConflictError(EffectError):
    """The same effect key was reused for different tool arguments."""


class EffectUncertainError(EffectError):
    """A prior attempt is pending/uncertain; replaying could duplicate a write."""


class LedgerCorruptError(EffectError):
    """An existing committed-effect ledger could not be read or parsed."""


@dataclass
class EffectReceipt:
    effect_key: str
    fingerprint: str
    state: str  # pending | committed | uncertain
    result: Any = None
    metadata: dict = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0
    duplicate: bool = False
    error: str = ""

    def to_dict(self, *, include_duplicate: bool = True) -> dict:
        out = {
            "effect_key": self.effect_key,
            "fingerprint": self.fingerprint,
            "state": self.state,
            "result": self.result,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "error": self.error,
        }
        if include_duplicate:
            out["duplicate"] = self.duplicate
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EffectReceipt":
        return cls(
            effect_key=str(data.get("effect_key") or ""),
            fingerprint=str(data.get("fingerprint") or ""),
            state=str(data.get("state") or "uncertain"),
            result=data.get("result"),
            metadata=dict(data.get("metadata") or {}),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            duplicate=bool(data.get("duplicate")),
            error=str(data.get("error") or ""),
        )


def _json_safe_result(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return {"repr": repr(value)}


def call_effect_key(request_key: str, call: Mapping[str, Any],
                    *, index: int = 0) -> str:
    """Stable effect key for one logical request + tool call.

    Uses the provider call id when present; protocols without call ids
    (notably Gemini GenerateContent) fall back to index + name + canonical
    arguments so a replayed call still maps to the same effect key.
    """
    cid = str(call.get("id") or "").strip()
    name = str(call.get("name") or "").strip()
    args = _canonical_args(str(call.get("arguments_json") or ""))
    args_digest = hashlib.sha256(args.encode("utf-8")).hexdigest()
    rk = str(request_key or "request")
    if cid:
        material = f"id|{rk}|{cid}"
    else:
        idx = call.get("index", index)
        material = f"noid|{rk}|{idx}|{name}|{args_digest}"
    return "eff_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def call_fingerprint(call: Mapping[str, Any]) -> str:
    payload = {
        "id": str(call.get("id") or ""),
        "name": str(call.get("name") or ""),
        "arguments": _canonical_args(str(call.get("arguments_json") or "")),
    }
    return _sha256_json(payload)


class CommittedEffectLedger:
    """Atomic, restart-safe ledger of committed side effects.

    The ledger persists a pending marker before executing an effect, then a
    committed receipt.  If the process dies while pending (or the effect
    raises), the entry becomes ``uncertain`` and is never auto-replayed:
    callers must reconcile rather than risk a duplicate write.
    """

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._entries: dict[str, EffectReceipt] = {}
        if self.path is not None:
            try:
                self.path.stat()
            except FileNotFoundError:
                return
            except OSError as exc:
                raise LedgerCorruptError(
                    f"cannot access effect ledger {self.path}: {exc}") from exc
            self._load()

    def _load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # The file genuinely did not exist yet.
            return
        except (OSError, UnicodeError) as exc:
            raise LedgerCorruptError(
                f"cannot read effect ledger {self.path}: {exc}") from exc
        try:
            data = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise LedgerCorruptError(
                f"corrupt effect ledger {self.path}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(
                data.get("entries"), dict):
            raise LedgerCorruptError(
                f"corrupt effect ledger {self.path}: expected object with entries mapping")
        entries = data["entries"]
        loaded: dict[str, EffectReceipt] = {}
        for key, raw in entries.items():
            if not isinstance(raw, dict):
                raise LedgerCorruptError(
                    f"corrupt effect ledger {self.path}: entry {key!r} is not an object")
            try:
                loaded[str(key)] = EffectReceipt.from_dict(raw)
            except (TypeError, ValueError) as exc:
                raise LedgerCorruptError(
                    f"corrupt effect ledger {self.path}: entry {key!r}: {exc}") from exc
        self._entries = loaded

    def _persist(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": VERSION,
            "entries": {
                key: receipt.to_dict(include_duplicate=False)
                for key, receipt in sorted(self._entries.items())
            },
        }
        raw = json.dumps(payload, sort_keys=True, indent=1,
                         ensure_ascii=True).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".effects-", suffix=".tmp",
                                   dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass

    def get(self, effect_key: str) -> EffectReceipt | None:
        with self._lock:
            rec = self._entries.get(effect_key)
            return replace(rec) if rec is not None else None

    def entries(self) -> list[dict]:
        with self._lock:
            return [rec.to_dict() for rec in self._entries.values()]

    def apply_once(self, effect_key: str, fn: Callable[[], Any], *,
                   fingerprint: str = "",
                   metadata: Mapping[str, Any] | None = None) -> EffectReceipt:
        """Execute ``fn`` at most once for ``effect_key``.

        Existing committed entries return the stored receipt with
        ``duplicate=True`` and do not call ``fn``.  A fingerprint mismatch
        raises :class:`EffectConflictError`; pending/uncertain entries raise
        :class:`EffectUncertainError` instead of risking a duplicate write.
        """
        now = time.time()
        if self.path is not None:
            from . import billing as _billing
            lock_cm = _billing._exclusive_file_lock(
                self.path.with_suffix(self.path.suffix + ".lock"))
        else:
            lock_cm = contextlib.nullcontext()
        with self._lock:
            with lock_cm:
                # Cross-process exclusion: reload durable state under the
                # exclusive file lock before deciding whether to execute, so
                # two processes cannot both execute the same effect key.
                if self.path is not None:
                    self._load()
                existing = self._entries.get(effect_key)
                if existing is not None:
                    if fingerprint and existing.fingerprint and \
                            existing.fingerprint != fingerprint:
                        raise EffectConflictError(
                            f"effect conflict for {effect_key}: same key, different action")
                    if existing.state == "committed":
                        return replace(existing, duplicate=True)
                    raise EffectUncertainError(
                        f"effect {effect_key} is {existing.state}; reconcile before retrying")
                pending = EffectReceipt(
                    effect_key=effect_key,
                    fingerprint=fingerprint,
                    state="pending",
                    metadata=dict(metadata or {}),
                    created_at=now,
                    updated_at=now,
                )
                self._entries[effect_key] = pending
                self._persist()
                try:
                    result = fn()
                except BaseException as exc:
                    pending.state = "uncertain"
                    pending.error = f"{type(exc).__name__}: {exc}"
                    pending.updated_at = time.time()
                    self._persist()
                    raise
                pending.state = "committed"
                pending.result = _json_safe_result(result)
                pending.updated_at = time.time()
                self._persist()
                return replace(pending)


def apply_tool_effects(parsed: ParsedStream, *, request_key: str,
                       ledger: CommittedEffectLedger,
                       executor: Callable[[dict], Any] | None) -> list[dict]:
    """Apply only complete tool calls, guarded by the committed-effect ledger.

    Partial/incomplete tool calls (interrupted arguments) are never executed.
    A duplicate call replayed by a reconnect resolves to the recorded receipt
    and is not passed to ``executor`` again.
    """
    effects: list[dict] = []
    for index, call in enumerate(parsed.tool_calls):
        if not call.get("complete"):
            effects.append({
                "effect_key": "",
                "call_id": str(call.get("id") or ""),
                "name": str(call.get("name") or ""),
                "status": "deferred_incomplete",
                "duplicate": False,
                "result": None,
            })
            continue
        if not call.get("name"):
            effects.append({
                "effect_key": "",
                "call_id": str(call.get("id") or ""),
                "name": "",
                "status": "refused_malformed",
                "duplicate": False,
                "result": None,
            })
            continue
        args_raw = str(call.get("arguments_json") or "")
        if not _valid_json_args(args_raw):
            effects.append({
                "effect_key": "",
                "call_id": str(call.get("id") or ""),
                "name": str(call.get("name") or ""),
                "status": "refused_invalid_json",
                "duplicate": False,
                "result": None,
            })
            continue
        key = call_effect_key(request_key, call, index=index)
        fp = call_fingerprint(call)
        if executor is None:
            effects.append({
                "effect_key": key,
                "call_id": str(call.get("id") or ""),
                "name": str(call.get("name") or ""),
                "status": "planned_not_executed",
                "duplicate": False,
                "result": None,
            })
            continue
        try:
            receipt = ledger.apply_once(
                key, lambda c=call: executor(c), fingerprint=fp,
                metadata={
                    "request_key": request_key,
                    "call_id": str(call.get("id") or ""),
                    "name": str(call.get("name") or ""),
                    "arguments_sha256": hashlib.sha256(
                        _canonical_args(args_raw).encode("utf-8")).hexdigest(),
                },
            )
        except EffectConflictError as exc:
            effects.append({
                "effect_key": key,
                "call_id": str(call.get("id") or ""),
                "name": str(call.get("name") or ""),
                "status": "conflict",
                "duplicate": False,
                "result": None,
                "error": str(exc),
            })
            continue
        except EffectUncertainError as exc:
            effects.append({
                "effect_key": key,
                "call_id": str(call.get("id") or ""),
                "name": str(call.get("name") or ""),
                "status": "uncertain",
                "duplicate": False,
                "result": None,
                "error": str(exc),
            })
            continue
        effects.append({
            "effect_key": key,
            "call_id": receipt.metadata.get("call_id", str(call.get("id") or "")),
            "name": receipt.metadata.get("name", str(call.get("name") or "")),
            "status": "committed",
            "duplicate": bool(receipt.duplicate),
            "result": receipt.result,
        })
    return effects


# ---------------------------------------------------------------------------
# Loopback SSE client + reconnect/recovery contract
# ---------------------------------------------------------------------------

def _is_loopback_host(host: str) -> bool:
    raw = str(host or "").strip().strip("[]").lower()
    if raw in ("localhost", "127.0.0.1", "::1", "0:0:0:0:0:0:0:1"):
        return True
    try:
        import ipaddress
        return ipaddress.ip_address(raw).is_loopback
    except ValueError:
        return False


def parse_retry_after(value: Any, *, now: datetime | None = None) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ref = now or datetime.now(timezone.utc)
    return max(0.0, (dt - ref).total_seconds())


def _rate_limit_headers(headers: Mapping[str, str]) -> dict:
    out = {}
    for k, v in headers.items():
        low = str(k).lower()
        if low.startswith("x-ratelimit") or low in (
                "retry-after", "ratelimit-limit", "ratelimit-remaining",
                "ratelimit-reset"):
            out[low] = str(v)
    return out


@dataclass
class HttpStreamResult:
    status_code: int
    headers: dict = field(default_factory=dict)
    parsed: ParsedStream | None = None
    interrupted: bool = False
    cancelled: bool = False
    rate_limited: bool = False
    retry_after_s: float | None = None
    error: str = ""
    marker: PartialAcceptanceMarker | None = None
    request_headers: dict = field(default_factory=dict)
    used_partial_marker: bool = False
    used_resume_cursor: str = ""


def _safe_sent_headers(headers: Mapping[str, str]) -> dict:
    redacted = {"authorization", "x-api-key", "x-goog-api-key", "api-key"}
    return {
        str(k): ("<redacted>" if str(k).lower() in redacted else str(v))
        for k, v in headers.items()
    }


def _parse_error_body(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace")[:400]
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            return str(err.get("message") or err.get("code") or text)[:300]
    except (TypeError, ValueError):
        pass
    return text[:300]


def post_stream_sse(
    url: str,
    payload: dict,
    *,
    protocol: str = "openai_chat",
    path: str = "",
    request_key: str = "",
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
    cancel_check: Callable[[], bool] | None = None,
    on_event: Callable[[StreamAccumulator], None] | None = None,
    idempotency_key: str | None = None,
    resume_cursor: str | None = None,
    partial_marker: PartialAcceptanceMarker | dict | None = None,
    prior: ParsedStream | None = None,
    seen_event_ids: Iterable[str] = (),
    allow_hosted: bool = False,
    liability_usd: float = 0.0,
    max_liability_usd: float = MAX_LIABILITY_USD,
) -> HttpStreamResult:
    """POST one SSE stream (or loopback fixture) and parse it.

    Hosted URLs are refused unless ``allow_hosted=True`` and a positive
    ``liability_usd`` no greater than ``min(max_liability_usd, 2.0)`` is
    reserved.  ``$2.00`` (:data:`MAX_LIABILITY_USD`) is a hard per-call safety
    ceiling and is not raised by a caller-supplied larger cap.  This is a
    fail-closed guard against accidental live calls.
    """
    parsed_url = urlsplit(str(url or ""))
    host = parsed_url.hostname or ""
    if parsed_url.scheme not in ("http", "https") or not host:
        raise ValueError(f"unsupported SSE URL: {url!r}")
    if not _is_loopback_host(host):
        if not allow_hosted:
            raise HostedCallRefused(
                f"hosted call to {host} refused: WP-9610 qualification uses "
                "loopback/sanitized fixtures only",
                reason="hosted_call_refused",
            )
        try:
            liability_val = float(liability_usd)
            max_cap_val = float(max_liability_usd)
        except (TypeError, ValueError) as exc:
            raise LiabilityExceeded(
                f"invalid liability reservation: {liability_usd!r}",
                reason="liability_invalid",
            ) from exc
        if not math.isfinite(liability_val) or not math.isfinite(max_cap_val):
            raise LiabilityExceeded(
                "liability reservation and cap must be finite numbers",
                reason="liability_non_finite",
            )
        cap = min(max_cap_val, MAX_LIABILITY_USD)
        if liability_val <= 0.0:
            raise LiabilityExceeded(
                "a hosted qualification call requires a positive liability reservation",
                reason="liability_reservation_missing",
            )
        if liability_val > cap + 1e-9:
            # R13-F4: make the hard $2.00 safety ceiling explicit; a caller
            # cannot silently raise it with a larger configured cap.
            hard_note = (
                f" (hard per-call safety ceiling ${MAX_LIABILITY_USD:.2f}; "
                f"requested cap ${max_cap_val:.2f} cannot raise it)"
                if abs(cap - MAX_LIABILITY_USD) <= 1e-9 else ""
            )
            raise LiabilityExceeded(
                f"liability reservation ${liability_val:.2f} exceeds cap "
                f"${cap:.2f}{hard_note}",
                reason="liability_cap_exceeded",
            )

    marker_obj: PartialAcceptanceMarker | None = None
    if isinstance(partial_marker, PartialAcceptanceMarker):
        marker_obj = partial_marker.validate()
    elif isinstance(partial_marker, Mapping):
        marker_obj = PartialAcceptanceMarker.from_dict(partial_marker)

    req_headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    for k, v in (headers or {}).items():
        req_headers[str(k)] = str(v)
    if idempotency_key:
        req_headers["Idempotency-Key"] = str(idempotency_key)
    if marker_obj is not None:
        req_headers.update(build_continuation_headers(marker_obj))
    if resume_cursor:
        req_headers["X-Pedacito-Resume-Cursor"] = str(resume_cursor)

    body = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
    target = parsed_url.path or "/"
    if parsed_url.query:
        target += "?" + parsed_url.query
    conn: http.client.HTTPConnection
    if parsed_url.scheme == "https":
        conn = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)

    seed_calls: list[dict] = []
    if prior is not None:
        seed_calls.extend(dict(c) for c in prior.tool_calls if not c.get("complete"))
    if marker_obj is not None:
        seed_calls.extend(dict(c) for c in marker_obj.partial_tool_calls)
    acc = StreamAccumulator(
        protocol, path=path, seen_event_ids=seen_event_ids,
        prior_tool_calls=seed_calls)
    result = HttpStreamResult(
        status_code=0,
        parsed=None,
        request_headers=_safe_sent_headers(req_headers),
        used_partial_marker=marker_obj is not None,
        used_resume_cursor=str(resume_cursor or ""),
    )
    try:
        conn.request("POST", target, body=body, headers=req_headers)
        resp = conn.getresponse()
        result.status_code = int(resp.status)
        result.headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
        result.rate_limited = result.status_code == 429
        result.retry_after_s = parse_retry_after(
            result.headers.get("retry-after"))
        acc._meta["rate_limit_headers"] = _rate_limit_headers(result.headers)
        if result.status_code >= 400:
            raw = resp.read(2048)
            result.error = _parse_error_body(raw)
            acc._meta["http_status"] = result.status_code
            if result.status_code == 429:
                acc._meta["rate_limited"] = True
                acc._meta["retry_after_s"] = result.retry_after_s
            result.parsed = acc.build_parsed()
            result.parsed.rate_limit_headers = _rate_limit_headers(result.headers)
            return result
        ctype = result.headers.get("content-type", "").split(";")[0].strip().lower()
        json_body_used = False
        if ctype == "application/json":
            json_body_used = True
            raw = resp.read()
            acc._meta["json_body_bytes"] = len(raw)
            try:
                body_obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                acc._meta["json_parse_error"] = type(exc).__name__
                acc._error = f"invalid JSON response body: {exc}"
                result.error = acc._error
            else:
                if isinstance(body_obj, dict):
                    acc.feed_json_body(body_obj)
                else:
                    acc._meta["json_parse_error"] = "non_object"
                    acc._error = "JSON response body must be an object"
                    result.error = acc._error
        if not json_body_used:
            while True:
                if cancel_check is not None and cancel_check():
                    acc.mark_cancelled()
                    result.cancelled = True
                    break
                try:
                    raw_line = resp.readline()
                except (http.client.HTTPException, OSError, socket.timeout) as exc:
                    acc.mark_interrupted(
                        f"connection error: {type(exc).__name__}")
                    result.error = f"{type(exc).__name__}: {exc}"
                    break
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                acc.feed_sse_line(line)
                if on_event is not None:
                    on_event(acc)
                if cancel_check is not None and cancel_check():
                    acc.mark_cancelled()
                    result.cancelled = True
                    break
        acc.finish()
        if not acc._terminal and not acc._cancelled:
            acc.mark_interrupted(
                "stream ended before terminal event"
                if not acc._error else acc._error)
        parsed = acc.build_parsed()
        parsed.rate_limit_headers = _rate_limit_headers(result.headers)
        parsed.path = path or parsed.path
        result.parsed = parsed
        result.interrupted = bool(parsed.interrupted and not parsed.terminal)
        result.cancelled = bool(parsed.cancelled)
        if result.interrupted or result.cancelled:
            result.marker = make_partial_marker(
                parsed, request_key=request_key,
                idempotency_key=str(idempotency_key or ""))
            parsed.path = path or parsed.path
        return result
    except (http.client.HTTPException, OSError, socket.timeout) as exc:
        acc.mark_interrupted(f"connection error: {type(exc).__name__}")
        parsed = acc.build_parsed()
        result.parsed = parsed
        result.interrupted = not parsed.terminal
        result.cancelled = parsed.cancelled
        result.error = result.error or f"{type(exc).__name__}: {exc}"
        if result.interrupted or result.cancelled:
            result.marker = make_partial_marker(
                parsed, request_key=request_key,
                idempotency_key=str(idempotency_key or ""))
        return result
    finally:
        try:
            conn.close()
        except Exception:
            pass


@dataclass
class RecoveryOutcome:
    parsed: ParsedStream
    status: str  # complete | cancelled | rate_limited | interrupted | error | refused
    attempts: int = 0
    reconnected: bool = False
    mode: str = "none"  # none | resume_cursor | continuation | refused
    billing_status: str = "unknown"
    billing_detail: str = ""
    marker: PartialAcceptanceMarker | None = None
    effects: list[dict] = field(default_factory=list)
    results: list[HttpStreamResult] = field(default_factory=list)
    refusal: str = ""

    def to_dict(self, *, include_text: bool = True) -> dict:
        return {
            "status": self.status,
            "attempts": self.attempts,
            "reconnected": self.reconnected,
            "mode": self.mode,
            "billing_status": self.billing_status,
            "billing_detail": self.billing_detail,
            "marker": self.marker.to_dict() if self.marker else None,
            "effects": list(self.effects),
            "refusal": self.refusal,
            "parsed": self.parsed.to_dict(include_text=include_text),
            "requests": [
                {
                    "status_code": r.status_code,
                    "rate_limited": r.rate_limited,
                    "retry_after_s": r.retry_after_s,
                    "used_partial_marker": r.used_partial_marker,
                    "used_resume_cursor": r.used_resume_cursor,
                    "headers": dict(r.request_headers),
                }
                for r in self.results
            ],
        }


def _derive_idempotency_key(request_key: str) -> str:
    digest = hashlib.sha256(str(request_key).encode("utf-8")).hexdigest()[:32]
    return f"pdc-{digest}"


def _billing_for_outcome(parsed: ParsedStream, *, interrupted_attempt: bool,
                         idempotency_supported: bool) -> tuple[str, str]:
    if not parsed.usage.resolved:
        return "unresolved", parsed.usage.unresolved_reason or "missing usage receipt"
    if interrupted_attempt and not idempotency_supported:
        return (
            "unresolved",
            "usage receipt present, but the endpoint has no confirmed "
            "idempotency support; a reconnect/continuation may be billed twice",
        )
    return "resolved", "usage receipt covers prompt/completion/cache fields"


def stream_with_recovery(
    url: str,
    payload: dict,
    *,
    protocol: str = "openai_chat",
    path: str = "",
    request_key: str,
    idempotency_key: str | None = None,
    idempotency_supported: bool = False,
    stream_resume: bool = False,
    allow_continuation: bool = True,
    max_reconnects: int = 1,
    ledger: CommittedEffectLedger | None = None,
    executor: Callable[[dict], Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
    cancel_check: Callable[[], bool] | None = None,
    on_event: Callable[[StreamAccumulator], None] | None = None,
    allow_hosted: bool = False,
    liability_usd: float = 0.0,
    max_liability_usd: float = MAX_LIABILITY_USD,
) -> RecoveryOutcome:
    """Stream a request and recover an interrupted response safely.

    Recovery rules:

    * Complete stream: apply complete tool calls through ``ledger`` once.
    * Cancelled or rate-limited: never reconnect; keep accepted partial and
      report billing honestly.
    * Interrupted with a native resume cursor: reconnect with the opaque
      cursor + partial marker + reused idempotency key, skipping duplicate
      SSE event ids.
    * Interrupted without a resume cursor: never resend the untouched
      original request.  With ``allow_continuation`` an explicit
      partial-acceptance marker is sent (and client text/tool merging plus
      the committed-effect ledger prevent duplicate output/writes).  With
      continuation disabled the reconnect is refused.
    * Reuse of the same request key and idempotency key across attempts;
      a provider without confirmed idempotency gets unresolved billing even
      when a usage receipt arrives.
    """
    if not str(request_key or "").strip():
        raise ValueError("request_key is required for recovery/idempotency")
    local_key = str(idempotency_key or _derive_idempotency_key(request_key))
    server_key = local_key if idempotency_supported else None

    results: list[HttpStreamResult] = []
    first = post_stream_sse(
        url, payload, protocol=protocol, path=path, request_key=request_key,
        headers=headers, timeout=timeout, cancel_check=cancel_check,
        on_event=on_event, idempotency_key=server_key,
        allow_hosted=allow_hosted, liability_usd=liability_usd,
        max_liability_usd=max_liability_usd,
    )
    results.append(first)
    parsed = first.parsed or ParsedStream(protocol=protocol, path=path)
    attempts = 1

    if first.cancelled or parsed.cancelled:
        return RecoveryOutcome(
            parsed=parsed, status="cancelled", attempts=attempts,
            mode="none", billing_status="unresolved",
            billing_detail="cancelled stream has no complete usage settlement",
            marker=first.marker, results=results,
        )
    if first.rate_limited:
        return RecoveryOutcome(
            parsed=parsed, status="rate_limited", attempts=attempts,
            mode="none", billing_status="unresolved",
            billing_detail=(
                f"HTTP 429 rate limited; retry_after={first.retry_after_s}; "
                "no usage receipt"),
            marker=first.marker, results=results,
        )
    if first.status_code >= 400:
        return RecoveryOutcome(
            parsed=parsed, status="error", attempts=attempts, mode="none",
            billing_status="unresolved",
            billing_detail=f"HTTP {first.status_code}: {first.error}",
            marker=first.marker, results=results,
        )
    if parsed.error and not first.interrupted:
        return RecoveryOutcome(
            parsed=parsed, status="error", attempts=attempts, mode="none",
            billing_status="unresolved",
            billing_detail=f"stream error payload: {parsed.error}",
            marker=first.marker, results=results,
        )
    if not first.interrupted and parsed.terminal and not parsed.error:
        effects: list[dict] = []
        if ledger is not None:
            effects = apply_tool_effects(
                parsed, request_key=request_key, ledger=ledger, executor=executor)
        billing_status, billing_detail = _billing_for_outcome(
            parsed, interrupted_attempt=False,
            idempotency_supported=idempotency_supported)
        return RecoveryOutcome(
            parsed=parsed, status="complete", attempts=attempts, mode="none",
            billing_status=billing_status, billing_detail=billing_detail,
            marker=None, effects=effects, results=results,
        )

    # Interrupted stream.  Commit any already-complete tool calls exactly once
    # before deciding how to reconnect.
    effects: list[dict] = []
    if ledger is not None:
        effects = apply_tool_effects(
            parsed, request_key=request_key, ledger=ledger, executor=executor)

    marker = first.marker or make_partial_marker(
        parsed, request_key=request_key, idempotency_key=local_key)
    mode = "none"
    reconnects = 0
    refused = ""
    while reconnects < max(0, int(max_reconnects)):
        if stream_resume and marker.resume_cursor:
            mode = "resume_cursor"
            send_headers = dict(headers or {})
            send_headers.update(build_resume_headers(marker))
            next_res = post_stream_sse(
                url, payload, protocol=protocol, path=path,
                request_key=request_key, headers=send_headers,
                timeout=timeout, cancel_check=cancel_check,
                on_event=on_event, idempotency_key=server_key,
                resume_cursor=marker.resume_cursor,
                partial_marker=marker, prior=parsed,
                seen_event_ids=marker.seen_event_ids,
                allow_hosted=allow_hosted, liability_usd=liability_usd,
                max_liability_usd=max_liability_usd,
            )
        else:
            if not allow_continuation:
                mode = "refused"
                refused = (
                    "no native resume cursor and continuation disabled: "
                    "blind replay refused")
                break
            mode = "continuation"
            send_headers = dict(headers or {})
            send_headers.update(build_continuation_headers(marker))
            next_res = post_stream_sse(
                url, payload, protocol=protocol, path=path,
                request_key=request_key, headers=send_headers,
                timeout=timeout, cancel_check=cancel_check,
                on_event=on_event, idempotency_key=server_key,
                partial_marker=marker, prior=parsed,
                seen_event_ids=marker.seen_event_ids,
                allow_hosted=allow_hosted, liability_usd=liability_usd,
                max_liability_usd=max_liability_usd,
            )
        attempts += 1
        reconnects += 1
        results.append(next_res)
        next_parsed = next_res.parsed or ParsedStream(protocol=protocol, path=path)
        parsed = merge_parsed(parsed, next_parsed)
        if next_res.cancelled or next_parsed.cancelled:
            return RecoveryOutcome(
                parsed=parsed, status="cancelled", attempts=attempts,
                reconnected=True, mode=mode, billing_status="unresolved",
                billing_detail="cancelled after reconnect",
                marker=next_res.marker or marker, results=results,
                effects=effects,
            )
        if next_res.rate_limited:
            return RecoveryOutcome(
                parsed=parsed, status="rate_limited", attempts=attempts,
                reconnected=True, mode=mode, billing_status="unresolved",
                billing_detail=(
                    f"HTTP 429 on reconnect; retry_after={next_res.retry_after_s}"),
                marker=next_res.marker or marker, results=results,
                effects=effects,
            )
        if next_res.status_code >= 400:
            return RecoveryOutcome(
                parsed=parsed, status="error", attempts=attempts,
                reconnected=True, mode=mode, billing_status="unresolved",
                billing_detail=f"HTTP {next_res.status_code}: {next_res.error}",
                marker=next_res.marker or marker, results=results,
                effects=effects,
            )
        if next_res.interrupted or next_parsed.error:
            marker = make_partial_marker(
                parsed, request_key=request_key,
                idempotency_key=server_key or local_key)
            continue
        if parsed.terminal:
            if ledger is not None:
                effects = apply_tool_effects(
                    parsed, request_key=request_key, ledger=ledger,
                    executor=executor)
            billing_status, billing_detail = _billing_for_outcome(
                parsed, interrupted_attempt=True,
                idempotency_supported=idempotency_supported)
            return RecoveryOutcome(
                parsed=parsed, status="complete", attempts=attempts,
                reconnected=True, mode=mode,
                billing_status=billing_status, billing_detail=billing_detail,
                marker=None, effects=effects, results=results,
            )

    if refused:
        return RecoveryOutcome(
            parsed=parsed, status="refused", attempts=attempts,
            reconnected=False, mode="refused", billing_status="unresolved",
            billing_detail="interrupted stream; reconnect refused",
            marker=marker, effects=effects, results=results, refusal=refused,
        )
    billing_status, billing_detail = _billing_for_outcome(
        parsed, interrupted_attempt=True,
        idempotency_supported=idempotency_supported)
    return RecoveryOutcome(
        parsed=parsed, status="interrupted", attempts=attempts,
        reconnected=bool(attempts > 1),
        mode=mode, billing_status=billing_status,
        billing_detail=billing_detail, marker=marker,
        effects=effects, results=results,
    )


# ---------------------------------------------------------------------------
# Sanitized fixture qualification + capability matrix
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SanitizedFixture:
    """One sanitized, offline wire fixture for a route/path/protocol."""

    fixture_id: str
    route_id: str
    path: str  # native | compatibility
    protocol: str
    provider: str = ""
    model: str = ""
    tier: str = ""
    sse_lines: tuple[str, ...] = ()
    http_status: int = 200
    response_headers: Mapping[str, str] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)
    source: str = SIMULATED

    def __post_init__(self) -> None:
        _validate_evidence(self.source, allow_live=False,
                           context="fixture source")
        if self.source == LIVE_VERIFIED:
            raise ValueError(
                "sanitized fixtures cannot claim live-verified evidence; "
                "supply explicit live evidence separately")
        if self.path not in PATHS:
            raise ValueError(f"path must be one of {PATHS}: {self.path!r}")
        caps = self.metadata.get("capabilities") if isinstance(
            self.metadata.get("capabilities"), dict) else {}
        for dim, val in caps.items():
            if isinstance(val, Mapping) and "evidence" in val:
                _validate_evidence(
                    val.get("evidence"), allow_live=False,
                    context=f"fixture capability {dim} evidence")


def _split_sse_events(lines: Iterable[str]) -> list[list[str]]:
    """Group SSE lines into records separated by blank lines."""
    records: list[list[str]] = []
    cur: list[str] = []
    for line in lines:
        if str(line).strip() == "":
            if cur:
                records.append(cur)
                cur = []
        else:
            cur.append(line)
    if cur:
        records.append(cur)
    return records


def _fixture_metadata_dimension(fixture: SanitizedFixture, dim: str,
                                default: dict) -> dict:
    caps = fixture.metadata.get("capabilities") if isinstance(
        fixture.metadata.get("capabilities"), dict) else {}
    if dim in caps:
        val = caps[dim]
        if isinstance(val, dict):
            if val.get("evidence") is not None:
                _validate_evidence(
                    val.get("evidence"), allow_live=False,
                    context=f"fixture capability {dim} evidence")
            # Fixture metadata is simulated input, never documented/live
            # evidence (unobserved documented baseline claims stay untouched
            # because this branch only runs for explicitly declared dims).
            return {
                "supported": val.get("supported"),
                "evidence": fixture.source,
                "detail": str(val.get("detail") or ""),
            }
        return {
            "supported": bool(val) if val is not None else None,
            "evidence": fixture.source,
            "detail": "declared by sanitized fixture metadata",
        }
    return dict(default)


def _fixture_cancel_supported(fixture: SanitizedFixture) -> tuple[bool, str]:
    records = _split_sse_events(fixture.sse_lines)
    if len(records) < 2:
        return False, "stream too short to simulate cancellation"
    acc = StreamAccumulator(fixture.protocol, path=fixture.path)
    for rec in records:
        for line in rec:
            acc.feed_sse_line(line)
        acc._dispatch()
        parsed = acc.build_parsed()
        if parsed.text or parsed.reasoning or parsed.tool_calls:
            acc.mark_cancelled()
            cancelled = acc.build_parsed()
            return (
                bool(cancelled.cancelled and (
                    cancelled.text or cancelled.reasoning or cancelled.tool_calls)),
                "partial output retained after simulated cancel; terminal="
                f"{cancelled.terminal}",
            )
    return False, "no output observed before cancel"


def _fixture_interrupted_recovery(fixture: SanitizedFixture) -> tuple[bool, str, str]:
    records = _split_sse_events(fixture.sse_lines)
    if len(records) < 2:
        return False, "stream too short to simulate interruption", ""
    # Feed every record except the last; the last normally carries the
    # terminal finish/usage, so this is a realistic mid-stream cut.
    acc = StreamAccumulator(fixture.protocol, path=fixture.path)
    for rec in records[:-1]:
        for line in rec:
            acc.feed_sse_line(line)
        acc._dispatch()
    acc.mark_interrupted()
    partial = acc.build_parsed()
    if not (partial.text or partial.reasoning or partial.tool_calls):
        return False, "no partial output before interruption", ""
    marker = make_partial_marker(
        partial, request_key=f"fixture:{fixture.fixture_id}",
        idempotency_key="fixture-local")
    has_partial = bool(marker.accepted_chars or marker.partial_tool_calls
                       or marker.complete_tool_calls)
    cursor = partial.resume_cursor or marker.resume_cursor
    if cursor:
        detail = (
            "partial acceptance marker retained; sanitized fixture exposes a "
            f"resume cursor={cursor!r} (client dedupes replayed event ids)")
    else:
        detail = (
            "partial acceptance marker retained; no resume cursor observed; "
            "reconnect requires explicit continuation + committed-effect ledger")
    return has_partial, detail, cursor


def qualify_fixture(fixture: SanitizedFixture) -> dict:
    """Replay one sanitized fixture into evidence-labelled observations."""
    dims = _baseline_for(fixture.protocol)
    for dim in CAPABILITY_DIMENSIONS:
        dims[dim] = _fixture_metadata_dimension(fixture, dim, dims[dim])

    parsed: ParsedStream | None = None
    rate_headers = {
        str(k).lower(): str(v) for k, v in fixture.response_headers.items()
    }
    retry_after = parse_retry_after(rate_headers.get("retry-after"))
    if fixture.http_status == 429:
        dims["rate_limits"] = _cap(
            True, fixture.source,
            f"HTTP 429 observed; Retry-After={retry_after}; "
            f"rate-limit headers={_rate_limit_headers(rate_headers)}")
    elif _rate_limit_headers(rate_headers):
        dims["rate_limits"] = _cap(
            True, fixture.source,
            f"rate-limit headers observed: {_rate_limit_headers(rate_headers)}")

    if fixture.sse_lines and fixture.http_status == 200:
        parsed = parse_sse_lines(
            fixture.protocol, fixture.sse_lines, path=fixture.path)
        dims["streaming"] = _cap(
            bool(parsed.terminal or parsed.raw_event_count > 0),
            fixture.source,
            f"{parsed.raw_event_count} SSE events; terminal={parsed.terminal}; "
            f"finish_reason={parsed.finish_reason or 'none'}",
        )
        complete = parsed.complete_tool_calls()
        all_calls = parsed.tool_calls
        if len(complete) >= 2:
            dims["parallel_tools"] = _cap(
                True, fixture.source,
                f"{len(complete)} complete parallel tool calls: "
                f"{[(c.get('id'), c.get('name')) for c in complete]}")
        elif all_calls and fixture.metadata.get("single_tool_only"):
            dims["parallel_tools"] = _cap(
                False, fixture.source, "only one tool call observed")
        if all_calls:
            ids = [str(c.get("id") or "") for c in all_calls]
            distinct = [i for i in ids if i]
            ids_ok = bool(distinct) and len(set(distinct)) == len(distinct) \
                and len(distinct) == len(ids)
            if ids_ok:
                dims["call_ids"] = _cap(
                    True, fixture.source,
                    f"stable distinct call ids: {distinct}")
            else:
                dims["call_ids"] = _cap(
                    False, fixture.source,
                    f"missing/duplicate call ids in fixture calls: {ids}; "
                    "client effect keys fall back to index+name+args")
        if parsed.reasoning or parsed.thought_signatures or parsed.reasoning_items:
            carry = bool(parsed.thought_signatures or parsed.reasoning_items
                         or fixture.metadata.get("reasoning_carry"))
            carry_kind = []
            if parsed.thought_signatures:
                carry_kind.append(f"thought_signatures={len(parsed.thought_signatures)}")
            if parsed.reasoning_items:
                carry_kind.append(f"reasoning_items={len(parsed.reasoning_items)}")
            if fixture.metadata.get("reasoning_carry"):
                carry_kind.append("fixture reasoning_carry=true")
            dims["reasoning_continuity"] = _cap(
                carry, fixture.source,
                f"reasoning_chars={len(parsed.reasoning)}; "
                + (", ".join(carry_kind) if carry_kind
                   else "reasoning text only; no signed/opaque carry field"),
            )
        if parsed.usage.fields_seen or parsed.usage.cached_tokens or \
                parsed.usage.cache_write_tokens:
            cache_fields = [
                f for f in parsed.usage.fields_seen
                if "cache" in f.lower()
            ]
            if cache_fields or parsed.usage.cached_tokens or parsed.usage.cache_write_tokens:
                dims["caching"] = _cap(
                    True, fixture.source,
                    f"cache usage fields={cache_fields}; "
                    f"cached_tokens={parsed.usage.cached_tokens}; "
                    f"cache_write_tokens={parsed.usage.cache_write_tokens}")
        cache_mode = str(fixture.metadata.get("cache_mode") or "").lower()
        if cache_mode == "unsupported":
            dims["caching"] = _cap(
                False, fixture.source,
                "sanitized compatibility fixture observed no cache controls/usage")
        elif cache_mode in ("implicit", "explicit") and dims["caching"].get("supported") is not True:
            dims["caching"] = _cap(
                True, fixture.source, f"fixture declared cache_mode={cache_mode}")
        if parsed.usage.resolved:
            dims["usage_receipts"] = _cap(
                True, fixture.source,
                f"usage fields={list(parsed.usage.fields_seen)}; "
                f"prompt={parsed.usage.prompt_tokens}; "
                f"completion={parsed.usage.completion_tokens}; "
                f"cached={parsed.usage.cached_tokens}; "
                f"reasoning={parsed.usage.reasoning_tokens}")
        else:
            dims["usage_receipts"] = _cap(
                False, fixture.source,
                f"missing complete usage receipt ({parsed.usage.unresolved_reason})")
            dims["usage_receipts"]["billing_unresolved"] = True
        cancel_ok, cancel_detail = _fixture_cancel_supported(fixture)
        if cancel_ok:
            dims["cancellation"] = _cap(True, fixture.source, cancel_detail)
        interrupted_ok, interrupt_detail, cursor = _fixture_interrupted_recovery(fixture)
        if interrupted_ok:
            dims["interrupted_responses"] = _cap(
                True, fixture.source, interrupt_detail)
            if cursor and not parsed.resume_cursor:
                parsed.resume_cursor = cursor
        if fixture.metadata.get("context_tiers") or \
                fixture.metadata.get("context_unsupported"):
            if fixture.metadata.get("context_unsupported"):
                dims["long_context_tiers"] = _cap(
                    False, fixture.source,
                    str(fixture.metadata.get("context_unsupported")))
            else:
                tiers = [int(x) for x in fixture.metadata.get("context_tiers") or []]
                prompt = parsed.usage.prompt_tokens
                dims["long_context_tiers"] = _cap(
                    bool(tiers), fixture.source,
                    f"tiers={tiers}; observed_prompt_tokens={prompt}; "
                    f"route_documented_tiers={list(route_by_id(fixture.route_id).context_tiers) if route_by_id(fixture.route_id) else []}")
        if parsed.error:
            dims["streaming"] = _cap(
                False, fixture.source, f"stream error payload: {parsed.error}")
    elif fixture.http_status == 429:
        # Rate-limit fixture has no stream observations; usage/billing is
        # still explicitly unresolved because no receipt was returned.
        if fixture.metadata.get("context_tiers"):
            tiers = [int(x) for x in fixture.metadata.get("context_tiers") or []]
            dims["long_context_tiers"] = _cap(True, fixture.source, f"tiers={tiers}")
    elif fixture.http_status >= 400:
        dims["streaming"] = _cap(
            False, fixture.source,
            f"HTTP {fixture.http_status} fixture returned no SSE stream")

    # Explicit fixture-declared unsupported dimensions win.
    for dim in fixture.metadata.get("unsupported") or []:
        if dim in dims:
            dims[dim] = _cap(
                False, UNSUPPORTED,
                str(fixture.metadata.get("unsupported_detail")
                    or "declared unsupported by sanitized fixture"))

    route = route_by_id(fixture.route_id)
    provider = fixture.provider or (route.provider if route else "")
    model = fixture.model or (route.model if route else "")
    tier = fixture.tier or (route.tier if route else "")

    # Billing status per endpoint/path.
    billing_override = fixture.metadata.get("billing_unresolved")
    if billing_override:
        billing = {"status": "unresolved", "detail": str(billing_override)}
    elif parsed is not None and parsed.usage.resolved:
        billing = {
            "status": "resolved",
            "detail": (
                "usage receipt reported: "
                f"prompt={parsed.usage.prompt_tokens}, "
                f"completion={parsed.usage.completion_tokens}, "
                f"cached={parsed.usage.cached_tokens}, "
                f"cache_write={parsed.usage.cache_write_tokens}, "
                f"reasoning={parsed.usage.reasoning_tokens}"),
        }
    elif fixture.http_status == 429:
        billing = {
            "status": "unresolved",
            "detail": "HTTP 429 rate limit returned no usage receipt; "
                      "retry billing remains unknown",
        }
    else:
        detail = parsed.usage.unresolved_reason if parsed is not None else (
            f"no usage receipt observed (HTTP {fixture.http_status})")
        billing = {"status": "unresolved", "detail": detail}

    path_caps = _documented_path_capabilities(fixture.protocol, fixture.path)
    # Fixture metadata is the only way a simulated path claims idempotency or
    # stream resume; absence keeps the conservative unsupported default.
    if "idempotency" in fixture.metadata:
        idem = bool(fixture.metadata.get("idempotency"))
        path_caps["idempotency"] = idem
        path_caps["idempotency_evidence"] = fixture.source if idem else UNSUPPORTED
        path_caps["idempotency_detail"] = (
            "sanitized fixture declared idempotency-key support"
            if idem else "sanitized fixture declared no idempotency support")
    if "stream_resume" in fixture.metadata:
        sr = bool(fixture.metadata.get("stream_resume"))
        path_caps["stream_resume"] = sr
        path_caps["stream_resume_evidence"] = fixture.source if sr else UNSUPPORTED
        path_caps["stream_resume_detail"] = (
            "sanitized fixture declared opaque resume cursor support"
            if sr else "sanitized fixture declared no resume cursor")
    if parsed is not None and parsed.resume_cursor:
        path_caps["stream_resume"] = True
        path_caps["stream_resume_evidence"] = fixture.source
        path_caps["stream_resume_detail"] = (
            f"fixture emitted resume cursor {parsed.resume_cursor!r}")
    if parsed is not None:
        path_caps["partial_acceptance_markers"] = True
        path_caps["partial_acceptance_evidence"] = fixture.source

    unsupported_features = sorted(
        dim for dim in CAPABILITY_DIMENSIONS
        if dims[dim].get("supported") is False)
    for extra in fixture.metadata.get("unsupported") or []:
        if extra not in unsupported_features:
            unsupported_features.append(str(extra))
    for key in ("idempotency", "stream_resume"):
        if not path_caps.get(key):
            label = key if key == "idempotency" else "stream_resume"
            if label not in unsupported_features:
                unsupported_features.append(label)

    return {
        "fixture_id": fixture.fixture_id,
        "route_id": fixture.route_id,
        "path": fixture.path,
        "protocol": fixture.protocol,
        "provider": provider,
        "model": model,
        "tier": tier,
        "evidence": fixture.source,
        "dimensions": dims,
        "unsupported_features": sorted(set(unsupported_features)),
        "billing": billing,
        "path_capabilities": path_caps,
        "usage": parsed.usage.to_dict() if parsed is not None else None,
        "stream": {
            "terminal": bool(parsed.terminal) if parsed else False,
            "interrupted": bool(parsed.interrupted) if parsed else False,
            "event_count": parsed.raw_event_count if parsed else 0,
            "text_chars": len(parsed.text) if parsed else 0,
            "reasoning_chars": len(parsed.reasoning) if parsed else 0,
            "tool_call_ids": [c.get("id") for c in parsed.tool_calls] if parsed else [],
            "complete_tool_calls": len(parsed.complete_tool_calls()) if parsed else 0,
            "resume_cursor": parsed.resume_cursor if parsed else "",
            "rate_limit_headers": _rate_limit_headers(rate_headers),
            "retry_after_s": retry_after,
        },
    }


def _path_live_verified(path_entry: Mapping[str, Any]) -> bool:
    if path_entry.get("evidence") == LIVE_VERIFIED:
        return True
    for spec in (path_entry.get("dimensions") or {}).values():
        if isinstance(spec, Mapping) and spec.get("evidence") == LIVE_VERIFIED:
            return True
    pc = path_entry.get("path_capabilities") or {}
    for key in ("stream_resume_evidence", "idempotency_evidence",
                "partial_acceptance_evidence"):
        if pc.get(key) == LIVE_VERIFIED:
            return True
    return False


def _collect_live_verified(routes: Mapping[str, Mapping[str, Any]]) -> list[str]:
    live: list[str] = []
    for route_id in sorted(routes):
        entry = routes[route_id]
        paths = entry.get("paths") or {}
        route_live = []
        for path in sorted(paths):
            if _path_live_verified(paths[path]):
                route_live.append(path)
                live.append(f"{route_id}:{path}")
        entry["live_verified"] = route_live
    return live


def _validate_matrix_evidence(route_id: str, path: str, path_entry: dict) -> None:
    _validate_evidence(path_entry.get("evidence", SIMULATED), allow_live=True,
                       context=f"matrix {route_id}:{path} evidence")
    for dim, spec in (path_entry.get("dimensions") or {}).items():
        if isinstance(spec, Mapping) and "evidence" in spec:
            _validate_evidence(
                spec.get("evidence"), allow_live=True,
                context=f"matrix {route_id}:{path}:{dim} evidence")
    pc = path_entry.get("path_capabilities") or {}
    for key in ("stream_resume_evidence", "idempotency_evidence",
                "partial_acceptance_evidence"):
        if key in pc and pc.get(key) is not None:
            _validate_evidence(
                pc.get(key), allow_live=True,
                context=f"matrix {route_id}:{path} {key}")


def _merge_qualifications(items: list[dict]) -> dict:
    if len(items) == 1:
        return items[0]
    merged = copy.deepcopy(items[0])
    merged["fixture_ids"] = [x.get("fixture_id") for x in items]
    merged["evidence"] = (
        LIVE_VERIFIED if any(x.get("evidence") == LIVE_VERIFIED for x in items)
        else merged.get("evidence", SIMULATED))
    for other in items[1:]:
        for dim in CAPABILITY_DIMENSIONS:
            a = merged["dimensions"].get(dim, {})
            b = other.get("dimensions", {}).get(dim, {})
            if a.get("supported") is None and b.get("supported") is not None:
                merged["dimensions"][dim] = copy.deepcopy(b)
            elif a.get("supported") is not None and b.get("supported") is not None \
                    and a.get("supported") != b.get("supported"):
                merged["dimensions"][dim] = _cap(
                    None, SIMULATED,
                    f"conflicting fixture observations: {a.get('detail')} vs {b.get('detail')}")
        unsupported = set(merged.get("unsupported_features") or [])
        unsupported.update(other.get("unsupported_features") or [])
        merged["unsupported_features"] = sorted(unsupported)
        if other.get("billing", {}).get("status") == "unresolved":
            merged["billing"] = dict(other["billing"])
        for k, v in (other.get("path_capabilities") or {}).items():
            # Capability claims combine conservatively: only true when true.
            if k.endswith("_detail"):
                continue
            if isinstance(v, bool):
                merged["path_capabilities"][k] = bool(
                    merged["path_capabilities"].get(k)) and bool(v)
        if other.get("usage") and other["usage"].get("resolved"):
            merged["usage"] = other["usage"]
        if other.get("stream"):
            # Keep the broadest stream summary.
            for k in ("event_count", "text_chars", "reasoning_chars",
                      "complete_tool_calls"):
                merged["stream"][k] = max(
                    merged["stream"].get(k) or 0, other["stream"].get(k) or 0)
            for k in ("terminal", "resume_cursor", "rate_limit_headers"):
                if other["stream"].get(k) and not merged["stream"].get(k):
                    merged["stream"][k] = other["stream"][k]
    return merged


def build_capability_matrix(
    qualifications: Iterable[SanitizedFixture | Mapping[str, Any]],
    *,
    routes: Iterable[RouteProfile] = DEFAULT_ROUTES,
) -> dict:
    """Build an evidence-labelled capability matrix from fixture results.

    Every observation keeps its evidence label.  Fixtures are ``simulated``;
    documented baseline claims stay ``documented``/``unsupported``; only an
    explicit live evidence source could produce ``live-verified`` (never a
    sanitized fixture).
    """
    grouped: dict[tuple[str, str], list[dict]] = {}
    route_meta: dict[str, dict] = {}
    for item in qualifications:
        if isinstance(item, SanitizedFixture):
            qual = qualify_fixture(item)
        elif isinstance(item, Mapping):
            qual = dict(item)
        else:
            raise TypeError("qualification must be SanitizedFixture or mapping")
        route_id = str(qual.get("route_id") or "")
        path = str(qual.get("path") or "")
        _validate_evidence(
            qual.get("evidence", SIMULATED), allow_live=True,
            context=f"qualification {route_id}:{path} evidence")
        grouped.setdefault((route_id, path), []).append(qual)
        route_meta.setdefault(route_id, {
            "provider": qual.get("provider", ""),
            "model": qual.get("model", ""),
            "tier": qual.get("tier", ""),
        })

    routes_by_id = {r.route_id: r for r in routes}
    out: dict[str, dict] = {}
    for (route_id, path), items in sorted(grouped.items()):
        merged = _merge_qualifications(items)
        route = routes_by_id.get(route_id) or route_by_id(route_id)
        entry = out.setdefault(route_id, {
            "route_id": route_id,
            "provider": (route.provider if route else route_meta[route_id]["provider"]),
            "model": (route.model if route else route_meta[route_id]["model"]),
            "tier": (route.tier if route else route_meta[route_id]["tier"]),
            "native_endpoint": route.native_endpoint if route else "",
            "compatibility_endpoint": route.compatibility_endpoint if route else "",
            "context_tiers": list(route.context_tiers) if route else [],
            "paths": {},
            "live_verified": [],
        })
        path_entry = {
            "protocol": merged.get("protocol", ""),
            "evidence": merged.get("evidence", SIMULATED),
            "fixture_ids": merged.get("fixture_ids", [merged.get("fixture_id")]),
            "dimensions": merged.get("dimensions", {}),
            "unsupported_features": merged.get("unsupported_features", []),
            "billing": merged.get("billing", {}),
            "path_capabilities": merged.get("path_capabilities", {}),
            "usage": merged.get("usage"),
            "stream": merged.get("stream", {}),
        }
        _validate_matrix_evidence(route_id, path, path_entry)
        entry["paths"][path] = path_entry

    for entry in out.values():
        paths = entry["paths"]
        if "native" in paths and "compatibility" in paths:
            comparison = {}
            differences = []
            for dim in CAPABILITY_DIMENSIONS:
                n = paths["native"]["dimensions"].get(dim, {})
                c = paths["compatibility"]["dimensions"].get(dim, {})
                same = n.get("supported") == c.get("supported")
                comparison[dim] = {
                    "native": n.get("supported"),
                    "compatibility": c.get("supported"),
                    "same": same,
                    "native_evidence": n.get("evidence"),
                    "compatibility_evidence": c.get("evidence"),
                }
                if not same:
                    differences.append(dim)
            entry["comparison"] = comparison
            entry["differences"] = differences
        else:
            entry["comparison"] = {}
            entry["differences"] = []
    live_verified = _collect_live_verified(out)
    return {
        "version": VERSION,
        "basis": "sanitized fixtures + documented protocol baselines; no live hosted calls",
        "evidence_levels": list(EVIDENCE_LEVELS),
        "live_verified": live_verified,
        "capability_dimensions": list(CAPABILITY_DIMENSIONS),
        "routes": out,
    }


def documented_matrix(routes: Iterable[RouteProfile] = DEFAULT_ROUTES) -> dict:
    """Documented/unsupported baseline per named route and path (no fixtures)."""
    out: dict[str, dict] = {}
    for route in routes:
        paths = {}
        for path, protocol in (("native", route.native_protocol),
                               ("compatibility", route.compatibility_protocol)):
            dims = _baseline_for(protocol)
            unsupported = sorted(
                dim for dim in CAPABILITY_DIMENSIONS
                if dims[dim].get("supported") is False)
            path_caps = _documented_path_capabilities(protocol, path)
            for key in ("idempotency", "stream_resume"):
                if not path_caps.get(key) and key not in unsupported:
                    unsupported.append(key)
            path_entry = {
                "protocol": protocol,
                "evidence": DOCUMENTED if protocol in PROTOCOL_BASELINE
                and protocol != "dashscope_native" else UNSUPPORTED,
                "dimensions": dims,
                "unsupported_features": sorted(unsupported),
                "billing": {
                    "status": "unresolved",
                    "detail": "no live usage receipt in offline baseline; billing unverified",
                },
                "path_capabilities": path_caps,
                "usage": None,
                "stream": {},
            }
            _validate_matrix_evidence(route.route_id, path, path_entry)
            paths[path] = path_entry
        out[route.route_id] = {
            "route_id": route.route_id,
            "provider": route.provider,
            "model": route.model,
            "tier": route.tier,
            "native_endpoint": route.native_endpoint,
            "compatibility_endpoint": route.compatibility_endpoint,
            "context_tiers": list(route.context_tiers),
            "paths": paths,
            "comparison": {
                dim: {
                    "native": paths["native"]["dimensions"][dim].get("supported"),
                    "compatibility": paths["compatibility"]["dimensions"][dim].get("supported"),
                    "same": paths["native"]["dimensions"][dim].get("supported")
                    == paths["compatibility"]["dimensions"][dim].get("supported"),
                }
                for dim in CAPABILITY_DIMENSIONS
            },
            "differences": sorted(
                dim for dim in CAPABILITY_DIMENSIONS
                if paths["native"]["dimensions"][dim].get("supported")
                != paths["compatibility"]["dimensions"][dim].get("supported")),
            "live_verified": [],
        }
    live_verified = _collect_live_verified(out)
    return {
        "version": VERSION,
        "basis": "documented protocol baselines only; no live hosted calls",
        "evidence_levels": list(EVIDENCE_LEVELS),
        "live_verified": live_verified,
        "capability_dimensions": list(CAPABILITY_DIMENSIONS),
        "routes": out,
    }


# ---------------------------------------------------------------------------
# Scaffolding removal + execution contract by calibration tier
# ---------------------------------------------------------------------------

ALL_SCAFFOLDING = (
    "text_tool_call_scraper",
    "prompt_json_repair",
    "forced_single_tool",
    "reasoning_marker_scraping",
    "call_id_synthesis",
    "prefix_replay_shim",
)
MANDATORY_CONTROLS = (
    "verification_required",
    "permission_checks",
    "outbound_policy_gate",
    "secret_redaction",
    "committed_effect_ledger",
    "partial_acceptance_markers",
    "idempotency_key_reuse",
)


@dataclass(frozen=True)
class ExecutionPlan:
    path: str
    protocol: str
    tier: str
    calibration: str
    capabilities: dict
    removed_scaffolding: tuple[str, ...]
    retained_scaffolding: tuple[str, ...]
    mandatory_controls: tuple[str, ...]
    verification_preserved: bool
    permissions_preserved: bool
    reason: str

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "protocol": self.protocol,
            "tier": self.tier,
            "calibration": self.calibration,
            "capabilities": dict(self.capabilities),
            "removed_scaffolding": list(self.removed_scaffolding),
            "retained_scaffolding": list(self.retained_scaffolding),
            "mandatory_controls": list(self.mandatory_controls),
            "verification_preserved": self.verification_preserved,
            "permissions_preserved": self.permissions_preserved,
            "reason": self.reason,
        }


def plan_execution(
    *,
    protocol: str,
    path: str,
    tier: str = "balanced",
    capabilities: Mapping[str, Any] | None = None,
    calibration: str = CALIBRATION_BASELINE,
) -> ExecutionPlan:
    """Choose the execution contract for constrained/balanced/frontier tiers.

    * ``constrained`` keeps compatibility scaffolding (text tool-call
      scraping, JSON repair prompts, single-tool forcing, call-id synthesis,
      reasoning marker scraping, replay shims) even on native transports.
    * ``balanced`` removes each scaffolding shim only when the matching
      native capability was positively observed in the matrix/fixture.
    * ``frontier`` removes all compatibility scaffolding unless the matching
      capability is explicitly false on this path.

    Compatibility paths always retain scaffolding.  Verification,
    permissions, outbound policy, redaction, effect ledger, partial markers
    and idempotency-key reuse are mandatory controls retained at every tier.
    """
    if tier not in EXECUTION_TIERS:
        raise ValueError(f"tier must be one of {EXECUTION_TIERS}: {tier!r}")
    if path not in PATHS:
        raise ValueError(f"path must be one of {PATHS}: {path!r}")
    caps = dict(capabilities or {})
    advanced_native = (
        path == "native"
        and protocol in ("anthropic", "gemini", "openai_responses")
        and caps.get("streaming") is not False
        and caps.get("native_tools", caps.get("native")) is not False
    )
    scaffolding_map = {
        "text_tool_call_scraper": ("native_tools", "native"),
        "prompt_json_repair": ("json_schema",),
        "forced_single_tool": ("parallel_tools",),
        "reasoning_marker_scraping": ("reasoning_continuity",),
        "call_id_synthesis": ("call_ids",),
        "prefix_replay_shim": ("streaming",),
    }
    removed: list[str] = []
    retained: list[str] = []
    if not advanced_native or tier == "constrained":
        retained = list(ALL_SCAFFOLDING)
        reason = (
            f"{protocol} ({path}) at {tier} tier for calibration "
            f"{calibration}: compatibility/fallback scaffolding retained")
    else:
        for shim in ALL_SCAFFOLDING:
            keys = scaffolding_map[shim]
            values = [caps.get(k) for k in keys if k in caps]
            if tier == "frontier":
                keep = any(v is False for v in values)
            else:  # balanced: remove only when positively confirmed capable
                keep = not any(v is True for v in values)
            if keep:
                retained.append(shim)
            else:
                removed.append(shim)
        reason = (
            f"{protocol} ({path}) is {tier}-capable for calibration "
            f"{calibration}: native streaming/tools/schema used directly; "
            f"removed {len(removed)} unnecessary scaffolding shim(s)")
    return ExecutionPlan(
        path=path,
        protocol=protocol,
        tier=tier,
        calibration=calibration,
        capabilities=caps,
        removed_scaffolding=tuple(removed),
        retained_scaffolding=tuple(retained),
        mandatory_controls=tuple(MANDATORY_CONTROLS),
        verification_preserved=True,
        permissions_preserved=True,
        reason=reason,
    )

def capabilities_from_matrix_path(path_entry: Mapping[str, Any],
                                  route: Mapping[str, Any] | None = None) -> dict:
    """Flatten a matrix path into capability booleans for :func:`plan_execution`."""
    dims = path_entry.get("dimensions") or {}
    pc = path_entry.get("path_capabilities") or {}

    def _dim(name: str):
        value = (dims.get(name) or {}).get("supported")
        return value

    protocol = str(path_entry.get("protocol") or "")
    protocol_known = protocol in PROTOCOL_BASELINE and protocol != "dashscope_native"
    unsupported = set(path_entry.get("unsupported_features") or [])
    json_schema = _dim("call_ids")
    if json_schema is False and protocol == "gemini":
        # Gemini has native structured output even though its baseline lacks
        # per-call ids; call_ids unsupported does not imply no JSON schema.
        json_schema = True
    native_tools = bool(protocol_known) and "streaming" not in unsupported
    return {
        "protocol": protocol,
        "streaming": _dim("streaming"),
        "parallel_tools": _dim("parallel_tools"),
        "call_ids": _dim("call_ids"),
        "reasoning_continuity": _dim("reasoning_continuity"),
        "json_schema": json_schema if json_schema is not None else protocol_known,
        "native_tools": native_tools,
        "caching": _dim("caching"),
        "long_context_tiers": _dim("long_context_tiers"),
        "stream_resume": bool(pc.get("stream_resume")),
        "idempotency": bool(pc.get("idempotency")),
        "context_tokens": (route or {}).get("documented_context_tokens", 0),
        "unsupported_features": list(path_entry.get("unsupported_features") or []),
    }


__all__ = [
    "VERSION", "SIMULATED", "DOCUMENTED", "UNSUPPORTED", "LIVE_VERIFIED",
    "EVIDENCE_LEVELS", "PATHS", "PROTOCOLS", "EXECUTION_TIERS",
    "CALIBRATION_BASELINE", "CAPABILITY_DIMENSIONS", "MAX_LIABILITY_USD",
    "HostedCallRefused", "LiabilityExceeded", "BlindReplayRefused",
    "RouteProfile", "DEFAULT_ROUTES", "route_by_id", "PROTOCOL_BASELINE",
    "UsageReceipt", "ParsedStream", "StreamAccumulator", "parse_sse_lines",
    "PartialAcceptanceMarker", "make_partial_marker", "encode_marker_header",
    "decode_marker_header", "build_continuation_headers", "build_resume_headers",
    "merge_parsed", "EffectError", "EffectConflictError", "EffectUncertainError",
    "LedgerCorruptError",
    "EffectReceipt", "CommittedEffectLedger", "call_effect_key",
    "call_fingerprint", "apply_tool_effects", "parse_retry_after",
    "HttpStreamResult", "post_stream_sse", "RecoveryOutcome",
    "stream_with_recovery", "SanitizedFixture", "qualify_fixture",
    "build_capability_matrix", "documented_matrix", "ALL_SCAFFOLDING",
    "MANDATORY_CONTROLS", "ExecutionPlan", "plan_execution",
    "capabilities_from_matrix_path",
]
