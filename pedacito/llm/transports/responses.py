"""Opt-in OpenAI ``/v1/responses`` transport."""
from __future__ import annotations

import time

from ..diagnostics import _close, _hosted_sampling, _omit_hosted_temp
from ..errors import LLMError, _Transient
from ..routing import _is_local_server
from ..tokens import estimate_messages
from .http import _classify_error


class _ToolDeltaTrackingProxy:
    """Notes OpenAI Responses tool-call SSE deltas while forwarding ``iter_lines``.

    Tool-call deltas (``response.output_item.added`` / ``function_call`` and
    ``response.function_call_arguments.delta``) are parsed inside
    ``transport_openai.parse_sse_stream`` and never reach ``on_text`` /
    ``on_reasoning``, so a committed tool-call partial that is followed by an
    SSE ``error`` would otherwise look like a clean (retryable) 0-token drop.
    This proxy flags any emitted tool-call delta on ``self`` so
    ``_guard_native_stream`` can treat the subsequent ``StreamError`` as
    non-retryable (WP-9105 5A)."""

    def __init__(self, resp, on_tool_delta):
        self._resp = resp
        self._on_tool_delta = on_tool_delta

    def iter_lines(self, *args, **kwargs):
        for raw in self._resp.iter_lines(*args, **kwargs):
            text = (raw.decode("utf-8", "replace")
                    if isinstance(raw, bytes) else str(raw or ""))
            if text.startswith("data:") and (
                '"functionCall"' in text
                or '"response.function_call_arguments.delta"' in text
                or ('"response.output_item.added"' in text
                    and '"function_call"' in text)
            ):
                self._on_tool_delta()
            yield raw

    def close(self):
        return self._resp.close()

    def __getattr__(self, name):
        return getattr(self._resp, name)


class _OpenAIResponsesTransportMixin:
    """One OpenAI ``/v1/responses`` request."""

    def _chat_once_openai_responses(
        self, messages: list[dict], max_tokens: int,
        schema: dict | None = None, stream: bool = False,
        disable_thinking: bool | None = None,
        thinking_level: str | None = None,
        json_schema: dict | None = None,
        cancel_event=None, on_stream=None,
        _count_call: bool = True,
        trip_circuit: bool = True,
        cost_decision=None,
        tools=None,
        tool_choice=None,
    ) -> str:
        """One OpenAI ``/v1/responses`` request."""
        from ... import transport_openai
        from ...providers import cache_key

        external_cancel = (cancel_event if cancel_event is not None
                           else getattr(self, "cancel_event", None))
        fmt_schema = json_schema if json_schema is not None else schema
        msgs = self._attach_cached_reasoning_items(
            [dict(m) for m in messages], transport="openai-responses")
        want_off = (disable_thinking if disable_thinking is not None
                    else self.cfg.disable_thinking)
        effective_effort = self._routed_effort(cost_decision)
        want_off = want_off or effective_effort == "off"

        native = self._native_for(schema, stream)
        openai_tools = None
        openai_tool_choice = None
        resp_schema = None
        if tools is not None:
            openai_tools = tools
            openai_tool_choice = tool_choice if tool_choice is not None else None
        elif native:
            openai_tools = [{"type": "function", "function": {
                "name": "step",
                "description": "Choose the next action for the task.",
                "parameters": fmt_schema}}]
            openai_tool_choice = {"type": "function", "function": {"name": "step"}}
        elif fmt_schema is not None and self.cfg.json_mode != "object":
            resp_schema = fmt_schema

        msgs = self._apply_outbound_guard({"messages": msgs}).get("messages", msgs)

        hosted, pinned_temp = _hosted_sampling(self.cfg)
        omit_temp = _omit_hosted_temp(self.cfg, hosted, pinned_temp)
        temp = (pinned_temp if pinned_temp is not None
                else self._temp_override if self._temp_override is not None
                else self.cfg.temperature)
        if omit_temp:
            temp = None

        pkey = ""
        is_local = _is_local_server(self.cfg)
        cache_provider = (str(getattr(self.cfg, "provider", "") or "")
                         or ("local" if is_local else "openai"))
        tagged_msgs = self.context_manager.apply_cache_breakpoints(
            msgs, provider=cache_provider,
            ttl=str(getattr(self.cfg, "prompt_cache_ttl", "5m") or "5m"))
        cache_hint = dict(
            tagged_msgs[0].get("_pedacito_cache") or {}) if tagged_msgs else {}
        msgs = tagged_msgs
        for message in msgs:
            message.pop("_pedacito_cache", None)
            message.pop("cache_control", None)
        if getattr(self.cfg, "prompt_cache_key", "") and not is_local:
            pkey = cache_key(self.cfg)
        elif cache_hint.get("prompt_cache_key") and not is_local:
            from ...providers import provider_for
            if provider_for(self.cfg.base_url,
                            self.cfg.model).cache_key_ok:
                pkey = str(cache_hint["prompt_cache_key"])

        payload = transport_openai.build_request(
            self.cfg, msgs, max_tokens, stream=stream, disable_thinking=want_off,
            tools=openai_tools, tool_choice=openai_tool_choice, temperature=temp,
            prompt_cache_key=pkey, json_schema=resp_schema,
            effective_effort=effective_effort,
            thinking_level=thinking_level,
            previous_response_id=self.last_response_id or None,
            model=self._routed_wire_model(cost_decision))
        service_tier = self._openai_service_tier(cost_decision)
        if service_tier:
            payload["service_tier"] = service_tier
        headers = transport_openai.build_headers(
            self._bound_api_key, idempotency_key=self.idempotency_key())
        url = transport_openai.responses_endpoint(self.cfg.base_url)

        if self._cutover_prepare_for_transport(
                payload=payload, messages=msgs,
                max_tokens=int(payload.get("max_output_tokens") or max_tokens or 0),
                endpoint=url, cost_decision=cost_decision,
                effort=effective_effort):
            # Return to the transport dispatcher so cross-transport cutovers
            # (e.g. Responses -> OpenAI-compatible) render for the new route.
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
            max_tokens=int(payload.get("max_output_tokens") or max_tokens or 0),
            endpoint=url,
            cost_decision=cost_decision,
            effort=effective_effort,
        )

        if _count_call:
            with self._stats_lock:
                self.stats["calls"] += 1
        prompt_est = estimate_messages(msgs, self.estimate_tokens)
        t0 = self._begin_native_call(stream, prompt_est)
        self.stream_tokens_committed = False
        auth_hint = (
            "OpenAI rejected the credentials\n"
            "  - Set your key via OPENAI_API_KEY (or api_key_env), or api_key / "
            "api_key_keyring in the profile.")

        if not stream:
            self._mark_attempt_dispatched()
            try:
                r = self._native_http_post(url, payload, headers, stream=False,
                                           auth_hint=auth_hint,
                                           trip_circuit=trip_circuit)
            except Exception as e:
                self._handle_transport_exception(e)
                raise
            try:
                with self._active_response_lock:
                    self._active_response = r
                if self._response_is_sse(r):
                    return self._guard_native_stream(
                        lambda: self._run_native_stream_resilient(
                            r,
                            parse_stream_fn=transport_openai.parse_sse_stream,
                            stream_cancelled_cls=transport_openai.StreamCancelled,
                            stream_error_cls=transport_openai.StreamError,
                            on_json_fallback=lambda d: self._consume_openai_responses_data(
                                d, native=native, prompt_est=prompt_est, t0=t0),
                            native=native, prompt_est=prompt_est, t0=t0,
                            external_cancel=external_cancel, on_stream=on_stream,
                            provider_name="OpenAI Responses", stream=False,
                            on_parsed_extra=self._record_responses_state))
                data = self._parse_json_response(r, provider_name="OpenAI Responses")
            except Exception as e:
                if (
                    self._active_reservation is not None
                    or self._active_ledger_reservation is not None
                ):
                    self._handle_transport_exception(e)
                raise
            finally:
                with self._active_response_lock:
                    if self._active_response is r:
                        self._active_response = None
                _close(r)
            return self._consume_openai_responses_data(
                data, native=native, prompt_est=prompt_est, t0=t0)

        self._mark_attempt_dispatched()
        try:
            r = self._native_http_post(url, payload, headers, stream=True,
                                       auth_hint=auth_hint,
                                       trip_circuit=trip_circuit)
        except Exception as e:
            self._handle_transport_exception(e)
            raise
        r = self._track_tool_deltas(r)
        try:
            return self._guard_native_stream(
                lambda: self._run_native_stream_resilient(
                    r,
                    parse_stream_fn=transport_openai.parse_sse_stream,
                    stream_cancelled_cls=transport_openai.StreamCancelled,
                    stream_error_cls=transport_openai.StreamError,
                    on_json_fallback=lambda d: self._consume_openai_responses_data(
                        d, native=native, prompt_est=prompt_est, t0=t0),
                    native=native, prompt_est=prompt_est, t0=t0,
                    external_cancel=external_cancel, on_stream=on_stream,
                    provider_name="OpenAI Responses", stream=True,
                    on_parsed_extra=self._record_responses_state))
        except Exception as e:
            if (
                self._active_reservation is not None
                or self._active_ledger_reservation is not None
            ):
                self._handle_transport_exception(e)
            raise

    def _guard_native_stream(self, call):
        """Run a ``_run_native_stream_resilient`` invocation and turn an SSE
        rate-limit ``StreamError`` that arrived AFTER partial output (text,
        reasoning, or a committed tool-call delta) into a non-retryable
        ``LLMError``, so committed output is never re-emitted by
        ``_execute_with_retry`` (WP-9105 5A)."""
        try:
            return call()
        except _Transient as e:
            if getattr(e, "rate_limited", False) and (
                    self.first_token_at is not None
                    or getattr(self, "stream_tokens_committed", False)):
                self.stream_tokens_committed = True
                self.stream_truncated = True
                raise _classify_error(
                    LLMError(
                        f"OpenAI Responses stream error after partial "
                        f"output: {e}"),
                    retryable=False, hard_quota=False,
                    tokens_committed=True) from e
            raise

    def _track_tool_deltas(self, resp):
        """Wrap a streamed Responses response so any committed tool-call SSE
        delta marks ``stream_tokens_committed`` (see ``_ToolDeltaTrackingProxy``)."""
        def _on_tool_delta() -> None:
            self.stream_tokens_committed = True

        return _ToolDeltaTrackingProxy(resp, _on_tool_delta)

    def _consume_openai_responses_data(self, data: dict, *, native: bool,
                                       prompt_est: int, t0: float) -> str:
        from ... import transport_openai
        parsed = transport_openai.parse_response(data)
        self.last_finish_reason = parsed["finish_reason"]
        if parsed["finish_reason"] == "length":
            self.stream_truncated = True
        self.last_reasoning_chars = len(parsed.get("reasoning") or "")
        text = self._anthropic_text(parsed, native)
        if native and self._native_ok is None and text:
            self._native_ok = True
        self.last_tool_calls = list(parsed.get("tool_calls") or [])
        self._record_responses_state(parsed, text)
        self._account(parsed.get("usage") or {}, None, time.time() - t0,
                      prompt_est, text)
        return text
