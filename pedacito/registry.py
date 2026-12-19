"""Static package registries: one JSON index that lists installable packages.

    from pedacito import registry
    sources = registry.configured_sources(cfg)
    loaded, errors = registry.load_registries(sources)
    hits = registry.search(loaded, "python", capability="skills")
    registry.install_from_registry("pedacito-python", scope="project", cfg=cfg)

An index is `registry.json` with `schema_version: 1` and a `packages` list.
It can live at a local path (a file, or a directory holding `registry.json`),
in a Git repository (`git+https://...`, `git@host:...`, `ssh://`, `git://`),
or at an `https://` URL fetched through the SSRF-pinned adapter in
`webfetch`. Remote indexes are cached under `USER_STATE_DIR/registry_cache/`
and are only refreshed by `sync`, so an installed registry keeps working
offline. Entries are inert metadata: `install_from_registry` stages the
package, checks its tree digest against the entry's `sha256`, audits its
capabilities and only then hands it to `packages.install_package`.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from . import fileio, packages, pkg_manifest, safety, security, webfetch

SCHEMA_VERSION = 1
INDEX_FILENAME = "registry.json"
STATE_FILENAME = "registries.json"
CACHE_DIRNAME = "registry_cache"
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 2000
MAX_SOURCE_CHARS = 2048
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_KIND_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_CAP_RE = re.compile(r"^[a-z_]{1,40}$")
_REDIRECT_CODES = (301, 302, 303, 307, 308)


class RegistryError(ValueError):
    """A refused or malformed registry; the message is safe to show."""


class RegistryNotFound(RegistryError):
    """No configured registry lists the requested package name."""


@dataclass(frozen=True)
class RegistryEntry:
    name: str
    version: str
    kind: str
    description: str
    source: str          # local absolute path, or a Git URL (no "git+")
    sha256: str
    capabilities: tuple[str, ...]
    tags: tuple[str, ...]
    registry: str        # display label of the index that listed it


@dataclass(frozen=True)
class Registry:
    name: str
    updated_at: str
    origin: str
    packages: tuple[RegistryEntry, ...]


def _text(value, label: str, limit: int, *, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise RegistryError(f"{label} must be a non-empty string")
    if len(value) > limit:
        raise RegistryError(f"{label} is longer than {limit} characters")
    return value.strip()


def _string_list(value, label: str, pattern: re.Pattern, limit: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > limit:
        raise RegistryError(f"{label} must be a list of at most {limit} strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not pattern.fullmatch(item.strip().lower()):
            raise RegistryError(f"{label} contains an invalid value: {item!r}")
        clean = item.strip().lower()
        if clean not in out:
            out.append(clean)
    return tuple(out)


def _source_kind(text: str) -> str:
    if text.startswith("git+") or text.startswith("git@"):
        return "git"
    scheme = urlparse(text).scheme.lower()
    if scheme == "https":
        return "https"
    if scheme == "http":
        return "http"
    if scheme in ("ssh", "git"):
        return "git"
    return "local"


def normalize_source(raw) -> str:
    """The canonical spelling of one registry source, or RegistryError."""
    text = str(raw or "").strip()
    if (not text or len(text) > MAX_SOURCE_CHARS or text.startswith("-")
            or any(ord(ch) < 32 for ch in text)):
        raise RegistryError(
            "registry source must be a non-empty path or URL without "
            "control characters, and must not start with '-'")
    kind = _source_kind(text)
    if kind == "http":
        raise RegistryError("registry URLs must use https://")
    if kind in ("https", "git"):
        probe = text[4:] if text.startswith("git+") else text
        parsed = urlparse(probe)
        if parsed.scheme and ("@" in parsed.netloc or parsed.username
                              or parsed.password):
            raise RegistryError(
                "registry URLs must not carry credentials; use a credential "
                "helper or SSH keys instead")
        if kind == "https" and not parsed.hostname:
            raise RegistryError("registry https URL has no host")
        return text
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve().as_posix()


def display_source(source: str) -> str:
    text = source[4:] if source.startswith("git+") else source
    return safety.redact(packages._safe_source(text))


def _parse_entry(raw, *, base: Path | None, label: str, origin: str) -> RegistryEntry:
    if not isinstance(raw, dict):
        raise RegistryError(f"{label} must be a JSON object")
    name = _text(raw.get("name"), f"{label}.name", 128)
    if not packages._NAME_RE.fullmatch(name):
        raise RegistryError(f"{label}.name is not a valid package name: {name!r}")
    version = _text(raw.get("version"), f"{label}.version", 64)
    kind = _text(raw.get("kind"), f"{label}.kind", 32).lower()
    if not _KIND_RE.fullmatch(kind):
        raise RegistryError(f"{label}.kind is not a valid kind: {kind!r}")
    description = _text(raw.get("description"), f"{label}.description", 500,
                        required=False)
    source = _text(raw.get("source"), f"{label}.source", MAX_SOURCE_CHARS)
    if source.startswith("-"):
        raise RegistryError(f"{label}.source must not start with '-'")
    if source.startswith("git+"):
        resolved = source[4:]
    elif packages._git_source(source):
        resolved = source
    else:
        path = Path(source).expanduser()
        if not path.is_absolute():
            if base is None:
                raise RegistryError(
                    f"{label}.source must be absolute or a Git URL in a remote "
                    "registry")
            path = base / path
        resolved = path.resolve().as_posix()
    if resolved.startswith("-"):
        raise RegistryError(f"{label}.source must not start with '-'")
    sha = _text(raw.get("sha256"), f"{label}.sha256", 64).lower()
    if not _SHA_RE.fullmatch(sha):
        raise RegistryError(f"{label}.sha256 must be 64 lowercase hex digits")
    caps = _string_list(raw.get("capabilities"), f"{label}.capabilities",
                        _CAP_RE, 32)
    tags = _string_list(raw.get("tags"), f"{label}.tags", re.compile(
        r"^[a-z0-9][a-z0-9._-]{0,39}$"), 32)
    return RegistryEntry(name, version, kind, description, resolved, sha,
                         caps, tags, origin)


def parse_index(data, *, origin: str, base: Path | None = None) -> Registry:
    """Validate one decoded `registry.json` document."""
    if not isinstance(data, dict):
        raise RegistryError("registry index must be a JSON object")
    version = data.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) \
            or version != SCHEMA_VERSION:
        raise RegistryError(
            f"unsupported registry schema_version {version!r} "
            f"(this Pedacito reads {SCHEMA_VERSION})")
    raw_packages = data.get("packages")
    if not isinstance(raw_packages, list):
        raise RegistryError("registry 'packages' must be a list")
    if len(raw_packages) > MAX_ENTRIES:
        raise RegistryError(f"registry lists more than {MAX_ENTRIES} packages")
    entries: list[RegistryEntry] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_packages):
        entry = _parse_entry(raw, base=base, label=f"packages[{index}]",
                             origin=origin)
        if entry.name in seen:
            raise RegistryError(f"duplicate package name in registry: {entry.name}")
        seen.add(entry.name)
        entries.append(entry)
    name = str(data.get("name") or "").strip()[:128]
    updated = str(data.get("updated_at") or "").strip()[:64]
    entries.sort(key=lambda e: (e.name, e.version))
    return Registry(name, updated, origin, tuple(entries))


def _state_path() -> Path:
    from . import instance_paths
    return instance_paths.user_state_dir() / STATE_FILENAME


def _cache_path(source: str) -> Path:
    from . import instance_paths
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]
    return (instance_paths.user_state_dir() / CACHE_DIRNAME
            / f"{digest}.json")


def user_sources() -> list[str]:
    """Registries added with `pdc pkg registry add` (user state, not config)."""
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return []
    items = data.get("registries")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, str)]


def _write_user_sources(sources: list[str]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": 1, "registries": list(sources)}
    fileio.write_bytes(path, json.dumps(payload, indent=2).encode("utf-8"))


def configured_sources(cfg=None) -> list[str]:
    """Raw source strings: `package_registries` first, then the user's list."""
    raw = [str(item) for item in (getattr(cfg, "package_registries", ()) or ())]
    raw += user_sources()
    out: list[str] = []
    for item in raw:
        text = item.strip()
        if text and text not in out:
            out.append(text)
    return out


def _read_capped(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_INDEX_BYTES + 1)
    except OSError as exc:
        raise RegistryError(f"could not read registry index: {exc}") from exc
    if len(data) > MAX_INDEX_BYTES:
        raise RegistryError("registry index is too large")
    return data


def _checked_index_bytes(data: bytes, origin: str) -> bytes:
    """Refuse an index that holds credentials: it is cached on disk."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RegistryError(f"registry index is not UTF-8: {origin}") from exc
    if safety.redact(text) != text or security.scan_text_for_secrets(text, origin):
        raise RegistryError(
            f"registry index contains credential-like text; refusing: {origin}")
    return data


def _fetch_https(url: str) -> bytes:
    """One SSRF-pinned GET of an index. Redirects are refused, not followed."""
    problem = security.ssrf_error(url, ())
    if problem:
        raise RegistryError(problem)
    host = (urlparse(url).hostname or "").lower()
    error, ips = security.resolve_checked(host, ())
    if error or not ips:
        raise RegistryError(error or f"{host} did not resolve")
    try:
        response = webfetch._pinned_get(url, host=host, ip=ips[0])
    except Exception as exc:
        raise RegistryError(
            f"registry fetch failed ({type(exc).__name__})") from None
    try:
        if response.status_code in _REDIRECT_CODES:
            raise RegistryError("registry URL redirected; configure the final https address")
        if response.status_code >= 400:
            raise RegistryError(f"registry fetch returned HTTP {response.status_code}")
        body = bytearray()
        for chunk in response.iter_content(65536):
            body.extend(chunk)
            if len(body) > MAX_INDEX_BYTES:
                raise RegistryError("registry index is too large")
        return bytes(body)
    finally:
        response.close()


def _stage_git_index(source: str) -> bytes:
    with tempfile.TemporaryDirectory(prefix=".pdc-registry-") as temp:
        checkout = Path(temp) / "checkout"
        checkout.mkdir()
        clone = source[4:] if source.startswith("git+") else source
        packages._stage_source(clone, checkout)
        return _read_capped(checkout / INDEX_FILENAME)


def load_registry(source: str, *, sync: bool = False) -> Registry:
    """Load one registry. Remote indexes come from cache unless `sync`."""
    canonical = normalize_source(source)
    kind = _source_kind(canonical)
    display = display_source(canonical)
    if kind == "local":
        path = Path(canonical)
        if path.is_dir():
            path = path / INDEX_FILENAME
        if not path.is_file():
            raise RegistryError(f"no {INDEX_FILENAME} at {display}")
        raw = _read_capped(path)
        origin = display
        base = path.parent
    else:
        cache = _cache_path(canonical)
        if not sync and cache.is_file():
            raw = _read_capped(cache)
        else:
            raw = (_fetch_https(canonical) if kind == "https"
                   else _stage_git_index(canonical))
            raw = _checked_index_bytes(raw, display)
            cache.parent.mkdir(parents=True, exist_ok=True)
            fileio.write_bytes(cache, raw)
        origin = display
        base = None
    _checked_index_bytes(raw, display)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RegistryError(f"registry index is not valid JSON: {display}") from exc
    return parse_index(data, origin=origin, base=base)


def load_registries(sources, *, sync: bool = False) -> tuple[list[Registry], list[str]]:
    """Every loadable registry, plus one error line per source that failed."""
    loaded: list[Registry] = []
    errors: list[str] = []
    for source in sources:
        try:
            loaded.append(load_registry(source, sync=sync))
        except (RegistryError, ValueError, OSError, security.SecurityError) as exc:
            errors.append(f"{_safe_label(source)}: {exc}")
    return loaded, errors


def _safe_label(source) -> str:
    try:
        return display_source(normalize_source(source))
    except (RegistryError, ValueError):
        return safety.redact(str(source))[:200]


def search(registries, query: str = "", *, tag: str = "",
           capability: str = "") -> list[RegistryEntry]:
    """Entries whose name, description, kind, tags or capabilities match."""
    needle = str(query or "").strip().lower()
    want_tag = str(tag or "").strip().lower()
    want_cap = str(capability or "").strip().lower()
    hits: list[RegistryEntry] = []
    for registry in registries:
        for entry in registry.packages:
            if want_tag and want_tag not in entry.tags:
                continue
            if want_cap and want_cap not in entry.capabilities:
                continue
            haystack = " ".join([entry.name, entry.description, entry.kind,
                                 *entry.tags, *entry.capabilities]).lower()
            if needle and needle not in haystack:
                continue
            hits.append(entry)
    return sorted(hits, key=lambda e: (e.name, e.version, e.registry))


def resolve_entry(name: str, *, registry_url=None, cfg=None) -> RegistryEntry:
    """The first registry (config order) that lists `name`."""
    if registry_url:
        sources = [str(registry_url)]
    else:
        sources = configured_sources(cfg)
    registries, errors = load_registries(sources)
    if registry_url and errors:
        raise RegistryError(errors[0])
    for registry in registries:
        for entry in registry.packages:
            if entry.name == name:
                return entry
    detail = ""
    if errors:
        detail = " (some registries failed: " + "; ".join(errors) + ")"
    if not sources:
        detail = " (no registries configured; see pdc pkg registry add)"
    raise RegistryNotFound(f"no registry lists package {name!r}{detail}")


def add_source(raw) -> str:
    """Validate, cache and remember one registry source; returns its display."""
    canonical = normalize_source(raw)
    load_registry(canonical, sync=True)
    sources = user_sources()
    if canonical not in sources:
        sources.append(canonical)
        _write_user_sources(sources)
    return display_source(canonical)


def remove_source(raw) -> bool:
    """Forget a user-added source; False when it was not in the user list."""
    text = str(raw or "").strip()
    try:
        canonical = normalize_source(text)
    except RegistryError:
        canonical = text
    sources = user_sources()
    kept = [item for item in sources if item not in (text, canonical)]
    if len(kept) == len(sources):
        return False
    _write_user_sources(kept)
    return True


def sync_sources(cfg=None) -> list[dict]:
    """Refresh every configured remote index; one status row per source."""
    rows: list[dict] = []
    for source in configured_sources(cfg):
        try:
            registry = load_registry(source, sync=True)
            rows.append({"source": _safe_label(source), "ok": True,
                         "packages": len(registry.packages)})
        except (RegistryError, ValueError, OSError, security.SecurityError) as exc:
            rows.append({"source": _safe_label(source), "ok": False,
                         "error": str(exc)})
    return rows


def install_from_registry(
    name: str, *, registry_url=None, scope: str = "user", root=None,
    allow_untrusted: bool = False, trust: bool = False, dry_run: bool = False,
    cfg=None,
) -> packages.InstalledPackage:
    """Stage `name` from a registry, verify it, audit it, then install it.

    The staged tree's digest must equal the entry's `sha256` (a mismatch is a
    hard failure). A high-risk audit (elevated capabilities or an executable
    kind) is refused unless `allow_untrusted` confirms it.
    """
    entry = resolve_entry(name, registry_url=registry_url, cfg=cfg)
    with tempfile.TemporaryDirectory(prefix=".pdc-registry-") as temp:
        staged = Path(temp) / "package"
        staged.mkdir()
        package_dir, _ = packages._stage_source(entry.source, staged)
        manifest = pkg_manifest.load_manifest(package_dir)
        if manifest.name != entry.name:
            raise RegistryError(
                f"registry lists {entry.name!r} but the package declares "
                f"{manifest.name!r}")
        if manifest.version != entry.version:
            raise RegistryError(
                f"registry lists {entry.name} {entry.version} but the package "
                f"declares {manifest.version}")
        digest = packages._tree_sha256(package_dir)
        if digest != entry.sha256:
            raise RegistryError(
                f"sha256 mismatch for {entry.name}: registry lists "
                f"{entry.sha256}, staged tree is {digest}; refusing to install")
        report = packages.audit_package(package_dir)
        if report.risk_level == "high" and not allow_untrusted:
            raise RegistryError(
                f"{entry.name} has high-risk capabilities or an executable kind "
                f"({'; '.join(report.warnings)}); re-run with --allow-untrusted "
                "to confirm")
        return packages.install_package(
            package_dir, scope=scope, root=root, trust=trust, dry_run=dry_run,
            source_label=f"registry:{display_source(entry.source)}")


__all__ = [
    "Registry", "RegistryEntry", "RegistryError", "RegistryNotFound",
    "add_source", "configured_sources", "install_from_registry", "load_registries",
    "load_registry", "normalize_source", "parse_index", "remove_source",
    "resolve_entry", "search", "sync_sources", "user_sources",
]
