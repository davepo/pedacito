"""Air-gapped offline bundles (WP-4203C).

A bundle is a directory that can be carried to a machine with no network
access and verified byte for byte before `pedacito setup --offline` touches the
user's configuration.  It is deliberately plain files plus one JSON manifest:

    bundle-manifest.json        schema, provenance and SHA-256 per file
    README.md ...               Pedacito's documentation (root guides)
    docs/...                    modular guides, Spanish mirrors and assets
    locales/en.json, es.json    the shipped interface catalogs
    parsers/grammars.json       extension -> tree-sitter grammar metadata
    packs/prompt-packs.json     prompt/model pack metadata (optional)
    wheels/*.whl                local wheels, when asked for (optional)

Pure Python 3.11+ stdlib plus existing Pedacito modules: no Node.js, no cloud
service, no network call at import or creation time.  Every path is handled
with `pathlib.Path` and serialized with `Path.as_posix()`, so a bundle built on
Windows verifies on Linux and macOS too.

Verification is intentionally strict.  A listed path must stay inside the
bundle (``security.resolve_safe_path``), no component may be a symlink or a
Windows junction, every digest must match, and files not listed in the
manifest are reported rather than silently trusted.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from . import __version__, fileio, security

__all__ = [
    "BundleManifest",
    "MANIFEST_FILENAME",
    "SCHEMA_VERSION",
    "create_bundle",
    "verify_bundle",
]

MANIFEST_FILENAME = "bundle-manifest.json"
SCHEMA_VERSION = 1

_MANIFEST_FIELDS = frozenset({
    "schema_version", "pedacito_version", "created_at", "platform",
    "python_version", "files",
})

# The languages `pedacito parsers prefetch` warms by default.  Kept here so a
# bundle can describe them without importing the CLI (which would be a cycle).
_PARSER_LANGUAGES = (
    "python", "javascript", "typescript", "tsx", "html", "css",
    "go", "rust", "json", "yaml",
)

# The public root guides and reference pages shipped by `pip install`.
_ROOT_DOC_NAMES = (
    "README.md", "README.es.md",
    "QUICKSTART.md", "QUICKSTART.es.md",
    "MODEL_GUIDE.md", "MODEL_GUIDE.es.md",
    "TECHNIQUES.md", "TECHNIQUES.es.md",
    "CHANGELOG.md", "RELEASE.md", "LICENSE",
)

# Documentation assets copied with the Markdown guides.
_DOC_ASSET_SUFFIXES = frozenset({
    ".md", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
})


@dataclass(frozen=True)
class BundleManifest:
    """The contents of ``bundle-manifest.json``.

    ``files`` maps a normalised POSIX relative path to its SHA-256 hex digest.
    It never includes ``bundle-manifest.json`` itself.
    """

    schema_version: int
    pedacito_version: str
    created_at: str
    platform: str
    python_version: str
    files: dict[str, str]


# --- small helpers -----------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_link(path: Path) -> bool:
    """True for a POSIX/Windows symlink, a Windows junction or another
    reparse point.  Junctions report ``is_symlink() == False`` on Windows, so
    both checks are required."""
    try:
        return path.is_symlink() or security.is_junction_or_reparse(path)
    except OSError:
        return False


def _assert_no_link_components(root: Path, rel: str | PurePosixPath) -> None:
    """Raise when any component of ``root/rel`` is a link or junction."""
    cur = root
    for part in PurePosixPath(str(rel)).parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if _is_link(cur):
            raise ValueError(
                f"refusing symlink or junction in bundle path: "
                f"{PurePosixPath(str(rel)).as_posix()}")


def _created_at() -> str:
    """UTC ISO-8601 seconds, honouring ``SOURCE_DATE_EPOCH`` for reproducible
    bundles."""
    stamp = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if stamp:
        try:
            moment = datetime.fromtimestamp(int(stamp), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            moment = datetime.now(timezone.utc)
    else:
        moment = datetime.now(timezone.utc)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _source_root() -> Path:
    """The docs root (the checkout around the package, or the installed
    ``share/pedacito`` data directory)."""
    from . import how

    return how.find_docs_root()


def _package_dir() -> Path:
    return Path(__file__).resolve().parent


def _iter_tree_files(root: Path) -> list[tuple[str, Path]]:
    """Every regular file below ``root`` as ``(posix relative, path)``.

    Directory symlinks and junctions are never followed.  A link anywhere in
    the walked tree raises ``ValueError``: a bundle source must be plain files,
    exactly like the bundle it produces.
    """
    found: list[tuple[str, Path]] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError as exc:
            raise ValueError(f"cannot read {current.as_posix()}: {exc}") from exc
        for entry in entries:
            path = Path(entry.path)
            rel = path.relative_to(root).as_posix()
            if _is_link(path):
                raise ValueError(
                    f"refusing symlink or junction in bundle source: {rel}")
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    found.append((rel, path))
            except OSError as exc:
                raise ValueError(
                    f"cannot inspect {path.as_posix()}: {exc}") from exc
    found.sort(key=lambda item: item[0])
    return found


# --- bundle contents ---------------------------------------------------------


def _docs_payloads(root: Path) -> dict[str, bytes]:
    """Root guides, ``docs/**`` Markdown/assets and the licence."""
    payloads: dict[str, bytes] = {}
    for name in _ROOT_DOC_NAMES:
        path = root / name
        if _is_link(path):
            raise ValueError(
                f"refusing symlink or junction in bundle source: {name}")
        if path.is_file():
            payloads[name] = path.read_bytes()
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        if _is_link(docs_dir):
            raise ValueError("refusing symlink or junction in bundle source: docs")
        for rel, path in _iter_tree_files(docs_dir):
            if Path(rel).suffix.lower() not in _DOC_ASSET_SUFFIXES:
                continue
            payloads[f"docs/{rel}"] = path.read_bytes()
    return payloads


def _locale_payloads() -> dict[str, bytes]:
    locale_dir = _package_dir() / "locales"
    payloads: dict[str, bytes] = {}
    if not locale_dir.is_dir():
        return payloads
    if _is_link(locale_dir):
        raise ValueError("refusing symlink or junction in bundle source: locales")
    for path in sorted(locale_dir.glob("*.json")):
        if _is_link(path):
            raise ValueError(
                f"refusing symlink or junction in bundle source: locales/{path.name}")
        payloads[f"locales/{path.name}"] = path.read_bytes()
    return payloads


def _parser_metadata() -> bytes:
    """A deterministic description of the grammars `parsers prefetch` needs."""
    from . import chunker_ts

    by_ext = {str(ext): str(lang)
              for ext, lang in sorted(chunker_ts.LANG_BY_EXT.items())}
    languages = sorted({*by_ext.values(), *_PARSER_LANGUAGES})
    data = {
        "schema_version": 1,
        "prefetch_languages": list(_PARSER_LANGUAGES),
        "languages": languages,
        "extensions": by_ext,
    }
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _packs_payloads(root: Path) -> dict[str, bytes]:
    """Prompt/model pack metadata plus any project-local ``packs/`` files.

    Pedacito's model weights are deliberately *not* included: the largest
    artifacts stay under the user's model runtime, not in the bundle.
    """
    from . import prompts, setup_wizard

    payloads: dict[str, bytes] = {}
    packs_dir = root / "packs"
    if packs_dir.is_dir():
        if _is_link(packs_dir):
            raise ValueError("refusing symlink or junction in bundle source: packs")
        for rel, path in _iter_tree_files(packs_dir):
            payloads[f"packs/{rel}"] = path.read_bytes()
    metadata = {
        "schema_version": 1,
        "prompt_packs": list(prompts.PACKS),
        "model_packs": [
            {
                "tier": spec["tier"],
                "quant": spec["quant"],
                "context_tokens": spec["context_tokens"],
                "license": spec["license"],
                "models": dict(sorted(spec["models"].items())),
            }
            for spec in setup_wizard._TIER_SPECS
        ],
    }
    rel = "packs/prompt-packs.json"
    if rel not in payloads:
        payloads[rel] = (
            json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return payloads


def _wheel_payloads(root: Path, out_dir: Path) -> dict[str, bytes]:
    """Wheels found in the conventional local build directories.

    No wheel is required: a bundle without wheels is still valid and useful
    when the target interpreter already has Pedacito installed.
    """
    candidates = [
        Path.cwd() / "dist", Path.cwd() / "wheelhouse",
        root / "dist", root / "wheelhouse",
        out_dir / "dist", out_dir / "wheelhouse",
        out_dir.parent / "dist", out_dir.parent / "wheelhouse",
    ]
    payloads: dict[str, bytes] = {}
    seen: set[str] = set()
    for directory in candidates:
        if not directory.is_dir() or _is_link(directory):
            continue
        for path in sorted(directory.glob("*.whl"), key=lambda p: p.name):
            if _is_link(path) or not path.is_file():
                continue
            if path.name in seen:
                continue
            seen.add(path.name)
            payloads[f"wheels/{path.name}"] = path.read_bytes()
    # Also accept a wheel placed directly in one of the roots.
    for directory in (Path.cwd(), root, out_dir, out_dir.parent):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.whl"), key=lambda p: p.name):
            if _is_link(path) or not path.is_file():
                continue
            if path.name in seen:
                continue
            seen.add(path.name)
            payloads[f"wheels/{path.name}"] = path.read_bytes()
    return payloads


def _merge_payloads(*groups: dict[str, bytes]) -> dict[str, bytes]:
    merged: dict[str, bytes] = {}
    for group in groups:
        for rel, data in group.items():
            key = PurePosixPath(rel).as_posix()
            if key in merged:
                raise ValueError(f"duplicate bundle path: {key}")
            merged[key] = data
    return merged


def _remove_stale_bundle_files(target: Path, keep: set[str]) -> None:
    """Drop files a previous manifest listed but this run no longer includes.

    Only paths from the old manifest are touched, so arbitrary files in a
    reused output directory are never deleted.  A stale wheel or parser file
    would otherwise fail the next ``verify_bundle`` as unlisted.
    """
    previous = target / MANIFEST_FILENAME
    if not previous.is_file() or _is_link(previous):
        return
    try:
        data = json.loads(previous.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return
    for rel in files:
        if rel in keep or _rel_error(rel):
            continue
        try:
            _assert_no_link_components(target, rel)
            resolved = security.resolve_safe_path(target, rel)
        except (ValueError, OSError, security.SecurityError):
            continue
        try:
            if resolved.is_file():
                resolved.unlink()
        except OSError:
            pass


# --- create ------------------------------------------------------------------


def create_bundle(
    out_dir: Path,
    *,
    include_wheels: bool = False,
    include_parsers: bool = True,
    include_packs: bool = True,
) -> BundleManifest:
    """Build a deterministic offline bundle under ``out_dir``.

    Docs and the EN/ES locale catalogs are always included.  Parser grammar
    metadata and prompt/model pack metadata can be disabled with
    ``include_parsers=False`` / ``include_packs=False``; ``include_wheels=True``
    adds local ``.whl`` files from ``dist/`` or ``wheelhouse/``.

    Every file is written through ``fileio.write_bytes`` (temp file + atomic
    replace), and ``bundle-manifest.json`` is written the same way last, so an
    interrupted run never leaves a manifest that claims files it did not
    finish writing.
    """
    target = Path(out_dir).expanduser()
    if target.exists():
        if _is_link(target):
            raise ValueError(f"bundle output is a symlink or junction: {target}")
        if not target.is_dir():
            raise ValueError(f"bundle output is not a directory: {target}")
    source = _source_root()
    if source == target.resolve() or source.is_relative_to(target.resolve()):
        raise ValueError(
            "bundle output must not contain the Pedacito source tree")
    target.mkdir(parents=True, exist_ok=True)

    groups = [_docs_payloads(source), _locale_payloads()]
    if include_parsers:
        groups.append({"parsers/grammars.json": _parser_metadata()})
    if include_packs:
        groups.append(_packs_payloads(source))
    if include_wheels:
        groups.append(_wheel_payloads(source, target))
    payloads = _merge_payloads(*groups)

    for rel in sorted(payloads):
        _assert_no_link_components(target, PurePosixPath(rel).parent)
        fileio.write_bytes(target / rel, payloads[rel])
    _remove_stale_bundle_files(target, set(payloads))

    stamps = {rel: _sha256(payloads[rel]) for rel in sorted(payloads)}
    manifest = BundleManifest(
        schema_version=SCHEMA_VERSION,
        pedacito_version=str(__version__),
        created_at=_created_at(),
        platform=str(sys.platform),
        python_version=platform.python_version(),
        files=stamps,
    )
    payload = {
        "schema_version": manifest.schema_version,
        "pedacito_version": manifest.pedacito_version,
        "created_at": manifest.created_at,
        "platform": manifest.platform,
        "python_version": manifest.python_version,
        "files": manifest.files,
    }
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _assert_no_link_components(target, MANIFEST_FILENAME)
    fileio.write_bytes(target / MANIFEST_FILENAME, raw)
    return manifest


# --- verify ------------------------------------------------------------------


def _schema_errors(data: object) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["bundle-manifest.json must contain a JSON object"]
    missing = sorted(_MANIFEST_FIELDS - set(data))
    extra = sorted(set(data) - _MANIFEST_FIELDS)
    if missing:
        errors.append(f"manifest is missing field(s): {', '.join(missing)}")
    if extra:
        errors.append(f"manifest has unknown field(s): {', '.join(extra)}")
    schema = data.get("schema_version")
    if isinstance(schema, bool) or not isinstance(schema, int):
        errors.append("manifest schema_version must be an integer")
    elif schema != SCHEMA_VERSION:
        errors.append(
            f"manifest schema_version is {schema}, expected {SCHEMA_VERSION}")
    for field in ("pedacito_version", "created_at", "platform",
                  "python_version"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"manifest {field} must be a non-empty string")
    files = data.get("files")
    if not isinstance(files, dict):
        errors.append("manifest files must be an object")
    return errors


def _rel_error(rel: object) -> str:
    """Why ``rel`` is not a safe bundle-relative POSIX path, or ``""``."""
    if not isinstance(rel, str) or not rel.strip():
        return "path must be a non-empty string"
    if "\x00" in rel:
        return "path contains a NUL byte"
    if "\\" in rel:
        return "path must use POSIX '/' separators"
    path = PurePosixPath(rel)
    if path.is_absolute() or rel.startswith("/"):
        return "path must be relative"
    if len(rel) >= 2 and rel[1] == ":":
        return "path must not contain a drive letter"
    if any(part in ("", ".", "..") for part in path.parts):
        return "path must not contain '.', '..' or empty components"
    if path.as_posix() != rel:
        return "path is not normalised"
    if rel == MANIFEST_FILENAME:
        return "manifest must not list itself"
    return ""


def _hash_error(digest: object) -> str:
    if not isinstance(digest, str):
        return "digest must be a string"
    if len(digest) != 64:
        return "digest must be 64 lowercase hex characters"
    if any(ch not in "0123456789abcdef" for ch in digest):
        return "digest must be 64 lowercase hex characters"
    return ""


def _walk_bundle(root: Path) -> tuple[set[str], list[str]]:
    """Regular files under ``root`` plus any link/unsupported-type errors."""
    files: set[str] = set()
    errors: list[str] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError as exc:
            rel = current.relative_to(root).as_posix() or "."
            errors.append(f"cannot read {rel}: {exc}")
            continue
        for entry in entries:
            path = Path(entry.path)
            rel = path.relative_to(root).as_posix()
            if _is_link(path):
                errors.append(f"symlink or junction in bundle: {rel}")
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    files.add(rel)
                else:
                    errors.append(f"unsupported file type in bundle: {rel}")
            except OSError as exc:
                errors.append(f"cannot inspect {rel}: {exc}")
    return files, errors


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def verify_bundle(bundle_dir: Path) -> tuple[bool, list[str]]:
    """Verify a bundle's manifest, paths, links and SHA-256 digests.

    Returns ``(ok, errors)`` and never raises for a malformed bundle: a
    missing manifest, invalid JSON, schema drift, traversal, a symlink or
    junction, a missing file, a digest mismatch and an unlisted file all
    become one-line errors.
    """
    errors: list[str] = []
    root = Path(bundle_dir).expanduser()
    if not root.exists():
        return False, [f"bundle directory does not exist: {root.as_posix()}"]
    if _is_link(root):
        return False, ["bundle directory is a symlink or junction"]
    if not root.is_dir():
        return False, [f"bundle path is not a directory: {root.as_posix()}"]

    manifest_path = root / MANIFEST_FILENAME
    if _is_link(manifest_path):
        return False, ["bundle-manifest.json is a symlink or junction"]
    if not manifest_path.is_file():
        return False, ["bundle-manifest.json is missing"]
    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        return False, [f"cannot read bundle-manifest.json: {exc}"]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return False, [f"bundle-manifest.json is not UTF-8: {exc}"]

    def _unique_object(pairs):
        out: dict = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate JSON key {key!r}")
            out[key] = value
        return out

    try:
        data = json.loads(text, object_pairs_hook=_unique_object)
    except ValueError as exc:
        return False, [f"bundle-manifest.json is not valid JSON: {exc}"]

    schema_errors = _schema_errors(data)
    errors.extend(schema_errors)
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        files = {}

    actual, walk_errors = _walk_bundle(root)
    errors.extend(walk_errors)

    listed: list[str] = []
    for rel in sorted(files):
        rel_problem = _rel_error(rel)
        if rel_problem:
            errors.append(f"invalid manifest path {rel!r}: {rel_problem}")
            continue
        listed.append(rel)
        try:
            _assert_no_link_components(root, PurePosixPath(rel))
        except ValueError:
            errors.append(f"symlink or junction in bundle: {rel}")
            continue
        try:
            resolved = security.resolve_safe_path(root, rel)
        except security.SecurityError as exc:
            errors.append(f"path escapes bundle: {rel} ({exc})")
            continue
        except (OSError, RuntimeError) as exc:
            errors.append(f"cannot resolve path {rel}: {exc}")
            continue
        if not resolved.is_file():
            errors.append(f"missing file: {rel}")
            continue
        digest_problem = _hash_error(files.get(rel))
        if digest_problem:
            errors.append(f"invalid digest for {rel}: {digest_problem}")
            continue
        try:
            if _sha256(resolved.read_bytes()) != files[rel]:
                errors.append(f"sha256 mismatch: {rel}")
        except OSError as exc:
            errors.append(f"cannot read {rel}: {exc}")

    expected = set(listed) | {MANIFEST_FILENAME}
    for rel in sorted(actual - expected):
        errors.append(f"unlisted file: {rel}")

    errors = _dedupe(errors)
    return (not errors), errors
