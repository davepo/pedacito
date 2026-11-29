"""Lazy compatibility access to names formerly defined in ``pedacito.cli``."""

from __future__ import annotations

from functools import wraps
from importlib import import_module


def _runtime():
    dispatch = import_module("pedacito.cli.dispatch")

    return dispatch._load_runtime()


def resolve(name: str):
    if name == "_main":
        dispatch = import_module("pedacito.cli.dispatch")
        return dispatch._main
    parser = import_module("pedacito.cli.parser")

    if hasattr(parser, name):
        return getattr(parser, name)
    namespace = _runtime()
    try:
        value = namespace[name]
    except KeyError as exc:
        raise AttributeError(f"module 'pedacito.cli' has no attribute {name!r}") from exc
    if callable(value) and not isinstance(value, type):
        @wraps(value)
        def forwarded(*args, **kwargs):
            import_module("pedacito.cli.dispatch")._sync_runtime_overrides()
            return value(*args, **kwargs)

        return forwarded
    return value


def names() -> set[str]:
    parser = import_module("pedacito.cli.parser")

    return set(vars(parser)) | set(_runtime())


__all__ = ["_runtime", "resolve", "names"]
