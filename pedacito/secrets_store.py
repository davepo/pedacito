"""Optional OS keychain credential resolution via ``keyring``.

Core Pedacito has zero keychain dependencies. When ``keyring`` is installed
(``pip install "pedacito[keyring]"``), profiles can reference credentials via:

  * ``api_key = "keyring:<service>/<account>"`` (or ``"keyring:<account>"``
    using the default service ``"pedacito"``), or
  * ``api_key_keyring = "<service>/<account>"`` (or ``"<account>"``).

``keyring`` is always imported lazily inside the helper functions so installs
without the optional extra never pay import cost or fail at startup.
"""

from __future__ import annotations

import os
import threading
import time

KEYRING_PREFIX = "keyring:"
DEFAULT_SERVICE = "pedacito"
INSTALL_HINT = 'Install optional OS keyring support with: pip install "pedacito[keyring]"'

# A blocking OS keyring IPC (D-Bus Secret Service, macOS Keychain, Windows
# Credential Manager) can hang forever on a headless host; bound every call so
# a credential resolution never wedges the run. Cache reads for a short window
# so repeated lookups (a warm prompt, an MCP token refresh) don't re-enter the
# keyring IPC on every turn.
_KEYRING_TIMEOUT = 5.0
_CACHE_TTL = 5.0
_cache_lock = threading.Lock()
_cache: dict[tuple[str, str], tuple[float, str]] = {}


class SecretStoreError(RuntimeError):
    """Raised when a keyring-backed credential cannot be resolved."""


def is_keyring_ref(value: str | None) -> bool:
    """True when ``value`` uses the ``keyring:...`` reference syntax."""
    return isinstance(value, str) and value.strip().lower().startswith(KEYRING_PREFIX)


def _is_pedacito_service(service: str) -> bool:
    """True when `service` lives in the pedacito keyring namespace, so a keyring
    reference can never reach another application's OS keychain entries
    (``chrome``, ``login``, ``aws``, ...)."""
    svc = str(service or "").strip().lower()
    return bool(svc) and (
        svc == "pedacito"
        or svc.startswith("pedacito:")
        or svc.startswith("pedacito-")
        or svc.startswith("pedacito."))


def active_keyring_service() -> str:
    """The OS keyring service for this process's active instance identity.

    Personal/unselected keeps the historical ``"pedacito"`` service; a named
    or temporary instance uses its frozen ``keyring_service`` namespace. A
    selected-but-invalid instance fails closed (never falls back to personal).
    """
    try:
        from . import instances
        frozen = instances.frozen_identity()
        if frozen is not None:
            return frozen.keyring_service
        raw = os.environ.get(instances.ENV_INSTANCE, "")
        if raw == "":
            return DEFAULT_SERVICE
        return instances.resolve_instance(raw).keyring_service
    except SecretStoreError:
        raise
    except Exception as exc:
        raise SecretStoreError(f"cannot resolve instance keyring namespace: {exc}") from exc


def _require_active_service(service: str) -> None:
    """Validate a service name against the active instance's keyring namespace."""
    _require_pedacito_service(service)
    active = active_keyring_service()
    svc = str(service or "").strip().lower()
    act = str(active or "").strip().lower()
    if act != DEFAULT_SERVICE:
        allowed = (svc == act or svc.startswith(f"{act}.")
                   or svc.startswith(f"{act}-"))
        if not allowed:
            raise SecretStoreError(
                f"keyring service {service!r} is outside this instance's "
                f"namespace {active!r}")
    elif svc.startswith("pedacito.instance."):
        raise SecretStoreError(
            f"keyring service {service!r} belongs to another pedacito "
            "instance; the active identity is personal")


def parse_keyring_ref(ref: str | None, *, allow_bare: bool = False) -> tuple[str, str] | None:
    """Parse ``keyring:<service>/<account>`` (or ``<service>/<account>`` when
    ``allow_bare=True``) into ``(service, account)``.

    If no ``/`` separator is present, defaults the service to ``"pedacito"``.
    Returns ``None`` when ``ref`` is empty or not a keyring reference. The
    service must be namespace-scoped to ``pedacito``; an arbitrary OS keyring
    service is rejected with :class:`SecretStoreError`.
    """
    raw = str(ref or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if low.startswith(KEYRING_PREFIX):
        spec = raw[len(KEYRING_PREFIX):].strip()
    elif allow_bare:
        spec = raw
    else:
        return None
    if not spec:
        return None
    default_service = active_keyring_service()
    if "/" in spec:
        service, account = spec.split("/", 1)
        service = service.strip() or default_service
        account = account.strip()
    else:
        service, account = default_service, spec
    if not account:
        return None
    if not _is_pedacito_service(service):
        raise SecretStoreError(
            f"keyring service {service!r} is outside the pedacito namespace; "
            "only services scoped to 'pedacito' (e.g. 'pedacito', "
            "'pedacito-mcp-oauth') may be read via a keyring reference")
    _require_active_service(service)
    return (service, account)


def _call_with_timeout(fn, *args):
    """Run the blocking keyring call `fn(*args)` on a daemon worker thread with
    a bounded timeout, failing cleanly instead of hanging on a headless D-Bus
    Secret Service forever. Any exception the worker raises is re-raised on the
    caller's thread."""
    box: dict = {}

    def _run() -> None:
        try:
            box["value"] = fn(*args)
        except Exception as exc:  # noqa: BLE001 - re-raised on the caller thread
            box["error"] = exc

    worker = threading.Thread(target=_run, name="pedacito-keyring", daemon=True)
    worker.start()
    worker.join(_KEYRING_TIMEOUT)
    if worker.is_alive():
        raise SecretStoreError(
            "OS keyring did not respond within "
            f"{_KEYRING_TIMEOUT:g}s (a headless D-Bus Secret Service can hang "
            "forever); giving up rather than blocking")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _cache_get(service: str, account: str) -> str | None:
    key = (str(service), str(account))
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < _CACHE_TTL:
            return hit[1]
    return None


def _cache_put(service: str, account: str, value: str) -> None:
    key = (str(service), str(account))
    with _cache_lock:
        _cache[key] = (time.monotonic(), value)


def _cache_invalidate(service: str, account: str) -> None:
    key = (str(service), str(account))
    with _cache_lock:
        _cache.pop(key, None)


def _load_keyring():
    """Lazily import ``keyring`` or raise :class:`SecretStoreError` with a
    clear install hint."""
    try:
        import keyring  # type: ignore[import-not-found]
    except ImportError as exc:
        raise SecretStoreError(
            f"A keyring credential was configured, but the `keyring` package is not installed. "
            f"{INSTALL_HINT}"
        ) from exc
    return keyring


def _require_pedacito_service(service: str) -> None:
    if not _is_pedacito_service(service):
        raise SecretStoreError(
            f"keyring service {service!r} is outside the pedacito namespace; "
            "only services scoped to 'pedacito' (e.g. 'pedacito', "
            "'pedacito-mcp-oauth') may be accessed")


def get_secret(service: str, account: str) -> str:
    """Read a secret from the OS keyring; returns ``""`` if not stored."""
    _require_active_service(service)
    # Resolve the backend first (a cheap import once loaded) so a cache hit can
    # never mask a keyring that is missing/uninstalled; only the *blocking IPC*
    # (`get_password`) is short-circuited by the cache.
    kr = _load_keyring()
    cached = _cache_get(service, account)
    if cached is not None:
        return cached
    try:
        val = _call_with_timeout(kr.get_password, service, account)
    except SecretStoreError:
        raise
    except Exception as exc:
        raise SecretStoreError(
            f"Could not read keyring entry {service}/{account}: {exc}"
        ) from exc
    out = str(val or "")
    _cache_put(service, account, out)
    return out


def set_secret(service: str, account: str, secret: str) -> None:
    """Store a secret in the OS keyring."""
    _require_active_service(service)
    kr = _load_keyring()
    try:
        _call_with_timeout(kr.set_password, service, account, secret)
    except SecretStoreError:
        raise
    except Exception as exc:
        raise SecretStoreError(
            f"Could not store keyring entry {service}/{account}: {exc}"
        ) from exc
    _cache_invalidate(service, account)


def delete_secret(service: str, account: str) -> None:
    """Delete a secret from the OS keyring (missing entries are ignored)."""
    _require_active_service(service)
    kr = _load_keyring()
    not_found = getattr(getattr(kr, "errors", None), "PasswordDeleteError", None)
    try:
        _call_with_timeout(kr.delete_password, service, account)
    except SecretStoreError:
        raise
    except Exception as exc:
        if not_found is not None and isinstance(exc, not_found):
            _cache_invalidate(service, account)
            return
        raise SecretStoreError(
            f"Could not delete keyring entry {service}/{account}: {exc}"
        ) from exc
    _cache_invalidate(service, account)


def resolve_keyring_ref(ref: str, *, allow_bare: bool = False) -> str:
    """Resolve a keyring reference string to its stored secret."""
    parsed = parse_keyring_ref(ref, allow_bare=allow_bare)
    if parsed is None:
        return ""
    service, account = parsed
    return get_secret(service, account)


def _resolve_api_key_raw(
    api_key: str = "",
    api_key_env: str = "",
    api_key_keyring: str = "",
) -> str:
    env = str(api_key_env or "").strip()
    if env:
        val = os.environ.get(env, "")
        if val or (not api_key_keyring and not api_key):
            return val
    kr_field = str(api_key_keyring or "").strip()
    if kr_field:
        return resolve_keyring_ref(kr_field, allow_bare=True)
    raw_key = str(api_key or "")
    if is_keyring_ref(raw_key):
        return resolve_keyring_ref(raw_key, allow_bare=False)
    return raw_key


def resolve_api_key(
    api_key: str = "",
    api_key_env: str = "",
    api_key_keyring: str = "",
    *,
    surrogate: bool = False,
    approved_hosts=(),
    name: str = "",
) -> str:
    """Resolve an API key from ``api_key_env``, ``api_key_keyring``, or
    ``api_key`` (including ``keyring:<service>/<account>``).

    Precedence:
      1. ``api_key_env`` (when set and non-empty in ``os.environ``; if
         ``api_key_env`` is set by itself without keyring/inline fallback,
         matches legacy ``os.environ.get(env, "")``).
      2. ``api_key_keyring``
      3. ``api_key`` (resolving ``keyring:...`` if present, else literal)

    With ``surrogate=True`` the raw value is registered host-side and only an
    opaque ``pdc-surrogate-...`` handle is returned, so callers that expose a
    credential to a model/tool/child payload never hold the real secret.
    """
    value = _resolve_api_key_raw(api_key, api_key_env, api_key_keyring)
    if not surrogate or not value:
        return value
    return credential_surrogate_handle(
        value, name=name or str(api_key_env or "api_key"),
        approved_hosts=approved_hosts)


def credential_surrogate_handle(secret: str, *, name: str = "",
                                approved_hosts=()) -> str:
    """Register ``secret`` host-side and return only its opaque handle."""
    from . import surrogate_proxy
    return surrogate_proxy.derive_surrogate(
        secret, name=name, approved_hosts=approved_hosts)


def resolve_api_key_surrogate(
    api_key: str = "",
    api_key_env: str = "",
    api_key_keyring: str = "",
    *,
    approved_hosts=(),
    name: str = "",
) -> str:
    """Resolve a configured API key to an opaque surrogate handle only."""
    return resolve_api_key(
        api_key=api_key, api_key_env=api_key_env,
        api_key_keyring=api_key_keyring, surrogate=True,
        approved_hosts=approved_hosts, name=name)


def surrogate_env_for_config(cfg, *, approved_hosts=(), name: str = "") -> dict:
    """Return ``{env_var: surrogate_handle}`` for a config's hosted API key.

    The destination host is derived from ``cfg.base_url`` (when present) and
    merged with any explicit ``approved_hosts``.  Raw secrets never leave the
    host process: only opaque handles are returned for child/tool environments.
    """
    if cfg is None:
        return {}
    env_name = str(getattr(cfg, "api_key_env", "") or "").strip()
    if not env_name:
        return {}
    hosts = list(approved_hosts or ())
    base_url = str(getattr(cfg, "base_url", "") or "").strip()
    if base_url:
        try:
            from urllib.parse import urlsplit
            host = (urlsplit(base_url).hostname or "").strip().lower()
            if host and host not in hosts:
                hosts.append(host)
        except ValueError:
            pass
    handle = resolve_api_key_surrogate(
        api_key=str(getattr(cfg, "api_key", "") or ""),
        api_key_env=env_name,
        api_key_keyring=str(getattr(cfg, "api_key_keyring", "") or ""),
        approved_hosts=tuple(hosts),
        name=name or env_name,
    )
    return {env_name: handle} if handle else {}


# ---------------------------------------------------------------- named slots
# WP-9012 (F-04): labeled, per-provider credential slots. Each lives under the
# `pedacito` keyring service with an account derived from its id, so a named
# credential can never collide with an MCP-oauth or profile entry, and is never
# read from or written to a foreign OS keychain service.

_CREDENTIAL_ACCOUNT_PREFIX = "credential:"


def credential_keyring_account(cred_id: str) -> str:
    """The OS keyring account (under service ``"pedacito"``) for a named slot."""
    return _CREDENTIAL_ACCOUNT_PREFIX + str(cred_id or "").strip()


def store_named_credential(cred_id: str, secret: str) -> str:
    """Store a named credential's secret in the OS keyring (service
    ``"pedacito"``). Returns the keyring account used. The secret value is
    never written to a config file."""
    account = credential_keyring_account(cred_id)
    set_secret(active_keyring_service(), account, str(secret or ""))
    return account


def resolve_named_credential(cred_id: str, spec: dict | None = None) -> str:
    """Resolve a named credential's secret value (never logged or returned in
    lists). ``spec`` is the optional ``[credentials.<id>]`` body: an
    ``api_key_env`` wins, then an explicit ``api_key_keyring`` account, then
    the canonical ``credential:<id>`` account. Returns ``""`` when unset."""
    spec = spec if isinstance(spec, dict) else {}
    env = str(spec.get("api_key_env") or "").strip()
    if env:
        return os.environ.get(env, "")
    kr = str(spec.get("api_key_keyring") or "").strip()
    if kr:
        return resolve_keyring_ref(kr, allow_bare=True)
    return get_secret(active_keyring_service(),
                      credential_keyring_account(cred_id))


def delete_named_credential(cred_id: str) -> None:
    """Delete a named credential's secret from the OS keyring (missing is ok)."""
    delete_secret(active_keyring_service(), credential_keyring_account(cred_id))


def list_named_credentials(credentials=None) -> list[dict]:
    """Status for each named credential slot: ``kind`` is one of ``"keyring"``,
    ``"env"``, ``"missing"`` (plus ``env`` carries the variable name). Secret
    values are NEVER included."""
    credentials = credentials if isinstance(credentials, dict) else {}
    rows: list[dict] = []
    for cred_id in sorted(str(k) for k in credentials):
        spec = credentials[cred_id]
        spec = spec if isinstance(spec, dict) else {}
        env = str(spec.get("api_key_env") or "").strip()
        row = {
            "id": cred_id,
            "provider": str(spec.get("provider") or ""),
            "label": str(spec.get("label") or ""),
            "billing_mode": str(spec.get("billing_mode") or "payg"),
            "env": env,
            "kind": "missing",
        }
        if env:
            row["kind"] = "env" if os.environ.get(env) else "missing_env"
        else:
            try:
                if get_secret(active_keyring_service(),
                              credential_keyring_account(cred_id)):
                    row["kind"] = "keyring"
            except SecretStoreError:
                row["kind"] = "missing"
        rows.append(row)
    return rows
