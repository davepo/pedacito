"""OpenAI-compatible ``/v1/chat/completions`` transport."""
from __future__ import annotations

import json
import sys
import time

from ..caching import (
    _ACCEL_CACHE_KEY,
    _ACCEL_LOOKUP_KEY,
    _accel_caps,
    _deny_accel_cap,
    _deny_json_cap,
    _json_caps,
)
from ..diagnostics import (
    _HOSTED_SAMPLING_KEYS,
    _PROTECTED_SAMPLER_KEYS,
    _append_message_text,
    _close,
    _hosted_sampling,
    _omit_hosted_temp,
    _oom_hint,
    _positive_int,
    build_thinking_wire_for_cfg,
    effort_transport_fields,
    hosted_provider_strip_fields,
    strip_unsupported_thinking_fields,
    thinking_level_is_set,
    thinking_off_fields,
    thinking_suffix_for,
)
from ..errors import LLMError, RunCancelledError
from ...lora import apply_lora_adapter_payload
from .base import request_scope
from .http import _classify_error
from ..routing import _is_local_server, _native_transport, cost_route, requests
from ..streaming import (
    _STREAM_LIVE_BUFFER,
    _StreamLoopGuard,
    _StreamThinkSplitter,
    strip_trailing_stop_token_spam,
)
from ..tokens import (
    CHARS_PER_TOKEN,
    _reasoning_text,
    _schema_example,
    _tool_call_arguments,
    estimate_messages,
    extract_content,
    schema_example_with,
    strip_reasoning,
)

# maxLength above which a string field is large enough to hold real file
# content. STEP_SCHEMA's `content` (8000) must stay below this so it remains a
# "step-style" schema whose salvaged action is accepted (see tools/schema.py).
_BIG_FIELD_MIN = 8000


class _OpenAICompatMixin:
    """The buffered/streamed ``/v1/chat/completions`` request path, the
    structured-output ladder, acceleration keys and cache markers."""

    @request_scope
    def _chat_once(self, messages: list[dict], max_tokens: int,
                   schema: dict | None = None, stream: bool = False,
                   disable_thinking: bool | None = None,
                   thinking_level: str | None = None,
                   json_schema: dict | None = None, cancel_event=None,
                   on_stream=None, _count_call: bool = True,
                   trip_circuit: bool = True, tools=None,
                   tool_choice=None) -> str:
        """One HTTP request (no retry logic); returns the response text,
        buffered or streamed (to `stream_callback`, else stdout).

        Structured output ladder (`cfg.enforce_json_schema`): the
        request asks the ENGINE to constrain sampling -- strict json_schema,
        else json_object, else plain JSON prompting. A 400 that names
        response_format flips the tried tier off for this (base_url, model)
        and the request is re-sent one tier down immediately, so no call ever
        fails over server schema support differences."""
        self._check_budget()
        max_tokens = self._role_max_tokens(max_tokens)
        # Pre-send cancellation check runs BEFORE _reserve_call so an aborted
        # request never reserves (or later poisons) a strict RunBudget; the
        # previous stream's `_cancel` flag is cleared first, and a caller-owned
        # token (GUI job Stop) is still honoured after that reset.
        external_cancel = (cancel_event if cancel_event is not None
                           else getattr(self, "cancel_event", None))
        self._cancel.clear()
        if self._token_set(external_cancel):
            raise RunCancelledError(
                "Cancelled before the request left; nothing was sent.")
        # Reset the structured-output rung; a schema-less call stays "prompt_only"
        # (the meaning of the field is the ladder a JSON request actually used).
        self.last_schema_enforcement = "prompt_only"
        # Prompt provenance: record the stable prefix and the schema this
        # request actually uses. No message is copied or modified; outside an
        # Agent run the capture is absent and this is a no-op.
        try:
            from ... import prompt_inspect
            prompt_inspect.note_request(messages, schema)
        except Exception:
            pass
        # Estimation, compaction and credential selection are part of the
        # dispatch decision. Failure must never send on the previous route.
        from ... import model_policy as _mp
        prompt_est = estimate_messages(messages, self.estimate_tokens)
        cliff_result = self.context_manager.maybe_context_cliff_compact(
            messages, prompt_est)
        if cliff_result is not None and cliff_result.compacted:
            prompt_est = estimate_messages(messages, self.estimate_tokens)
        policy_res = self._bind_request(prompt_est or None, max_tokens)
        cost_decision = cost_route(
            self.cfg, role=self._cost_role(),
            background=bool(getattr(self.cfg, "_background_task", False)),
            prompt_tokens=prompt_est, expected_output_tokens=max_tokens,
            is_reasoning_turn=not bool(getattr(self.cfg, "disable_thinking", False)),
            cache_status=self.cache_ttl_status(),
            spent_usd=float(self.stats.get("cost", 0.0) or 0.0),
            policy_res=policy_res,
            explicit_profile=self._explicit_profile_locked())
        self.last_cost_route = cost_decision
        if cost_decision.disable_thinking is not None and disable_thinking is None:
            disable_thinking = cost_decision.disable_thinking
        if cost_decision.policy_route and "|" in cost_decision.policy_route:
            routed_ep = cost_decision.policy_route.partition("|")[0].rstrip("/")
            bound_ep = str(getattr(self.cfg, "base_url", "") or "").rstrip("/")
            if routed_ep and bound_ep and routed_ep != bound_ep:
                raise _mp.ModelPolicyError(
                    f"model policy route endpoint {routed_ep!r} does not "
                    f"match bound client endpoint {bound_ep!r}")
        # Native provider transports: OpenAI /v1/responses, Anthropic
        # /v1/messages, and Google Gemini /v1beta generateContent. The outbound
        # secret guard, replay digest, telemetry and cost accounting still run
        # on the OpenAI-shaped messages before they are translated.
        native_transport = _native_transport(self.cfg)
        if native_transport == "openai_responses":
            # The Responses transport honours json_schema strictly when a schema
            # is attached; Anthropic/Gemini below have no structured-output rung.
            if json_schema is not None or (schema is not None
                                           and self.cfg.json_mode != "object"):
                self.last_schema_enforcement = "strict"
            return self._chat_once_openai_responses(
                messages, max_tokens, schema=schema, stream=stream,
                disable_thinking=disable_thinking, thinking_level=thinking_level,
                json_schema=json_schema,
                cancel_event=cancel_event, on_stream=on_stream,
                _count_call=_count_call, trip_circuit=trip_circuit,
                cost_decision=cost_decision, tools=tools,
                tool_choice=tool_choice)
        if native_transport == "anthropic":
            return self._chat_once_anthropic(
                messages, max_tokens, schema=schema, stream=stream,
                disable_thinking=disable_thinking, thinking_level=thinking_level,
                json_schema=json_schema,
                cancel_event=cancel_event, on_stream=on_stream,
                _count_call=_count_call, trip_circuit=trip_circuit,
                cost_decision=cost_decision, tools=tools,
                tool_choice=tool_choice)
        if native_transport == "gemini":
            return self._chat_once_gemini(
                messages, max_tokens, schema=schema, stream=stream,
                disable_thinking=disable_thinking, thinking_level=thinking_level,
                json_schema=json_schema,
                cancel_event=cancel_event, on_stream=on_stream,
                _count_call=_count_call, trip_circuit=trip_circuit,
                cost_decision=cost_decision, tools=tools,
                tool_choice=tool_choice)
        fmt_schema = json_schema if json_schema is not None else schema
        msgs = self._attach_cached_reasoning_items(
            [dict(m) for m in messages], transport="openai")
        want_off = (disable_thinking if disable_thinking is not None
                    else self.cfg.disable_thinking)
        effort = self._routed_effort(cost_decision)
        want_off = want_off or effort == "off"
        # WP-8602a: when a canonical thinking_level is set (per-call or the
        # unified config field), `build_thinking_wire` drives the request
        # fields and the suffix; otherwise the legacy effort/off path below is
        # preserved exactly.
        wire = None
        # WP-8602b: on the legacy effort/disable_thinking path (no canonical
        # wire plan) record exactly which top-level vendor thinking fields the
        # endpoint's legacy helpers emit, so a foreign key leaked by a sampler
        # table can be stripped before dispatch just like on the wire path.
        legacy_top_keys: set[str] = set()
        legacy_kwargs = False
        wire_inline = (self.inline_effort
                       if self.inline_effort in ("on", "xhigh") else None)
        if thinking_level is not None or wire_inline is not None \
                or thinking_level_is_set(
                    getattr(self.cfg, "thinking_level", "default")):
            wire = build_thinking_wire_for_cfg(
                self.cfg,
                level=(thinking_level if thinking_level is not None
                       else wire_inline),
                disable_thinking=disable_thinking,
                endpoint_kind="openai_chat")
            want_off = wire.effective_level == "off"
            self.last_thinking_level = wire.effective_level
            self.last_thinking_mechanism = wire.mechanism
            self.last_thinking_ui_hint = wire.ui_hint
        # An explicit suffix is always applied (it may be a user's own
        # instruction). Otherwise use the family's soft switch only when we
        # are actually asking for non-thinking mode.
        suffix = wire.prompt_suffix if wire is not None else \
            getattr(self.cfg, "thinking_suffix", "")
        if wire is None and not suffix and want_off:
            suffix = thinking_suffix_for(self.cfg)
        if suffix and msgs:
            _append_message_text(msgs[-1], "\n\n" + suffix)
        if fmt_schema is not None and self.cfg.json_mode == "object" and msgs:
            # Hosted APIs require the word "json" in the prompt for
            # json_object mode; naming the fields improves compliance.
            fields = ", ".join(fmt_schema.get("properties", {}).keys())
            _append_message_text(
                msgs[-1],
                f"\n\nReply with one JSON object only, no prose. "
                f"Fields: {fields}.")

        # Hosted endpoints tune their own sampling: top_p/top_k/min_p/
        # repeat_penalty are always stripped, and temperature is omitted too
        # unless the user opted in (send_temperature_to_hosted) or pinned one.
        hosted, pinned_temp = _hosted_sampling(self.cfg)
        omit_temp = _omit_hosted_temp(self.cfg, hosted, pinned_temp)
        temp = (pinned_temp if pinned_temp is not None
                else self._temp_override
                if self._temp_override is not None
                else self.cfg.temperature)
        payload = {
            "model": self._routed_wire_model(cost_decision),
            "messages": msgs,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        # Claude 4.7+ rejects any `temperature` below 1; the provider table
        # marks that with omit_temperature, so drop the key rather than 400.
        if not omit_temp \
                and not (self._provider().omit_temperature
                         and float(temp) < 1.0):
            payload["temperature"] = temp
        # request_max_tokens_cap (0 = off): llama.cpp-based servers 400 when
        # max_tokens exceeds the context window, so never exceed the cap.
        cap = getattr(self.cfg, "request_max_tokens_cap", 0) or 0
        if cap and max_tokens > cap:
            payload["max_tokens"] = cap
        # Synchronous OpenAI accepts only "flex"; "batch" is an async endpoint
        # and must never be emitted here. Other transports keep standard.
        service_tier = self._openai_service_tier(cost_decision)
        if service_tier:
            payload["service_tier"] = service_tier
        # Sampler parameters are merged verbatim (an unsupported one 400s the
        # request); structural keys (output cap, grammar, tools, streaming)
        # are protected so a sampler table cannot defeat them.
        for k, v in (self.cfg.sampler or {}).items():
            if k in _PROTECTED_SAMPLER_KEYS:
                continue
            if hosted and k in _HOSTED_SAMPLING_KEYS:
                continue
            payload[k] = v
        if self._temp_override is not None and pinned_temp is None \
                and not omit_temp:
            # A phase temperature (temperature_answer/_repair, best_of) is more
            # specific than a `temperature` key in the sampler table.
            payload["temperature"] = self._temp_override
        # Reasoning effort: local-MoE servers and reasoning-capable hosted
        # models accept it natively; "default" sends no field at all. It is
        # set AFTER the sampler merge so a profile value cannot be shadowed
        # by a sampler table, and before the thinking-off block so disabling
        # thinking always wins.  When a canonical thinking wire plan is active,
        # it replaces this legacy effort/off pair entirely.
        if wire is not None:
            if wire.chat_template_kwargs:
                current = payload.get("chat_template_kwargs")
                merged = dict(current) if isinstance(current, dict) else {}
                merged.update(wire.chat_template_kwargs)
                payload["chat_template_kwargs"] = merged
            payload.update(wire.top_level)
            if wire.model_override:
                payload["model"] = wire.model_override
        elif not want_off:
            kwargs, top = effort_transport_fields(self.cfg, effort)
            legacy_top_keys.update(top)
            legacy_kwargs = legacy_kwargs or bool(kwargs)
            if kwargs:
                current = payload.get("chat_template_kwargs")
                merged = dict(current) if isinstance(current, dict) else {}
                merged.update(kwargs)
                payload["chat_template_kwargs"] = merged
            payload.update(top)
        if self._nudge_presence:
            # A repetition guard cut the previous reply: nudge the NEXT local
            # request with a gentle presence penalty rather than a cold
            # temperature / heavy repeat penalty (hosted APIs run their own
            # anti-loop sampling and get no key at all).
            self._nudge_presence = False
            if _is_local_server(self.cfg):
                payload["presence_penalty"] = max(
                    float(payload.get("presence_penalty", 0.0)), 0.15)
        if wire is None and want_off:
            # Local templates get the union of known spellings; hosted
            # providers get only the field they are known to accept. Any
            # user-supplied chat_template_kwargs survive and merge.
            kwargs, top = thinking_off_fields(self.cfg)
            legacy_top_keys.update(top)
            legacy_kwargs = legacy_kwargs or bool(kwargs)
            if kwargs:
                current = payload.get("chat_template_kwargs")
                merged = dict(current) if isinstance(current, dict) else {}
                merged.update(kwargs)
                payload["chat_template_kwargs"] = merged
            payload.update(top)
        if stream and self._stream_usage_ok is not False \
                and getattr(self.cfg, "stream_usage", True):
            # Without this, a streamed reply (the whole answer phase) reports
            # no usage at all and its cost/cache-hit data is lost.
            payload["stream_options"] = {"include_usage": True}
        native = self._native_for(schema, stream)
        # Interleaved native tool turns: an explicit tool list (from
        # chat_turn) drives the request, threaded through downgrade re-sends
        # via the per-thread scratch in _turn_local.
        if tools is None:
            tools = getattr(self, "_turn_local", None) and getattr(
                self._turn_local, "tools", None)
        if tool_choice is None and tools is not None:
            tool_choice = getattr(self._turn_local, "tool_choice", None)
        if tools is not None:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice if tool_choice is not None \
                else "auto"
        elif native:
            # One function whose parameters ARE the step schema, forced: the
            # model fills it in through its own tool-call training instead of a
            # sampling grammar. A server that ignores tool_choice may answer in
            # content; chat_json parses that the same way.
            payload["tools"] = [{"type": "function", "function": {
                "name": "step",
                "description": "Choose the next action for the task.",
                "parameters": schema}}]
            payload["tool_choice"] = {"type": "function",
                                      "function": {"name": "step"}}
        elif fmt_schema is not None:
            # Structured-output ladder for THIS endpoint. The engine tier
            # (`schema`) constrains sampling; `object` only asks for JSON;
            # `plain` keeps discipline in the prompt (and in the few-shot
            # examples the agent primed). A 400 rejection flips a tier off
            # in _json_caps, so the downgrade re-send lands one rung lower.
            caps = _json_caps(self.cfg.base_url, self.cfg.model)
            if self.cfg.json_mode == "object":
                tier = "object" if caps.get("object", True) else "plain"
            elif not bool(getattr(self.cfg, "enforce_json_schema", True)) \
                    or self._schema_supported is False:
                # Opt-out, or a probe found this server answers without
                # advertising constrained JSON: plain prompting, no grammar.
                tier = "plain"
            elif caps.get("schema", True):
                tier = "schema"
            elif caps.get("object", True):
                tier = "object"
            else:
                tier = "plain"
            # Record which rung actually went out, so callers can label the
            # reply's enforcement honestly (never "sampler-enforced" for the
            # prompt-only fallback).
            self.last_schema_enforcement = {
                "schema": "strict", "object": "json_object",
                "plain": "prompt_only",
            }[tier]
            if tier == "schema":
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "pedacito_action", "strict": True,
                                    "schema": fmt_schema},
                }
            elif tier == "object":
                payload["response_format"] = {"type": "json_object"}
                if self.cfg.json_mode != "object" and msgs:
                    fields = ", ".join(fmt_schema.get("properties", {}).keys())
                    _append_message_text(
                        msgs[-1],
                        f"\n\nReply with one JSON object only, no prose. "
                        f"Fields: {fields}.")
            elif self.cfg.json_mode != "object" and msgs:
                fields = ", ".join(fmt_schema.get("properties", {}).keys())
                shots = self.fewshot if "action" in (
                    fmt_schema.get("properties") or {}) else []
                if shots:
                    examples = "\n".join(
                        schema_example_with(fmt_schema, **s) for s in shots)
                    _append_message_text(
                        msgs[-1],
                        "\n\nReply with one JSON object only, no prose. "
                        f"Fields: {fields}.\nWorked examples (for THIS "
                        f"project; choose what the task needs):\n"
                        + examples)
                else:
                    _append_message_text(
                        msgs[-1],
                        "\n\nReply with one JSON object only, no prose. "
                        f"Fields: {fields}.\nExample of a well-formed "
                        "reply:\n" + _schema_example(fmt_schema))
        is_local = _is_local_server(self.cfg)
        cache_provider = ("local" if is_local else "openai")
        cached_msgs = self.context_manager.apply_cache_breakpoints(
            msgs, provider=cache_provider,
            ttl=str(getattr(self.cfg, "prompt_cache_ttl", "5m") or "5m"))
        cache_hint = {}
        if cached_msgs:
            cache_hint = dict(cached_msgs[0].pop("_pedacito_cache", {}) or {})
        for message in cached_msgs:
            message.pop("_pedacito_cache", None)
            message.pop("cache_control", None)
        msgs = cached_msgs
        payload["messages"] = msgs
        key = getattr(self.cfg, "prompt_cache_key", "") or ""
        if key:
            from ...providers import cache_key, provider_for
            key = cache_key(self.cfg)
            if key and provider_for(self.cfg.base_url,
                                    self.cfg.model).cache_key_ok \
                    and not is_local:
                payload["prompt_cache_key"] = key
        elif cache_hint.get("prompt_cache_key"):
            from ...providers import provider_for
            if provider_for(self.cfg.base_url,
                            self.cfg.model).cache_key_ok \
                    and not is_local:
                payload["prompt_cache_key"] = cache_hint["prompt_cache_key"]
        self._apply_acceleration(payload)
        # Optional local LoRA adapter: only compatible local endpoints get
        # this OpenAI-compatible extension field; hosted APIs and native
        # Responses/Anthropic/Gemini transports never see it.
        try:
            apply_lora_adapter_payload(self.cfg, payload)
        except Exception:
            pass

        prompt_est = estimate_messages(msgs, self.estimate_tokens)
        # Explicit prompt-cache markers go on AFTER the estimate and after the
        # replay digest (which hashes the original `messages`, not `msgs`), so
        # neither the budget math nor --replay matching sees them.
        self._apply_cache_markers(msgs)
        # WP-8110: never leak a provider-only field to a strict OpenAI-compatible
        # endpoint or generic proxy. Strips cache_control (Anthropic/DashScope
        # only) defensively.
        from ...providers import strip_unsupported_wire_fields
        payload = strip_unsupported_wire_fields(
            payload, self._provider().id)
        # WP-8602a: strip any unsupported vendor thinking field before dispatch,
        # whether it came from the wire plan or a user sampler table.
        if wire is not None:
            allowed = set(wire.top_level)
            if wire.chat_template_kwargs:
                allowed.add("chat_template_kwargs")
            payload = strip_unsupported_thinking_fields(
                payload, allowed_keys=allowed, strip_fields=wire.strip_fields)
        else:
            # WP-8602b: the legacy effort/disable_thinking path gets the same
            # defense against a polluted sampler table. Keep exactly the vendor
            # fields this endpoint's legacy helpers emit (a kwargs block survives
            # on local servers and on lenient OpenAI-compat gateways), and drop
            # any foreign vendor key the sampler leaked.
            allowed = set(legacy_top_keys)
            if legacy_kwargs or _is_local_server(self.cfg):
                allowed.add("chat_template_kwargs")
            # A KNOWN native hosted API (DeepSeek / DashScope / Z.ai / Moonshot /
            # OpenAI) only accepts its own top-level field, so also apply that
            # provider's level-independent denylist: the legacy effort helper can
            # otherwise emit a field the API rejects (e.g. ``reasoning_effort`` on
            # DeepSeek or DashScope, a ``chat_template_kwargs`` block on Z.ai).
            # Generic gateways return an empty denylist and stay lenient (they
            # honour the template spellings).
            strip_fields: tuple[str, ...] = ()
            if not _is_local_server(self.cfg):
                strip_fields = hosted_provider_strip_fields(self._provider().id)
            payload = strip_unsupported_thinking_fields(
                payload, allowed_keys=allowed, strip_fields=strip_fields)
        # WP-9621: re-evaluate the authoritative cutover chain against the
        # COMPLETE rendered payload; if the destination changes, re-render
        # for the selected approved route before any reservation/egress.
        if self._cutover_prepare_for_transport(
                payload=payload, messages=msgs,
                max_tokens=int(payload.get("max_tokens") or max_tokens or 0),
                endpoint=self.url, cost_decision=cost_decision, effort=effort):
            return self._chat_once(
                messages, max_tokens, schema, stream, disable_thinking,
                thinking_level=thinking_level, json_schema=json_schema,
                cancel_event=cancel_event, on_stream=on_stream,
                _count_call=_count_call, trip_circuit=trip_circuit,
                tools=tools, tool_choice=tool_choice)
        # WP-9208: resolve -> render -> reserve -> send -> reconcile.
        # Reserve atomically AFTER compaction, routing, model/effort/tier
        # selection, and complete payload rendering (tools, schemas, images,
        # cache markers, and field stripping).
        self._reserve_rendered_attempt(
            payload=payload,
            messages=msgs,
            max_tokens=int(payload.get("max_tokens") or max_tokens or 0),
            endpoint=self.url,
            cost_decision=cost_decision,
            effort=effort,
        )
        # Heartbeat: tell observers (GUI pulse, TUI wait line, event log) that
        # a request is about to leave, with who is serving it and for what.
        start_cb = self.on_start
        if start_cb is not None:
            try:
                start_cb({"provider": self.provider_label(),
                          "model": self.cfg.model,
                          "phase": self.site or "call",
                          "stream": bool(stream)})
            except Exception:
                pass      # telemetry must never break a call
        t0 = time.time()
        if _count_call:
            with self._stats_lock:
                self.stats["calls"] += 1
        self.request_started_at = time.monotonic()
        # Cleared per attempt so a stale "length" from an abandoned attempt
        # cannot trigger apply()'s continuation loop.
        self.stream_truncated = False
        self.stream_tokens_committed = False
        self.partial_text = ""
        # Cleared per attempt with stream_truncated: True when the repetition
        # guard stopped a degenerate answer loop.
        self.stream_repetition = False
        # True when a hidden-reasoning ceiling aborted this attempt early
        # (CLI-06); chat() reads it to decide whether to re-ask cleanly.
        self.reasoning_aborted = False
        self.stream_phase = ""
        self.last_stream_reasoning = ""
        self.last_stream_content = ""
        self.last_stream_tokens = 0
        self.last_stream_tok_per_s = 0.0
        self.first_token_at = None

        if not stream:
            self._mark_attempt_dispatched()
            try:
                r = self._post(payload, trip_circuit=trip_circuit)
            except LLMError as e:
                self._handle_transport_exception(e)
                if self._cache_markers_rejected_by(e):
                    self._cache_markers_rejected = True
                    print("[this server rejected explicit cache_control "
                          "markers; falling back to implicit caching]",
                          file=sys.stderr)
                    return self._chat_once(messages, max_tokens, schema,
                                           stream, disable_thinking,
                                           thinking_level=thinking_level,
                                           json_schema=json_schema,
                                           cancel_event=cancel_event,
                                           on_stream=on_stream,
                                           _count_call=False,
                                           trip_circuit=trip_circuit)
                if native and self._tools_rejected(e):
                    self._native_ok = False
                    print("[this server rejected native tool calls; using the "
                          "JSON grammar instead]", file=sys.stderr)
                    return self._chat_once(messages, max_tokens, schema, stream,
                                           disable_thinking, thinking_level=thinking_level, json_schema=json_schema,
                                           cancel_event=cancel_event,
                                           on_stream=on_stream,
                                           _count_call=False,
                                           trip_circuit=trip_circuit)
                if self._downgrade_response_format(payload, e):
                    return self._chat_once(messages, max_tokens, schema, stream,
                                           disable_thinking, thinking_level=thinking_level, json_schema=json_schema,
                                           cancel_event=cancel_event,
                                           on_stream=on_stream,
                                           _count_call=False,
                                           trip_circuit=trip_circuit)
                if self._deny_accel_caps(payload, e):
                    return self._chat_once(messages, max_tokens, schema, stream,
                                           disable_thinking, thinking_level=thinking_level, json_schema=json_schema,
                                           cancel_event=cancel_event,
                                           on_stream=on_stream,
                                           _count_call=False,
                                           trip_circuit=trip_circuit)
                raise
            except Exception as e:
                self._handle_transport_exception(e)
                raise
            try:
                with self._active_response_lock:
                    self._active_response = r
                if self._cancel_requested(external_cancel):
                    self._retain_ambiguous_attempt(reason="cancelled_after_response")
                    raise RunCancelledError(
                        "Cancelled before the reply was read; nothing was "
                        "consumed.")
                if self._response_is_sse(r):
                    # The server chose SSE even though the request asked for a
                    # buffered reply: parse it with the streaming reader so it
                    # is not lost to an ``r.json()`` failure.
                    return self._consume_stream_response(
                        r, prompt_est=prompt_est, t0=t0, native=native,
                        cancel_event=external_cancel, on_stream=on_stream)
                return self._consume_buffered_response(
                    r, native=native, prompt_est=prompt_est, t0=t0)
            except Exception as e:
                if not isinstance(e, RunCancelledError) and (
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

        # Streaming, so the user sees progress at local-model speeds.
        out: list[str] = []
        guard = _StreamLoopGuard()
        reasoning_chars = 0
        usage: dict = {}
        usage_frames: list[dict] = []
        # WP-9619 F13: stream observation tracking (provisional frames vs
        # duplicate finals vs deltas). Usage frames seen while the stream
        # is running are provisional observations; the collected final
        # usage becomes a final observation only when the stream completes
        # normally — interrupted streams never book provisional usage as
        # confirmed.
        from ... import billing as _billing_stream
        usage_tracker = _billing_stream.UsageStreamTracker(
            provider=str(getattr(self.cfg, "provider", "") or ""),
            endpoint=str(getattr(self.cfg, "base_url", "") or ""))
        timings: dict | None = None
        # Per-attempt diagnostics for chat()'s empty-completion retry.
        self.last_finish_reason = ""
        self.last_reasoning_chars = 0
        # CLI-06: bound hidden reasoning on a streamed reply. A thinking model
        # can spend far more than the visible budget on a chain-of-thought
        # with no answer; abort once reasoning passes the cap with zero
        # visible content so chat() re-asks cleanly instead of burning the
        # whole timeout.
        reasoning_cap_chars, reasoning_cap_tokens = \
            self._reasoning_cap_chars(max_tokens)
        visible_seen = False
        self._mark_attempt_dispatched()
        try:
            r = self._post(payload, stream=True, trip_circuit=trip_circuit)
        except LLMError as e:
            self._handle_transport_exception(e)
            if self._cache_markers_rejected_by(e):
                self._cache_markers_rejected = True
                print("[this server rejected explicit cache_control markers; "
                      "falling back to implicit caching]", file=sys.stderr)
                return self._chat_once(messages, max_tokens, schema, stream,
                                       disable_thinking, thinking_level=thinking_level, json_schema=json_schema,
                                       cancel_event=cancel_event,
                                       on_stream=on_stream,
                                       _count_call=False,
                                       trip_circuit=trip_circuit)
            if self._downgrade_response_format(payload, e):
                return self._chat_once(messages, max_tokens, schema, stream,
                                       disable_thinking, thinking_level=thinking_level, json_schema=json_schema,
                                       cancel_event=cancel_event,
                                       on_stream=on_stream,
                                       _count_call=False,
                                       trip_circuit=trip_circuit)
            low = str(e).lower()
            if "stream_options" in payload and (
                    "stream_options" in low or "include_usage" in low):
                # An older server that rejects the usage option: remember and
                # retry once without it. Check BEFORE _deny_accel_caps so a
                # server explicitly complaining about stream_options does not
                # mistakenly strip cache_prompt first.
                self._stream_usage_ok = False
                payload.pop("stream_options", None)
                if self._cutover_prepare_for_transport(
                        payload=payload, messages=msgs,
                        max_tokens=int(payload.get("max_tokens") or max_tokens or 0),
                        endpoint=self.url, cost_decision=cost_decision,
                        effort=effort):
                    return self._chat_once(
                        messages, max_tokens, schema, stream, disable_thinking,
                        thinking_level=thinking_level, json_schema=json_schema,
                        cancel_event=cancel_event, on_stream=on_stream,
                        _count_call=_count_call, trip_circuit=trip_circuit,
                        tools=tools, tool_choice=tool_choice)
                self._reserve_rendered_attempt(
                    payload=payload,
                    messages=msgs,
                    max_tokens=int(payload.get("max_tokens") or max_tokens or 0),
                    endpoint=self.url,
                    cost_decision=cost_decision,
                    effort=effort,
                )
                self._mark_attempt_dispatched()
                try:
                    r = self._post(payload, stream=True, trip_circuit=trip_circuit)
                except Exception as retry_err:
                    self._handle_transport_exception(retry_err)
                    raise
            elif self._deny_accel_caps(payload, e):
                return self._chat_once(messages, max_tokens, schema, stream,
                                       disable_thinking, thinking_level=thinking_level, json_schema=json_schema,
                                       cancel_event=cancel_event,
                                       on_stream=on_stream,
                                       _count_call=False,
                                       trip_circuit=trip_circuit)
            else:
                raise
        except Exception as e:
            self._handle_transport_exception(e)
            raise
        if self._response_is_json(r):
            # A test mock or a server that ignores `stream: true` answered
            # with a normal completion: use the buffered parser transparently.
            try:
                return self._consume_buffered_response(
                    r, native=native, prompt_est=prompt_est, t0=t0)
            finally:
                _close(r)
        sink = self.stream_callback
        cancelled = False
        dropped: Exception | None = None
        # Live token/char counters and throttled event state. `reported_tokens`
        # is filled from SSE usage frames as they arrive; otherwise the count
        # below remains a deterministic estimate.
        splitter = _StreamThinkSplitter()
        reasoning_parts: list[str] = []
        pending_reasoning: list[str] = []
        pending_content: list[str] = []
        tool_call_parts: dict[int, dict] = {}
        reasoning_chars = 0
        counted_chars = 0
        reported_tokens = 0
        chunks_since_emit = 0
        events_emitted = 0
        sse_data_seen = 0
        saw_done = False
        # Raw lines before the first SSE data frame: a server that ignores
        # `stream: true` answers with a plain JSON body, and a real
        # requests.Response cannot .json() once iter_lines consumed it.
        # Keep that prefix (bounded) so the fallback can still parse it.
        prelude: list[str] = []
        prelude_chars = 0
        stream_started = time.monotonic()
        first_token_at: float | None = None
        last_emit = stream_started

        def tokens_now() -> int:
            if reported_tokens:
                return int(reported_tokens)
            cpt = self.chars_per_token or CHARS_PER_TOKEN
            return int(counted_chars / cpt)

        def flush_stream(final: bool = False) -> None:
            """Emit one throttled `llm_stream` event for the deltas seen so
            far. Empty final calls still refresh the exact reported token
            count after the usage frame arrives."""
            nonlocal pending_reasoning, pending_content, events_emitted
            nonlocal chunks_since_emit, last_emit
            rtext = "".join(pending_reasoning)
            ctext = "".join(pending_content)
            if not (rtext or ctext or final):
                return
            now = time.monotonic()
            anchor = first_token_at or stream_started
            elapsed = max(now - anchor, 0.001)
            tokens = tokens_now()
            speed = tokens / elapsed if tokens else 0.0
            phase = ("reasoning" if rtext and not ctext else
                     "content" if ctext
                     else (self.stream_phase or "content"))
            event = {
                "kind": "llm_stream",
                "phase": phase,
                "delta_reasoning": rtext,
                "delta_content": ctext,
                "tokens_so_far": tokens,
                "tok_per_sec": round(speed, 1),
                "elapsed_s": round(now - stream_started, 3),
                "site": self.site or "call",
                "model": str(getattr(self.cfg, "model", "") or ""),
            }
            self.stream_phase = phase
            self.last_stream_reasoning = (
                self.last_stream_reasoning + rtext)[-_STREAM_LIVE_BUFFER:]
            self.last_stream_content = (
                self.last_stream_content + ctext)[-_STREAM_LIVE_BUFFER:]
            self.last_stream_tokens = tokens
            self.last_stream_tok_per_s = speed
            pending_reasoning, pending_content = [], []
            chunks_since_emit = 0
            last_emit = now
            events_emitted += 1
            self._emit_stream_event(event, callback=on_stream)

        fallback_data = None
        with self._active_response_lock:
            self._active_response = r
        try:
            if self._cancel_requested(external_cancel):
                raise RunCancelledError(
                    "Stopped by user; nothing was read from the reply.")
            for raw in r.iter_lines(decode_unicode=True):
                if self._watch_fired():
                    raise RuntimeError("request progress watchdog fired")
                if self._cancel_requested(external_cancel):
                    cancelled = True
                    break
                if not raw:
                    continue
                # _post forces UTF-8, so decode_unicode already yields str;
                # the bytes branch is belt-and-braces for a custom session.
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                if raw.startswith(":"):
                    continue                    # SSE comment / keep-alive
                # A real stream line is forward progress for the stall watch;
                # keep-alive comments deliberately do NOT reset it.
                self._progress_touch()
                if sse_data_seen == 0 and prelude_chars < 2_000_000:
                    prelude.append(raw)
                    prelude_chars += len(raw)
                if raw.startswith("data:"):
                    body = raw[5:].lstrip()
                else:
                    continue
                if body.strip() == "[DONE]":
                    saw_done = True
                    break
                try:
                    obj = json.loads(body)
                except Exception:
                    continue
                sse_data_seen += 1
                if not isinstance(obj, dict):
                    continue
                # Final usage-only SSE frames (OpenAi-compatible / OpenRouter
                # with stream_options.include_usage) carry `choices: []` or
                # omit `choices` entirely. DashScope/Qwen streams may nest the
                # choices (and their usage) under `output`. Always consume
                # usage/timings BEFORE deciding whether there is a content
                # delta to parse.
                output_obj = obj.get("output")
                nested_choices = (
                    output_obj.get("choices")
                    if isinstance(output_obj, dict)
                    and isinstance(output_obj.get("choices"), list)
                    else None
                )
                frame_usage = obj.get("usage")
                if not (isinstance(frame_usage, dict) and frame_usage):
                    frame_usage = None
                    if isinstance(output_obj, dict):
                        cand = output_obj.get("usage")
                        if isinstance(cand, dict) and cand:
                            frame_usage = cand
                    if frame_usage is None:
                        for choice in list(obj.get("choices") or ()) + list(
                                nested_choices or ()):
                            if not isinstance(choice, dict):
                                continue
                            cand = choice.get("usage")
                            if isinstance(cand, dict) and cand:
                                frame_usage = cand
                                break
                if isinstance(frame_usage, dict) and frame_usage:
                    usage = frame_usage
                    # A usage frame can land before the last deltas; switch
                    # the live counter to the reported count immediately.
                    if _positive_int(usage.get("completion_tokens")):
                        reported_tokens = int(usage["completion_tokens"])
                    # WP-9619 F13: usage frames observed mid-stream are
                    # provisional until the stream completes. Keep every
                    # frame so incremental delta usage can be merged once.
                    usage_frames.append(dict(usage))
                    usage_tracker.observe(dict(usage), provisional=True)
                if obj.get("timings"):
                    timings = obj["timings"]
                choices = obj.get("choices")
                if not isinstance(choices, list) or not choices:
                    choices = nested_choices
                if not isinstance(choices, list) or not choices:
                    continue
                try:
                    chunk = choices[0]
                    d = chunk.get("delta") or {}
                    fr = chunk.get("finish_reason") or ""
                except Exception:
                    continue
                if fr:
                    self.last_finish_reason = fr
                if fr == "length":
                    self.stream_truncated = True
                delta = d.get("content")
                rc = _reasoning_text(d)
                # Native tool-call deltas accumulate across SSE chunks so a
                # streamed interleaved turn can dispatch them (CORE-01).
                tc_added = 0
                for tc in (d.get("tool_calls") or []):
                    if not isinstance(tc, dict):
                        continue
                    idx = int(tc.get("index", 0) or 0)
                    fn = tc.get("function") or {}
                    entry = tool_call_parts.setdefault(
                        idx, {"id": "", "name": "", "args": ""})
                    if tc.get("id"):
                        entry["id"] = str(tc["id"])
                    if fn.get("name"):
                        entry["name"] = str(fn["name"])
                    args = fn.get("arguments")
                    if isinstance(args, str) and args:
                        entry["args"] += args
                        tc_added += len(args)
                    elif isinstance(args, dict):
                        s = json.dumps(args)
                        entry["args"] += s
                        tc_added += len(s)
                if not delta and not rc and not tc_added:
                    continue
                if first_token_at is None:
                    first_token_at = time.monotonic()
                    self.first_token_at = first_token_at
                if tc_added:
                    counted_chars += tc_added
                if rc:
                    if pending_content:
                        flush_stream()     # keep content before thoughts
                    reasoning_chars += len(rc)       # counted, never echoed
                    reasoning_parts.append(rc)
                    pending_reasoning.append(rc)
                    counted_chars += len(rc)
                if delta:
                    out.append(delta)
                    inline_reasoning, visible = splitter.feed(delta)
                    counted_chars += len(delta)
                    if inline_reasoning:
                        if pending_content:
                            flush_stream()
                        reasoning_chars += len(inline_reasoning)
                        reasoning_parts.append(inline_reasoning)
                        pending_reasoning.append(inline_reasoning)
                    if visible:
                        if pending_reasoning:
                            # The reasoning pane becomes its own event before
                            # the first answer token lands.
                            flush_stream()
                        pending_content.append(visible)
                        visible_seen = True
                        if sink is not None:
                            try:
                                sink(visible)
                            except Exception:
                                pass
                        elif self.echo_stream:
                            sys.stdout.write(visible)
                            sys.stdout.flush()
                    if guard.feed(self, delta):
                        break
                if not visible_seen and reasoning_chars > reasoning_cap_chars:
                    # A reasoning-only runaway: abort early and let chat()'s
                    # empty-completion retry re-ask with thinking disabled
                    # instead of burning the whole timeout (CLI-06).
                    self.reasoning_aborted = True
                    self.last_finish_reason = "length"
                    self.stream_truncated = True
                    print(f"[aborted a reasoning-only stream after "
                          f"{reasoning_chars:,} hidden chars with no visible "
                          f"content (cap ~{reasoning_cap_tokens:,} tokens)]",
                          file=sys.stderr)
                    break
                if self._cancel_requested(external_cancel):
                    cancelled = True
                    break
                chunks_since_emit += 1
                now = time.monotonic()
                if chunks_since_emit >= 15 or (
                        (pending_reasoning or pending_content)
                        and now - last_emit >= 0.1):
                    flush_stream()
        except requests.exceptions.RequestException as e:
            dropped = e
        except Exception as e:
            # cancel() closes the live socket from another thread; a read
            # interrupted that way may surface as a transport/library error.
            # Only swallow it when a cancellation actually explains it.
            if not (cancelled or self._cancel_requested(external_cancel)):
                raise
            dropped = e
        else:
            # Read fallback JSON body BEFORE _close(r) closes the response.
            if sse_data_seen == 0 and not cancelled and not self._cancel_requested(external_cancel):
                try:
                    fallback_data = r.json()
                except Exception:
                    fallback_data = None
        finally:
            with self._active_response_lock:
                if self._active_response is r:
                    self._active_response = None
            _close(r)
        # Release any character held for a possible split tag at EOF.
        tail_reasoning, tail_content = splitter.flush()
        if tail_reasoning:
            reasoning_chars += len(tail_reasoning)
            reasoning_parts.append(tail_reasoning)
            pending_reasoning.append(tail_reasoning)
            counted_chars += len(tail_reasoning)
        if tail_content:
            pending_content.append(tail_content)
            if sink is not None:
                try:
                    sink(tail_content)
                except Exception:
                    pass
            elif self.echo_stream:
                sys.stdout.write(tail_content)
                sys.stdout.flush()
        if sink is None and self.echo_stream:
            sys.stdout.write("\n")
        if self._cancel_requested(external_cancel):
            cancelled = True
        self.last_reasoning_chars = reasoning_chars
        text = strip_trailing_stop_token_spam(strip_reasoning("".join(out)))
        self.partial_text = text
        reasoning_text = "".join(reasoning_parts)
        reasoning_items = ([{"type": "reasoning_content", "text": reasoning_text}]
                           if reasoning_text else [])
        if tool_call_parts:
            self.last_tool_calls = [
                {"id": e["id"], "name": e["name"], "arguments_json": e["args"]}
                for e in (tool_call_parts[i] for i in sorted(tool_call_parts))
                if e["args"] or e["name"]
            ]
        self._record_reasoning(text, "openai", reasoning_items, reasoning_text,
                               tool_calls=self.last_tool_calls)

        # A server (or a test double) may answer a streaming request with a
        # standard JSON body instead of SSE. No data frame + a JSON body is
        # that fallback: parse it transparently.
        if sse_data_seen == 0 and not text and not cancelled:
            data = fallback_data
            if data is None and prelude:
                # iter_lines consumed the body: parse the buffered raw lines
                # instead (requests.Response.json() raises after consumption).
                try:
                    data = json.loads("\n".join(prelude))
                except Exception:
                    data = None
            if isinstance(data, dict) and data.get("choices") is not None:
                return self._consume_buffered_data(
                    data, native=native, prompt_est=prompt_est, t0=t0)

        # Detect truncated SSE streams (clean EOF without terminal finish_reason
        # or [DONE]) so partial answers never silently succeed.
        if (
            dropped is None
            and not cancelled
            and not self.stream_repetition
            and not self.reasoning_aborted
            and sse_data_seen > 0
            and not saw_done
            and not self.last_finish_reason
        ):
            self.stream_truncated = True
            committed = bool(text.strip() or reasoning_text or tool_call_parts)
            self.stream_tokens_committed = committed
            self._record_failure()
            self._retain_ambiguous_attempt(reason="truncated_sse")
            flush_stream(final=True)
            raise _classify_error(
                LLMError(
                    f"Stream from {self.cfg.base_url} ended prematurely "
                    "(truncated SSE without terminal finish_reason or [DONE])."),
                retryable=False,
                hard_quota=False,
                tokens_committed=committed,
                unbilled=False,
                post_accept_ambiguous=True,
            )

        # Preserve provider field presence: do not fabricate a missing
        # prompt/completion field here. compute_actual_cost treats partial
        # usage as incomplete/estimated (strict ledgers refuse it) using
        # prompt_est/out_tokens_est only for advisory estimates.
        usage, _usage_style = _billing_stream.merge_stream_usage_frames(
            usage_frames)
        if cancelled:
            self._retain_ambiguous_attempt(reason="cancelled_mid_stream")
            raise RunCancelledError(
                "Stopped by user; the partial reply is kept in "
                "client.partial_text.")
        if dropped is not None and not usage:
            # Retain upper-bound liability on mid-stream disconnect without usage.
            self._retain_ambiguous_attempt(reason=f"stream_drop:{type(dropped).__name__}")
        # WP-9619 F13: only a normally-completed stream confirms its usage
        # as a final observation.
        if usage:
            usage_tracker.observe(dict(usage), final=True)
        self.last_stream_usage_tracking = usage_tracker.settled_view()
        self._account(usage, timings, time.time() - t0, prompt_est, text)
        reported_tokens = max(reported_tokens,
                              int(self.last_completion_tokens or 0))
        self.last_stream_tokens = (reported_tokens or tokens_now())
        self.last_stream_tok_per_s = self.last_tok_per_s
        # Flush the tail deltas first (they still live in the pending lists),
        # then pin the exact final buffers; otherwise the final events would
        # append the same reasoning a second time.
        flush_stream(final=True)
        self.last_stream_content = text
        self.last_stream_reasoning = (
            "".join(reasoning_parts)[-_STREAM_LIVE_BUFFER:])
        self.last_stream_tokens = (reported_tokens or tokens_now())
        self.last_stream_tok_per_s = self.last_tok_per_s
        if dropped is not None:
            self._record_failure()
            committed = bool(
                text.strip() or reasoning_text or tool_call_parts)
            self.stream_tokens_committed = committed
            if isinstance(dropped, requests.exceptions.Timeout):
                # R10-F02: a read timeout means a stalled/slow backend, not a
                # transient drop; fail fast (keeping partial_text for the UI)
                # instead of replaying the POST into a crawling server.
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
            if not text.strip():
                oom = _oom_hint(str(dropped))
                raise _classify_error(
                    LLMError(
                        f"The connection to {self.cfg.base_url} dropped mid-reply "
                        f"({type(dropped).__name__}: {str(dropped)[:160]}).{oom}"),
                    retryable=(not committed) and not bool(oom),
                    hard_quota=False,
                    tokens_committed=committed,
                    unbilled=False,
                    post_accept_ambiguous=True,
                ) from dropped
            # Partial answer survives: flag it truncated so the existing
            # continuation machinery asks for the rest instead of losing it.
            self.stream_truncated = True
            print(f"\n[connection dropped mid-reply "
                  f"({type(dropped).__name__}); treating the reply as cut "
                  f"off]", file=sys.stderr)
        else:
            self.stream_tokens_committed = bool(
                text.strip() or reasoning_text or tool_call_parts)
        return text

    # ------------------------------------------------------------------ Anthropic
    # Native /v1/messages transport. `_chat_once` routes here when the config
    # targets Anthropic's own API. Everything before translation (outbound
    # secret guard, replay digest, telemetry) runs on the OpenAI-shaped
    # messages; everything after (the HTTP POST) speaks native Anthropic.

    def _consume_buffered_response(self, r, *, native: bool,
                                   prompt_est: int, t0: float) -> str:
        """Parse one standard JSON chat completion (the non-streaming path)."""
        data = self._parse_json_response(r, provider_name=self.provider_label())
        return self._consume_buffered_data(
            data, native=native, prompt_est=prompt_est, t0=t0)

    def _consume_buffered_data(self, data, *, native: bool,
                               prompt_est: int, t0: float) -> str:
        """Turn one parsed JSON completion into the reply text + telemetry."""
        try:
            self.last_finish_reason = (
                data["choices"][0].get("finish_reason") or "")
        except (KeyError, IndexError, AttributeError, TypeError):
            self.last_finish_reason = ""
        try:
            msg = data["choices"][0]["message"]
            text = (_tool_call_arguments(msg) if native else "") \
                or extract_content(msg)
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(
                f"Unexpected response shape: {json.dumps(data)[:500]}") from e
        reasoning_text = _reasoning_text(msg) if isinstance(msg, dict) else ""
        items = ([{"type": "reasoning_content", "text": reasoning_text}]
                 if reasoning_text else [])
        raw_calls = (msg.get("tool_calls") or []) if isinstance(msg, dict) else []
        self.last_tool_calls = list(raw_calls)
        self.last_reasoning_chars = len(reasoning_text)
        self._record_reasoning(text, "openai", items, reasoning_text,
                               tool_calls=raw_calls)
        if native and self._native_ok is None:
            self._native_ok = True
        self._account(data.get("usage") or {}, data.get("timings"),
                      time.time() - t0, prompt_est, text)
        return text

    def _consume_stream_response(self, r, *, prompt_est: int, t0: float,
                                 native: bool = False, cancel_event=None,
                                 on_stream=None) -> str:
        """Parse an SSE reply when the caller did not ask for streaming.

        The normal streamed path inside `_chat_once` carries the loop guards
        and continuation diagnostics; this reader exists for a server that
        answers a buffered request with `text/event-stream` anyway. It uses
        the same delta splitter and accounting, so the reply and telemetry are
        identical to the primary path.
        """
        external = (cancel_event if cancel_event is not None
                    else getattr(self, "cancel_event", None))
        sink = self.stream_callback
        splitter = _StreamThinkSplitter()
        guard = _StreamLoopGuard()
        out: list[str] = []
        tool_call_parts: dict[int, list[str]] = {}
        reasoning_parts: list[str] = []
        pending_reasoning: list[str] = []
        pending_content: list[str] = []
        usage: dict = {}
        usage_frames: list[dict] = []
        timings: dict | None = None
        reasoning_chars = 0
        counted_chars = 0
        reported_tokens = 0
        chunks = 0
        events = 0
        # WP-9619 F13: stream observation tracking for the fallback SSE
        # reader (same provisional/final semantics as the primary path).
        from ... import billing as _billing_stream_fb
        usage_tracker = _billing_stream_fb.UsageStreamTracker(
            provider=str(getattr(self.cfg, "provider", "") or ""),
            endpoint=str(getattr(self.cfg, "base_url", "") or ""))
        started = time.monotonic()
        first_token_at: float | None = None
        last_emit = started
        self.last_finish_reason = ""
        self.last_reasoning_chars = 0
        self.stream_phase = ""
        self.stream_truncated = False
        self.stream_repetition = False

        def emit(final: bool = False) -> None:
            nonlocal pending_reasoning, pending_content, chunks, last_emit
            nonlocal events
            rtext, ctext = "".join(pending_reasoning), "".join(pending_content)
            if not (rtext or ctext or final):
                return
            now = time.monotonic()
            elapsed = max(now - (first_token_at or started), 0.001)
            cpt = self.chars_per_token or CHARS_PER_TOKEN
            tokens = reported_tokens or int(counted_chars / cpt)
            phase = ("reasoning" if rtext and not ctext else
                     "content" if ctext
                     else (self.stream_phase or "content"))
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

        with self._active_response_lock:
            self._active_response = r
        try:
            if self._cancel_requested(external):
                raise RunCancelledError(
                    "Stopped by user; nothing was read from the reply.")
            for raw in r.iter_lines(decode_unicode=True):
                if self._watch_fired():
                    raise RuntimeError("request progress watchdog fired")
                if self._cancel_requested(external):
                    self.partial_text = strip_reasoning("".join(out))
                    raise RunCancelledError(
                        "Stopped by user; the partial reply is kept in "
                        "client.partial_text.")
                if not raw:
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                if raw.startswith(":"):
                    continue
                self._progress_touch()
                if not raw.startswith("data:"):
                    continue
                body = raw[5:].lstrip()
                if body.strip() == "[DONE]":
                    break
                try:
                    obj = json.loads(body)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                output_obj = obj.get("output")
                nested_choices = (
                    output_obj.get("choices")
                    if isinstance(output_obj, dict)
                    and isinstance(output_obj.get("choices"), list)
                    else None
                )
                frame_usage = obj.get("usage")
                if not (isinstance(frame_usage, dict) and frame_usage):
                    frame_usage = None
                    if isinstance(output_obj, dict):
                        cand = output_obj.get("usage")
                        if isinstance(cand, dict) and cand:
                            frame_usage = cand
                    if frame_usage is None:
                        for choice in list(obj.get("choices") or ()) + list(
                                nested_choices or ()):
                            if not isinstance(choice, dict):
                                continue
                            cand = choice.get("usage")
                            if isinstance(cand, dict) and cand:
                                frame_usage = cand
                                break
                if isinstance(frame_usage, dict) and frame_usage:
                    usage = frame_usage
                    # A usage frame can land before the last deltas; switch
                    # the live counter to the reported count immediately.
                    if _positive_int(usage.get("completion_tokens")):
                        reported_tokens = int(usage["completion_tokens"])
                    # WP-9619 F13: usage frames observed mid-stream are
                    # provisional until the stream completes. Keep every
                    # frame so incremental delta usage can be merged once.
                    usage_frames.append(dict(usage))
                    usage_tracker.observe(dict(usage), provisional=True)
                if obj.get("timings"):
                    timings = obj["timings"]
                choices = obj.get("choices")
                if not isinstance(choices, list) or not choices:
                    choices = nested_choices
                if not isinstance(choices, list) or not choices:
                    continue
                try:
                    chunk = choices[0]
                    d = chunk.get("delta") or {}
                    fr = chunk.get("finish_reason") or ""
                except Exception:
                    continue
                if fr:
                    self.last_finish_reason = fr
                if fr == "length":
                    self.stream_truncated = True
                delta = d.get("content")
                rc = _reasoning_text(d)
                tc_added = 0
                if native:
                    for tc in (d.get("tool_calls") or []):
                        if not isinstance(tc, dict):
                            continue
                        idx = int(tc.get("index", 0) or 0)
                        fn = tc.get("function") or {}
                        args = fn.get("arguments")
                        if isinstance(args, dict):
                            s = json.dumps(args)
                            tool_call_parts.setdefault(idx, []).append(s)
                            tc_added += len(s)
                        elif isinstance(args, str) and args:
                            tool_call_parts.setdefault(idx, []).append(args)
                            tc_added += len(args)
                if not delta and not rc and not tc_added:
                    continue
                if first_token_at is None:
                    first_token_at = time.monotonic()
                    self.first_token_at = first_token_at
                if tc_added:
                    counted_chars += tc_added
                if rc:
                    if pending_content:
                        emit()              # keep content before thoughts
                    reasoning_chars += len(rc)
                    reasoning_parts.append(rc)
                    pending_reasoning.append(rc)
                    counted_chars += len(rc)
                if delta:
                    out.append(delta)
                    inline_reasoning, visible = splitter.feed(delta)
                    counted_chars += len(delta)
                    if inline_reasoning:
                        if pending_content:
                            emit()
                        reasoning_chars += len(inline_reasoning)
                        reasoning_parts.append(inline_reasoning)
                        pending_reasoning.append(inline_reasoning)
                    if visible:
                        if pending_reasoning:
                            emit()
                        pending_content.append(visible)
                        if sink is not None:
                            try:
                                sink(visible)
                            except Exception:
                                pass
                        elif self.echo_stream:
                            sys.stdout.write(visible)
                            sys.stdout.flush()
                    if guard.feed(self, delta):
                        break
                if self._cancel_requested(external):
                    self.partial_text = strip_reasoning("".join(out))
                    raise RunCancelledError(
                        "Stopped by user; the partial reply is kept in "
                        "client.partial_text.")
                chunks += 1
                now = time.monotonic()
                if chunks >= 15 or (
                        (pending_reasoning or pending_content)
                        and now - last_emit >= 0.1):
                    emit()
        except requests.exceptions.RequestException as e:
            if self._cancel_requested(external):
                # cancel() closed the socket from another thread and the
                # read surfaced as a transport error: this is a stop, not a
                # completed reply (mirrors the in-loop cancel checks).
                self.partial_text = strip_reasoning("".join(out))
                raise RunCancelledError(
                    "Stopped by user; the partial reply is kept in "
                    "client.partial_text.") from e
            self._record_failure()
            partial = strip_reasoning("".join(out))
            self.partial_text = partial
            committed = bool(
                partial.strip() or reasoning_parts or tool_call_parts)
            self.stream_tokens_committed = committed
            if isinstance(e, requests.exceptions.Timeout):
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
                ) from e
            oom = _oom_hint(str(e))
            raise _classify_error(
                LLMError(
                    f"The connection to {self.cfg.base_url} dropped mid-reply "
                    f"({type(e).__name__}: {str(e)[:160]}).{oom}"),
                retryable=(not committed) and not bool(oom),
                hard_quota=False,
                tokens_committed=committed,
                unbilled=False,
                post_accept_ambiguous=True,
            ) from e
        finally:
            with self._active_response_lock:
                if self._active_response is r:
                    self._active_response = None
            _close(r)
        tail_reasoning, tail_content = splitter.flush()
        if tail_reasoning:
            reasoning_chars += len(tail_reasoning)
            reasoning_parts.append(tail_reasoning)
            pending_reasoning.append(tail_reasoning)
        if tail_content:
            pending_content.append(tail_content)
            if sink is not None:
                try:
                    sink(tail_content)
                except Exception:
                    pass
            elif self.echo_stream:
                sys.stdout.write(tail_content)
                sys.stdout.flush()
        if sink is None and self.echo_stream:
            sys.stdout.write("\n")
        self.last_reasoning_chars = reasoning_chars
        tc_text = ""
        if native and tool_call_parts:
            first_idx = sorted(tool_call_parts)[0]
            cand = "".join(tool_call_parts[first_idx])
            if cand.strip():
                tc_text = cand
        text = tc_text or strip_trailing_stop_token_spam(
            strip_reasoning("".join(out)))
        if native and self._native_ok is None and text:
            self._native_ok = True
        self.partial_text = text
        reasoning_text = "".join(reasoning_parts)
        reasoning_items = ([{"type": "reasoning_content", "text": reasoning_text}]
                           if reasoning_text else [])
        self._record_reasoning(text, "openai", reasoning_items, reasoning_text)
        usage, _usage_style = _billing_stream_fb.merge_stream_usage_frames(
            usage_frames)
        # Preserve provider field presence; missing components stay partial
        # and are estimated only in advisory billing, never labelled exact.
        # WP-9619 F13: the fallback reader confirms its collected usage as a
        # final observation only when the stream ran to completion.
        if usage:
            usage_tracker.observe(dict(usage), final=True)
        self.last_stream_usage_tracking = usage_tracker.settled_view()
        self._account(usage, timings, time.time() - t0, prompt_est, text)
        reported_tokens = max(reported_tokens,
                              int(self.last_completion_tokens or 0))
        emit(final=True)
        self.last_stream_tokens = reported_tokens
        self.last_stream_tok_per_s = self.last_tok_per_s
        self.last_stream_content = text
        self.last_stream_reasoning = (
            "".join(reasoning_parts)[-_STREAM_LIVE_BUFFER:])
        return text

    @staticmethod
    def _tools_rejected(err: Exception) -> bool:
        low = str(err).lower()
        return any(w in low for w in ("tools", "tool_choice", "tool calling",
                                      "function call", "tool use"))

    @staticmethod
    def _cache_markers_rejected_by(err: Exception) -> bool:
        low = str(err).lower()
        return "cache_control" in low or "cache-control" in low

    @staticmethod
    def _response_format_rejected_by(err: Exception) -> bool:
        """True when a 400 says the SERVER cannot honour the structured-output
        request (not that our payload is otherwise malformed): llama.cpp-style
        `response_format` complaints, OpenAI's "Invalid schema for
        response_format", Ollama/vLLM "json_schema is not supported" or
        "unknown field" errors naming one of the two modes."""
        low = str(err).lower()
        if "response_format" in low:
            return True
        return (("json_schema" in low or "json_object" in low)
                and any(w in low for w in
                        ("unsupported", "not supported", "unknown", "invalid",
                         "unexpected", "unrecognized", "unrecognised",
                         "rejected", "does not", "cannot", "unable")))

    def _downgrade_response_format(self, payload: dict,
                                   err: Exception) -> bool:
        """Handle a structured-output 400 once: flip the tier this request
        used off the per-(base_url, model) capability cache and report that a
        lower tier exists, so the caller re-sends immediately. Tiers:
        json_schema -> json_object -> plain prompt. A second 400 on the same
        tier is a genuine error (the cache already says the tier is out),
        which keeps a server that 400s for an unrelated reason from looping."""
        rf = (payload.get("response_format") or {}).get("type") or ""
        if not rf or not self._response_format_rejected_by(err):
            return False
        tier = "schema" if rf == "json_schema" else "object"
        if not _json_caps(self.cfg.base_url, self.cfg.model).get(tier, True):
            return False
        _deny_json_cap(self.cfg.base_url, self.cfg.model, tier)
        self._emit_error_code("schema_rejection")
        if tier == "schema":
            print("[engine JSON mode: this server refused json_schema; "
                  "retrying with json_object]", file=sys.stderr)
        else:
            print("[engine JSON mode: this server refused json_object; "
                  "retrying with plain JSON prompting]", file=sys.stderr)
        return True

    def _apply_acceleration(self, payload: dict) -> None:
        """Attach the local-inference speed-up keys when this endpoint
        is self-hosted, the settings ask for them, and a previous call has not
        already seen this server refuse them. Keys a `[sampler]` table set by
        hand win: the user's own spelling is left untouched."""
        if not _is_local_server(self.cfg):
            return
        caps = _accel_caps(self.cfg.base_url, self.cfg.model)
        if getattr(self.cfg, "enable_prompt_cache", True) \
                and caps.get("cache", True) \
                and _ACCEL_CACHE_KEY not in payload:
            payload[_ACCEL_CACHE_KEY] = True
        if getattr(self.cfg, "enable_prompt_lookup", False) \
                and caps.get("lookup", True) \
                and _ACCEL_LOOKUP_KEY not in payload:
            n = getattr(self.cfg, "prompt_lookup_num_tokens", 10)
            try:
                n = int(n)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                payload[_ACCEL_LOOKUP_KEY] = n

    # BUG-1010: a 400 that NAMES a different optional feature was rejected
    # for that feature, not for the acceleration keys. Charging it to
    # cache_prompt flipped the cap, re-sent the request, and turned the
    # documented "unrelated 400 raises as-is" rung into a fourth call --
    # hidden in full-suite runs by the process-global denial cache the
    # preceding tests warm up, visible the moment one runs standalone.

    _ACCEL_FOREIGN_HINTS = (
        "response_format", "json_schema", "json_object", "tools",
        "tool_choice", "messages", "temperature", "grammar")

    def _deny_accel_caps(self, payload: dict, err: Exception) -> bool:
        """Handle a status rejection that may be caused by the acceleration
        keys: flip the attached-but-unproven ones off for this (base_url,
        model) and report that the caller should re-send without them. Only
        fires on 400/422 (an endpoint validating its request schema) while the
        payload still carries at least one acceleration key this cache has not
        yet refused; a second rejection of the same keys is a genuine error,
        which keeps a server that 400s for an unrelated reason from looping."""
        attached = [k for k in (_ACCEL_CACHE_KEY, _ACCEL_LOOKUP_KEY)
                    if k in payload]
        if not attached:
            return False
        low = str(err).lower()
        if not any(low.startswith(f"server returned {code}")
                   for code in ("400", "422")):
            return False
        if (any(h in low for h in self._ACCEL_FOREIGN_HINTS)
                and not any(k in low for k in (_ACCEL_CACHE_KEY,
                                               _ACCEL_LOOKUP_KEY))):
            return False     # the server told us what it actually disliked
        caps = _accel_caps(self.cfg.base_url, self.cfg.model)
        names = {_ACCEL_CACHE_KEY: "cache", _ACCEL_LOOKUP_KEY: "lookup"}
        fresh = [k for k in attached if caps.get(names[k], True)]
        if _ACCEL_LOOKUP_KEY in low and _ACCEL_CACHE_KEY not in low:
            # Server specifically blamed prompt_lookup_num_tokens; keep
            # cache_prompt active instead of disabling both.
            fresh = [k for k in fresh if k == _ACCEL_LOOKUP_KEY]
        if not fresh:
            return False
        for k in fresh:
            _deny_accel_cap(self.cfg.base_url, self.cfg.model, names[k])
        print(f"[local acceleration: this server refused "
              f"{', '.join(fresh)}; retrying without it]", file=sys.stderr)
        return True

    def _apply_cache_markers(self, msgs: list[dict]) -> bool:
        """In explicit prompt-cache mode, wrap the breakpoint messages' content
        in a content-part array carrying a `cache_control` marker: system end,
        user0 end, and the last message. Returns True when any marker was
        added. No-op when the mode is not explicit, or a 400 rejection already
        disabled markers for this server+model."""
        if self._cache_markers_rejected:
            return False
        from ...providers import cache_mode_for, provider_for
        if cache_mode_for(self.cfg) != "explicit":
            return False
        prov = provider_for(self.cfg.base_url, self.cfg.model)
        max_markers = prov.max_markers or 4
        ttl = (getattr(self.cfg, "prompt_cache_ttl", "5m")
               or "5m").strip().lower()
        if prov.ttls and ttl not in prov.ttls:
            ttl = ""       # an unsupported TTL: send a plain ephemeral marker
        idxs: list[int] = []
        for i, m in enumerate(msgs):
            if m.get("role") == "system":
                idxs.append(i)
                break
        for i, m in enumerate(msgs):
            if m.get("role") == "user" and i not in idxs:
                idxs.append(i)
                break
        if idxs and idxs[-1] != len(msgs) - 1:
            idxs.append(len(msgs) - 1)
        added = False
        for i in idxs[:max_markers]:
            content = msgs[i].get("content")
            if not isinstance(content, str):
                continue
            cc: dict = {"type": "ephemeral"}
            if ttl:
                cc["ttl"] = ttl
            msgs[i]["content"] = [{"type": "text", "text": content,
                                   "cache_control": cc}]
            added = True
        return added

    @staticmethod
    def _schema_has_big_fields(schema: dict | None) -> bool:
        """True when the schema has a string field large enough to hold real
        file content, anywhere in its nested structure.

        A cut step reply died inside a short field (STEP_SCHEMA caps `content`
        at 8000), so a bigger budget cannot help; such schemas skip budget
        escalation. A schema with a nested big string -- INTERFACE_SCHEMA's
        ``files[].code`` at 12000 -- is answer-style, so chat_json escalates
        the budget instead of re-sending a truncated draft (CLI-01). Walks
        ``properties``, ``items``, ``additionalProperties``,
        ``anyOf``/``oneOf``/``allOf`` and ``$defs``/``definitions`` with a
        cycle/depth guard."""
        _big = _BIG_FIELD_MIN

        def _walk(node, depth: int, seen: set) -> bool:
            if not isinstance(node, dict) or depth <= 0:
                return False
            node_id = id(node)
            if node_id in seen:
                return False
            seen.add(node_id)
            if node.get("type") == "string":
                try:
                    if int(node.get("maxLength") or 0) > _big:
                        return True
                except (TypeError, ValueError):
                    pass
            for key in ("properties", "$defs", "definitions"):
                sub = node.get(key)
                if isinstance(sub, dict):
                    for child in sub.values():
                        if _walk(child, depth - 1, seen):
                            return True
            for key in ("items", "additionalProperties"):
                sub = node.get(key)
                if isinstance(sub, list):
                    if any(_walk(child, depth - 1, seen) for child in sub):
                        return True
                elif isinstance(sub, dict):
                    if _walk(sub, depth - 1, seen):
                        return True
            for key in ("anyOf", "oneOf", "allOf"):
                sub = node.get(key)
                if isinstance(sub, list):
                    if any(_walk(child, depth - 1, seen) for child in sub):
                        return True
            return False

        return _walk(schema, 32, set())

    def _reasoning_cap_chars(self, max_tokens: int) -> tuple[int, int]:
        """(chars, tokens) ceiling on hidden reasoning for a streamed reply.

        A thinking model can stream unbounded hidden reasoning with no visible
        content (the visible ``max_tokens`` budget does not cap it). Bound it
        so the stream can abort a runaway and let ``chat()`` re-ask cleanly
        with thinking disabled (CLI-06). An explicit ``max_reasoning_tokens``
        config wins; otherwise reasoning may use at most the visible reply
        budget (floor 512 tokens)."""
        explicit = int(getattr(self.cfg, "max_reasoning_tokens", 0) or 0)
        tokens = explicit if explicit > 0 else max(512, int(max_tokens))
        cpt = float(self.chars_per_token or CHARS_PER_TOKEN)
        return int(tokens * cpt), tokens
