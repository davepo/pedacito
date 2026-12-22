"""Native Anthropic ``/v1/messages`` transport."""
from __future__ import annotations

import sys
import time

from ..diagnostics import _close, _hosted_sampling, _omit_hosted_temp, _oom_hint
from ..errors import LLMError, RunCancelledError, _Transient
from ..routing import requests
from ..streaming import _STREAM_LIVE_BUFFER
from ..tokens import CHARS_PER_TOKEN, estimate_messages
from .http import _classify_error


class _AnthropicTransportMixin:
    """One native ``/v1/messages`` request (buffered or SSE)."""

    @staticmethod
    def _anthropic_text(parsed: dict, native: bool) -> str:
        """The reply text from a parsed Anthropic message: the forced tool's
        arguments in native mode, else the plain text."""
        if native:
            calls = parsed.get("tool_calls") or []
            if calls:
                return calls[0].get("arguments_json") or ""
        return parsed.get("text") or ""

    def _chat_once_anthropic(self, messages: list[dict], max_tokens: int,
                             schema: dict | None = None, stream: bool = False,
                             disable_thinking: bool | None = None,
                             thinking_level: str | None = None,
                             json_schema: dict | None = None,
                             cancel_event=None, on_stream=None,
                             _count_call: bool = True,
                             trip_circuit: bool = True,
                             cost_decision=None, tools=None,
                             tool_choice=None) -> str:
        """One native /v1/messages request (see `_chat_once` for the contract).

        Step schemas become a forced `step` tool (Anthropic has no
        response_format); the reply text is the tool's JSON arguments, so
        `chat_json` parses it unchanged. Retries on a cache_control 400 by
        disabling markers; 429/529 surface as transient for the `chat()`
        retry loop and a context-overflow 400 as `ContextOverflowError`.
        """
        from ... import transport_anthropic
        from ...providers import cache_mode_for

        external_cancel = (cancel_event if cancel_event is not None
                           else getattr(self, "cancel_event", None))
        fmt_schema = json_schema if json_schema is not None else schema
        msgs = self._attach_cached_reasoning_items(
            [dict(m) for m in messages], transport="anthropic")
        want_off = (disable_thinking if disable_thinking is not None
                    else self.cfg.disable_thinking)

        native = (fmt_schema is not None and not stream
                  and "action" in (fmt_schema.get("properties") or {}))
        openai_tools = None
        openai_tool_choice = None
        if tools is not None:
            openai_tools = tools
            openai_tool_choice = tool_choice if tool_choice is not None else None
        elif native:
            openai_tools = [{"type": "function", "function": {
                "name": "step",
                "description": "Choose the next action for the task.",
                "parameters": fmt_schema}}]
            openai_tool_choice = {"type": "function", "function": {"name": "step"}}

        # Outbound secret guard on the OpenAI-shaped messages, before they are
        # translated (the scanner understands tool_calls, not tool_use).
        msgs = self._apply_outbound_guard({"messages": msgs}).get("messages", msgs)

        cache_enabled = (cache_mode_for(self.cfg) == "explicit"
                         and not self._cache_markers_rejected)
        cache_ttl = (getattr(self.cfg, "prompt_cache_ttl", "5m")
                     or "5m").strip().lower()
        if cache_ttl not in ("5m", "1h"):
            cache_ttl = "5m"
        if cache_enabled:
            msgs = self.context_manager.apply_cache_breakpoints(
                msgs, provider="anthropic", ttl=cache_ttl)

        # Hosted sampling: omit temperature unless opted in, and never send
        # below 1.0 to Claude 4.7+ (the provider table's omit_temperature).
        hosted, pinned_temp = _hosted_sampling(self.cfg)
        omit_temp = _omit_hosted_temp(self.cfg, hosted, pinned_temp)
        temp = (pinned_temp if pinned_temp is not None
                else self._temp_override if self._temp_override is not None
                else self.cfg.temperature)
        if omit_temp or (self._provider().omit_temperature and float(temp) < 1.0):
            temp = None

        effective_effort = self._routed_effort(cost_decision)
        want_off = want_off or effective_effort == "off"
        payload = transport_anthropic.build_payload(
            self.cfg, msgs, max_tokens, stream=stream, disable_thinking=want_off,
            tools=openai_tools, tool_choice=openai_tool_choice, temperature=temp,
            cache_enabled=cache_enabled, cache_ttl=cache_ttl,
            effective_effort=effective_effort,
            thinking_level=thinking_level,
            model=self._routed_wire_model(cost_decision))
        headers = transport_anthropic.build_headers(self._bound_api_key,
                                                    ttl=cache_ttl,
                                                    idempotency_key=self.idempotency_key())
        endpoint_url = transport_anthropic.messages_endpoint(self.cfg.base_url)

        if self._cutover_prepare_for_transport(
                payload=payload, messages=msgs,
                max_tokens=int(payload.get("max_tokens") or max_tokens or 0),
                endpoint=endpoint_url, cost_decision=cost_decision,
                effort=effective_effort):
            # Return to the transport dispatcher so cross-transport cutovers
            # (e.g. Anthropic -> OpenAI-compatible) render for the new route.
            return self._chat_once(
                messages, max_tokens, schema=schema, stream=stream,
                disable_thinking=disable_thinking, thinking_level=thinking_level,
                json_schema=json_schema, cancel_event=cancel_event,
                on_stream=on_stream, _count_call=_count_call,
                trip_circuit=trip_circuit, tools=tools, tool_choice=tool_choice)
        # WP-9208: reserve AFTER complete payload rendering.
        self._reserve_rendered_attempt(
            payload=payload,
            messages=msgs,
            max_tokens=int(payload.get("max_tokens") or max_tokens or 0),
            endpoint=endpoint_url,
            cost_decision=cost_decision,
            effort=effective_effort,
        )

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
        if _count_call:
            with self._stats_lock:
                self.stats["calls"] += 1
        self.request_started_at = time.monotonic()
        self.stream_truncated = False
        self.stream_tokens_committed = False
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

        prompt_est = estimate_messages(msgs, self.estimate_tokens)

        if not stream:
            self._mark_attempt_dispatched()
            try:
                r = self._anthropic_post(payload, headers, stream=False,
                                         trip_circuit=trip_circuit)
            except LLMError as e:
                self._handle_transport_exception(e)
                if self._cache_markers_rejected_by(e) and cache_enabled:
                    self._cache_markers_rejected = True
                    print("[this server rejected explicit cache_control "
                          "markers; retrying without them]", file=sys.stderr)
                    return self._chat_once_anthropic(
                        messages, max_tokens, schema=schema, stream=stream,
                        disable_thinking=disable_thinking, json_schema=json_schema,
                        cancel_event=cancel_event, on_stream=on_stream,
                        thinking_level=thinking_level,
                        _count_call=False, trip_circuit=trip_circuit,
                        cost_decision=cost_decision, tools=tools,
                        tool_choice=tool_choice)
                raise
            except Exception as e:
                self._handle_transport_exception(e)
                raise
            try:
                data = self._parse_json_response(r, provider_name="Anthropic")
            except Exception as e:
                self._handle_transport_exception(e)
                raise
            finally:
                _close(r)
            return self._consume_anthropic_data(
                data, native=native, prompt_est=prompt_est, t0=t0)

        # Streaming.
        sink = self.stream_callback
        out_parts: list[str] = []
        reasoning_parts: list[str] = []
        pending_reasoning: list[str] = []
        pending_content: list[str] = []
        chunks = 0
        counted_chars = 0
        events = 0
        started = time.monotonic()
        last_emit = started
        cancelled = False

        def emit(final: bool = False) -> None:
            nonlocal pending_reasoning, pending_content, chunks, last_emit, events
            rtext = "".join(pending_reasoning)
            ctext = "".join(pending_content)
            if not (rtext or ctext or final):
                return
            now = time.monotonic()
            elapsed = max(now - (self.first_token_at or started), 0.001)
            cpt = self.chars_per_token or CHARS_PER_TOKEN
            # Cumulative tokens since the FIRST token, not the 0.1s delta.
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
            events += 1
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
            nonlocal chunks, last_emit, counted_chars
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
            nonlocal chunks, last_emit, counted_chars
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

        self._mark_attempt_dispatched()
        try:
            r = self._anthropic_post(payload, headers, stream=True,
                                     trip_circuit=trip_circuit)
        except LLMError as e:
            self._handle_transport_exception(e)
            if self._cache_markers_rejected_by(e) and cache_enabled:
                self._cache_markers_rejected = True
                print("[this server rejected explicit cache_control markers; "
                      "retrying without them]", file=sys.stderr)
                return self._chat_once_anthropic(
                    messages, max_tokens, schema=schema, stream=stream,
                    disable_thinking=disable_thinking, json_schema=json_schema,
                    cancel_event=cancel_event, on_stream=on_stream,
                    thinking_level=thinking_level,
                    _count_call=False, trip_circuit=trip_circuit,
                    cost_decision=cost_decision, tools=tools,
                    tool_choice=tool_choice)
            raise
        except Exception as e:
            self._handle_transport_exception(e)
            raise

        seen_tool = [False]
        saw_message_stop = [False]
        _touch_progress = getattr(self, "_progress_touch", None)

        class _AnthropicStreamProxy:
            def __init__(self, resp):
                self._resp = resp

            def iter_lines(self, *args, **kwargs):
                for raw in self._resp.iter_lines(*args, **kwargs):
                    line = (raw.decode("utf-8", "replace")
                            if isinstance(raw, bytes) else str(raw or ""))
                    if line and not line.startswith(":") and callable(
                            _touch_progress):
                        _touch_progress()
                    if "message_stop" in line:
                        saw_message_stop[0] = True
                    if line.startswith("data:") and (
                        "input_json_delta" in line or '"tool_use"' in line
                    ):
                        seen_tool[0] = True
                    yield raw

            def close(self):
                return self._resp.close()

            def __getattr__(self, name):
                return getattr(self._resp, name)

        dropped: Exception | None = None
        with self._active_response_lock:
            self._active_response = r
        try:
            if self._response_is_json(r):
                # A server (or test) answered a stream request with JSON.
                try:
                    data = self._parse_json_response(r, provider_name="Anthropic")
                    out_text = self._consume_anthropic_data(
                        data, native=native, prompt_est=prompt_est, t0=t0)
                    self.stream_tokens_committed = bool(
                        (out_text or "").strip() or self.last_tool_calls)
                    return out_text
                except Exception as e:
                    if (
                        self._active_reservation is not None
                        or self._active_ledger_reservation is not None
                    ):
                        self._handle_transport_exception(e)
                    raise
                finally:
                    _close(r)
            parsed = transport_anthropic.parse_sse_stream(
                _AnthropicStreamProxy(r), on_text=on_text,
                on_reasoning=on_reasoning, cancel_check=cancel_check)
        except transport_anthropic.StreamCancelled:
            cancelled = True
            parsed = {"text": "".join(out_parts),
                      "reasoning": "".join(reasoning_parts),
                      "tool_calls": [], "finish_reason": "", "usage": {}}
        except transport_anthropic.StreamError as e:
            low = (e.err_type or "").lower()
            committed = bool(out_parts or reasoning_parts or seen_tool[0])
            if committed:
                # Partial output (text/reasoning/tool deltas) was already
                # emitted: raise non-retryable so the partial reply is NEVER
                # retried or re-emitted by _execute_with_retry.
                text = "".join(out_parts)
                reasoning_text = "".join(reasoning_parts)
                self.partial_text = text
                self.stream_tokens_committed = True
                self.stream_truncated = True
                self.last_reasoning_chars = len(reasoning_text)
                self.last_stream_content = text[-_STREAM_LIVE_BUFFER:]
                self.last_stream_reasoning = reasoning_text[-_STREAM_LIVE_BUFFER:]
                raise _classify_error(
                    LLMError(
                        f"Anthropic stream error after partial output: {e}"),
                    retryable=False, hard_quota=False,
                    tokens_committed=True) from e
            if "overload" in low or "rate_limit" in low:
                raise _classify_error(
                    _Transient(f"Anthropic stream error: {e}",
                               retry_after=None, rate_limited=True),
                    retryable=True, hard_quota=False) from e
            raise _classify_error(
                LLMError(f"Anthropic stream error: {e}"),
                retryable=False, hard_quota=False) from e
        except requests.exceptions.RequestException as e:
            if self._cancel_requested(external_cancel):
                cancelled = True
                parsed = {"text": "".join(out_parts),
                          "reasoning": "".join(reasoning_parts),
                          "tool_calls": [], "finish_reason": "", "usage": {}}
            else:
                dropped = e
                parsed = {"text": "".join(out_parts),
                          "reasoning": "".join(reasoning_parts),
                          "tool_calls": [], "finish_reason": "", "usage": {}}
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

        if dropped is not None:
            self._record_failure()
            text = parsed["text"]
            reasoning_text = parsed["reasoning"]
            committed = bool(text.strip() or reasoning_text or seen_tool[0])
            self.partial_text = text
            self.last_reasoning_chars = len(reasoning_text)
            self.stream_tokens_committed = committed
            self.last_stream_content = text[-_STREAM_LIVE_BUFFER:]
            self.last_stream_reasoning = reasoning_text[-_STREAM_LIVE_BUFFER:]
            if isinstance(dropped, requests.exceptions.Timeout):
                err = self._timeout_error(self._effective_timeout())
                err.retryable = False
                err.non_replayable = True
                err.hard_quota = False
                err.tokens_committed = committed
                raise _classify_error(
                    err,
                    retryable=False,
                    hard_quota=False,
                    tokens_committed=committed,
                    unbilled=False,
                    post_accept_ambiguous=True,
                ) from dropped
            if text.strip() and not seen_tool[0]:
                self.stream_truncated = True
                self._account({}, None, time.time() - t0, prompt_est, text)
                emit(final=True)
                self.last_stream_content = text
                self.last_stream_reasoning = reasoning_text[-_STREAM_LIVE_BUFFER:]
                self.last_stream_tokens = int(self.last_completion_tokens or 0)
                self.last_stream_tok_per_s = self.last_tok_per_s
                print(
                    f"\n[connection dropped mid-reply ({type(dropped).__name__}); "
                    "treating the reply as cut off]",
                    file=sys.stderr,
                )
                return text
            oom = _oom_hint(str(dropped))
            raise _classify_error(
                LLMError(
                    f"The connection to {self.cfg.base_url} dropped mid-reply "
                    f"({type(dropped).__name__}: {str(dropped)[:160]}).{oom}"),
                retryable=(not committed) and not bool(oom),
                hard_quota=False,
                tokens_committed=committed,
            ) from dropped

        text = parsed["text"]
        reasoning_text = parsed["reasoning"]
        self.last_finish_reason = parsed["finish_reason"]
        if parsed["finish_reason"] == "length":
            self.stream_truncated = True
        self.last_reasoning_chars = len(reasoning_text)
        self.partial_text = text
        self.last_tool_calls = list(parsed.get("tool_calls") or [])
        self.stream_tokens_committed = bool(
            text.strip() or reasoning_text or self.last_tool_calls)
        if not saw_message_stop[0] and not parsed["finish_reason"]:
            self.stream_truncated = True
            self._record_failure()
            self._retain_ambiguous_attempt(reason="anthropic_truncated_sse")
            emit(final=True)
            raise _classify_error(
                LLMError(
                    "Anthropic stream ended prematurely (truncated SSE "
                    "without message_stop or stop_reason)."),
                retryable=False,
                hard_quota=False,
                tokens_committed=self.stream_tokens_committed,
                unbilled=False,
                post_accept_ambiguous=True,
            )
        if native and parsed.get("tool_calls"):
            text = parsed["tool_calls"][0]["arguments_json"]
            if self._native_ok is None and text:
                self._native_ok = True

        self._record_reasoning(text, "anthropic",
                               parsed.get("reasoning_items"), reasoning_text,
                               tool_calls=parsed.get("tool_calls"))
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

    def _consume_anthropic_data(self, data: dict, *, native: bool,
                                prompt_est: int, t0: float) -> str:
        """Parse one buffered /v1/messages body into text + telemetry."""
        from ... import transport_anthropic
        parsed = transport_anthropic.parse_json_response(data)
        self.last_finish_reason = parsed["finish_reason"]
        if parsed["finish_reason"] == "length":
            self.stream_truncated = True
        text = self._anthropic_text(parsed, native)
        if native and self._native_ok is None and text:
            self._native_ok = True
        self.last_tool_calls = list(parsed.get("tool_calls") or [])
        self.last_reasoning_chars = len(parsed.get("reasoning") or "")
        self._record_reasoning(text, "anthropic",
                               parsed.get("reasoning_items"),
                               parsed.get("reasoning") or "",
                               tool_calls=parsed.get("tool_calls"))
        self._account(parsed.get("usage") or {}, None, time.time() - t0,
                      prompt_est, text)
        return text

    # ------------------------------------------------------------------- Gemini
    # Native /v1beta generateContent transport.
