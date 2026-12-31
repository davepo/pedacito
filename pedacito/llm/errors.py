"""LLM exception types."""
from .. import security as security_mod
class LLMError(RuntimeError):
    """Base class for any failure talking to the model server. `kind` is a
    short taxonomy label used in logs and events."""

    kind = "error"

class ModelLoadError(LLMError):
    """The server could not load the model. Retrying rarely helps."""

    kind = "load"

class TemplateError(LLMError):
    """The model's chat template rejected the message sequence."""

    kind = "template"

class ContextOverflowError(LLMError):
    """The prompt is bigger than the server's context window. `chat()` trims
    the conversation and retries before giving up."""

    kind = "context"

class BudgetExceeded(LLMError):
    """A configured token or cost budget is spent; no further call is made."""

    kind = "budget"


class BudgetExhausted(BudgetExceeded):
    """The resolved wall-clock budget (max_minutes / max_task_seconds) ran out.

    Distinct from a generic token/cost stop and from a server timeout: the
    message starts with ``budget_exhausted`` and ``kind`` is
    ``budget_exhausted`` so callers/reports never blame the server for a
    remaining-budget timeout."""

    kind = "budget_exhausted"

class RateLimitPausedError(LLMError):
    """A hosted request should park until its rate-limit cooldown expires."""

    kind = "rate_limit_paused"

    def __init__(self, message: str, *, provider: str = "",
                 retry_after_s: float = 60.0, reset_at: float = 0.0) -> None:
        super().__init__(message)
        self.provider = str(provider or "")
        self.retry_after_s = max(0.0, float(retry_after_s or 0.0))
        self.reset_at = max(0.0, float(reset_at or 0.0))

class CancelledError(LLMError):
    """The caller cancelled the in-flight call (`client.cancel()`); partial
    output is kept in `client.partial_text`."""

    kind = "cancelled"

class RunCancelledError(CancelledError):
    """A streaming call stopped because its cancellation token was set.

    This is the stream-level spelling of `CancelledError`: the HTTP socket is
    closed immediately and the partial reply stays in `partial_text`, so a
    GUI Stop or a TUI Ctrl-C never waits for the remaining generated tokens.
    """

    kind = "cancelled"

class CircuitOpenError(LLMError):
    """Repeated transport/server failures opened the circuit breaker; callers
    get a fast, actionable error instead of another timeout."""

    kind = "circuit"

class SecretConfirmationRequired(LLMError):
    """The request targets an external provider and carries secrets the user
    has not acknowledged yet.

    Raised only by an interactive surface (the GUI/TUI permission broker is
    active) that did not make an explicit choice. The message lists masked
    findings only; callers can inspect `.findings` for fingerprints. Plain
    non-interactive runs auto-redact instead, so a script never blocks.
    """

    kind = "secrets"

    def __init__(self, findings, provider: str = ""):
        self.findings = list(findings or ())
        self.host = str(provider or "")
        self.provider = self.host
        lines = [security_mod.format_finding(f) for f in self.findings[:8]]
        where = f" to {provider}" if provider else " to an external provider"
        super().__init__(
            "Secrets were detected in the outbound prompt" + where + ".\n"
            + "\n".join(f"  - {line}" for line in lines)
            + ("\n  - ..." if len(self.findings) > 8 else "")
            + "\nChoose Acknowledge & send as-is, Redact & send, or Cancel "
              "before this request can leave the machine.")

class _Transient(LLMError):
    """Worth retrying: model still loading, or the server is busy.

    `rate_limited` separates "provider says slow down" (429, a hosted 503)
    from "local model is still loading": the two have separate wait budgets so
    a hosted 429 never burns the 240 s model-load deadline."""

    kind = "transient"

    def __init__(self, message: str, retry_after: float | None = None,
                 rate_limited: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.rate_limited = rate_limited

__all__ = ['BudgetExceeded', 'BudgetExhausted', 'CancelledError', 'CircuitOpenError', 'ContextOverflowError', 'LLMError', 'ModelLoadError', 'RateLimitPausedError', 'RunCancelledError', 'SecretConfirmationRequired', 'TemplateError', '_Transient']
