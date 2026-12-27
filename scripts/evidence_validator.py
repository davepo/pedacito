#!/usr/bin/env python3
"""WP-9628: Release artifact integrity and evidence reconciliation.

Stdlib-only (Python 3.11+), deterministic, offline.  No network access is
ever performed: this tool never contacts PyPI, GitHub or any provider.

Subcommands
-----------
manifest record   Freeze an artifact integrity manifest for a once-built
                  distribution directory: SHA-256 of every artifact,
                  provenance, SBOM refs, immutable storage identity and
                  version/metadata freeze.
manifest verify   Verify distribution bytes against an approved manifest,
                  validate the sdist independently (extract + PKG-INFO),
                  and optionally verify published hashes against the
                  approved manifest.
evidence validate Reconcile frozen dogfooding/qualification expectations
                  (plan, frozen outside candidate control) against observed
                  evidence: expected vs observed IDs, verdicts, profile,
                  candidate commit, distribution hashes, sealed artifacts
                  (SHA256SUMS integrity), cleanup and required CI jobs.
                  Missing mandatory proof is NEVER converted to PASS.
promote dry-run   Disposable promotion rehearsal into a local directory.
                  Refuses before any write on mismatch, incomplete plan,
                  changed bytes or unauthorized publication.
promote recover   Clean up leftover staging state from an interrupted
                  dry run and roll back files it already moved.

Stages kept distinct (never merged into one verdict):
    local_readiness, remote_ci, qualification, approval, post_publication

Exit codes: 0 = success (PASS / PASS_WITH_EXCEPTIONS),
            1 = refusal / FAIL / INCOMPLETE,
            2 = usage or I/O error.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SCHEMA_DIR = SCRIPT_DIR / "schemas"

MANIFEST_SCHEMA_ID = "pedacito/release-artifact-manifest/v1"
PLAN_SCHEMA_ID = "pedacito/dogfood-evidence-plan/v1"
OBSERVED_SCHEMA_ID = "pedacito/dogfood-evidence-observed/v1"

MANIFEST_SCHEMA_FILE = "release-artifact-manifest.schema.json"
PLAN_SCHEMA_FILE = "dogfood-evidence-plan.schema.json"
OBSERVED_SCHEMA_FILE = "dogfood-evidence-observed.schema.json"

VERDICT_PASS = "PASS"
VERDICT_PASS_WITH_EXCEPTIONS = "PASS_WITH_EXCEPTIONS"
VERDICT_INCOMPLETE = "INCOMPLETE"
VERDICT_FAIL = "FAIL"
VERDICT_NOT_ASSESSED = "NOT_ASSESSED"

SEV_FAIL = "fail"
SEV_INCOMPLETE = "incomplete"
SEV_EXCEPTION = "exception"
SEV_INFO = "info"

STAGES = (
    "local_readiness",
    "remote_ci",
    "qualification",
    "approval",
    "post_publication",
)

_METADATA_FREEZE_FILES = ("pyproject.toml", "README.md", "CHANGELOG.md")

# Files allowed to sit in dist without being manifest-listed artifacts.
_ALLOWED_DIST_EXTRAS = frozenset({"artifact-manifest.json"})

# WP-9319 / RI-06: strict, lowercase hex identifiers. Placeholders such as
# "PENDING-G6B-FREEZE" always fail these patterns.
COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")

# PEP 440 version grammar (enough for canonical normalization; stdlib-only).
_PEP440_RE = re.compile(
    r"""
    v?
    (?:
        (?:(?P<epoch>[0-9]+)!)?
        (?P<release>[0-9]+(?:\.[0-9]+)*)
        (?P<pre>
            [-_\.]?
            (?P<pre_l>a|b|c|rc|alpha|beta|pre|preview)
            [-_\.]?
            (?P<pre_n>[0-9]+)?
        )?
        (?P<post>
            (?:-(?P<post_n1>[0-9]+))
            |
            (?:
                [-_\.]?
                (?P<post_l>post|rev|r)
                [-_\.]?
                (?P<post_n2>[0-9]+)?
            )
        )?
        (?P<dev>
            [-_\.]?
            (?P<dev_l>dev)
            [-_\.]?
            (?P<dev_n>[0-9]+)?
        )?
    )
    (?:\+(?P<local>[a-z0-9]+(?:[-_\.][a-z0-9]+)*))?
    """,
    re.VERBOSE | re.IGNORECASE,
)


class ValidatorError(Exception):
    """Usage or I/O error (exit code 2)."""


def is_commit_sha(value) -> bool:
    return isinstance(value, str) and COMMIT_SHA_RE.fullmatch(value) is not None


def is_sha256(value) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def canonical_pep440(value) -> str | None:
    """Return the canonical PEP 440 spelling, or None when invalid."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _PEP440_RE.fullmatch(text)
    if match is None:
        return None
    parts: list[str] = []
    epoch = match.group("epoch")
    if epoch is not None and int(epoch) != 0:
        parts.append(f"{int(epoch)}!")
    release = ".".join(str(int(part)) for part in
                       match.group("release").split("."))
    parts.append(release)
    pre_l = match.group("pre_l")
    if pre_l is not None:
        letter = {
            "alpha": "a", "a": "a",
            "beta": "b", "b": "b",
            "c": "rc", "rc": "rc", "pre": "rc", "preview": "rc",
        }[pre_l.lower()]
        pre_n = match.group("pre_n")
        parts.append(f"{letter}{int(pre_n) if pre_n is not None else 0}")
    post_n1 = match.group("post_n1")
    post_l = match.group("post_l")
    if post_n1 is not None:
        parts.append(f".post{int(post_n1)}")
    elif post_l is not None:
        post_n = match.group("post_n2")
        parts.append(f".post{int(post_n) if post_n is not None else 0}")
    dev_l = match.group("dev_l")
    if dev_l is not None:
        dev_n = match.group("dev_n")
        parts.append(f".dev{int(dev_n) if dev_n is not None else 0}")
    local = match.group("local")
    if local is not None:
        parts.append("+" + re.sub(r"[-_.]+", ".", local.lower()))
    return "".join(parts)


def canonical_release_tag(tag) -> str | None:
    """Return the PEP 440 version for a canonical ``v<version>`` tag."""
    if not isinstance(tag, str) or not tag.startswith("v"):
        return None
    version = canonical_pep440(tag[1:])
    if version is None:
        return None
    # Only the canonical spelling is accepted (e.g. v0.9.6rc1, never
    # v0.9.6-rc1 or v0.9.6-foo).
    if tag != f"v{version}":
        return None
    return version


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_plain_basename(name) -> bool:
    """True only for a plain single-path-component name (no traversal,
    separators, absolute paths or drive letters)."""
    if not isinstance(name, str) or not name:
        return False
    if name in (".", ".."):
        return False
    if "/" in name or "\\" in name:
        return False
    if os.path.isabs(name) or os.path.splitdrive(name)[0]:
        return False
    if Path(name).name != name:
        return False
    return True


def _inside(base: Path, target: Path) -> bool:
    """True when target resolves strictly inside base (base included only
    for the base itself, which callers reject separately)."""
    try:
        resolved_target = target.resolve()
        resolved_base = base.resolve()
    except OSError:
        return False
    return resolved_target != resolved_base and resolved_target.is_relative_to(
        resolved_base)


def _safe_evidence_path(evidence_dir: Path, relpath) -> Path | None:
    """Join relpath under evidence_dir, returning None when the result would
    escape the directory (absolute path, traversal, drive letter, backslash
    separator or symlink escape)."""
    if not isinstance(relpath, str) or not relpath.strip():
        return None
    if "\\" in relpath or os.path.isabs(relpath) or os.path.splitdrive(
            relpath)[0]:
        return None
    candidate = evidence_dir / relpath
    try:
        resolved = candidate.resolve()
        base_resolved = evidence_dir.resolve()
    except OSError:
        return None
    if resolved == base_resolved or not resolved.is_relative_to(base_resolved):
        return None
    return candidate


def load_json(path: Path) -> dict:
    path = Path(path)
    if not path.is_file():
        raise ValidatorError(f"JSON file not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidatorError(f"invalid JSON in {path}: {exc}") from exc


def _load_schema(name: str) -> dict:
    path = SCHEMA_DIR / name
    if not path.is_file():
        raise ValidatorError(f"schema file missing: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def finding(code: str, severity: str, stage: str, ref: str = "",
            message: str = "") -> dict:
    return {
        "code": code,
        "severity": severity,
        "stage": stage,
        "ref": ref,
        "message": message,
    }


def _parse_iso(value: str | None):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValidatorError(f"invalid ISO-8601 timestamp: {value!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _verdict_from_findings(findings: list[dict]) -> str:
    severities = {f["severity"] for f in findings}
    if SEV_FAIL in severities:
        return VERDICT_FAIL
    if SEV_INCOMPLETE in severities:
        return VERDICT_INCOMPLETE
    if SEV_EXCEPTION in severities:
        return VERDICT_PASS_WITH_EXCEPTIONS
    return VERDICT_PASS


# --------------------------------------------------------------------------
# Minimal structural schema validation (stdlib-only subset)
# --------------------------------------------------------------------------

_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def validate_structural(instance, schema: dict, path: str = "$") -> list[str]:
    errors: list[str] = []
    stype = schema.get("type")
    if stype is not None:
        types = stype if isinstance(stype, list) else [stype]
        checks = []
        for name in types:
            check = _TYPE_CHECKS.get(name)
            if check is None:
                errors.append(f"{path}: unknown schema type {name!r}")
                return errors
            checks.append((name, check))
        if not any(check(instance) for _name, check in checks):
            expected = "/".join(types)
            errors.append(
                f"{path}: expected type {expected}, got "
                f"{type(instance).__name__}")
            return errors
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in enum {schema['enum']}")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(
                f"{path}: string shorter than minLength "
                f"{schema['minLength']} (got {len(instance)})")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(
                f"{path}: string longer than maxLength "
                f"{schema['maxLength']} (got {len(instance)})")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and re.search(pattern, instance) is None:
            errors.append(f"{path}: does not match pattern {pattern}")
    if isinstance(instance, dict):
        for required in schema.get("required", []):
            if required not in instance:
                errors.append(f"{path}: missing required key {required!r}")
        for key, sub in schema.get("properties", {}).items():
            if key in instance:
                errors.extend(
                    validate_structural(instance[key], sub, f"{path}.{key}"))
    if isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            errors.extend(
                validate_structural(item, schema["items"], f"{path}[{index}]"))
    return errors


# --------------------------------------------------------------------------
# 1. Release artifact integrity manifest
# --------------------------------------------------------------------------

def _kind_for(name: str) -> str:
    lowered = name.lower()
    if lowered.endswith(".whl"):
        return "wheel"
    if lowered.endswith((".tar.gz", ".tgz", ".zip")):
        return "sdist"
    if "sbom" in lowered:
        return "sbom"
    if lowered.endswith(".sigstore.json"):
        return "signature"
    return "aux"


def _builder_info() -> dict:
    info = {
        "python": platform.python_version(),
        "platform": platform.platform(),
    }
    tools = {}
    for package in ("build", "twine", "cyclonedx-py"):
        try:
            tools[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            tools[package] = "not-installed"
    info["tools"] = tools
    run_id = os.environ.get("GITHUB_RUN_ID")
    if run_id:
        info["run_id"] = run_id
        info["workflow"] = os.environ.get("GITHUB_WORKFLOW", "")
    return info


def _version_from_wheel_path(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.endswith(".dist-info/METADATA"):
                    for line in archive.read(
                            name).decode("utf-8", "replace").splitlines():
                        if line.startswith("Version:"):
                            return line.split(":", 1)[1].strip()
    except (OSError, zipfile.BadZipFile):
        return None
    return None


def _version_from_wheel(dist: Path) -> str | None:
    for whl in sorted(dist.glob("*.whl")):
        version = _version_from_wheel_path(whl)
        if version is not None:
            return version
    return None


def _pkginfo_from_sdist_path(path: Path) -> dict:
    """Read the top-level PKG-INFO fields from an sdist, safely."""
    fields: dict[str, str] = {}
    tmp = tempfile.mkdtemp(prefix="wp9319-sdist-meta-")
    try:
        with tarfile.open(path, "r:*") as archive:
            try:
                archive.extractall(tmp, filter="data")
            except TypeError:  # Python < 3.11.4 without filter support
                archive.extractall(tmp)
        root = Path(tmp).resolve()
        for dirpath, _dirs, names in os.walk(root):
            if "PKG-INFO" in names:
                candidate = Path(dirpath) / "PKG-INFO"
                if candidate.is_file() and candidate.resolve().is_relative_to(
                        root):
                    text = candidate.read_text(encoding="utf-8",
                                               errors="replace")
                    for line in text.splitlines():
                        if ":" in line and not line.startswith((" ", "\t")):
                            key, _, value = line.partition(":")
                            fields[key.strip()] = value.strip()
                    break
    except (OSError, tarfile.TarError):
        return {}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return fields


def _version_from_pyproject(repo: Path) -> str | None:
    pyproject = repo / "pyproject.toml"
    if not pyproject.is_file():
        return None
    import tomllib
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        return None
    version = data.get("project", {}).get("version")
    return version if isinstance(version, str) else None


def _validate_manifest_version_and_release(manifest: dict) -> dict[str, str]:
    """Return format/version findings for manifest-level identity fields."""
    problems: dict[str, str] = {}
    if not is_commit_sha(manifest.get("commit")):
        problems["invalid_sha_format"] = (
            f"manifest commit {manifest.get('commit')!r} is not a strict "
            "40-character lowercase hex SHA (placeholders are rejected)")
    version = manifest.get("version")
    version_canon = canonical_pep440(version)
    release = manifest.get("release")
    tag_version = canonical_release_tag(release)
    if version_canon is None:
        problems["release_version_mismatch"] = (
            f"manifest version {version!r} is not a valid PEP 440 version")
    elif tag_version is None:
        problems["release_version_mismatch"] = (
            f"manifest release {release!r} is not a canonical PEP 440 tag "
            f"(expected v{version_canon})")
    elif tag_version != version_canon:
        problems["release_version_mismatch"] = (
            f"manifest release {release!r} does not match version "
            f"{version!r} (expected v{version_canon})")
    return problems


def _manifest_commit_binding_problems(manifest: dict) -> list[tuple[str, str, str]]:
    """Return (code, ref, message) for artifact provenance commit binding.

    Every built distribution (wheel/sdist) must carry provenance whose commit
    is a strict 40-character lowercase hex SHA and equals the top-level
    manifest commit.  Any provenance present on other artifacts is bound the
    same way; a missing provenance identity on a built distribution is a
    failure, never silently tolerated.
    """
    problems: list[tuple[str, str, str]] = []
    if not isinstance(manifest, dict):
        return problems
    top_commit = manifest.get("commit")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        return problems
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        kind = str(artifact.get("kind", ""))
        name = str(artifact.get("name", ""))
        provenance = artifact.get("provenance")
        if provenance is None:
            if kind in ("wheel", "sdist"):
                problems.append((
                    "manifest_provenance_missing", name,
                    f"{kind} artifact {name!r} has no provenance; its commit "
                    "identity cannot be bound to the manifest commit"))
            continue
        if not isinstance(provenance, dict):
            problems.append((
                "manifest_provenance_invalid", name,
                f"{kind} artifact {name!r} provenance is not an object"))
            continue
        prov_commit = provenance.get("commit")
        if not is_commit_sha(prov_commit):
            problems.append((
                "invalid_sha_format", name,
                f"{kind} artifact {name!r} provenance commit "
                f"{prov_commit!r} is not a strict 40-character lowercase hex "
                "SHA (placeholders are rejected)"))
        elif is_commit_sha(top_commit) and prov_commit != top_commit:
            problems.append((
                "manifest_provenance_commit_mismatch", name,
                f"{kind} artifact {name!r} provenance commit "
                f"{str(prov_commit)[:12]}... differs from manifest commit "
                f"{str(top_commit)[:12]}..."))
    return problems


def build_manifest(dist, commit: str, repo=None, storage_uri: str | None = None,
                   release: str | None = None,
                   built_at: str | None = None,
                   immutable: bool = False) -> dict:
    """Freeze the integrity manifest for a once-built distribution directory."""
    dist = Path(dist).resolve()
    if not dist.is_dir():
        raise ValidatorError(f"dist directory not found: {dist}")
    if not is_commit_sha(commit):
        raise ValidatorError(
            "invalid_sha_format: commit must be a strict 40-character "
            f"lowercase hex SHA, got {commit!r}")
    repo = Path(repo) if repo else Path.cwd()
    built_at = built_at or datetime.now(timezone.utc).isoformat(timespec="seconds")

    files = sorted(p for p in dist.iterdir() if p.is_file())
    kinds = {p.name: _kind_for(p.name) for p in files}
    sbom_refs = [
        f"{p.name}:{sha256_file(p)}" for p in files if kinds[p.name] == "sbom"
    ]

    artifacts = []
    for path in files:
        kind = kinds[path.name]
        if kind == "aux":
            continue
        entry = {
            "kind": kind,
            "name": path.name,
            "sha256": sha256_file(path),
            "size": path.stat().st_size,
        }
        if kind in ("wheel", "sdist"):
            entry["sbom_refs"] = list(sbom_refs)
            entry["provenance"] = {
                "built_at": built_at,
                "commit": commit,
                "builder": _builder_info(),
            }
        artifacts.append(entry)

    wheel_entries = [a for a in artifacts if a["kind"] == "wheel"]
    sdist_entries = [a for a in artifacts if a["kind"] == "sdist"]
    if len(wheel_entries) != 1 or len(sdist_entries) != 1:
        raise ValidatorError(
            "dist must contain exactly one wheel and one sdist "
            f"(found {len(wheel_entries)} wheel(s), "
            f"{len(sdist_entries)} sdist(s))")

    wheel_path = dist / wheel_entries[0]["name"]
    sdist_path = dist / sdist_entries[0]["name"]
    wheel_version = _version_from_wheel_path(wheel_path)
    sdist_fields = _pkginfo_from_sdist_path(sdist_path)
    sdist_version = sdist_fields.get("Version")
    if wheel_version is None:
        raise ValidatorError(
            "release_version_mismatch: wheel METADATA has no Version field")
    if sdist_version is None:
        raise ValidatorError(
            "release_version_mismatch: sdist PKG-INFO has no Version field")
    wheel_canon = canonical_pep440(wheel_version)
    sdist_canon = canonical_pep440(sdist_version)
    if wheel_canon is None:
        raise ValidatorError(
            "release_version_mismatch: wheel version "
            f"{wheel_version!r} is not PEP 440")
    if sdist_canon is None:
        raise ValidatorError(
            "release_version_mismatch: sdist PKG-INFO version "
            f"{sdist_version!r} is not PEP 440")
    if wheel_canon != sdist_canon:
        raise ValidatorError(
            "release_version_mismatch: wheel METADATA version "
            f"{wheel_version!r} != sdist PKG-INFO version {sdist_version!r}")
    version = wheel_canon
    expected_release = f"v{version}"
    if release is None:
        release = expected_release
    elif canonical_release_tag(release) != version:
        raise ValidatorError(
            "release_version_mismatch: release tag "
            f"{release!r} does not equal canonical tag {expected_release!r} "
            f"for package version {version!r}")

    metadata_freeze = {}
    for rel in _METADATA_FREEZE_FILES:
        candidate = repo / rel
        if candidate.is_file():
            metadata_freeze[rel] = sha256_file(candidate)

    manifest = {
        "schema": MANIFEST_SCHEMA_ID,
        "release": release,
        "version": version,
        "commit": commit,
        "built_at": built_at,
        "builder": _builder_info(),
        "metadata_freeze": metadata_freeze,
        "storage": {
            "uri": storage_uri or dist.as_uri(),
            "immutable": bool(immutable),
            "backend": "local",
        },
        "artifacts": artifacts,
    }
    schema_errors = validate_structural(
        manifest, _load_schema(MANIFEST_SCHEMA_FILE))
    if schema_errors:
        raise ValidatorError(
            "generated manifest violates schema: " + "; ".join(schema_errors))
    return manifest


def _validate_sdist_independently(manifest: dict, dist: Path,
                                 sdist_entry: dict,
                                 findings: list[dict]) -> dict:
    """Extract the sdist and check its metadata without trusting the wheel."""
    result = {"performed": True, "passed": False, "files": 0, "detail": ""}
    name = sdist_entry.get("name", "")
    if not _is_plain_basename(name):
        findings.append(finding(
            "unsafe_artifact_name", SEV_FAIL, "local_readiness",
            ref=str(name),
            message="sdist name is not a plain basename; refusing to open it"))
        result["detail"] = "unsafe sdist name"
        return result
    path = dist / name
    tmp = tempfile.mkdtemp(prefix="wp9628-sdist-")
    try:
        with tarfile.open(path, "r:*") as archive:
            members = archive.getmembers()
            result["files"] = sum(1 for m in members if m.isfile())
            try:
                archive.extractall(tmp, filter="data")
            except TypeError:  # Python < 3.11.4 without filter support
                archive.extractall(tmp)
        pkginfo = None
        tmp_resolved = Path(tmp).resolve()
        for root, _dirs, names in os.walk(tmp):
            if "PKG-INFO" in names:
                candidate = Path(root) / "PKG-INFO"
                if _inside(tmp_resolved, candidate):
                    pkginfo = candidate
                break
        if pkginfo is None:
            result["detail"] = "PKG-INFO missing from sdist"
        else:
            text = pkginfo.read_text(encoding="utf-8", errors="replace")
            fields = {}
            for line in text.splitlines():
                if ":" in line and not line.startswith((" ", "\t")):
                    key, _, value = line.partition(":")
                    fields[key.strip()] = value.strip()
            name = fields.get("Name", "")
            version = fields.get("Version", "")
            version_canon = canonical_pep440(version)
            manifest_canon = canonical_pep440(manifest.get("version"))
            if version_canon is None or version_canon != manifest_canon:
                result["detail"] = (
                    f"PKG-INFO version {version!r} != manifest version "
                    f"{manifest.get('version')!r}")
                findings.append(finding(
                    "release_version_mismatch", SEV_FAIL, "local_readiness",
                    ref=sdist_entry["name"],
                    message=(
                        f"sdist PKG-INFO version {version!r} does not match "
                        f"manifest version {manifest.get('version')!r}")))
            elif result["files"] == 0:
                result["detail"] = "sdist contains no files"
            else:
                result["passed"] = True
                result["detail"] = f"PKG-INFO Name={name} Version={version}"
    except tarfile.TarError as exc:
        result["detail"] = f"sdist extraction failed: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not result["passed"]:
        findings.append(finding(
            "sdist_validation_failed", SEV_FAIL, "local_readiness",
            ref=sdist_entry["name"],
            message=f"independent sdist validation failed: "
                    f"{result['detail'] or 'unknown reason'}"))
    return result


def verify_manifest(manifest: dict, dist, published: dict | None = None) -> dict:
    """Verify dist bytes against the approved manifest; sdist validated
    independently; optional published-hash verification."""
    findings: list[dict] = []
    dist = Path(dist)

    if isinstance(manifest, dict):
        for code, message in _validate_manifest_version_and_release(
                manifest).items():
            findings.append(finding(
                code, SEV_FAIL, "local_readiness", message=message))
        for code, ref, message in _manifest_commit_binding_problems(manifest):
            findings.append(finding(
                code, SEV_FAIL, "local_readiness", ref=ref, message=message))
        artifacts_pre = manifest.get("artifacts")
        if isinstance(artifacts_pre, list):
            for artifact in artifacts_pre:
                if not isinstance(artifact, dict):
                    continue
                if not is_sha256(artifact.get("sha256")):
                    findings.append(finding(
                        "invalid_sha_format", SEV_FAIL, "local_readiness",
                        ref=str(artifact.get("name", "")),
                        message=(
                            f"artifact sha256 {artifact.get('sha256')!r} is "
                            "not a strict 64-character lowercase hex digest "
                            "(placeholders are rejected)")))

    for error in validate_structural(
            manifest, _load_schema(MANIFEST_SCHEMA_FILE)):
        findings.append(finding(
            "manifest_schema_invalid", SEV_FAIL, "local_readiness",
            message=error))
    structural_fail = any(
        f["code"] == "manifest_schema_invalid" for f in findings)
    if structural_fail:
        return {
            "verdict": VERDICT_FAIL,
            "findings": sorted(
                findings, key=lambda f: (f["stage"], f["code"], str(f["ref"]))),
            "sdist_check": {"performed": False, "passed": False,
                            "detail": "manifest schema invalid"},
        }

    artifacts = manifest.get("artifacts", [])
    dist_resolved = Path(dist).resolve()

    # Exactly one wheel and one sdist must be listed.
    wheel_entries = [a for a in artifacts if a.get("kind") == "wheel"]
    sdist_entries = [a for a in artifacts if a.get("kind") == "sdist"]
    if len(wheel_entries) != 1:
        findings.append(finding(
            "artifact_count_invalid", SEV_FAIL, "local_readiness",
            message=f"manifest must list exactly one wheel (found "
                    f"{len(wheel_entries)})"))
    if len(sdist_entries) != 1:
        findings.append(finding(
            "artifact_count_invalid", SEV_FAIL, "local_readiness",
            message=f"manifest must list exactly one sdist (found "
                    f"{len(sdist_entries)})"))

    # Immutable storage identity is mandatory.
    storage = manifest.get("storage") or {}
    if storage.get("immutable") is not True:
        findings.append(finding(
            "storage_not_immutable", SEV_FAIL, "local_readiness",
            message="manifest storage is not recorded as immutable; "
                    "promotion requires immutable storage identity"))

    # No untracked files (or symlinks/subdirectories) may hide in dist.
    tracked_names = {str(a.get("name")) for a in artifacts}
    for entry in sorted(Path(dist).iterdir()):
        if entry.is_symlink():
            findings.append(finding(
                "untracked_dist_file", SEV_FAIL, "local_readiness",
                ref=entry.name,
                message="symlink inside dist; artifact bytes must be plain "
                        "files"))
        elif entry.is_dir():
            findings.append(finding(
                "untracked_dist_file", SEV_FAIL, "local_readiness",
                ref=entry.name,
                message="unexpected subdirectory inside dist"))
        elif entry.is_file() and entry.name not in tracked_names \
                and entry.name not in _ALLOWED_DIST_EXTRAS:
            findings.append(finding(
                "untracked_dist_file", SEV_FAIL, "local_readiness",
                ref=entry.name,
                message="file inside dist is not listed in the approved "
                        "manifest"))

    for artifact in artifacts:
        name = artifact.get("name", "")
        if not _is_plain_basename(name):
            findings.append(finding(
                "unsafe_artifact_name", SEV_FAIL, "local_readiness",
                ref=str(name),
                message="artifact name is not a plain basename (traversal, "
                        "separator or absolute path); refusing to open it"))
            continue
        path = Path(dist) / name
        if path.is_symlink() or not _inside(dist_resolved, path):
            findings.append(finding(
                "unsafe_artifact_path", SEV_FAIL, "local_readiness",
                ref=str(name),
                message="artifact path is a symlink or escapes dist"))
            continue
        if not path.is_file():
            findings.append(finding(
                "artifact_missing", SEV_FAIL, "local_readiness",
                ref=str(name),
                message=f"approved artifact missing from dist: {name}"))
            continue
        actual = sha256_file(path)
        if actual != artifact["sha256"]:
            code = ("substituted_wheel" if artifact["kind"] == "wheel"
                    else "artifact_hash_mismatch")
            findings.append(finding(
                code, SEV_FAIL, "local_readiness", ref=str(name),
                message=(
                    f"{artifact['kind']} bytes differ from approved manifest "
                    f"(approved {str(artifact['sha256'])[:12]}..., found "
                    f"{actual[:12]}...); possible substitution or rebuild")))
        if isinstance(artifact.get("size"), int) \
                and path.stat().st_size != artifact["size"]:
            findings.append(finding(
                "artifact_size_mismatch", SEV_FAIL, "local_readiness",
                ref=str(name),
                message=(
                    f"{artifact['kind']} size {path.stat().st_size} differs "
                    f"from approved manifest size {artifact['size']}")))

    # Verify the wheel's own METADATA version against the manifest version.
    if len(wheel_entries) == 1:
        wheel_entry = wheel_entries[0]
        wheel_name = str(wheel_entry.get("name"))
        if _is_plain_basename(wheel_name):
            wheel_path = Path(dist) / wheel_name
            if wheel_path.is_file() and not wheel_path.is_symlink():
                wheel_version = _version_from_wheel_path(wheel_path)
                manifest_canon = canonical_pep440(manifest.get("version"))
                if wheel_version is None:
                    findings.append(finding(
                        "wheel_metadata_invalid", SEV_FAIL,
                        "local_readiness", ref=wheel_name,
                        message="wheel archive has no .dist-info/METADATA "
                                "Version field"))
                elif canonical_pep440(wheel_version) != manifest_canon:
                    findings.append(finding(
                        "release_version_mismatch", SEV_FAIL,
                        "local_readiness", ref=wheel_name,
                        message=(
                            f"wheel METADATA version {wheel_version!r} does "
                            f"not match manifest version "
                            f"{manifest.get('version')!r}")))

    sdist_check = {"performed": False, "passed": False, "detail": ""}
    if len(sdist_entries) == 1:
        sdist_entry = sdist_entries[0]
        sdist_name = str(sdist_entry.get("name"))
        sdist_unverifiable = any(
            f["code"] in ("artifact_missing", "artifact_hash_mismatch",
                          "substituted_wheel", "unsafe_artifact_name",
                          "unsafe_artifact_path") and f["ref"] == sdist_name
            for f in findings)
        if not sdist_unverifiable:
            sdist_check = _validate_sdist_independently(
                manifest, dist, sdist_entry, findings)

    if published is not None:
        for artifact in artifacts:
            if artifact.get("kind") not in ("wheel", "sdist"):
                continue
            published_hash = published.get(artifact["kind"])
            if published_hash is None:
                findings.append(finding(
                    "published_hash_missing", SEV_INCOMPLETE,
                    "post_publication", ref=str(artifact.get("name")),
                    message=f"no published hash recorded for "
                            f"{artifact['kind']}"))
            elif not is_sha256(published_hash):
                findings.append(finding(
                    "invalid_sha_format", SEV_FAIL, "post_publication",
                    ref=str(artifact.get("name")),
                    message=(
                        f"published {artifact['kind']} hash "
                        f"{published_hash!r} is not a strict 64-character "
                        "lowercase hex digest")))
            elif published_hash != artifact["sha256"]:
                code = ("substituted_wheel"
                        if artifact["kind"] == "wheel"
                        else "published_hash_mismatch")
                findings.append(finding(
                    code, SEV_FAIL, "post_publication",
                    ref=str(artifact.get("name")),
                    message=(
                        f"published {artifact['kind']} hash differs from the "
                        f"approved manifest; promote only the approved "
                        f"distributions")))

    return {
        "verdict": _verdict_from_findings(findings),
        "findings": sorted(
            findings, key=lambda f: (f["stage"], f["code"], str(f["ref"]))),
        "sdist_check": sdist_check,
    }


# --------------------------------------------------------------------------
# 2. Dogfooding & qualification evidence validator
# --------------------------------------------------------------------------

def _evidence_format_findings(plan: dict, observed: dict) -> list[dict]:
    """Strict hex-format validation independent of structural schema checks."""
    findings: list[dict] = []

    def bad(ref: str, value, label: str, pattern: str) -> None:
        findings.append(finding(
            "invalid_sha_format", SEV_FAIL, "qualification", ref=ref,
            message=(
                f"{label} {value!r} is not a strict {pattern}-character "
                "lowercase hex digest (placeholders are rejected)")))

    if isinstance(plan, dict):
        commit = plan.get("candidate_commit")
        if commit is not None and not is_commit_sha(commit):
            bad("plan.candidate_commit", commit, "plan candidate_commit", "40")
        approved = plan.get("approved_distribution")
        if isinstance(approved, dict):
            for key in ("wheel_sha256", "sdist_sha256"):
                value = approved.get(key)
                if value is not None and not is_sha256(value):
                    bad(f"plan.approved_distribution.{key}", value,
                        f"plan approved {key}", "64")
        qualified = plan.get("qualified_wheel_sha256")
        if qualified is not None and not is_sha256(qualified):
            bad("plan.qualified_wheel_sha256", qualified,
                "plan qualified_wheel_sha256", "64")
        docs = plan.get("frozen_documents")
        if isinstance(docs, list):
            for doc in docs:
                if isinstance(doc, dict) and doc.get("sha256") is not None \
                        and not is_sha256(doc.get("sha256")):
                    bad(f"plan.frozen_documents[{doc.get('path')!r}]",
                        doc.get("sha256"), "frozen document sha256", "64")
    if isinstance(observed, dict):
        commit = observed.get("candidate_commit")
        if commit is not None and not is_commit_sha(commit):
            bad("observed.candidate_commit", commit,
                "observed candidate_commit", "40")
        dist = observed.get("distribution_sha256")
        if isinstance(dist, dict):
            for key in ("wheel", "sdist"):
                value = dist.get(key)
                if value is not None and not is_sha256(value):
                    bad(f"observed.distribution_sha256.{key}", value,
                        f"observed {key} hash", "64")
        records = observed.get("records")
        if isinstance(records, list):
            for record in records:
                if not isinstance(record, dict):
                    continue
                commit = record.get("commit")
                if commit is not None and not is_commit_sha(commit):
                    bad(f"record:{record.get('id')}", commit,
                        "record commit", "40")
                evidence_sha = record.get("evidence_sha256")
                if evidence_sha is not None and not is_sha256(evidence_sha):
                    bad(f"record:{record.get('id')}", evidence_sha,
                        "record evidence_sha256", "64")
    return findings


def _approval_binding_problems(approval: dict, plan: dict) -> list[tuple[str, str]]:
    """Return (code, message) pairs for approval identity binding errors."""
    problems: list[tuple[str, str]] = []
    if not isinstance(approval, dict):
        return [("approval_binding_mismatch",
                 "approval record is not an object")]
    if approval.get("approve_publication") not in (None, "approve"):
        problems.append((
            "approval_binding_mismatch",
            f"approval decision {approval.get('approve_publication')!r} is "
            "not 'approve'"))
    approved = plan.get("approved_distribution")
    approved = approved if isinstance(approved, dict) else {}
    expected = {
        "release": plan.get("release"),
        "candidate_commit": plan.get("candidate_commit"),
        "wheel_sha256": approved.get("wheel_sha256"),
        "sdist_sha256": approved.get("sdist_sha256"),
    }
    for field, expected_value in expected.items():
        if not expected_value:
            problems.append((
                "approval_binding_mismatch",
                f"cannot bind approval: plan has no {field}"))
            continue
        actual = approval.get(field)
        if actual is None:
            problems.append((
                "approval_binding_missing",
                f"approval record does not bind {field}"))
        elif actual != expected_value:
            problems.append((
                "approval_binding_mismatch",
                f"approval {field} {actual!r} does not match plan "
                f"{expected_value!r} (stale or replayed approval)"))
    return problems


def validate_evidence(plan: dict, observed: dict, evidence_dir=None,
                      published: dict | None = None,
                      frozen_base=None) -> dict:
    """Deterministically reconcile the frozen plan against observed evidence.

    Never converts missing mandatory proof to PASS: gaps surface as
    INCOMPLETE (unwaived) or tracked EXCEPTION (owner-accepted waiver).
    """
    findings: list[dict] = []
    findings.extend(_evidence_format_findings(plan, observed))

    for error in validate_structural(
            plan, _load_schema(PLAN_SCHEMA_FILE)):
        findings.append(finding(
            "plan_schema_invalid", SEV_FAIL, "local_readiness",
            message=error))
    for error in validate_structural(
            observed, _load_schema(OBSERVED_SCHEMA_FILE)):
        findings.append(finding(
            "observed_schema_invalid", SEV_FAIL, "local_readiness",
            message=error))
    if any(f["severity"] == SEV_FAIL for f in findings):
        # Schema failure: nothing downstream was assessed; every stage
        # without findings stays NOT_ASSESSED (never PASS).
        return _evidence_report(plan, findings, published, assessed=set())

    candidate_commit = plan.get("candidate_commit")
    records = observed.get("records", [])

    # Stages actually exercised by this plan; unexercised stages must never
    # be reported as PASS.
    assessed: set[str] = {"qualification"}
    if plan.get("frozen_documents") or plan.get("require_cleanup"):
        assessed.add("local_readiness")
    if plan.get("required_ci_jobs"):
        assessed.add("remote_ci")
    if "approval" in plan.get("required_stages", []):
        assessed.add("approval")
    if published is not None:
        assessed.add("post_publication")

    # --- duplicate IDs ----------------------------------------------------
    seen: set[str] = set()
    duplicates: set[str] = set()
    for record in records:
        rid = str(record.get("id", ""))
        if rid in seen:
            duplicates.add(rid)
        seen.add(rid)
    for rid in sorted(duplicates):
        findings.append(finding(
            "duplicate_id", SEV_FAIL, "qualification", ref=rid,
            message=f"observed evidence id {rid} appears more than once"))

    # --- frozen source documents (outside candidate control) --------------
    base = Path(frozen_base) if frozen_base else Path.cwd()
    for doc in plan.get("frozen_documents", []):
        doc_path = Path(doc["path"])
        if not doc_path.is_absolute():
            doc_path = base / doc_path
        if not doc_path.is_file():
            findings.append(finding(
                "frozen_document_mismatch", SEV_FAIL, "local_readiness",
                ref=str(doc["path"]),
                message="frozen source document is missing; the plan cannot "
                        "be validated against its recorded hash"))
        elif sha256_file(doc_path) != doc["sha256"]:
            findings.append(finding(
                "frozen_document_mismatch", SEV_FAIL, "local_readiness",
                ref=str(doc["path"]),
                message="frozen source document hash differs from the "
                        "recorded value; expectations were altered"))

    # --- commit binding ---------------------------------------------------
    if observed.get("candidate_commit") != candidate_commit:
        findings.append(finding(
            "mismatched_commit", SEV_FAIL, "qualification",
            message=(
                f"observed candidate commit "
                f"{str(observed.get('candidate_commit'))[:12]}... differs from "
                f"the planned commit {str(candidate_commit)[:12]}...")))

    # --- expected vs observed IDs (rounds and unattended days) ------------
    exceptions_by_id = {
        str(exc.get("id")): exc for exc in plan.get("exceptions", [])}
    observed_ids = {str(r.get("id")) for r in records}

    def _missing_id(rid: str, code: str) -> None:
        exc = exceptions_by_id.get(rid)
        if exc:
            accepted = (exc.get("status") == "accepted"
                        and bool(exc.get("owner")))
            findings.append(finding(
                "tracked_exception",
                SEV_EXCEPTION if accepted else SEV_INFO,
                "qualification", ref=rid,
                message=(
                    f"exception for {rid}: owner={exc.get('owner')} "
                    f"status={exc.get('status')} "
                    f"reason={exc.get('reason', '')}")))
            if accepted:
                return
        findings.append(finding(
            code, SEV_INCOMPLETE, "qualification", ref=rid,
            message=f"expected {rid} has no observed evidence; mandatory "
                    f"proof is missing and is never converted to PASS"))

    for rid in plan.get("expected_rounds", []):
        if rid not in observed_ids:
            _missing_id(rid, "missing_round")
    for day in plan.get("unattended_days", []):
        if day not in observed_ids:
            _missing_id(day, "missing_unattended_day")

    # --- verdicts ----------------------------------------------------------
    for record in records:
        rid = str(record.get("id"))
        verdict = record.get("verdict")
        if not verdict:
            findings.append(finding(
                "missing_verdict", SEV_INCOMPLETE, "qualification", ref=rid,
                message="observed record carries no verdict"))
        elif verdict != VERDICT_PASS:
            findings.append(finding(
                "verdict_not_pass", SEV_FAIL, "qualification", ref=rid,
                message=f"observed verdict for {rid} is {verdict!r}, "
                        f"expected PASS"))

    # --- profile ------------------------------------------------------------
    if observed.get("profile") != plan.get("expected_profile"):
        findings.append(finding(
            "wrong_profile", SEV_FAIL, "qualification",
            message=(
                f"observed profile {observed.get('profile')!r} differs from "
                f"expected profile {plan.get('expected_profile')!r}")))

    # --- stale evidence (freeze window and superseded commits) -------------
    freeze_dt = _parse_iso(plan.get("evidence_freeze_after"))
    for record in records:
        rid = str(record.get("id"))
        record_commit = record.get("commit")
        if record_commit is not None and record_commit != candidate_commit:
            findings.append(finding(
                "stale_evidence", SEV_INCOMPLETE, "qualification", ref=rid,
                message=(
                    f"evidence for {rid} is bound to superseded commit "
                    f"{str(record_commit)[:12]}...; requalify on the "
                    f"candidate commit")))
        ts = _parse_iso(record.get("timestamp"))
        if freeze_dt is not None:
            if ts is None:
                findings.append(finding(
                    "missing_evidence_timestamp", SEV_INCOMPLETE,
                    "qualification", ref=rid,
                    message=(
                        f"evidence for {rid} carries no timestamp while an "
                        f"evidence freeze is configured; staleness cannot "
                        f"be ruled out")))
            elif ts < freeze_dt:
                findings.append(finding(
                    "stale_evidence", SEV_INCOMPLETE, "qualification",
                    ref=rid,
                    message=(
                        f"evidence for {rid} predates the evidence freeze "
                        f"({plan.get('evidence_freeze_after')})")))

    # --- distribution hashes -------------------------------------------------
    approved = plan.get("approved_distribution", {})
    observed_dist = observed.get("distribution_sha256", {})
    if observed_dist.get("wheel") != approved.get("wheel_sha256"):
        findings.append(finding(
            "distribution_hash_mismatch", SEV_FAIL, "qualification",
            message=(
                "observed wheel hash differs from the approved manifest "
                "hash (possible wheel substitution)")))
    if observed_dist.get("sdist") != approved.get("sdist_sha256"):
        findings.append(finding(
            "distribution_hash_mismatch", SEV_FAIL, "qualification",
            message=(
                "observed sdist hash differs from the approved manifest "
                "hash")))
    qualified = plan.get("qualified_wheel_sha256")
    if qualified and qualified != approved.get("wheel_sha256"):
        # WP-9319 / RI-06: a candidate-supplied reconciliation record can
        # never downgrade a qualified/approved wheel-hash mismatch. The only
        # accepted remedy is fresh qualification against the approved wheel.
        findings.append(finding(
            "qualification_reconciliation_required", SEV_FAIL,
            "qualification",
            message=(
                f"qualified wheel {qualified[:12]}... differs from the "
                f"approved wheel "
                f"{str(approved.get('wheel_sha256'))[:12]}...; fresh "
                f"qualification against the approved wheel is required. "
                f"Note: different hashes alone do not establish a product "
                f"defect.")))

    # --- sealed artifacts (SHA256SUMS integrity) -------------------------------
    sealed = observed.get("sealed_sums") or {}
    ed = Path(evidence_dir) if evidence_dir else None
    if sealed and ed is None:
        findings.append(finding(
            "sealed_unverified", SEV_INCOMPLETE, "qualification",
            message="sealed sums recorded but no evidence directory was "
                    "provided; sealed artifacts cannot be verified"))
    if ed is not None:
        # SHA256SUMS existence and integrity are always checked when an
        # evidence directory is provided, even if sealed_sums is absent.
        sums_path = ed / "SHA256SUMS"
        if not sums_path.is_file():
            findings.append(finding(
                "sha256sums_missing", SEV_INCOMPLETE, "qualification",
                message="evidence directory provided but SHA256SUMS is "
                        "missing; sealed integrity cannot be verified"))
        else:
            for line in sums_path.read_text(
                    encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) < 2:
                    findings.append(finding(
                        "sha256sums_malformed", SEV_FAIL, "qualification",
                        message=f"malformed SHA256SUMS line: {line!r}"))
                    continue
                listed_hash, relpath = parts[0], parts[-1].lstrip("*")
                target = _safe_evidence_path(ed, relpath)
                if target is None:
                    findings.append(finding(
                        "unsafe_evidence_path", SEV_FAIL, "qualification",
                        ref=str(relpath),
                        message="SHA256SUMS entry escapes the evidence "
                                "directory; refusing to read it"))
                    continue
                if relpath in sealed and sealed[relpath] != listed_hash:
                    findings.append(finding(
                        "changed_report_bytes", SEV_FAIL,
                        "qualification", ref=str(relpath),
                        message="SHA256SUMS file disagrees with the sealed "
                                "sums recorded in the evidence"))
                if not target.is_file():
                    findings.append(finding(
                        "sealed_integrity_failed", SEV_FAIL,
                        "qualification", ref=str(relpath),
                        message="file listed in SHA256SUMS is missing"))
                elif sha256_file(target) != listed_hash:
                    findings.append(finding(
                        "changed_report_bytes", SEV_FAIL, "qualification",
                        ref=str(relpath),
                        message="report bytes differ from the sealed "
                                "SHA256SUMS entry"))
        for relpath, expected in sorted(sealed.items()):
            target = _safe_evidence_path(ed, relpath)
            if target is None:
                findings.append(finding(
                    "unsafe_evidence_path", SEV_FAIL, "qualification",
                    ref=str(relpath),
                    message="sealed sums entry escapes the evidence "
                            "directory; refusing to read it"))
                continue
            if not target.is_file():
                findings.append(finding(
                    "sealed_integrity_failed", SEV_FAIL, "qualification",
                    ref=str(relpath),
                    message="sealed evidence file is missing"))
            elif sha256_file(target) != expected:
                findings.append(finding(
                    "changed_report_bytes", SEV_FAIL, "qualification",
                    ref=str(relpath),
                    message="report bytes differ from the sealed "
                            "SHA256SUMS entry"))
        for record in records:
            evidence_file = record.get("evidence_file")
            if not evidence_file:
                continue
            if sealed and evidence_file not in sealed:
                findings.append(finding(
                    "unsealed_evidence", SEV_INCOMPLETE, "qualification",
                    ref=str(evidence_file),
                    message="record references evidence not present in the "
                            "sealed SHA256SUMS"))
            elif (sealed and record.get("evidence_sha256")
                    and sealed[evidence_file] != record["evidence_sha256"]):
                findings.append(finding(
                    "changed_report_bytes", SEV_FAIL, "qualification",
                    ref=str(evidence_file),
                    message="record hash differs from the sealed sum"))

    # --- required CI jobs ------------------------------------------------------
    ci_statuses: dict[str, list] = {}
    for job in observed.get("ci_jobs", []):
        ci_statuses.setdefault(str(job.get("name")), []).append(
            job.get("status"))
    for name in sorted(ci_statuses):
        if len(ci_statuses[name]) > 1:
            findings.append(finding(
                "duplicate_ci_job", SEV_FAIL, "remote_ci", ref=name,
                message=(f"CI job {name} was observed "
                         f"{len(ci_statuses[name])} times; a later result "
                         f"cannot overwrite an earlier one")))
    for job in plan.get("required_ci_jobs", []):
        statuses = ci_statuses.get(job)
        if statuses is None:
            findings.append(finding(
                "missing_ci_shard", SEV_INCOMPLETE, "remote_ci", ref=job,
                message=f"required CI job {job} has no observed result"))
        elif any(status != "success" for status in statuses):
            findings.append(finding(
                "ci_job_not_green", SEV_FAIL, "remote_ci", ref=job,
                message=f"required CI job {job} finished with status "
                        f"{statuses!r}"))

    # --- cleanup -----------------------------------------------------------------
    if plan.get("require_cleanup"):
        cleanup = observed.get("cleanup") or {}
        if cleanup.get("completed") is not True:
            findings.append(finding(
                "cleanup_missing", SEV_INCOMPLETE, "local_readiness",
                message="required cleanup of the qualification run is not "
                        "recorded as completed"))

    # --- approval -----------------------------------------------------------------
    if "approval" in plan.get("required_stages", []):
        approval = observed.get("approval") or {}
        if approval.get("present") is not True or not approval.get("owner"):
            findings.append(finding(
                "approval_missing", SEV_INCOMPLETE, "approval",
                message="no owner approval recorded; qualification cannot "
                        "proceed to publication"))
        else:
            for code, message in _approval_binding_problems(approval, plan):
                severity = (SEV_INCOMPLETE
                            if code == "approval_binding_missing"
                            else SEV_FAIL)
                findings.append(finding(
                    code, severity, "approval", message=message))

    # --- post-publication verification ---------------------------------------------
    if published is not None:
        for kind in ("wheel", "sdist"):
            approved_hash = approved.get(f"{kind}_sha256")
            published_hash = published.get(kind)
            if published_hash is None:
                findings.append(finding(
                    "published_hash_missing", SEV_INCOMPLETE,
                    "post_publication", ref=kind,
                    message=f"no published {kind} hash recorded"))
            elif published_hash != approved_hash:
                code = ("substituted_wheel" if kind == "wheel"
                        else "published_hash_mismatch")
                findings.append(finding(
                    code, SEV_FAIL, "post_publication", ref=kind,
                    message=f"published {kind} hash differs from the "
                            f"approved manifest"))
    elif "post_publication" in plan.get("required_stages", []):
        findings.append(finding(
            "post_publication_unverified", SEV_INCOMPLETE,
            "post_publication",
            message="post-publication verification was not performed"))

    return _evidence_report(plan, findings, published, assessed=assessed)


def _stage_verdicts(findings: list[dict], published: dict | None,
                    assessed: set[str]) -> dict:
    stages = {}
    for stage in STAGES:
        stage_findings = [f for f in findings if f["stage"] == stage]
        if not stage_findings:
            # Stages that were never exercised are NOT_ASSESSED, never PASS.
            if stage in assessed or (stage == "post_publication"
                                     and published is not None):
                stages[stage] = VERDICT_PASS
            else:
                stages[stage] = VERDICT_NOT_ASSESSED
            continue
        severities = {f["severity"] for f in stage_findings}
        if SEV_FAIL in severities:
            stages[stage] = VERDICT_FAIL
        elif SEV_INCOMPLETE in severities:
            stages[stage] = VERDICT_INCOMPLETE
        elif SEV_EXCEPTION in severities:
            stages[stage] = VERDICT_PASS_WITH_EXCEPTIONS
        else:
            stages[stage] = VERDICT_PASS
    return stages


def _evidence_report(plan: dict, findings: list[dict],
                     published: dict | None, assessed: set[str]) -> dict:
    ordered = sorted(
        findings, key=lambda f: (f["stage"], f["code"], str(f["ref"])))
    # Deduplicate identical findings raised by overlapping checks.
    unique: list[dict] = []
    seen: set[tuple] = set()
    for f in ordered:
        key = (f["code"], str(f["ref"]), f["message"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(f)
    return {
        "verdict": _verdict_from_findings(unique),
        "stage_verdicts": _stage_verdicts(unique, published, assessed),
        "findings": unique,
        "exceptions": plan.get("exceptions", []),
        "counts": {
            "fail": sum(1 for f in unique if f["severity"] == SEV_FAIL),
            "incomplete": sum(
                1 for f in unique if f["severity"] == SEV_INCOMPLETE),
            "exception": sum(
                1 for f in unique if f["severity"] == SEV_EXCEPTION),
            "info": sum(1 for f in unique if f["severity"] == SEV_INFO),
        },
    }


# --------------------------------------------------------------------------
# 3. Disposable promotion dry run (local directory only)
# --------------------------------------------------------------------------

class _PromotionRefused(Exception):
    def __init__(self, code: str, message: str, findings: list[dict]):
        super().__init__(message)
        self.code = code
        self.message = message
        self.findings = findings


def _refusal_report(code: str, message: str, findings: list[dict]) -> dict:
    return {
        "verdict": "REFUSED",
        "code": code,
        "message": message,
        "findings": findings,
        "destination_untouched": True,
    }


def promote_dry_run(manifest: dict, dist, dest, plan: dict, observed: dict,
                    evidence_dir=None, approval: dict | None = None,
                    frozen_base=None) -> dict:
    """Rehearse promotion into a disposable local directory.

    Every check runs BEFORE any write.  Refusals leave the destination
    untouched.  PyPI and GitHub are never contacted.
    """
    # 1. Destination sanity: local directory only.  Both paths are resolved
    #    before the disjointness check so symlink aliases of dist cannot slip
    #    through.
    dest_text = str(dest)
    if ("://" in dest_text
            or dest_text.startswith(("pypi:", "git+", "http:", "https:",
                                     "ssh:"))):
        return _refusal_report(
            "invalid_destination",
            "promotion destination must be a local directory; PyPI/GitHub "
            "publication is never exercised by the dry run",
            [finding("invalid_destination", SEV_FAIL, "approval",
                     message=dest_text)])
    dist = Path(dist).resolve()
    dest = Path(dest).resolve()
    if dest == dist or dest in dist.parents or dist in dest.parents:
        return _refusal_report(
            "invalid_destination",
            "destination must be disjoint from the build directory",
            [finding("invalid_destination", SEV_FAIL, "approval",
                     message=f"dist={dist} dest={dest}")])

    # 2. Authorization: explicit owner approval required.
    if (not isinstance(approval, dict)
            or approval.get("present") is not True
            or not approval.get("owner")):
        return _refusal_report(
            "unauthorized_publication",
            "publication refused before any write: no valid approval record",
            [finding("unauthorized_publication", SEV_FAIL, "approval",
                     message="missing or invalid approval record "
                             "(present + owner required)")])

    # 3. Complete plan: frozen expectations reconciled against observations.
    if plan is None or observed is None:
        return _refusal_report(
            "incomplete_plan",
            "promotion refused: frozen plan and observed evidence required",
            [finding("incomplete_plan", SEV_FAIL, "qualification",
                     message="plan/observed evidence not supplied")])

    # 3a. Approval identity binding: release + commit + approved hashes.
    approval_problems = _approval_binding_problems(approval, plan)
    if approval_problems:
        return _refusal_report(
            "unauthorized_publication",
            "publication refused before any write: approval record is not "
            "bound to this release, commit and approved distribution hashes",
            [finding(code, SEV_FAIL, "approval", message=message)
             for code, message in approval_problems])

    evidence_report = validate_evidence(plan, observed,
                                        evidence_dir=evidence_dir,
                                        frozen_base=frozen_base)
    if evidence_report["verdict"] in (VERDICT_FAIL, VERDICT_INCOMPLETE):
        return _refusal_report(
            "incomplete_plan",
            "promotion refused: evidence reconciliation verdict is "
            f"{evidence_report['verdict']}",
            evidence_report["findings"])

    # 3b. Manifest <-> plan binding: the manifest must record the planned
    #     commit and the plan's approved distribution hashes.
    approved = plan.get("approved_distribution", {})
    manifest_artifacts = manifest.get("artifacts", [])
    manifest_wheel = next(
        (a for a in manifest_artifacts if a.get("kind") == "wheel"), None)
    manifest_sdist = next(
        (a for a in manifest_artifacts if a.get("kind") == "sdist"), None)
    binding_findings: list[dict] = []
    if manifest.get("commit") != plan.get("candidate_commit"):
        binding_findings.append(finding(
            "manifest_plan_commit_mismatch", SEV_FAIL, "qualification",
            message=(
                f"manifest commit "
                f"{str(manifest.get('commit'))[:12]}... differs from the "
                f"planned candidate commit "
                f"{str(plan.get('candidate_commit'))[:12]}...")))
    if plan.get("release") and manifest.get("release") != plan.get("release"):
        binding_findings.append(finding(
            "manifest_plan_release_mismatch", SEV_FAIL, "qualification",
            message=(
                f"manifest release {manifest.get('release')!r} differs from "
                f"planned release {plan.get('release')!r}")))
    if (manifest_wheel is None
            or manifest_wheel.get("sha256") != approved.get("wheel_sha256")):
        binding_findings.append(finding(
            "manifest_plan_distribution_mismatch", SEV_FAIL,
            "qualification",
            message="manifest wheel hash is not the plan's approved wheel "
                    "hash"))
    if (manifest_sdist is None
            or manifest_sdist.get("sha256") != approved.get("sdist_sha256")):
        binding_findings.append(finding(
            "manifest_plan_distribution_mismatch", SEV_FAIL,
            "qualification",
            message="manifest sdist hash is not the plan's approved sdist "
                    "hash"))
    if binding_findings:
        return _refusal_report(
            "manifest_plan_mismatch",
            "promotion refused: the manifest is not bound to the frozen "
            "plan",
            binding_findings)

    # 4. Exact bytes: manifest verification incl. independent sdist check.
    manifest_report = verify_manifest(manifest, dist)
    if manifest_report["verdict"] == VERDICT_FAIL:
        return _refusal_report(
            "byte_mismatch",
            "promotion refused: dist bytes do not match the approved "
            "manifest",
            manifest_report["findings"])

    # 5. Stage, then promote atomically.
    artifacts = [a for a in manifest["artifacts"]
                 if a.get("kind") in ("wheel", "sdist", "sbom", "signature")]
    for artifact in artifacts:
        if not _is_plain_basename(artifact.get("name")):
            return _refusal_report(
                "unsafe_artifact",
                "promotion refused: artifact name is not a plain basename",
                [finding("unsafe_artifact_name", SEV_FAIL, "local_readiness",
                         ref=str(artifact.get("name")),
                         message="refusing to promote a non-basename path")])
    staging = dest.parent / f".wp9628-staging-{os.getpid()}"
    transaction: dict = {"dest": str(dest), "moved": [], "created_dest": False}
    moved_any = False
    try:
        if staging.exists():
            raise _PromotionRefused(
                "promotion_io_error",
                f"staging directory already exists: {staging}", [])
        staging.mkdir(parents=True)
        (staging / "transaction.json").write_text(
            json.dumps(transaction, indent=2), encoding="utf-8")

        for artifact in artifacts:
            src = dist / artifact["name"]
            staged = staging / artifact["name"]
            shutil.copy2(src, staged)
            if sha256_file(staged) != artifact["sha256"]:
                raise _PromotionRefused(
                    "byte_mismatch",
                    f"staged copy of {artifact['name']} changed during "
                    f"promotion", [])

        sums = "\n".join(
            f"{a['sha256']}  {a['name']}" for a in artifacts) + "\n"
        (staging / "SHA256SUMS").write_text(sums, encoding="utf-8")
        (staging / "artifact-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")

        dest_existed_before = dest.exists()
        if dest_existed_before and any(dest.iterdir()):
            raise _PromotionRefused(
                "destination_not_empty",
                f"refusing to overwrite non-empty destination: {dest}", [])
        dest.mkdir(parents=True, exist_ok=True)
        transaction["created_dest"] = not dest_existed_before

        for staged_file in sorted(staging.iterdir()):
            if staged_file.name == "transaction.json":
                continue
            target = dest / staged_file.name
            if target.exists():
                raise _PromotionRefused(
                    "destination_not_empty",
                    f"refusing to overwrite existing {target}", [])
            os.replace(staged_file, target)
            transaction["moved"].append(staged_file.name)
            moved_any = True
            # Persist the transaction log so recovery can roll back.
            (staging / "transaction.json").write_text(
                json.dumps(transaction, indent=2), encoding="utf-8")

        # Post-promotion verification of the exact bytes at the destination.
        for artifact in artifacts:
            if sha256_file(dest / artifact["name"]) != artifact["sha256"]:
                raise _PromotionRefused(
                    "byte_mismatch",
                    f"destination copy of {artifact['name']} failed post-"
                    f"promotion verification", [])
        promoted_sums = (dest / "SHA256SUMS").read_text(
            encoding="utf-8")
        if promoted_sums != sums:
            raise _PromotionRefused(
                "byte_mismatch", "promoted SHA256SUMS content mismatch", [])
    except _PromotionRefused as refusal:
        # Roll back anything this run moved; leave the destination as found.
        if moved_any:
            for name in transaction["moved"]:
                try:
                    (dest / name).unlink()
                except OSError:
                    pass
            if transaction["created_dest"]:
                try:
                    dest.rmdir()
                except OSError:
                    pass
        shutil.rmtree(staging, ignore_errors=True)
        return _refusal_report(refusal.code, refusal.message, refusal.findings)
    except OSError as exc:
        if moved_any:
            for name in transaction["moved"]:
                try:
                    (dest / name).unlink()
                except OSError:
                    pass
            if transaction["created_dest"]:
                try:
                    dest.rmdir()
                except OSError:
                    pass
        shutil.rmtree(staging, ignore_errors=True)
        return _refusal_report(
            "promotion_io_error", f"promotion I/O failure: {exc}",
            [finding("promotion_io_error", SEV_FAIL, "approval",
                     message=str(exc))])

    shutil.rmtree(staging, ignore_errors=True)
    return {
        "verdict": VERDICT_PASS,
        "code": "promoted",
        "message": f"promoted {len(artifacts)} artifacts to {dest}",
        "findings": [],
        "destination_untouched": False,
        "promoted": [a["name"] for a in artifacts],
        "dest": str(dest),
    }


def promote_recover(staging) -> dict:
    """Roll back an interrupted dry run: remove moved files and staging.

    Files are only unlinked when the transaction records an explicit dest
    and every moved path resolves strictly inside that dest.  Anything
    else is skipped (and reported), never unlinked.
    """
    staging = Path(staging)
    if not staging.is_dir():
        raise ValidatorError(f"staging directory not found: {staging}")
    transaction_path = staging / "transaction.json"
    rolled_back: list[str] = []
    skipped: list[str] = []
    note = ""
    if transaction_path.is_file():
        try:
            transaction = json.loads(
                transaction_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            transaction = {}
        dest_text = str(transaction.get("dest") or "")
        if not dest_text:
            note = ("transaction log carries no explicit dest; refusing to "
                    "roll back files")
        else:
            dest = Path(dest_text).resolve()
            dest_resolved = dest.resolve()
            for name in transaction.get("moved", []):
                name = str(name)
                if not _is_plain_basename(name):
                    skipped.append(name)
                    continue
                target = dest / name
                if not _inside(dest_resolved, target):
                    skipped.append(name)
                    continue
                if target.is_file() and not target.is_symlink():
                    target.unlink()
                    rolled_back.append(name)
                elif target.is_symlink():
                    skipped.append(name)
            if transaction.get("created_dest"):
                try:
                    if dest.is_dir() and not any(dest.iterdir()):
                        dest.rmdir()
                except OSError:
                    pass
    shutil.rmtree(staging, ignore_errors=True)
    return {
        "verdict": VERDICT_PASS,
        "staging_removed": str(staging),
        "rolled_back": rolled_back,
        "skipped": skipped,
        "note": note,
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _print_findings(findings: list[dict]) -> None:
    for f in findings:
        ref = f" [{f['ref']}]" if f["ref"] else ""
        print(f"  {f['severity'].upper():>10} {f['code']}{ref}: {f['message']}")


def _cmd_manifest_record(args) -> int:
    manifest = build_manifest(
        args.dist, args.commit, repo=args.repo, storage_uri=args.storage_uri,
        release=args.release, immutable=bool(args.immutable))
    out = Path(args.out) if args.out else Path(args.dist) / "artifact-manifest.json"
    out.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    print(f"recorded artifact integrity manifest: {out}")
    print(f"  release={manifest['release']} commit={manifest['commit'][:12]}... "
          f"artifacts={len(manifest['artifacts'])}")
    return 0


def _cmd_manifest_verify(args) -> int:
    manifest = load_json(Path(args.manifest))
    published = load_json(Path(args.published)) if args.published else None
    report = verify_manifest(manifest, args.dist, published=published)
    print(f"manifest verdict: {report['verdict']}")
    sdist_check = report["sdist_check"]
    if sdist_check.get("performed"):
        state = "PASS" if sdist_check.get("passed") else "FAIL"
        print(f"  independent sdist validation: {state} "
              f"({sdist_check.get('detail', '')})")
    _print_findings(report["findings"])
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
    return 0 if report["verdict"] == VERDICT_PASS else 1


def _cmd_evidence_validate(args) -> int:
    plan = load_json(Path(args.plan))
    observed = load_json(Path(args.observed))
    published = load_json(Path(args.published)) if args.published else None
    frozen_base = args.frozen_base
    if frozen_base is None:
        frozen_base = Path(args.plan).parent
    report = validate_evidence(plan, observed, evidence_dir=args.evidence_dir,
                               published=published, frozen_base=frozen_base)
    print(f"evidence verdict: {report['verdict']}")
    for stage, verdict in report["stage_verdicts"].items():
        print(f"  {stage}: {verdict}")
    _print_findings(report["findings"])
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
    return 0 if report["verdict"] in (
        VERDICT_PASS, VERDICT_PASS_WITH_EXCEPTIONS) else 1


def _cmd_promote_dry_run(args) -> int:
    manifest = load_json(Path(args.manifest))
    plan = load_json(Path(args.plan))
    observed = load_json(Path(args.observed))
    approval = load_json(Path(args.approval)) if args.approval else None
    report = promote_dry_run(
        manifest, args.dist, args.dest, plan, observed,
        evidence_dir=args.evidence_dir, approval=approval,
        frozen_base=args.frozen_base)
    print(f"promotion dry-run: {report['verdict']}"
          + (f" ({report['code']})" if report.get("code") else ""))
    if report["verdict"] != VERDICT_PASS:
        print(f"  {report['message']}")
    _print_findings(report.get("findings", []))
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
    return 0 if report["verdict"] == VERDICT_PASS else 1


def _cmd_promote_recover(args) -> int:
    report = promote_recover(args.staging)
    print(f"recovery: removed {report['staging_removed']}; rolled back "
          f"{len(report['rolled_back'])} file(s)")
    if report.get("skipped"):
        print(f"  skipped (unsafe): {', '.join(report['skipped'])}")
    if report.get("note"):
        print(f"  note: {report['note']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evidence_validator.py",
        description="WP-9628 release artifact integrity and evidence "
                    "reconciliation (stdlib-only, offline).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_manifest = sub.add_parser("manifest", help="artifact integrity manifest")
    m_sub = p_manifest.add_subparsers(dest="subcommand", required=True)

    p_record = m_sub.add_parser("record", help="freeze the integrity manifest")
    p_record.add_argument("--dist", required=True)
    p_record.add_argument("--commit", required=True)
    p_record.add_argument("--repo", default=None)
    p_record.add_argument("--release", default=None)
    p_record.add_argument("--storage-uri", default=None)
    p_record.add_argument(
        "--immutable", action="store_true",
        help="explicitly attest that the recorded bundle storage identity is "
             "immutable (required for promotion; never assumed)")
    p_record.add_argument("--out", default=None)
    p_record.set_defaults(func=_cmd_manifest_record)

    p_verify = m_sub.add_parser("verify", help="verify dist bytes against "
                                                "the approved manifest")
    p_verify.add_argument("--manifest", required=True)
    p_verify.add_argument("--dist", required=True)
    p_verify.add_argument("--published", default=None,
                          help='JSON {"wheel": "<sha256>", "sdist": "<sha256>"}')
    p_verify.add_argument("--json-out", default=None)
    p_verify.set_defaults(func=_cmd_manifest_verify)

    p_evidence = sub.add_parser("evidence", help="dogfooding/qualification "
                                                 "evidence reconciliation")
    e_sub = p_evidence.add_subparsers(dest="subcommand", required=True)
    p_validate = e_sub.add_parser("validate")
    p_validate.add_argument("--plan", required=True)
    p_validate.add_argument("--observed", required=True)
    p_validate.add_argument("--evidence-dir", default=None)
    p_validate.add_argument("--published", default=None)
    p_validate.add_argument("--frozen-base", default=None)
    p_validate.add_argument("--json-out", default=None)
    p_validate.set_defaults(func=_cmd_evidence_validate)

    p_promote = sub.add_parser("promote", help="disposable promotion dry run "
                                               "(local destination only)")
    pr_sub = p_promote.add_subparsers(dest="subcommand", required=True)
    p_dry = pr_sub.add_parser("dry-run")
    p_dry.add_argument("--manifest", required=True)
    p_dry.add_argument("--dist", required=True)
    p_dry.add_argument("--dest", required=True)
    p_dry.add_argument("--plan", required=True)
    p_dry.add_argument("--observed", required=True)
    p_dry.add_argument("--evidence-dir", default=None)
    p_dry.add_argument("--approval", required=True)
    p_dry.add_argument("--frozen-base", default=None)
    p_dry.add_argument("--json-out", default=None)
    p_dry.set_defaults(func=_cmd_promote_dry_run)
    p_recover = pr_sub.add_parser("recover")
    p_recover.add_argument("--staging", required=True)
    p_recover.set_defaults(func=_cmd_promote_recover)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ValidatorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())