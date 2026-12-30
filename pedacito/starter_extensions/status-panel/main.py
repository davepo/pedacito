"""Starter status/panel extension (WP-91002 Part A).

The smallest useful panel extension: ``register(ctx)`` mounts one
deterministic status provider through the scoped ``ExtensionContext`` API.
No third-party dependencies, no network, no secrets, no timers -- every
output is a constant, so two loads render byte-identical panels.

The primary contract is ``ctx.register_panel(name, provider, ...)``. To keep
this example loadable across contract revisions, registration falls back to a
listener/hook when the context does not expose panels, and reports honestly
when neither surface exists. Nothing runs at startup: this file is only
executed after a user explicitly installs and enables the extension.
"""

from __future__ import annotations

PANEL_NAME = "status-panel"
PANEL_TITLE = "Status panel"

# Deterministic, offline status lines. A panel is a read-only view; it never
# probes hardware, reads credentials or opens files here.
STATUS_LINES = (
    "Pedacito core: ready",
    "Extensions: managed (unwound deterministically on unload)",
    "Mode: offline starter example",
)


class StatusPanelProvider:
    """One panel row source; callable and object-shaped for both contract
    styles (``provider`` or ``provider.render(...)``)."""

    kind = "panel"
    name = PANEL_NAME
    title = PANEL_TITLE

    def snapshot(self) -> dict:
        """The full panel payload (deterministic; no side effects)."""
        return {
            "name": PANEL_NAME,
            "title": PANEL_TITLE,
            "kind": "panel",
            "ok": True,
            "lines": list(STATUS_LINES),
        }

    def render(self, *_args, **_kwargs) -> dict:
        return self.snapshot()

    def __call__(self, *_args, **_kwargs) -> dict:
        return self.snapshot()


def register(ctx) -> dict:
    """Mount the panel on the scoped ``ExtensionContext``.

    Preference order:
      1. ``ctx.register_panel(name, provider)`` (the documented contract;
         ``dependencies=()`` stays the default).
      2. ``ctx.register_listener`` / ``ctx.register_hook`` (older revisions).
      3. An honest ``{"ok": False, ...}`` report -- never a crash.

    Any exception from the context itself is reported, not raised, so a
    malformed host can never break this starter example's host loop.
    """
    provider = StatusPanelProvider()
    register_panel = getattr(ctx, "register_panel", None)
    if callable(register_panel):
        try:
            register_panel(PANEL_NAME, provider)
            return {"ok": True, "kind": "panel", "name": PANEL_NAME}
        except TypeError:
            # A stricter signature (extra required args) is not this
            # extension's contract; fall through to the listener surface.
            pass
        except Exception as exc:  # host-side failure: report, don't raise
            return {"ok": False, "kind": "panel", "name": PANEL_NAME,
                    "detail": f"{type(exc).__name__}: {exc}"}
    for attr in ("register_listener", "register_hook"):
        fn = getattr(ctx, attr, None)
        if callable(fn):
            try:
                fn(PANEL_NAME, provider)
                return {"ok": True, "kind": attr.replace("register_", ""),
                        "name": PANEL_NAME}
            except Exception as exc:
                return {"ok": False, "kind": attr.replace("register_", ""),
                        "name": PANEL_NAME,
                        "detail": f"{type(exc).__name__}: {exc}"}
    return {"ok": False, "kind": "none", "name": PANEL_NAME,
            "detail": "the extension context exposes no panel/listener API"}
