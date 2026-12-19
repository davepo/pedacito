"""Runtime instance path and child-environment propagation helpers (WP-9508 08b).

This module sits between the frozen identity resolver in :mod:`pedacito.instances`
and the runtime surfaces that must isolate per-instance project state, discover
the selected identity, and propagate it to child processes.  It imports only
stdlib modules and :mod:`pedacito.instances`, so lightweight callers (journal,
billing, index store, safety) do not pull in config/logging.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import instances


class InstanceMismatchError(instances.InstanceSelectionError):
    """A runtime surface was handed a different instance identity than the one
    frozen/selected for this process."""


def selected_identity(env=None) -> instances.InstanceIdentity | None:
    """The frozen identity, or the environment-selected one, without freezing
    or fabricating a personal identity.

    Returns ``None`` when no instance is selected.  An invalid or missing
    selected instance raises fail-closed instead of falling back to personal.
    """
    frozen = instances.frozen_identity()
    if frozen is not None:
        return frozen
    env_map = os.environ if env is None else env
    raw = env_map.get(instances.ENV_INSTANCE, "")
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        raise instances.InstanceNameError(
            f"instance name must be a string, got {type(raw).__name__}")
    if raw == "":
        return None
    return instances.freeze_instance(name=raw, env=env_map)


def current_identity(env=None) -> instances.InstanceIdentity:
    """The active identity, materialising personal when none is selected.

    Returns the frozen identity when set, resolves/freezes a selected named
    instance, or returns the backwards-compatible personal identity without
    freezing it so unselected path helpers stay environment-dynamic.
    """
    ident = selected_identity(env=env)
    if ident is not None:
        return ident
    env_map = os.environ if env is None else env
    return instances.personal_identity(env=env_map)


def user_state_dir() -> Path:
    """Per-instance user state dir, falling back to config.USER_STATE_DIR.

    Keeping the config lookup for personal keeps existing monkeypatch-based
    tests and XDG env dynamism intact; a selected named/temporary identity
    always resolves to its frozen state_dir.
    """
    ident = selected_identity()
    if ident is not None and not ident.is_personal:
        return ident.state_dir
    from . import config as config_mod
    return Path(config_mod.USER_STATE_DIR)


def user_config_dir() -> Path:
    """Per-instance user config dir, falling back to config.user_config_dir()."""
    ident = selected_identity()
    if ident is not None and not ident.is_personal:
        return ident.config_dir
    from . import config as config_mod
    return Path(config_mod.user_config_dir())


def project_state_dir(root: Path | str) -> Path:
    """Project state directory for the active instance (legacy when personal)."""
    ident = selected_identity()
    if ident is None:
        return Path(root) / ".pedacito"
    return ident.project_state_dir(root)


def project_cache_dir(root: Path | str) -> Path:
    """Project cache directory; caches are instance-isolated state."""
    return project_state_dir(root)


def identity_payload(identity: instances.InstanceIdentity | None = None) -> dict:
    """Small wire-safe description of the active identity (no user PII)."""
    ident = identity if identity is not None else current_identity()
    return {
        "name": ident.name,
        "kind": ident.kind,
        "personal": ident.is_personal,
        "temporary": ident.temporary,
        "keyring_service": ident.keyring_service,
    }


def requested_instance_name(value) -> str | None:
    """Extract a requested instance name from a wire param/metadata value."""
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("name", value.get("instance"))
    if value is None:
        return None
    return str(value).strip()


def check_requested_instance(value, identity: instances.InstanceIdentity | None = None,
                             *, source: str = "request") -> None:
    """Fail closed when a request names a different instance than this process."""
    requested = requested_instance_name(value)
    if requested is None:
        return
    ident = identity if identity is not None else current_identity()
    if requested != ident.name:
        raise InstanceMismatchError(
            f"instance mismatch: {source} asked for {requested!r}, but this "
            f"process is bound to {ident.name!r}")


def apply_identity_env(env, identity: instances.InstanceIdentity | None = None,
                       *, source=None) -> dict:
    """Return a child environment carrying the active identity, fail-closed.

    A named/temporary identity injects ``PEDACITO_INSTANCE`` and
    ``PEDACITO_INSTANCES_DIR`` (and refuses to silently override a conflicting
    inherited value).  A frozen personal identity removes a stale
    ``PEDACITO_INSTANCE`` so the child cannot select another instance.
    """
    out = dict(env)
    ident = identity if identity is not None else selected_identity(env=source)
    if ident is None:
        return out
    sources = [out]
    if source is not None:
        sources.append(source)
    if ident.is_personal:
        for candidate in sources:
            existing_name = str(candidate.get(instances.ENV_INSTANCE) or "")
            if existing_name:
                raise InstanceMismatchError(
                    f"conflicting child instance environment: inherited "
                    f"{instances.ENV_INSTANCE}={existing_name!r}, but this "
                    "process is bound to the personal identity")
        out.pop(instances.ENV_INSTANCE, None)
        return out
    for candidate in sources:
        existing_name = str(candidate.get(instances.ENV_INSTANCE) or "")
        if existing_name and existing_name != ident.name:
            raise InstanceMismatchError(
                f"conflicting child instance environment: inherited "
                f"{instances.ENV_INSTANCE}={existing_name!r}, process identity "
                f"is {ident.name!r}")
        existing_dir = str(candidate.get(instances.ENV_INSTANCES_DIR) or "")
        if existing_dir and Path(existing_dir).expanduser() != ident.instances_dir:
            raise InstanceMismatchError(
                f"conflicting child instances directory: inherited "
                f"{instances.ENV_INSTANCES_DIR}={existing_dir!r}, process "
                f"identity uses {str(ident.instances_dir)!r}")
    out[instances.ENV_INSTANCE] = ident.name
    out[instances.ENV_INSTANCES_DIR] = str(ident.instances_dir)
    return out


__all__ = [
    "InstanceMismatchError",
    "apply_identity_env",
    "check_requested_instance",
    "current_identity",
    "identity_payload",
    "project_cache_dir",
    "project_state_dir",
    "requested_instance_name",
    "selected_identity",
    "user_config_dir",
    "user_state_dir",
]
