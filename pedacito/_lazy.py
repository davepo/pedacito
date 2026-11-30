"""Lazy import helpers: defer heavy optional dependencies to first use.

`LazyModule` is a module-level stand-in for an optional third-party package
(`requests`, tree-sitter, ...). Attribute access *and* assignment on the
stand-in are delegated to the real package, imported on first use, so
``import pedacito.<module>`` never pays for the dependency while call sites
such as ``requests.get(...)`` and ``monkeypatch.setattr(mod.requests, ...)``
keep working unchanged (a bare global name is still a real module global, so
``LOAD_GLOBAL`` finds the stand-in; only the package itself is deferred).
"""

from __future__ import annotations

import importlib


class LazyModule:
    """A transparent lazy stand-in for one optional import."""

    __slots__ = ("_import_name", "_real")

    def __init__(self, import_name: str):
        object.__setattr__(self, "_import_name", import_name)
        object.__setattr__(self, "_real", None)

    def _resolve(self):
        real = self._real
        if real is None:
            real = importlib.import_module(self._import_name)
            object.__setattr__(self, "_real", real)
        return real

    def __getattr__(self, name):
        return getattr(self._resolve(), name)

    def __setattr__(self, name, value):
        setattr(self._resolve(), name, value)

    def __repr__(self) -> str:
        return f"<LazyModule {self._import_name!r}>"
