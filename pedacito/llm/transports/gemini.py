"""Native Google Gemini ``/v1beta`` transport."""
from __future__ import annotations

import time

from ..diagnostics import _close, _hosted_sampling, _omit_hosted_temp
from ..tokens import estimate_messages


class _GeminiTransportMixin:
    """One native Google Gemini ``/v1beta`` generateContent request."""

    def _chat_once_gemini(self, messages: list[dict], max_tokens: int,
                          schema: dict | None = None, stream: bool = False,
                          disable_thinking: bool | None = None,
                          thinking_level: str | None = None,
                          json_schema: dict | None = None,
                          cancel_event=None, on_stream=None,
                          _count_call: bool = True,
                          trip_circuit: bool = True,
                          cost_decision=None, tools=None,
                          tool_choice=None) -> str:
        """One native Google Gemini ``/v1beta`` request."""
        from ... import transport_gemini

        external_cancel = (cancel_event if cancel_event is not None
                           else getattr(self, "cancel_event", None))
        fmt_schema = json_schema if json_schema is not None else schema
        msgs = self._attach_cached_reasoning_items(
            [dict(m) for m in messages], transport="gemini")
        want_off = (disable_thinking if disable_thinking is not None
                    else self.cfg.disable_thinking)

        native = self._native_for(schema, stream)
        openai_tools = None
        openai_tool_choice = None
        resp_mime = None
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
        elif fmt_schema is not None:
            resp_mime = "application/json"
            if self.cfg.json_mode != "object":
                resp_schema = fmt_schema

        msgs = self._apply_outbound_guard({"messages": msgs}).get("messages", msgs)
        tagged_msgs = self.context_manager.apply_cache_breakpoints(
            msgs, provider="gemini")
        self.last_gemini_prefix_tag = str(
            (tagged_msgs[0].get("_pedacito_cache") or {}).get(
                "prefix_segment", "")) if tagged_msgs else ""
        msgs = tagged_msgs
        for message in msgs:
            message.pop("_pedacito_cache", None)

        hosted, pinned_temp = _hosted_sampling(self.cfg)
        omit_temp = _omit_hosted_temp(self.cfg, hosted, pinned_temp)
        temp = (pinned_temp if pinned_temp is not None
                else self._temp_override if self._temp_override is not None
                else self.cfg.temperature)
        if omit_temp:
            temp = None

        effective_effort = self._routed_effort(cost_decision)
        want_off = want_off or effective_effort == "off"
        payload = transport_gemini.build_request(
            self.cfg, msgs, max_tokens, stream=stream, disable_thinking=want_off,
            tools=openai_tools, tool_choice=openai_tool_choice, temperature=temp,
            response_mime_type=resp_mime, response_schema=resp_schema,
            effective_effort=effective_effort, thinking_level=thinking_level)
        headers = transport_gemini.build_headers(self._bound_api_key)
        url = transport_gemini.endpoint(
            self.cfg.base_url, self._routed_wire_model(cost_decision),
            stream=stream)

        if self._cutover_prepare_for_transport(
                payload=payload, messages=msgs,
                max_tokens=int(max_tokens or 0), endpoint=url,
                cost_decision=cost_decision, effort=effective_effort):
            # Return to the transport dispatcher so cross-transport cutovers
            # (e.g. Gemini -> OpenAI-compatible) render for the new route.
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
            max_tokens=int(max_tokens or 0),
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
            "Google Gemini rejected the credentials\n"
            "  - Set your key via GEMINI_API_KEY (or api_key_env), or api_key / "
            "api_key_keyring in the profile; it is sent as x-goog-api-key.")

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
                    return self._run_native_stream_resilient(
                        r,
                        parse_stream_fn=transport_gemini.parse_sse_stream,
                        stream_cancelled_cls=transport_gemini.StreamCancelled,
                        stream_error_cls=transport_gemini.StreamError,
                        on_json_fallback=lambda d: self._consume_gemini_data(
                            d, native=native, prompt_est=prompt_est, t0=t0),
                        native=native, prompt_est=prompt_est, t0=t0,
                        external_cancel=external_cancel, on_stream=on_stream,
                        provider_name="Gemini", stream=False,
                        reasoning_transport="gemini")
                data = self._parse_json_response(r, provider_name="Gemini")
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
            return self._consume_gemini_data(
                data, native=native, prompt_est=prompt_est, t0=t0)

        self._mark_attempt_dispatched()
        try:
            r = self._native_http_post(url, payload, headers, stream=True,
                                       auth_hint=auth_hint,
                                       trip_circuit=trip_circuit)
        except Exception as e:
            self._handle_transport_exception(e)
            raise
        try:
            return self._run_native_stream_resilient(
                r,
                parse_stream_fn=transport_gemini.parse_sse_stream,
                stream_cancelled_cls=transport_gemini.StreamCancelled,
                stream_error_cls=transport_gemini.StreamError,
                on_json_fallback=lambda d: self._consume_gemini_data(
                    d, native=native, prompt_est=prompt_est, t0=t0),
                native=native, prompt_est=prompt_est, t0=t0,
                external_cancel=external_cancel, on_stream=on_stream,
                provider_name="Gemini", stream=True,
                reasoning_transport="gemini")
        except Exception as e:
            if (
                self._active_reservation is not None
                or self._active_ledger_reservation is not None
            ):
                self._handle_transport_exception(e)
            raise

    def _consume_gemini_data(self, data: dict, *, native: bool,
                             prompt_est: int, t0: float) -> str:
        from ... import transport_gemini
        parsed = transport_gemini.parse_response(data)
        self.last_finish_reason = parsed["finish_reason"]
        if parsed["finish_reason"] == "length":
            self.stream_truncated = True
        self.last_reasoning_chars = len(parsed.get("reasoning") or "")
        text = self._anthropic_text(parsed, native)
        if native and self._native_ok is None and text:
            self._native_ok = True
        self.last_tool_calls = list(parsed.get("tool_calls") or [])
        self._record_reasoning(text, "gemini",
                               parsed.get("reasoning_items"),
                               parsed.get("reasoning") or "",
                               tool_calls=parsed.get("tool_calls"))
        self._account(parsed.get("usage") or {}, None, time.time() - t0,
                      prompt_est, text)
        return text

    # --------------------------------------------------------- OpenAI Responses
    # Opt-in /v1/responses transport for o3 / o4 / gpt-5 reasoning models.
