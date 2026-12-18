"""Public instance labels shared by local clients."""

from . import instances, isolation


def current() -> instances.InstanceIdentity:
    # Keep unselected, environment-dependent personal paths dynamic.
    return instances.frozen_identity() or instances.resolve_instance()


def runtime_status() -> dict[str, bool]:
    return isolation.isolation_status(runtime_only=True)


def runtime_label(status: dict[str, bool]) -> str:
    flags = [f"--{key.replace('_', '-')}" for key, active in status.items() if active]
    return " ".join(flags) or "isolation off"


def label(*, compact: bool = False) -> str:
    identity = current()
    name = "personal" if identity.is_personal else f"{identity.kind}: {identity.name}"
    status = runtime_status()
    mode = runtime_label(status)
    if any(status.values()):
        return f"{mode} · {name}"
    return name if compact else f"{name} · {mode}"


def window_title(title: str) -> str:
    return f"{title} — {label()}"
