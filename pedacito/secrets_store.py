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

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path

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


# ------------------------------------------------- encrypted headless store
# WP-91004: an encrypted file-backed credential store for headless enterprise
# deployments.  It uses the core ``cryptography`` dependency (AES-GCM) lazily,
# writes owner-only files (0600) atomically, and **fails closed** on corruption,
# missing key material, or an unwritable/unavailable path: there is ZERO
# plaintext fallback anywhere in this path.

ENCRYPTED_STORE_PREFIXES = (
    "credential-store:",
    "encrypted-store:",
    "store:",
    "headless:",
    "encrypted:",
)
ENCRYPTED_STORE_FORMAT = "pedacito-credential-store/1"
ENCRYPTED_STORE_AAD = b"pedacito.credential-store.v1"
ENCRYPTED_STORE_KEY_ENV = "PEDACITO_CREDENTIAL_STORE_KEY"
_PBKDF2_ITERATIONS = 210_000


def is_encrypted_store_ref(value: str | None) -> bool:
    """True when ``value`` uses an ``encrypted store`` credential reference."""
    if not isinstance(value, str):
        return False
    low = value.strip().lower()
    return any(low.startswith(prefix) for prefix in ENCRYPTED_STORE_PREFIXES)


def _default_store_path(store_path=None, cfg=None) -> Path:
    raw = str(store_path or "").strip()
    if not raw and cfg is not None:
        raw = str(getattr(cfg, "credential_store_path", "") or "").strip()
    if raw:
        return Path(raw).expanduser()
    try:
        from . import config as _config_mod
        return Path(_config_mod.USER_CONFIG).parent / "credentials.enc"
    except Exception:
        return Path.home() / ".config" / "pedacito" / "credentials.enc"


def _key_env_name(key_env=None, cfg=None) -> str:
    raw = str(key_env or "").strip()
    if not raw and cfg is not None:
        raw = str(getattr(cfg, "credential_store_key_env", "") or "").strip()
    return raw or ENCRYPTED_STORE_KEY_ENV


def _chmod_private(path: Path, mode: int = 0o600) -> None:
    try:
        os.chmod(path, mode)
    except OSError as exc:
        raise SecretStoreError(
            f"could not enforce {oct(mode)} permissions on credential store "
            f"{path}: {exc}") from exc


def _load_aead():
    """Lazily import AESGCM; never at module import time."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:  # pragma: no cover - core dependency normally present
        raise SecretStoreError(
            "encrypted credential store requires the `cryptography` package "
            "(a core Pedacito dependency); failing closed with no plaintext "
            "fallback") from exc
    return AESGCM


class EncryptedCredentialStore:
    """Authenticated-encryption file credential store (owner-only, fail closed).

    The whole credential mapping is serialized and encrypted with AES-256-GCM;
    the envelope contains only KDF metadata, nonce and ciphertext.  The master
    key comes from ``key_env`` (default ``PEDACITO_CREDENTIAL_STORE_KEY``), an
    explicit ``key`` argument, or an owner-only sidecar ``<path>.key`` file
    generated on first write.  Reads/writes on a corrupt, unreadable, invalid
    or unwritable store raise :class:`SecretStoreError`; the raw file is never
    interpreted as plaintext.
    """

    def __init__(
        self,
        path=None,
        *,
        key_env: str = ENCRYPTED_STORE_KEY_ENV,
        key: str | bytes | None = None,
        cfg=None,
        iterations: int = _PBKDF2_ITERATIONS,
    ) -> None:
        self.path = _default_store_path(path, cfg)
        self.key_env = _key_env_name(key_env, cfg)
        self._explicit_key = key
        self.iterations = int(iterations or _PBKDF2_ITERATIONS)

    @property
    def key_path(self) -> Path:
        return self.path.with_name(self.path.name + ".key")

    def _key_material(self, *, create: bool = False) -> bytes:
        if self._explicit_key:
            raw = (self._explicit_key.encode("utf-8")
                   if isinstance(self._explicit_key, str)
                   else bytes(self._explicit_key))
            if not raw:
                raise SecretStoreError(
                    "encrypted credential store key is empty; failing closed")
            return raw
        env_val = os.environ.get(self.key_env, "")
        if env_val:
            raw = env_val.encode("utf-8")
            if not raw:
                raise SecretStoreError(
                    f"{self.key_env} is empty; failing closed")
            return raw
        kp = self.key_path
        if kp.exists():
            try:
                raw = kp.read_bytes().strip()
            except OSError as exc:
                raise SecretStoreError(
                    f"encrypted credential store key file {kp} could not be "
                    f"read: {exc}") from exc
            if not raw:
                raise SecretStoreError(
                    f"encrypted credential store key file {kp} is empty; "
                    "failing closed")
            return raw
        if not create:
            raise SecretStoreError(
                f"encrypted credential store key unavailable: set "
                f"{self.key_env} or create the owner-only key file {kp}; "
                "refusing any plaintext fallback")
        # Create an owner-only sidecar key file atomically.
        try:
            kp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            raw = secrets.token_urlsafe(32).encode("utf-8")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(str(kp), flags, 0o600)
            try:
                os.write(fd, raw)
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            _chmod_private(kp, 0o600)
            return raw
        except FileExistsError:
            return self._key_material(create=False)
        except OSError as exc:
            raise SecretStoreError(
                f"encrypted credential store key file {kp} could not be "
                f"created: {exc}") from exc

    def _derive_key(self, material: bytes, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac(
            "sha256", material, salt, self.iterations, dklen=32)

    def _read_entries(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        if not self.path.is_file():
            raise SecretStoreError(
                f"encrypted credential store path {self.path} is not a file")
        try:
            raw_text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise SecretStoreError(
                f"encrypted credential store {self.path} could not be read: "
                f"{exc}") from exc
        try:
            envelope = json.loads(raw_text)
        except (TypeError, ValueError) as exc:
            raise SecretStoreError(
                f"encrypted credential store {self.path} is corrupt or not "
                "an encrypted envelope; refusing plaintext fallback") from exc
        if not isinstance(envelope, dict)                 or envelope.get("format") != ENCRYPTED_STORE_FORMAT:
            raise SecretStoreError(
                f"encrypted credential store {self.path} has an invalid or "
                "unencrypted envelope; refusing plaintext fallback")
        try:
            iterations = int(envelope.get("iterations") or self.iterations)
            salt = base64.b64decode(str(envelope.get("salt") or ""), validate=True)
            nonce = base64.b64decode(str(envelope.get("nonce") or ""), validate=True)
            ciphertext = base64.b64decode(
                str(envelope.get("ciphertext") or ""), validate=True)
        except Exception as exc:
            raise SecretStoreError(
                f"encrypted credential store {self.path} envelope is corrupt: "
                f"{exc}") from exc
        if not salt or not nonce or not ciphertext:
            raise SecretStoreError(
                f"encrypted credential store {self.path} envelope is missing "
                "ciphertext fields")
        material = self._key_material(create=False)
        key = hashlib.pbkdf2_hmac(
            "sha256", material, salt, iterations, dklen=32)
        AESGCM = _load_aead()
        try:
            plaintext = AESGCM(key).decrypt(
                nonce, ciphertext, ENCRYPTED_STORE_AAD)
            entries = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise SecretStoreError(
                f"encrypted credential store {self.path} could not be "
                f"decrypted (corrupt store or wrong key): {exc}") from exc
        if not isinstance(entries, dict):
            raise SecretStoreError(
                f"encrypted credential store {self.path} payload is not a map")
        out: dict[str, str] = {}
        for k, v in entries.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise SecretStoreError(
                    f"encrypted credential store {self.path} payload is corrupt")
            out[k] = v
        return out

    def _write_entries(self, entries: dict[str, str]) -> None:
        AESGCM = _load_aead()
        material = self._key_material(create=True)
        salt = os.urandom(16)
        nonce = os.urandom(12)
        iterations = self.iterations
        key = hashlib.pbkdf2_hmac(
            "sha256", material, salt, iterations, dklen=32)
        plaintext = json.dumps(
            dict(sorted(entries.items())), separators=(",", ":"),
            ensure_ascii=False).encode("utf-8")
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, ENCRYPTED_STORE_AAD)
        envelope = {
            "format": ENCRYPTED_STORE_FORMAT,
            "kdf": "pbkdf2-sha256",
            "iterations": iterations,
            "salt": base64.b64encode(salt).decode("ascii"),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }
        payload = json.dumps(envelope, separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
        try:
            if self.path.exists():
                existing_mode = self.path.stat().st_mode
                if (existing_mode & 0o200) == 0:
                    raise SecretStoreError(
                        f"encrypted credential store {self.path} is not "
                        "writable (owner write bit unset)")
            parent = self.path.parent
            if parent.exists():
                if not parent.is_dir():
                    raise SecretStoreError(
                        f"encrypted credential store parent {parent} is not "
                        "a directory")
                if (parent.stat().st_mode & 0o200) == 0:
                    raise SecretStoreError(
                        f"encrypted credential store directory {parent} is "
                        "not writable (owner write bit unset)")
        except SecretStoreError:
            raise
        except OSError as exc:
            raise SecretStoreError(
                f"encrypted credential store {self.path} is unavailable: "
                f"{exc}") from exc
        tmp_path = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(str(tmp_path),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, payload)
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            _chmod_private(tmp_path, 0o600)
            from . import fileio as _fileio
            _fileio._os_replace(tmp_path, self.path)
            _chmod_private(self.path, 0o600)
        except SecretStoreError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except OSError as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise SecretStoreError(
                f"encrypted credential store {self.path} could not be written: "
                f"{exc}") from exc

    def get(self, name: str) -> str:
        key = str(name or "").strip()
        if not key:
            return ""
        return self._read_entries().get(key, "")

    def set(self, name: str, secret: str) -> None:
        key = str(name or "").strip()
        if not key:
            raise SecretStoreError("credential name is required")
        entries = self._read_entries()
        entries[key] = str(secret or "")
        self._write_entries(entries)

    def delete(self, name: str) -> bool:
        key = str(name or "").strip()
        if not key:
            return False
        entries = self._read_entries()
        if key not in entries:
            return False
        entries.pop(key)
        self._write_entries(entries)
        return True

    def list_names(self) -> list[str]:
        return sorted(self._read_entries().keys())

    def exists(self, name: str) -> bool:
        key = str(name or "").strip()
        return bool(key) and key in self._read_entries()

    def status(self) -> dict:
        """Read-only metadata; never returns secret values."""
        try:
            names = self.list_names()
            corrupt = False
            err = ""
        except SecretStoreError as exc:
            names = []
            corrupt = True
            err = str(exc)
        mode = None
        try:
            if self.path.exists():
                mode = oct(self.path.stat().st_mode & 0o777)
        except OSError:
            mode = None
        return {
            "path": str(self.path),
            "exists": self.path.exists(),
            "key_path": str(self.key_path),
            "key_env": self.key_env,
            "names": names,
            "corrupt": corrupt,
            "error": err,
            "mode": mode,
            "encrypted": True,
            "plaintext_fallback": False,
        }


# Common aliases for the encrypted headless credential store API.
CredentialStoreError = SecretStoreError
HeadlessCredentialStore = EncryptedCredentialStore
FileCredentialStore = EncryptedCredentialStore


def get_encrypted_credential_store(
    path=None, *, key_env: str = ENCRYPTED_STORE_KEY_ENV,
    cfg=None, key=None,
) -> EncryptedCredentialStore:
    """Factory for the encrypted headless credential store."""
    return EncryptedCredentialStore(
        path, key_env=_key_env_name(key_env, cfg), cfg=cfg, key=key)


def _store_entry_name(provider: str, credential_id: str = "") -> str:
    prov = str(provider or "").strip().lower().replace("_", "-")
    cid = str(credential_id or "").strip()
    if prov and cid:
        return f"{prov}:{cid}"
    if cid:
        return cid
    return prov or "default"


def store_enterprise_credential(
    provider: str,
    credential_id: str,
    secret: str,
    *,
    path=None,
    key_env: str = ENCRYPTED_STORE_KEY_ENV,
    cfg=None,
) -> str:
    """Encrypt and store an enterprise credential; returns its opaque ref.

    The returned reference has no secret material (``store:<provider>:<id>``).
    Raises :class:`SecretStoreError` fail-closed when the store is unavailable
    or unwritable; there is no plaintext fallback.
    """
    store = EncryptedCredentialStore(
        _default_store_path(path, cfg) if (path or cfg is not None) else None,
        key_env=_key_env_name(key_env, cfg), cfg=cfg)
    name = _store_entry_name(provider, credential_id)
    store.set(name, str(secret or ""))
    return f"store:{name}"


store_headless_credential = store_enterprise_credential


def delete_enterprise_credential(
    provider: str,
    credential_id: str = "",
    *,
    path=None,
    key_env: str = ENCRYPTED_STORE_KEY_ENV,
    cfg=None,
) -> bool:
    store = EncryptedCredentialStore(
        _default_store_path(path, cfg) if (path or cfg is not None) else None,
        key_env=_key_env_name(key_env, cfg), cfg=cfg)
    return store.delete(_store_entry_name(provider, credential_id))


def list_enterprise_credentials(
    *,
    path=None,
    key_env: str = ENCRYPTED_STORE_KEY_ENV,
    cfg=None,
) -> list[str]:
    store = EncryptedCredentialStore(
        _default_store_path(path, cfg) if (path or cfg is not None) else None,
        key_env=_key_env_name(key_env, cfg), cfg=cfg)
    return store.list_names()


def _parse_encrypted_ref(ref: str) -> str:
    raw = str(ref or "").strip()
    low = raw.lower()
    for prefix in ENCRYPTED_STORE_PREFIXES:
        if low.startswith(prefix):
            return raw[len(prefix):].strip()
    return raw


def resolve_encrypted_store_ref(
    ref: str,
    *,
    path=None,
    key_env: str = ENCRYPTED_STORE_KEY_ENV,
    cfg=None,
    provider: str = "",
) -> str:
    """Resolve a ``store:<provider>:<id>`` / ``credential-store:...`` reference."""
    spec = _parse_encrypted_ref(ref)
    if not spec:
        raise SecretStoreError("empty encrypted credential store reference")
    store = EncryptedCredentialStore(
        _default_store_path(path, cfg) if (path or cfg is not None) else None,
        key_env=_key_env_name(key_env, cfg), cfg=cfg)
    entries = store._read_entries()
    candidates = [spec]
    prov = str(provider or "").strip().lower().replace("_", "-")
    if prov and ":" not in spec:
        candidates.insert(0, f"{prov}:{spec}")
    for name in candidates:
        if name in entries:
            return entries[name]
    return ""


def resolve_enterprise_credential(
    provider: str,
    *,
    credential_id: str = "",
    ref: str = "",
    path=None,
    key_env: str = ENCRYPTED_STORE_KEY_ENV,
    cfg=None,
) -> str:
    """Resolve an enterprise credential from the encrypted headless store.

    Fail-closed: an explicitly configured reference/id that is missing raises
    :class:`SecretStoreError`; corrupt/unavailable stores raise rather than
    falling back to plaintext.  With no explicit ref, returns ``""`` when the
    provider entry is absent.
    """
    prov = str(provider or "").strip().lower().replace("_", "-")
    cid = str(credential_id or "").strip()
    raw_ref = str(ref or "").strip()
    store_cfg = cfg
    if not raw_ref and cfg is not None:
        for attr in ("enterprise_credential_ref", "enterprise_credential_id"):
            val = str(getattr(cfg, attr, "") or "").strip()
            if val:
                raw_ref = val if attr.endswith("_ref") else ""
                if attr.endswith("_id") and not cid:
                    cid = val
    if raw_ref and is_encrypted_store_ref(raw_ref):
        return resolve_encrypted_store_ref(
            raw_ref, path=path, key_env=key_env, cfg=store_cfg,
            provider=prov)
    if raw_ref:
        # Non-store refs are treated as an account id inside the store.
        cid = raw_ref
    store = EncryptedCredentialStore(
        _default_store_path(path, store_cfg)
        if (path or store_cfg is not None) else None,
        key_env=_key_env_name(key_env, store_cfg), cfg=store_cfg)
    entries = store._read_entries()
    candidates = []
    if cid:
        candidates.extend([_store_entry_name(prov, cid), cid])
    candidates.append(prov)
    for name in candidates:
        if name and name in entries:
            return entries[name]
    if cid or raw_ref:
        # explicit selection that doesn't exist fails closed
        if not store.path.exists() and not cid:
            return ""
        raise SecretStoreError(
            f"enterprise credential {cid or raw_ref!r} for {prov or 'provider'} "
            f"was not found in encrypted credential store {store.path}")
    return ""


resolve_headless_credential = resolve_enterprise_credential


def resolve_provider_credential(cfg, provider: str = "",
                                *, credential_id: str = "",
                                credential: str = "") -> str:
    """Resolve an enterprise provider credential (env/keyring/encrypted store).

    Precedence: explicit ``credential`` argument > explicit encrypted store
    reference/id (fail closed if missing) > env/keyring/inline api_key via
    :func:`resolve_api_key` > provider entry in a configured encrypted store.
    """
    prov = str(provider or getattr(cfg, "provider", "") or "").strip().lower()
    if credential:
        if is_encrypted_store_ref(credential):
            return resolve_encrypted_store_ref(
                credential, cfg=cfg, provider=prov)
        return str(credential)
    ref = str(getattr(cfg, "enterprise_credential_ref", "") or "").strip()
    cid = str(credential_id
              or getattr(cfg, "enterprise_credential_id", "") or "").strip()
    api_key = str(getattr(cfg, "api_key", "") or "").strip()
    if api_key == "lm-studio" and prov and (
            prov in ("azure-openai", "aws-bedrock", "google-vertex")
            or str((getattr(cfg, "sources", None) or {}).get(
                "api_key", "default")) == "default"):
        api_key = ""
    api_key_keyring = str(getattr(cfg, "api_key_keyring", "") or "").strip()
    if ref:
        return resolve_enterprise_credential(
            prov, credential_id=cid, ref=ref, cfg=cfg)
    if api_key and is_encrypted_store_ref(api_key):
        return resolve_encrypted_store_ref(api_key, cfg=cfg, provider=prov)
    if api_key_keyring and is_encrypted_store_ref(api_key_keyring):
        return resolve_encrypted_store_ref(
            api_key_keyring, cfg=cfg, provider=prov)
    if cid:
        return resolve_enterprise_credential(
            prov, credential_id=cid, cfg=cfg)
    api_key_ref = str(getattr(cfg, "api_key_ref", "") or "").strip()
    if api_key_ref and is_encrypted_store_ref(api_key_ref):
        return resolve_encrypted_store_ref(
            api_key_ref, cfg=cfg, provider=prov)
    value = resolve_api_key(
        api_key=api_key,
        api_key_env=str(getattr(cfg, "api_key_env", "") or ""),
        api_key_keyring=api_key_keyring,
    )
    if value:
        return value
    # Fall back to the configured encrypted store's provider entry (or the
    # credential_id / api_key_ref id used by the GUI/TUI) when present.
    if getattr(cfg, "credential_store_path", "") or prov:
        try:
            store = EncryptedCredentialStore(
                _default_store_path(None, cfg),
                key_env=_key_env_name(None, cfg), cfg=cfg)
            if store.path.exists():
                entries = store._read_entries()
                for candidate in (
                        prov, f"{prov}:default",
                        *([_store_entry_name(prov, api_key_ref)]
                          if api_key_ref else []),
                        *([api_key_ref] if api_key_ref else [])):
                    if candidate in entries:
                        return entries[candidate]
                prefixed = sorted(k for k in entries if k.startswith(prov + ":"))
                if len(prefixed) == 1:
                    return entries[prefixed[0]]
        except SecretStoreError:
            # A store explicitly configured for this provider must fail closed
            # rather than silently returning empty.
            if getattr(cfg, "credential_store_path", ""):
                raise
    return ""


def _resolve_api_key_raw(
    api_key: str = "",
    api_key_env: str = "",
    api_key_keyring: str = "",
    *,
    credential_store_path=None,
    credential_store_key_env: str = ENCRYPTED_STORE_KEY_ENV,
) -> str:
    env = str(api_key_env or "").strip()
    if env:
        val = os.environ.get(env, "")
        if val or (not api_key_keyring and not api_key):
            return val
    kr_field = str(api_key_keyring or "").strip()
    if kr_field:
        if is_encrypted_store_ref(kr_field):
            return resolve_encrypted_store_ref(
                kr_field, path=credential_store_path,
                key_env=credential_store_key_env)
        return resolve_keyring_ref(kr_field, allow_bare=True)
    raw_key = str(api_key or "")
    if is_encrypted_store_ref(raw_key):
        return resolve_encrypted_store_ref(
            raw_key, path=credential_store_path,
            key_env=credential_store_key_env)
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
    credential_store_path=None,
    credential_store_key_env: str = ENCRYPTED_STORE_KEY_ENV,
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
    value = _resolve_api_key_raw(
        api_key, api_key_env, api_key_keyring,
        credential_store_path=credential_store_path,
        credential_store_key_env=credential_store_key_env)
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
    merged with any explicit ``approved_hosts``; enterprise providers also
    approve their regional endpoints.  Raw secrets never leave the host
    process: only opaque handles are returned for child/tool environments.
    """
    if cfg is None:
        return {}
    env_name = str(getattr(cfg, "api_key_env", "") or "").strip()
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
    try:
        from . import transport_enterprise as _te
        if _te.is_enterprise_provider(cfg):
            for host in _te.enterprise_approved_hosts(
                    _te.canonical_provider(cfg), cfg):
                if host and host not in hosts:
                    hosts.append(host)
    except Exception:
        pass
    if not env_name:
        # Enterprise configs may rely on the encrypted store or provider env.
        try:
            from . import transport_enterprise as _te
            if not _te.is_enterprise_provider(cfg):
                return {}
        except Exception:
            return {}
        prov = str(getattr(cfg, "provider", "") or "").strip()
        try:
            raw = resolve_provider_credential(cfg, prov)
        except SecretStoreError:
            return {}
        if not raw:
            return {}
        handle = credential_surrogate_handle(
            raw, name=name or f"enterprise:{prov}",
            approved_hosts=tuple(hosts))
        return {"PEDACITO_ENTERPRISE_CREDENTIAL": handle} if handle else {}
    try:
        from . import transport_enterprise as _te
        enterprise = _te.is_enterprise_provider(cfg)
    except Exception:
        enterprise = False
    if enterprise:
        try:
            from . import transport_enterprise as _te
            prov = _te.canonical_provider(cfg)
            raw = resolve_provider_credential(
                cfg, str(getattr(cfg, "provider", "") or ""))
            if not raw:
                return {}
            mode = str(getattr(cfg, "azure_openai_auth_mode", "") or "api-key") \
                if prov == _te.AZURE_OPENAI else ""
            handle = _te.register_enterprise_credential(
                raw, prov, cfg=cfg, name=name or env_name,
                auth_mode=mode or "api-key",
                approved_hosts=tuple(hosts))
            return {env_name: handle} if handle else {}
        except SecretStoreError:
            return {}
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
