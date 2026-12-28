"""Offline-first package installation, auditing and custom-command expansion.

Package metadata is inert: this module never imports package Python code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Sequence
from urllib.parse import urlparse

from . import fileio, pkg_manifest, safety, security

LOCK_FILENAME = "packages.lock.json"
PINS_FILENAME = "packages.pins.json"
_PIN_FIELDS = ("version", "sha256", "commit")
_STAGED_SOURCE_COMMITS: dict[str, str] = {}
STARTER_PACKS_DIRNAME = "starter_packs"
AGENTS_DIRNAME = "agents"
WORKFLOWS_DIRNAME = "workflows"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_GIT_SCHEMES = {"https", "http", "ssh", "git"}


class StarterPack:
    """One bundled starter pack, discoverable and installable by name.

    Equality with its name (and with its path) keeps both `"pedacito-python"
    in list_starter_packs()` and `pkg_manifest.load_manifest(pack)` natural.
    """

    __slots__ = ("name", "version", "description", "path")

    def __init__(self, manifest: pkg_manifest.PackageManifest, path: Path):
        self.name = manifest.name
        self.version = manifest.version
        self.description = manifest.description
        self.path = path

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"StarterPack({self.name!r})"

    def __fspath__(self) -> str:
        return str(self.path)

    def __eq__(self, other) -> bool:
        if isinstance(other, StarterPack):
            return self.name == other.name
        if isinstance(other, str):
            return self.name == other
        try:
            return self.path == Path(other)
        except TypeError:
            return NotImplemented

    def __hash__(self) -> int:
        return hash(self.name)

    def __lt__(self, other) -> bool:
        return self.name < str(other)


def _starter_packs_root() -> Path:
    return Path(__file__).resolve().parent / STARTER_PACKS_DIRNAME


def starter_pack_path(name) -> Path | None:
    """The bundled starter pack directory named `name`, or None."""
    key = str(name or "").strip()
    if not _NAME_RE.fullmatch(key):
        return None
    root = _starter_packs_root()
    if not root.is_dir():
        return None
    try:
        candidate = security.resolve_safe_path(root, key)
    except (security.SecurityError, OSError):
        return None
    if not candidate.is_dir():
        return None
    if not (candidate / pkg_manifest.MANIFEST_FILENAME).is_file():
        return None
    return candidate


def list_starter_packs() -> list[StarterPack]:
    """Every valid bundled starter pack, sorted by name."""
    root = _starter_packs_root()
    if not root.is_dir():
        return []
    packs: list[StarterPack] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        try:
            manifest = pkg_manifest.load_manifest(entry)
        except (ValueError, OSError, security.SecurityError):
            continue
        packs.append(StarterPack(manifest, entry))
    return packs


def _has_link_component(base: Path, rel_path: str | Path) -> bool:
    """True when any unresolved path component under `base` is a symlink or
    Windows junction/reparse point. Must run BEFORE `Path.resolve()`."""
    raw = str(rel_path or "").replace("\\", "/")
    cur = Path(base)
    for part in raw.split("/"):
        if not part or part == ".":
            continue
        cur = cur / part
        try:
            if cur.is_symlink() or security.is_junction_or_reparse(cur):
                return True
        except OSError:
            return True
    return False


def _starter_pack_subdir(pack_name, subdir: str) -> Path | None:
    """`<pack>/<subdir>` resolved inside the bundled pack, or None.

    Every unresolved component under the pack root is checked for symlinks and
    Windows junctions BEFORE ``security.resolve_safe_path``."""
    pack = starter_pack_path(pack_name)
    if pack is None:
        return None
    if _has_link_component(pack, subdir):
        return None
    try:
        candidate = security.resolve_safe_path(pack, subdir)
    except (security.SecurityError, OSError):
        return None
    return candidate if candidate.is_dir() else None


def starter_pack_agents_dir(pack_name) -> Path | None:
    """The bundled starter pack's read-only persona directory, or None."""
    return _starter_pack_subdir(pack_name, AGENTS_DIRNAME)


def starter_pack_workflows_dir(pack_name) -> Path | None:
    """The bundled starter pack's workflow DAG directory, or None."""
    return _starter_pack_subdir(pack_name, WORKFLOWS_DIRNAME)


@dataclass(frozen=True)
class InstalledPackage:
    name: str
    version: str
    kind: str
    path: Path
    source: str
    sha256: str
    trusted: bool
    capabilities: tuple[str, ...]
    # "user" or "project"; empty for callers that pass an opaque container
    # path and do not care which store it represents.
    scope: str = ""


@dataclass(frozen=True)
class AuditReport:
    name: str
    version: str
    capabilities: tuple[str, ...]
    risk_level: str
    warnings: tuple[str, ...]
    trusted: bool


@dataclass(frozen=True)
class PackageEvalReport:
    package_name: str
    version: str
    mode: str
    baseline_prompt_tokens: int
    package_prompt_tokens: int
    token_delta: int
    trigger_hits: int
    trigger_total: int
    baseline_pass_rate: float | None
    package_pass_rate: float | None
    pass_rate_delta: float | None
    verdict: str
    notes: tuple[str, ...]


def _eval_package_path(path_or_name: str, root: Path | None) -> Path:
    candidate = Path(path_or_name).expanduser()
    if candidate.exists():
        candidate = candidate.resolve()
        return candidate.parent if candidate.is_file() else candidate
    starter = starter_pack_path(path_or_name)
    if starter is not None:
        return starter
    for package in list_packages(root=root, scope=None):
        if package.name == path_or_name:
            return package.path
    raise ValueError(f"package not found: {path_or_name}")


def eval_package(path_or_name: str, *, root: Path | None = None, cfg=None,
                 offline: bool = True,
                 task_ids: Sequence[str] = ()) -> PackageEvalReport:
    """Compare a package's prompt/trigger footprint with a no-plugin baseline."""
    from . import prompt_inspect
    notes: list[str] = []
    try:
        package_path = _eval_package_path(path_or_name, root)
        manifest = pkg_manifest.load_manifest(package_path)
    except (OSError, ValueError, security.SecurityError) as exc:
        return PackageEvalReport(
            str(path_or_name), "", "offline" if offline else "live", 0, 0, 0,
            0, 0, None, None, None, "fail",
            (f"invalid or unreadable package manifest: {exc}",))

    skill_files = []
    skills_root = package_path / "skills"
    if skills_root.is_dir():
        skill_files.extend(sorted(p for p in skills_root.rglob("*.md") if p.is_file()))
    for p in sorted(package_path.glob("*.md")):
        if p.name.lower() not in ("readme.md", "changelog.md"):
            skill_files.append(p)
    skill_texts = []
    trigger_rows = []
    from .memory import _frontmatter
    from .skills import _parse_triggers, _trigger_score
    for file in dict.fromkeys(skill_files):
        try:
            meta, body = _frontmatter(file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        title = str(meta.get("name") or file.stem)
        description = str(meta.get("description") or "")
        skill_texts.append(f"## {title}\n{description}\n{body.strip()}")
        triggers = tuple(_parse_triggers(meta.get("triggers", "")))
        trigger_rows.append((title, triggers))

    baseline_text = ""
    if root is not None:
        try:
            from . import skills
            baseline_text = skills.catalog(root, cfg)
        except Exception:
            baseline_text = ""
    baseline_tokens = prompt_inspect.estimate_tokens(baseline_text)
    injected_text = "\n\n".join(skill_texts)
    package_tokens = baseline_tokens + prompt_inspect.estimate_tokens(injected_text)
    delta = package_tokens - baseline_tokens
    trigger_total = sum(len(triggers) for _, triggers in trigger_rows)
    trigger_hits = 0
    for _name, triggers in trigger_rows:
        for trigger in triggers:
            # Audit one canonical sample per declared trigger. This checks the
            # same phrase/whole-word rules as automatic skill selection.
            trigger_hits += int(_trigger_score((trigger,), trigger.lower()) > 0)
    if not trigger_total:
        notes.append("package skills declare no triggers")
    if delta > 2000:
        verdict = "fail"
        notes.append("package prompt token delta exceeds 2000")
    elif delta > 600:
        verdict = "warn"
        notes.append("package prompt token delta exceeds 600")
    else:
        verdict = "pass"

    baseline_rate = package_rate = rate_delta = None
    mode = "offline" if offline else "live"
    if not offline:
        try:
            from . import evalrun
            from .llm import LLMClient
            selected = [task for task in evalrun.TASKS
                        if not task_ids or task.id in set(task_ids)]
            if not selected:
                raise ValueError("no matching eval tasks")
            client = LLMClient(cfg)
            baseline_rows = [evalrun.run_task(task, client, cfg)
                             for task in selected]
            package_prefix = ("\n\nPackage skill guidance:\n" + injected_text
                              if injected_text else "")
            package_rows = [
                evalrun.run_task(replace(task, prompt=task.prompt + package_prefix),
                                 client, cfg) for task in selected]
            if not injected_text:
                package_rows = baseline_rows
            baseline_rate = sum(bool(row.get("passed")) for row in baseline_rows) / len(baseline_rows)
            package_rate = sum(bool(row.get("passed")) for row in package_rows) / len(package_rows)
            rate_delta = package_rate - baseline_rate
            if rate_delta < -0.2:
                verdict = "fail"
                notes.append("live package pass rate regressed by more than 20 points")
            elif rate_delta < 0:
                verdict = "warn"
                notes.append("live package pass rate regressed")
        except Exception as exc:
            verdict = "warn"
            notes.append(f"live evaluation unavailable: {exc}")
    return PackageEvalReport(
        manifest.name, manifest.version, mode, baseline_tokens, package_tokens,
        delta, trigger_hits, trigger_total, baseline_rate, package_rate,
        rate_delta, verdict, tuple(notes))


def _packages_root(scope: str, root: Path | str | None) -> Path:
    if scope not in ("user", "project"):
        raise ValueError("scope must be 'user' or 'project'")
    if root is not None:
        explicit = Path(root).expanduser().resolve()
        if scope == "project":
            return security.resolve_safe_path(
                explicit, Path(".pedacito") / "packages")
        return explicit
    if scope == "user":
        from . import instance_paths
        return instance_paths.user_state_dir() / "packages"
    project_root = Path.cwd().resolve()
    return security.resolve_safe_path(
        project_root, Path(".pedacito") / "packages")


def scaffold_package_manifest(
    name: str,
    *,
    kind: str = "skill",
    description: str = "",
    version: str = "0.1.0",
    capabilities: Sequence[str] = (),
    assets: dict[str, Sequence[str]] | None = None,
    min_pedacito_version: str | None = None,
) -> str:
    """Return a valid, inert ``pedacito-package.toml`` document.

    Creator Mode (`pedacito/creator.py`) writes this alongside the artifact
    file, but it is also useful to tests and tooling that need a minimal
    package skeleton. The returned text is validated through
    `pkg_manifest.validate_manifest`, so callers never persist a manifest the
    loader would reject. ``kind="package"`` is treated as the manifest's
    ``"bundle"`` kind (a collection with no executable entry point).
    """
    manifest_kind = str(kind or "").strip().lower()
    if manifest_kind == "package":
        manifest_kind = "bundle"
    if manifest_kind not in pkg_manifest.PACKAGE_KINDS:
        raise ValueError(f"unknown package kind: {kind!r}")
    clean_caps = list(dict.fromkeys(
        str(cap).strip() for cap in (capabilities or ()) if str(cap).strip()))
    for cap in clean_caps:
        if cap not in pkg_manifest.DECLARED_CAPABILITIES:
            raise ValueError(f"unknown package capability: {cap!r}")
    clean_assets: dict[str, list[str]] = {}
    for asset_kind, paths in (assets or {}).items():
        key = str(asset_kind)
        if key not in pkg_manifest.ASSET_KINDS:
            raise ValueError(f"unknown package assets kind: {key!r}")
        clean_assets[key] = [str(path) for path in (paths or ())]
    data = {
        "schema_version": pkg_manifest.MANIFEST_SCHEMA_VERSION,
        "name": str(name),
        "version": str(version),
        "kind": manifest_kind,
        "description": str(description or ""),
        "capabilities": clean_caps,
        "assets": clean_assets,
    }
    if min_pedacito_version:
        data["min_pedacito_version"] = str(min_pedacito_version)
    errors = pkg_manifest.validate_manifest(data)
    if errors:
        raise ValueError("invalid package manifest: " + "; ".join(errors))

    def text(value) -> str:
        return json.dumps(str(value), ensure_ascii=False)

    lines = [
        "# Generated by Pedacito Creator Mode. Review before trusting.",
        f"schema_version = {pkg_manifest.MANIFEST_SCHEMA_VERSION}",
        f"name = {text(name)}",
        f"version = {text(version)}",
        f"kind = {text(manifest_kind)}",
        f"description = {text(description or '')}",
        "capabilities = [" + ", ".join(text(cap) for cap in clean_caps) + "]",
    ]
    if min_pedacito_version:
        lines.append(
            f"min_pedacito_version = {text(min_pedacito_version)}")
    if clean_assets:
        lines.append("")
        lines.append("[assets]")
        for asset_kind in sorted(clean_assets):
            lines.append(
                f"{asset_kind} = ["
                + ", ".join(text(path) for path in clean_assets[asset_kind])
                + "]")
    return "\n".join(lines) + "\n"


def _read_lock(packages_root: Path) -> dict:
    try:
        lock_path = security.resolve_safe_path(
            packages_root, LOCK_FILENAME)
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, security.SecurityError):
        return {"schema_version": 1, "packages": {}}
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return {"schema_version": 1, "packages": {}}
    packages = data.get("packages")
    if not isinstance(packages, dict):
        return {"schema_version": 1, "packages": {}}
    return data


def _write_lock(packages_root: Path, data: dict) -> None:
    packages_root.mkdir(parents=True, exist_ok=True)
    lock = security.resolve_safe_path(packages_root, LOCK_FILENAME)
    rel = lock.relative_to(packages_root).as_posix()
    allowed, reason = security.check_sensitive_write(packages_root, rel)
    if not allowed:
        raise ValueError(reason)
    fileio.write_bytes(
        lock,
        json.dumps(data, indent=2, sort_keys=True).encode("utf-8"),
    )


def _tree_sha256(root: Path) -> str:
    """Deterministic content hash of a package tree (single walk, one read).

    Each file is opened once and streamed into the digest in chunks while the
    same bytes feed the secret/UTF-8 check, so large trees are never read
    twice. Symlink/junction/reparse points and sensitive or secret-bearing
    files are rejected fail-closed. Paths are processed in sorted POSIX order
    so the hash is identical across platforms and directory enumeration order.
    """
    root = Path(root)
    rel_paths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(
            root, topdown=True, followlinks=False):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            if name == ".git":
                continue
            child = base / name
            rel = child.relative_to(root).as_posix()
            if child.is_symlink() or security.is_junction_or_reparse(child):
                raise ValueError(
                    f"package contains a link/reparse point: {rel}")
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name == ".git":
                continue
            child = base / name
            rel = child.relative_to(root).as_posix()
            if ".git" in Path(rel).parts:
                continue
            if child.is_symlink() or security.is_junction_or_reparse(child):
                raise ValueError(
                    f"package contains a link/reparse point: {rel}")
            try:
                if child.is_file():
                    rel_paths.append(rel)
            except OSError:
                continue
    rel_paths.sort()
    digest = hashlib.sha256()
    for rel in rel_paths:
        if security.is_sensitive_path(rel):
            raise ValueError(f"package contains a sensitive file: {rel}")
        path = root / rel
        try:
            lstat = path.lstat()
        except OSError as exc:
            raise ValueError(f"package file could not be inspected: {rel}: {exc}")
        if stat.S_ISLNK(lstat.st_mode) \
                or security.is_junction_or_reparse(path):
            raise ValueError(f"package contains a link/reparse point: {rel}")
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        collected = bytearray()
        try:
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    collected.extend(chunk)
        except OSError as exc:
            raise ValueError(f"package file could not be read: {rel}: {exc}")
        try:
            text = bytes(collected).decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        if text and security.scan_text_for_secrets(text, rel):
            raise ValueError(f"package contains a credential-like secret: {rel}")
        digest.update(b"\x00")
    return digest.hexdigest()


def _git_source(source: str) -> bool:
    parsed = urlparse(source)
    return parsed.scheme.lower() in _GIT_SCHEMES or source.startswith("git@")


def _safe_source(source: str) -> str:
    """A lockfile-safe source string with URL credentials/query removed."""
    if not _git_source(source):
        return Path(source).expanduser().as_posix()
    parsed = urlparse(source)
    if parsed.scheme:
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return parsed._replace(netloc=host, query="", fragment="").geturl()
    return safety.redact(source.split("?", 1)[0])


def _git_executable() -> str:
    git = shutil.which("git")
    if not git:
        raise ValueError("Git is required to install a Git package")
    path = Path(git)
    # On Windows subprocess cannot reliably execute .cmd shims with shell=False.
    if os.name == "nt" and path.suffix.lower() in (".cmd", ".bat"):
        exe = path.with_suffix(".exe")
        if exe.is_file():
            return str(exe)
        raise ValueError("Git must resolve to git.exe on Windows")
    return str(path)


def _stage_source(source: str, staging: Path) -> tuple[Path, str]:
    if _git_source(source):
        result = subprocess.run(
            [_git_executable(), "clone", "--depth", "1", "--", source,
             str(staging)],
            shell=False, check=False, capture_output=True, text=True,
            encoding="utf-8", timeout=300,
        )
        if result.returncode:
            # Do not include raw remote stderr in user-facing output.
            raise ValueError(f"git clone failed with exit code {result.returncode}")
        git_dir = staging / ".git"
        if git_dir.exists():
            try:
                head = subprocess.run(
                    [_git_executable(), "rev-parse", "HEAD"], cwd=str(staging),
                    shell=False, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=30)
                if head.returncode == 0 and (head.stdout or "").strip():
                    _STAGED_SOURCE_COMMITS[str(staging.resolve())] = \
                        (head.stdout or "").strip()
            except (OSError, subprocess.SubprocessError):
                pass
            _remove_tree(git_dir)
        return staging, _safe_source(source)

    raw_source = Path(source).expanduser()
    source_path = security.resolve_safe_path(
        raw_source.parent if raw_source.is_absolute() else Path.cwd(),
        raw_source.name if raw_source.is_absolute() else raw_source)
    if not source_path.is_dir():
        raise ValueError(f"package source is not a directory: {source_path}")
    for item in source_path.rglob("*"):
        if item.is_symlink() or security.is_junction_or_reparse(item):
            raise ValueError(
                f"local package contains a link/reparse point: "
                f"{item.relative_to(source_path).as_posix()}")
    shutil.copytree(source_path, staging, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(".git"))
    return staging, source_path.as_posix()


def install_package(
    source, *, scope="user", root=None, trust=False, dry_run=False,
    source_label=None, pin=None, expected_pin=None, pins=None,
    pin_manifest=None, version=None, sha256=None, commit=None,
    expected_version=None, expected_sha256=None, expected_commit=None,
) -> InstalledPackage:
    """Validate and install a local directory or Git URL; package code is inert.

    `source_label` replaces the recorded source (the registry installer passes
    `registry:<origin>` so the lockfile never shows its temporary staging path).

    Pinning (backward-compatible, offline/inert): `pin` / `expected_pin` may be
    a dict with any of `version`, `sha256` (64-hex tree digest) and `commit`
    (Git hex commit); `pins` may be a dict manifest (`{name: pin}` or
    `{"packages": {name: pin}}` or a single pin dict) or a JSON manifest path;
    `version`/`sha256`/`commit` are explicit expected fields. Any mismatch is
    refused with ValueError (fail-closed) before anything is installed, and a
    successful pinned install records `pinned`/`pin` (plus `commit` when
    known) on the schema-v1 lock entry. Unpinned installs are unchanged.
    """
    source_text = str(source)
    packages_root = _packages_root(scope, root)
    bundled_pack = None
    if not _git_source(source_text) and not Path(
            source_text).expanduser().exists():
        bundled_pack = starter_pack_path(source_text)
        if bundled_pack is not None:
            source_text = str(bundled_pack)
    with tempfile.TemporaryDirectory(prefix=".pdc-package-") as temp:
        staged = Path(temp) / "package"
        staged.mkdir()
        package_dir, normalized_source = _stage_source(source_text, staged)
        manifest = pkg_manifest.load_manifest(package_dir)
        if bundled_pack is not None:
            normalized_source = f"bundled:{manifest.name}"
        if source_label:
            normalized_source = str(source_label)
        if not _NAME_RE.fullmatch(manifest.name):
            raise ValueError(f"invalid package name: {manifest.name}")
        digest = _tree_sha256(package_dir)
        actual_commit = _STAGED_SOURCE_COMMITS.pop(
            str(staged.resolve()), "")
        expected = _merge_expected_pin(
            manifest.name, pin=pin, expected_pin=expected_pin,
            pins=pin_manifest if pin_manifest is not None else pins,
            version=version, sha256=sha256, commit=commit,
            expected_version=expected_version,
            expected_sha256=expected_sha256,
            expected_commit=expected_commit)
        if expected:
            mismatch: list[str] = []
            if expected.get("version") \
                    and str(manifest.version) != expected["version"]:
                mismatch.append(
                    f"version mismatch (got {manifest.version!r}, pinned "
                    f"{expected['version']!r})")
            if expected.get("sha256") \
                    and digest != expected["sha256"].lower():
                mismatch.append(
                    f"sha256 mismatch (got {digest}, pinned "
                    f"{expected['sha256']})")
            if expected.get("commit"):
                if not actual_commit:
                    mismatch.append(
                        "commit pin cannot be verified for this source "
                        f"(pinned {expected['commit']!r})")
                elif not actual_commit.lower().startswith(
                        expected["commit"].lower()) \
                        and not expected["commit"].lower().startswith(
                            actual_commit.lower()):
                    mismatch.append(
                        f"commit mismatch (got {actual_commit}, pinned "
                        f"{expected['commit']!r})")
            if mismatch:
                raise ValueError(
                    f"package pin mismatch for {manifest.name}: "
                    + "; ".join(mismatch))
        target = packages_root / manifest.name
        if target.exists():
            raise ValueError(f"package is already installed: {manifest.name}")
        if dry_run:
            return InstalledPackage(
                manifest.name, manifest.version, manifest.kind, target,
                safety.redact(normalized_source), digest, False,
                manifest.capabilities, scope)
        packages_root.mkdir(parents=True, exist_ok=True)
        target = security.resolve_safe_path(packages_root, manifest.name)
        allowed, reason = security.check_sensitive_write(
            packages_root, manifest.name, action="install")
        if not allowed:
            raise ValueError(reason)
        installed_trusted = False
        try:
            with tempfile.TemporaryDirectory(
                    prefix=".pdc-stage-", dir=packages_root) as install_tmp:
                install_stage = Path(install_tmp) / "package"
                shutil.copytree(package_dir, install_stage)
                fileio._os_replace(install_stage, target)
            if trust:
                pkg_manifest.trust_manifest(target)
                installed_trusted = pkg_manifest.is_manifest_trusted(target)
            lock = _read_lock(packages_root)
            entry = {
                "version": manifest.version,
                "kind": manifest.kind,
                "path": target.relative_to(packages_root).as_posix(),
                "source": safety.redact(normalized_source),
                "sha256": digest,
                "trusted": installed_trusted,
                "capabilities": list(manifest.capabilities),
            }
            if expected:
                entry["pinned"] = True
                entry["pin"] = dict(expected)
                if actual_commit:
                    entry["commit"] = actual_commit
            lock["packages"][manifest.name] = entry
            _write_lock(packages_root, lock)
        except Exception:
            pkg_manifest.untrust_manifest(target)
            _remove_tree(target)
            raise
        return InstalledPackage(
            manifest.name, manifest.version, manifest.kind, target,
            safety.redact(normalized_source), digest, installed_trusted,
            manifest.capabilities, scope)


def _remove_tree(path: Path) -> None:
    """Remove package data robustly, clearing read-only bits on Windows.

    Uses `onexc` on Python 3.12+ and falls back to `onerror` on older
    versions; a read-only file/directory gets a writable mode before the
    removal callback retries. Missing paths are a harmless no-op.
    """
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return

    def repair_and_retry(function, filename, _exc):
        try:
            os.chmod(filename, 0o700)
            function(filename)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=repair_and_retry)
    except TypeError:
        shutil.rmtree(path, onerror=repair_and_retry)


def _normalize_pin(pin, *, require_any: bool = False) -> dict:
    if not isinstance(pin, dict):
        raise ValueError("package pin must be an object with version/sha256/"
                         "commit fields")
    out: dict[str, str] = {}
    for key in _PIN_FIELDS:
        raw = pin.get(key)
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        if key == "sha256":
            text = text.lower()
            if not re.fullmatch(r"[0-9a-f]{64}", text):
                raise ValueError(
                    "pinned sha256 must be a 64-character hex digest")
        elif key == "commit":
            if not re.fullmatch(r"[0-9a-fA-F]{4,64}", text):
                raise ValueError("pinned commit must be a hex commit id")
        elif any(ch in text for ch in ("\x00", "\n", "\r")):
            raise ValueError("pinned version contains control characters")
        out[key] = text
    if require_any and not out:
        raise ValueError(
            "a package pin needs at least one of version, sha256 or commit")
    return out


def _load_pins_manifest(pins) -> dict | None:
    """Load a pins manifest from a dict or a UTF-8 JSON file path."""
    if pins is None:
        return None
    if isinstance(pins, (str, Path)):
        path = Path(pins).expanduser()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"invalid pins manifest {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("pins manifest root must be a JSON object")
        return data
    if isinstance(pins, dict):
        return dict(pins)
    raise ValueError("pins manifest must be a dict or JSON file path")


def _pin_for_package(package_name: str, pin_spec) -> dict:
    """Resolve one package's expected pin from a dict/manifest structure."""
    if pin_spec is None:
        return {}
    manifest = _load_pins_manifest(pin_spec)
    if not manifest:
        return {}
    packages = manifest.get("packages") if isinstance(
        manifest.get("packages"), dict) else None
    if packages is not None:
        entry = packages.get(package_name)
        return _normalize_pin(entry) if isinstance(entry, dict) else {}
    entry = manifest.get(package_name)
    if isinstance(entry, dict):
        return _normalize_pin(entry)
    if any(key in manifest for key in _PIN_FIELDS):
        return _normalize_pin(manifest)
    # Unknown mapping shape: fail closed if this package is named with a
    # non-object pin, otherwise there is no pin for it.
    if package_name in manifest:
        raise ValueError(f"invalid pin for package {package_name!r}")
    return {}


def _merge_expected_pin(package_name: str, *, pin=None, expected_pin=None,
                        pins=None, version=None, sha256=None,
                        commit=None, expected_version=None,
                        expected_sha256=None, expected_commit=None) -> dict:
    merged: dict[str, str] = {}
    for spec in (pin, expected_pin):
        if spec is None:
            continue
        if isinstance(spec, str) and not spec.strip().endswith(".json"):
            # A bare string passed as pin/expected_pin is a version pin.
            merged.update(_normalize_pin({"version": spec}))
            continue
        resolved = _pin_for_package(package_name, spec)
        if isinstance(spec, dict) and any(k in spec for k in _PIN_FIELDS):
            resolved = _normalize_pin(spec)
        merged.update(resolved)
    if pins is not None:
        resolved = _pin_for_package(package_name, pins)
        if isinstance(pins, dict) and any(k in pins for k in _PIN_FIELDS):
            resolved = _normalize_pin(pins)
        merged.update(resolved)
    explicit = {}
    for key, value in (("version", version), ("sha256", sha256),
                       ("commit", commit),
                       ("version", expected_version),
                       ("sha256", expected_sha256),
                       ("commit", expected_commit)):
        if value is not None and str(value).strip():
            explicit[key] = value
    if explicit:
        merged.update(_normalize_pin(explicit))
    return _normalize_pin(merged)


def pin_package(name, *, scope="user", root=None, version=None,
                sha256=None, commit=None) -> dict:
    """Pin an installed package in the lockfile (backward-compatible).

    Stores `pinned=True` and a `pin` object (`version`, `sha256`, `commit`)
    on the existing schema-v1 lock entry. Any omitted pin field first falls
    back to the lock entry's recorded value (and current tree digest/version
    when none is supplied); supplied fields are validated. Later
    :func:`verify_pinned_packages` refuses drift fail-closed.
    """
    packages_root = _packages_root(scope, root)
    key = str(name or "").strip()
    if not _NAME_RE.fullmatch(key):
        raise ValueError("invalid package name")
    lock = _read_lock(packages_root)
    entry = lock["packages"].get(key)
    if not isinstance(entry, dict):
        raise ValueError(f"package is not installed: {key}")
    target = security.resolve_safe_path(
        packages_root, str(entry.get("path") or key))
    if not target.is_dir():
        raise ValueError(f"installed package directory is missing: {key}")
    manifest = pkg_manifest.load_manifest(target)
    current_digest = _tree_sha256(target)
    resolved_version = version if version is not None else manifest.version
    resolved_sha = sha256 if sha256 is not None else current_digest
    resolved_commit = commit if commit is not None else entry.get("commit")
    pin = _normalize_pin({
        "version": resolved_version,
        "sha256": resolved_sha,
        **({"commit": resolved_commit} if resolved_commit else {}),
    }, require_any=True)
    entry["pinned"] = True
    entry["pin"] = pin
    lock["packages"][key] = entry
    _write_lock(packages_root, lock)
    return {
        "ok": True,
        "name": key,
        "pinned": True,
        "pin": dict(pin),
        "version": pin.get("version", ""),
        "sha256": pin.get("sha256", ""),
        "commit": pin.get("commit", ""),
    }


def verify_pinned_packages(root=None, *, scope: str | None = "user") -> dict:
    """Verify every pinned package in the requested store(s).

    For each lock entry carrying a pin, the installed tree digest, manifest
    version and recorded commit are compared against the pin. Returns
    ``{ok, checked, pins, errors, mismatches}``; any drift is fail-closed
    (never silently ignores a mismatched pin). Unpinned packages are skipped
    so older lockfiles stay 100% compatible.
    """
    records: list[dict] = []
    errors: list[str] = []
    checked = 0
    for store_scope, packages_root in _package_stores(scope, root):
        lock = _read_lock(packages_root)
        for name, entry in sorted(lock["packages"].items()):
            if not isinstance(name, str) or not isinstance(entry, dict):
                continue
            raw_pin = entry.get("pin")
            pinned = bool(entry.get("pinned")) or isinstance(raw_pin, dict)
            if not pinned:
                continue
            checked += 1
            row_errors: list[str] = []
            try:
                pin = _normalize_pin(raw_pin if isinstance(raw_pin, dict)
                                     else {}, require_any=True)
            except ValueError as exc:
                pin = {}
                row_errors.append(f"{name}: invalid pin: {exc}")
            target = None
            try:
                target = security.resolve_safe_path(
                    packages_root, str(entry.get("path") or name))
            except (security.SecurityError, ValueError, OSError) as exc:
                row_errors.append(f"{name}: unsafe package path: {exc}")
            manifest_version = ""
            digest = ""
            if target is not None:
                if not target.is_dir():
                    row_errors.append(
                        f"{name}: mismatch — installed package is missing")
                else:
                    try:
                        manifest = pkg_manifest.load_manifest(target)
                        manifest_version = str(manifest.version or "")
                    except (ValueError, OSError, security.SecurityError) as exc:
                        row_errors.append(
                            f"{name}: manifest unreadable ({exc})")
                    try:
                        digest = _tree_sha256(target)
                    except (ValueError, OSError) as exc:
                        row_errors.append(f"{name}: tree invalid ({exc})")
            if pin.get("version") and manifest_version \
                    and manifest_version != pin["version"]:
                row_errors.append(
                    f"{name}: version mismatch — installed "
                    f"{manifest_version!r}, pinned {pin['version']!r}")
            if pin.get("sha256") and digest \
                    and digest != pin["sha256"].lower():
                row_errors.append(
                    f"{name}: sha256 mismatch — installed {digest}, pinned "
                    f"{pin['sha256']}")
            if pin.get("commit"):
                actual_commit = str(entry.get("commit") or "").strip()
                if not actual_commit:
                    row_errors.append(
                        f"{name}: commit mismatch — no installed commit "
                        f"recorded to verify pinned {pin['commit']}")
                elif not actual_commit.lower().startswith(
                        pin["commit"].lower()) \
                        and not pin["commit"].lower().startswith(
                            actual_commit.lower()):
                    row_errors.append(
                        f"{name}: commit mismatch — installed {actual_commit}, "
                        f"pinned {pin['commit']}")
            ok_row = not row_errors
            records.append({
                "name": name,
                "scope": store_scope,
                "ok": ok_row,
                "version": manifest_version,
                "sha256": digest,
                "pin": dict(pin),
                "errors": list(row_errors),
            })
            errors.extend(row_errors)
    return {
        "ok": not errors,
        "checked": checked,
        "pins": records,
        "errors": errors,
        "mismatches": list(errors),
    }


def _package_stores(scope: str | None, root) -> list[tuple[str, Path]]:
    """The (scope, package-container) pairs a caller asked for.

    `scope=None` is the CLI's "both stores" request: the user store plus the
    current project's contained `.pedacito/packages/` store. When `root` is
    given with `scope=None` it is the project root (the documented meaning of
    `--root` for `pkg list`/`pkg reload`). An explicit scope keeps the older
    container semantics: `root` is the store itself for user scope, and the
    project root for project scope.
    """
    if scope is None:
        project_root = Path(root).expanduser() if root is not None else Path.cwd()
        return [("user", _packages_root("user", None)),
                ("project", _packages_root("project", project_root))]
    if scope not in ("user", "project"):
        raise ValueError("scope must be 'user', 'project' or None")
    if root is not None:
        packages_root = (Path(root).expanduser().resolve() if scope == "user"
                         else _packages_root("project", root))
    else:
        packages_root = _packages_root(scope, None)
    return [(scope, packages_root)]


def _list_packages_at(packages_root: Path,
                      scope: str = "") -> list[InstalledPackage]:
    lock = _read_lock(packages_root)
    out: list[InstalledPackage] = []
    for name, entry in sorted(lock["packages"].items()):
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name) \
                or not isinstance(entry, dict):
            continue
        try:
            target = security.resolve_safe_path(
                packages_root, str(entry.get("path") or name))
            manifest = pkg_manifest.load_manifest(target)
        except (ValueError, OSError, security.SecurityError):
            continue
        try:
            digest = _tree_sha256(target)
        except ValueError:
            digest = ""
        out.append(InstalledPackage(
            manifest.name, manifest.version, manifest.kind, target,
            safety.redact(str(entry.get("source") or "")), digest,
            pkg_manifest.is_manifest_trusted(target), manifest.capabilities,
            scope))
    return out


def list_packages(*, root=None, scope: str | None = "user"
                  ) -> list[InstalledPackage]:
    """Installed packages from the requested store(s).

    `scope="user"` (the default) and `scope="project"` keep their historic
    container semantics. `scope=None` lists both stores and tags every item
    with its `scope`, so `pdc pkg list` no longer hides project packages.
    """
    out: list[InstalledPackage] = []
    for store_scope, packages_root in _package_stores(scope, root):
        out.extend(_list_packages_at(packages_root, store_scope))
    return out


def uninstall_package(name, *, scope="user", root=None) -> bool:
    packages_root = _packages_root(scope, root)
    key = str(name)
    if not _NAME_RE.fullmatch(key):
        raise ValueError("invalid package name")
    lock = _read_lock(packages_root)
    entry = lock["packages"].get(key)
    if not isinstance(entry, dict):
        return False
    target = security.resolve_safe_path(
        packages_root, str(entry.get("path") or key))
    if target == packages_root:
        raise ValueError("refusing to uninstall the package root")
    allowed, reason = security.check_sensitive_write(
        packages_root, target.relative_to(packages_root).as_posix(),
        action="uninstall")
    if not allowed:
        raise ValueError(reason)
    if target.exists():
        pkg_manifest.untrust_manifest(target)
        _remove_tree(target)
    lock["packages"].pop(key, None)
    _write_lock(packages_root, lock)
    return True


def _audit_package_stores(root) -> list[Path]:
    """Package containers to search for an installed package, best first.

    `root` is the CLI's resolved package container for `pkg audit --scope
    project`, but the public API also accepts a project root (the documented
    meaning of `--root` elsewhere). Both spellings are searched, so an audit
    by name always resolves the installed, pinned copy before any bundled
    starter pack.
    """
    stores: list[Path] = []
    if root is not None:
        explicit = Path(root).expanduser().resolve()
        stores.append(explicit)
        if explicit.name != "packages":
            try:
                stores.append(security.resolve_safe_path(
                    explicit, Path(".pedacito") / "packages"))
            except (ValueError, security.SecurityError):
                pass
        else:
            # `<project>/.pedacito/packages` -> also accept the project root.
            project_root = explicit.parent.parent
            try:
                stores.append(security.resolve_safe_path(
                    project_root, Path(".pedacito") / "packages"))
            except (ValueError, security.SecurityError):
                pass
    else:
        stores.append(_packages_root("user", None))
        try:
            stores.append(_packages_root("project", Path.cwd()))
        except (ValueError, security.SecurityError):
            pass
    out: list[Path] = []
    seen: set[str] = set()
    for store in stores:
        key = fileio.path_key(str(store))
        if key and key not in seen:
            seen.add(key)
            out.append(store)
    return out


def audit_package(path_or_name, *, root=None) -> AuditReport:
    candidate = Path(str(path_or_name)).expanduser()
    stores = _audit_package_stores(root)
    path: Path | None = None
    packages_root = stores[0]
    if candidate.exists():
        # (a) An explicit filesystem path or manifest file always wins.
        path = security.resolve_safe_path(candidate.parent, candidate.name)
        package_root = (path.parent if path.name == pkg_manifest.MANIFEST_FILENAME
                        else path)
        if (package_root.parent / LOCK_FILENAME).is_file():
            packages_root = package_root.parent
    else:
        # (b) An installed package in a package store beats the bundled copy.
        for store in stores:
            try:
                target = security.resolve_safe_path(store, str(path_or_name))
            except (ValueError, security.SecurityError):
                continue
            if not target.exists() or target == store:
                continue
            try:
                pkg_manifest.load_manifest(target)
            except (ValueError, OSError):
                continue
            path = target
            packages_root = store
            break
    if path is None:
        # (c) Finally the bundled starter pack, resolved by name.
        bundled = starter_pack_path(path_or_name)
        if bundled is not None:
            path = bundled
        else:
            path = security.resolve_safe_path(packages_root, str(path_or_name))
    manifest = pkg_manifest.load_manifest(path)
    warnings: list[str] = []
    risky = set(manifest.capabilities) & {
        "write_workspace", "run_commands", "network", "mcp_server",
        "hooks", "codemods",
    }
    executable_kind = manifest.kind in ("extension", "hook", "codemod")
    if risky:
        warnings.append("declares elevated capabilities: " + ", ".join(sorted(risky)))
    if executable_kind:
        warnings.append(
            f"package kind {manifest.kind!r} is execution-oriented; code is not auto-run")
    for rel in manifest.entry_points.values():
        resolved = security.resolve_safe_path(path, rel)
        if security.is_sensitive_path(rel):
            warnings.append(f"sensitive entry point: {rel}")
        if resolved.is_file():
            try:
                text = resolved.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if safety.redact(text) != text:
                warnings.append(f"secret-like text detected in {rel}")
    # Bundled starter-pack `agents/` personas and `workflows/` DAGs are inert
    # prompt/data assets, never executable entry points. Scan them for secrets
    # like any other bundled content, but never treat a read-only persona as an
    # execution surface (its `read_only`/`permission_mode` come from the persona
    # frontmatter, and the harness D14 gate governs any write it requests).
    package_root = (path.parent if path.name == pkg_manifest.MANIFEST_FILENAME
                    else path).resolve()
    for subdir in (AGENTS_DIRNAME, WORKFLOWS_DIRNAME):
        if _has_link_component(package_root, subdir):
            continue
        try:
            asset_dir = security.resolve_safe_path(package_root, subdir)
        except (OSError, ValueError, security.SecurityError):
            continue
        if not asset_dir.is_dir():
            continue
        for child in sorted(p for p in asset_dir.rglob("*") if p.is_file()):
            try:
                raw_rel = child.relative_to(package_root).as_posix()
            except ValueError:
                continue
            if _has_link_component(package_root, raw_rel):
                continue
            try:
                resolved = security.resolve_safe_path(package_root, raw_rel)
                rel = resolved.relative_to(package_root).as_posix()
            except (OSError, ValueError, security.SecurityError):
                continue
            if security.is_sensitive_path(rel):
                warnings.append(f"sensitive file in bundled package: {rel}")
                continue
            try:
                text = resolved.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if safety.redact(text) != text:
                warnings.append(f"secret-like text detected in {rel}")
    trusted = pkg_manifest.is_manifest_trusted(path)
    if not trusted:
        warnings.append("manifest and assets are not trusted")
        warnings.append(
            f"Run 'pdc trust --package {manifest.name}' to trust it.")
    try:
        package_root = (path.parent if path.name == pkg_manifest.MANIFEST_FILENAME
                        else path)
        lock_entry = _read_lock(packages_root)["packages"].get(manifest.name)
        if isinstance(lock_entry, dict) and lock_entry.get("sha256"):
            lock_target = security.resolve_safe_path(
                packages_root, str(lock_entry.get("path") or manifest.name))
            if lock_target == package_root:
                current = _tree_sha256(package_root)
                if current != str(lock_entry["sha256"]):
                    warnings.append(
                        "installed package tree checksum does not match the lockfile")
    except (OSError, ValueError, security.SecurityError):
        warnings.append("installed package tree could not be verified")
    risk = "high" if risky or executable_kind else (
        "medium" if warnings else "low")
    return AuditReport(
        manifest.name, manifest.version, manifest.capabilities,
        risk, tuple(warnings), trusted)


def reload_packages(*, root=None, scope: str | None = "user"
                    ) -> list[InstalledPackage]:
    """Refresh the inert package inventory; never imports or executes code."""
    return list_packages(root=root, scope=scope)


def package_asset_paths(kind: str, *, root=None, cfg=None) -> list[Path]:
    """Return trusted prompt/data assets; executable asset classes stay gated."""
    if kind not in pkg_manifest.ASSET_KINDS:
        raise ValueError(f"unknown package asset kind: {kind}")
    if cfg is not None and not getattr(cfg, "packages_enabled", True):
        return []
    if kind == "hooks" and not bool(
            getattr(cfg, "allow_package_hooks", False)):
        return []
    if kind == "codemods" and not bool(
            getattr(cfg, "allow_package_codemods", False)):
        return []
    result: list[Path] = []
    for installed in list_packages(root=root):
        try:
            manifest = pkg_manifest.load_manifest(installed.path)
        except ValueError:
            continue
        if kind == "hooks" and not (
            pkg_manifest.is_manifest_trusted(installed.path)
            and bool(getattr(cfg, "allow_package_hooks", False))
        ):
            continue
        if kind == "codemods" and not (
            pkg_manifest.is_manifest_trusted(installed.path)
            and bool(getattr(cfg, "allow_package_codemods", False))
        ):
            continue
        for rel in (manifest.assets or {}).get(kind, ()):
            try:
                path = security.resolve_safe_path(installed.path, rel)
            except security.SecurityError:
                continue
            candidates = ([path] if path.is_file() else
                          list(path.rglob("*")) if path.is_dir() else [])
            unsafe = False
            for candidate in candidates:
                try:
                    candidate_rel = candidate.relative_to(
                        installed.path).as_posix()
                    resolved = security.resolve_safe_path(
                        installed.path, candidate_rel)
                    if security.is_sensitive_path(candidate_rel):
                        unsafe = True
                        break
                    if resolved.is_file():
                        try:
                            text = resolved.read_text(encoding="utf-8")
                        except (OSError, UnicodeDecodeError):
                            continue
                        if security.scan_text_for_secrets(text, candidate_rel):
                            unsafe = True
                            break
                except (security.SecurityError, ValueError, OSError):
                    unsafe = True
                    break
            if unsafe:
                continue
            result.append(path)
    return result


def expand_command(template, arguments, root) -> str:
    """Expand positional command args and safely read `@file` references."""
    text = str(template)
    args = ([str(v) for v in arguments] if not isinstance(arguments, str)
            else [str(v) for v in shlex.split(arguments)])
    root_path = Path(root).expanduser().resolve()
    expanded_args: list[str] = []
    for arg in args:
        if arg.startswith("@"):
            rel = arg[1:]
            target = security.resolve_safe_path(root_path, rel)
            if not target.is_file():
                raise ValueError(f"command argument file is not a file: {rel}")
            rel_path = target.relative_to(root_path).as_posix()
            if security.is_sensitive_path(rel_path):
                raise ValueError(f"refusing sensitive command argument file: {rel_path}")
            allowed, reason = security.check_sensitive_write(
                root_path, rel_path, action="read")
            # check_sensitive_write allows ordinary reads; explicit sensitive
            # checks above ensure a future policy cannot weaken this boundary.
            if not allowed:
                raise ValueError(reason)
            content = target.read_text(encoding="utf-8")
            if len(content) > 200_000:
                raise ValueError(f"command argument file is too large: {rel_path}")
            expanded_args.append(content)
        else:
            expanded_args.append(arg)
    joined = " ".join(expanded_args)
    def replace(match):
        token = match.group(1)
        if token == "ARGUMENTS":
            return joined
        index = int(token)
        return expanded_args[index - 1] if len(expanded_args) >= index else ""
    return safety.redact(re.sub(r"\$(ARGUMENTS|[1-9])\b", replace, text))


__all__ = [
    "AuditReport", "InstalledPackage", "StarterPack", "audit_package",
    "expand_command", "install_package", "list_packages", "list_starter_packs",
    "package_asset_paths", "pin_package", "PINS_FILENAME",
    "reload_packages", "scaffold_package_manifest",
    "starter_pack_agents_dir", "starter_pack_path",
    "starter_pack_workflows_dir", "uninstall_package",
    "verify_pinned_packages",
]
