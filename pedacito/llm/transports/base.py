"""Shared native-stream / response helpers used by several transports."""
from __future__ import annotations

import json
import sys
import time
from functools import wraps

from ..diagnostics import _close
from ..errors import LLMError, RunCancelledError, _Transient
from ..streaming import _STREAM_LIVE_BUFFER
from ..tokens import CHARS_PER_TOKEN, _content_plain_text


def _reset_cutover_request_local(local) -> None:
    """Clear per-request/per-attempt cutover bookkeeping (WP-9621 F01/F03)."""
    local.cutover_tried = set()
    local.cutover_prepared = None
    local.cutover_dispatch_consumed = False


def request_scope(fn):
    """Keep route changes private to this call, including reentrant calls."""
    @wraps(fn)
    def scoped(self, *args, **kwargs):
        local = self._request_local
        outer = getattr(local, "binding", None)
        if outer is None:
            with self._binding_lock:
                local.binding = vars(self).copy()
            # A new top-level request starts with clean cutover bookkeeping;
            # any route retargeting/replay state belongs only to this call.
            _reset_cutover_request_local(local)
        else:
            local.binding = outer.copy()
            local.binding.pop("dispatch", None)
        try:
            return fn(self, *args, **kwargs)
        finally:
            # Preserve reporting and retry cadence, never publish credentials
            # or a prompt-dependent route back to the session.
            finished = local.binding
            local.binding = outer
            self.last_cost_route = finished.get("last_cost_route")
            self.last_policy_resolution = finished.get("last_policy_resolution")
            if outer is None:
                _reset_cutover_request_local(local)
    return scoped


def _normalize_tool_args(args) -> str:
    """A canonical string for one tool-call's arguments, across shapes."""
    if args is None:
        return ""
    if isinstance(args, str):
        try:
            return json.dumps(json.loads(args), sort_keys=True)
        except (TypeError, ValueError):
            return args
    try:
        return json.dumps(args, sort_keys=True)
    except (TypeError, ValueError):
        return str(args)


def _turn_key(content, tool_calls) -> str:
    """A stable key for one assistant turn's opaque reasoning.

    Plain text (when present) is the key, so a tool-call turn whose visible
    content is empty falls back to a tool-call digest instead of failing to
    match (ARCH-12): the reasoning of a pure tool-call turn is re-attached on
    the next request by matching tool-call ids/names/arguments.
    """
    plain = _content_plain_text(content or "")
    if plain:
        return plain
    parts = []
    for c in tool_calls or []:
        if not isinstance(c, dict):
            continue
        fn = c.get("function") if isinstance(c.get("function"), dict) else c
        name = str(fn.get("name") or c.get("name") or "")
        args = _normalize_tool_args(
            fn.get("arguments")
            if fn.get("arguments") is not None else c.get("arguments_json"))
        cid = str(c.get("id") or "")
        parts.append([cid, name, args])
    if not parts:
        return ""
    try:
        return "__calls__" + json.dumps(sorted(parts), sort_keys=True)
    except (TypeError, ValueError):
        return "__calls__" + repr(parts)


class _ProgressTouchProxy:
    """Forward a response while touching the attempt's progress watchdog for
    every non-comment stream line (R10-F02 stall detection)."""

    def __init__(self, resp, touch):
        self._resp = resp
        self._touch = touch

    def iter_lines(self, *args, **kwargs):
        for raw in self._resp.iter_lines(*args, **kwargs):
            text = (raw.decode("utf-8", "replace")
                    if isinstance(raw, bytes) else str(raw or ""))
            if text and not text.startswith(":"):
                try:
                    self._touch()
                except Exception:
                    pass
            yield raw

    def close(self):
        return self._resp.close()

    def __getattr__(self, name):
        return getattr(self._resp, name)


class _BaseTransportMixin:
    """Reasoning carry-forward and the native SSE streaming loop."""

    def _run_native_stream(self, r, *, parse_stream_fn, stream_cancelled_cls,
                           stream_error_cls, on_json_fallback, native: bool,
                           prompt_est: int, t0: float, external_cancel,
                           on_stream, provider_name: str,
                           on_parsed_extra=None,
                           reasoning_transport: str = "") -> str:
        """Shared streaming loop for native transports (Gemini / OpenAI Responses)."""
        sink = self.stream_callback
        out_parts: list[str] = []
        reasoning_parts: list[str] = []
        pending_reasoning: list[str] = []
        pending_content: list[str] = []
        chunks = 0
        counted_chars = 0
        started = time.monotonic()
        last_emit = started
        cancelled = False

        def emit(final: bool = False) -> None:
            nonlocal pending_reasoning, pending_content, chunks, last_emit
            rtext = "".join(pending_reasoning)
            ctext = "".join(pending_content)
            if not (rtext or ctext or final):
                return
            now = time.monotonic()
            elapsed = max(now - (self.first_token_at or started), 0.001)
            cpt = self.chars_per_token or CHARS_PER_TOKEN
            # Cumulative tokens since the FIRST token (not the 0.1s delta), so
            # `tokens_so_far` and `tok_per_sec` are honest live counters.
            tokens = int(counted_chars / cpt) if not final else \
                int(self.last_completion_tokens or 0)
            if not tokens:
                tokens = 1
            phase = ("reasoning" if rtext and not ctext else
                     "content" if ctext else (self.stream_phase or "content"))
            self.stream_phase = phase
            self.last_stream_reasoning = (
                self.last_stream_reasoning + rtext)[-_STREAM_LIVE_BUFFER:]
            self.last_stream_content = (
                self.last_stream_content + ctext)[-_STREAM_LIVE_BUFFER:]
            self.last_stream_tokens = tokens
            self.last_stream_tok_per_s = tokens / elapsed if tokens else 0.0
            pending_reasoning, pending_content = [], []
            chunks = 0
            last_emit = now
            self._emit_stream_event({
                "kind": "llm_stream", "phase": phase,
                "delta_reasoning": rtext, "delta_content": ctext,
                "tokens_so_far": tokens,
                "tok_per_sec": round(self.last_stream_tok_per_s, 1),
                "elapsed_s": round(now - started, 3),
                "site": self.site or "call",
                "model": str(getattr(self.cfg, "model", "") or ""),
            }, callback=on_stream)

        def on_text(delta: str) -> None:
            nonlocal chunks, counted_chars
            if self.first_token_at is None:
                self.first_token_at = time.monotonic()
            out_parts.append(delta)
            pending_content.append(delta)
            counted_chars += len(delta)
            if sink is not None:
                try:
                    sink(delta)
                except Exception:
                    pass
            elif self.echo_stream:
                sys.stdout.write(delta)
                sys.stdout.flush()
            chunks += 1
            now = time.monotonic()
            if chunks >= 15 or (pending_reasoning or pending_content) \
                    and now - last_emit >= 0.1:
                emit()

        def on_reasoning(delta: str) -> None:
            nonlocal chunks, counted_chars
            if self.first_token_at is None:
                self.first_token_at = time.monotonic()
            reasoning_parts.append(delta)
            pending_reasoning.append(delta)
            counted_chars += len(delta)
            chunks += 1
            now = time.monotonic()
            if chunks >= 15 or (pending_reasoning or pending_content) \
                    and now - last_emit >= 0.1:
                emit()

        def cancel_check() -> bool:
            if self._cancel_requested(external_cancel):
                return True
            fired = getattr(self, "_watch_fired", None)
            return bool(fired()) if callable(fired) else False

        with self._active_response_lock:
            self._active_response = r
        try:
            if self._response_is_json(r):
                try:
                    return on_json_fallback(r.json())
                finally:
                    _close(r)
            touch = getattr(self, "_progress_touch", None)
            stream_resp = (_ProgressTouchProxy(r, touch)
                           if callable(touch) else r)
            parsed = parse_stream_fn(
                stream_resp, on_text=on_text, on_reasoning=on_reasoning,
                cancel_check=cancel_check)
        except stream_cancelled_cls:
            cancelled = True
            parsed = {"text": "".join(out_parts),
                      "reasoning": "".join(reasoning_parts),
                      "tool_calls": [], "finish_reason": "", "usage": {}}
        except stream_error_cls as e:
            low = (getattr(e, "err_type", "") or str(e)).lower()
            text = "".join(out_parts)
            reasoning_text = "".join(reasoning_parts)
            if out_parts or reasoning_parts:
                # Partial text/reasoning was already emitted to the caller:
                # NEVER retry or re-emit it (WP-9105 5A). Surface a
                # non-retryable LLMError and keep the partial reply in
                # `partial_text` so Gemini and OpenAI Responses both fail fast
                # with zero retries.
                self.partial_text = text
                self.last_reasoning_chars = len(reasoning_text)
                self.stream_tokens_committed = True
                self.stream_truncated = True
                self.last_stream_content = text[-_STREAM_LIVE_BUFFER:]
                self.last_stream_reasoning = reasoning_text[-_STREAM_LIVE_BUFFER:]
                err = LLMError(
                    f"{provider_name} stream error after partial output: {e}")
                err.retryable = False
                err.hard_quota = False
                err.tokens_committed = True
                raise err from e
            if any(w in low for w in ("overload", "rate_limit",
                                      "resource_exhausted", "unavailable")):
                raise _Transient(f"{provider_name} stream error: {e}",
                                 retry_after=None, rate_limited=True) from e
            raise LLMError(f"{provider_name} stream error: {e}") from e
        finally:
            with self._active_response_lock:
                if self._active_response is r:
                    self._active_response = None
            _close(r)

        if cancelled:
            self.partial_text = parsed["text"]
            self.last_reasoning_chars = len(parsed["reasoning"])
            self.last_stream_content = parsed["text"][-_STREAM_LIVE_BUFFER:]
            self.last_stream_reasoning = parsed["reasoning"][-_STREAM_LIVE_BUFFER:]
            raise RunCancelledError(
                "Stopped by user; the partial reply is kept in "
                "client.partial_text.")

        text = parsed["text"]
        reasoning_text = parsed["reasoning"]
        self.last_finish_reason = parsed["finish_reason"]
        if parsed["finish_reason"] == "length":
            self.stream_truncated = True
        self.last_reasoning_chars = len(reasoning_text)
        self.partial_text = text
        # WP-91103B: the streamed parse is the authoritative final view of
        # the turn -- publish its tool calls exactly like the buffered
        # consumers do, or a native streaming run (Gemini) would silently
        # drop every delegated call and never dispatch it.
        self.last_tool_calls = list(parsed.get("tool_calls") or [])
        if native and parsed.get("tool_calls"):
            text = parsed["tool_calls"][0]["arguments_json"]
            if self._native_ok is None and text:
                self._native_ok = True
        if on_parsed_extra is not None:
            on_parsed_extra(parsed, text)
        elif reasoning_transport:
            self._record_reasoning(
                text, reasoning_transport, parsed.get("reasoning_items"),
                reasoning_text)

        if sink is None and self.echo_stream:
            sys.stdout.write("\n")

        self._account(parsed.get("usage") or {}, None, time.time() - t0,
                      prompt_est, text)
        emit(final=True)
        self.last_stream_content = text
        self.last_stream_reasoning = reasoning_text[-_STREAM_LIVE_BUFFER:]
        self.last_stream_tokens = int(self.last_completion_tokens or 0)
        self.last_stream_tok_per_s = self.last_tok_per_s
        return text

    def _begin_native_call(self, stream: bool, prompt_est: int) -> float:
        start_cb = self.on_start
        if start_cb is not None:
            try:
                start_cb({"provider": self.provider_label(),
                          "model": self.cfg.model,
                          "phase": self.site or "call",
                          "stream": bool(stream)})
            except Exception:
                pass
        t0 = time.time()
        self.request_started_at = time.monotonic()
        self.stream_truncated = False
        self.partial_text = ""
        self.stream_repetition = False
        self.stream_phase = ""
        self.last_stream_reasoning = ""
        self.last_stream_content = ""
        self.last_stream_tokens = 0
        self.last_stream_tok_per_s = 0.0
        self.first_token_at = None
        self.last_finish_reason = ""
        self.last_reasoning_chars = 0
        return t0

    def _attach_cached_reasoning_items(self, msgs: list[dict],
                                       transport: str = "") -> list[dict]:
        """Re-attach a prior assistant turn's opaque reasoning to the same
        transport's next request.  Reasoning is never merged into `content`."""
        out: list[dict] = []
        for msg in msgs:
            if (isinstance(msg, dict) and msg.get("role") == "assistant"
                    and not msg.get("reasoning_items")
                    and not msg.get("encrypted_reasoning")
                    and not msg.get("reasoning_content")):
                key = _turn_key(msg.get("content"), msg.get("tool_calls"))
                entry = self._reasoning_by_text.get(key) if key else None
                if entry is not None and (not transport
                                          or entry.get("transport") == transport):
                    copy_msg = dict(msg)
                    reasoning_text = str(entry.get("text") or "")
                    if transport == "openai":
                        if reasoning_text:
                            copy_msg["reasoning_content"] = reasoning_text
                    else:
                        copy_msg["reasoning_items"] = list(
                            entry.get("items") or [])
                        if reasoning_text and transport == "openai-responses":
                            copy_msg["reasoning_content"] = reasoning_text
                    out.append(copy_msg)
                    continue
                if transport == "openai-responses" and key \
                        and key in self._responses_reasoning_by_text:
                    copy_msg = dict(msg)
                    copy_msg["reasoning_items"] = list(
                        self._responses_reasoning_by_text[key])
                    out.append(copy_msg)
                    continue
            out.append(msg)
        return out

    def _record_reasoning(self, text: str, transport: str,
                          items: list[dict] | None,
                          reasoning_text: str = "",
                          tool_calls=None) -> None:
        """Remember the opaque reasoning from one assistant turn (bounded).

        Keyed by the turn's visible text, or (for a pure tool-call turn whose
        content is empty) by its tool-call digest, so the signed thinking
        blocks survive the next tool turn (ARCH-12)."""
        opaque = [dict(item) for item in (items or ())
                  if isinstance(item, dict)]
        self.last_reasoning_items = opaque
        key = _turn_key(text, tool_calls)
        if not key:
            return
        self._reasoning_by_text[key] = {
            "transport": transport,
            "items": opaque,
            "text": str(reasoning_text or ""),
        }
        if len(self._reasoning_by_text) > 32:
            oldest = next(iter(self._reasoning_by_text))
            self._reasoning_by_text.pop(oldest, None)
        if transport == "openai-responses" and opaque:
            self._responses_reasoning_by_text[key] = list(opaque)
            if len(self._responses_reasoning_by_text) > 32:
                oldest = next(iter(self._responses_reasoning_by_text))
                self._responses_reasoning_by_text.pop(oldest, None)

    def _record_responses_state(self, parsed: dict, text: str) -> None:
        self.last_response_id = str(parsed.get("id") or "")
        self._record_reasoning(
            text, "openai-responses", parsed.get("reasoning_items"),
            parsed.get("reasoning") or "", tool_calls=parsed.get("tool_calls"))

    @staticmethod
    def _response_content_type(response) -> str:
        """Lower-case Content-Type of a response ('' when absent)."""
        try:
            headers = getattr(response, "headers", None) or {}
            value = headers.get("Content-Type") or headers.get("content-type")
        except Exception:
            value = ""
        return str(value or "").strip().lower()

    @classmethod
    def _response_is_sse(cls, response) -> bool:
        return cls._response_content_type(response).startswith(
            "text/event-stream")

    @classmethod
    def _response_is_json(cls, response) -> bool:
        ctype = cls._response_content_type(response)
        return ctype.startswith("application/json") or ctype.endswith("+json")
