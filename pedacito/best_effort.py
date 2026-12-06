"""Small stdlib-only helper for intentionally non-fatal operations.

Use ``best_effort(operation, logger, fallback)`` when an operation is expected
to fail occasionally and the caller already has a behavior-preserving fallback.
Only the listed exception types are caught; unexpected exceptions still
propagate, and process-control exceptions such as ``KeyboardInterrupt`` and
``SystemExit`` are never swallowed. Expected failures are logged at DEBUG with
their traceback so resilience does not make failures invisible.

``fallback`` may be a value (including ``None``) or a zero-argument callable
that computes the fallback lazily. The operation itself must be a zero-argument
callable, which keeps the common three-argument form concise:

    value = best_effort(lambda: read_optional_file(path), logger, "")
"""

from __future__ import annotations

from typing import Any, Callable, Protocol, TypeVar

T = TypeVar("T")
F = TypeVar("F")


class LoggerLike(Protocol):
    """The minimal logger interface used by :func:`best_effort`."""

    def debug(self, msg: object, *args: Any, **kwargs: Any) -> Any: ...


def best_effort(
    operation: Callable[[], T],
    logger: LoggerLike,
    fallback: F | Callable[[], F] | None = None,
    *,
    exc_types: tuple[type[Exception], ...] = (
        OSError, ValueError, RuntimeError
    ),
    context: str = "",
) -> T | F | None:
    """Run an optional operation, logging expected failures and using fallback.

    Exceptions not listed in ``exc_types`` are deliberately allowed through.
    The default handles common filesystem, data/format, and transient runtime
    failures without catching arbitrary bugs.
    """
    try:
        return operation()
    except exc_types as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        label = context or getattr(operation, "__name__", "best-effort operation")
        logger.debug("%s failed: %s", label, exc, exc_info=True)
        return fallback() if callable(fallback) else fallback
