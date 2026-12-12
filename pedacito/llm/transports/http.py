"""Low-level HTTP POST + shared error taxonomy for every transport."""
from __future__ import annotations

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
    TemplateError,
    _Transient,
)
from ..routing import requests
from ..streaming import _retry_after


def _timeout_with_hint(err: LLMError) -> LLMError:
    """Append the two supported timeout knobs to a plain request timeout."""
    if isinstance(err, BudgetExhausted):
        return err
    hint = ("\n  - Raise `timeout` in your config, or set "
            "PEDACITO_TIMEOUT=<seconds> for this shell, then retry.")
    if "PEDACITO_TIMEOUT" in str(err):
        return err
    return LLMError(f"{err}{hint}")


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
        fn = requests.post
        if fn is not _real_post():
            return fn(url, **kw)
        with self._session_lock:
            sess = self._session
        return sess.post(url, **kw)

    def _reset_session(self) -> None:
        with self._session_lock:
            old = self._session
            self._session = requests.Session()
            self._session_used = False
        try:
            old.close()
        except Exception:
            pass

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
                r = self._http_post(
                    self.url, headers=self.headers, json=payload,
                    timeout=req_timeout, stream=stream)
            except requests.exceptions.ConnectionError:
                # A pooled keep-alive connection the server already closed
                # looks like a refused connection; retry once on a fresh
                # session before declaring the server unreachable.
                with self._session_lock:
                    used = self._session_used
                if not used:
                    raise
                self._reset_session()
                r = self._http_post(
                    self.url, headers=self.headers, json=payload,
                    timeout=req_timeout, stream=stream)
            with self._session_lock:
                self._session_used = True
        except requests.exceptions.ConnectionError as e:
            _fail()
            raise LLMError(CONNECT_HELP.format(url=self.cfg.base_url)) from e
        except requests.exceptions.Timeout as e:
            _fail()
            raise _timeout_with_hint(self._timeout_error(req_timeout)) from e
        except requests.exceptions.RequestException as e:
            _fail()
            raise LLMError(
                f"Request to {self.cfg.base_url} failed: "
                f"{type(e).__name__}: {str(e)[:200]}") from e
        # Model output is UTF-8 end to end (BUG-204): requests defaults a
        # charset-less text/event-stream (and JSON) to ISO-8859-1, which
        # turns ▶ into "â¶" before any write path sees it. Force the
        # decoding here, at the source, for streamed and buffered replies.
        r.encoding = "utf-8"
        if r.status_code >= 400:
            try:
                body = r.text[:800]
            finally:
                _close(r)
            low = body.lower()
            if any(k in low for k in _LOAD_FAILED):
                raise ModelLoadError(
                    f"The server could not load '{self.cfg.model}'.\n{LOAD_HELP}")
            if any(k in low for k in _TEMPLATE_HINTS):
                raise TemplateError(body[:400])
            loading = any(k in low for k in _LOADING)
            if r.status_code in (401, 403):
                raise LLMError(
                    f"The provider rejected the credentials "
                    f"({r.status_code}): {body[:300]}\n{_auth_hint(self.cfg)}")
            if r.status_code in (429, 503) or loading:
                raise _Transient(
                    f"{r.status_code}: {body[:200]}\n  - If rate limits keep "
                    "pausing long runs, set auto_resume_rate_limits = true so "
                    "Pedacito waits and resumes the task.",
                    retry_after=None if loading else _retry_after(r),
                    rate_limited=not loading)
            if self._context_too_long(body):
                # chat() catches this, trims the conversation, and retries.
                self._emit_error_code("context_overflow")
                raise ContextOverflowError(
                    f"Server says the request exceeds its context window: "
                    f"{body[:300]}")
            if r.status_code == 400 and any(h in low for h in _VISION_UNSUPPORTED_HINTS):
                raise LLMError(
                    f"The active model '{self.cfg.model}' does not support image "
                    "inputs. Switch to a vision-capable model (e.g. Gemma 4, "
                    "Qwen-VL, Claude, or GPT-4o) and try again.\n"
                    f"Server detail: {body[:300]}")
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
            raise LLMError(f"Server returned {r.status_code}: {body[:500]}{hint}")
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
                r = self._http_post(url, headers=headers, json=payload,
                                    timeout=req_timeout, stream=stream)
            except requests.exceptions.ConnectionError:
                with self._session_lock:
                    used = self._session_used
                if not used:
                    raise
                self._reset_session()
                r = self._http_post(url, headers=headers, json=payload,
                                    timeout=req_timeout, stream=stream)
            with self._session_lock:
                self._session_used = True
        except requests.exceptions.ConnectionError as e:
            _fail()
            raise LLMError(CONNECT_HELP.format(url=self.cfg.base_url)) from e
        except requests.exceptions.Timeout as e:
            _fail()
            raise self._timeout_error(req_timeout) from e
        except requests.exceptions.RequestException as e:
            _fail()
            raise LLMError(
                f"Request to {self.cfg.base_url} failed: "
                f"{type(e).__name__}: {str(e)[:200]}") from e
        r.encoding = "utf-8"
        if r.status_code >= 400:
            try:
                body = r.text[:800]
                retry_after = _retry_after(r)
            finally:
                _close(r)
            if r.status_code in (401, 403):
                raise LLMError(
                    f"Anthropic rejected the credentials ({r.status_code}): "
                    f"{body[:300]}\n"
                    "  - Set your key via ANTHROPIC_API_KEY (or api_key_env), "
                    "or api_key in the\n"
                    "    profile; it is sent as the x-api-key header.")
            if r.status_code in (429, 529):
                # 529 is Anthropic's "overloaded" status, retried like a 429.
                raise _Transient(
                    f"{r.status_code}: {body[:200]}",
                    retry_after=retry_after, rate_limited=True)
            if self._context_too_long(body):
                self._emit_error_code("context_overflow")
                raise ContextOverflowError(
                    f"Server says the request exceeds its context window: "
                    f"{body[:300]}")
            low = body.lower()
            if r.status_code == 400 and any(h in low for h in _VISION_UNSUPPORTED_HINTS):
                raise LLMError(
                    f"The active model '{self.cfg.model}' does not support image "
                    "inputs. Switch to a vision-capable model (e.g. Claude, "
                    "Gemma 4, Qwen-VL, or GPT-4o) and try again.\n"
                    f"Server detail: {body[:300]}")
            if r.status_code >= 500:
                _fail()
            raise LLMError(f"Server returned {r.status_code}: {body[:500]}")
        _ok()
        return r

    def _native_http_post(self, url: str, payload: dict, headers: dict,
                          *, stream: bool = False,
                          auth_hint: str = "",
                          transient_statuses: tuple[int, ...] = (429, 503),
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
                r = self._http_post(url, headers=headers, json=payload,
                                    timeout=req_timeout, stream=stream)
            except requests.exceptions.ConnectionError:
                with self._session_lock:
                    used = self._session_used
                if not used:
                    raise
                self._reset_session()
                r = self._http_post(url, headers=headers, json=payload,
                                    timeout=req_timeout, stream=stream)
            with self._session_lock:
                self._session_used = True
        except requests.exceptions.ConnectionError as e:
            _fail()
            raise LLMError(CONNECT_HELP.format(url=self.cfg.base_url)) from e
        except requests.exceptions.Timeout as e:
            _fail()
            raise self._timeout_error(req_timeout) from e
        except requests.exceptions.RequestException as e:
            _fail()
            raise LLMError(
                f"Request to {self.cfg.base_url} failed: "
                f"{type(e).__name__}: {str(e)[:200]}") from e
        r.encoding = "utf-8"
        if r.status_code >= 400:
            try:
                body = r.text[:800]
                retry_after = _retry_after(r)
            finally:
                _close(r)
            if r.status_code in (401, 403) and auth_hint:
                raise LLMError(
                    f"{auth_hint} ({r.status_code}): {body[:300]}")
            if r.status_code in transient_statuses:
                raise _Transient(
                    f"{r.status_code}: {body[:200]}",
                    retry_after=retry_after, rate_limited=True)
            if self._context_too_long(body):
                self._emit_error_code("context_overflow")
                raise ContextOverflowError(
                    f"Server says the request exceeds its context window: "
                    f"{body[:300]}")
            low = body.lower()
            if r.status_code == 400 and any(h in low for h in _VISION_UNSUPPORTED_HINTS):
                raise LLMError(
                    f"The active model '{self.cfg.model}' does not support image "
                    "inputs. Switch to a vision-capable model (e.g. Claude, "
                    "Gemini, Gemma 4, Qwen-VL, or GPT-4o) and try again.\n"
                    f"Server detail: {body[:300]}")
            if r.status_code >= 500:
                _fail()
            raise LLMError(f"Server returned {r.status_code}: {body[:500]}")
        _ok()
        return r
