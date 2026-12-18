"""Public instance labels shared by local clients."""

from . import instances


def current() -> instances.InstanceIdentity:
    # Keep unselected, environment-dependent personal paths dynamic.
    return instances.frozen_identity() or instances.resolve_instance()


def label(*, compact: bool = False) -> str:
    identity = current()
    if identity.is_personal:
        return "personal [guard]" if compact else "personal · cleanup protected"
    return f"{identity.kind}: {identity.name} · isolated state"


def window_title(title: str) -> str:
    return f"{title} — {label()}"
