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
    if "/" in spec:
        service, account = spec.split("/", 1)
        service = service.strip() or DEFAULT_SERVICE
        account = account.strip()
    else:
        service, account = DEFAULT_SERVICE, spec
    if not account:
        return None
    if not _is_pedacito_service(service):
        raise SecretStoreError(
            f"keyring service {service!r} is outside the pedacito namespace; "
            "only services scoped to 'pedacito' (e.g. 'pedacito', "
            "'pedacito-mcp-oauth') may be read via a keyring reference")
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
    _require_pedacito_service(service)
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
    _require_pedacito_service(service)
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
    _require_pedacito_service(service)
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


def resolve_api_key(
    api_key: str = "",
    api_key_env: str = "",
    api_key_keyring: str = "",
) -> str:
    """Resolve an API key from ``api_key_env``, ``api_key_keyring``, or
    ``api_key`` (including ``keyring:<service>/<account>``).

    Precedence:
      1. ``api_key_env`` (when set and non-empty in ``os.environ``; if
         ``api_key_env`` is set by itself without keyring/inline fallback,
         matches legacy ``os.environ.get(env, "")``).
      2. ``api_key_keyring``
      3. ``api_key`` (resolving ``keyring:...`` if present, else literal)
    """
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
