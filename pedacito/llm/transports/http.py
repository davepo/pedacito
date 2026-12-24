"""Low-level HTTP POST + shared error taxonomy for every transport."""
from __future__ import annotations

import json
import sys
import time

from ..diagnostics import (
    CONNECT_HELP,
    LOAD_HELP,
    _LOAD_FAILED,
    _LOADING,
    _TEMPLATE_HINTS,
    _VISION_UNSUPPORTED_HINTS,
    _close,
    _oom_hint,
    _real_post,
)
from ..errors import (
    BudgetExhausted,
    ContextOverflowError,
    LLMError,
    ModelLoadError,
    RunCancelledError,
    TemplateError,
    _Transient,
)
from ..routing import _is_local_server, requests
from ..streaming import _STREAM_LIVE_BUFFER, raw_retry_after

_HOSTED_TRANSIENT_STATUSES = (408, 429, 500, 502, 503, 504, 529)
_NON_RETRYABLE_STATUSES = (400, 401, 403, 404, 422)

_HARD_QUOTA_CODES = frozenset({
    "insufficient_quota",
    "insufficient_credits",
    "credit_balance_too_low",
    "billing_hard_limit_reached",
    "billing_not_active",
    "account_deactivated",
    "account_suspended",
})

_HARD_QUOTA_PHRASES = (
    "insufficient_quota",
    "insufficient quota",
    "insufficient_credits",
    "insufficient credits",
    "insufficient credit",
    "insufficient balance",
    "insufficient_balance",
    "credit balance is too low",
    "your credit balance is too low",
    "out of credits",
    "no credits remaining",
    "billing_hard_limit",
    "billing hard limit",
    "hard limit reached",
    "monthly spend limit",
    "spending limit reached",
    "payment required",
    "account deactivated",
    "account suspended",
)

_SOFT_RATE_CODES = frozenset({
    "rate_limit_exceeded",
    "rate_limit_error",
    "tokens_exceeded",
    "requests_exceeded",
    "overloaded_error",
})


class CutoverDispatchMissing(RuntimeError):
    """Fail-closed cutover dispatch identity/wire recording error."""


def _classify_error(err: LLMError, *, status_code: int | None = None,
                    retryable: bool = False, hard_quota: bool = False,
                    retry_after_s: float | None = None,
                    tokens_committed: bool | None = None,
                    unbilled: bool | None = None,
                    post_accept_ambiguous: bool | None = None) -> LLMError:
    """Attach uniform retry/quota/status/billing metadata onto an LLMError instance."""
    err.status_code = status_code
    err.retryable = bool(retryable)
    err.hard_quota = bool(hard_quota)
    err.retry_after_s = retry_after_s
    if tokens_committed is not None:
        err.tokens_committed = bool(tokens_committed)
    if unbilled is not None:
        err.unbilled = bool(unbilled)
    if post_accept_ambiguous is not None:
        err.post_accept_ambiguous = bool(post_accept_ambiguous)
    return err


def _is_pre_connect_error(exc: BaseException) -> bool:
    """True when a transport exception failed *before* request bytes could be
    accepted by the remote server (DNS, connection refused, connect timeout,
    TLS handshake). Post-accept disconnects (RemoteDisconnected,
    ConnectionResetError, BrokenPipeError, ChunkedEncodingError, ReadTimeout)
    return False so strict reservations retain upper-bound liability."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        name = type(cur).__name__
        text = str(cur).lower()
        if any(
            marker in name or marker in text
            for marker in (
                "remotedisconnected",
                "connectionreset",
                "brokenpipe",
                "chunkedencoding",
                "incompleteread",
                "readtimeout",
                "remote end closed connection",
                "connection aborted",
            )
        ):
            return False
        if any(
            marker in name or marker in text
            for marker in (
                "connectionrefused",
                "connecttimeout",
                "nameresolution",
                "newconnectionerror",
                "gaierror",
                "sslerror",
                "failed to establish a new connection",
                "connection refused",
            )
        ):
            return True
        nxt = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
        if nxt is None and getattr(cur, "args", None):
            for a in cur.args:
                if isinstance(a, BaseException):
                    nxt = a
                    break
        cur = nxt
    return False


def _is_hosted_endpoint(cfg) -> bool:
    """True when `cfg` targets a hosted provider (remote URL or explicit
    non-local provider label such as in loopback test fixtures)."""
    if not _is_local_server(cfg):
        return True
    provider = str(getattr(cfg, "provider", "") or "").strip().lower()
    if not provider:
        return False
    try:
        from ... import providers as providers_mod
        return not providers_mod.is_local_runtime_label(provider)
    except Exception:
        return False


def _is_hard_quota_error(status_code: int, body: str,
                         *, retry_after: float | None = None) -> bool:
    """True when an HTTP error reflects exhausted credit or hard quota rather
    than a temporary rate-limit cooldown."""
    if status_code == 402:
        return True
    if status_code not in (400, 403, 429):
        return False
    low = (body or "").lower()
    err_code = ""
    err_type = ""
    if low.lstrip().startswith("{"):
        try:
            parsed = json.loads(body)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
            err_code = str(err_obj.get("code") or "").strip().lower()
            err_type = str(err_obj.get("type") or "").strip().lower()
    if err_code in _HARD_QUOTA_CODES or err_type in _HARD_QUOTA_CODES:
        return True
    if any(phrase in low for phrase in _HARD_QUOTA_PHRASES):
        return True
    if err_code in _SOFT_RATE_CODES or err_type in _SOFT_RATE_CODES:
        return False
    if retry_after is None and status_code == 429 and any(
            phrase in low for phrase in (
                "exceeded your current quota",
                "quota exceeded",
                "quota exhausted",
                "limit: 0",
                "daily limit",
            )):
        return True
    return False


class _NativeStreamProxy:
    """Lightweight response wrapper that notes tool-call SSE lines while
    forwarding `iter_lines()`, `close()`, and attributes unchanged."""

    def __init__(self, resp, on_tool_line):
        self._resp = resp
        self._on_tool_line = on_tool_line

    def iter_lines(self, *args, **kwargs):
        for raw in self._resp.iter_lines(*args, **kwargs):
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
            if text.startswith("data:") and (
                '"functionCall"' in text
                or '"response.function_call_arguments.delta"' in text
                or ('"response.output_item.added"' in text and '"function_call"' in text)
            ):
                self._on_tool_line()
            yield raw

    def close(self):
        return self._resp.close()

    def __getattr__(self, name):
        return getattr(self._resp, name)


def _timeout_with_hint(err: LLMError) -> LLMError:
    """Append the two supported timeout knobs to a plain request timeout."""
    if isinstance(err, BudgetExhausted):
        return err
    hint = ("\n  - Raise `timeout` in your config, or set "
            "PEDACITO_TIMEOUT=<seconds> for this shell, then retry.")
    if "PEDACITO_TIMEOUT" in str(err):
        return err
    wrapped = LLMError(f"{err}{hint}")
    for attr in ("retryable", "hard_quota", "non_replayable",
                 "status_code", "tokens_committed", "unbilled",
                 "post_accept_ambiguous"):
        if hasattr(err, attr):
            try:
                setattr(wrapped, attr, getattr(err, attr))
            except Exception:
                pass
    return wrapped


def _auth_hint(cfg) -> str:
    """Actionable credential guidance naming api_key_env / the keyring."""
    env = str(getattr(cfg, "api_key_env", "") or "").strip()
    if env:
        return (f"  - api_key_env = \"{env}\": export {env}=<key> for this "
                "shell, or store it in the OS keyring with "
                "`pdc config --keys`")
    return ("  - No api_key_env is configured: add api_key_env to the "
            "profile, or store the key in the OS keyring with "
            "`pdc config --keys` (plaintext api_key is discouraged)")


class _HttpTransportMixin:
    """``requests.post`` through the client's pooled session, plus the status
    code -> LLMError taxonomy shared by the OpenAI-compatible, Anthropic and
    native-provider POST paths."""

    def _dispatch_post(self, url: str, **kw):
        """All completion sends, including pooled-connection replays."""
        self._validate_dispatch(kw["json"])
        # WP-9621: consume the single-use dispatch permit / revalidate
        # revocation, destination and payload digest immediately before egress.
        validate_cutover = getattr(self, "_cutover_validate_dispatch", None)
        if callable(validate_cutover):
            validate_cutover(kw["json"], url=url)
        self._request_local.cutover_wire_guard = True
        try:
            result = self._http_post(url, **kw)
        finally:
            self._request_local.cutover_wire_guard = False
        # Response headers/body arrived: count it as forward progress for the
        # client-side stall watch (R10-F02).
        try:
            self._progress_touch()
        except Exception:
            pass
        return result

    def _http_post(self, url: str, **kw):
        """`requests.post` through this client's pooled session (a fresh TCP/TLS
        handshake per call is pure latency on hosted APIs), unless a caller
        replaced `requests.post`."""
        payload = kw.get("json")
        if payload is not None:
            # Hash-only provenance of the exact payload that leaves this
            # client (after the outbound secret guard for the OpenAI path and
            # after native translation elsewhere). Nothing is stored.
            try:
                from ... import prompt_inspect
                messages = (payload.get("messages")
                            if isinstance(payload, dict) else None)
                prompt_inspect.note_transport(
                    payload, provider=self.provider_label(),
                    message_count=len(messages or ()))
            except Exception:
                pass
        # WP04/R07 audit: count this wire POST against the in-flight billing
        # reservation so a receipt can prove every dispatch maps onto a ledger
        # entry. No-op when the attempt holds no reservation.
        self._note_wire_dispatch()
        fn = requests.post
        if fn is not _real_post():
            return fn(url, **kw)
        with self._session_lock:
            sess = self._session
        try:
            return sess.post(url, **kw)
        except (AttributeError, OSError) as e:
            if self._cancel_requested():
                raise RunCancelledError(
                    "Stopped by user; the request was cancelled.") from e
            raise

    def _reset_session(self) -> None:
        with self._session_lock:
            old = self._session
            if type(old).__name__ == "_ThreadLocalSession":
                self._session = type(old)(getattr(old, "_tracker", None))
            else:
                new_sess = requests.Session()
                tracker = getattr(self, "_track_active_connection", None)
                if tracker is not None:
                    try:
                        from ..routing import track_session_cancellation
                        track_session_cancellation(new_sess, tracker)
                    except Exception:
                        pass
                self._session = new_sess
            self._session_used = False
        try:
            old.close()
        except Exception:
            pass

    def _billing_boundary_active(self) -> bool:
        """True when the in-flight attempt holds a billing reservation: a
        durable :class:`billing.BillingLedger` reservation or a strict
        ``RunBudget`` token (WP04)."""
        if getattr(self, "_active_ledger_reservation", None):
            return True
        return getattr(self, "_active_reservation", None) is not None

    def _may_replay_after_connection_error(self, exc: BaseException) -> bool:
        """WP04/R07: may this POST be replayed on a fresh session without
        hiding a billable dispatch beneath the billing boundary?

        A reused pooled connection that dies mid-exchange may already have
        been ACCEPTED (and billed) by the provider, so a hidden replay would
        put two wire POSTs behind one reservation -- R07 saw 3 wire POSTs for
        2 settled attempts, with the first POST's liability never recorded.
        Replay is therefore allowed only when no billing reservation is in
        flight for the attempt, or when the failure provably predates request
        acceptance (DNS, refused, connect timeout, TLS handshake). Ambiguous
        post-accept failures must propagate so the ledger retains the
        upper-bound liability; any further billable attempt then goes through
        a fresh authorized quote/reservation.
        """
        if getattr(self, "_active_cutover_permit", None) or getattr(
                getattr(self, "_request_local", None),
                "cutover_dispatch_consumed", False):
            # Single-use dispatch permit consumed at the wire boundary: a
            # pooled-connection replay would bypass durable dispatch identity.
            # The request-local flag remains set after the permit is consumed
            # so a pre-connect error can never trigger a replay either.
            return False
        if not self._billing_boundary_active():
            return True
        return _is_pre_connect_error(exc)

    def _note_wire_dispatch(self) -> None:
        """Best-effort durable wire-dispatch count for the active attempt's
        reservation (WP04/R07 audit trail): every socket-level POST --
        streaming and non-streaming, every provider branch -- increments
        ``wire_posts`` so receipts can prove dispatches map onto entries."""
        res_id = getattr(self, "_active_ledger_reservation", None)
        if not res_id:
            return
        getter = getattr(self, "_billing_ledger", None)
        if not callable(getter):
            return
        try:
            ledger = getter()
        except Exception:
            ledger = None
        if ledger is None:
            return
        try:
            ledger.record_wire_post(res_id)
        except Exception as exc:
            if getattr(getattr(self, "_request_local", None),
                       "cutover_wire_guard", False):
                # WP-9621: fail closed when durable dispatch identity/wire
                # recording cannot be established before bytes leave.
                err = CutoverDispatchMissing(
                    f"cutover durable wire dispatch recording failed: {exc}")
                err.unbilled = True
                raise err from exc

    def _socket_timeout(self, req_timeout: float) -> float:
        """Per-request socket timeout capped by the progress watchdog's idle
        budget, so a blocked read cannot park far past ``progress_timeout``
        even when the connection tracker cannot interrupt it (R10-F02).

        The small margin lets the watchdog label a genuine stall first; the
        hard request ``timeout`` still wins when it is smaller.
        """
        try:
            stall = float(getattr(self.cfg, "progress_timeout", 0.0) or 0.0)
        except (TypeError, ValueError):
            stall = 0.0
        if stall != stall or stall == float("inf") or stall <= 0:
            return float(req_timeout)
        return min(float(req_timeout), stall + 0.25)

    def _effective_timeout(self) -> float:
        """The per-request timeout, clamped to the task's and the run's
        remaining wall-clock budget (floor 5s). A single slow request must not
        run far past ``--max-minutes`` or a run deadline."""
        timeout = float(self.cfg.timeout)
        deadlines: list[float] = []
        task = float(getattr(self.cfg, "_task_deadline", 0.0) or 0.0)
        if task:
            deadlines.append(task)
        budget = self._run_budget()
        run = self._run_deadline()
        if run is not None:
            deadlines.append(run)
        if deadlines:
            remaining = min(deadlines) - time.monotonic()
            if remaining <= 0:
                # Short grace for an in-flight apply/verify (or a request
                # already on the wire); a fresh call still fails in
                # RunBudget.check(). Never mislabel this as a 5s server
                # timeout -- the clamped branch raises BudgetExhausted.
                grace = max(0.0, float(getattr(budget, "grace_seconds", 0.0)
                                       or 0.0))
                remaining = grace
            if remaining <= 0:
                return 5.0
            return min(timeout, max(5.0, remaining))
        return timeout

    def _post(self, payload: dict, stream: bool = False, trip_circuit: bool = True):
        """POST to the chat completions endpoint, raising a specific LLMError
        subclass on failure (connection, timeout, load failure, template,
        transient/rate limit, context overflow, or other server error).

        ``trip_circuit=False`` makes the request best-effort for the breaker:
        it still fails fast while the breaker is open, but a failure here does
        NOT open (or reset) the shared circuit -- so a summary-refresh drop
        cannot take down the main task's client."""
        payload = self._apply_outbound_guard(payload)
        self._check_circuit()

        def _fail() -> None:
            if trip_circuit:
                self._record_failure()

        def _ok() -> None:
            if trip_circuit:
                self._record_success()

        req_timeout = self._effective_timeout()
        try:
            try:
                r = self._dispatch_post(
                    self.url, headers=self.headers, json=payload,
                    timeout=self._socket_timeout(req_timeout), stream=stream)
            except requests.exceptions.ConnectionError as e:
                if self._cancel_requested():
                    raise RunCancelledError(
                        "Stopped by user; the request was cancelled.")
                # A pooled keep-alive connection the server already closed
                # looks like a refused connection; retry once on a fresh
                # session before declaring the server unreachable -- but
                # never beneath the billing boundary unless the failure
                # provably predates acceptance (WP04/R07): a hidden replay
                # of a potentially accepted POST would double-charge under
                # one reservation. Ambiguous failures propagate so the
                # ledger retains the liability; a further billable attempt
                # needs a fresh authorized quote/reservation.
                with self._session_lock:
                    used = self._session_used
                if not used or not self._may_replay_after_connection_error(e):
                    raise
                self._reset_session()
                r = self._dispatch_post(
                    self.url, headers=self.headers, json=payload,
                    timeout=self._socket_timeout(req_timeout), stream=stream)
            with self._session_lock:
                self._session_used = True
        except requests.exceptions.ConnectionError as e:
            if self._cancel_requested():
                raise RunCancelledError(
                    "Stopped by user; the request was cancelled.") from e
            _fail()
            pre = _is_pre_connect_error(e)
            raise _classify_error(
                LLMError(CONNECT_HELP.format(url=self.cfg.base_url)),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        except requests.exceptions.Timeout as e:
            _fail()
            pre = isinstance(e, requests.exceptions.ConnectTimeout)
            raise _classify_error(
                _timeout_with_hint(self._timeout_error(req_timeout)),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        except requests.exceptions.RequestException as e:
            _fail()
            pre = _is_pre_connect_error(e)
            raise _classify_error(
                LLMError(
                    f"Request to {self.cfg.base_url} failed: "
                    f"{type(e).__name__}: {str(e)[:200]}"),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        # Model output is UTF-8 end to end (BUG-204): requests defaults a
        # charset-less text/event-stream (and JSON) to ISO-8859-1, which
        # turns ▶ into "â¶" before any write path sees it. Force the
        # decoding here, at the source, for streamed and buffered replies.
        r.encoding = "utf-8"
        if r.status_code >= 400:
            try:
                raw_body = (getattr(r, "text", None) or "")[:16384]
                body = raw_body[:800]
                retry_after = raw_retry_after(r, body=raw_body)
            finally:
                _close(r)
            low = body.lower()
            hosted = _is_hosted_endpoint(self.cfg)
            if any(k in low for k in _LOAD_FAILED):
                raise _classify_error(
                    ModelLoadError(
                        f"The server could not load '{self.cfg.model}'.\n{LOAD_HELP}"),
                    status_code=r.status_code, retryable=False, hard_quota=False)
            if any(k in low for k in _TEMPLATE_HINTS):
                raise _classify_error(
                    TemplateError(body[:400]),
                    status_code=r.status_code, retryable=False, hard_quota=False)
            loading = any(k in low for k in _LOADING)
            if r.status_code in (401, 403):
                hard_quota = _is_hard_quota_error(
                    r.status_code, raw_body, retry_after=retry_after)
                raise _classify_error(
                    LLMError(
                        f"The provider rejected the credentials "
                        f"({r.status_code}): {body[:300]}\n{_auth_hint(self.cfg)}"),
                    status_code=r.status_code, retryable=False,
                    hard_quota=hard_quota, retry_after_s=None)
            if r.status_code == 402:
                raise _classify_error(
                    LLMError(f"402 (payment/quota required): {body[:300]}"),
                    status_code=402, retryable=False, hard_quota=True,
                    retry_after_s=retry_after)
            if self._context_too_long(body):
                # chat() catches this, trims the conversation, and retries.
                self._emit_error_code("context_overflow")
                raise _classify_error(
                    ContextOverflowError(
                        f"Server says the request exceeds its context window: "
                        f"{body[:300]}"),
                    status_code=r.status_code, retryable=False, hard_quota=False)
            if r.status_code == 400 and any(h in low for h in _VISION_UNSUPPORTED_HINTS):
                raise _classify_error(
                    LLMError(
                        f"The active model '{self.cfg.model}' does not support image "
                        "inputs. Switch to a vision-capable model (e.g. Gemma 4, "
                        "Qwen-VL, Claude, or GPT-4o) and try again.\n"
                        f"Server detail: {body[:300]}"),
                    status_code=400, retryable=False, hard_quota=False)
            if r.status_code == 429:
                if _is_hard_quota_error(429, raw_body, retry_after=retry_after):
                    raise _classify_error(
                        LLMError(f"429 (quota/credit exhausted): {body[:300]}"),
                        status_code=429, retryable=False, hard_quota=True,
                        retry_after_s=retry_after)
                raise _classify_error(
                    _Transient(
                        f"{r.status_code}: {body[:200]}\n  - If rate limits keep "
                        "pausing long runs, set auto_resume_rate_limits = true so "
                        "Pedacito waits and resumes the task.",
                        retry_after=retry_after, rate_limited=True),
                    status_code=429, retryable=True, hard_quota=False,
                    retry_after_s=retry_after)
            if loading:
                raise _classify_error(
                    _Transient(
                        f"{r.status_code}: {body[:200]}\n  - If rate limits keep "
                        "pausing long runs, set auto_resume_rate_limits = true so "
                        "Pedacito waits and resumes the task.",
                        retry_after=None, rate_limited=False),
                    status_code=r.status_code, retryable=True, hard_quota=False,
                    retry_after_s=None)
            if r.status_code == 503 or (hosted and r.status_code in _HOSTED_TRANSIENT_STATUSES):
                raise _classify_error(
                    _Transient(
                        f"{r.status_code}: {body[:200]}\n  - If rate limits keep "
                        "pausing long runs, set auto_resume_rate_limits = true so "
                        "Pedacito waits and resumes the task.",
                        retry_after=retry_after, rate_limited=True),
                    status_code=r.status_code, retryable=True, hard_quota=False,
                    retry_after_s=retry_after)
            if r.status_code >= 500 and not loading:
                _fail()
            hint = _oom_hint(body) if r.status_code >= 500 else ""
            if r.status_code == 400:
                hint += ("\n  - 400 usually means the server rejected the "
                         "request format: run `pdc models show` to confirm the "
                         "model id and `pdc doctor` to probe structured-output "
                         "support.")
            elif r.status_code == 404:
                hint += ("\n  - 404 means the endpoint is missing: check "
                         f"base_url ({self.cfg.base_url}); it usually ends in "
                         "/v1. `pdc models show` and `pdc doctor` list what "
                         "this server actually exposes.")
            raise _classify_error(
                LLMError(f"Server returned {r.status_code}: {body[:500]}{hint}"),
                status_code=r.status_code, retryable=False, hard_quota=False)
        _ok()
        return r

    def _anthropic_post(self, payload: dict, headers: dict, stream: bool = False,
                        trip_circuit: bool = True):
        """POST to the native /v1/messages endpoint, raising the same LLMError
        subclasses as `_post` (connection, timeout, transient/rate limit --
        including Anthropic's 529 overloaded -- context overflow, and clear
        auth diagnostics on 401/403)."""
        from ... import transport_anthropic
        url = transport_anthropic.messages_endpoint(self.cfg.base_url)
        self._check_circuit()

        def _fail() -> None:
            if trip_circuit:
                self._record_failure()

        def _ok() -> None:
            if trip_circuit:
                self._record_success()

        req_timeout = self._effective_timeout()
        try:
            try:
                r = self._dispatch_post(url, headers=headers, json=payload,
                                    timeout=self._socket_timeout(req_timeout), stream=stream)
            except requests.exceptions.ConnectionError as e:
                if self._cancel_requested():
                    raise RunCancelledError(
                        "Stopped by user; the request was cancelled.")
                # Retry a stale pooled connection only when the failure
                # provably predates acceptance (WP04/R07): beneath the
                # billing boundary a potentially accepted POST is never
                # hidden-replayed; the exception propagates so the ledger
                # retains the ambiguous liability and any further billable
                # attempt goes through a fresh authorized quote/reservation.
                with self._session_lock:
                    used = self._session_used
                if not used or not self._may_replay_after_connection_error(e):
                    raise
                self._reset_session()
                r = self._dispatch_post(url, headers=headers, json=payload,
                                    timeout=self._socket_timeout(req_timeout), stream=stream)
            with self._session_lock:
                self._session_used = True
        except requests.exceptions.ConnectionError as e:
            if self._cancel_requested():
                raise RunCancelledError(
                    "Stopped by user; the request was cancelled.") from e
            _fail()
            pre = _is_pre_connect_error(e)
            raise _classify_error(
                LLMError(CONNECT_HELP.format(url=self.cfg.base_url)),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        except requests.exceptions.Timeout as e:
            _fail()
            pre = isinstance(e, requests.exceptions.ConnectTimeout)
            raise _classify_error(
                self._timeout_error(req_timeout),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        except requests.exceptions.RequestException as e:
            _fail()
            pre = _is_pre_connect_error(e)
            raise _classify_error(
                LLMError(
                    f"Request to {self.cfg.base_url} failed: "
                    f"{type(e).__name__}: {str(e)[:200]}"),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        r.encoding = "utf-8"
        if r.status_code >= 400:
            try:
                raw_body = (getattr(r, "text", None) or "")[:16384]
                body = raw_body[:800]
                retry_after = raw_retry_after(r, body=raw_body)
            finally:
                _close(r)
            if r.status_code in (401, 403):
                hard_quota = _is_hard_quota_error(
                    r.status_code, raw_body, retry_after=retry_after)
                raise _classify_error(
                    LLMError(
                        f"Anthropic rejected the credentials ({r.status_code}): "
                        f"{body[:300]}\n"
                        "  - Set your key via ANTHROPIC_API_KEY (or api_key_env), "
                        "or api_key in the\n"
                        "    profile; it is sent as the x-api-key header."),
                    status_code=r.status_code, retryable=False,
                    hard_quota=hard_quota, retry_after_s=None)
            if r.status_code == 402:
                raise _classify_error(
                    LLMError(f"402 (payment/quota required): {body[:300]}"),
                    status_code=402, retryable=False, hard_quota=True,
                    retry_after_s=retry_after)
            if self._context_too_long(body):
                self._emit_error_code("context_overflow")
                raise _classify_error(
                    ContextOverflowError(
                        f"Server says the request exceeds its context window: "
                        f"{body[:300]}"),
                    status_code=r.status_code, retryable=False, hard_quota=False)
            low = body.lower()
            if r.status_code == 400 and any(h in low for h in _VISION_UNSUPPORTED_HINTS):
                raise _classify_error(
                    LLMError(
                        f"The active model '{self.cfg.model}' does not support image "
                        "inputs. Switch to a vision-capable model (e.g. Claude, "
                        "Gemma 4, Qwen-VL, or GPT-4o) and try again.\n"
                        f"Server detail: {body[:300]}"),
                    status_code=400, retryable=False, hard_quota=False)
            if r.status_code == 429:
                if _is_hard_quota_error(429, raw_body, retry_after=retry_after):
                    raise _classify_error(
                        LLMError(f"429 (quota/credit exhausted): {body[:300]}"),
                        status_code=429, retryable=False, hard_quota=True,
                        retry_after_s=retry_after)
                raise _classify_error(
                    _Transient(
                        f"{r.status_code}: {body[:200]}",
                        retry_after=retry_after, rate_limited=True),
                    status_code=429, retryable=True, hard_quota=False,
                    retry_after_s=retry_after)
            if r.status_code in _HOSTED_TRANSIENT_STATUSES:
                raise _classify_error(
                    _Transient(
                        f"{r.status_code}: {body[:200]}",
                        retry_after=retry_after, rate_limited=True),
                    status_code=r.status_code, retryable=True, hard_quota=False,
                    retry_after_s=retry_after)
            if r.status_code >= 500:
                _fail()
            raise _classify_error(
                LLMError(f"Server returned {r.status_code}: {body[:500]}"),
                status_code=r.status_code, retryable=False, hard_quota=False)
        _ok()
        return r

    def _native_http_post(self, url: str, payload: dict, headers: dict,
                          *, stream: bool = False,
                          auth_hint: str = "",
                          transient_statuses: tuple[int, ...] = _HOSTED_TRANSIENT_STATUSES,
                          trip_circuit: bool = True):
        """Shared HTTP POST + error taxonomy for native provider transports."""
        self._check_circuit()

        def _fail() -> None:
            if trip_circuit:
                self._record_failure()

        def _ok() -> None:
            if trip_circuit:
                self._record_success()

        req_timeout = self._effective_timeout()
        try:
            try:
                r = self._dispatch_post(url, headers=headers, json=payload,
                                    timeout=self._socket_timeout(req_timeout), stream=stream)
            except requests.exceptions.ConnectionError as e:
                if self._cancel_requested():
                    raise RunCancelledError(
                        "Stopped by user; the request was cancelled.")
                # Retry a stale pooled connection only when the failure
                # provably predates acceptance (WP04/R07): beneath the
                # billing boundary a potentially accepted POST is never
                # hidden-replayed; the exception propagates so the ledger
                # retains the ambiguous liability and any further billable
                # attempt goes through a fresh authorized quote/reservation.
                with self._session_lock:
                    used = self._session_used
                if not used or not self._may_replay_after_connection_error(e):
                    raise
                self._reset_session()
                r = self._dispatch_post(url, headers=headers, json=payload,
                                    timeout=self._socket_timeout(req_timeout), stream=stream)
            with self._session_lock:
                self._session_used = True
        except requests.exceptions.ConnectionError as e:
            if self._cancel_requested():
                raise RunCancelledError(
                    "Stopped by user; the request was cancelled.") from e
            _fail()
            pre = _is_pre_connect_error(e)
            raise _classify_error(
                LLMError(CONNECT_HELP.format(url=self.cfg.base_url)),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        except requests.exceptions.Timeout as e:
            _fail()
            pre = isinstance(e, requests.exceptions.ConnectTimeout)
            raise _classify_error(
                self._timeout_error(req_timeout),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        except requests.exceptions.RequestException as e:
            _fail()
            pre = _is_pre_connect_error(e)
            raise _classify_error(
                LLMError(
                    f"Request to {self.cfg.base_url} failed: "
                    f"{type(e).__name__}: {str(e)[:200]}"),
                unbilled=pre,
                post_accept_ambiguous=not pre,
            ) from e
        r.encoding = "utf-8"
        if r.status_code >= 400:
            try:
                raw_body = (getattr(r, "text", None) or "")[:16384]
                body = raw_body[:800]
                retry_after = raw_retry_after(r, body=raw_body)
            finally:
                _close(r)
            if r.status_code in (401, 403):
                hard_quota = _is_hard_quota_error(
                    r.status_code, raw_body, retry_after=retry_after)
                msg = (f"{auth_hint} ({r.status_code}): {body[:300]}"
                       if auth_hint else
                       f"The provider rejected the credentials ({r.status_code}): "
                       f"{body[:300]}\n{_auth_hint(self.cfg)}")
                raise _classify_error(
                    LLMError(msg),
                    status_code=r.status_code, retryable=False,
                    hard_quota=hard_quota, retry_after_s=None)
            if r.status_code == 402:
                raise _classify_error(
                    LLMError(f"402 (payment/quota required): {body[:300]}"),
                    status_code=402, retryable=False, hard_quota=True,
                    retry_after_s=retry_after)
            if self._context_too_long(body):
                self._emit_error_code("context_overflow")
                raise _classify_error(
                    ContextOverflowError(
                        f"Server says the request exceeds its context window: "
                        f"{body[:300]}"),
                    status_code=r.status_code, retryable=False, hard_quota=False)
            low = body.lower()
            if r.status_code == 400 and any(h in low for h in _VISION_UNSUPPORTED_HINTS):
                raise _classify_error(
                    LLMError(
                        f"The active model '{self.cfg.model}' does not support image "
                        "inputs. Switch to a vision-capable model (e.g. Claude, "
                        "Gemini, Gemma 4, Qwen-VL, or GPT-4o) and try again.\n"
                        f"Server detail: {body[:300]}"),
                    status_code=400, retryable=False, hard_quota=False)
            if r.status_code == 429:
                if _is_hard_quota_error(429, raw_body, retry_after=retry_after):
                    raise _classify_error(
                        LLMError(f"429 (quota/credit exhausted): {body[:300]}"),
                        status_code=429, retryable=False, hard_quota=True,
                        retry_after_s=retry_after)
                raise _classify_error(
                    _Transient(
                        f"{r.status_code}: {body[:200]}",
                        retry_after=retry_after, rate_limited=True),
                    status_code=429, retryable=True, hard_quota=False,
                    retry_after_s=retry_after)
            if r.status_code in transient_statuses and r.status_code not in _NON_RETRYABLE_STATUSES:
                raise _classify_error(
                    _Transient(
                        f"{r.status_code}: {body[:200]}",
                        retry_after=retry_after, rate_limited=True),
                    status_code=r.status_code, retryable=True, hard_quota=False,
                    retry_after_s=retry_after)
            if r.status_code >= 500:
                _fail()
            raise _classify_error(
                LLMError(f"Server returned {r.status_code}: {body[:500]}"),
                status_code=r.status_code, retryable=False, hard_quota=False)
        _ok()
        return r

    def _parse_json_response(self, r, *, provider_name: str = "provider") -> dict:
        """Decode a buffered JSON HTTP response into a dict, turning malformed
        or truncated JSON into an actionable :class:`LLMError` instead of
        leaking raw ``JSONDecodeError``."""
        try:
            data = r.json()
        except (ValueError, json.JSONDecodeError) as e:
            snippet = ""
            try:
                snippet = (getattr(r, "text", None) or "")[:200]
            except Exception:
                snippet = ""
            status = getattr(r, "status_code", None)
            detail = f" — body preview: {snippet!r}" if snippet else ""
            raise _classify_error(
                LLMError(
                    f"The {provider_name} returned malformed or truncated JSON "
                    f"(HTTP {status if status is not None else '?'}): {e}{detail}"),
                status_code=status,
                retryable=False,
                hard_quota=False,
                unbilled=False,
                post_accept_ambiguous=True,
            ) from e
        if not isinstance(data, dict):
            status = getattr(r, "status_code", None)
            raise _classify_error(
                LLMError(
                    f"The {provider_name} returned unexpected JSON type "
                    f"({type(data).__name__}); expected a JSON object."),
                status_code=status,
                retryable=False,
                hard_quota=False,
                unbilled=False,
                post_accept_ambiguous=True,
            )
        return data

    def _run_native_stream_resilient(
        self,
        r,
        *,
        parse_stream_fn,
        stream_cancelled_cls,
        stream_error_cls,
        on_json_fallback,
        native: bool,
        prompt_est: int,
        t0: float,
        external_cancel,
        on_stream,
        provider_name: str,
        stream: bool = True,
        on_parsed_extra=None,
        reasoning_transport: str = "",
    ) -> str:
        """Run ``_run_native_stream`` while catching ``RequestException`` inside
        ``iter_lines()``, preserving partial output, recording whether tokens
        were committed, and updating circuit-breaker telemetry."""
        self.stream_tokens_committed = False
        seen_text: list[str] = []
        seen_reasoning: list[str] = []
        seen_tool = [False]

        def _mark_tool() -> None:
            seen_tool[0] = True

        proxy = _NativeStreamProxy(r, _mark_tool)

        def _wrapped_parse(resp, *, on_text=None, on_reasoning=None, cancel_check=None):
            def _on_text(delta: str) -> None:
                if delta:
                    seen_text.append(delta)
                if on_text is not None:
                    on_text(delta)

            def _on_reasoning(delta: str) -> None:
                if delta:
                    seen_reasoning.append(delta)
                if on_reasoning is not None:
                    on_reasoning(delta)

            parsed = parse_stream_fn(
                resp, on_text=_on_text, on_reasoning=_on_reasoning,
                cancel_check=cancel_check)
            if isinstance(parsed, dict) and not parsed.get("finish_reason"):
                partial = str(parsed.get("text") or "")
                self.stream_truncated = True
                self.partial_text = partial
                self.stream_tokens_committed = bool(
                    partial.strip() or seen_reasoning or seen_tool[0]
                    or parsed.get("tool_calls")
                )
                self._record_failure()
                raise _classify_error(
                    LLMError(
                        f"{provider_name} stream ended prematurely (truncated "
                        "SSE without terminal finish reason)."),
                    retryable=False,
                    hard_quota=False,
                    tokens_committed=self.stream_tokens_committed,
                    unbilled=False,
                    post_accept_ambiguous=True,
                )
            return parsed

        was_json = False
        try:
            was_json = bool(self._response_is_json(r))
        except Exception:
            was_json = False

        try:
            result = self._run_native_stream(
                proxy,
                parse_stream_fn=_wrapped_parse,
                stream_cancelled_cls=stream_cancelled_cls,
                stream_error_cls=stream_error_cls,
                on_json_fallback=on_json_fallback,
                native=native,
                prompt_est=prompt_est,
                t0=t0,
                external_cancel=external_cancel,
                on_stream=on_stream,
                provider_name=provider_name,
                on_parsed_extra=on_parsed_extra,
                reasoning_transport=reasoning_transport,
            )
            self.stream_tokens_committed = bool(
                (result or "").strip() or seen_reasoning or seen_tool[0]
                or getattr(self, "last_tool_calls", None)
            )
            if not was_json and not self.last_finish_reason and not self.stream_truncated:
                # Truncated SSE stream: EOF without any terminal finish reason.
                self.stream_truncated = True
                self.partial_text = result or ""
                self._record_failure()
                raise _classify_error(
                    LLMError(
                        f"{provider_name} stream ended prematurely (truncated "
                        "SSE without terminal finish reason)."),
                    retryable=False,
                    hard_quota=False,
                    tokens_committed=self.stream_tokens_committed,
                    unbilled=False,
                    post_accept_ambiguous=True,
                )
            return result
        except (ValueError, json.JSONDecodeError) as e:
            raise _classify_error(
                LLMError(
                    f"The {provider_name} returned malformed or truncated JSON: {e}"),
                retryable=False,
                hard_quota=False,
                unbilled=False,
                post_accept_ambiguous=True,
            ) from e
        except requests.exceptions.RequestException as e:
            if self._cancel_requested(external_cancel):
                partial = "".join(seen_text)
                reasoning_text = "".join(seen_reasoning)
                self.partial_text = partial
                self.last_reasoning_chars = len(reasoning_text)
                self.last_stream_content = partial[-_STREAM_LIVE_BUFFER:]
                self.last_stream_reasoning = reasoning_text[-_STREAM_LIVE_BUFFER:]
                raise RunCancelledError(
                    "Stopped by user; the partial reply is kept in "
                    "client.partial_text.") from e
            self._record_failure()
            text = "".join(seen_text)
            reasoning_text = "".join(seen_reasoning)
            committed = bool(text.strip() or reasoning_text or seen_tool[0])
            self.partial_text = text
            self.last_reasoning_chars = len(reasoning_text)
            self.stream_tokens_committed = committed
            self.last_stream_content = text[-_STREAM_LIVE_BUFFER:]
            self.last_stream_reasoning = reasoning_text[-_STREAM_LIVE_BUFFER:]
            if isinstance(e, requests.exceptions.Timeout):
                # R10-F02: a read timeout is a stalled/slow backend, not a
                # transient drop; fail fast instead of replaying POSTs.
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
            if stream and text.strip() and not seen_tool[0]:
                self.stream_truncated = True
                self._account({}, None, time.time() - t0, prompt_est, text)
                self.last_stream_tokens = int(self.last_completion_tokens or 0)
                self.last_stream_tok_per_s = self.last_tok_per_s
                self._emit_stream_event({
                    "kind": "llm_stream",
                    "phase": self.stream_phase or "content",
                    "delta_reasoning": "",
                    "delta_content": "",
                    "tokens_so_far": int(self.last_completion_tokens or 0),
                    "tok_per_sec": round(self.last_stream_tok_per_s, 1),
                    "elapsed_s": round(max(time.time() - t0, 0.001), 3),
                    "site": self.site or "call",
                    "model": str(getattr(self.cfg, "model", "") or ""),
                }, callback=on_stream)
                print(
                    f"\n[connection dropped mid-reply ({type(e).__name__}); "
                    "treating the reply as cut off]",
                    file=sys.stderr,
                )
                return text
            oom = _oom_hint(str(e))
            raise _classify_error(
                LLMError(
                    f"The connection to {self.cfg.base_url} dropped mid-reply "
                    f"({type(e).__name__}: {str(e)[:160]}).{oom}"),
                retryable=(not committed) and not bool(oom),
                hard_quota=False,
                tokens_committed=committed,
                # WP04 audit: a mid-reply drop is always post-accept --
                # never release this reservation at $0; a retry (if allowed)
                # goes through a fresh authorized quote/reservation.
                unbilled=False,
                post_accept_ambiguous=True,
            ) from e
