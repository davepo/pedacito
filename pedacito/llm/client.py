"""OpenAI-compatible client: chat completions, JSON-schema tool calls, and
model warmup.

Thin router: ``LLMClient`` is assembled from the transport mixins in
``pedacito.llm.transports``, and the module-level reasoning/thinking/effort,
wire-param sanitization, retry/backoff and telemetry-normalization helpers live
in ``pedacito.llm.diagnostics``. Every symbol below is re-exported so callers
that import from ``pedacito.llm.client`` (and the ``pedacito.llm`` facade) keep
working unchanged.

Usage
-----
    from .llm import LLMClient

    client = LLMClient(cfg)
    client.check()                       # verify the server and model
    text = client.chat(messages, max_tokens=500)
    step = client.chat_json(messages, schema, max_tokens=500)

Only dependency is ``requests``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import random
import sys
import threading
import time
import uuid
from urllib.parse import urlparse

from . import cooldowns as _cooldowns
from .transports.base import request_scope

from .errors import (
    BudgetExceeded,
    BudgetExhausted,
    CancelledError,
    CircuitOpenError,
    ContextOverflowError,
    LLMError,
    RateLimitPausedError,
    RunCancelledError,
    SecretConfirmationRequired,
    TemplateError,
    _Transient,
)
from .tokens import (
    _cut_field,
    _reasoning_payload_texts,
    _strip_reasoning_payload,
    estimate_messages,
    estimate_tokens,
    fold_system,
    merge_consecutive,
    repair_truncated_json,
)
from .streaming import CallTiming, RetryPolicy, _RequestProgressWatch
from .routing import (
    _api_key,
    _is_local_server,
    cache_status_for,
    is_external_provider,
    requests,
)

from .. import security as security_mod
from ..leases import bound_context_by_headroom  # noqa: F401

# Re-export the diagnostics + wire-param helpers (kept in diagnostics.py) so
# every symbol previously importable from this module stays importable.
from .diagnostics import (  # noqa: F401
    CONNECT_HELP,
    LOAD_HELP,
    EFFORT_LEVELS,
    EFFORT_ORDER,
    _EFFORT_WIRE_VALUES,
    _GIB,
    _HOSTED_SAMPLING_KEYS,
    _LOADING,
    _LOAD_FAILED,
    _LOCAL_THINKING_OFF,
    _MAX_RATE_LIMIT_RETRIES,
    _MAX_INLINE_RATE_WAIT,
    _OOM_MARKERS,
    _PROTECTED_SAMPLER_KEYS,
    _REAL_POST,
    _REAL_SLEEP,
    _TEMPLATE_HINTS,
    _VISION_UNSUPPORTED_HINTS,
    _CONTEXT_OVERFLOW_RE,
    _always_thinks,
    _append_message_text,
    _close,
    _has,
    _host_name,
    _hosted_sampling,
    _hosted_thinking_off,
    _is_deepseek,
    _is_effort_model,
    _is_gemma_reasoning,
    _is_glm_reasoning,
    _is_gpt_oss,
    _is_granite_reasoning,
    _is_inkling,
    _is_kimi,
    _is_kimi_reasoning,
    _is_liquid_reasoning,
    _is_magistral,
    _is_nanbeige,
    _is_qwen_soft,
    _is_seed_oss,
    _local_thinking_off,
    _model_name,
    _omit_hosted_temp,
    _oom_hint,
    _positive_int,
    _real_post,
    _supports_reasoning_effort,
    _usage_tokens,
    effort_transport_fields,
    one_shot_completion,
    parse_model_effort,
    resolve_effective_effort,
    thinking_off_fields,
    thinking_suffix_for,
    unload_model,
    ThinkingWirePayload,
    build_thinking_wire,
    build_thinking_wire_for_cfg,
    resolve_requested_thinking_level,
    strip_unsupported_thinking_fields,
    thinking_level_is_set,
)

from .transports import (  # noqa: F401
    _AnthropicTransportMixin,
    _BaseTransportMixin,
    _GeminiTransportMixin,
    _HttpTransportMixin,
    _LocalTransportMixin,
    _OpenAICompatMixin,
    _OpenAIResponsesTransportMixin,
)

# Never re-send a failed/truncated assistant draft that would eat more than
# this fraction of the remaining context window on a JSON retry (CLI-01).
_RETRY_ECHO_MAX_FRACTION = 0.4


def _format_usd(amount: float) -> str:
    """A dollar figure that never displays a sub-cent budget as ``$0.00``.

    Amounts below one cent keep four decimals (``$0.0005``). Larger amounts
    keep two to four decimals, trailing zeros trimmed (``$0.05``, ``$0.015``,
    ``$1.2345``)."""
    value = float(amount or 0)
    if abs(value) < 0.01:
        return f"${value:.4f}"
    whole, _, frac = f"{value:.4f}".partition(".")
    frac = frac.rstrip("0")
    if len(frac) < 2:
        frac = (frac + "00")[:2]
    return f"${whole}.{frac}"


class _ThreadLocalSession:
    """A ``requests.Session`` facade that keeps one Session per thread.

    ``requests.Session`` is not thread-safe, and ``LLMClient`` may be driven
    from several threads (parallel subagents, the GUI stop thread closing the
    socket pool). Each thread gets its own Session on first use; ``close()``
    closes every Session this facade ever created, so a per-job client never
    leaks socket pools. The ``post``/``get`` surface matches what the transport
    mixins call, so the facade slots in behind the existing ``self._session``
    attribute unchanged.
    """

    def __init__(self, tracker=None):
        self._local = threading.local()
        self._tracker = tracker
        self._sessions: list = []
        self._lock = threading.Lock()

    def _get(self):
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            if self._tracker is not None:
                try:
                    from .routing import track_session_cancellation
                    track_session_cancellation(sess, self._tracker)
                except Exception:
                    pass
            self._local.session = sess
            with self._lock:
                self._sessions.append(sess)
        return sess

    def post(self, url, **kw):
        return self._get().post(url, **kw)

    def get(self, url, **kw):
        return self._get().get(url, **kw)

    def close(self):
        with self._lock:
            sessions, self._sessions = self._sessions, []
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass


class CutoverDispatchMissing(RuntimeError):
    """Fail-closed cutover egres boundary missing durable dispatch identity."""


class _RouteField:
    """Session default outside a call; private snapshot during dispatch."""

    def __set_name__(self, owner, name):
        self.name = name

    def _state(self, client):
        local = getattr(client, "_request_local", None)
        binding = getattr(local, "binding", None)
        return binding if binding is not None else vars(client)

    def __get__(self, client, owner=None):
        if client is None:
            return self
        try:
            return self._state(client)[self.name]
        except KeyError:
            raise AttributeError(self.name) from None

    def __set__(self, client, value):
        self._state(client)[self.name] = value


class LLMClient(
    _HttpTransportMixin,
    _BaseTransportMixin,
    _OpenAICompatMixin,
    _AnthropicTransportMixin,
    _GeminiTransportMixin,
    _OpenAIResponsesTransportMixin,
    _LocalTransportMixin,
):
    """A thin client for one model server + model, handling retries, template
    quirks, and reasoning-model output transparently.

    Sampler parameters in `cfg.sampler` are merged into every request body
    verbatim (top_k, min_p, repeat_penalty, seed, ...); the accepted set
    differs per server, so they have no first-class config field.
    """

    cfg = _RouteField()
    _bound_cfg = _RouteField()
    _bound_key = _RouteField()
    _bound_api_key = _RouteField()
    url = _RouteField()
    headers = _RouteField()
    _wire_model = _RouteField()
    _prov = _RouteField()
    _caps = _RouteField()
    cli_effort = _RouteField()
    inline_effort = _RouteField()
    context_manager = _RouteField()
    local_moe = _RouteField()
    max_concurrency = _RouteField()
    _policy_rev = _RouteField()
    _policy_sig = _RouteField()
    _policy_parent_rev = _RouteField()
    _policy_parent_sig = _RouteField()
    _policy_source_cfg = _RouteField()
    _policy_parent_cfg = _RouteField()
    _policy_profile_ref = _RouteField()
    last_cost_route = _RouteField()
    last_policy_resolution = _RouteField()

    def __init__(self, cfg):
        self._request_local = threading.local()
        self._binding_lock = threading.RLock()
        # WP-9618: apply the configured model policy before the client captures
        # its endpoint/model/headers. A denial blocks construction (well before
        # any request); fixed pins/overrides select the exact route, and the
        # selected profile's credential fields are applied when it has its own.
        # WP-9618 Repair 1: NO broad exception swallow here -- policy denials
        # and derive/policy failures surface instead of silently routing on
        # the unpoliced config.
        self._policy_source_cfg = cfg
        parent_cfg = getattr(cfg, "_policy_parent_cfg", None)
        self._policy_parent_cfg = (
            parent_cfg if (parent_cfg is not None and parent_cfg is not cfg)
            else None)
        self._policy_profile_ref = str(
            getattr(cfg, "_policy_profile_ref", "")
            or getattr(cfg, "active_profile", "") or "")
        from .. import model_policy as _mp
        policy_res = _mp.resolve_cfg_route(
            cfg, profile_ref=str(getattr(cfg, "active_profile", "") or ""))
        if policy_res.configured:
            cfg = self._cfg_for_policy_resolution(cfg, policy_res)
        # WP-9618 Repair 1 & 2: remember the source (and optional parent) config
        # + policy revision/signature so dispatch detects ALL in-place policy /
        # consent / constraint / rule updates and never sends on a stale route.
        self._policy_rev = int(
            getattr(self._policy_source_cfg, "_policy_revision", 0) or 0)
        self._policy_sig = self._policy_signature(self._policy_source_cfg)
        self._policy_parent_rev = (
            int(getattr(self._policy_parent_cfg, "_policy_revision", 0) or 0)
            if self._policy_parent_cfg is not None else 0)
        self._policy_parent_sig = (
            self._policy_signature(self._policy_parent_cfg)
            if self._policy_parent_cfg is not None else None)
        self.cache_metrics: dict[str, float] = {
            "cache_hit_ratio": 0.0, "cache_hit_tokens": 0.0,
            "cache_input_tokens": 0.0, "cache_write_tokens": 0.0,
        }
        self._rebind_cfg(cfg)
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "reasoning_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "fresh_input_tokens": 0,
                      "provider_total_tokens": 0,
                      "seconds": 0.0, "cost": 0.0, "by_site": {},
                      "usage_complete_calls": 0, "usage_partial_calls": 0,
                      "usage_missing_calls": 0,
                      "prompt_tokens_estimated": 0,
                      "completion_tokens_estimated": 0}
        self._active_connections: set = set()
        self._active_connections_lock = threading.Lock()
        self._active_cooldown_ticket = None
        self._active_cooldown_key = None
        self._session = _ThreadLocalSession(self._track_active_connection)
        self._session_used = False
        self._session_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._circuit_lock = threading.Lock()
        self._cancel = threading.Event()
        # Optional external cancellation token (threading.Event, a callable
        # predicate, or any object with is_set()). The GUI sets it to the
        # active job's token so Stop closes an in-flight SSE socket at once.
        self.cancel_event = None
        # Called with each streamed text delta instead of echoing to stdout
        # (GUI streaming, tests). None = echo to stdout.
        self.stream_callback = None
        # Called with one rich dict per throttled stream progress event:
        # {kind: "llm_stream", phase, delta_reasoning, delta_content,
        #  tokens_so_far, tok_per_sec, ...}. `on_stream_event` is an alias so
        # integrations can use either spelling.
        self.on_stream = None
        self.on_stream_event = None
        # The live SSE response, so cancel() can close the socket from the
        # Stop thread instead of waiting for the next line to arrive.
        self._active_response = None
        self._active_response_lock = threading.Lock()
        self.echo_stream = True
        # A hidden-reasoning runaway can fail one answer call and trigger a
        # rebuild in the same task. Keep the fallback across those calls.
        self._disable_thinking_after_empty = False
        # Called with one dict per finished request (events.py attaches here).
        self.on_call = None
        # Called with {provider, model, phase, stream} just BEFORE each request
        # leaves (the GUI heartbeat / TUI "waiting for ..." line).
        self.on_start = None
        # Label for the current call site (gather / answer / repair / ...);
        # set with `client.site = "answer"` and read by usage accounting.
        # Per-thread so concurrent subagent task workers sharing a parent
        # client never leak "subagent" attribution into the coordinator thread.
        self._site_local = threading.local()
        self._site_default = ""
        # Reservation token held against a strict RunBudget for the in-flight
        # call in THIS thread; set by `_reserve_call` before the request and
        # settled in `_account` (or released cleanly on a failed attempt). It
        # lives in `threading.local` so retries, fallback downgrades and
        # parallel subagents can never clobber or poison one another's budget.
        self._reservation_local = threading.local()
        # Per-thread scratch for chat_turn()'s pending tool schemas, so the
        # OpenAI-compatible transport's downgrade re-sends keep the tool list
        # without threading it through every recursive call.
        self._turn_local = threading.local()
        # LH3: per-thread scratch & last verified live slot observation.
        self._kv_local = threading.local()
        self._last_verified_slot_id: int | None = None
        self._observed_server_generation: str = ""
        # Text streamed before a cancel or a mid-stream disconnect.
        self.partial_text = ""
        # Temporary sampling temperature (best-of-N candidates); None = config.
        self._temp_override: float | None = None
        # OpenAI Responses API multi-turn state (last response id & encrypted
        # reasoning items preserved across tool loops).
        self.last_response_id: str = ""
        self.last_reasoning_items: list[dict] = []
        self._responses_reasoning_by_text: dict[str, list[dict]] = {}
        # Per-transport reasoning attached to the assistant turn that produced
        # it.  The key is the visible assistant text, so the next tool-call turn
        # can carry the opaque reasoning back without ever echoing it as
        # visible content.
        self._reasoning_by_text: dict[str, dict] = {}
        # Worked step examples built from the real project (set by the agent):
        # shown instead of one dummy object when the server has no grammar.
        self.fewshot: list[dict] = []
        # None = untested; False after a server rejected stream_options.
        self._stream_usage_ok: bool | None = None
        # Learned once the template rejects a system role.
        self._no_system_role = False
        # Grammar-constrained JSON support: None = not probed (assume yes),
        # True = server advertises response_format/json_schema, False = it
        # answered the probe without advertising it (such requests fall back to
        # JSON prompting).
        self._schema_supported: bool | None = None
        # Native tool calling for step schemas (cfg.tool_mode = "native"):
        # None = not tried; False once the server rejected `tools`.
        # `native_override` lets `calibrate` A/B the two modes.
        self._native_ok: bool | None = None
        self.native_override: bool | None = None
        # Explicit prompt-cache markers (cache_control): False once the server
        # returned 400 on them; then this client falls back to implicit.
        self._cache_markers_rejected = False
        # "length" means cut off mid-answer: "valid JSON we never let it finish".
        self.last_finish_reason = ""
        # Which rung of the structured-output ladder the last request actually
        # used: "strict" (json_schema), "json_object", or "prompt_only". Read by
        # the structured-edit path so a reply is never labelled "sampler-enforced"
        # when the server only got a JSON-object or plain-prompt request.
        self.last_schema_enforcement = ""
        # Calibrated chars-per-token from the server's tokenizer endpoint
        # (calibrate_tokenizer); 0.0 = uncalibrated, module heuristic applies.
        self.chars_per_token = 0.0
        # Truncation signal for streamed replies (finish_reason arrives on the
        # final SSE chunk); cleared per _chat_once call, sticky within it.
        self.stream_truncated = False
        # True when the degenerate-loop guard cut a repeating stream (see
        # _repeat_run); companion of stream_truncated for reports/telemetry.
        self.stream_repetition = False
        # True when the hidden-reasoning ceiling aborted a streamed reply
        # early (CLI-06); reset per attempt in _chat_once.
        self.reasoning_aborted = False
        # One-shot nudge armed by those guards: the next LOCAL request adds a
        # gentle presence_penalty instead of freezing the temperature to 0.
        self._nudge_presence = False
        # Chars of hidden reasoning in the last streamed attempt. chat()'s
        # empty-completion retry uses it to tell an instant-EOS flake (retry
        # identical) from a thinking runaway (retry with thinking disabled).
        self.last_reasoning_chars = 0
        # Live/final view of the last streamed reply: the reasoning pane, the
        # visible answer, and the token/speed counters the GUI drawer and TUI
        # status line render. Cleared at the start of every streamed attempt.
        self.stream_phase = ""
        self.last_stream_reasoning = ""
        self.last_stream_content = ""
        self.last_stream_tokens = 0
        self.last_stream_tok_per_s = 0.0
        self.first_token_at = None
        # Wall-clock anchors for the public timing record (`timing_record()`),
        # used by the speed probe: request_started_at is just before the HTTP
        # POST, first_token_at is the first content/reasoning delta of a
        # streamed reply. None means the reply was buffered (or no token
        # ever arrived).
        self.request_started_at = 0.0
        # The last server-reported llama.cpp `timings` block (prompt_per_second
        # / predicted_per_second), when the endpoint sends one; exposed through
        # `timing_record()`.
        self.last_timings: dict = {}
        # Circuit breaker: consecutive transport/server failures, and the
        # monotonic deadline before which calls fail fast. A success closes it.
        self._failures = 0
        self._circuit_until = 0.0
        self.circuit_trips = 0
        # Live telemetry (GUI footer, CLI ribbon): the LAST call's token
        # counts, wall time and speed, set in `_account`; session averages
        # come from the shared stats ledger. `active_model_role` labels who
        # is answering: worker / planner / verifier / scout / specialist,
        # with the profile, model and routing specialty when one applies.
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.last_reasoning_tokens = 0
        self.last_cached_tokens = 0
        self.last_cache_write_tokens = 0
        self.last_fresh_input_tokens = 0
        self.last_elapsed_s = 0.0
        self.last_tok_per_s = 0.0
        # Separate TTFT / prefill / decode speed (ARCH-27): the last call's
        # time-to-first-token, prompt processing speed and generation speed, so
        # a slow prefill never deflates the reported decode tok/s.
        self.last_ttft_s = 0.0
        self.last_prefill_tok_per_s = 0.0
        self.last_decode_tok_per_s = 0.0
        # Tool calls the last turn produced (filled by chat_turn / the native
        # transports), so the interleaved loop can dispatch them without
        # re-parsing the raw response.
        self.last_tool_calls: list[dict] = []
        # Hosted cost telemetry (WP-8006): the last observed prompt-cache hit
        # timestamp (wall clock, seconds) and the most recent routing decision.
        # Both are in-memory only, so /api/state never touches disk for them.
        self.last_cache_hit_at = 0.0
        self.last_cost_route = None
        self.last_policy_resolution = None
        self.active_model_role = {
            "profile": str(getattr(cfg, "active_profile", "") or ""),
            "model": str(cfg.model or ""),
            "role": "worker",
            "specialty": "",
        }
        # WP-8602a: canonical thinking wire telemetry for the last call
        # (effective canonical level, wire mechanism actually used, honest hint).
        self.last_thinking_level = ""
        self.last_thinking_mechanism = ""
        self.last_thinking_ui_hint = ""
        # L2: the per-call thinking overrides the `call` event record needs.
        # Native transports do not update `last_thinking_level`, so `_account`
        # resolves the level from these plus the config for every call.
        self._call_thinking_level: str | None = None
        self._call_disable_thinking: bool | None = None
        self.last_quote = None
        self._ambiguous_reservations: list[dict] = []
        self._headroom_ctx_cap: int | None = None
        self._last_headroom_info: dict | None = None

    @property
    def _active_reservation(self):
        """The current thread's reservation token (or None).

        Backed by ``threading.local``; reads/writes stay per-thread so a
        parallel subagent's reservation can never clobber this one. The plain
        attribute spelling is preserved for the few callers that reset it."""
        return getattr(self._reservation_local, "token", None)

    @_active_reservation.setter
    def _active_reservation(self, value) -> None:
        self._reservation_local.token = value

    @property
    def _active_quote(self):
        """The current thread's immutable :class:`billing.Quote` (or None)."""
        return getattr(self._reservation_local, "quote", None)

    @_active_quote.setter
    def _active_quote(self, value) -> None:
        self._reservation_local.quote = value

    @property
    def _active_ledger_reservation(self) -> str | None:
        """The current thread's durable :class:`billing.BillingLedger` reservation id."""
        return getattr(self._reservation_local, "ledger_res_id", None)

    @_active_ledger_reservation.setter
    def _active_ledger_reservation(self, value: str | None) -> None:
        self._reservation_local.ledger_res_id = value

    @property
    def _active_cutover_permit(self):
        return getattr(self._reservation_local, "cutover_permit", None)

    @_active_cutover_permit.setter
    def _active_cutover_permit(self, value) -> None:
        self._reservation_local.cutover_permit = value

    @property
    def context_tokens(self) -> int:
        """The configured prompt window this client's model runs with."""
        base = int(getattr(self.cfg, "context_tokens", 0) or 0)
        if bool(getattr(self.cfg, "inference_headroom_v2", False)) and _is_local_server(self.cfg):
            return int(self._effective_headroom_context(base)["context_window"])
        return base

    @property
    def context_utilization_pct(self) -> float:
        """The last call's prompt tokens as a percentage of the window."""
        ctx = self.context_tokens
        if not ctx:
            return 0.0
        return round(self.last_prompt_tokens / ctx * 100, 1)

    @property
    def avg_tok_per_s(self) -> float:
        """Session-wide generation speed: completion tokens per generation
        second. Role/specialist clients share the worker's ledger, so this
        is the whole session's average, not one model's."""
        with self._stats_lock:
            ct = self.stats.get("completion_tokens", 0)
            seconds = self.stats.get("seconds", 0.0)
        return ct / seconds if seconds > 0 else 0.0

    def _cost_role(self) -> str:
        """Map a call site to the routing role vocabulary (WP-8006)."""
        site = str(self.site or "").strip().lower()
        if site in ("subagent", "scout", "summarizer", "eval", "audit"):
            return site
        return "worker"

    def _explicit_profile_locked(self) -> bool:
        """True when this dispatch targets a caller-selected task profile.

        An explicit ``task(role=..., profile=...)`` must run on that profile's
        configured model verbatim; the provider's cheap helper may never
        silently substitute it. The per-thread lock lets a shared parent
        client carry the lock for a same-as-parent explicit-profile child
        without mutating the parent's config.
        """
        local = getattr(self, "_request_local", None)
        if local is not None and str(
                getattr(local, "explicit_profile_lock", "") or "").strip():
            return True
        cfg = getattr(self, "cfg", None)
        return bool(str(getattr(cfg, "_explicit_task_profile", "") or "").strip())

    @staticmethod
    def _policy_signature(cfg) -> tuple:
        """Fingerprint of ALL policy-affecting fields of the config."""
        from .. import model_policy as _mp
        return _mp.policy_signature(cfg)

    @staticmethod
    def _cfg_binding_key(cfg, key) -> tuple:
        """Key identifying the client's bound endpoint, model, credentials and
        local/hosted posture so cross-endpoint switches always trigger rebind."""
        return (
            str(getattr(cfg, "base_url", "") or "").rstrip("/"),
            str(getattr(cfg, "model", "") or ""),
            str(getattr(cfg, "active_profile", "") or ""),
            str(getattr(cfg, "provider", "") or ""),
            str(key or ""),
            bool(getattr(cfg, "_hosted_server", False)),
            str(getattr(cfg, "active_tier", "") or ""),
        )

    @staticmethod
    def _cfg_for_policy_resolution(base_cfg, policy_res):
        """Build the target config for an allowed ConfigPolicyResolution."""
        if policy_res is None or not policy_res.configured:
            return base_cfg
        from .. import model_policy as _mp
        decision = policy_res.decision
        if decision is None or not decision.allowed:
            reasons = ", ".join(decision.reasons) if decision else "denied"
            raise _mp.ModelPolicyError(
                "model policy denied dispatch: " + reasons)
        cfg = base_cfg
        sel_prof = str(policy_res.selected_profile or "")
        cur_prof = str(getattr(cfg, "active_profile", "") or "")
        profiles = getattr(cfg, "profiles", None) or {}
        route = policy_res.route
        route_differs = bool(
            route is not None and (
                route.model != str(getattr(cfg, "model", "") or "")
                or str(route.endpoint).rstrip("/")
                != str(getattr(cfg, "base_url", "") or "").rstrip("/")
            ))
        if sel_prof and sel_prof in profiles and (
                sel_prof != cur_prof or route_differs):
            from .. import roles as _roles
            derived = _roles.derive_config(cfg, sel_prof, _policy_res=policy_res)
            if derived is None:
                raise _mp.ModelPolicyError(f"unknown target profile {sel_prof!r}")
            cfg = derived
        if route is not None and (
                route.model != str(getattr(cfg, "model", "") or "")
                or str(route.endpoint).rstrip("/")
                != str(getattr(cfg, "base_url", "") or "").rstrip("/")):
            cfg = _mp.apply_route_to_cfg(
                cfg, route, selected_profile=sel_prof)
            from .. import roles as _roles
            _roles._refresh_hosted_flags(cfg)
        return cfg

    def _rebind_cfg(self, cfg) -> None:
        """Bind endpoint URL, headers (including Anthropic auth), wire model,
        provider/context manager, and local_moe/concurrency state to ``cfg``."""
        key = _api_key(cfg)
        self.cfg = cfg
        self._bound_cfg = cfg
        self._prov = self._caps = None
        self.cli_effort = str(getattr(cfg, "_cli_effort", "") or "")
        clean_model, inline_effort = parse_model_effort(
            str(getattr(cfg, "model", "") or ""))
        if not inline_effort:
            from .. import thinking as _thinking_mod
            clean_model, inline_thinking = _thinking_mod.parse_inline_thinking(
                str(getattr(cfg, "model", "") or ""))
            inline_effort = inline_thinking
        self._wire_model = clean_model
        self.inline_effort = inline_effort
        from .. import context_manager as context_manager_mod
        self.context_manager = context_manager_mod.ContextManager(
            cfg, provider_kind=str(getattr(cfg, "provider", "") or ""))
        # Tiered local-MoE execution (Strata/Avalon): floor the output budget
        # so a reasoning block is not cut mid-thought, pin a single stream,
        # and keep the long timeout that covers weight loading and a 30k
        # prefill. apply_local_moe_defaults is idempotent per model/server.
        try:
            from .. import config as config_mod
            self.local_moe = bool(config_mod.apply_local_moe_defaults(cfg))
        except Exception:
            self.local_moe = False
        if self.local_moe:
            try:
                cfg.max_concurrency = 1
            except Exception:
                pass
        self.max_concurrency = int(getattr(cfg, "max_concurrency", 0) or 0)
        base_url = str(getattr(cfg, "base_url", "") or "")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self._bound_api_key = key
        self._bound_key = self._cfg_binding_key(cfg, key)
        self.headers = {"Content-Type": "application/json"}
        # Local servers need no credential. Sending `Bearer ` with an empty
        # key is rejected by some proxies, so omit the header entirely.
        if key:
            self.headers["Authorization"] = f"Bearer {key}"
        # Anthropic authenticates its OpenAI-compatible surface (and its
        # native /v1/messages API) with `x-api-key` + a version stamp. Send
        # both spellings when the server is Anthropic's so either accepted
        # auth path works; every other provider ignores these headers.
        if key and "anthropic.com" in (urlparse(base_url).hostname or ""):
            self.headers["x-api-key"] = key
            self.headers["anthropic-version"] = "2023-06-01"
        role_info = getattr(self, "active_model_role", None)
        if isinstance(role_info, dict) and getattr(self._request_local, "binding", None) is None:
            role_info["profile"] = str(getattr(cfg, "active_profile", "") or "")
            role_info["model"] = str(getattr(cfg, "model", "") or "")

    def _invalidate_binding(self) -> None:
        """Scrub every endpoint/credential field derived from the old cfg.

        Called when ``self.cfg`` is replaced externally: no stale URL, header
        (API key), wire model, provider capability or bound-key fingerprint may
        survive, so the next ``_enforce_model_policy()`` always rebinds.
        """
        fields = (
            ("_bound_cfg", None),
            ("_bound_key", None),
            ("_bound_api_key", ""),
            ("url", ""),
            ("headers", {}),
            ("_wire_model", ""),
            ("_prov", None),
            ("_caps", None),
            ("last_policy_resolution", None),
        )
        for name, value in fields:
            try:
                setattr(self, name, value)
            except Exception:
                pass
        # Inside a request scope descriptors write to the per-request binding
        # snapshot; scrub the session-level vars(self) copy as well so the old
        # endpoint/credential can never be resurrected when the scope ends.
        session = vars(self)
        local = getattr(self, "_request_local", None)
        binding = getattr(local, "binding", None) if local is not None else None
        if binding is not None and binding is not session:
            for name, value in fields:
                session[name] = dict(value) if isinstance(value, dict) else value

    def adopt_config(self, cfg) -> None:
        """Safely replace this client's config under the binding lock.

        External callers (GUI session attach, config reloads) should use this
        instead of ``client.cfg = cfg``. Any old endpoint/credential binding is
        invalidated (or rebound) so a policy-bound client is never left with a
        stale URL/API key/wire model, and the next dispatch still re-resolves
        the model policy before sending.
        """
        with self._binding_lock:
            self.cfg = cfg
            self._sync_external_cfg_replacement()
            if (getattr(self, "_bound_cfg", None) is not cfg
                    or getattr(self, "_bound_key", None) is None):
                # Bind the adopted config immediately to keep URL/headers
                # coherent for observers; _enforce_model_policy() still runs
                # before every attempt and rebinds if policy routes elsewhere.
                self._rebind_cfg(cfg)

    def _sync_external_cfg_replacement(self) -> None:
        """If external code replaced ``self.cfg = new_cfg``, adopt it as the
        policy source and invalidate the stale binding.

        Adopting the new policy source without scrubbing ``_bound_key``/URL/
        headers was the second half of the S1 bug: a stale bound key could
        make ``_enforce_model_policy()`` skip ``_rebind_cfg()`` and dispatch
        the old endpoint/key with the new config. Clearing the binding forces
        a clean rebind before the next request.
        """
        if self.cfg is not getattr(self, "_bound_cfg", None):
            if self.cfg is not getattr(self, "_policy_source_cfg", None):
                self._policy_source_cfg = self.cfg
                parent_cfg = getattr(self.cfg, "_policy_parent_cfg", None)
                self._policy_parent_cfg = (
                    parent_cfg
                    if (parent_cfg is not None and parent_cfg is not self.cfg)
                    else None)
                self._policy_profile_ref = str(
                    getattr(self.cfg, "_policy_profile_ref", "")
                    or getattr(self.cfg, "active_profile", "") or "")
                self._policy_rev = int(
                    getattr(self._policy_source_cfg, "_policy_revision", 0) or 0)
                self._policy_sig = self._policy_signature(self._policy_source_cfg)
                self._policy_parent_rev = (
                    int(getattr(self._policy_parent_cfg, "_policy_revision", 0) or 0)
                    if self._policy_parent_cfg is not None else 0)
                self._policy_parent_sig = (
                    self._policy_signature(self._policy_parent_cfg)
                    if self._policy_parent_cfg is not None else None)
            # Inside a request scope the descriptors wrote to the per-request
            # binding snapshot; keep the session-level policy source metadata
            # in sync too so it never points at the pre-replacement cfg.
            session = vars(self)
            local = getattr(self, "_request_local", None)
            binding = (getattr(local, "binding", None)
                       if local is not None else None)
            if binding is not None and binding is not session:
                for key in ("_policy_source_cfg", "_policy_parent_cfg",
                            "_policy_profile_ref", "_policy_rev",
                            "_policy_sig", "_policy_parent_rev",
                            "_policy_parent_sig"):
                    if key in binding:
                        session[key] = binding[key]
            self._invalidate_binding()

    def _policy_base_cfg(self):
        """Return ``(base_cfg, profile_ref)`` for request-time policy resolution."""
        parent = getattr(self, "_policy_parent_cfg", None)
        if parent is not None:
            return parent, str(getattr(self, "_policy_profile_ref", "") or "")
        src = getattr(self, "_policy_source_cfg", None)
        if src is not None:
            return src, str(getattr(src, "active_profile", "") or "")
        return self.cfg, str(getattr(self.cfg, "active_profile", "") or "")

    def invalidate_policy_binding(self) -> None:
        """Fail closed after a policy refresh denial.

        Scrub the bound endpoint/model/credentials without advancing the
        applied policy revision/signature, so (a) no stale hosted binding or
        key survives for a non-chat path to reuse, and (b) the next request
        still retries policy resolution (and blocks again while denied).
        """
        with self._binding_lock:
            stale = copy.copy(self.cfg)
            for key in ("api_key", "api_key_env", "api_key_keyring",
                        "api_key_ref", "credential_id"):
                try:
                    setattr(stale, key, "")
                except Exception:
                    pass
            try:
                stale.base_url = ""
                stale.model = ""
                stale.provider = ""
            except Exception:
                pass
            self._rebind_cfg(stale)
            self.last_policy_resolution = None

    def refresh_policy(self, *, expected_input_tokens: int | None = None,
                       expected_output_tokens: int | None = None,
                       spent_usd: float | None = None) -> bool:
        """Re-apply the model policy after the SOURCE (or parent) config changed
        in place.

        WP-9618 Repair 1 & 2: the GUI (or callers) may mutate policy, consent,
        constraints, or custom rules on the open session config; a client built
        before the update must not keep dispatching to the old endpoint/model
        or credentials. When revision or signature changed, re-resolve and
        rebind endpoint/headers/wire model/provider/context/local_moe state
        (a denial raises and leaves the client stale so later attempts block).
        """
        # An explicit GUI refresh publishes a new session default. Never
        # snapshot it halfway through updating url, provider and credentials.
        if getattr(self._request_local, "binding", None) is None:
            with self._binding_lock:
                return self._refresh_binding(
                    expected_input_tokens=expected_input_tokens,
                    expected_output_tokens=expected_output_tokens,
                    spent_usd=spent_usd)
        return self._refresh_binding(
            expected_input_tokens=expected_input_tokens,
            expected_output_tokens=expected_output_tokens,
            spent_usd=spent_usd)

    def _refresh_binding(self, *, expected_input_tokens: int | None = None,
                         expected_output_tokens: int | None = None,
                         spent_usd: float | None = None) -> bool:
        self._sync_external_cfg_replacement()
        src = getattr(self, "_policy_source_cfg", None)
        parent = getattr(self, "_policy_parent_cfg", None)
        if src is None and parent is None:
            return False
        parent_changed = False
        parent_rev = 0
        parent_sig = None
        if parent is not None:
            parent_rev = int(getattr(parent, "_policy_revision", 0) or 0)
            parent_sig = self._policy_signature(parent)
            if (parent_rev != int(getattr(self, "_policy_parent_rev", 0) or 0)
                    or parent_sig != getattr(self, "_policy_parent_sig", None)):
                parent_changed = True
        src_changed = False
        rev = 0
        sig = None
        if src is not None:
            rev = int(getattr(src, "_policy_revision", 0) or 0)
            sig = self._policy_signature(src)
            if (rev != int(getattr(self, "_policy_rev", 0) or 0)
                    or sig != getattr(self, "_policy_sig", None)):
                src_changed = True
        binding_invalid = (
            getattr(self, "_bound_cfg", None) is not self.cfg
            or getattr(self, "_bound_key", None) is None)
        if not parent_changed and not src_changed and not binding_invalid:
            return False
        from .. import model_policy as _mp
        if parent_changed:
            base = parent
            prof_ref = str(getattr(self, "_policy_profile_ref", "") or "")
        elif src_changed:
            base = src
            prof_ref = str(getattr(src, "active_profile", "") or "")
        elif binding_invalid:
            # External cfg replacement invalidated the binding; resolve
            # against the adopted source cfg so the route rebinds cleanly.
            base = src if src is not None else self.cfg
            prof_ref = str(getattr(base, "active_profile", "") or "")
        else:
            base = src
            prof_ref = str(getattr(src, "active_profile", "") or "") \
                if src is not None else ""
        resolve_kwargs = {}
        if expected_input_tokens is not None:
            resolve_kwargs["expected_input_tokens"] = expected_input_tokens
        if expected_output_tokens is not None:
            resolve_kwargs["expected_output_tokens"] = expected_output_tokens
        if spent_usd is not None:
            resolve_kwargs["spent_usd"] = float(spent_usd)
        policy_res = _mp.resolve_cfg_route(
            base, profile_ref=prof_ref, **resolve_kwargs)
        if policy_res.configured:
            cfg = self._cfg_for_policy_resolution(base, policy_res)
        elif parent_changed and prof_ref:
            from .. import roles as _roles
            cfg = _roles.derive_config(base, prof_ref)
            if cfg is None:
                raise _mp.ModelPolicyError(f"unknown role profile {prof_ref!r}")
        else:
            cfg = base
        self._rebind_cfg(cfg)
        # Mark the refresh applied ONLY after success; a denial raised above
        # leaves the client stale so every later attempt retries (and blocks).
        if src is not None:
            self._policy_rev = rev
            self._policy_sig = sig
        if parent is not None:
            self._policy_parent_rev = parent_rev
            self._policy_parent_sig = parent_sig
        return True

    def _enforce_model_policy(
        self,
        *,
        expected_input_tokens: int | None = None,
        expected_output_tokens: int | None = None,
    ):
        """Resolve and bind the configured policy before EVERY attempt
        (including retries and request-time custom rule switches).

        Returns the resolution or None when no policy is configured; raises
        ModelPolicyError when consent/constraints deny the hop. When the
        resolved route targets a different endpoint/profile/model, rebinds
        URL, headers/credentials, wire model, provider/context and local/hosted
        flags BEFORE dispatch so a target model is never sent to the old
        endpoint with the old API key.
        """
        from .. import model_policy as mp
        spent = float(self.stats.get("cost", 0.0) or 0.0)
        # WP-9618 Repair 1 & 2: pick up in-place policy updates (GUI settings
        # or source/parent mutations) BEFORE the attempt so a stale client
        # never dispatches an old endpoint/model; a denial raises and blocks.
        # Pass the request's own token estimates so token/cap-dependent custom
        # rules resolve with real evidence (not the token-less default).
        self.refresh_policy(
            expected_input_tokens=expected_input_tokens,
            expected_output_tokens=expected_output_tokens,
            spent_usd=spent)
        base_cfg, prof_ref = self._policy_base_cfg()
        # WP-9621 authoritative cutover policy owns destination selection while
        # active; fixed-model pins still fail closed and never get overridden.
        if self._cutover_is_active():
            if mp.cfg_policy_mode(base_cfg) == "fixed_model":
                raise mp.ModelPolicyError(
                    "fixed model remains pinned; cutover chain cannot override")
            self.last_policy_resolution = None
            return None
        if not mp.cfg_policy_mode(base_cfg):
            if self._cfg_binding_key(self.cfg, _api_key(self.cfg)) != self._bound_key:
                self._rebind_cfg(self.cfg)
            return None
        res = mp.resolve_cfg_route(
            base_cfg, role=self._cost_role(),
            profile_ref=prof_ref,
            expected_input_tokens=expected_input_tokens,
            expected_output_tokens=expected_output_tokens,
            spent_usd=spent)
        if res.decision is None or not res.decision.allowed:
            reasons = ", ".join(res.decision.reasons) if res.decision else "denied"
            raise mp.ModelPolicyError(
                f"model policy denied dispatch: {reasons}")
        target_cfg = self._cfg_for_policy_resolution(base_cfg, res)
        if self._cfg_binding_key(target_cfg, _api_key(target_cfg)) != self._bound_key:
            self._rebind_cfg(target_cfg)
        self.last_policy_resolution = res
        return res

    def _bind_request(self, prompt_tokens, max_tokens):
        """Freeze the selected transport config before constructing a payload."""
        from .. import model_policy as mp
        self._sync_external_cfg_replacement()
        base, profile = self._policy_base_cfg()
        signature = self._policy_signature(base)
        res = self._enforce_model_policy(
            expected_input_tokens=prompt_tokens, expected_output_tokens=max_tokens)
        if signature != self._policy_signature(base):
            raise mp.ModelPolicyError("model policy changed during request binding")
        self.cfg = self._bound_cfg = copy.copy(self.cfg)
        self.headers = dict(self.headers)
        self._request_local.binding["dispatch"] = (
            base, profile, signature, self._bound_key, prompt_tokens, max_tokens, res)
        # WP-9306: bind the immutable wp9306.decision.v1 record (when the
        # economy ranking path ran) alongside the dispatch binding. Every
        # new attempt/retry rebinds through _enforce_model_policy, so the
        # decision is recomputed per attempt; an already rendered replay is
        # never retargeted (see _validate_dispatch).
        self._request_local.binding["economy_decision"] = (
            getattr(res, "economy_decision", None) if res is not None else None)
        return res

    def _validate_dispatch(self, payload):
        """Reauthorize the original payload; never retarget a replay."""
        from .. import model_policy as mp
        binding = getattr(self._request_local, "binding", None)
        if not binding or "dispatch" not in binding:
            if mp.cfg_policy_mode(self._policy_base_cfg()[0]):
                raise mp.ModelPolicyError("missing request policy binding")
            return
        base, profile, signature, key, prompt, output, previous = binding["dispatch"]
        if signature != self._policy_signature(base):
            raise mp.ModelPolicyError("model policy changed before dispatch")
        target = self.cfg
        if previous is not None:
            # Some adapters raise the wire limit to fit a thinking budget.
            wire_output = (payload.get("max_output_tokens")
                           or payload.get("max_completion_tokens")
                           or payload.get("max_tokens")
                           or (payload.get("generationConfig") or {}).get("maxOutputTokens"))
            if wire_output:
                output = int(wire_output)
            current = mp.resolve_cfg_route(
                base, role=self._cost_role(), profile_ref=profile,
                expected_input_tokens=prompt, expected_output_tokens=output,
                spent_usd=float(self.stats.get("cost", 0.0) or 0.0))
            target = self._cfg_for_policy_resolution(base, current)
            if current.route != previous.route:
                raise mp.ModelPolicyError("model policy route changed before dispatch")
            # WP-9306: a bound economy decision must still select the same
            # route at dispatch; any drift fails closed and a rendered
            # replay is never retargeted.
            economy_prev = binding.get("economy_decision")
            if economy_prev is not None:
                economy_now = getattr(current, "economy_decision", None)
                prev_id = str(getattr(economy_prev, "selected_route_id", "")
                              or "")
                now_id = (str(getattr(economy_now, "selected_route_id", "")
                              or "") if economy_now is not None else "")
                if prev_id != now_id:
                    raise mp.ModelPolicyError(
                        "economy decision changed before dispatch")
        if key != self._cfg_binding_key(target, _api_key(target)) or key != self._bound_key:
            raise mp.ModelPolicyError("request credentials or endpoint changed before dispatch")

    def _routed_wire_model(self, cost_decision) -> str:
        """The model to send for THIS request without changing session identity.

        ``self._wire_model`` stays the session's cleaned model; only a routed
        cheap helper / Kimi suffix-stripped variant is substituted here.
        """
        selected = str(getattr(cost_decision, "selected_model", "") or "")
        configured = str(getattr(self.cfg, "model", "") or "")
        if not selected or selected == configured:
            return self._wire_model
        return selected

    def _routed_effort(self, cost_decision) -> str:
        """The effective reasoning effort, honouring a routed step-down."""
        effort = resolve_effective_effort(
            self.cfg, inline_effort=self.inline_effort,
            cli_effort=self.cli_effort)
        configured = str(getattr(self.cfg, "reasoning_effort", "default")
                         or "default").strip().lower()
        # Only a real ladder setting can be stepped down. "default" means
        # "send no effort field", and must never be turned into "high".
        if effort != "off" and configured in _EFFORT_WIRE_VALUES \
                and cost_decision is not None \
                and cost_decision.selected_effort in _EFFORT_WIRE_VALUES \
                and cost_decision.selected_effort != configured:
            effort = cost_decision.selected_effort
        return effort

    def _openai_service_tier(self, cost_decision) -> str:
        """Only ``flex`` is valid on a synchronous OpenAI request.

        ``batch`` belongs to a separate async endpoint, so emitting it here
        would 400; it may still be the routing decision for providers that
        support it.
        """
        if cost_decision is None or cost_decision.service_tier != "flex":
            return ""
        return "flex" if str(self._provider().id or "") == "openai" else ""

    @property
    def site(self) -> str:
        try:
            val = getattr(self._site_local, "value", None)
            if val is not None:
                return str(val)
        except Exception:
            pass
        return str(getattr(self, "_site_default", "") or "")

    @site.setter
    def site(self, value) -> None:
        try:
            self._site_local.value = str(value or "")
        except Exception:
            self._site_default = str(value or "")

    def _role_max_tokens(self, max_tokens: int) -> int:
        """Clamp one reply budget to ``cfg.role_max_tokens`` (site or role)."""
        caps = getattr(self.cfg, "role_max_tokens", None)
        if not isinstance(caps, dict) or not caps:
            return int(max_tokens)
        cap = None
        for key in (str(self.site or "").strip().lower(), self._cost_role()):
            if key and key in caps:
                try:
                    cap = int(caps[key])
                except (TypeError, ValueError):
                    cap = None
                break
        if cap is None or cap <= 0:
            return int(max_tokens)
        return min(int(max_tokens), cap)

    def cache_ttl_status(self, now_utc=None):
        """Live warm/cold prompt-cache status from in-memory timestamps."""
        return cache_status_for(self.cfg, self.last_cache_hit_at,
                                now_utc=now_utc)

    def subagent_cost_usd(self) -> float:
        """Dollar spend attributed to subagent/scout call sites this session."""
        with self._stats_lock:
            rows = dict(self.stats.get("by_site") or {})
        total = 0.0
        for site, row in rows.items():
            if str(site) in ("subagent", "scout") and isinstance(row, dict):
                try:
                    total += float(row.get("cost", 0.0) or 0.0)
                except (TypeError, ValueError):
                    pass
        return total

    def scoped_rescue_session(self, *, root=None, transport=None,
                              offline: bool = False, state_path=None,
                              clock=None):
        """WP-9613/9618/9625/9611: build the application scoped rescue session.

        The session is bound to this client's policy source config (WP-9618),
        the SendGate outbound policy/audit + durable consent store (WP-9625),
        and the active/durable billing ledger (WP-9611).
        """
        from .. import hybrid_routing
        cfg = getattr(self, "_policy_source_cfg", None) or self.cfg
        return hybrid_routing.rescue_session_from_cfg(
            cfg, root if root is not None else self._outbound_root(),
            transport=transport, offline=offline, state_path=state_path,
            billing_ledger=self._billing_ledger(), clock=clock)

    def rescue_action(self, action: str, params=None, *, root=None,
                      transport=None, clock=None) -> dict:
        """Run one scoped-rescue action through the real client path."""
        from .. import hybrid_routing
        cfg = getattr(self, "_policy_source_cfg", None) or self.cfg
        hybrid_routing.check_cfg_rescue_consent(cfg)
        return hybrid_routing.rescue_workflow_action(
            cfg, root if root is not None else self._outbound_root(),
            action, params, transport=transport, clock=clock,
            billing_ledger=self._billing_ledger())

    def telemetry(self) -> dict:
        """One snapshot for the GUI footer / CLI ribbon / `/status`: the
        last call, the session totals, the context window and who is
        answering. Cheap enough to poll."""
        with self._stats_lock:
            stats = dict(self.stats)
        cached = stats.get("cached_tokens", 0)
        pt_total = stats.get("prompt_tokens", 0)
        ttl = self.cache_ttl_status()
        return {
            "last_prompt_tokens": self.last_prompt_tokens,
            "last_completion_tokens": self.last_completion_tokens,
            "last_total_tokens": self.last_total_tokens,
            "last_reasoning_tokens": self.last_reasoning_tokens,
            "last_elapsed_s": round(self.last_elapsed_s, 3),
            "last_tok_per_s": round(self.last_tok_per_s, 1),
            "ttft_s": round(float(getattr(self, "last_ttft_s", 0.0) or 0.0), 3),
            "prefill_tok_per_sec": round(
                float(getattr(self, "last_prefill_tok_per_s", 0.0) or 0.0), 1),
            "decode_tok_per_sec": round(
                float(getattr(self, "last_decode_tok_per_s", 0.0) or 0.0), 1),
            "avg_tok_per_s": round(self.avg_tok_per_s, 1),
            "context_tokens": self.context_tokens,
            "context_utilization_pct": self.context_utilization_pct,
            "context_fill_pct": self.context_utilization_pct,
            "session_prompt_tokens": pt_total,
            "session_completion_tokens": stats.get("completion_tokens", 0),
            "session_total_tokens": stats.get("total_tokens", 0),
            "session_reasoning_tokens": stats.get("reasoning_tokens", 0),
            "session_cached_tokens": stats.get("cached_tokens", 0),
            "session_cache_write_tokens": stats.get("cache_write_tokens", 0),
            "session_fresh_input_tokens": stats.get("fresh_input_tokens", 0),
            "session_calls": int(stats.get("calls") or 0),
            "session_seconds": round(stats.get("seconds", 0.0), 1),
            "cache_hit_pct": round(cached / pt_total * 100, 1)
            if pt_total else 0.0,
            "session_cost_usd": round(float(stats.get("cost", 0.0) or 0.0), 6),
            "subagent_cost_usd": round(self.subagent_cost_usd(), 6),
            "last_cache_hit_at": float(self.last_cache_hit_at or 0.0),
            "cache_ttl": {
                "state": ttl.state,
                "remaining_s": ttl.remaining_s,
                "ttl_s": ttl.ttl_s,
                "provider_id": ttl.provider_id,
                "last_hit_at": ttl.last_hit_at,
            },
            "provider": self.provider_label(),
            "active_model_role": dict(self.active_model_role),
            "thinking_level": self.last_thinking_level,
            "thinking_wire_mechanism": self.last_thinking_mechanism,
            "thinking_ui_hint": self.last_thinking_ui_hint,
        }

    def provider_label(self) -> str:
        """Friendly name of this client's endpoint (heartbeat / telemetry)."""
        from ..providers import provider_label
        return provider_label(self.cfg.base_url,
                              str(getattr(self.cfg, "provider", "") or ""))

    def _native_for(self, schema: dict | None, stream: bool) -> bool:
        """Whether this request should use the model's native tool-call channel
        instead of a JSON grammar: only for step schemas (an `action` field),
        never for streamed answers, and not after the server rejected tools."""
        if schema is None or stream or self._native_ok is False:
            return False
        if "action" not in (schema.get("properties") or {}):
            return False
        if self.native_override is not None:
            return self.native_override
        return getattr(self.cfg, "tool_mode", "grammar") == "native"

    def estimate_tokens(self, text: str) -> int:
        """Token estimate for fit math: the server's calibrated chars-per-token
        when warmup got one, else the module heuristic (~3.6)."""
        cpt = getattr(self, "chars_per_token", None)
        if cpt:
            return int(len(text) / cpt) + 1
        return estimate_tokens(text)

    def timing_record(self) -> CallTiming:
        """Public timing record for the last completion request.

        Callers that drive one request directly (the speed probe, scripts)
        read request/first-token anchors, server timings and token counts
        here instead of reaching into the stream bookkeeping. The values
        describe the most recent attempt and are replaced by the next call.
        Timestamps are monotonic seconds (see :class:`CallTiming`).
        """
        return CallTiming(
            request_started_at=(float(self.request_started_at)
                                if self.request_started_at else None),
            first_token_at=self.first_token_at,
            last_timings=dict(self.last_timings or {}),
            prompt_tokens=int(self.last_prompt_tokens or 0),
            completion_tokens=int(self.last_completion_tokens or 0),
            elapsed_s=float(self.last_elapsed_s or 0.0),
            stream_tok_per_s=float(self.last_stream_tok_per_s or 0.0),
            chars_per_token=float(self.chars_per_token or 0.0),
        )

    @request_scope
    def complete_once(self, messages: list[dict], max_tokens: int,
                      *, schema: dict | None = None, stream: bool = False,
                      disable_thinking: bool | None = None,
                      thinking_level: str | None = None,
                      json_schema: dict | None = None,
                      cancel_event=None, on_stream=None) -> str:
        """One completion request with no retry, trim or continuation logic.

        The public counterpart of the internal single-request path, for
        tooling that needs exactly one HTTP call (the speed probe). Returns
        the reply text; timing is available from :meth:`timing_record`.
        """
        self._call_thinking_level = thinking_level
        self._call_disable_thinking = disable_thinking
        return self._chat_once(
            messages, max_tokens, schema=schema, stream=stream,
            disable_thinking=disable_thinking, thinking_level=thinking_level,
            json_schema=json_schema,
            cancel_event=cancel_event, on_stream=on_stream)

    def _dispatch_post(self, url: str, **kw):
        """Host-boundary dispatch: resolve enterprise surrogate handles fail-closed."""
        headers = kw.get("headers")
        if isinstance(headers, dict):
            try:
                from .. import surrogate_proxy
                if any(surrogate_proxy.is_surrogate_handle(v)
                       for v in headers.values()):
                    kw["headers"] = surrogate_proxy.apply_headers(url, headers)
            except PermissionError:
                raise
            except Exception:
                raise
        return super()._dispatch_post(url, **kw)

    def _http_post(self, url: str, **kw):
        """Per-request fail-closed TLS/proxy setup (no stale session cache)."""
        from .. import net as _net
        opts = _net.request_transport_options(
            self.cfg, url_or_scheme=url)
        from .routing import requests as _requests
        fn = _requests.post
        if fn is not _REAL_POST:
            if opts.get("verify") is not True:
                kw.setdefault("verify", opts["verify"])
            if opts.get("proxies"):
                kw.setdefault("proxies", dict(opts["proxies"]))
            return super()._http_post(url, **kw)
        try:
            with self._session_lock:
                sess = self._session
            target = sess
            if type(sess).__name__ == "_ThreadLocalSession":
                target = sess._get()
            _net.configure_session_transport(
                target, self.cfg, url_or_scheme=url)
        except Exception as exc:
            if type(exc).__name__ == "TransportConfigError":
                raise
        return super()._http_post(url, **kw)

    @request_scope
    def _chat_once(self, messages: list[dict], max_tokens: int,
                   schema: dict | None = None, stream: bool = False,
                   disable_thinking: bool | None = None,
                   thinking_level: str | None = None,
                   json_schema: dict | None = None, cancel_event=None,
                   on_stream=None, _count_call: bool = True,
                   trip_circuit: bool = True, tools=None,
                   tool_choice=None) -> str:
        """Route native enterprise providers; all other configs keep the
        existing OpenAI/Anthropic/Gemini/Responses dispatch untouched."""
        try:
            from .. import transport_enterprise as _te
            enterprise = _te.is_enterprise_provider(self.cfg)
        except Exception:
            enterprise = False
        if not enterprise:
            return super()._chat_once(
                messages, max_tokens, schema=schema, stream=stream,
                disable_thinking=disable_thinking,
                thinking_level=thinking_level, json_schema=json_schema,
                cancel_event=cancel_event, on_stream=on_stream,
                _count_call=_count_call, trip_circuit=trip_circuit,
                tools=tools, tool_choice=tool_choice)
        self._check_budget()
        max_tokens = self._role_max_tokens(max_tokens)
        external_cancel = (cancel_event if cancel_event is not None
                           else getattr(self, "cancel_event", None))
        self._cancel.clear()
        if self._token_set(external_cancel):
            raise RunCancelledError(
                "Cancelled before the request left; nothing was sent.")
        self.last_schema_enforcement = "prompt_only"
        try:
            from .. import prompt_inspect
            prompt_inspect.note_request(messages, schema)
        except Exception:
            pass
        from .. import model_policy as _mp
        from .routing import cost_route
        prompt_est = estimate_messages(messages, self.estimate_tokens)
        try:
            cliff_result = self.context_manager.maybe_context_cliff_compact(
                messages, prompt_est)
            if cliff_result is not None and cliff_result.compacted:
                prompt_est = estimate_messages(messages, self.estimate_tokens)
        except Exception:
            pass
        policy_res = self._bind_request(prompt_est or None, max_tokens)
        cost_decision = cost_route(
            self.cfg, role=self._cost_role(),
            background=bool(getattr(self.cfg, "_background_task", False)),
            prompt_tokens=prompt_est, expected_output_tokens=max_tokens,
            is_reasoning_turn=not bool(
                getattr(self.cfg, "disable_thinking", False)),
            cache_status=self.cache_ttl_status(),
            spent_usd=float(self.stats.get("cost", 0.0) or 0.0),
            policy_res=policy_res,
            explicit_profile=self._explicit_profile_locked())
        self.last_cost_route = cost_decision
        if cost_decision.disable_thinking is not None \
                and disable_thinking is None:
            disable_thinking = cost_decision.disable_thinking
        if cost_decision.policy_route and "|" in cost_decision.policy_route:
            routed_ep = cost_decision.policy_route.partition("|")[0].rstrip("/")
            bound_ep = str(getattr(self.cfg, "base_url", "") or "").rstrip("/")
            if routed_ep and bound_ep and routed_ep != bound_ep:
                raise _mp.ModelPolicyError(
                    f"model policy route endpoint {routed_ep!r} does not "
                    f"match bound client endpoint {bound_ep!r}")
        return self._chat_once_enterprise(
            messages, max_tokens, schema=schema, stream=stream,
            disable_thinking=disable_thinking,
            thinking_level=thinking_level, json_schema=json_schema,
            cancel_event=cancel_event, on_stream=on_stream,
            _count_call=_count_call, trip_circuit=trip_circuit,
            cost_decision=cost_decision, tools=tools,
            tool_choice=tool_choice, prompt_est=prompt_est,
            external_cancel=external_cancel)

    def _chat_once_enterprise(
        self, messages: list[dict], max_tokens: int,
        schema: dict | None = None, stream: bool = False,
        disable_thinking: bool | None = None,
        thinking_level: str | None = None,
        json_schema: dict | None = None,
        cancel_event=None, on_stream=None,
        _count_call: bool = True, trip_circuit: bool = True,
        cost_decision=None, tools=None, tool_choice=None,
        prompt_est: int = 0, external_cancel=None,
    ) -> str:
        """One native Azure OpenAI / Bedrock / Vertex AI request through the
        shared HTTP, streaming, retry and BillingLedger accounting paths."""
        from .. import transport_enterprise as te
        prov = te.canonical_provider(self.cfg)
        fmt_schema = json_schema if json_schema is not None else schema
        native = self._native_for(schema, stream)
        effective_effort = self._routed_effort(cost_decision)
        want_off = bool(
            disable_thinking if disable_thinking is not None
            else getattr(self.cfg, "disable_thinking", False))
        want_off = want_off or effective_effort == "off"
        msgs = self._attach_cached_reasoning_items(
            [dict(m) for m in messages], transport=f"enterprise:{prov}")
        msgs = self._apply_outbound_guard({"messages": msgs}).get(
            "messages", msgs)
        openai_tools = None
        openai_tool_choice = None
        if tools is not None:
            openai_tools = tools
            openai_tool_choice = tool_choice if tool_choice is not None else None
        elif fmt_schema is not None and not stream and (
                native or prov in (te.AWS_BEDROCK,)):
            openai_tools = [{"type": "function", "function": {
                "name": "step",
                "description": "Choose the next action for the task.",
                "parameters": fmt_schema}}]
            openai_tool_choice = {
                "type": "function", "function": {"name": "step"}}
        hosted, pinned_temp = _hosted_sampling(self.cfg)
        omit_temp = _omit_hosted_temp(self.cfg, hosted, pinned_temp)
        temp = (pinned_temp if pinned_temp is not None
                else self._temp_override if self._temp_override is not None
                else self.cfg.temperature)
        if omit_temp or want_off:
            temp = None
        wire_model = self._routed_wire_model(cost_decision)
        service_tier = ""
        if cost_decision is not None:
            tier = str(getattr(cost_decision, "service_tier", "") or "")
            if tier and tier != "auto":
                service_tier = tier
        auth_hint = ""
        headers: dict[str, str] = {}
        if prov == te.AZURE_OPENAI:
            dep = str(getattr(self.cfg, "azure_openai_deployment", "")
                      or wire_model)
            endpoint = te.azure_endpoint(cfg=self.cfg, deployment=dep)
            auth_mode = str(getattr(
                self.cfg, "azure_openai_auth_mode", "api-key") or "api-key")
            try:
                headers = te.enterprise_auth_headers(
                    self.cfg, provider=prov, auth_mode=auth_mode)
            except ValueError as exc:
                raise LLMError(str(exc)) from exc
            idem = self.idempotency_key()
            if idem:
                headers["Idempotency-Key"] = idem
            payload = te.azure_build_request(
                self.cfg, msgs, max_tokens, stream=stream,
                disable_thinking=want_off, tools=openai_tools,
                tool_choice=openai_tool_choice, temperature=temp,
                deployment=dep, model=wire_model,
                service_tier=service_tier or None,
                json_schema=fmt_schema if not openai_tools else None)
            auth_hint = (
                "Azure OpenAI rejected the credentials\n"
                "  - Configure api_key / api_key_env / api_key_keyring, "
                "azure_openai_auth_mode = \"aad\" with an AAD token, or the "
                "encrypted headless credential store.")
        elif prov == te.GOOGLE_VERTEX:
            try:
                te.vertex_validate_token(self.cfg)
                headers = te.enterprise_auth_headers(
                    self.cfg, provider=prov)
            except ValueError as exc:
                raise LLMError(str(exc)) from exc
            endpoint = te.vertex_endpoint(
                cfg=self.cfg, model=wire_model, stream=stream)
            payload = te.vertex_build_request(
                self.cfg, msgs, max_tokens, stream=stream,
                disable_thinking=want_off, tools=openai_tools,
                tool_choice=openai_tool_choice, temperature=temp,
                response_schema=fmt_schema if not openai_tools else None)
            auth_hint = (
                "Vertex AI rejected the OAuth credentials\n"
                "  - Refresh the access token (VERTEX_ACCESS_TOKEN / "
                "GOOGLE_OAUTH_ACCESS_TOKEN), check vertex_token_expires_at, "
                "or store the credential in the encrypted headless store.")
        else:  # AWS_BEDROCK
            endpoint = te.bedrock_endpoint(
                cfg=self.cfg, model=wire_model, stream=stream)
            payload = te.bedrock_build_request(
                self.cfg, msgs, max_tokens, stream=stream,
                tools=openai_tools, tool_choice=openai_tool_choice,
                temperature=temp, model=wire_model)
            body_bytes = json.dumps(payload).encode("utf-8")
            try:
                base_headers = te.enterprise_auth_headers(
                    self.cfg, provider=prov)
                headers = te.bedrock_build_headers(
                    cfg=self.cfg, url=endpoint, body=body_bytes,
                    headers=base_headers, require_credentials=False)
            except ValueError as exc:
                raise LLMError(str(exc)) from exc
            auth_hint = (
                "Amazon Bedrock rejected the request credentials\n"
                "  - Configure AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY or an "
                "aws_bedrock_signing_hook; SigV4 signing fails closed when "
                "credentials are invalid.")
        if stream and "Accept" not in headers:
            headers["Accept"] = ("application/vnd.amazon.eventstream"
                                 if prov == te.AWS_BEDROCK
                                 else "text/event-stream")
        self._reserve_rendered_attempt(
            payload=payload, messages=msgs, max_tokens=int(max_tokens or 0),
            endpoint=endpoint, cost_decision=cost_decision,
            effort=effective_effort)
        if _count_call:
            with self._stats_lock:
                self.stats["calls"] += 1
        t0 = self._begin_native_call(stream, prompt_est)
        self.stream_tokens_committed = False
        provider_name = te.enterprise_provider_label(prov)
        if not stream:
            self._mark_attempt_dispatched()
            try:
                r = self._native_http_post(
                    endpoint, payload, headers, stream=False,
                    auth_hint=auth_hint, trip_circuit=trip_circuit)
            except Exception as exc:
                self._handle_transport_exception(exc)
                raise
            try:
                with self._active_response_lock:
                    self._active_response = r
                if self._response_is_sse(r):
                    return self._run_native_stream_resilient(
                        r,
                        parse_stream_fn=(
                            te.bedrock_parse_converse_stream
                            if prov == te.AWS_BEDROCK else
                            te.azure_parse_sse_stream
                            if prov == te.AZURE_OPENAI else
                            te.vertex_parse_sse_stream),
                        stream_cancelled_cls=te.StreamCancelled,
                        stream_error_cls=te.StreamError,
                        on_json_fallback=lambda d: self._consume_enterprise_data(
                            d, prov=prov, native=native,
                            prompt_est=prompt_est, t0=t0),
                        native=native, prompt_est=prompt_est, t0=t0,
                        external_cancel=external_cancel, on_stream=on_stream,
                        provider_name=provider_name, stream=False,
                        on_parsed_extra=lambda parsed, text: (
                            self._record_enterprise_parsed(
                                parsed, text, prov=prov)),
                        reasoning_transport=f"enterprise:{prov}")
                data = self._parse_json_response(r, provider_name=provider_name)
            except Exception as exc:
                if (self._active_reservation is not None
                        or self._active_ledger_reservation is not None):
                    self._handle_transport_exception(exc)
                raise
            finally:
                with self._active_response_lock:
                    if self._active_response is r:
                        self._active_response = None
                _close(r)
            return self._consume_enterprise_data(
                data, prov=prov, native=native,
                prompt_est=prompt_est, t0=t0)
        self._mark_attempt_dispatched()
        try:
            r = self._native_http_post(
                endpoint, payload, headers, stream=True,
                auth_hint=auth_hint, trip_circuit=trip_circuit)
        except Exception as exc:
            self._handle_transport_exception(exc)
            raise
        try:
            parse_fn = (te.bedrock_parse_converse_stream
                        if prov == te.AWS_BEDROCK else
                        te.azure_parse_sse_stream
                        if prov == te.AZURE_OPENAI else
                        te.vertex_parse_sse_stream)
            return self._run_native_stream_resilient(
                r, parse_stream_fn=parse_fn,
                stream_cancelled_cls=te.StreamCancelled,
                stream_error_cls=te.StreamError,
                on_json_fallback=lambda d: self._consume_enterprise_data(
                    d, prov=prov, native=native,
                    prompt_est=prompt_est, t0=t0),
                native=native, prompt_est=prompt_est, t0=t0,
                external_cancel=external_cancel, on_stream=on_stream,
                provider_name=provider_name, stream=True,
                on_parsed_extra=lambda parsed, text: (
                    self._record_enterprise_parsed(parsed, text, prov=prov)),
                reasoning_transport=f"enterprise:{prov}")
        except Exception as exc:
            if (self._active_reservation is not None
                    or self._active_ledger_reservation is not None):
                self._handle_transport_exception(exc)
            raise

    def _record_enterprise_parsed(self, parsed: dict, text: str,
                                  *, prov: str) -> None:
        from .. import transport_enterprise as te
        self.last_finish_reason = str(parsed.get("finish_reason") or "")
        if self.last_finish_reason == "length":
            self.stream_truncated = True
        self.last_reasoning_chars = len(parsed.get("reasoning") or "")
        self.last_tool_calls = list(parsed.get("tool_calls") or [])
        self._record_reasoning(
            text, f"enterprise:{prov}", parsed.get("reasoning_items"),
            parsed.get("reasoning") or "",
            tool_calls=parsed.get("tool_calls"))
        model = str(getattr(self.cfg, "model", "") or "")
        request_id = str(getattr(self._active_quote, "attempt_id", "") or "")
        try:
            self.last_enterprise_receipt = te.enterprise_usage_receipt(
                prov, model=model, usage=parsed.get("usage") or {},
                cfg=self.cfg, request_id=request_id)
        except Exception:
            self.last_enterprise_receipt = {}

    def _consume_enterprise_data(self, data: dict, *, prov: str,
                                 native: bool, prompt_est: int,
                                 t0: float) -> str:
        from .. import transport_enterprise as te
        parsed = te.parse_response(data, provider=prov)
        text = self._anthropic_text(parsed, native)
        if native and self._native_ok is None and text:
            self._native_ok = True
        self._record_enterprise_parsed(parsed, text, prov=prov)
        self._account(parsed.get("usage") or {}, None, time.time() - t0,
                      prompt_est, text)
        return text

    def _post(self, payload: dict, stream: bool = False, trip_circuit: bool = True):
        """Wrap transport ``_post`` to route/observe verified LH3 KV slot identity."""
        payload = self._prepare_kv_post_payload(payload)
        resp = super()._post(payload, stream=stream, trip_circuit=trip_circuit)
        self._observe_kv_post_response(resp, stream=stream)
        return resp

    def chat_turn(self, messages: list[dict], *, tools=None, max_tokens: int = 1024,
                  stream: bool | None = None, cancel_event=None,
                  thinking_level: str | None = None, on_stream=None) -> dict:
        """One native tool-calling turn for the interleaved loop (ARCH-08/16).

        Routes through the SAME transports as :meth:`chat` -- so the strict
        :class:`RunBudget` reservation/settlement, the pre-send cancellation
        check, the outbound secret guard, prompt-cache markers, live streaming
        telemetry and cost accounting all apply -- and returns a normalized
        dict instead of a bare string: ``{content, tool_calls, usage,
        finish_reason}``. ``tool_calls`` is the transport's parsed call list
        (``{id, name, arguments_json}`` plus any provider extras such as Gemini
        ``thoughtSignature``).

        ``stream`` defaults on when a stream callback / ``on_stream`` is active
        so the interleaved loop streams live tokens and reasoning (CORE-01).
        """
        if stream is None:
            stream = bool(on_stream or self.on_stream
                          or getattr(self, "on_stream_event", None)
                          or self.stream_callback is not None)
        self._call_thinking_level = thinking_level
        self._call_disable_thinking = None
        self.last_tool_calls = []
        self._slot_cache_restore(messages)
        # Stash the tool list in per-thread scratch so the OpenAI-compatible
        # transport's downgrade re-sends (cache-marker / acceleration
        # rejection) keep the tools without threading them through every
        # recursive call.
        self._turn_local.tools = tools
        self._turn_local.tool_choice = "auto"
        try:
            # _chat_once does the budget check, pre-send cancel check, cost
            # routing, strict RunBudget reservation and native transport
            # dispatch itself; _execute_with_retry owns the single retry
            # pipeline (rate-limit & transient-HTTP) shared with chat().
            text = self._execute_with_retry(
                self._chat_once, messages, max_tokens, stream=stream,
                thinking_level=thinking_level, cancel_event=cancel_event,
                on_stream=on_stream, tools=tools, tool_choice="auto")
        finally:
            self._turn_local.tools = None
            self._turn_local.tool_choice = None
        if not stream or (text or "").strip() or self.last_tool_calls:
            self._slot_cache_save(messages)
        usage = {
            "prompt_tokens": int(self.last_prompt_tokens or 0),
            "completion_tokens": int(self.last_completion_tokens or 0),
        }
        if self.last_reasoning_tokens:
            usage["completion_tokens_details"] = {
                "reasoning_tokens": int(self.last_reasoning_tokens)}
        return {
            "content": text or "",
            "tool_calls": list(self.last_tool_calls or []),
            "usage": usage,
            "finish_reason": self.last_finish_reason,
        }

    def _context_too_long(self, body: str) -> bool:
        """True when a 400 body says the prompt overflowed the context window.
        llama.cpp/LM Studio say "exceeds the available context size" /
        "n_ctx"; Ollama says "context length exceeded" or "too many tokens";
        hosted APIs say "maximum context length" or `context_length_exceeded`.
        Bare "exceeds"/"out of range" are NOT enough: an unrelated 400 (a bad
        temperature, say) would otherwise trigger a pointless trim cascade."""
        return bool(_CONTEXT_OVERFLOW_RE.search(body or ""))

    def _emit_event(self, kind: str, **fields) -> None:
        """A typed event for autopsy: codes and scalars only, never a server
        body or prompt text. Never raises."""
        try:
            from .. import billing as billing_mod
            cid, role = billing_mod.current_child_attribution(self.cfg)
            if cid:
                fields.setdefault("child_id", cid)
            if role:
                fields.setdefault("role", role)
            if cid or role in ("explore", "general", "verifier"):
                fields.setdefault("site", "subagent")
        except Exception:
            pass
        try:
            from .. import events as events_mod
            events_mod.get(self._outbound_root(), self.cfg).emit(kind, **fields)
        except Exception:
            pass

    def _emit_error_code(self, code: str) -> None:
        """A typed `llm_error` event for autopsy: the code only, never the
        server's body text. Never raises."""
        self._emit_event("llm_error", code=code)

    def _record_cost_pause(self) -> None:
        """Write a durable ``cost_pause`` before the --max-cost breaker stops.

        The journal metadata carries the live dollar telemetry so a resumed run
        knows exactly what was spent, not just that it stopped.
        """
        journal = getattr(self.cfg, "_task_journal", None)
        if journal is None:
            return
        try:
            with self._stats_lock:
                spent = float(self.stats.get("cost", 0.0) or 0.0)
            journal.record_pause(
                "max_cost",
                spent_usd=spent,
                max_cost_usd=float(getattr(self.cfg, "max_cost", 0) or 0),
                subagent_cost_usd=self.subagent_cost_usd())
        except Exception:
            pass

    def _budget_refusal(self, message: str, reason_code: str) -> BudgetExceeded:
        """The BudgetExceeded for a refused call, after its typed event: a
        `timeout` when the run's deadline refused it, else a `budget_stop`."""
        if "deadline" in message.lower():
            self._emit_event("timeout", reason_code="run_deadline")
            return BudgetExhausted(
                "budget_exhausted: " + message)
        self._emit_event("budget_stop", reason_code=reason_code)
        if reason_code == "max_cost":
            self._record_cost_pause()
        return BudgetExceeded(message)

    def _timeout_error(self, req_timeout: float) -> LLMError:
        """The LLMError for a request that ran out of time, after its typed
        event. A request clamped by the run's deadline (--max-minutes) names
        the timeout it actually had, not the configured `timeout`."""
        clamped = float(req_timeout) < float(self.cfg.timeout)
        self._emit_event("timeout", timeout_s=round(float(req_timeout), 1),
                         reason_code="run_deadline" if clamped
                         else "request_timeout")
        if clamped:
            # The request never got a fair read timeout: only a few seconds
            # remained in the resolved wall-clock budget. Reporting this as a
            # server timeout blamed the model and hid the real cause.
            return BudgetExhausted(
                f"budget_exhausted: the resolved run/task wall-clock budget "
                f"clamped this request to within {req_timeout:g}s "
                "(it was stopped before a fair reply timeout). This "
                "is a time-budget stop, not a server failure. `timeout` is "
                f"{self.cfg.timeout:g}s; raise --max-minutes (or "
                "max_task_seconds) to allow more.")
        err = LLMError(
            f"The server at {self.cfg.base_url} did not answer within "
            f"{self.cfg.timeout:g}s (`timeout` in your config). A slow "
            "local model may need a larger timeout; a hosted API may be "
            "overloaded.")
        err.retryable = False
        # R10-F02: a timed-out local request must fail fast instead of being
        # replayed into a stalled/crawling backend.
        err.non_replayable = True
        err.hard_quota = False
        return err

    @staticmethod
    def _shutdown_response_socket(response) -> None:
        """Shutdown the underlying socket of a live response so a blocked
        stream read returns immediately instead of waiting for its timeout."""
        import socket as _socket
        raw = getattr(response, "raw", None)
        if raw is None:
            return
        candidates = []
        for holder in (raw, getattr(raw, "_connection", None),
                       getattr(raw, "connection", None),
                       getattr(raw, "_fp", None)):
            if holder is None:
                continue
            sock = getattr(holder, "sock", None)
            if sock is not None:
                candidates.append(sock)
            inner = getattr(holder, "fp", None)
            if inner is not None:
                candidates.append(inner)
                raw_inner = getattr(inner, "raw", None)
                if raw_inner is not None:
                    candidates.append(getattr(raw_inner, "_sock", raw_inner))
        seen: set[int] = set()
        for sock in candidates:
            if sock is None or not isinstance(sock, _socket.socket):
                continue
            if id(sock) in seen:
                continue
            seen.add(id(sock))
            try:
                sock.shutdown(_socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def _abort_for_progress_watch(self) -> None:
        """Abort the in-flight socket/response for a stalled request."""
        self._abort_active_connections()
        with self._active_response_lock:
            response = self._active_response
        if response is not None:
            self._shutdown_response_socket(response)
            _close(response)

    def _start_request_watch(self, cancel_event=None):
        """Start a client-side progress watchdog for one request attempt.

        The watchdog aborts a request that makes no forward progress for
        ``cfg.progress_timeout`` seconds (or exceeds the effective request
        timeout, or is cancelled while a blocking socket read is parked).
        Bounded client-side mitigation for R10-F02: it never changes server
        model residency or unload behavior.
        """
        try:
            stall = float(getattr(self.cfg, "progress_timeout", 0.0) or 0.0)
        except (TypeError, ValueError):
            stall = 0.0
        if stall != stall or stall == float("inf") or stall < 0:
            stall = 0.0
        req_timeout = float(self._effective_timeout())
        watch = _RequestProgressWatch(
            stall_timeout=stall,
            total_timeout=req_timeout,
            cancel_check=(lambda: self._cancel_requested(cancel_event)),
            on_abort=self._abort_for_progress_watch,
        )
        self._request_local.watch = watch
        watch.start()
        return watch

    def _progress_touch(self) -> None:
        """Record forward progress (response headers or a streamed line)."""
        watch = getattr(getattr(self, "_request_local", None), "watch", None)
        if watch is not None:
            watch.touch()

    def _watch_fired(self) -> bool:
        """True when the active attempt's progress watchdog has fired."""
        watch = getattr(getattr(self, "_request_local", None), "watch", None)
        return bool(getattr(watch, "reason", "")) if watch is not None else False

    def _watch_error(self, watch):
        """Turn a fired progress watchdog into a typed, non-retryable error."""
        reason = getattr(watch, "reason", "")
        if not reason:
            return None
        if reason == "cancel":
            return RunCancelledError(
                "Stopped by user; the request was cancelled.")
        if reason == "stall":
            try:
                limit = float(getattr(self.cfg, "progress_timeout", 0.0) or 0.0)
            except (TypeError, ValueError):
                limit = 0.0
            idle = float(getattr(watch, "idle_s", 0.0) or 0.0)
            self._emit_event(
                "timeout", timeout_s=round(idle, 1), reason_code="server_stall")
            err = LLMError(
                f"The server at {self.cfg.base_url} stalled: no response or "
                f"token progress for {idle:.1f}s (progress_timeout={limit:g}s). "
                "The request was stopped instead of being retried against a "
                "stalled/crawling backend. Check server health/residency "
                "before retrying; raise progress_timeout for genuinely slow "
                "local models, or set it to 0 to disable this guard.")
            err.retryable = False
            err.non_replayable = True
            err.hard_quota = False
            return err
        total = float(getattr(watch, "total_timeout", 0.0) or 0.0)
        err = self._timeout_error(total or float(self._effective_timeout()))
        err.retryable = False
        err.non_replayable = True
        return err

    def _check_run_deadline(self) -> None:
        """Refuse a retry that would start after the run's or the task's
        wall-clock deadline (--max-minutes)."""
        task = float(getattr(self.cfg, "_task_deadline", 0.0) or 0.0)
        deadlines = [d for d in (task, self._run_deadline() or 0.0) if d]
        if deadlines and time.monotonic() >= min(deadlines):
            self._emit_event("timeout", reason_code="run_deadline")
            raise BudgetExhausted(
                "budget_exhausted: the resolved time budget "
                "(--max-minutes / max_task_seconds) expired before this "
                "model call could be retried; stopping instead of spending "
                "more minutes on re-asks.")

    def temperature(self, value: float):
        """Context manager: sample at `value` for the calls inside it (used to
        diversify best-of-N candidates)."""
        from contextlib import contextmanager

        @contextmanager
        def cm():
            prev = self._temp_override
            self._temp_override = value
            try:
                yield self
            finally:
                self._temp_override = prev
        return cm()

    def _provider(self):
        """The C0 provider entry for this client's server+model (cached)."""
        prov = getattr(self, "_prov", None)
        if prov is None:
            from ..providers import provider_for
            prov = provider_for(self.cfg.base_url, self.cfg.model)
            self._prov = prov
        return prov

    def _capabilities(self):
        """Known ``ProviderCapabilities`` for this endpoint (cached)."""
        caps = getattr(self, "_caps", None)
        if caps is None:
            from ..providers import get_capabilities
            caps = get_capabilities(
                self.cfg.base_url, self.cfg.model, cfg=self.cfg)
            self._caps = caps
        return caps

    def idempotency_key(self) -> str | None:
        """An idempotency key, or None when the provider lacks documented
        idempotency support (``ProviderCapabilities.idempotency is not True``).

        A fresh key is generated per logical request; callers that retry the
        SAME logical request must reuse the same returned key, and must never
        reuse it for a different request."""
        caps = self._capabilities()
        if caps is not None and caps.idempotency is True:
            return f"pdc-{uuid.uuid4().hex}"
        return None

    def stream_resume_supported(self) -> bool:
        """True only when the adapter documents opaque resume-cursor support
        (``ProviderCapabilities.stream_resume is True``). False otherwise, in
        which case a partial stream is exposed as interrupted and never
        auto-replayed."""
        caps = self._capabilities()
        return bool(caps is not None and caps.stream_resume is True)

    def _track_active_connection(self, conn, active: bool) -> None:
        with self._active_connections_lock:
            if active:
                self._active_connections.add(conn)
            else:
                self._active_connections.discard(conn)

    def _abort_active_connections(self) -> None:
        """Shutdown+close every live urllib3 connection from any thread.

        A blocking non-stream request can be parked inside ``urlopen`` waiting
        for response headers before any ``Response`` exists to register as
        ``_active_response``; shutting down its socket aborts that read
        promptly (Ctrl-C / Stop) instead of leaving the TCP connection ESTAB.
        """
        import socket as _socket
        with self._active_connections_lock:
            conns = list(self._active_connections)
            self._active_connections.clear()
        for conn in conns:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(_socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
            else:
                try:
                    conn.close()
                except Exception:
                    pass

    def close(self) -> None:
        """Release the transport session and any in-flight SSE response
        (WP-8102). Idempotent and safe from any thread; a per-job client calls
        this when its job ends so a long-lived GUI never leaks socket pools."""
        self._abort_active_connections()
        with self._session_lock:
            sess = self._session
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
        with self._active_response_lock:
            response = self._active_response
        if response is not None:
            _close(response)

    def cancel(self) -> None:
        """Ask the in-flight (or next) streamed call to stop at the next
        chunk. Safe from any thread; cleared when the next call starts.

        The live SSE response is closed immediately as well, so a blocking
        socket read (a server that has not sent its next token yet) returns
        at once instead of waiting for generation to finish. In-flight
        connections are also shutdown so a blocking non-stream request parked
        before response headers aborts and closes its TCP socket promptly.
        """
        self._cancel.set()
        event = getattr(self, "cancel_event", None)
        setter = getattr(event, "set", None)
        if callable(setter):
            try:
                setter()
            except Exception:
                pass
        self._abort_active_connections()
        with self._active_response_lock:
            response = self._active_response
        if response is not None:
            self._shutdown_response_socket(response)
            _close(response)

    def reset_cancel(self) -> None:
        """Clear the client's own Stop flag without touching a caller-owned
        cancellation token.

        Used when a warm server starts a fresh request after an earlier cancel;
        ``_await_shared_cooldown``'s pre-check still honours any in-flight
        ``cancel_event`` token so real cancellations remain instant."""
        self._cancel.clear()

    def set_cancel_event(self, event) -> None:
        """Install the cancellation token for this client (GUI job Stop)."""
        self.cancel_event = event

    @staticmethod
    def _token_set(source) -> bool:
        """True when a cancellation token is set, callable, or truthy."""
        if source is None:
            return False
        checker = getattr(source, "is_set", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return False
        if callable(source):
            try:
                return bool(source())
            except Exception:
                return False
        try:
            return bool(source)
        except Exception:
            return False

    def _cancel_requested(self, extra=None) -> bool:
        """Check the client's own flag, an explicit token, the run-wide
        token the GUI stores on the config, and the active SessionContext's
        cancel_event. Never raises."""
        sess_cancel = None
        try:
            from .. import session_ctx
            sess = session_ctx.current_session()
            if sess is not None:
                sess_cancel = sess.cancel_event
        except Exception:
            pass
        for source in (self._cancel, extra, getattr(self, "cancel_event", None),
                       getattr(self.cfg, "_cancel_event", None), sess_cancel):
            if self._token_set(source):
                return True
        return False

    def stream_state(self) -> dict:
        """The last/current stream's reasoning, content, tokens and speed."""
        return {
            "phase": self.stream_phase,
            "reasoning": self.last_stream_reasoning,
            "content": self.last_stream_content,
            "tokens": int(self.last_stream_tokens or 0),
            "tok_per_sec": round(float(self.last_stream_tok_per_s or 0.0), 1),
        }

    def _emit_stream_event(self, event: dict, callback=None) -> None:
        """Deliver one throttled `llm_stream` event to the stream callback and
        the project's EventLog (the GUI drawer and TUI status line listen
        there). Telemetry must never break a model call."""
        cb = callback or self.on_stream or getattr(self, "on_stream_event", None)
        if cb is not None:
            try:
                cb(event)
            except Exception:
                pass
        try:
            from .. import events as events_mod
            events_mod.get(self._outbound_root(), self.cfg).emit(
                "llm_stream", _full=True,
                **{k: v for k, v in event.items() if k != "kind"})
        except Exception:
            pass

    def _circuit_enabled(self) -> bool:
        return bool(getattr(self.cfg, "circuit_breaker", True))

    def _sleep_cancelable(self, seconds: float, cancel_event=None) -> None:
        """Sleep up to `seconds` in 0.25s slices, aborting promptly if cancelled
        and clamped to the active run deadline (never oversleep past it)."""
        if self._cancel_requested(cancel_event):
            raise RunCancelledError("Stopped by user during retry wait.")
        if seconds <= 0:
            return
        deadline = self._run_deadline()
        if deadline is not None:
            remaining = float(deadline) - time.monotonic()
            if remaining <= 0:
                return            # the next call/check will refuse
            seconds = min(float(seconds), remaining)
        if time.sleep is not _REAL_SLEEP:
            time.sleep(seconds)
            if self._cancel_requested(cancel_event):
                raise RunCancelledError("Stopped by user during retry wait.")
            return
        remaining = float(seconds)
        while remaining > 0:
            if self._cancel_requested(cancel_event):
                raise RunCancelledError("Stopped by user during retry wait.")
            chunk = min(0.25, remaining)
            time.sleep(chunk)
            remaining -= chunk
        if self._cancel_requested(cancel_event):
            raise RunCancelledError("Stopped by user during retry wait.")

    def _check_circuit(self) -> None:
        """Fail fast while the breaker is open; half-open after the cooldown."""
        if not self._circuit_enabled():
            return
        with self._circuit_lock:
            until = self._circuit_until
            if not until:
                return
            now = time.monotonic()
            if now < until:
                wait = until - now
                raise CircuitOpenError(
                    f"The model server failed repeatedly; pausing requests for "
                    f"another {wait:.0f}s (circuit breaker). Check that "
                    f"{self.cfg.base_url} is reachable and the model is loaded, "
                    "or set circuit_breaker = false to disable this guard.")
            # Cooldown elapsed: allow one probe. A failure re-opens immediately.
            self._circuit_until = 0.0

    def _record_success(self) -> None:
        with self._circuit_lock:
            self._failures = 0
            self._circuit_until = 0.0

    def _record_failure(self) -> None:
        if not self._circuit_enabled():
            return
        with self._circuit_lock:
            self._failures += 1
            limit = max(1, int(getattr(self.cfg, "circuit_failures", 4) or 4))
            if self._failures < limit:
                return
            cooldown = max(1.0, float(getattr(self.cfg, "circuit_cooldown", 60.0)
                                      or 60.0))
            self._failures = 0
            self._circuit_until = time.monotonic() + cooldown
            self.circuit_trips += 1
        print(f"[circuit breaker: {limit} consecutive model-server failures; "
              f"pausing requests for {cooldown:.0f}s]", file=sys.stderr)

    def _outbound_root(self):
        """The workspace this request belongs to, when the caller set one."""
        root = getattr(self.cfg, "_root", "") or ""
        if root:
            return root
        try:
            from .. import session_ctx
            sess = session_ctx.current_session()
            if sess is not None and sess.root is not None:
                return str(sess.root)
        except Exception:
            pass
        return None

    def _notify_redaction(self, count: int, findings, mode: str) -> None:
        """Tell the listening surface that raw secrets were replaced."""
        message = (f"Auto-redacted {count} secret(s) before sending to "
                   "external provider")
        print(f"[security] {message}", file=sys.stderr)
        root = self._outbound_root()
        try:
            from .. import events as events_mod
            events_mod.get(root, self.cfg).emit(
                "security_redacted", count=count, message=message,
                mode=mode, findings=[f.to_dict() for f in findings])
        except Exception:
            pass

    def _notify_synthetic_redaction(self, count: int, findings) -> None:
        """Explicit notice for auto-redacted synthetic test-canary fixtures."""
        message = (f"Auto-redacted {count} synthetic test-canary token(s) "
                   "before sending to external provider; real credentials "
                   "still require confirmation/blocking")
        print(f"[security] {message}", file=sys.stderr)
        root = self._outbound_root()
        try:
            from .. import events as events_mod
            events_mod.get(root, self.cfg).emit(
                "security_redacted", count=count, message=message,
                mode="synthetic_canary",
                findings=[f.to_dict() for f in findings])
        except Exception:
            pass

    def _apply_outbound_guard(self, payload: dict) -> dict:
        """Scan/redact or confirm a request bound for an external provider.

        Local endpoints (loopback, LAN, or a self-hosted provider name) are
        never inspected: the user's own box is not an exfiltration path.
        External endpoints obey `security_outbound_mode`:

        - "allow": send unchanged.
        - "redact": replace every unacknowledged secret with
          `<REDACTED_SECRET>` and emit a notification event.
        - "warn": use an explicit per-run choice (`acknowledge_secrets` or
          `redact_secrets` from the GUI/TUI); otherwise raise
          `SecretConfirmationRequired` while an interactive broker is
          installed, and auto-redact in a non-interactive run.
        """
        if not payload or not is_external_provider(self.cfg):
            return payload
        mode = security_mod.outbound_mode(self.cfg)
        if mode == "allow":
            return payload
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            return payload
        root = self._outbound_root()
        raw_findings = list(
            security_mod.scan_messages_for_secrets(messages, root))
        reasoning_findings: list = []
        for text in _reasoning_payload_texts(messages):
            reasoning_findings.extend(
                security_mod.scan_text_for_secrets(text, "<reasoning>"))
        reasoning_findings = security_mod.unacknowledged_findings(
            reasoning_findings, root)
        # Explicit per-request acknowledgements from a secret-confirmation
        # broker decision (transient on this run config, never a global flag).
        _ack_fps = {
            str(fp) for fp in (
                getattr(self.cfg, "_outbound_acknowledge_fingerprints", ())
                or ())
            if str(fp or "").strip()
        }
        if _ack_fps:
            raw_findings = [f for f in raw_findings
                            if getattr(f, "fingerprint", "") not in _ack_fps]
            reasoning_findings = [f for f in reasoning_findings
                                  if getattr(f, "fingerprint", "")
                                  not in _ack_fps]

        # WP-9903: synthetic test/redaction canary fixtures (explicit markers
        # or placeholder padding in a test fixture context) are auto-redacted
        # with a clear notice instead of aborting an Auto/Build fixture task.
        # Real provider-looking secrets without synthetic markers still take
        # the full confirmation/blocking path below.
        payload_text_parts: list[str] = []
        for _msg in messages:
            if not isinstance(_msg, dict):
                continue
            _txt = security_mod._content_text(_msg.get("content"))
            if _txt:
                payload_text_parts.append(_txt)
            for _tc in (_msg.get("tool_calls") or ()):
                _fn = _tc.get("function") if isinstance(_tc, dict) else None
                if isinstance(_fn, dict) and isinstance(
                        _fn.get("arguments"), str):
                    payload_text_parts.append(_fn["arguments"])
        all_payload_text = "\n".join(payload_text_parts)
        test_context = bool(
            security_mod._TEST_LIKE_CONTEXT_RE.search(all_payload_text)
            or security_mod._TEST_LIKE_CONTEXT_RE.search(str(root or "")))

        def _is_synthetic(finding) -> bool:
            try:
                return bool(security_mod.is_synthetic_canary_finding(
                    finding, all_payload_text,
                    test_context=test_context))
            except Exception:
                return False

        synthetic_msg = [f for f in raw_findings if _is_synthetic(f)]
        real_msg = [f for f in raw_findings if f not in synthetic_msg]
        synthetic_reason = [f for f in reasoning_findings if _is_synthetic(f)]
        real_reason = [f for f in reasoning_findings if f not in synthetic_reason]
        if synthetic_msg or synthetic_reason:
            if synthetic_msg:
                messages, syn_count, _syn_found = security_mod.redact_messages(
                    messages, root, only_findings=synthetic_msg)
            else:
                syn_count = 0
            if synthetic_reason:
                messages = _strip_reasoning_payload(messages)
                syn_count += len(synthetic_reason)
            if syn_count:
                self._notify_synthetic_redaction(
                    syn_count, list(synthetic_msg) + list(synthetic_reason))
        findings = list(real_msg) + list(real_reason)
        reasoning_findings = list(real_reason)
        if not findings:
            if synthetic_msg or synthetic_reason:
                return {**payload, "messages": messages}
            return payload
        if mode == "redact" or getattr(
                self.cfg, "_outbound_redact_secrets", False):
            messages, count, _redacted = security_mod.redact_messages(
                messages, root)
            if reasoning_findings:
                messages = _strip_reasoning_payload(messages)
                count += len(reasoning_findings)
            payload = {**payload, "messages": messages}
            if count:
                self._notify_redaction(count, findings, "redact")
            return payload
        if getattr(self.cfg, "_outbound_acknowledge_secrets", False):
            # The user chose "Acknowledge & Send As-Is" for this request.
            # Persist the fingerprints so the same key is not raised again.
            if root:
                security_mod.acknowledge_findings(root, findings)
            if synthetic_msg or synthetic_reason:
                payload = {**payload, "messages": messages}
            return payload
        if security_mod.outbound_auto_redact_active(self.cfg):
            messages, count, _redacted = security_mod.redact_messages(
                messages, root)
            if reasoning_findings:
                messages = _strip_reasoning_payload(messages)
                count += len(reasoning_findings)
            payload = {**payload, "messages": messages}
            if count:
                self._notify_redaction(count, findings, "auto_redact_session")
            return payload
        if security_mod.permission_broker_active():
            host = _host_name(self.cfg) or "external provider"
            raise SecretConfirmationRequired(findings, host)
        # Non-interactive CLI/script: redact by default rather than block.
        messages, count, _redacted = security_mod.redact_messages(
            messages, root)
        if reasoning_findings:
            messages = _strip_reasoning_payload(messages)
            count += len(reasoning_findings)
        payload = {**payload, "messages": messages}
        if count:
            self._notify_redaction(count, findings, "warn")
        return payload

    def _run_budget(self):
        """The active run's ``RunBudget``, or None when none is bound."""
        try:
            from .. import session_ctx
            return session_ctx.current_run_budget(self.cfg)
        except Exception:
            return None

    def _billing_ledger(self):
        """The active task's durable ``BillingLedger``, or None when unbound."""
        try:
            from .. import billing
            return billing.current_ledger(self.cfg)
        except Exception:
            return None

    def _run_deadline(self) -> float | None:
        """The active run's monotonic deadline, or None when uncapped."""
        budget = self._run_budget()
        if budget is None:
            return None
        return budget.deadline_monotonic

    def _credential_identity(self) -> tuple[str, str]:
        """The ``(provider, credential_id)`` key for the shared cooldown
        registry. A named credential slot (``api_key_ref``) or an
        ``api_key_env``/``api_key_keyring`` name is the identity; a bare inline
        key falls back to a short non-reversible fingerprint (never the secret
        value itself)."""
        provider = (str(getattr(self.cfg, "provider", "") or "").strip().lower()
                    or str(getattr(self._provider(), "id", "") or "").strip().lower()
                    or (urlparse(str(getattr(
                        self.cfg, "base_url", "") or "")).hostname or "")
                    or "hosted")
        ref = (str(getattr(self.cfg, "api_key_ref", "") or "").strip()
               or str(getattr(self.cfg, "api_key_env", "") or "").strip()
               or str(getattr(self.cfg, "api_key_keyring", "") or "").strip())
        if ref:
            credential_id = ref
        else:
            key = ""
            try:
                key = _api_key(self.cfg) or ""
            except Exception:
                key = ""
            credential_id = ("key:" + hashlib.sha256(
                key.encode("utf-8")).hexdigest()[:12]) if key else ""
        return provider, credential_id

    def _wait_until(self, target: float, *, cancel_event=None, emit=None) -> None:
        """Sleep until wall-clock ``target`` in 0.25s slices, cancelling
        promptly. ``emit`` (optional) runs once per slice so a long in-place
        cooldown publishes a live ``rate_limit`` countdown event. Idle cooldown
        time is NOT clamped to the run deadline: the caller pre-authorizes the
        wait against the wall-clock budget, so waiting out a rate limit never
        extends a shared active-work deadline (and never lets a concurrent
        sleeper do so either)."""
        if self._cancel_requested(cancel_event):
            raise RunCancelledError("Stopped by user during the rate-limit wait.")
        remaining = max(0.0, float(target) - time.time())
        if remaining <= 0:
            return
        if time.sleep is not _REAL_SLEEP:
            # A mocked clock (tests): one call mirrors _sleep_cancelable. A
            # real FakeClock advances on its own; a plain no-op cannot wait, so
            # we treat the wait as satisfied instead of looping forever.
            time.sleep(remaining)
            if emit is not None:
                emit()
            if self._cancel_requested(cancel_event):
                raise RunCancelledError(
                    "Stopped by user during the rate-limit wait.")
            return
        while remaining > 0:
            if self._cancel_requested(cancel_event):
                raise RunCancelledError(
                    "Stopped by user during the rate-limit wait.")
            chunk = min(0.25, remaining)
            time.sleep(chunk)
            if emit is not None:
                emit()
            remaining = max(0.0, float(target) - time.time())

    def _await_shared_cooldown(self, cancel_event=None) -> None:
        """Wait out an active shared cooldown for this client's credential slot
        (staggered), before sending. Returns immediately when the slot is free,
        so an unaffected credential proceeds without waiting (W019).

        R7V2-NEW-03: when a surface pause hook is installed (GUI/TUI/daemon),
        joining an active shared slot surfaces the countdown card/hook
        immediately instead of silently sleeping with no visible state. Stop
        still cancels via cancel_event; unrelated credential slots and active
        sibling registrations are left untouched."""
        if self._cancel_requested(cancel_event):
            raise RunCancelledError(
                "Stopped by user during the rate-limit wait.")
        provider, cred_id = self._credential_identity()
        info = _cooldowns.join_info(provider, cred_id)
        if info is None:
            return
        reset_at = float(info.get("reset_at") or 0.0)
        retry_after_s = float(info.get("retry_after_s") or 0.0)
        pause_hook = self._resolve_rate_limit_pause_hook()
        if callable(pause_hook):
            resumed = pause_hook(
                provider, cred_id, reset_at, retry_after_s, False)
            if not resumed or self._cancel_requested(cancel_event):
                raise RunCancelledError(
                    "Stopped by user during the rate-limit wait.")
            return
        deadline = self._run_deadline()
        if deadline is not None and \
                time.monotonic() + retry_after_s > float(deadline):
            raise self._rate_limit_paused(
                None, provider, cred_id, reset_at, retry_after_s, False)
        self._wait_until(float(info.get("wake") or reset_at),
                         cancel_event=cancel_event)

    def _in_place_wait_authorized(self, retry_after_s: float) -> bool:
        """True when a LONG cooldown may be waited out in-place: auto_resume is
        on AND the wait fits within the run's wall-clock deadline (monotonic).
        Without a deadline the wait is unbounded, so it is never done in-place
        (the surface parks the task instead)."""
        if not bool(getattr(self.cfg, "auto_resume_rate_limits", False)):
            return False
        deadline = self._run_deadline()
        if deadline is None:
            return False
        return time.monotonic() + float(retry_after_s) <= float(deadline)

    def _resolve_rate_limit_pause_hook(self):
        """Return the surface-provided in-place pause/resume hook, or None.

        Surfaces (daemon, GUI/TUI/CLI) may install a callable at
        ``cfg._rate_limit_pause_hook`` (or on the client) with signature
        ``(provider, credential_id, reset_at, retry_after_s, hard_quota) ->
        bool``. It parks the pending call until the surface approves the
        in-place resume (True) or cancels/refuses it (False)."""
        for owner in (self.cfg, self):
            hook = getattr(owner, "_rate_limit_pause_hook", None)
            if callable(hook):
                return hook
        return None

    def _rate_limit_paused(self, cause, provider: str, cred_id: str,
                           reset_at: float, retry_after_s: float,
                           hard_quota: bool, *, reason: str = "cooldown"
                           ) -> RateLimitPausedError:
        """A ``RateLimitPausedError`` carrying the full cooldown context the
        surface needs (provider, credential_id, hard_quota, exact reset time)
        plus an honest terminal message that never promises automatic resume
        when auto-resume is disabled or no in-place resume path exists."""
        who = str(provider or "provider")
        try:
            reset_label = (time.strftime("%H:%M:%S", time.localtime(reset_at))
                           if reset_at > 0 else "soon")
        except (OSError, OverflowError, ValueError):
            reset_label = "soon"
        auto_resume = bool(getattr(
            self.cfg, "auto_resume_rate_limits", False))
        if hard_quota:
            msg = (
                f"Rate limit hard quota exhausted for {who}; cooldown is "
                f"{retry_after_s:.0f}s (reset at {reset_label}). Auto-resume "
                "will not retry a hard quota; top up or switch credentials/"
                "providers before retrying."
            )
        elif not auto_resume:
            msg = (
                f"Rate limit cooldown is {retry_after_s:.0f}s for {who}; "
                "auto-resume is off (auto_resume_rate_limits = false), so the "
                f"task is paused until {reset_label}. Re-run after the "
                "cooldown or set auto_resume_rate_limits = true to resume "
                "automatically."
            )
        elif reason == "retry_cap":
            msg = (
                f"Rate limit cooldown is {retry_after_s:.0f}s for {who}; the "
                f"server kept rate-limiting requests "
                f"({_MAX_RATE_LIMIT_RETRIES} retries), so the task is paused "
                f"until {reset_label}. Wait for the cooldown or switch "
                "providers before retrying."
            )
        else:
            msg = (
                f"Rate limit cooldown is {retry_after_s:.0f}s for {who}; "
                "auto-resume is on but no in-place resume path is available, "
                f"so the task is paused until {reset_label}. Re-run after the "
                "cooldown or attach a pause/resume hook."
            )
        err = RateLimitPausedError(
            msg, provider=provider, retry_after_s=retry_after_s,
            reset_at=reset_at)
        err.credential_id = str(cred_id or "")
        err.hard_quota = bool(hard_quota)
        err.__cause__ = cause
        return err

    def _measured_free_vram_mb(self) -> float | None:
        """Return measured free VRAM in MB if available, else None."""
        for owner in (self, self.cfg):
            for attr in ("_headroom_free_vram_mb", "_free_vram_mb", "free_vram_mb"):
                val = getattr(owner, attr, None)
                if val is not None and not isinstance(val, bool):
                    try:
                        f = float(val)
                        if f >= 0.0:
                            return f
                    except (TypeError, ValueError):
                        pass
        if not _is_local_server(self.cfg):
            return None
        try:
            from .. import servers as servers_mod
            if servers_mod.is_remote_server_url(
                str(getattr(self.cfg, "base_url", "") or "")
            ):
                return None
            mem = servers_mod.get_hardware_memory()
            if isinstance(mem, dict):
                vram = mem.get("vram") or {}
                cards = vram.get("cards")
                if isinstance(cards, list) and cards:
                    best = max(
                        (c for c in cards if isinstance(c, dict)),
                        key=lambda c: float(c.get("total_gb") or 0.0),
                        default=None,
                    )
                    if best is not None and float(best.get("total_gb") or 0.0) > 0.0:
                        if best.get("free_gb") is not None:
                            return max(0.0, float(best["free_gb"])) * 1024.0
                        used = float(best.get("used_gb") or 0.0)
                        return max(0.0, float(best["total_gb"]) - used) * 1024.0
                total_gb = float(vram.get("total_gb") or 0.0)
                if total_gb > 0.0:
                    if vram.get("free_gb") is not None:
                        return max(0.0, float(vram["free_gb"])) * 1024.0
                    used_gb = float(vram.get("used_gb") or 0.0)
                    return max(0.0, total_gb - used_gb) * 1024.0
        except Exception:
            pass
        return None

    def _kv_mb_per_1k(self) -> float:
        for owner in (self, self.cfg):
            for attr in ("_kv_mb_per_1k_override", "_kv_mb_per_1k", "kv_mb_per_1k"):
                val = getattr(owner, attr, None)
                if val is not None and not isinstance(val, bool):
                    try:
                        f = float(val)
                        if f > 0.0:
                            return f
                    except (TypeError, ValueError):
                        pass
        card = getattr(self.cfg, "_card", None)
        if isinstance(card, dict):
            for section in (card.get("measured"), card.get("footprint"), card):
                if isinstance(section, dict) and section.get("kv_gb_per_1k_tokens"):
                    try:
                        f = float(section["kv_gb_per_1k_tokens"]) * 1024.0
                        if f > 0.0:
                            return f
                    except (TypeError, ValueError):
                        pass
        return 128.0

    def _model_weights_mb(self) -> float:
        for owner in (self, self.cfg):
            for attr in ("_headroom_weights_mb", "_model_weights_mb"):
                val = getattr(owner, attr, None)
                if val is not None and not isinstance(val, bool):
                    try:
                        f = float(val)
                        if f >= 0.0:
                            return f
                    except (TypeError, ValueError):
                        pass
        try:
            sb = float(getattr(self.cfg, "model_size_bytes", 0) or 0)
            if sb > 0.0:
                return sb / (1024.0 * 1024.0)
        except (TypeError, ValueError):
            pass
        return 0.0

    def _is_model_warm(self) -> bool | None:
        for owner in (self, self.cfg):
            for attr in ("_model_warm", "model_warm"):
                val = getattr(owner, attr, None)
                if isinstance(val, bool):
                    return val
        if self._last_verified_slot_id is not None or bool(
            getattr(self, "_observed_server_generation", "")
        ):
            return True
        return None

    def _headroom_reserve_mb(self) -> float:
        for owner in (self, self.cfg):
            for attr in ("_headroom_reserve_mb", "headroom_reserve_mb"):
                val = getattr(owner, attr, None)
                if val is not None and not isinstance(val, bool):
                    try:
                        return max(0.0, float(val))
                    except (TypeError, ValueError):
                        pass
        return 0.0

    def _effective_headroom_context(self, requested_ctx: int | None = None) -> dict:
        """Compute headroom-bounded context sizing when ``inference_headroom_v2`` is on."""
        req = max(
            0,
            int(
                requested_ctx
                if requested_ctx is not None
                else (getattr(self.cfg, "context_tokens", 0) or 0)
            ),
        )
        if not bool(getattr(self.cfg, "inference_headroom_v2", False)):
            return {"context_window": req, "clamped": False, "reason": "flag_off"}
        if not _is_local_server(self.cfg):
            return {"context_window": req, "clamped": False, "reason": "non_local"}
        min_ctx = min(
            req if req > 0 else 2048,
            max(1, int(getattr(self.cfg, "_headroom_min_ctx", 2048) or 2048)),
        )
        res = bound_context_by_headroom(
            req,
            free_vram_mb=self._measured_free_vram_mb(),
            kv_mb_per_1k=self._kv_mb_per_1k(),
            min_ctx=min_ctx,
            warm=self._is_model_warm(),
            model_weights_mb=self._model_weights_mb(),
            reserve_mb=self._headroom_reserve_mb(),
            cfg=self.cfg,
        )
        cap = getattr(self, "_headroom_ctx_cap", None)
        if cap is not None and res["context_window"] > cap:
            res = {
                "context_window": max(min(req, min_ctx), int(cap)),
                "clamped": True,
                "reason": f"retry_cap:{res['reason']}",
            }
        self._last_headroom_info = res
        return res

    def _shrink_headroom_context(self, *, reason: str = "") -> int:
        """Reduce safe context allocation after OOM / server restart / lost response."""
        cur = self.context_tokens or int(getattr(self.cfg, "context_tokens", 0) or 0) or 8192
        min_ctx = min(
            cur,
            max(1, int(getattr(self.cfg, "_headroom_min_ctx", 2048) or 2048)),
        )
        bounded = bound_context_by_headroom(
            cur,
            free_vram_mb=self._measured_free_vram_mb(),
            kv_mb_per_1k=self._kv_mb_per_1k(),
            min_ctx=min_ctx,
            warm=self._is_model_warm(),
            model_weights_mb=self._model_weights_mb(),
            reserve_mb=self._headroom_reserve_mb(),
            cfg=self.cfg,
        )
        target = int(bounded["context_window"] or cur)
        if reason in ("oom", "server_restart") or target >= cur:
            halved = max(min_ctx, cur // 2)
            target = min(target, halved) if target > 0 else halved
        self._headroom_ctx_cap = max(min_ctx, target)
        self._last_headroom_info = {
            "context_window": self._headroom_ctx_cap,
            "clamped": self._headroom_ctx_cap < cur,
            "reason": f"retry_{reason or 'headroom'}",
        }
        return self._headroom_ctx_cap

    @staticmethod
    def _clamp_retry_max_tokens(
        estimate_fn, call_args: list, call_kwargs: dict, safe_ctx: int
    ) -> None:
        if safe_ctx <= 0:
            return
        messages = (
            call_args[0]
            if call_args and isinstance(call_args[0], list)
            else call_kwargs.get("messages")
        )
        prompt_est = (
            estimate_messages(messages, estimate_fn)
            if isinstance(messages, list)
            else 0
        )
        fit = safe_ctx - prompt_est - 32
        if fit < 64:
            fit = max(64, safe_ctx // 4)
        if "max_tokens" in call_kwargs and isinstance(call_kwargs["max_tokens"], int):
            cur_mt = call_kwargs["max_tokens"]
            if cur_mt > fit:
                call_kwargs["max_tokens"] = max(min(cur_mt, 64), fit)
        elif len(call_args) >= 2 and isinstance(call_args[1], int):
            cur_mt = call_args[1]
            if cur_mt > fit:
                call_args[1] = max(min(cur_mt, 64), fit)

    def _invalidate_local_readiness(self, *, reason: str = "") -> None:
        if not _is_local_server(self.cfg):
            return
        try:
            from .transports.local import invalidate_readiness
            model = None if reason == "server_restart" else (
                str(getattr(self.cfg, "model", "") or "") or None
            )
            invalidate_readiness(
                str(getattr(self.cfg, "base_url", "") or ""),
                model,
                reason=reason or "reconcile",
            )
        except Exception:
            pass

    @staticmethod
    def _has_accepted_side_effects(exc: BaseException | None, client) -> bool:
        if getattr(client, "stream_tokens_committed", False):
            return True
        if getattr(client, "last_tool_calls", None):
            return True
        if exc is not None:
            for attr in ("tokens_committed", "side_effects_accepted", "accepted"):
                if getattr(exc, attr, False):
                    return True
        return False

    def _classify_headroom_retry_reason(self, exc: BaseException) -> str:
        parts: list[str] = []
        seen: set[int] = set()
        cur: BaseException | None = exc
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            parts.append(type(cur).__name__.lower())
            parts.append(str(cur or "").lower())
            nxt = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
            if nxt is None and getattr(cur, "args", None):
                for a in cur.args:
                    if isinstance(a, BaseException):
                        nxt = a
                        break
            cur = nxt
        low = " ".join(parts)
        if _is_local_server(self.cfg):
            if any(marker in low for marker in _OOM_MARKERS) or "out-of-memory" in low:
                return "oom"
            status = getattr(exc, "status_code", None)
            if status in (502, 503) or any(
                m in low
                for m in (
                    "server restart",
                    "restarted",
                    "server_generation",
                    "connection refused",
                    "connectionrefused",
                    "connection aborted",
                    "connection reset",
                    "connectionreset",
                    "remotedisconnected",
                    "remote end closed",
                    "brokenpipe",
                    "broken pipe",
                )
            ):
                return "server_restart"
        if getattr(exc, "post_accept_ambiguous", False) or any(
            m in low
            for m in (
                "dropped mid-reply",
                "ended prematurely",
                "malformed or truncated json",
                "remotedisconnected",
                "remote end closed",
                "connection reset",
                "connectionreset",
                "connection aborted",
                "lost response",
                "timed out",
                "readtimeout",
                "did not answer within",
            )
        ):
            return "lost_response"
        return ""

    def _check_device_lease(self) -> None:
        """Verify any held local GPU/device lease is still valid before sending."""
        if not _is_local_server(self.cfg):
            return
        from .. import leases as leases_mod
        leases_mod.default_lease_manager().verify_url(
            self.cfg.base_url, cfg=self.cfg)

    def _reconcile_device_lease(self, *, reason: str = "") -> dict:
        """Verify/reconcile any held local GPU lease via ``reconcile_lease_ownership``."""
        if not _is_local_server(self.cfg):
            return {"ok": True, "owned": False, "released": False, "reason": "non_local"}
        from .. import leases as leases_mod
        from .. import servers as servers_mod

        mgr = leases_mod.default_lease_manager()
        url = servers_mod.normalize_url(str(getattr(self.cfg, "base_url", "") or ""))
        handle = (
            getattr(self, "_lease_handle", None)
            or getattr(self.cfg, "_lease_handle", None)
        )
        if handle is not None:
            res = leases_mod.reconcile_lease_ownership(mgr, handle, reason=reason)
            if res.get("lost"):
                raise leases_mod.LeaseLostError(
                    f"device lease lost for {url} (reason={reason or 'reconcile'})"
                )
            return res

        sess_id = ""
        for cand in (
            getattr(self, "session_id", ""),
            getattr(self.cfg, "_session_id", ""),
            getattr(self.cfg, "session_id", ""),
        ):
            if str(cand or "").strip():
                sess_id = str(cand).strip()
                break
        with mgr._cond:
            matching_ids = [
                lid
                for lid, rec in list(mgr._leases.items())
                if rec.key.server_url == url and (not sess_id or rec.session_id == sess_id)
            ]
        last_res: dict = {
            "ok": True,
            "owned": False,
            "released": False,
            "reason": reason or "no_lease",
        }
        for lid in matching_ids:
            last_res = leases_mod.reconcile_lease_ownership(mgr, lid, reason=reason)
            if last_res.get("lost"):
                raise leases_mod.LeaseLostError(
                    f"device lease lost for {url} (lease={lid}, reason={reason or 'reconcile'})"
                )
        mgr.verify_url(self.cfg.base_url, cfg=self.cfg)
        return last_res

    @request_scope
    def _execute_with_retry(self, fn, *args, **kwargs):
        """Run ``fn(*args, **kwargs)`` (one request attempt) under the SINGLE
        call-level retry pipeline shared by ``chat()`` and ``chat_turn()``:
        bounded rate-limit & transient-HTTP retries with ``RetryPolicy``
        exponential backoff + jitter, run-deadline clamping
        (``_check_run_deadline()``), cancellable sleep, and typed ``rate_limit``
        events. Long cooldowns (> ``_MAX_INLINE_RATE_WAIT``) are waited out
        in-place when auto_resume is on and within budget, else handed back to
        the surface as ``RateLimitPausedError``. Never retries after partial
        output or a hard-quota/auth failure."""
        from ..leases import LeaseLostError

        headroom_v2 = bool(getattr(self.cfg, "inference_headroom_v2", False))
        call_args = list(args)
        call_kwargs = dict(kwargs)
        cancel_event = call_kwargs.get("cancel_event")
        policy = RetryPolicy(max_attempts=_MAX_RATE_LIMIT_RETRIES + 1,
                             base_s=2.0, cap_s=30.0)
        delay = 2.0
        active_load_waited = 0.0
        announced = False
        attempt = 0
        rate_waits = 0
        drop_waits = 0
        headroom_retries = 0
        max_headroom_retries = 2
        # Wait out a sibling's active cooldown ONCE, before the first send. A
        # retry after THIS worker's own 429 already slept through its inline
        # wait, so re-joining the shared slot here would double-wait.
        self._await_shared_cooldown(cancel_event=cancel_event)
        while True:
            attempt += 1
            # Each retry attempt is a fresh cutover decision/dispatch: clear
            # request-local retarget/prepared/dispatch bookkeeping (WP-9621).
            self._request_local.cutover_tried = set()
            self._request_local.cutover_prepared = None
            self._request_local.cutover_dispatch_consumed = False
            # Policy/consent routing is bound inside _chat_once with the real
            # prompt/output token estimates before every attempt (including
            # retries); a token-less pre-check here could falsely deny valid
            # custom-rule/cap situations.
            self.last_tool_calls = []
            if attempt > 1:
                self._check_run_deadline()
            if headroom_v2:
                self._reconcile_device_lease(reason="pre_attempt")
                if _is_local_server(self.cfg):
                    safe_ctx = self.context_tokens
                    if safe_ctx > 0:
                        self._clamp_retry_max_tokens(
                            self.estimate_tokens, call_args, call_kwargs, safe_ctx
                        )
            else:
                self._check_device_lease()
            attempt_mono0 = time.monotonic()
            attempt_wall0 = time.time()
            # R10-F02: bound every attempt with a client-side progress
            # watchdog so a stalled/crawling backend cannot park the call or
            # be replayed in a runaway POST loop.
            watch = self._start_request_watch(cancel_event)
            try:
                try:
                    try:
                        result = fn(*call_args, **call_kwargs)
                    except BaseException as exc:
                        fired = self._watch_error(watch)
                        if fired is not None:
                            if (not isinstance(fired, RunCancelledError)
                                    and not getattr(
                                        watch, "_error_recorded", False)):
                                watch._error_recorded = True
                                self._record_failure()
                            raise fired from exc
                        raise
                    fired = self._watch_error(watch)
                    if fired is not None:
                        if (not isinstance(fired, RunCancelledError)
                                and not getattr(
                                    watch, "_error_recorded", False)):
                            watch._error_recorded = True
                            self._record_failure()
                        raise fired
                    return result
                finally:
                    watch.stop()
                    self._request_local.watch = None
            except LeaseLostError:
                if headroom_v2:
                    self.reconcile_reservation(reason="lease_lost")
                raise
            except RunCancelledError as e:
                if headroom_v2:
                    pre_send = (
                        "before the request left" in str(e).lower()
                        or "nothing was sent" in str(e).lower()
                    )
                    self.reconcile_reservation(
                        reason="cancelled",
                        unbilled=True if pre_send else False,
                    )
                raise
            except _Transient as e:
                if getattr(self, "stream_tokens_committed", False):
                    # Partial output was already committed to the caller:
                    # NEVER retry or re-emit it, even if a transport still
                    # surfaced a transient (WP-9105 5A defense-in-depth).
                    if headroom_v2:
                        self.reconcile_reservation(
                            reason="transient_committed", unbilled=False
                        )
                    err = LLMError(
                        f"stream error after partial output: {e}")
                    err.retryable = False
                    err.hard_quota = False
                    err.tokens_committed = True
                    raise err from e
                if headroom_v2:
                    is_restart = _is_local_server(self.cfg) and (
                        getattr(e, "status_code", None) in (502, 503)
                        or "restart" in str(e).lower()
                    )
                    reason_tag = "server_restart" if is_restart else "transient"
                    is_unbilled = bool(
                        (
                            getattr(e, "unbilled", False)
                            or getattr(e, "status_code", None) in (429, 502, 503, 529)
                        )
                        and not getattr(e, "post_accept_ambiguous", False)
                    )
                    self.reconcile_reservation(
                        reason=reason_tag,
                        unbilled=is_unbilled,
                        status_code=getattr(e, "status_code", None),
                    )
                    self._reconcile_device_lease(reason=reason_tag)
                    if is_restart:
                        self._invalidate_local_readiness(reason="server_restart")
                        safe_ctx = self._shrink_headroom_context(reason="server_restart")
                        self._clamp_retry_max_tokens(
                            self.estimate_tokens, call_args, call_kwargs, safe_ctx
                        )
                if e.rate_limited:
                    rate_waits += 1
                    provider, cred_id = self._credential_identity()
                    raw = getattr(e, "retry_after_s", None)
                    if raw is None:
                        raw = getattr(e, "retry_after", None)
                    # The raw (unclamped) server delay drives the pause-vs-inline
                    # decision; RetryPolicy only caps the synthetic backoff.
                    retry_after_s = policy.retry_delay(rate_waits, raw, rng=random)
                    # Rate-card retry decision: when the measured/documented
                    # card gives requests-per-minute, never retry faster than
                    # that cadence (bounded to the inline wait ceiling).
                    try:
                        rpm = float(getattr(self.last_cost_route,
                                            "rate_limit_rpm", 0) or 0)
                        if rpm > 0:
                            retry_after_s = max(
                                retry_after_s,
                                min(60.0, 60.0 / rpm))
                    except Exception:
                        pass
                    reset_at = time.time() + retry_after_s
                    hard_quota = bool(getattr(e, "hard_quota", False))
                    is_429 = getattr(e, "status_code", None) == 429
                    self._emit_event(
                        "rate_limit", retry_after_s=retry_after_s,
                        reset_at=reset_at, provider=provider,
                        credential_id=cred_id, hard_quota=hard_quota)
                    auto_resume = bool(getattr(
                        self.cfg, "auto_resume_rate_limits", False))
                    # Finite attempt cap FIRST: repeated long cooldowns must
                    # never loop unboundedly past _MAX_RATE_LIMIT_RETRIES, even
                    # with auto_resume and a large wall-clock deadline.
                    if rate_waits > _MAX_RATE_LIMIT_RETRIES:
                        if auto_resume:
                            raise self._rate_limit_paused(
                                e, provider, cred_id, reset_at, retry_after_s,
                                hard_quota, reason="retry_cap")
                        raise LLMError(
                            f"The server kept rate-limiting requests "
                            f"({_MAX_RATE_LIMIT_RETRIES} retries). Last "
                            f"response: {e}") from e
                    if retry_after_s > _MAX_INLINE_RATE_WAIT:
                        if auto_resume and self._in_place_wait_authorized(
                                retry_after_s):
                            # A real 429 marks the shared slot so siblings wait
                            # it out too (staggered, never in lockstep).
                            ticket = None
                            if is_429:
                                _wake, ticket = _cooldowns.register_ex(
                                    provider, cred_id, reset_at)
                            print(f"[rate limited by {provider}; waiting "
                                  f"{retry_after_s:.0f}s in place "
                                  "(auto-resume)]", file=sys.stderr)

                            def _countdown() -> None:
                                self._emit_event(
                                    "rate_limit", retry_after_s=retry_after_s,
                                    reset_at=reset_at, provider=provider,
                                    credential_id=cred_id, hard_quota=hard_quota,
                                    phase="waiting",
                                    remaining_s=max(0.0, reset_at - time.time()))
                            try:
                                self._wait_until(
                                    reset_at, cancel_event=cancel_event,
                                    emit=_countdown)
                            except BaseException:
                                if ticket is not None:
                                    _cooldowns.forget(provider, cred_id, ticket)
                                raise
                            if self._cancel_requested(cancel_event):
                                if ticket is not None:
                                    _cooldowns.forget(provider, cred_id, ticket)
                                raise RunCancelledError(
                                    "Stopped by user during the rate-limit "
                                    "wait.")
                            self._emit_event("rate_limit_resume",
                                             provider=provider,
                                             credential_id=cred_id)
                            continue
                        # A surface-provided pause hook owns the in-place
                        # resume (the daemon parks the session, journals the
                        # pause and waits for its cooldown watcher; GUI/TUI/CLI
                        # attach their own hook with the same contract). Keeping
                        # the long wait INSIDE the pending call means the
                        # caller's runner is never re-run from the top (no edit
                        # replay).
                        pause_hook = self._resolve_rate_limit_pause_hook()
                        if auto_resume and callable(pause_hook):
                            if self._cancel_requested(cancel_event):
                                raise RunCancelledError(
                                    "Stopped by user during the rate-limit "
                                    "wait.")
                            ticket = None
                            if is_429:
                                _wake, ticket = _cooldowns.register_ex(
                                    provider, cred_id, reset_at)
                            try:
                                self._active_cooldown_ticket = ticket
                                self._active_cooldown_key = (
                                    provider, cred_id) if ticket else None
                                resumed = pause_hook(
                                    provider, cred_id, reset_at,
                                    retry_after_s, hard_quota)
                            except BaseException:
                                if ticket is not None:
                                    _cooldowns.forget(provider, cred_id, ticket)
                                raise
                            finally:
                                self._active_cooldown_ticket = None
                                self._active_cooldown_key = None
                            # A Stop may land while the surface hook is parked
                            # or in the same wakeup slice as its resume. Never
                            # retry the pending request in that case; forget
                            # this call's cooldown so the next Ask does not
                            # silently wait out a cancelled slot.
                            if not resumed or self._cancel_requested(
                                    cancel_event):
                                if ticket is not None:
                                    _cooldowns.forget(provider, cred_id, ticket)
                                raise RunCancelledError(
                                    "Stopped by user during the rate-limit "
                                    "wait.")
                            continue
                        # Pause: hand the cooldown back to the surface. It owns
                        # the cross-surface resume, so no in-process registry
                        # entry is left behind to stale a later sibling.
                        raise self._rate_limit_paused(
                            e, provider, cred_id, reset_at, retry_after_s,
                            hard_quota)
                    # A real 429 marks the shared slot (siblings wait) before
                    # the inline retry.
                    ticket = None
                    if is_429:
                        _wake, ticket = _cooldowns.register_ex(
                            provider, cred_id, reset_at)
                    wait = retry_after_s
                    wait += random.uniform(0, 0.25 * max(wait, 1.0))
                    print(f"[rate limited by the server; waiting {wait:.0f}s "
                          f"({rate_waits}/{_MAX_RATE_LIMIT_RETRIES})]",
                          file=sys.stderr)
                    try:
                        self._sleep_cancelable(
                            wait, cancel_event=cancel_event)
                    except BaseException:
                        if ticket is not None:
                            _cooldowns.forget(provider, cred_id, ticket)
                        raise
                    # The inline (<= _MAX_INLINE_RATE_WAIT) cooldown finished
                    # and the call resumes: clear the surface's rate-limit
                    # indicator too, not only on the long in-place wait path.
                    self._emit_event("rate_limit_resume",
                                     provider=provider,
                                     credential_id=cred_id)
                    continue
                # rate_limited=False: the local model is still loading.
                # Track active monotonic wait time with wake reconciliation so
                # host suspend/resume or wall-clock jumps never prematurely
                # expire an active load wait (W060).
                now_mono = time.monotonic()
                now_wall = time.time()
                req_mono = max(0.0, now_mono - attempt_mono0)
                req_wall = max(0.0, now_wall - attempt_wall0)
                req_cap = max(
                    10.0, float(getattr(self.cfg, "timeout", 60.0) or 60.0) + 5.0)
                if req_wall > req_cap or req_mono > req_cap:
                    active_load_waited += min(req_mono, 2.0)
                    delay = min(delay, 2.0)
                else:
                    active_load_waited += req_mono
                waited = active_load_waited
                if waited >= self.cfg.load_wait_seconds:
                    raise LLMError(
                        f"The model server was still not ready for "
                        f"'{self.cfg.model}' after {waited:.0f}s.\n"
                        "  If you are switching models, the server may be waiting "
                        "for the previous one\n"
                        "  to unload. Check its model-management UI, or raise "
                        "load_wait_seconds in your config.\n"
                        f"  Last response: {e}") from e
                if not announced:
                    print(f"[waiting for '{self.cfg.model}' to load -- switching "
                          f"models can take a minute or two]", file=sys.stderr)
                    announced = True
                elif attempt % 5 == 0:
                    print(f"[still waiting, {waited:.0f}s elapsed]",
                          file=sys.stderr)
                sleep_s = delay + random.uniform(0, 0.5)
                pre_sleep_mono = time.monotonic()
                pre_sleep_wall = time.time()
                self._sleep_cancelable(sleep_s, cancel_event=cancel_event)
                sleep_mono = max(0.0, time.monotonic() - pre_sleep_mono)
                sleep_wall = max(0.0, time.time() - pre_sleep_wall)
                wake_threshold = max(sleep_s + 5.0, sleep_s * 3.0)
                if sleep_wall > wake_threshold or sleep_mono > wake_threshold:
                    active_load_waited += min(sleep_mono, sleep_s + 1.0)
                    delay = min(delay, 2.0)
                else:
                    active_load_waited += sleep_mono
                    delay = min(delay * 1.6, 10.0)
                continue
            except SecretConfirmationRequired as e:
                # Plan 08 self-hosting fix: a pre-send secret confirmation is
                # not a dead-end. Ask the interactive broker / session policy
                # (redact, acknowledge this request, auto-redact session, or
                # cancel) and retry the same request only when redacted or
                # explicitly acknowledged. Raw secrets never leave otherwise.
                _secret_action = security_mod.handle_outbound_secret_confirmation(
                    e, self.cfg, root=self._outbound_root())
                if _secret_action == security_mod.SECRET_DECISION_CANCEL:
                    raise CancelledError(
                        "Cancelled: outbound secrets were not approved for "
                        "sending.") from e
                if headroom_v2:
                    self.reconcile_reservation(
                        reason="secret_confirmation", unbilled=True)
                continue
            except LLMError as e:
                non_replayable = (
                    isinstance(
                        e,
                        (
                            BudgetExceeded,
                            CancelledError,
                            CircuitOpenError,
                            SecretConfirmationRequired,
                            TemplateError,
                            ContextOverflowError,
                            RateLimitPausedError,
                        ),
                    )
                    or self._has_accepted_side_effects(e, self)
                    or bool(getattr(e, "hard_quota", False))
                    or bool(getattr(e, "non_replayable", False))
                )
                if non_replayable:
                    if headroom_v2 and not isinstance(e, BudgetExceeded):
                        unbilled_hint = (
                            True
                            if getattr(e, "unbilled", False)
                            else False
                            if (
                                self._has_accepted_side_effects(e, self)
                                or getattr(e, "post_accept_ambiguous", False)
                            )
                            else None
                        )
                        self.reconcile_reservation(
                            reason=getattr(e, "kind", "non_replayable"),
                            unbilled=unbilled_hint,
                            status_code=getattr(e, "status_code", None),
                        )
                    raise
                # A 0-token mid-stream connection drop is retryable: retry the
                # SAME request within the finite attempt budget. Partial output
                # (tokens_committed=True) and hard-quota/auth failures fail
                # fast with zero retries.
                if getattr(e, "retryable", False):
                    # A post-accept ambiguous response (SSE headers accepted,
                    # then dropped before tokens) is never hidden-replayed
                    # under a durable billing ledger or strict RunBudget:
                    # the transport already retained its upper-bound liability,
                    # so retrying would dispatch a duplicate billable POST.
                    if getattr(e, "post_accept_ambiguous", False) and (
                        self._billing_ledger() is not None
                        or (
                            self._run_budget() is not None
                            and self._run_budget().strict
                        )
                    ):
                        if headroom_v2:
                            self.reconcile_reservation(
                                reason="lost_response",
                                unbilled=False,
                                status_code=getattr(e, "status_code", None),
                            )
                        raise
                    if drop_waits >= _MAX_RATE_LIMIT_RETRIES:
                        if headroom_v2:
                            self.reconcile_reservation(
                                reason="lost_response_exhausted",
                                unbilled=bool(getattr(e, "unbilled", False)),
                                status_code=getattr(e, "status_code", None),
                            )
                        # Bounded-retry diagnostic: state the exact attempt
                        # budget instead of hiding the repeated POST loop.
                        try:
                            e.attempts = drop_waits + 1
                        except Exception:
                            pass
                        print(
                            f"[giving up after {drop_waits + 1} attempts: "
                            "the model server kept dropping before any "
                            "output]", file=sys.stderr)
                        raise
                    drop_waits += 1
                    if headroom_v2:
                        self.reconcile_reservation(
                            reason="lost_response",
                            unbilled=True if getattr(e, "unbilled", False) else False,
                            status_code=getattr(e, "status_code", None),
                        )
                        self._reconcile_device_lease(reason="lost_response")
                        if _is_local_server(self.cfg):
                            safe_ctx = self._shrink_headroom_context(
                                reason="lost_response"
                            )
                            self._clamp_retry_max_tokens(
                                self.estimate_tokens, call_args, call_kwargs, safe_ctx
                            )
                    print(f"[connection dropped before any output; retrying "
                          f"({drop_waits}/{_MAX_RATE_LIMIT_RETRIES})]",
                          file=sys.stderr)
                    self._sleep_cancelable(delay + random.uniform(0, 0.5),
                                           cancel_event=cancel_event)
                    delay = min(delay * 1.6, 10.0)
                    continue
                if headroom_v2:
                    kind = self._classify_headroom_retry_reason(e)
                    unbilled_hint = (
                        True
                        if getattr(e, "unbilled", False)
                        else False
                        if getattr(e, "post_accept_ambiguous", False)
                        else None
                    )
                    if kind and headroom_retries < max_headroom_retries:
                        headroom_retries += 1
                        self.reconcile_reservation(
                            reason=kind,
                            unbilled=unbilled_hint,
                            status_code=getattr(e, "status_code", None),
                        )
                        self._reconcile_device_lease(reason=kind)
                        if kind in ("oom", "server_restart"):
                            self._invalidate_local_readiness(reason=kind)
                        if _is_local_server(self.cfg):
                            safe_ctx = self._shrink_headroom_context(reason=kind)
                            self._clamp_retry_max_tokens(
                                self.estimate_tokens, call_args, call_kwargs, safe_ctx
                            )
                        self._check_run_deadline()
                        self._sleep_cancelable(
                            min(delay, 0.25), cancel_event=cancel_event
                        )
                        continue
                    self.reconcile_reservation(
                        reason=kind or "error",
                        unbilled=unbilled_hint,
                        status_code=getattr(e, "status_code", None),
                    )
                raise

    def chat(self, messages: list[dict], max_tokens: int, schema: dict | None = None,
             stream: bool | None = None, disable_thinking: bool | None = None,
             thinking_level: str | None = None,
             json_schema: dict | None = None, cancel_event=None,
             on_stream=None, trip_circuit: bool = True) -> str:
        """Send a chat completion request and return the response text.

        `json_schema` is the strict schema to attach as the
        engine-level `response_format` (constrained sampling); it defaults to
        `schema`, the shape the reply is parsed against. Servers that cannot
        honour it are downgraded automatically (see _chat_once).

        Retries while the model is still loading (and, separately, while a
        provider rate-limits), lowers `max_tokens` so prompt + reply fit the
        window, recovers from a server-reported context overflow, and folds
        the system prompt into the first user turn if the template rejects a
        system role.

        The client never rewrites conversation history on its own to make a
        prompt fit: that is the agent's job (one fold point, see
        agent.fold_middle) because every rewrite invalidates the server's
        prompt-prefix cache. The overflow path below is the last resort, taken
        only after the server itself refused the request.

        Passing `cancel_event` (a threading.Event or callable predicate), or
        installing `client.on_stream`, turns streaming on by default when the
        caller did not choose a mode. `stream=False` always keeps the buffered
        JSON path, so existing callers and mocks are untouched.
        """
        if stream is None:
            stream = bool(on_stream or self.on_stream
                          or getattr(self, "on_stream_event", None)
                          or cancel_event is not None
                          or getattr(self, "cancel_event", None) is not None)
        if self._disable_thinking_after_empty:
            disable_thinking = True
        # L2: remember the request's thinking choice for the `call` event.
        self._call_thinking_level = thinking_level
        self._call_disable_thinking = disable_thinking
        self.last_tool_calls = []
        max_tokens = self._role_max_tokens(max_tokens)
        messages = merge_consecutive(messages)
        if self._no_system_role:
            messages = fold_system(messages)
        self._slot_cache_restore(messages)
        trimmed_once = False
        shrunk_once = False
        empty_streak = 0        # consecutive empty streamed replies
        while True:
            # Fit the REPLY to the window: llama.cpp/LM Studio reject requests
            # whose prompt + max_tokens exceed it. Only max_tokens moves.
            window = self.context_tokens
            if window > 0 and _is_local_server(self.cfg):
                total = estimate_messages(messages, self.estimate_tokens)
                fit = window - total - 32
                if fit < max_tokens and fit >= 256:
                    print(f"[prompt ~{total:,} tokens in a {window:,}-token "
                          f"window; lowering the reply budget "
                          f"{max_tokens:,} -> {fit:,}]", file=sys.stderr)
                    max_tokens = fit
            try:
                self._call_disable_thinking = disable_thinking
                text = self._execute_with_retry(
                    self._chat_once, messages, max_tokens, schema, stream,
                    disable_thinking, json_schema=json_schema,
                    thinking_level=thinking_level, cancel_event=cancel_event,
                    on_stream=on_stream, trip_circuit=trip_circuit)
            except ContextOverflowError as e:
                # The server's window is smaller than our budgets assumed
                # (stock LM Studio 8192 / Ollama 4096). Halve the reply budget
                # first (no history rewrite), then shed stale middle history,
                # then fail.
                if not shrunk_once and max_tokens > 256:
                    shrunk_once = True
                    max_tokens = max(256, max_tokens // 2)
                    print("[server context overflow; halving the reply "
                          "budget and retrying once]", file=sys.stderr)
                    continue
                if not trimmed_once:
                    body_idx = [i for i, m in enumerate(messages)
                                if m["role"] == "user"
                                and isinstance(m.get("content"), str)
                                and m["content"].startswith("RESULT:\n")]
                    if len(body_idx) > 2:
                        drop = set(body_idx[: len(body_idx) // 2])
                        messages = merge_consecutive(
                            [m for i, m in enumerate(messages)
                             if i not in drop])
                        trimmed_once = True
                        print("[server context overflow: dropped older tool "
                              "results and retrying]", file=sys.stderr)
                        continue
                if (any(m["role"] == "system" for m in messages)
                        or self._no_system_role) and \
                        len([m for m in messages if m["role"] != "system"]) > 2:
                    # No RESULT turns to shed (answer phase): drop the middle
                    # assistant turns, keeping the first user turn (map+task)
                    # and the last (latest instruction/result).
                    keep_first = next((i for i, m in enumerate(messages)
                                       if m["role"] == "user"), None)
                    keep_last = max((i for i, m in enumerate(messages)
                                     if m["role"] == "user"), default=None)
                    if keep_first is not None and keep_last is not None \
                            and keep_last - keep_first > 1:
                        mid = [i for i in range(keep_first + 1, keep_last)
                               if messages[i]["role"] == "assistant"]
                        if mid:
                            mid = set(mid)
                            messages = merge_consecutive(
                                [m for i, m in enumerate(messages)
                                 if i not in mid])
                            print("[server context overflow: shortened the "
                                  "conversation and retrying]", file=sys.stderr)
                            continue
                raise LLMError(
                    f"{e}\n\n"
                    "Pedacito already trimmed the conversation once and the "
                    "server still refused.\nThis model's configured context "
                    "window is too small for even a minimal run.\n"
                    "  * LM Studio: raise 'Context length' in the model's "
                    "runtime settings (8192 is\n"
                    "    the stock default; 16384-32768 suits a 27B on most "
                    "GPUs) and re-run.\n"
                    "  * Ollama: set num_ctx (e.g. OLLAMA_NUM_CTX=16384, or "
                    "options.num_ctx in a\n"
                    "    Modelfile). Pedacito reads it automatically.\n"
                    "  * Or lower context_tokens/max_gathered_chars in your "
                    "profile so auto-fit\n"
                    "    plans smaller prompts from the start.") from e
            except TemplateError as e:
                # Most likely no system role: fold it into the first user turn
                # and remember that. (warmup() resolves this before the first
                # real turn, so a mid-run flip is the rare case.)
                if any(m["role"] == "system" for m in messages):
                    if not self._no_system_role:
                        print(f"'{self.cfg.model}' has no system role; folding "
                              "it into the first user message", file=sys.stderr)
                    self._no_system_role = True
                    messages = fold_system(messages)
                    continue
                raise LLMError(
                    f"The chat template for '{self.cfg.model}' rejected the "
                    f"request:\n{e}\n\n"
                    "This is a model-template incompatibility, not a Pedacito bug "
                    "in itself.\nTry a different quant or a different model; "
                    "Gemma and Qwen templates are\nmore permissive than "
                    "Mistral's.") from e
            if not stream or (text or "").strip():
                self._slot_cache_save(messages)
                return text
            # An empty streamed answer is a provider flake or a thinking
            # runaway (budget spent on hidden reasoning), never a legitimate
            # answer. Retry up to twice here, then hand the "" back to the
            # callers' own fallbacks.
            empty_streak += 1
            always = _always_thinks(_model_name(self.cfg))
            if empty_streak > 2:
                if always and self.last_reasoning_chars:
                    raise LLMError(self._always_thinks_fit_error(max_tokens))
                if self.last_finish_reason == "length":
                    raise LLMError(self._reasoning_exhausted_error(max_tokens))
                return text
            effective_thinking_off = (disable_thinking
                                      if disable_thinking is not None
                                      else self.cfg.disable_thinking)
            if always and self.last_reasoning_chars:
                # BUG-316: this family has no thinking off switch -- the server
                # ignores disable_thinking, so re-rolling "with thinking
                # disabled" is the identical call and burns the run. The empty
                # answer is a budget runaway: give the reply more room so
                # reasoning can finish AND an answer emit. The ceiling is the
                # smaller of the answer-budget cap and the window's reply
                # headroom (the loop top re-fits to that headroom every pass,
                # so escalating past it would just be lowered again). When no
                # room is left, report a model-fit error instead of retrying a
                # known-futile call.
                from ..config import is_hosted
                if is_hosted(self.cfg):
                    mot = int(getattr(self.cfg, "max_output_tokens", 0) or 0)
                    cap = (max(mot, max_tokens) if mot > 0 else
                           max(65536, self.cfg.max_tokens_answer,
                               max_tokens * 8))
                else:
                    usable = self.cfg.context_tokens - self.cfg.reserve_tokens
                    cap = min(max(2048, self.cfg.reserve_tokens,
                                  self.cfg.max_tokens_answer, max_tokens * 4),
                              max(usable, max_tokens))
                window = self.cfg.context_tokens
                if window > 0 and _is_local_server(self.cfg):
                    total = estimate_messages(messages, self.estimate_tokens)
                    cap = min(cap, max(256, window - total - 32))
                cap = max(cap, max_tokens)
                nxt = min(max(max_tokens * 2, 512), cap)
                if nxt > max_tokens:
                    max_tokens = nxt
                    how = (f" with a larger budget (max_tokens={max_tokens}; "
                           "this model always reasons)")
                else:
                    raise LLMError(self._always_thinks_fit_error(max_tokens))
            elif self.last_reasoning_chars and not effective_thinking_off:
                # Thinking runaway: re-rolling would think again; switch
                # thinking off instead. Latch it for the caller's continuation
                # or rebuild too; `chat()` may raise before the answer lands.
                disable_thinking = True
                self._disable_thinking_after_empty = True
                how = " with thinking disabled"
            else:
                how = ""
            self._check_run_deadline()
            print(f"[the model streamed an EMPTY answer (~"
                  f"{self.last_reasoning_chars:,} chars of hidden reasoning, "
                  f"finish '{self.last_finish_reason or 'stop'}'); "
                  f"retrying{how}]", file=sys.stderr)
            self._sleep_cancelable(1.0, cancel_event=cancel_event)

    def _always_thinks_fit_error(self, max_tokens: int) -> str:
        """The model-fit message for an always-reasoning model that spent its
        whole reply budget on hidden reasoning without emitting an answer
        (BUG-316). Disabling thinking cannot help this family."""
        return (
            f"'{self.cfg.model}' always reasons (it has no thinking off "
            f"switch) and spent the whole {max_tokens}-token reply budget on "
            f"hidden reasoning (~{self.last_reasoning_chars:,} chars) without "
            f"emitting an answer.\n"
            "  The context window is too small for this model. Raise "
            "context_tokens / reserve_tokens / max_tokens_answer in its "
            "profile, or pick a model with a larger window or a working "
            "thinking off switch.")

    def _reasoning_exhausted_error(self, max_tokens: int) -> str:
        """The diagnostic for a streamed reply that stayed empty after the
        bounded retries because hidden reasoning used the whole reply budget
        (finish 'length'). Retrying the same call again would not help."""
        ctx = int(getattr(self.cfg, "context_tokens", 0) or 0)
        last_prompt = int(self.last_prompt_tokens or 0)
        last_comp = int(self.last_completion_tokens or 0)
        if ctx > 0 and last_prompt + last_comp >= max(1, ctx) - 16:
            # The reply hit the server's whole context window, not just its
            # reply budget: there is no headroom left for an answer no matter
            # how the output budget is split. Only a bigger window helps.
            return (
                f"'{self.cfg.model}' streamed no answer after 2 retries: the "
                f"reply hit the server's context_tokens window ({ctx:,} "
                f"tokens: {last_prompt:,} prompt + {last_comp:,} completion) "
                "and emitted nothing.\n"
                "  Raise your server's n_ctx and this profile's "
                "context_tokens (e.g. to >=16,384). Raising max_tokens_answer "
                "alone cannot fix a context window too small to hold both the "
                "prompt and a reply.")
        return (
            f"'{self.cfg.model}' streamed no answer after 2 retries: each reply "
            f"spent the {max_tokens}-token reply budget on hidden reasoning "
            f"(~{self.last_reasoning_chars:,} chars, finish 'length') and emitted "
            "nothing.\n"
            "  Raise max_tokens_build / max_tokens_answer in your profile, set "
            "disable_thinking = true, or pick a model that reasons less.")

    def _check_budget(self) -> None:
        """Raise BudgetExceeded before a call when a configured token/cost
        budget is already spent."""
        with self._stats_lock:
            used = self.stats["prompt_tokens"] + self.stats["completion_tokens"]
            cost = self.stats["cost"]
        cap_tokens = int(getattr(self.cfg, "max_total_tokens", 0) or 0)
        if cap_tokens and used >= cap_tokens:
            raise self._budget_refusal(
                f"Token budget spent: {used:,} of max_total_tokens="
                f"{cap_tokens:,}. Raise it (or pass --max-tokens-budget) to "
                "continue; progress so far is saved.", "max_total_tokens")
        cap_cost = float(getattr(self.cfg, "max_cost", 0) or 0)
        if cap_cost and cost >= cap_cost:
            raise self._budget_refusal(
                f"Cost budget spent: {_format_usd(cost)} of max_cost="
                f"{_format_usd(cap_cost)}. Raise it (or pass --max-cost) to "
                "continue.",
                "max_cost")

    # ---- WP-9621 authoritative session cutover dispatch boundary ----------
    def _cutover_ledger(self):
        try:
            return self._billing_ledger()
        except Exception:
            return None

    def _cutover_is_active(self) -> bool:
        ledger = self._cutover_ledger()
        if ledger is None:
            return False
        try:
            if not ledger.ledger_path.exists():
                return False
        except Exception:
            pass
        try:
            with ledger._locked_state(mutate=False) as st:
                routing = st.get("routing") if isinstance(st, dict) else None
                policy = routing.get("policy") if isinstance(routing, dict) else None
                return bool(isinstance(policy, dict)
                            and policy.get("enabled", False))
        except Exception:
            return False

    def _cutover_build_quote(self, *, payload, messages, max_tokens, endpoint,
                             cost_decision, effort):
        from .. import billing
        wire_model = ""
        if isinstance(payload, dict) and payload.get("model"):
            wire_model = str(payload["model"])
        elif cost_decision is not None:
            wire_model = str(self._routed_wire_model(cost_decision) or "")
        if not wire_model:
            wire_model = str(getattr(self.cfg, "model", "") or "")
        service_tier = ""
        if isinstance(payload, dict) and payload.get("service_tier"):
            service_tier = str(payload["service_tier"])
        ledger = self._cutover_ledger()
        root_task_id = (
            getattr(ledger, "root_task_id", "")
            or str(getattr(self.cfg, "_root_task_id", "") or ""))
        child_id = str(getattr(self.cfg, "_child_task_id", "") or "")
        return ledger, billing.quote_attempt(
            self.cfg,
            payload=payload,
            messages=messages,
            max_tokens=int(max_tokens or 0),
            wire_model=wire_model,
            endpoint=endpoint or str(getattr(self.cfg, "base_url", "") or ""),
            effort=str(effort or ""),
            service_tier=service_tier,
            root_task_id=root_task_id,
            child_id=child_id,
            estimate_fn=self.estimate_tokens,
        )

    def _cutover_apply_route(self, selected_ref: str) -> bool:
        """Rebind transport config/credentials to an approved route profile."""
        from .. import model_policy as mp
        base_cfg, _prof = self._policy_base_cfg()
        from .. import session_cutover as sc
        route, profile = sc.resolve_route_ref(base_cfg, selected_ref)
        if route is None:
            raise sc.CutoverValidationError(
                f"approved route {selected_ref!r} is no longer configured",
                reasons=["destination_not_configured"])
        if not bool(getattr(route, "available", True)):
            raise sc.CutoverValidationError(
                f"approved route {selected_ref!r} is unavailable",
                reasons=["route_unavailable"])
        new_cfg = mp.apply_route_to_cfg(
            base_cfg, route, selected_profile=profile or "")
        try:
            from .. import roles as _roles
            _roles._refresh_hosted_flags(new_cfg)
        except Exception:
            pass
        # apply_route_to_cfg clears inherited credentials on profile change
        # and applies only the target profile's own credential fields.
        new_cfg._cutover_selected_route = selected_ref
        old_key = self._bound_key
        new_key = self._cfg_binding_key(new_cfg, _api_key(new_cfg))
        if new_key != old_key or str(self.cfg.base_url) != str(new_cfg.base_url):
            self._rebind_cfg(new_cfg)
        else:
            self.cfg = new_cfg
            self._bound_cfg = new_cfg
        return True

    def _cutover_prepare_payload(self, *, payload, messages, max_tokens, endpoint,
                                 cost_decision, effort):
        """Decide the destination for the CURRENT fully rendered payload.

        Returns ``(action, prepared)`` where action is one of:
        ``"none"`` (no active chain / legacy path),
        ``"ready"`` (same route; reservation will commit atomically),
        ``"retarget"`` (caller must re-render against the rebound destination).
        """
        from .. import session_cutover as sc
        ledger = self._cutover_ledger()
        if ledger is None:
            return "none", None
        if not isinstance(payload, dict):
            # Legacy reservation without rendered payload cannot bind a
            # dispatch permit; fail closed only when a chain is active.
            if self._cutover_is_active():
                raise sc.CutoverError(
                    "cutover_active_without_rendered_payload",
                    "cutover dispatch requires a fully rendered payload")
            return "none", None
        # Snapshot policy state first to avoid building quotes needlessly.
        try:
            if not ledger.ledger_path.exists():
                return "none", None
            with ledger._locked_state(mutate=False) as st:
                routing = st.get("routing") if isinstance(st, dict) else None
                policy = routing.get("policy") if isinstance(routing, dict) else None
            if not isinstance(policy, dict) or not policy.get("enabled", False):
                return "none", None
        except Exception:
            return "none", None
        _led_obj, quote = self._cutover_build_quote(
            payload=payload, messages=messages, max_tokens=max_tokens,
            endpoint=endpoint, cost_decision=cost_decision, effort=effort)
        digest = sc.payload_digest(payload)
        base_cfg, _prof = self._policy_base_cfg()
        prepared = sc.prepare_attempt(
            ledger, base_cfg, quote,
            payload_digest_value=digest, payload=payload,
            max_tokens=int(max_tokens or 0))
        status = prepared.get("status")
        if status == "disabled":
            return "none", None
        if status == "paused":
            pause = prepared.get("pause") or {}
            try:
                sc.record_pause(
                    ledger, pause,
                    expected_policy_revision=int(prepared.get("policy_revision") or 0),
                    payload_digest_value=digest)
            except Exception:
                pass
            raise sc.CutoverPaused(
                str(pause.get("message") or "cutover paused"),
                pause=pause, code=str(pause.get("reason_code") or "cutover_paused"),
                reasons=pause.get("blocking_reasons") or [])
        detail = prepared.get("selected_route_detail") or {}
        selected_ep = str(detail.get("endpoint") or "").rstrip("/")
        selected_model = str(detail.get("model") or "")
        selected_profile = str(detail.get("profile") or prepared.get("selected_route") or "")
        current_url = str(getattr(self.cfg, "base_url", "") or "").rstrip("/")
        quote_model = str(getattr(quote, "model", "") or "")
        # Verify the actually rendered wire route (body-addressed vs URL-addressed).
        if "model" in payload:
            # Body-addressed transports (OpenAI-compat, Anthropic, Responses):
            # presence of the "model" key binds the wire model; empty/mismatched
            # values still trigger rebind / fail closed.
            wire_model_mismatch = bool(
                selected_model
                and str(payload.get("model") or "").strip() != selected_model
            )
        else:
            # URL-addressed transports (native Gemini): verify rendered URL model
            # when present, alongside quote_model below.
            url_model = sc.extract_url_addressed_model(endpoint)
            wire_model_mismatch = bool(
                selected_model
                and url_model
                and url_model != sc._norm_url_model(selected_model)
            )
        norm_ep = str(endpoint or "").split("?", 1)[0].rstrip("/")
        endpoint_mismatch = bool(
            selected_ep
            and norm_ep
            and not (
                norm_ep == selected_ep
                or norm_ep.startswith(selected_ep + "/")
                or norm_ep.startswith(selected_ep + ":")
            )
        )
        needs_rebind = bool(
            quote_model != selected_model
            or wire_model_mismatch
            or (selected_ep and current_url and current_url != selected_ep)
            or endpoint_mismatch
        )
        if needs_rebind:
            tried = getattr(self._request_local, "cutover_tried", None)
            if not isinstance(tried, set):
                tried = set()
                self._request_local.cutover_tried = tried
            token = (selected_profile, int(prepared.get("selected_stage")
                                           or prepared.get("stage") or 0),
                     selected_model, selected_ep)
            if token in tried:
                raise sc.CutoverStaleError(
                    "cutover retarget loop detected",
                    reasons=["retarget_loop"])
            if len(tried) >= 8:
                raise sc.CutoverStaleError(
                    "cutover retarget bound exceeded",
                    reasons=["retarget_bound"])
            tried.add(token)
            self._cutover_apply_route(selected_profile or str(prepared.get('selected_route') or ''))
            return "retarget", prepared
        self._request_local.cutover_prepared = {
            "prepared": prepared, "quote": quote, "digest": digest,
        }
        return "ready", prepared

    def _cutover_prepare_for_transport(self, *, payload, messages, max_tokens,
                                       endpoint, cost_decision=None,
                                       effort="") -> bool:
        """Return True when the transport must re-render for a new route."""
        action, _prepared = self._cutover_prepare_payload(
            payload=payload, messages=messages, max_tokens=max_tokens,
            endpoint=endpoint, cost_decision=cost_decision, effort=effort)
        return action == "retarget"

    def _cutover_validate_dispatch(self, payload, *, url: str = "") -> None:
        permit = self._active_cutover_permit
        if isinstance(permit, dict) and permit.get("permit_id"):
            # Remember for the rest of this attempt that a cutover dispatch
            # was engaged, even after the single-use permit is consumed below.
            self._request_local.cutover_dispatch_consumed = True
        if not isinstance(permit, dict) or not permit.get("permit_id"):
            if self._cutover_is_active():
                err = CutoverDispatchMissing(
                    "cutover active but no single-use dispatch permit exists")
                err.unbilled = True
                raise err
            return
        from .. import session_cutover as sc
        ledger = self._cutover_ledger()
        if ledger is None:
            err = CutoverDispatchMissing(
                "cutover active but durable ledger disappeared before egress")
            err.unbilled = True
            raise err
        digest = sc.payload_digest(payload)
        live_cfg = self.cfg
        try:
            sc.validate_dispatch(
                ledger, live_cfg, permit, url=url,
                payload_digest_value=digest)
        except Exception as exc:
            try:
                setattr(exc, "unbilled", True)
            except Exception:
                pass
            raise
        self._active_cutover_permit = None

    def _reserve_rendered_attempt(
        self,
        *,
        payload: dict | None,
        messages: list[dict] | None,
        max_tokens: int,
        endpoint: str = "",
        cost_decision=None,
        effort: str = "",
    ):
        """Quote and atomically reserve one fully rendered attempt (WP-9208).

        Runs *after* compaction, routing, model/effort/tier selection, and
        complete payload rendering (tools, schemas, images, cache markers).
        Reserves against the durable :class:`billing.BillingLedger` (if bound)
        and/or :class:`session_ctx.RunBudget` (if bound and strict). Unknown
        pricing on a metered API fails closed under strict mode before any
        request leaves the process.
        """
        from .. import billing

        wire_model = ""
        if isinstance(payload, dict) and payload.get("model"):
            wire_model = str(payload["model"])
        elif cost_decision is not None:
            wire_model = str(self._routed_wire_model(cost_decision) or "")
        if not wire_model:
            wire_model = str(getattr(self.cfg, "model", "") or "")

        service_tier = ""
        if isinstance(payload, dict) and payload.get("service_tier"):
            service_tier = str(payload["service_tier"])

        ledger = self._billing_ledger()
        root_task_id = (
            getattr(ledger, "root_task_id", "")
            or str(getattr(self.cfg, "_root_task_id", "") or "")
        )
        child_id = str(getattr(self.cfg, "_child_task_id", "") or "")
        quote = billing.quote_attempt(
            self.cfg,
            payload=payload,
            messages=messages,
            max_tokens=int(max_tokens or 0),
            wire_model=wire_model,
            endpoint=endpoint or str(getattr(self.cfg, "base_url", "") or ""),
            effort=str(effort or ""),
            service_tier=service_tier,
            root_task_id=root_task_id,
            child_id=child_id,
            estimate_fn=self.estimate_tokens,
        )
        self._active_quote = quote
        self.last_quote = quote
        self._active_ledger_reservation = None
        self._active_reservation = None

        # 1. Durable cross-process ledger reservation (if bound).
        self._active_cutover_permit = None
        if ledger is not None:
            cp = getattr(self._request_local, "cutover_prepared", None)
            self._request_local.cutover_prepared = None
            if cp and isinstance(cp, dict) and cp.get("prepared"):
                from .. import session_cutover as sc
                prep_quote = cp.get("quote")
                if (prep_quote is not None
                        and getattr(prep_quote, "bound_input_tokens", None)
                        != getattr(quote, "bound_input_tokens", None)):
                    raise sc.CutoverStaleError(
                        "rendered payload changed after cutover prepare",
                        reasons=["payload_changed"])
                # Reserve strict RunBudget BEFORE committing the cutover
                # stage/permit so a RunBudget refusal leaves routing
                # untouched with zero egress (WP-9621 F05).
                budget = self._run_budget()
                budget_token = None
                if budget is not None and budget.strict:
                    from ..session_ctx import RunBudgetError

                    prices = {
                        "input": quote.input_per_mtok,
                        "output": quote.output_per_mtok,
                        "cached": quote.cached_per_mtok,
                        "cache_write": quote.cache_write_per_mtok,
                    }
                    try:
                        budget_token = budget.reserve_call(
                            int(quote.estimated_input_tokens),
                            int(quote.max_output_tokens),
                            prices,
                        )
                    except RunBudgetError as e:
                        raise self._budget_refusal(
                            str(e), "strict_cost") from e
                def _refund_budget() -> None:
                    if budget_token is not None:
                        try:
                            budget.settle_call(budget_token, 0.0)
                        except Exception:
                            pass

                live_cfg = self.cfg
                try:
                    committed = sc.commit_attempt(
                        ledger, live_cfg, quote, cp["prepared"],
                        payload_digest_value=str(cp.get("digest") or ""),
                        payload=payload)
                except sc.CutoverPaused:
                    _refund_budget()
                    raise
                except sc.CutoverRefused as e:
                    _refund_budget()
                    raise self._budget_refusal(str(e), e.code) from e
                except sc.CutoverError:
                    _refund_budget()
                    raise
                except Exception:
                    _refund_budget()
                    raise
                self._active_ledger_reservation = str(committed["reservation_id"])
                self._active_cutover_permit = dict(committed["permit"])
                self._last_cutover_commit = committed
                self._active_reservation = budget_token
            elif self._cutover_is_active():
                from .. import session_cutover as sc
                raise sc.CutoverError(
                    "cutover_missing_prepared_decision",
                    "cutover dispatch requires a prepared attempt")
            else:
                try:
                    res_id = ledger.reserve(quote)
                except billing.StrictBudgetRefusal as e:
                    raise self._budget_refusal(str(e), e.reason_code) from e
                self._active_ledger_reservation = res_id

        # 2. Session RunBudget reservation (if bound and strict; legacy path).
        if self._active_reservation is None:
            budget = self._run_budget()
            if budget is not None and budget.strict:
                from ..session_ctx import RunBudgetError

                prices = {
                    "input": quote.input_per_mtok,
                    "output": quote.output_per_mtok,
                    "cached": quote.cached_per_mtok,
                    "cache_write": quote.cache_write_per_mtok,
                }
                try:
                    token = budget.reserve_call(
                        int(quote.estimated_input_tokens),
                        int(quote.max_output_tokens),
                        prices,
                    )
                except RunBudgetError as e:
                    # Roll back durable ledger reservation if RunBudget refused
                    # before anything was sent.
                    if ledger is not None and self._active_ledger_reservation:
                        try:
                            ledger.release_unbilled(
                                self._active_ledger_reservation,
                                reason="run_budget_refused",
                            )
                        except Exception:
                            pass
                        self._active_ledger_reservation = None
                        self._active_cutover_permit = None
                    raise self._budget_refusal(str(e), "strict_cost") from e
                self._active_reservation = token
        return quote

    def _mark_attempt_dispatched(self) -> None:
        """Record that the reserved attempt is now leaving the process.

        WP-9621: when a cutover dispatch permit is active, durable dispatch
        commitment happens atomically in ``validate_dispatch`` at the final
        wire boundary; failure to establish it is fail-closed (not tolerated).
        """
        if isinstance(self._active_cutover_permit, dict):
            if self._cutover_ledger() is None:
                err = CutoverDispatchMissing(
                    "cutover active but durable ledger unavailable before dispatch")
                err.unbilled = True
                raise err
            return
        ledger = self._billing_ledger()
        res_id = self._active_ledger_reservation
        if ledger is not None and res_id:
            try:
                ledger.mark_dispatched(res_id)
            except Exception:
                pass

    def _release_unbilled_attempt(
        self, *, reason: str = "", status_code: int | None = None
    ) -> None:
        """Release the active reservation at ``$0`` ONLY when known unbilled."""
        ledger = self._billing_ledger()
        res_id = self._active_ledger_reservation
        self._active_ledger_reservation = None
        self._active_cutover_permit = None
        if ledger is not None and res_id:
            try:
                ledger.release_unbilled(
                    res_id, reason=reason, status_code=status_code
                )
            except Exception:
                pass

        token = self._active_reservation
        self._active_reservation = None
        if token is not None:
            budget = self._run_budget()
            if budget is not None:
                try:
                    budget.settle_call(token, 0.0)
                except Exception:
                    pass

    def _retain_ambiguous_attempt(
        self, *, reason: str = "", poison: bool = False
    ) -> None:
        """Retain the worst-case upper-bound liability on an ambiguous failure."""
        ledger = self._billing_ledger()
        res_id = self._active_ledger_reservation
        self._active_ledger_reservation = None
        self._active_cutover_permit = None
        quote = self._active_quote
        if ledger is not None and res_id:
            try:
                ledger.retain_ambiguous(res_id, reason=reason, poison=poison)
            except Exception:
                pass

        # On RunBudget, DO NOT settle at $0: leave the reservation token in
        # budget._reservations so reserved_usd continues to hold the upper
        # bound against the cap, while clearing _active_reservation so a retry
        # can never release it as $0.
        token = self._active_reservation
        self._active_reservation = None
        if token is not None:
            self._ambiguous_reservations.append({
                "reservation_id": res_id or token,
                "run_budget_token": token,
                "attempt_id": getattr(quote, "attempt_id", ""),
                "upper_bound_usd": getattr(quote, "upper_bound_usd", None),
                "reason": str(reason or "ambiguous post-accept failure"),
            })

    def _handle_transport_exception(self, exc: BaseException) -> None:
        """Release at $0 iff ``exc`` is known unbilled; else retain upper bound."""
        status = getattr(exc, "status_code", None)
        unbilled = bool(getattr(exc, "unbilled", False))
        if not unbilled and status in (400, 401, 402, 403, 404, 422, 429, 502, 503, 529):
            unbilled = True
        if not unbilled and isinstance(
            exc, (CircuitOpenError, SecretConfirmationRequired)
        ):
            unbilled = True
        if unbilled and not bool(getattr(exc, "post_accept_ambiguous", False)):
            self._release_unbilled_attempt(
                reason=f"{type(exc).__name__}:{status or 'pre_send'}",
                status_code=status,
            )
        else:
            self._retain_ambiguous_attempt(
                reason=f"{type(exc).__name__}:{status or 'post_accept'}",
                poison=False,
            )

    def _reserve_call(self, messages: list[dict], max_tokens: int) -> str | None:
        """Legacy reservation entry point; delegates to :meth:`_reserve_rendered_attempt`."""
        self._reserve_rendered_attempt(
            payload=None,
            messages=messages,
            max_tokens=int(max_tokens or 0),
        )
        return self._active_reservation or self._active_ledger_reservation

    def reconcile_reservation(
        self,
        reservation_id: str | None = None,
        *,
        reason: str = "",
        unbilled: bool | None = None,
        actual_usd: float | None = None,
        status_code: int | None = None,
    ) -> dict:
        """Reconcile active or ambiguous billing reservations on failure/retry.

        - If ``actual_usd`` is known (not None), settles both ``RunBudget``
          (via ``_settle_call``) and ``BillingLedger`` with that exact cost.
        - If ``unbilled=True`` (and not metered ambiguous), releases at ``$0``.
        - For local non-metered quotes (``upper_bound_usd == 0.0`` and
          ``billing_mode != metered_api``), settles ``$0`` cleanly so retry
          loops never leak reservation tokens.
        - Otherwise (ambiguous post-accept failure on a metered API), retains
          worst-case upper-bound liability and never releases as ``$0``.
        """
        from .. import billing

        ledger = self._billing_ledger()
        budget = self._run_budget()
        quote = self._active_quote
        active_res_id = self._active_ledger_reservation
        active_budget_tok = self._active_reservation
        target_id = str(reservation_id or active_res_id or active_budget_tok or "")

        if actual_usd is not None:
            usd = max(0.0, float(actual_usd))
            reconciled = False
            if target_id and active_res_id == target_id:
                self._active_ledger_reservation = None
                if ledger is not None:
                    reconciled = ledger.reconcile_ambiguous(
                        target_id, usd, note=reason or "reconciled"
                    )
            elif ledger is not None and target_id:
                reconciled = ledger.reconcile_ambiguous(
                    target_id, usd, note=reason or "reconciled"
                )
            if active_budget_tok is not None and (
                not reservation_id or active_budget_tok == reservation_id
            ):
                self._settle_call(active_budget_tok, usd)
                reconciled = True
            else:
                remaining = []
                for item in self._ambiguous_reservations:
                    if (
                        not target_id
                        or item.get("reservation_id") == target_id
                        or item.get("run_budget_token") == target_id
                    ):
                        tok = item.get("run_budget_token")
                        if tok is not None and budget is not None:
                            self._settle_call(tok, usd)
                        reconciled = True
                    else:
                        remaining.append(item)
                self._ambiguous_reservations = remaining
            return {
                "reconciled": reconciled,
                "reservation_id": target_id,
                "outcome": "settled",
                "actual_usd": usd,
                "retained_liability_usd": 0.0,
                "reason": str(reason or "reconciled"),
            }

        billing_mode = (
            getattr(quote, "billing_mode", None)
            or billing.resolve_billing_mode(self.cfg)
        )
        upper_bound = getattr(quote, "upper_bound_usd", None)
        is_zero_local = (
            billing_mode != billing.BILLING_METERED_API
            and (upper_bound is None or float(upper_bound) == 0.0)
        )

        if unbilled is True:
            if active_res_id is not None or active_budget_tok is not None:
                self._release_unbilled_attempt(
                    reason=reason or "reconciled_unbilled",
                    status_code=status_code,
                )
                return {
                    "reconciled": True,
                    "reservation_id": target_id,
                    "outcome": "released_unbilled",
                    "actual_usd": 0.0,
                    "retained_liability_usd": 0.0,
                    "reason": str(reason or "reconciled_unbilled"),
                }
            if is_zero_local and self._ambiguous_reservations:
                item = self._ambiguous_reservations.pop()
                rid = item.get("reservation_id")
                tok = item.get("run_budget_token")
                if ledger is not None and rid:
                    try:
                        ledger.reconcile_ambiguous(
                            str(rid), 0.0, note=reason or "local_reconciled"
                        )
                    except Exception:
                        pass
                if tok is not None:
                    self._settle_call(tok, 0.0)
                return {
                    "reconciled": True,
                    "reservation_id": str(rid or target_id),
                    "outcome": "released_unbilled",
                    "actual_usd": 0.0,
                    "retained_liability_usd": 0.0,
                    "reason": str(reason or "local_reconciled"),
                }
            return {
                "reconciled": False,
                "reservation_id": target_id,
                "outcome": "noop",
                "actual_usd": 0.0,
                "retained_liability_usd": 0.0,
                "reason": str(reason or "noop"),
            }

        if is_zero_local and unbilled is not False:
            if active_res_id is not None or active_budget_tok is not None:
                self._release_unbilled_attempt(
                    reason=reason or "local_reconciled",
                    status_code=status_code,
                )
                return {
                    "reconciled": True,
                    "reservation_id": target_id,
                    "outcome": "released_unbilled",
                    "actual_usd": 0.0,
                    "retained_liability_usd": 0.0,
                    "reason": str(reason or "local_reconciled"),
                }
            if self._ambiguous_reservations:
                item = self._ambiguous_reservations.pop()
                rid = item.get("reservation_id")
                tok = item.get("run_budget_token")
                if ledger is not None and rid:
                    try:
                        ledger.reconcile_ambiguous(
                            str(rid), 0.0, note=reason or "local_reconciled"
                        )
                    except Exception:
                        pass
                if tok is not None:
                    self._settle_call(tok, 0.0)
                return {
                    "reconciled": True,
                    "reservation_id": str(rid or target_id),
                    "outcome": "released_unbilled",
                    "actual_usd": 0.0,
                    "retained_liability_usd": 0.0,
                    "reason": str(reason or "local_reconciled"),
                }

        if active_res_id is not None or active_budget_tok is not None:
            self._retain_ambiguous_attempt(
                reason=reason or "ambiguous_reconciled",
                poison=False,
            )
            return {
                "reconciled": True,
                "reservation_id": target_id,
                "outcome": "ambiguous_retained",
                "actual_usd": None,
                "retained_liability_usd": float(upper_bound or 0.0),
                "reason": str(reason or "ambiguous_reconciled"),
            }
        if self._ambiguous_reservations:
            latest = self._ambiguous_reservations[-1]
            return {
                "reconciled": True,
                "reservation_id": str(latest.get("reservation_id") or target_id),
                "outcome": "ambiguous_retained",
                "actual_usd": None,
                "retained_liability_usd": float(latest.get("upper_bound_usd") or 0.0),
                "reason": str(latest.get("reason") or reason or "ambiguous_retained"),
            }
        return {
            "reconciled": False,
            "reservation_id": target_id,
            "outcome": "noop",
            "actual_usd": None,
            "retained_liability_usd": 0.0,
            "reason": str(reason or "noop"),
        }

    def _settle_call(self, token, actual_usd=None) -> None:
        """Settle a reservation on :class:`session_ctx.RunBudget`.

        Two spellings are accepted:
          * ``_settle_call(token, actual_usd)`` -- settle a specific
            reservation token (``actual_usd=None`` means "unknown").
          * ``_settle_call(actual_usd)`` -- the legacy spelling, settling the
            current thread's active reservation with that cost.

        On a strict budget an unknown reservation or unknown usage poisons it
        (refusing to keep running a strict cap on estimates); the caller-facing
        error is :class:`BudgetExceeded`.
        """
        budget = self._run_budget()
        if isinstance(token, str):
            token_id = token
            usd = actual_usd
            if self._active_reservation == token_id:
                self._active_reservation = None
            if budget is None or token_id is None:
                return
        else:
            # Legacy spelling: `token` is actually the USD amount.
            token_id = self._active_reservation
            self._active_reservation = None
            usd = token
            if budget is None or token_id is None:
                return
        from ..session_ctx import RunBudgetError
        try:
            budget.settle_call(token_id, usd)
        except RunBudgetError as e:
            raise self._budget_refusal(str(e), "strict_cost") from e

    def _call_prices(self) -> tuple[float, float, float, float]:
        """Resolve USD-per-million-token prices for the call being accounted.

        Returns ``(input, output, cached, cache_write)`` using scoped
        :func:`billing.resolve_rates` (never leaking parent profile prices onto
        a different helper/routed wire model). Unknown prices return ``0.0``
        here for legacy float callers; strict accounting reads ``Quote`` where
        unknown is ``None`` and explicit zero is ``0.0``.
        """
        from .. import billing

        wire_model = str(self._routed_wire_model(self.last_cost_route) or "")
        rates = billing.resolve_rates(self.cfg, wire_model=wire_model)
        return (
            float(rates.input_per_mtok or 0.0),
            float(rates.output_per_mtok or 0.0),
            float(rates.cached_per_mtok or 0.0),
            float(rates.cache_write_per_mtok or 0.0),
        )

    def _recorded_thinking_level(self) -> str:
        """The canonical thinking level the call being accounted for asked for.

        ``last_thinking_level`` is only populated by the OpenAI-compatible
        transport; native Anthropic/Gemini calls leave it stale, so resolve
        the level from the per-call override, the config and the inline effort
        (L2: every `call` event must be auditable)."""
        try:
            level = resolve_requested_thinking_level(
                self.cfg,
                thinking_level=getattr(self, "_call_thinking_level", None),
                disable_thinking=getattr(self, "_call_disable_thinking", None),
                inline_effort=self.inline_effort)
        except Exception:
            return ""
        return str(level or "")

    def _account(self, usage: dict, timings: dict | None, seconds: float,
                 prompt_est: int, out_text: str = "") -> dict:
        """Fold one response's usage into the stats; returns the call record
        handed to `on_call`."""
        from .. import billing

        usage = usage or {}
        try:
            self.cache_metrics = self.context_manager.record_cache_metrics(usage)
        except Exception:
            pass
        out_tokens_est = self.estimate_tokens(out_text) if out_text else 0
        quote = self._active_quote
        if quote is None:
            wire_model = str(self._routed_wire_model(self.last_cost_route) or "")
            quote = billing.quote_attempt(
                self.cfg,
                payload=None,
                messages=None,
                max_tokens=0,
                wire_model=wire_model,
                estimate_fn=self.estimate_tokens,
            )
            self.last_quote = quote
        # If actual reported prompt tokens crossed a long-context tier
        # threshold that the pre-send estimate missed, requote at actual tier!
        _, _pt_val = billing.usage_component_field(
            usage, "prompt_tokens", "input_tokens")
        reported_prompt_raw = _pt_val if _pt_val is not None else 0
        if reported_prompt_raw > 0:
            actual_rates = billing.resolve_rates(
                self.cfg,
                wire_model=quote.model,
                endpoint=quote.endpoint,
                prompt_tokens=reported_prompt_raw,
            )
            if actual_rates.context_tier != quote.context_tier:
                quote = billing.Quote(
                    **{
                        **quote.to_dict(),
                        "context_tier": actual_rates.context_tier,
                        "input_per_mtok": actual_rates.input_per_mtok,
                        "output_per_mtok": actual_rates.output_per_mtok,
                        "cached_per_mtok": actual_rates.cached_per_mtok,
                        "cache_write_per_mtok": actual_rates.cache_write_per_mtok,
                    }
                )
                self._active_quote = quote
                self.last_quote = quote

        attempt_cost = billing.compute_actual_cost(
            quote,
            usage,
            prompt_est=prompt_est,
            out_tokens_est=out_tokens_est,
            timings=timings,
        )
        pt = attempt_cost.prompt_tokens
        ct = attempt_cost.completion_tokens
        reported_prompt = reported_prompt_raw
        try:
            total_raw = int(usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            total_raw = 0
        # WP-9619 F05: malformed/negative totals can now propagate from the
        # transport normalizers; legacy stats never book a negative total.
        if total_raw < 0:
            total_raw = 0
        total = total_raw or (pt + ct)
        reasoning = attempt_cost.reasoning_tokens
        cached = attempt_cost.cached_tokens
        written = attempt_cost.cache_write_tokens
        fresh = int(getattr(attempt_cost, "fresh_input_tokens", 0) or 0)
        cache_hit_pct = (
            round(cached / (cached + fresh) * 100, 2)
            if (cached + fresh) > 0 else 0.0
        )
        context_window = int(self.context_tokens or 0)
        context_fill_pct = (
            round(pt / context_window * 100, 2)
            if context_window > 0 else 0.0
        )
        # Advisory/legacy stats show actual_usd when known, else estimated_usd
        # (with `estimated=True` clearly flagged on the record).
        cost = (
            float(attempt_cost.actual_usd)
            if attempt_cost.actual_usd is not None
            else float(attempt_cost.estimated_usd or 0.0)
        )
        site = self.site or "call"
        # Speed: the server's own measurement when it reports one (llama.cpp
        # `timings`); otherwise decode speed is completion tokens over the time
        # AFTER first token, so a slow prefill never deflates decode tok/s.
        reported_prefill = float((timings or {}).get("prompt_per_second") or 0.0)
        reported_decode = float((timings or {}).get("predicted_per_second") or 0.0)
        self.last_timings = dict(timings or {})
        self._observe_kv_timings(timings)
        ttft = 0.0
        started = float(getattr(self, "request_started_at", 0.0) or 0.0)
        first = getattr(self, "first_token_at", None)
        if first is not None and started:
            ttft = max(0.0, float(first) - float(started))
        prefill_speed = reported_prefill
        if not prefill_speed and ttft > 0 and pt > 0:
            prefill_speed = pt / ttft
        decode_seconds = max(float(seconds or 0.0) - ttft, 0.0)
        decode_speed = reported_decode
        if not decode_speed and decode_seconds > 0 and ct > 0:
            decode_speed = ct / decode_seconds
        elif not decode_speed:
            decode_speed = ct / float(seconds or 0.0) if seconds else 0.0
        # Speculative-decoding acceptance telemetry: llama.cpp reports how many
        # draft tokens it proposed (draft_n) and how many the target accepted
        # (draft_n_accepted). Fold those into a typed event, best-effort.
        try:
            draft_n = _positive_int((timings or {}).get("draft_n")) or 0
            draft_accepted = _positive_int(
                (timings or {}).get("draft_n_accepted")) or 0
            if draft_n > 0:
                from .. import inference_opt
                inference_opt.record_speculative_acceptance(
                    draft_accepted, draft_n,
                    event_bus=lambda kind, **fields:
                    self._emit_event(kind, **fields))
        except Exception:
            pass
        usage_status = str(
            getattr(attempt_cost, "usage_status", "")
            or ("complete" if attempt_cost.usage_reported else "missing")
        )
        usage_complete = bool(
            getattr(attempt_cost, "usage_complete", attempt_cost.usage_reported)
        )
        missing_usage_components = list(
            getattr(attempt_cost, "missing_usage_components", ()) or ()
        )
        prompt_tokens_estimated = bool(
            getattr(attempt_cost, "prompt_tokens_estimated", False)
        )
        completion_tokens_estimated = bool(
            getattr(attempt_cost, "completion_tokens_estimated", False)
        )
        with self._stats_lock:      # summaries may run on several threads
            self.stats["prompt_tokens"] += pt
            self.stats["completion_tokens"] += ct
            self.stats["total_tokens"] += total
            self.stats["reasoning_tokens"] += reasoning
            self.stats["cached_tokens"] += cached
            self.stats["cache_write_tokens"] += written
            self.stats["fresh_input_tokens"] += fresh
            # WP-9619: provider-reported totals stay distinct from derived
            # component sums; a total-only response never fills components.
            self.stats["provider_total_tokens"] += (
                int(getattr(attempt_cost, "provider_total_tokens", 0) or 0))
            self.stats["seconds"] += seconds
            self.stats["cost"] += cost
            if usage_status == "complete":
                self.stats["usage_complete_calls"] = (
                    int(self.stats.get("usage_complete_calls", 0)) + 1)
            elif usage_status == "partial":
                self.stats["usage_partial_calls"] = (
                    int(self.stats.get("usage_partial_calls", 0)) + 1)
            else:
                self.stats["usage_missing_calls"] = (
                    int(self.stats.get("usage_missing_calls", 0)) + 1)
            if prompt_tokens_estimated:
                self.stats["prompt_tokens_estimated"] = (
                    int(self.stats.get("prompt_tokens_estimated", 0)) + 1)
            if completion_tokens_estimated:
                self.stats["completion_tokens_estimated"] = (
                    int(self.stats.get("completion_tokens_estimated", 0)) + 1)
            # per-call telemetry for the footer/ribbon: the last call's
            # tokens and generation speed (estimates included, so a server
            # that reports no usage still moves the needle).
            self.last_prompt_tokens = pt
            self.last_completion_tokens = ct
            self.last_total_tokens = total
            self.last_reasoning_tokens = reasoning
            self.last_cached_tokens = cached
            self.last_cache_write_tokens = written
            self.last_fresh_input_tokens = fresh
            self.last_elapsed_s = float(seconds or 0.0)
            self.last_tok_per_s = decode_speed if decode_speed > 0 else (
                ct / seconds if seconds > 0 else 0.0)
            self.last_ttft_s = ttft
            self.last_prefill_tok_per_s = prefill_speed
            self.last_decode_tok_per_s = decode_speed
            if cached > 0:
                # A cache read means the provider's prefix window is warm now.
                self.last_cache_hit_at = time.time()
            row = self.stats["by_site"].setdefault(
                site, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                       "cached_tokens": 0, "cache_write_tokens": 0,
                       "reasoning_tokens": 0, "fresh_input_tokens": 0,
                       "cost": 0.0})
            row["calls"] += 1
            row["prompt_tokens"] += pt
            row["completion_tokens"] += ct
            row["cached_tokens"] += cached
            row["cache_write_tokens"] += written
            row["reasoning_tokens"] += reasoning
            row["fresh_input_tokens"] += fresh
            row["cost"] = float(row.get("cost", 0.0) or 0.0) + cost
        # WP-8106: mark whether this call went to a hosted (remote) endpoint so
        # the run summary can report hosted_calls (0 for a local-only run).
        try:
            from ..config import is_hosted as _cfg_is_hosted
            _hosted_call = bool(_cfg_is_hosted(self.cfg))
        except Exception:
            _hosted_call = False
        # WP-9619 F13: stream observation tracking (provisional vs
        # duplicate final vs delta) for streamed replies; consumed once so
        # buffered calls never inherit a stale stream view.
        stream_tracking = getattr(self, "last_stream_usage_tracking", None)
        self.last_stream_usage_tracking = None
        record = {"site": site, "prompt_tokens": pt, "completion_tokens": ct,
                  "total_tokens": total, "reasoning_tokens": reasoning,
                  "cached_tokens": cached, "cache_write_tokens": written,
                  "fresh_input_tokens": fresh,
                  "cache_hit_pct": cache_hit_pct,
                  "context_tokens": pt,
                  "context_window": context_window,
                  "context_fill_pct": context_fill_pct,
                  "seconds": round(seconds, 3),
                  "tok_per_sec": round(self.last_tok_per_s, 1),
                  "tok_per_s": round(self.last_tok_per_s, 1),
                  "ttft_s": round(ttft, 3),
                  "prefill_tok_per_sec": round(prefill_speed, 1),
                  "decode_tok_per_sec": round(decode_speed, 1),
                  "cost": round(cost, 6), "model": quote.model or self.cfg.model,
                  "provider": self.provider_label(),
                  "hosted": _hosted_call,
                  "billing_mode": quote.billing_mode,
                  "price_status": quote.price_status,
                  "rate_source": quote.rate_source,
                  "context_tier": quote.context_tier,
                  "usage_reported": attempt_cost.usage_reported,
                  "estimated": attempt_cost.is_estimated,
                  "usage_complete": usage_complete,
                  "usage_status": usage_status,
                  "missing_usage_components": missing_usage_components,
                  "prompt_tokens_estimated": prompt_tokens_estimated,
                  "completion_tokens_estimated": completion_tokens_estimated,
                  # WP-9619 evidence tracing: provider totals and the
                  # normalized-evidence status stay visible on every record.
                  "provider_total_tokens": (
                      getattr(attempt_cost, "provider_total_tokens", None)),
                  "usage_evidence_status": (
                      (getattr(attempt_cost, "usage_evidence", None) or {})
                      .get("status", "")),
                  "stream_usage_tracking": stream_tracking,
                  "root_task_id": quote.root_task_id,
                  "child_id": quote.child_id,
                  "attempt_id": quote.attempt_id,
                  "request_id": quote.request_id,
                  "thinking_level": self._recorded_thinking_level(),
                  "finish": self.last_finish_reason}
        try:
            from .. import prompt_inspect
            # Only a provider-reported input count is exact; the estimate
            # fallback above must stay labelled as an estimate.
            if _pt_val is not None:
                prompt_inspect.note_exact_usage(reported_prompt)
        except Exception:
            pass
        try:
            from .. import events
            events.note_call(record)
        except Exception:
            pass          # run aggregation is best-effort
        try:
            from .. import session_ctx
            sess = session_ctx.current_session()
            if sess is not None and sess.budget_ledger is not None:
                sess.budget_ledger.record(cost_usd=cost, tokens=total)
        except Exception:
            pass          # session budget tracking is best-effort
        cb = self.on_call
        if cb is not None:
            try:
                cb(record)
            except Exception:
                pass          # telemetry must never break a call
        # Durable BillingLedger settlement (if bound).
        ledger = self._billing_ledger()
        ledger_res_id = self._active_ledger_reservation
        self._active_ledger_reservation = None
        self._active_cutover_permit = None
        ledger_err: Exception | None = None
        if ledger is not None and ledger_res_id:
            try:
                ledger.settle(
                    ledger_res_id,
                    attempt_cost,
                    seconds=seconds,
                    site=site,
                    finish_reason=self.last_finish_reason,
                    # WP-9619 F07: persist the quote actually in force at
                    # settlement (post-requote tier when the reported prompt
                    # crossed a long-context threshold) instead of the stale
                    # pre-send reservation quote.
                    effective_quote=quote.to_dict(),
                )
            except billing.StrictBudgetRefusal as e:
                ledger_err = self._budget_refusal(str(e), e.reason_code)
        # Strict RunBudget settlement: settle the reserved maximum with the
        # actual cost when the server reported real usage; a response without
        # usage settles as unknown and (strict) refuses rather than estimating.
        if self._active_reservation is not None:
            budget = self._run_budget()
            if budget is not None and budget.strict:
                settle_usd = (
                    attempt_cost.actual_usd
                    if (attempt_cost.usage_reported or quote.billing_mode != billing.BILLING_METERED_API)
                    else None
                )
                self._settle_call(self._active_reservation, settle_usd)
                try:
                    from .. import events as events_mod
                    events_mod.note_budget(
                        self._outbound_root(), self.cfg, budget.snapshot())
                except Exception:
                    pass
            else:
                self._active_reservation = None
        self._active_quote = None
        if ledger_err is not None:
            raise ledger_err
        return record

    def _retry_echo_safe(self, messages: list[dict], raw: str) -> bool:
        """Whether echoing a failed/truncated draft back as an assistant turn
        leaves a healthy completion window for the retry.

        A huge truncated draft (a whole file, an interface schema's `code`
        payload) must not be re-sent: it starves the completion window and
        forces the retry to cut at the same place again (CLI-01)."""
        window = int(getattr(self.cfg, "context_tokens", 0) or 0)
        if window <= 0:
            return True          # no window configured: keep the old behaviour
        prompt = estimate_messages(messages, self.estimate_tokens)
        remaining = window - prompt
        if remaining <= 0:
            return False
        return self.estimate_tokens(raw) <= max(
            1, int(remaining * _RETRY_ECHO_MAX_FRACTION))

    def chat_json(self, messages: list[dict], schema: dict, max_tokens: int,
                  disable_thinking: bool | None = None,
                  deadline: float | None = None) -> dict:
        """Send a grammar-constrained chat request and return the parsed
        JSON object.

        The common failure is not malformed output but a reply cut off at
        max_tokens, so a truncated attempt retries with a larger budget (see
        `_schema_has_big_fields` for when it does not), or salvages the
        complete prefix of the object.

        `deadline` (a `time.monotonic()` value) is the run's wall-clock time
        budget: once it has passed, no further attempt starts and an
        LLMError reports the expired budget. The call in flight is never
        killed -- the gate sits between attempts, like the auto loop's cap.
        """
        retries = 2
        budget = max_tokens
        # Set when a truncated reply was salvaged; `truncated_field` names the
        # schema field the cut landed in ("" = nothing cut, or benign) so
        # agent.gather can refuse to dispatch a step whose payload was cut.
        self.step_truncated = False
        self.truncated_field = ""
        # Cuts of an answer-style schema; after the second, accept the salvage.
        step_cut = 0
        # One re-ask per call with an explicit no-reasoning instruction for
        # "whole budget spent on a preamble, no JSON at all".
        trunc_nudged = False
        # Ceiling for budget escalation, derived from the caller's config.
        from ..config import is_hosted
        if is_hosted(self.cfg):
            # Hosted APIs have a provider-side output ceiling (~8k tokens on
            # deepseek-chat) that escalation cannot beat; honour it when known.
            mot = int(getattr(self.cfg, "max_output_tokens", 0) or 0)
            if mot > 0:
                cap = max(mot, max_tokens)
            else:
                cap = max(65536, self.cfg.max_tokens_answer,
                          self.cfg.max_tokens_step * 8, max_tokens * 8)
        else:
            # Never escalate past what the context window can hold.
            usable = self.cfg.context_tokens - self.cfg.reserve_tokens
            cap = min(max(2048, self.cfg.reserve_tokens,
                          self.cfg.max_tokens_answer, max_tokens * 4),
                      max(usable, max_tokens))
        cap = max(cap, max_tokens)
        for attempt in range(retries + 1):
            if deadline is not None and time.monotonic() >= deadline:
                raise BudgetExhausted(
                    "budget_exhausted: the resolved time budget "
                    "(--max-minutes / max_task_seconds) expired before this "
                    "JSON call could be retried; stopping instead of spending "
                    "more minutes on re-asks.")
            raw = self.chat(messages, max_tokens=budget, schema=schema,
                            stream=False, disable_thinking=disable_thinking)
            truncated = self.last_finish_reason == "length"
            text = raw.strip()
            if text.startswith("```"):
                text = text.strip("`")
                text = text.split("\n", 1)[-1] if "\n" in text else text
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                # Salvage a JSON object surrounded by prose. Scan every '{'
                # with raw_decode (thinking models emit several candidate
                # objects first); requiring an "action"/"edits" key keeps a
                # stray {"note": ...} from being taken for the reply.
                dec = json.JSONDecoder()
                start = 0
                while True:
                    i = text.find("{", start)
                    if i == -1:
                        break
                    try:
                        obj, _end = dec.raw_decode(text[i:])
                    except json.JSONDecodeError:
                        start = i + 1
                        continue
                    if isinstance(obj, dict) and ("action" in obj or "edits" in obj):
                        if i > 0 or _end + i < len(text):
                            print("[prose around JSON; salvaged the object]",
                                  file=sys.stderr)
                        return obj
                    start = i + 1
                i, j = text.find("{"), text.rfind("}")
                if i != -1 and j > i:
                    frag = text[i : j + 1]
                    try:
                        return json.loads(frag)
                    except json.JSONDecodeError:
                        pass
                    # Some servers (DeepSeek in json_object mode) emit
                    # single-quoted Python dicts. Convert only when the
                    # fragment has no double quotes, so apostrophes inside
                    # real strings are not mangled.
                    if '"' not in frag and "'" in frag:
                        cand = frag.replace("'", '"')
                        try:
                            obj = json.loads(cand)
                        except json.JSONDecodeError:
                            obj = None
                        if isinstance(obj, dict) and obj:
                            print("[reply was a single-quoted dict; "
                                  "converted to JSON]", file=sys.stderr)
                            return obj
                if truncated:
                    patched = repair_truncated_json(text)
                    if patched:
                        try:
                            obj = json.loads(patched)
                        except json.JSONDecodeError:
                            obj = None
                        # Only trust it if the part that matters survived.
                        if isinstance(obj, dict) and obj.get("action"):
                            if not self._schema_has_big_fields(schema):
                                # By default args precede 'reasoning', so a
                                # cut usually lands in the essay. A long
                                # `pattern` or `content` can also be cut (and,
                                # reasoning-first, any arg); record which
                                # field so agent.gather can refuse it.
                                self.truncated_field = _cut_field(text, obj,
                                                                  schema)
                                print("[reply was cut off; recovered the "
                                      "action from the partial reply]",
                                      file=sys.stderr)
                                self.step_truncated = True
                                return obj
                            # Answer-style schema: the salvage is partial, so
                            # do not act on half a file; escalate instead.
                            step_cut += 1
                            if step_cut >= 2:
                                print("[reply was cut off mid-content; last "
                                      "attempt will be salvaged whole]",
                                      file=sys.stderr)
                                self.step_truncated = True
                                self.truncated_field = _cut_field(text, obj,
                                                                  schema)
                                return obj
                if truncated:
                    # Step schemas: the reply died before any usable action,
                    # so a bigger budget cannot help. Re-ask once with a
                    # no-reasoning nudge, then fail.
                    if not self._schema_has_big_fields(schema):
                        if not trunc_nudged and attempt < retries:
                            trunc_nudged = True
                            print("[reply was cut off before any JSON was "
                                  "emitted; re-asking with a no-reasoning "
                                  "nudge]", file=sys.stderr)
                            if self._retry_echo_safe(messages, raw):
                                messages = messages + [
                                    {"role": "assistant", "content": raw},
                                    {"role": "user", "content":
                                        "Your previous reply was cut off by the "
                                        "output token limit before you emitted "
                                        "the JSON object. Do not think or explain: "
                                        "output the JSON object itself now, with "
                                        "'reasoning' kept under 10 words."},
                                ]
                            else:
                                # The truncated draft is too large to re-send:
                                # drop it and ask cleanly so the completion
                                # window is not starved (CLI-01).
                                print(f"[dropping the {self.estimate_tokens(raw):,}-"
                                      "token truncated draft from the retry "
                                      "prompt]", file=sys.stderr)
                                messages = messages + [
                                    {"role": "user", "content":
                                        "Your previous reply was cut off by the "
                                        "output token limit before you emitted "
                                        "the JSON object (the truncated draft was "
                                        "discarded to preserve the completion "
                                        "window). Do not think or explain: output "
                                        "the JSON object itself now, with "
                                        "'reasoning' kept under 10 words."},
                                ]
                            continue
                        break   # fall through to the informative error below
                    nxt = min(budget * 2, cap)
                    if nxt > budget:
                        budget = nxt
                        print(f"[reply was cut off at the token limit; retrying "
                              f"with max_tokens={budget}] ", file=sys.stderr)
                    else:
                        print(f"[reply was cut off at the token limit and "
                              f"max_tokens is already at the ceiling "
                              f"({budget}); the answer will be salvaged from "
                              f"what survived]",
                              file=sys.stderr)
                    continue
                if self._retry_echo_safe(messages, raw):
                    messages = messages + [
                        {"role": "assistant", "content": raw},
                        {"role": "user", "content": "That was not valid JSON. Reply with "
                                                    "the JSON object only, and keep "
                                                    "'reasoning' under 15 words."},
                    ]
                else:
                    # The failed draft is too large to re-send (CLI-01): drop
                    # it and re-ask cleanly so the completion window survives.
                    messages = messages + [
                        {"role": "user", "content":
                            "Your previous reply was not valid JSON and was "
                            "discarded (too large to re-send). Reply with the "
                            "JSON object only, and keep 'reasoning' under 15 "
                            "words."},
                    ]
        # A cut-off last attempt, not a grammar failure, is what went wrong.
        if self.last_finish_reason == "length":
            raise LLMError(
                f"The model kept running past the token limit before finishing its "
                f"JSON (tried up to max_tokens={budget}, ceiling {cap}).\n"
                "  A reasoning (Qwen3/DeepSeek-R1) model spends this budget on its\n"
                "  <think> block before emitting any JSON -- the usual fix is a\n"
                "  larger budget, or disabling thinking so it writes JSON right away.\n"
                "  Raise the budget for THIS call in your active profile:\n"
                "    max_tokens_plan  (pedacito new planning)\n"
                "    max_tokens_step  (gather-loop tool calls)\n"
                "    max_tokens_answer (the final answer / edit reply)\n"
                "  ...and/or set disable_thinking = true. The retry ceiling follows\n"
                "  reserve_tokens / max_tokens_answer, it is not a fixed limit.\n"
                "  NOTE for hosted APIs (DeepSeek/OpenAI): their per-message OUTPUT\n"
                "  cap (~8k tokens on deepseek-chat) is provider-side and cannot be\n"
                "  raised from here -- keep max_tokens_step at/below it and let the\n"
                "  chunked-write protocol split big files across turns instead.\n"
                f"  Last partial reply: {raw[-160:]}")
        raise LLMError(
            f"Model would not produce valid JSON after {retries + 1} tries.\n"
            "  If this is a hosted OpenAI-compatible API (DeepSeek, OpenAI, "
            "...), set\n"
            "  json_mode = \"object\" under [server] -- hosted APIs reject "
            "json_schema.\n"
            "  If it's a local server, the runtime may be ignoring the JSON "
            "schema\n"
            "  (common with MLX builds; llama.cpp/GGUF supports it).\n"
            f"  Last reply: {raw[:300]}")
