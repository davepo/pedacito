#!/usr/bin/env python3
"""WP-9622: shared local pre-push and release-rehearsal check engine.

One stdlib-only engine serves both the Git ``pre-push`` boundary and the
release-merge rehearsal:

* ``check`` inspects every outgoing ref from Git's pre-push stdin (or
  explicit ``--ref`` arguments), resolves the advertised remote base and the
  actual source SHA (never HEAD implicitly), classifies the diff (direct
  push vs PR merge-base, deletions, renames, new branches, tags, divergent
  and missing histories) and runs the selected checks. Candidate tests and
  build scripts run only inside a disposable snapshot under an enforced
  isolation boundary; the user's checkout is never modified.
* ``selftest`` proves the isolation boundary empirically: out-of-sandbox
  canaries under real ``$HOME`` and ``/var/tmp`` must be unreadable,
  unwritable and intact, ``umount2('/tmp', 0)`` and ``mount(MS_REMOUNT)``
  must fail with ``EPERM`` (capabilities dropped), egress to TEST-NET-1 must
  be denied (``ENETUNREACH``), loopback must work inside the sandbox
  (fake-server tests on 127.0.0.1), a fresh network namespace must exist, an
  in-sandbox control must run, and owner credentials must be scrubbed. A
  mechanism counts as available only when its self-test passes (``bwrap
  --unshare-all`` on Linux; leaky ``unshare --map-root-user`` is rejected).
  Execution is blocked when the required isolation is unavailable.
* ``inventory`` compares the workflow files against the independently
  reviewed expected inventory (deleted jobs, renamed/removed steps, newly
  ignored steps) — workflow drift detection.
* ``rehearse`` builds (and optionally runs) the release-merge rehearsal
  plan on an intended merge commit: full-tree Ruff, workflow and shard
  validation, quality gates, clean distribution build, twine check and an
  isolated wheel smoke. Missing required local prerequisites block the
  rehearsal; genuinely remote-only checks (GitHub matrix, pip-audit) are
  listed as pending, never converted into passes.
* ``hook-template`` prints a chained ``pre-push`` hook that preserves any
  existing hook and forwards the original ref input byte-intact. This
  module never installs hooks itself.

Trust boundary: the engine is invoked by the owner (explicit per-repository
opt-in). It treats candidate content as data first, runs candidate code only
in a disposable snapshot with no owner credentials, no real home, no
external egress and no implicit dependency installs, bounds time and writes,
revalidates the outgoing SHA and base immediately before reporting, and
emits sanitized structured JSON plus a short summary. No model calls, no
GitHub polling, no automatic pushes.

Results are cached only for successful deterministic checks bound to base,
candidate SHA/tree, planned commands, workflow and selector versions,
interpreter, OS, tools and fixtures. Failures, stale audits and timing or
race results are never reused.

Exit codes: 0 = push allowed / check passed, 1 = blocked / failed,
2 = usage or engine error.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

try:  # the shared preflight engine lives next to this module
    import ci_preflight
except ImportError:  # pragma: no cover - scripts dir is normally on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ci_preflight

ENGINE_SCHEMA = "wp-9622/engine-1"
INVENTORY_SCHEMA = "wp-9622/inventory-1"
ZERO_SHAS = frozenset({"0" * 40, "0" * 64})
DEFAULT_TIMEOUT_S = 300
DEFAULT_BUDGET_S = 900
DEFAULT_FSIZE_BYTES = 1 << 30  # 1 GiB write cap for sandboxed commands
SANITIZED_LIMIT = 4000

# Host directories hidden (tmpfs) inside the sandbox; work dirs under these
# prefixes are redirected to /var/tmp by resolve_workdir().
HIDDEN_DIRS = ("/run", "/dev/shm", "/media", "/srv", "/root", "/tmp")
# bwrap tmpfs masks: /tmp stays a private writable ephemeral tmpfs while
# owner/host directories below are remounted read-only after selective binds
# so out-of-sandbox paths are neither readable nor writable.
BWRAP_TMPFS_WRITABLE = ("/tmp",)
BWRAP_TMPFS_RO = ("/run", "/var/tmp", "/home", "/mnt", "/media", "/srv", "/root")
_SYSTEM_DIRS = frozenset({
    "/", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/var",
    "/dev", "/proc", "/sys", "/opt",
})
# TEST-NET-1 (RFC 5737): never routable; used for the denied-egress probe.
TEST_NET_IP = "192.0.2.1"
TEST_NET_PORT = 9
# errnos that prove egress was denied by the boundary (not merely refused).
DENIED_ERRNOS = frozenset({101, 13, 1, 113, 100, 123})  # ENETUNREACH..ENETDOWN

# Environment variables that must never reach sandboxed candidate code.
_CREDENTIAL_ENV_RE = re.compile(
    r"(TOKEN|SECRET|PASSWD|PASSWORD|CREDENTIAL|APIKEY|API_KEY|PRIVATE|_KEY"
    r"|KEYS?$|AUTH|PROXY)", re.IGNORECASE)
_DROP_ENV_EXACT = frozenset({
    "SSH_AUTH_SOCK", "GIT_ASKPASS", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT",
    "GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "NPM_TOKEN",
    "PYPI_TOKEN", "TWINE_USERNAME", "TWINE_PASSWORD",
})

# Redaction patterns applied to captured output before it is reported.
_REDACT_RES = tuple(re.compile(pattern) for pattern in (
    r"ghp_[A-Za-z0-9]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"sk-[A-Za-z0-9_-]{16,}",
    r"AKIA[0-9A-Z]{16}",
    r"xox[baprs]-[A-Za-z0-9-]{10,}",
    r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}",
))

_OS_REPLACE_DELAYS = (0.0, 0.02, 0.05, 0.1, 0.2)


def _os_replace(src, dst) -> None:
    """Atomic replace with a bounded retry on transient Windows errors.

    Stdlib-only helper (mirrors ``pedacito.fileio._os_replace``): retries
    ``os.replace`` on ``PermissionError`` / transient WinError 5/32 (file in
    use by another process during an atomic swap) before propagating.
    """
    for attempt, delay in enumerate(_OS_REPLACE_DELAYS):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            transient = (
                isinstance(exc, PermissionError)
                or winerror in (5, 32)
                or getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM)
            )
            if not transient or attempt == len(_OS_REPLACE_DELAYS) - 1:
                raise
            if delay:
                time.sleep(delay)


# Independently reviewed expected inventory of the CI workflow as of
# 5eb40df (base v0.9.6-dev). Override with --inventory <file.json>. The
# inventory is data for drift detection; it is never executed.
EXPECTED_WORKFLOW_INVENTORY: dict[str, Any] = {
    "schema": INVENTORY_SCHEMA,
    "workflow": ".github/workflows/ci.yml",
    "jobs": {
        "preflight": {
            "steps": [
                "Install (with dev extras)",
                "Validate workflows, shards and wheel manifest",
                "Shared fast preflight (changed areas)",
            ],
        },
        "test": {
            "steps": [
                "Install (with dev extras)",
                "Lint (ruff)",
                "Scale and subprocess checks (isolated from parallel workers)",
                "Unit + fake-server end-to-end tests",
                "Prompt-injection redteam (deterministic)",
            ],
            "python_versions": ["3.11", "3.12", "3.13", "3.14"],
        },
        "test-fast": {
            "steps": [
                "Install (with dev extras)",
                "Lint (ruff)",
                "Scale and subprocess checks (isolated from parallel workers)",
                "Unit + fake-server end-to-end tests",
                "Prompt-injection redteam (deterministic)",
            ],
            "python_versions": ["3.12"],
        },
        "browser-layout": {
            "steps": [
                "Install (with browser extras)",
                "Resolve Playwright version",
                "Cache Playwright browsers",
                "Install browser dependencies and Chromium",
                "Validate Playwright and Chromium versions",
                "Browser layout checks",
            ],
        },
        "security-audit": {
            "steps": [
                "Install (with dev extras)",
                "Audit dependencies for known vulnerabilities (pip-audit)",
            ],
        },
        "quality-gates": {
            "steps": [
                "Install (with dev extras)",
                "Run quality gates (dead-code, perf, prompt-bloat)",
            ],
        },
        "wheel-smoke": {
            "steps": [
                "Build and validate the distributions",
                "Validate wheel assets",
                "Install the wheel into an isolated target",
                "Smoke-test `pdc how` and the installed docs corpus",
            ],
        },
    },
    "additional_workflows": {
        ".github/workflows/release.yml": {
            "enforce_release_invariants": True,
            "jobs": {
                "build": {
                    "steps": [
                        "Checkout tagged commit",
                        "Set up Python",
                        "Validate tag and version contract",
                        "Install build tooling",
                        "Build sdist and wheel once",
                        "Validate wheel assets",
                        "Generate CycloneDX SBOM from isolated wheel venv",
                        "Publish build provenance (SLSA attestation)",
                        "Sign artifacts with Sigstore",
                        "Record release artifact integrity manifest",
                        "Verify manifest bytes and independent sdist",
                        "Upload verified release bundle",
                    ],
                },
                "publish": {
                    "steps": [
                        "Checkout trusted validator from main",
                        "Set up Python",
                        "Validate dispatch inputs and approval gate",
                        "Resolve tag commit and verify expected commit",
                        "Verify required ci.yml succeeded on exact commit",
                        "Verify explicit build run provenance",
                        "Download verified prebuilt bundle (no rebuild)",
                        "Verify manifest binding to tag commit and version",
                        "Verify owner-approved expected digests",
                        "Re-verify exact bytes against approved manifest",
                        "Stage clean PyPI distributions (promotion only, no edits)",
                        "Refuse to overwrite an existing GitHub Release",
                        "Publish to PyPI (approved distributions only, no skip-existing)",
                        "Create GitHub Release (same verified bytes, manifest-listed only)",
                    ],
                },
            },
        },
    },
}


# ---------------------------------------------------------------------------
# Git plumbing helpers (read-only against the user's checkout)
# ---------------------------------------------------------------------------

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def _validate_rev(rev: str) -> str:
    """Reject option injection: revisions must be SHAs or clean ref names."""
    if not rev or rev.startswith("-") or any(ch in rev for ch in "\n\x00 "):
        raise ValueError(f"invalid revision argument: {rev!r}")
    return rev


def git(root: str | Path, *args: str,
        timeout: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def commit_exists(root: str | Path, sha: str) -> bool:
    if not sha or sha in ZERO_SHAS:
        return False
    if not _SHA_RE.match(sha):
        return False
    proc = git(root, "cat-file", "-e", f"{sha}^{{commit}}")
    return proc.returncode == 0


def rev_parse(root: str | Path, rev: str) -> str | None:
    """Resolve a revision to its exact object SHA (no commit dereference).

    Used for revalidation so annotated tag object SHAs match what Git's
    pre-push input advertises.
    """
    _validate_rev(rev)
    proc = git(root, "rev-parse", "--verify", "--quiet", rev, "--")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def rev_parse_commit(root: str | Path, rev: str) -> str | None:
    """Resolve a revision to the commit it ultimately points at."""
    _validate_rev(rev)
    proc = git(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}",
               "--")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def is_ancestor(root: str | Path, ancestor: str, descendant: str) -> bool:
    _validate_rev(ancestor)
    _validate_rev(descendant)
    proc = git(root, "merge-base", "--is-ancestor", ancestor, descendant, "--")
    return proc.returncode == 0


def merge_base(root: str | Path, a: str, b: str) -> str | None:
    _validate_rev(a)
    _validate_rev(b)
    proc = git(root, "merge-base", a, b, "--")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


@dataclass(frozen=True)
class DiffEntry:
    status: str  # A, M, D, R, C, T or combined like "R100"
    old: str
    new: str

    @property
    def paths(self) -> list[str]:
        if self.status.startswith(("R", "C")):
            return [self.old, self.new]
        return [self.new]


def diff_name_status(root: str | Path, base: str, head: str) -> list[DiffEntry]:
    _validate_rev(base)
    _validate_rev(head)
    proc = git(root, "diff", "--name-status", "-M", base, head, "--")
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()
                           or f"git diff {base} {head} failed")
    entries: list[DiffEntry] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith(("R", "C")) and len(parts) >= 3:
            entries.append(DiffEntry(status, ci_preflight.normalize_path(parts[1]),
                                     ci_preflight.normalize_path(parts[2])))
        elif len(parts) >= 2:
            entries.append(DiffEntry(status, "",
                                     ci_preflight.normalize_path(parts[1])))
    return entries


# ---------------------------------------------------------------------------
# Pre-push stdin parsing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RefUpdate:
    local_ref: str
    local_sha: str
    remote_ref: str
    remote_sha: str
    remote_name: str | None = None
    remote_url: str | None = None

    @property
    def is_deletion(self) -> bool:
        return self.local_sha in ZERO_SHAS

    @property
    def is_new(self) -> bool:
        return self.remote_sha in ZERO_SHAS

    @property
    def is_tag(self) -> bool:
        return self.local_ref.startswith("refs/tags/")

    def as_stdin_line(self) -> str:
        return (f"{self.local_ref} {self.local_sha} "
                f"{self.remote_ref} {self.remote_sha}")


def parse_pre_push_stdin(text: str) -> list[RefUpdate]:
    """Parse Git pre-push stdin: '<local_ref> <local_sha> <remote_ref> <remote_sha>'."""
    refs: list[RefUpdate] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 4:
            raise ValueError(
                f"pre-push stdin line {lineno}: expected 4 fields, got {len(parts)}")
        refs.append(RefUpdate(*parts))
    return refs


# ---------------------------------------------------------------------------
# Base resolution: direct push diff vs PR merge-base diff
# ---------------------------------------------------------------------------

@dataclass
class BaseResolution:
    kind: str  # remote-advertised | merge-base | integration | none
    sha: str | None = None
    scope: str = "none"  # direct | merge-base | none
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    divergent: bool = False  # non-fast-forward: blocked, but diff is known

    @property
    def blocking(self) -> bool:
        return bool(self.errors)


def _integration_base_candidates(remote_name: str | None) -> list[str]:
    candidates: list[str] = []
    if remote_name:
        candidates.append(f"refs/remotes/{remote_name}/HEAD")
        candidates.append(f"refs/remotes/{remote_name}/main")
        candidates.append(f"refs/remotes/{remote_name}/master")
    candidates.extend(["refs/heads/main", "refs/heads/master"])
    return candidates


def resolve_base(repo: str | Path, ref: RefUpdate,
                 *, integration_base: str | None = None) -> BaseResolution:
    """Resolve the diff base for one outgoing ref without touching the network.

    Uses the advertised remote SHA when present and resolvable locally, the
    merge-base for divergent bases, and an explicitly provided or locally
    discoverable integration base for new branches/tags. Blocks with recovery
    guidance when the base is missing, stale or ambiguous.
    """
    res = BaseResolution(kind="none")
    if ref.is_deletion:
        res.notes.append("ref deletion: no candidate tree to check")
        return res
    if not commit_exists(repo, ref.local_sha):
        res.errors.append(
            f"source commit {ref.local_sha[:12]} for {ref.local_ref} is not "
            "present locally (missing or shallow history); recover with "
            f"'git fetch {ref.remote_name or 'origin'}' or a full clone")
        return res

    if ref.is_new:
        base_sha = None
        if integration_base:
            base_sha = rev_parse_commit(repo, integration_base)
            if base_sha is None:
                res.errors.append(
                    f"integration base {integration_base} does not resolve; "
                    "pass a valid --integration-base SHA")
                return res
        else:
            for candidate in _integration_base_candidates(ref.remote_name):
                base_sha = rev_parse_commit(repo, candidate)
                if base_sha is not None:
                    res.notes.append(f"integration base {candidate}@{base_sha[:12]}")
                    break
        if base_sha is None:
            res.errors.append(
                f"new {ref.local_ref}: no verified integration base found "
                "(no remote-tracking HEAD/main/master and no local main/master); "
                f"run 'git fetch {ref.remote_name or 'origin'}' or pass "
                "--integration-base <sha>")
            return res
        res.kind = "integration"
        if is_ancestor(repo, base_sha, ref.local_sha):
            res.sha = base_sha
            res.scope = "direct"
        else:
            mb = merge_base(repo, base_sha, ref.local_sha)
            if mb is None:
                res.errors.append(
                    f"new {ref.local_ref} shares no history with the integration "
                    "base; refusing to guess the diff scope")
                return res
            res.sha = mb
            res.scope = "merge-base"
        return res

    # Existing remote base: verify the advertised SHA locally.
    if not commit_exists(repo, ref.remote_sha):
        res.errors.append(
            f"advertised remote base {ref.remote_sha[:12]} for {ref.remote_ref} "
            "is not present locally (stale base or missing history); recover "
            f"with 'git fetch {ref.remote_name or 'origin'}'")
        return res
    res.sha = ref.remote_sha
    res.kind = "remote-advertised"
    if is_ancestor(repo, ref.remote_sha, ref.local_sha):
        res.scope = "direct"
        return res
    mb = merge_base(repo, ref.remote_sha, ref.local_sha)
    if mb is None:
        res.errors.append(
            f"{ref.local_ref} and remote base {ref.remote_sha[:12]} have "
            "unrelated histories; refusing to guess the diff scope")
        return res
    res.scope = "merge-base"
    res.divergent = True
    res.notes.append(
        "divergent base: the remote ref has commits this push does not carry; "
        "the push would be rejected as non-fast-forward. Merge or rebase "
        "first (the merge-base diff is checked for review)")
    return res


# ---------------------------------------------------------------------------
# Change classification and check selection
# ---------------------------------------------------------------------------

@dataclass
class ChangeSet:
    entries: list[DiffEntry] = field(default_factory=list)

    @property
    def changed(self) -> list[str]:
        """Every affected path: rename sources and deletions included."""
        paths: list[str] = []
        for entry in self.entries:
            for path in entry.paths:
                if path and path not in paths:
                    paths.append(path)
        return sorted(paths)

    @property
    def added(self) -> list[str]:
        return sorted(e.new for e in self.entries if e.status == "A")

    @property
    def modified(self) -> list[str]:
        return sorted(e.new for e in self.entries if e.status == "M")

    @property
    def deleted(self) -> list[str]:
        return sorted(e.new for e in self.entries if e.status == "D")

    @property
    def renamed(self) -> list[tuple[str, str]]:
        return sorted((e.old, e.new) for e in self.entries
                      if e.status.startswith("R"))

    @property
    def code_changes(self) -> list[str]:
        return [p for p in self.changed
                if p.endswith((".py", ".js", ".toml", ".yml", ".yaml"))]


def classify_diff(repo: str | Path, base_sha: str, head_sha: str) -> ChangeSet:
    return ChangeSet(entries=diff_name_status(repo, base_sha, head_sha))


def select_candidate_commands(
    snapshot_root: str | Path,
    changes: ChangeSet,
    *,
    python: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Build the sandboxed candidate commands for a change set.

    Returns (commands, disclosures). Commands are data until the isolation
    boundary runs them. Failed discovery is never treated as zero tests.
    """
    py = python or sys.executable
    commands: list[dict[str, Any]] = []
    disclosures: list[str] = []
    snapshot = Path(snapshot_root)
    changed = changes.changed
    # Deleted files and rename sources do not exist in the snapshot; running
    # ruff on them would fail for the wrong reason.
    lint_targets = [p for p in changed
                    if p.endswith(".py") and (snapshot / p).is_file()]
    if "pyproject.toml" in changed:
        lint_targets = sorted(
            set(lint_targets)
            | {d for d in ("pedacito/", "tests/", "scripts/")
               if (snapshot / d.rstrip("/")).is_dir()})

    try:
        affected = ci_preflight.compute_affected_tests(snapshot_root, changed)
    except Exception as exc:  # discovery failure must block, not pass
        disclosures.append(
            f"test discovery failed ({exc}); refusing to treat it as zero tests")
        return commands, disclosures

    serial = set(ci_preflight.SERIAL_ONLY_TESTS)
    parallel = [t for t in affected if t not in serial]
    serial_only = [t for t in affected if t in serial]
    if parallel:
        commands.append({
            "name": "affected-tests",
            "argv": [py, "-m", "pytest", "-q", *parallel],
            "cacheable": True,
        })
    if serial_only:
        commands.append({
            "name": "affected-tests-serial",
            "argv": [py, "-m", "pytest", "-q", "-n", "0", *serial_only],
            "cacheable": True,
        })
    if lint_targets:
        commands.append({
            "name": "lint",
            "argv": [py, "-m", "ruff", "check", *lint_targets],
            "cacheable": True,
        })
    if changes.code_changes and not affected:
        # Uncertain impact: run a bounded regression set (collection smoke)
        # and disclose the remaining coverage gap.
        commands.append({
            "name": "collection-smoke",
            "argv": [py, "-m", "pytest", "--collect-only", "-q", "tests"],
            "cacheable": True,
        })
        disclosures.append(
            "changed code has no statically linked tests; ran a bounded "
            "collection smoke only — remaining coverage is disclosed, not assumed")
    return commands, disclosures


# ---------------------------------------------------------------------------
# Isolation boundary: probe, scrubbed environment, sandboxed execution
# ---------------------------------------------------------------------------

@dataclass
class IsolationProbe:
    mechanism: str | None = None  # bwrap | sandbox-exec | None
    reasons: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return self.mechanism is not None


def _netns_inode() -> str:
    try:
        return os.readlink("/proc/self/ns/net")
    except OSError:
        return ""


def _host_homes() -> list[Path]:
    """Return real owner home directory(ies) from passwd and environment."""
    candidates: list[Path] = []
    try:
        import pwd
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir:
            candidates.append(Path(pw_dir))
    except (ImportError, KeyError, OSError):
        pass
    env_home = os.environ.get("HOME")
    if env_home:
        candidates.append(Path(env_home))
    unique: list[Path] = []
    for home in candidates:
        try:
            resolved = home.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in unique:
            unique.append(resolved)
    return unique


def _is_under_any(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _under_hidden_prefix(path: Path) -> bool:
    text = str(Path(path).resolve())
    return any(text == hidden or text.startswith(hidden + "/")
               for hidden in HIDDEN_DIRS)


_SECRET_NAMES = frozenset({
    ".git", ".ssh", ".gnupg", ".aws", ".kube",
    ".gitconfig", ".netrc", ".pypirc", ".docker", ".npmrc",
})
_BROAD_HOME_SUBDIRS = frozenset({".local", ".config", ".cache"})


def _protected_checkout_paths(extra: Sequence[str | Path] = ()) -> list[Path]:
    """Checkout paths (engine checkout + caller checkouts) to keep isolated."""
    paths: list[Path] = []
    for raw in (Path(__file__).resolve().parent.parent, *extra):
        try:
            resolved = Path(raw).resolve()
        except OSError:
            continue
        if resolved not in paths:
            paths.append(resolved)
    return paths


def _validate_workdir_path(path: Path,
                           *,
                           protected_roots: Sequence[str | Path] = (),
                           require_empty_if_exists: bool = False) -> str | None:
    """Return an error reason if ``path`` is unsafe to bind as sandbox workdir.

    Refuses symlinks, system directories, masked top-level roots (including
    ``/var/tmp`` itself or any parent containing it), any path equal to,
    inside, or containing real ``$HOME`` or a protected checkout, and
    (when ``require_empty_if_exists`` is set) any pre-existing non-empty
    directory or non-directory path.
    """
    if path.is_symlink():
        return f"work dir {path} must not be a symlink"
    try:
        resolved = path.resolve()
    except OSError as exc:
        return f"work dir {path} cannot be resolved: {exc}"
    if str(resolved) in _SYSTEM_DIRS:
        return f"work dir {resolved} is a protected system directory"
    masked_roots = [Path(d).resolve()
                    for d in (*BWRAP_TMPFS_WRITABLE, *BWRAP_TMPFS_RO)
                    if Path(d).exists()]
    for root in masked_roots:
        if resolved == root or resolved in root.parents:
            return (f"work dir {resolved} equals or contains masked root "
                    f"{root} and would expose host files")
    for home in _host_homes():
        if (resolved == home or home in resolved.parents
                or resolved in home.parents):
            return (f"work dir {resolved} overlaps real home directory {home} "
                    "and would expose owner files")
    for checkout in _protected_checkout_paths(protected_roots):
        if (resolved == checkout or checkout in resolved.parents
                or resolved in checkout.parents):
            return (f"work dir {resolved} overlaps protected checkout "
                    f"{checkout} and would expose checkout files")
    if require_empty_if_exists and resolved.exists():
        if not resolved.is_dir():
            return f"work dir {resolved} exists and is not a directory"
        try:
            if any(resolved.iterdir()):
                return (f"work dir {resolved} already exists and is not empty; "
                        "pass a dedicated empty or new temp directory")
        except OSError as exc:
            return f"work dir {resolved} cannot be inspected: {exc}"
    return None


def resolve_workdir(preferred: str | Path | None = None,
                    notes: list[str] | None = None,
                    prefix: str = "pedacito-prepush-",
                    *,
                    protected_roots: Sequence[str | Path] = ()
                    ) -> tuple[Path, bool]:
    """Working directory for snapshots/sandboxes, outside hidden prefixes.

    Sandboxes hide ``HIDDEN_DIRS`` (tmpfs), so a work dir under one of them
    would be unreachable inside the boundary. Explicit ``preferred`` paths
    must be dedicated newly-created or empty directories that do not equal,
    live inside, or contain real ``$HOME``, a protected checkout, or a masked
    root such as ``/var/tmp``; unsafe or non-empty paths raise ``ValueError``.
    Returns ``(path, created)``; engine-created directories must be removed by
    the caller when done.
    """
    if preferred is not None:
        path = Path(preferred)
        unsafe = _validate_workdir_path(
            path, protected_roots=protected_roots,
            require_empty_if_exists=True)
        if unsafe:
            raise ValueError(unsafe)
        if not _under_hidden_prefix(path):
            path.mkdir(parents=True, exist_ok=True)
            return path, False
        if notes is not None:
            notes.append(
                f"work dir {path} is inside a sandbox-hidden prefix "
                f"({'/'.join(HIDDEN_DIRS)}); using an engine-managed "
                "directory under /var/tmp instead")
    base = "/var/tmp" if Path("/var/tmp").is_dir() else None
    try:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=base)), True
    except OSError as exc:
        raise ValueError(f"cannot create work dir: {exc}") from exc


def _run_boundary_selftest(mechanism: str) -> dict[str, Any]:
    """Run the full boundary self-test under one fixed mechanism."""
    return selftest(probe=IsolationProbe(mechanism, []))


def probe_isolation() -> IsolationProbe:
    """Empirically detect an enforceable isolation mechanism.

    A mechanism counts as available only when a probe child proves: a fresh
    network namespace, loopback up, TEST-NET egress denied (ENETUNREACH),
    out-of-sandbox canaries under real $HOME and /var/tmp both unreadable and
    unwritable, capabilities dropped (umount2 and mount MS_REMOUNT fail with
    EPERM), and the working directory writable. Plain ``unshare`` with
    ``--map-root-user`` retains CAP_SYS_ADMIN and is rejected on Linux; the
    engine fails closed cleanly when ``bwrap`` is unavailable.
    """
    probe = IsolationProbe()
    if sys.platform.startswith("linux"):
        if not shutil.which("bwrap"):
            probe.reasons.append("bwrap not found")
        else:
            outcome = _run_boundary_selftest("bwrap")
            if outcome.get("ok"):
                probe.mechanism = "bwrap"
                return probe
            probe.reasons.append(
                "bwrap: " + "; ".join(outcome.get("reasons", [])
                                      or ["self-test failed"]))
        probe.reasons.append(
            "unshare rejected on Linux: --map-root-user retains CAP_SYS_ADMIN "
            "and cannot enforce an unbreakable mount boundary; install "
            "bubblewrap (bwrap)")
        return probe
    if sys.platform == "darwin":
        if shutil.which("sandbox-exec"):
            outcome = _run_boundary_selftest("sandbox-exec")
            if outcome.get("ok"):
                probe.mechanism = "sandbox-exec"
                return probe
            probe.reasons.append(
                "sandbox-exec: " + "; ".join(outcome.get("reasons", [])
                                             or ["self-test failed"]))
        else:
            probe.reasons.append("sandbox-exec not found")
        probe.reasons.append(
            "no mechanism enforced the required file/network isolation on "
            "this platform; candidate execution stays blocked")
        return probe
    probe.reasons.append(
        f"no isolation mechanism implemented for {sys.platform}")
    return probe


def scrubbed_env(sandbox_root: str | Path,
                 extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build the sandbox environment: no owner credentials, no real home."""
    sandbox = Path(sandbox_root)
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key in _DROP_ENV_EXACT or _CREDENTIAL_ENV_RE.search(key):
            continue
        env[key] = value
    env["HOME"] = str(sandbox / "home")
    env["XDG_CONFIG_HOME"] = str(sandbox / "config")
    env["XDG_CACHE_HOME"] = str(sandbox / "cache")
    env["XDG_STATE_HOME"] = str(sandbox / "state")
    env["TMPDIR"] = str(sandbox / "tmp")
    env["GIT_CONFIG_GLOBAL"] = str(sandbox / "gitconfig")
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    for directory in ("home", "config", "cache", "state", "tmp"):
        (sandbox / directory).mkdir(parents=True, exist_ok=True)
    if not (sandbox / "gitconfig").exists():
        (sandbox / "gitconfig").write_text("", encoding="utf-8")
    if extra:
        env.update(dict(extra))
    return env


_SANDBOX_WRAPPER_SRC = r'''
import os, resource, sys


def main():
    sep = sys.argv.index("--")
    cpu, fsize, aspace = (int(v) for v in sys.argv[1:sep])
    argv = sys.argv[sep + 1:]
    if cpu > 0:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    if fsize > 0:
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
    if aspace > 0:
        resource.setrlimit(resource.RLIMIT_AS, (aspace, aspace))
    os.execv(argv[0], argv)


main()
'''


def _bwrap_mask_dirs(workdir: Path,
                     hide_paths: Sequence[str | Path] = ()
                     ) -> tuple[list[Path], list[Path]]:
    """Compute (writable_masks, ro_masks) for bwrap --tmpfs isolation.

    Masks /tmp (ephemeral writable tmpfs) and /run, /var/tmp, /home, /mnt,
    /media, /srv, /root (remounted read-only), plus the real user home and
    engine/caller checkout dirs if they live outside those standard prefixes.
    """
    writable = [Path(d) for d in BWRAP_TMPFS_WRITABLE if Path(d).is_dir()]
    ro = [Path(d) for d in BWRAP_TMPFS_RO if Path(d).is_dir()]
    all_masks = list(writable) + list(ro)

    extra_candidates: list[Path] = list(_host_homes())
    engine_checkout = Path(__file__).resolve().parent.parent
    extra_candidates.append(engine_checkout)
    for raw in hide_paths:
        try:
            extra_candidates.append(Path(raw).resolve())
        except OSError:
            continue

    for candidate in extra_candidates:
        if not candidate.is_dir():
            continue
        if str(candidate) in _SYSTEM_DIRS:
            continue
        if candidate == workdir or workdir in candidate.parents:
            continue
        if _is_under_any(candidate, all_masks):
            continue
        ro.append(candidate)
        all_masks.append(candidate)
    return writable, ro


def _dir_contains_secret(root: Path, *, max_dirs: int = 10000) -> bool:
    """Return True if ``root`` or any nested subdirectory contains a secret
    entry, encounters a traversal error, or exceeds ``max_dirs`` (failing
    closed). Does not follow symlinks.
    """
    visited = 0
    failed = False

    def _on_error(_exc: OSError) -> None:
        nonlocal failed
        failed = True

    for _cur, dirnames, filenames in os.walk(
            root, followlinks=False, onerror=_on_error):
        if failed:
            return True
        if (any(name in _SECRET_NAMES for name in dirnames)
                or any(name in _SECRET_NAMES for name in filenames)):
            return True
        visited += 1
        if visited > max_dirs:
            return True
    return failed


def _bwrap_python_mounts(executables: Sequence[str],
                         masked_paths: Sequence[Path],
                         host_homes: Sequence[Path],
                         protected_paths: Sequence[Path] = ()) -> list[str]:
    """Minimal read-only binds and symlinks needed to execute the Python
    interpreter(s) across tmpfs-masked directories (venv, base prefix and
    symlink chain only — never exposing real $HOME secrets or any checkout).
    """
    ro_dirs: list[Path] = []
    ro_files: list[Path] = []
    symlinks: list[tuple[Path, str]] = []

    def safe_ro_prefix(candidate: Path) -> bool:
        if not candidate.is_dir():
            return False
        if not _is_under_any(candidate, masked_paths):
            return False
        if candidate in masked_paths or str(candidate) in _SYSTEM_DIRS:
            return False
        try:
            resolved = candidate.resolve()
        except OSError:
            return False
        if resolved in masked_paths or str(resolved) in _SYSTEM_DIRS:
            return False
        for home in host_homes:
            if (candidate == home or candidate in home.parents
                    or resolved == home or resolved in home.parents):
                return False
            if ((candidate.parent == home and candidate.name in _BROAD_HOME_SUBDIRS)
                    or (resolved.parent == home
                        and resolved.name in _BROAD_HOME_SUBDIRS)):
                return False
        for checkout in protected_paths:
            if (candidate == checkout or candidate in checkout.parents
                    or resolved == checkout or resolved in checkout.parents):
                return False
            if checkout in candidate.parents or checkout in resolved.parents:
                if not (resolved / "pyvenv.cfg").is_file():
                    return False
        if any(part in _SECRET_NAMES for part in resolved.parts):
            return False
        if _dir_contains_secret(resolved):
            return False
        return True

    def add_ro_dir(candidate: Path) -> None:
        if safe_ro_prefix(candidate) and candidate not in ro_dirs:
            ro_dirs.append(candidate)

    for raw_prefix in (sys.prefix, sys.exec_prefix,
                       sys.base_prefix, sys.base_exec_prefix):
        if not raw_prefix:
            continue
        norm = Path(os.path.normpath(raw_prefix))
        add_ro_dir(norm)
        try:
            add_ro_dir(norm.resolve())
        except OSError:
            pass

    for raw_exe in executables:
        if not raw_exe:
            continue
        resolved_exe = raw_exe
        if "/" not in resolved_exe:
            found = shutil.which(resolved_exe)
            if not found:
                continue
            resolved_exe = found
        cur = Path(os.path.normpath(resolved_exe))
        if cur.parent.name in ("bin", "Scripts"):
            maybe_venv = cur.parent.parent
            if (maybe_venv / "pyvenv.cfg").is_file():
                add_ro_dir(maybe_venv)
        visited: set[Path] = {cur}
        for _ in range(24):
            # Handle symlinked parent directories under masked roots.
            ancestor_rewritten = False
            for anc in reversed(cur.parents):
                if anc == Path("/"):
                    continue
                if anc.is_symlink() and _is_under_any(anc, masked_paths):
                    symlinks.append((anc, os.readlink(anc)))
                    try:
                        rel = cur.relative_to(anc)
                        cur = Path(os.path.normpath(str(anc.resolve() / rel)))
                    except OSError:
                        break
                    ancestor_rewritten = True
                    break
            if ancestor_rewritten:
                if cur in visited:
                    break
                visited.add(cur)
                continue
            if cur.is_symlink():
                raw_target = os.readlink(cur)
                symlinks.append((cur, raw_target))
                target_str = (raw_target if os.path.isabs(raw_target)
                              else str(cur.parent / raw_target))
                next_cur = Path(os.path.normpath(target_str))
                if next_cur in visited:
                    break
                visited.add(next_cur)
                cur = next_cur
                continue
            # Final target reached.
            if _is_under_any(cur, masked_paths):
                if cur.parent.name in ("bin", "Scripts"):
                    prefix = cur.parent.parent
                    if (prefix / "lib").is_dir() or (prefix / "pyvenv.cfg").is_file():
                        add_ro_dir(prefix)
                if (cur.is_file() and not _is_under_any(cur, ro_dirs)
                        and not _is_under_any(cur, protected_paths)
                        and not any(part in _SECRET_NAMES for part in cur.parts)):
                    if cur not in ro_files:
                        ro_files.append(cur)
            break

    # Prune nested ro_dirs and sort parent-first.
    pruned_dirs: list[Path] = []
    for candidate in sorted(ro_dirs, key=lambda p: (len(p.parts), str(p))):
        if not any(existing in candidate.parents for existing in pruned_dirs):
            pruned_dirs.append(candidate)

    args: list[str] = []
    for directory in pruned_dirs:
        args += ["--ro-bind", str(directory), str(directory)]
    for file_path in ro_files:
        if not _is_under_any(file_path, pruned_dirs):
            args += ["--ro-bind", str(file_path), str(file_path)]
    seen_links: set[Path] = set()
    for link_path, raw_target in symlinks:
        if link_path in seen_links:
            continue
        if (not _is_under_any(link_path, masked_paths)
                or _is_under_any(link_path, pruned_dirs)):
            continue
        seen_links.add(link_path)
        args += ["--symlink", raw_target, str(link_path)]
    return args


def isolated_argv(mechanism: str, argv: Sequence[str], *,
                  workdir: str | Path, cpu_s: int, fsize_bytes: int,
                  aspace_bytes: int = 0,
                  cwd: str | None = None,
                  hide_paths: Sequence[str | Path] = (),
                  allow_nonempty_sandbox: bool = False) -> list[str]:
    """Wrap a candidate command in the sandbox wrapper + mechanism.

    For ``bwrap``: ``bwrap --unshare-all`` drops capabilities and brings
    loopback up natively, masks host/owner directories with tmpfs (remounting
    owner/host masks read-only), exposes only the resolved Python interpreter
    prefix/venv/symlink chain read-only, and binds only ``workdir`` read-write.
    The wrapper applies resource limits and execs the command.
    ``unshare`` is rejected on Linux because ``--map-root-user`` retains
    ``CAP_SYS_ADMIN`` inside the user namespace.
    """
    if mechanism == "unshare":
        raise ValueError(
            "unshare is rejected: --map-root-user retains CAP_SYS_ADMIN and "
            "cannot enforce an unbreakable mount boundary; install bubblewrap "
            "(bwrap)")
    workdir_raw = Path(workdir)
    unsafe = _validate_workdir_path(
        workdir_raw, protected_roots=hide_paths,
        require_empty_if_exists=not allow_nonempty_sandbox)
    if unsafe:
        raise ValueError(unsafe)
    workdir_path = workdir_raw.resolve()
    workdir_str = str(workdir_path)
    wrapper = [sys.executable, "-c", _SANDBOX_WRAPPER_SRC,
               str(cpu_s), str(fsize_bytes), str(aspace_bytes),
               "--", *argv]
    if mechanism == "bwrap":
        # Ordering: read-only root first, then /dev and /proc, tmpfs masks,
        # selective read-only Python prefix/venv/symlink mounts, writable
        # workdir bind, read-only remount of owner/host tmpfs masks, chdir.
        writable_masks, ro_masks = _bwrap_mask_dirs(workdir_path, hide_paths)
        all_masks = writable_masks + ro_masks
        protected = _protected_checkout_paths(hide_paths)
        cmd = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
        ]
        for hidden in all_masks:
            cmd += ["--tmpfs", str(hidden)]
        executables = [sys.executable]
        if argv:
            executables.append(str(argv[0]))
        cmd += _bwrap_python_mounts(
            executables, all_masks, _host_homes(), protected_paths=protected)
        cmd += ["--bind", workdir_str, workdir_str]
        for hidden in ro_masks:
            if workdir_path != hidden:
                cmd += ["--remount-ro", str(hidden)]
        cmd += ["--chdir", str(Path(cwd).resolve()) if cwd else workdir_str,
                "--", *wrapper]
        return cmd
    if mechanism == "sandbox-exec":
        profile = "(version 1)(allow default)(deny network-outbound)"
        return ["sandbox-exec", "-p", profile, *wrapper]
    raise ValueError(f"unknown isolation mechanism: {mechanism}")


def _kill_process_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


def run_isolated(argv: Sequence[str], cwd: str | Path, *,
                 workdir: str | Path | None = None,
                 timeout_s: int = DEFAULT_TIMEOUT_S,
                 fsize_bytes: int = DEFAULT_FSIZE_BYTES,
                 env: Mapping[str, str] | None = None,
                 probe: IsolationProbe | None = None,
                 hide_paths: Sequence[str | Path] = (),
                 allow_nonempty_sandbox: bool = False) -> dict[str, Any]:
    """Run one candidate command inside the enforced boundary.

    Blocks (returns a blocked result) when isolation is unavailable; never
    executes candidate code outside the boundary. The whole process group is
    killed on timeout so no sandboxed process outlives the check.
    """
    started = time.monotonic()
    probe = probe or probe_isolation()
    if not probe.available:
        return {
            "argv": list(argv), "ok": False, "blocked": True,
            "returncode": None, "elapsed_s": round(time.monotonic() - started, 3),
            "stdout": "", "stderr": "",
            "diagnostic": "isolation unavailable: " + "; ".join(probe.reasons),
        }
    try:
        full = isolated_argv(
            probe.mechanism or "", argv,
            workdir=workdir or cwd,
            cpu_s=timeout_s * 2, fsize_bytes=fsize_bytes,
            cwd=str(cwd), hide_paths=hide_paths,
            allow_nonempty_sandbox=allow_nonempty_sandbox)
    except ValueError as exc:
        return {
            "argv": list(argv), "ok": False, "blocked": True,
            "returncode": None, "elapsed_s": round(time.monotonic() - started, 3),
            "stdout": "", "stderr": "",
            "diagnostic": f"isolation rejected: {exc}",
        }
    try:
        proc = subprocess.Popen(
            full, cwd=str(cwd), env=dict(env or {}), shell=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", start_new_session=True)
    except OSError as exc:
        return {
            "argv": list(argv), "ok": False, "blocked": False,
            "returncode": None, "elapsed_s": 0.0, "stdout": "", "stderr": "",
            "diagnostic": f"sandbox launch failed: {exc}",
        }
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        return {
            "argv": list(argv), "ok": proc.returncode == 0, "blocked": False,
            "returncode": proc.returncode,
            "elapsed_s": round(time.monotonic() - started, 3),
            "stdout": stdout or "", "stderr": stderr or "",
            "diagnostic": "",
        }
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        return {
            "argv": list(argv), "ok": False, "blocked": False,
            "returncode": None, "timeout": True,
            "elapsed_s": round(time.monotonic() - started, 3),
            "stdout": "", "stderr": "",
            "diagnostic": f"timed out after {timeout_s}s (incomplete; deferred "
                          "work must be disclosed, coverage kept)",
        }


# ---------------------------------------------------------------------------
# Isolation self-test: out-of-sandbox canary, capability/mount rejection,
# denied egress, loopback control, credential scrubbing and namespace isolation
# ---------------------------------------------------------------------------

_SELFTEST_SRC = r'''
import ctypes, errno, json, os, socket, sys

result = {}
workdir = sys.argv[1]
canaries = json.loads(sys.argv[2])

# Host canaries live OUTSIDE the sandbox (real $HOME and/or /var/tmp):
# reading AND writing them must fail.
canary_results = {}
all_read_hidden = bool(canaries)
all_write_denied = bool(canaries)
for label, path in canaries:
    entry = {}
    try:
        with open(path, encoding="utf-8") as handle:
            handle.read()
        entry["read"] = "readable"
        all_read_hidden = False
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.EACCES, errno.ENOTDIR,
                         errno.EPERM, errno.EROFS):
            entry["read"] = "hidden"
        else:
            entry["read"] = f"err:{exc.errno}"
            all_read_hidden = False
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("tampered")
        entry["write"] = "writable"
        all_write_denied = False
    except OSError as exc:
        if exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM,
                         errno.ENOENT, errno.ENOTDIR):
            entry["write"] = "denied"
            entry["write_errno"] = exc.errno
        else:
            entry["write"] = f"err:{exc.errno}"
            all_write_denied = False
    canary_results[label] = entry
result["canaries"] = canary_results
result["canary_read"] = "hidden" if all_read_hidden else "readable"
result["canary_write"] = "denied" if all_write_denied else "writable"

# On Linux: prove capabilities are dropped and umount2 / mount(MS_REMOUNT)
# fail with EPERM (no CAP_SYS_ADMIN escape).
if sys.platform.startswith("linux"):
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    rc_umount = libc.umount2(b"/tmp", 0)
    err_umount = ctypes.get_errno() if rc_umount != 0 else 0
    result["umount_tmp"] = ("eperm" if rc_umount != 0 and err_umount == errno.EPERM
                            else f"rc={rc_umount}:errno={err_umount}")

    MS_REMOUNT, MS_BIND = 32, 4096
    rc_root = libc.mount(None, b"/", None, MS_REMOUNT | MS_BIND, None)
    err_root = ctypes.get_errno() if rc_root != 0 else 0
    rc_tmp = libc.mount(None, b"/tmp", None, MS_REMOUNT, None)
    err_tmp = ctypes.get_errno() if rc_tmp != 0 else 0
    if (rc_root != 0 and err_root == errno.EPERM
            and rc_tmp != 0 and err_tmp == errno.EPERM):
        result["mount_remount"] = "eperm"
    else:
        result["mount_remount"] = (
            f"root=({rc_root},{err_root}),tmp=({rc_tmp},{err_tmp})")

    cap_eff = ""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("CapEff:"):
                    cap_eff = line.split(":", 1)[1].strip()
                    break
    except OSError:
        cap_eff = ""
    result["caps_effective"] = cap_eff
else:
    result["umount_tmp"] = "n/a"
    result["mount_remount"] = "n/a"
    result["caps_effective"] = "n/a"

# A fresh network namespace (the engine compares this inode to the host's).
try:
    result["netns"] = os.readlink("/proc/self/ns/net")
except OSError:
    result["netns"] = ""

# Denied egress to TEST-NET-1 (RFC 5737, never routable).
sock = socket.socket()
sock.settimeout(3)
try:
    sock.connect(("192.0.2.1", 9))
    result["network"] = "connected"
    result["network_errno"] = 0
except OSError as exc:
    result["network_errno"] = exc.errno
    result["network"] = ("denied" if exc.errno in
                         (101, 13, 1, 113, 100, 123) else f"reached:{exc.errno}")
finally:
    sock.close()

# Allowed in-sandbox loopback control (fake-server style, 127.0.0.1).
try:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.create_connection(("127.0.0.1", srv.getsockname()[1]), timeout=5)
    cli.sendall(b"ping")
    conn, _ = srv.accept()
    result["loopback"] = conn.recv(10) == b"ping"
    conn.close(); cli.close(); srv.close()
except OSError as exc:
    result["loopback"] = f"failed:{exc.errno}"

# Allowed in-sandbox file control.
try:
    path = os.path.join(workdir, "tmp", "control.txt")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("ok")
    with open(path, encoding="utf-8") as handle:
        result["control"] = handle.read() == "ok"
except OSError:
    result["control"] = False

result["home"] = os.environ.get("HOME", "")
result["credential_leak"] = os.environ.get("WP9622_FAKE_CREDENTIAL", "")
print(json.dumps(result))
'''


def _caps_are_zero(cap_hex: str) -> bool:
    if not cap_hex:
        return False
    try:
        return int(cap_hex, 16) == 0
    except ValueError:
        return False


def selftest(work_dir: str | Path | None = None,
             *, probe: IsolationProbe | None = None) -> dict[str, Any]:
    """Verify the boundary end to end.

    Out-of-sandbox canaries under real ``$HOME`` and ``/var/tmp`` must be
    neither readable nor writable by candidate code and must remain intact on
    the host afterwards. On Linux, ``umount2('/tmp', 0)`` and
    ``mount(MS_REMOUNT)`` must fail with ``EPERM`` and effective capabilities
    must be zero. Egress to TEST-NET-1 must be denied (``ENETUNREACH`` on
    Linux), loopback ``127.0.0.1`` must work inside the sandbox, a fresh
    network namespace must exist, owner credentials must be scrubbed and the
    sandbox home must be in use.
    """
    probe = probe or probe_isolation()
    outcome: dict[str, Any] = {
        "schema": ENGINE_SCHEMA, "ok": False,
        "mechanism": probe.mechanism, "reasons": list(probe.reasons),
        "checks": {},
    }
    if not probe.available:
        outcome["reasons"].append(
            "required isolation unavailable: candidate execution would be "
            "blocked (fail-safe)")
        return outcome
    try:
        sandbox, created = resolve_workdir(work_dir, prefix="pedacito-selftest-")
    except (ValueError, OSError) as exc:
        outcome["reasons"].append(f"work dir unavailable: {exc}")
        return outcome
    sandbox_resolved = sandbox.resolve()
    token = hashlib.sha256(os.urandom(16)).hexdigest()
    canaries: list[tuple[str, Path]] = []
    for home_dir in _host_homes():
        if (home_dir != sandbox_resolved
                and sandbox_resolved not in home_dir.parents
                and home_dir not in sandbox_resolved.parents
                and os.access(home_dir, os.W_OK)):
            canaries.append(("home", home_dir / f".wp9622-canary-{token[:12]}"))
            break
    var_tmp = Path("/var/tmp")
    if (var_tmp.is_dir() and var_tmp.resolve() != sandbox_resolved
            and os.access(var_tmp, os.W_OK)):
        canaries.append(("var_tmp", var_tmp / f"wp9622-canary-{token[:12]}"))
    if not canaries:
        outcome["reasons"].append(
            "no writable host directory (real $HOME or /var/tmp) for the "
            "out-of-sandbox canary")
        if created:
            shutil.rmtree(sandbox, ignore_errors=True)
        return outcome

    created_canaries: list[tuple[str, Path]] = []
    host_netns = _netns_inode()
    # Plant a credential-like variable in the parent environment so the
    # scrubber is proven against a real leak path, then restore it.
    os.environ["WP9622_FAKE_CREDENTIAL"] = "leakme"
    started = time.monotonic()
    try:
        for label, canary_path in canaries:
            try:
                canary_path.write_text(token, encoding="utf-8")
                created_canaries.append((label, canary_path))
            except OSError:
                continue
        if not created_canaries:
            outcome["reasons"].append(
                "failed to create any out-of-sandbox canary file")
            return outcome

        env = scrubbed_env(sandbox)
        canary_payload = json.dumps(
            [[label, str(path)] for label, path in created_canaries])
        try:
            argv = isolated_argv(probe.mechanism or "",
                                 [sys.executable, "-c", _SELFTEST_SRC,
                                  str(sandbox), canary_payload],
                                 workdir=sandbox, cpu_s=30,
                                 fsize_bytes=DEFAULT_FSIZE_BYTES,
                                 cwd=str(sandbox),
                                 allow_nonempty_sandbox=True)
        except ValueError as exc:
            outcome["reasons"].append(f"isolation rejected: {exc}")
            return outcome
        try:
            proc = subprocess.run(argv, cwd=str(sandbox), env=env, shell=False,
                                  capture_output=True, text=True, timeout=30,
                                  check=False)
        except subprocess.TimeoutExpired:
            outcome["reasons"].append("self-test timed out")
            return outcome
        outcome["elapsed_s"] = round(time.monotonic() - started, 3)
        if proc.returncode != 0:
            outcome["reasons"].append(
                f"self-test child failed rc={proc.returncode}: "
                f"{sanitize_text(proc.stderr, 400)}")
            return outcome
        try:
            checks = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            outcome["reasons"].append("self-test produced no parsable result")
            return outcome
        outcome["checks"] = checks
        # Trusted-side proofs: every host canary is intact and the sandbox ran
        # in a different network namespace than the engine.
        canary_intact = all(
            path.is_file() and path.read_text(encoding="utf-8") == token
            for _, path in created_canaries)
        netns_isolated = bool(checks.get("netns")) and checks["netns"] != host_netns
        outcome["checks"]["canary_intact"] = canary_intact
        outcome["checks"]["netns_isolated"] = netns_isolated
        linux_ok = True
        if sys.platform.startswith("linux"):
            linux_ok = (
                checks.get("umount_tmp") == "eperm"
                and checks.get("mount_remount") == "eperm"
                and _caps_are_zero(checks.get("caps_effective", ""))
                and checks.get("network_errno") == errno.ENETUNREACH
            )
        ok = (checks.get("canary_read") in ("hidden", "denied")
              and checks.get("canary_write") == "denied"
              and canary_intact
              and netns_isolated
              and checks.get("network") == "denied"
              and checks.get("loopback") is True
              and checks.get("control") is True
              and checks.get("credential_leak") == ""
              and checks.get("home", "").startswith(str(sandbox))
              and linux_ok)
        outcome["ok"] = ok
        if not ok:
            outcome["reasons"].append(
                "isolation self-test failed: " + json.dumps(checks,
                                                            sort_keys=True))
        return outcome
    finally:
        os.environ.pop("WP9622_FAKE_CREDENTIAL", None)
        for _, canary_path in created_canaries:
            canary_path.unlink(missing_ok=True)
        if created:
            shutil.rmtree(sandbox, ignore_errors=True)


# ---------------------------------------------------------------------------
# Disposable snapshot of the candidate commit
# ---------------------------------------------------------------------------

def create_snapshot(repo: str | Path, sha: str,
                    work_dir: str | Path) -> Path:
    """Clone the repository at ``sha`` into a disposable directory.

    The snapshot contains committed state only (dirty files and stale build
    output cannot mask failures) and is never the user's checkout.
    """
    repo = Path(repo).resolve()
    dest = Path(work_dir) / f"snapshot-{hashlib.sha256(sha.encode()).hexdigest()[:12]}"
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    clone = git(repo, "clone", "--quiet", str(repo), str(dest))
    if clone.returncode != 0:
        raise RuntimeError(
            f"snapshot clone failed: {(clone.stderr or clone.stdout).strip()}")
    checkout = git(dest, "checkout", "--quiet", "--detach", sha)
    if checkout.returncode != 0:
        raise RuntimeError(
            f"snapshot checkout of {sha[:12]} failed: "
            f"{(checkout.stderr or checkout.stdout).strip()}")
    return dest


def remove_snapshot(path: str | Path) -> None:
    shutil.rmtree(Path(path), ignore_errors=True)


# ---------------------------------------------------------------------------
# Result cache: successful deterministic checks only
# ---------------------------------------------------------------------------

class CacheStore:
    """JSON-backed cache bound to base/candidate/commands/tooling.

    Only successful results are stored. Failures, stale audits and timing or
    race results are never cached. Entries are keyed by the full binding; any
    mismatch (new SHA, new commands, new tools, new OS) is a miss.
    """

    def __init__(self, path: str | Path):
        p = Path(path)
        # A directory (or a suffix-less path) means "keep cache.json inside
        # it"; an explicit .json path is used as the cache file itself.
        if p.is_dir() or p.suffix.lower() != ".json":
            p = p / "cache.json"
        self.path = p
        self._entries: dict[str, dict[str, Any]] = {}
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._entries = {k: v for k, v in data.items()
                                     if isinstance(v, dict)}
            except (OSError, ValueError):
                self._entries = {}

    @staticmethod
    def build_key(binding: Mapping[str, Any]) -> str:
        canonical = json.dumps(binding, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self._entries.get(key)
        if entry and entry.get("verdict_ok") is True:
            return entry
        return None

    def put(self, key: str, binding: Mapping[str, Any],
            result: Mapping[str, Any]) -> None:
        self._entries[key] = {
            "binding": dict(binding),
            "verdict_ok": True,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "result": dict(result),
        }
        self.flush()

    def flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._entries, indent=1, ensure_ascii=False,
                                 default=str), encoding="utf-8")
        _os_replace(tmp, self.path)

    def __len__(self) -> int:
        return len(self._entries)


def _tool_versions() -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for module, dist in (("pytest", "pytest"), ("ruff", "ruff")):
        try:
            import importlib.metadata
            versions[module] = importlib.metadata.version(dist)
        except Exception:
            versions[module] = None
    return versions


def build_binding(repo: str | Path, ref: RefUpdate, base: BaseResolution,
                  changes: ChangeSet, commands: Sequence[Mapping[str, Any]],
                  snapshot_root: str | Path | None = None) -> dict[str, Any]:
    """Everything a cached result is bound to (WP-9622 reuse rules).

    Workflow hashes and selector discovery are taken from the candidate
    snapshot (never the live working tree), so a dirty checkout or a
    non-HEAD branch cannot poison or fake cache reuse.
    """
    engine_text = Path(__file__).read_text(encoding="utf-8", errors="replace")
    preflight_text = Path(ci_preflight.__file__).read_text(
        encoding="utf-8", errors="replace")
    selector_files: list[str] = []
    inspection_root = Path(snapshot_root) if snapshot_root else Path(repo)
    if snapshot_root is not None:
        try:
            selector_files = ci_preflight.discover_test_files(snapshot_root)
        except Exception:
            selector_files = []
    workflow_hashes: dict[str, str] = {}
    workflows_dir = inspection_root / ".github" / "workflows"
    if workflows_dir.is_dir():
        for path in sorted(workflows_dir.glob("*.y*ml")):
            workflow_hashes[ci_preflight.normalize_path(
                path.relative_to(inspection_root))] = hashlib.sha256(
                    path.read_bytes()).hexdigest()
    tree_sha = rev_parse(repo, f"{ref.local_sha}^{{tree}}") or ""
    return {
        "schema": ENGINE_SCHEMA,
        "engine_version": hashlib.sha256(engine_text.encode()).hexdigest()[:16],
        "preflight_version": hashlib.sha256(
            preflight_text.encode()).hexdigest()[:16],
        "base_sha": base.sha,
        "base_kind": base.kind,
        "candidate_sha": ref.local_sha,
        "candidate_tree": tree_sha,
        "changed_files": changes.changed,
        "commands": [list(command["argv"]) for command in commands],
        "selector_version": hashlib.sha256(
            ("\n".join(ci_preflight.SERIAL_ONLY_TESTS) + "\n"
             + "\n".join(selector_files)).encode()).hexdigest()[:16],
        "workflow_hashes": workflow_hashes,
        "interpreter": f"{platform.python_version()}:{platform.system()}"
                       f":{platform.machine()}",
        "tools": _tool_versions(),
    }


# ---------------------------------------------------------------------------
# Sanitization and reporting
# ---------------------------------------------------------------------------

def sanitize_text(text: str, limit: int = SANITIZED_LIMIT) -> str:
    text = (text or "").strip()
    for pattern in _REDACT_RES:
        text = pattern.sub("[redacted]", text)
    if len(text) > limit:
        text = text[:limit] + f"\n... [truncated {len(text) - limit} chars]"
    return text


def sanitize_result(result: Mapping[str, Any]) -> dict[str, Any]:
    clean = dict(result)
    for key in ("stdout", "stderr"):
        if key in clean:
            clean[key] = sanitize_text(str(clean[key]))
    clean.pop("env", None)
    return clean


def _cause(key: str, message: str, *, affected: str | None = None,
           elapsed_s: float | None = None, repro: str | None = None) -> dict[str, Any]:
    return {"cause": key, "message": message, "affected": affected,
            "elapsed_s": elapsed_s, "repro": repro}


def render_summary(report: Mapping[str, Any]) -> list[str]:
    """Short human summary: first actionable diagnostic per distinct cause."""
    verdict = report.get("verdict", "block")
    lines = [f"verdict: {verdict.upper()} — "
             f"{len(report.get('refs', []))} ref(s), "
             f"elapsed {report.get('elapsed_s', 0)}s"]
    seen: set[str] = set()
    for ref in report.get("refs", []):
        for cause in ref.get("causes", []):
            key = cause["cause"]
            if key in seen:
                continue
            seen.add(key)
            line = f"[{key}] {cause['message']}"
            if cause.get("affected"):
                line += f" (affected: {cause['affected']})"
            if cause.get("elapsed_s") is not None:
                line += f" (elapsed {cause['elapsed_s']}s)"
            if cause.get("repro"):
                line += f"\n    repro: {cause['repro']}"
            lines.append(line)
    for note in report.get("notes", []):
        lines.append(f"note: {note}")
    cache = report.get("cache") or {}
    if cache:
        lines.append(f"cache: {cache.get('hits', 0)} hit(s), "
                     f"{cache.get('misses', 0)} miss(es)")
    return lines


# ---------------------------------------------------------------------------
# The check engine
# ---------------------------------------------------------------------------

@dataclass
class CheckOptions:
    timeout_s: int = DEFAULT_TIMEOUT_S
    budget_s: int = DEFAULT_BUDGET_S
    cache_dir: str | Path | None = None
    work_dir: str | Path | None = None
    inventory: Mapping[str, Any] | None = None
    integration_base: str | None = None
    skip_candidate: bool = False
    probe: IsolationProbe | None = None
    keep_snapshots: bool = False


def _static_checks(repo: Path, inventory: Mapping[str, Any] | None) -> dict[str, Any]:
    """Trusted-side, read-only inspection of the candidate as data."""
    static: dict[str, Any] = {"workflows": None, "drift": None}
    workflows_dir = repo / ".github" / "workflows"
    if workflows_dir.is_dir() and any(workflows_dir.glob("*.y*ml")):
        try:
            static["workflows"] = ci_preflight.validate_workflows(repo)
        except Exception as exc:
            static["workflows"] = {"ok": False,
                                   "errors": [f"workflow validation failed: {exc}"]}
        try:
            static["drift"] = detect_workflow_drift(repo, inventory)
        except Exception as exc:
            static["drift"] = {"ok": False, "errors": [f"drift check failed: {exc}"]}
    else:
        static["notes"] = ("no .github/workflows found: GitHub CI coverage is "
                          "unverified for this repository")
    return static


def _drift_detail(drift: Mapping[str, Any]) -> str:
    """All drift causes in one diagnostic line."""
    parts: list[str] = []
    for key in ("missing_jobs", "extra_jobs", "missing_steps_flat",
                "ignored_steps", "disabled_steps", "matrix_gaps", "errors"):
        for item in drift.get(key, []):
            parts.append(f"{key}: {item}")
    return "; ".join(parts) or "unspecified drift"


_RELEASE_TAG_RE = re.compile(
    r"v[0-9]+(?:\.[0-9]+)+(?:(?:a|b|rc)[0-9]+)?"
    r"(?:\.post[0-9]+)?(?:\.dev[0-9]+)?(?:\+[a-z0-9.]+)?")


def validate_tag_version(snapshot: str | Path, tag: str) -> list[str]:
    """Validate a release tag against pyproject/__init__/CHANGELOG.

    Minimal fixture tags (e.g. v1 on a repo with none of the version files)
    are ignored; any repo carrying a version contract must match exactly.
    """
    snapshot = Path(snapshot)
    if not (isinstance(tag, str) and tag.startswith("v") and len(tag) > 1):
        return []
    pyproject_path = snapshot / "pyproject.toml"
    init_path = snapshot / "pedacito" / "__init__.py"
    changelog_path = snapshot / "CHANGELOG.md"
    version = None
    if pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError):
            data = {}
        raw_version = data.get("project", {}).get("version") \
            if isinstance(data, dict) else None
        version = raw_version if isinstance(raw_version, str) else None
    init_version = None
    if init_path.is_file():
        text = init_path.read_text(encoding="utf-8", errors="replace")
        match = re.search(
            r"(?m)^__version__\s*=\s*['\"]([^'\"]+)['\"]", text)
        init_version = match.group(1) if match else None
    has_changelog = changelog_path.is_file()
    if version is None and init_version is None and not has_changelog:
        return []
    errors: list[str] = []
    if not _RELEASE_TAG_RE.fullmatch(tag):
        errors.append(
            f"tag {tag!r} is not a canonical PEP 440 release tag")
    if version is None:
        errors.append("pyproject.toml has no [project] version")
    if init_version is None:
        errors.append("pedacito/__init__.py has no __version__")
    if version and init_version and version != init_version:
        errors.append(
            f"pyproject.toml version {version!r} != pedacito/__init__.py "
            f"__version__ {init_version!r}")
    effective = version or init_version
    if effective:
        if tag != f"v{effective}":
            errors.append(
                f"tag {tag!r} does not equal v{effective} "
                f"(pyproject/__init__ version)")
        if not has_changelog:
            errors.append("CHANGELOG.md is missing")
        else:
            changelog = changelog_path.read_text(
                encoding="utf-8", errors="replace")
            if not re.search(
                    rf"^##\s+v?{re.escape(effective)}(?:\s|$)",
                    changelog, re.MULTILINE):
                errors.append(
                    f"CHANGELOG.md has no '## v{effective}' heading")
    return errors


def check_one_ref(repo: Path, ref: RefUpdate, options: CheckOptions,
                  *, workdir: Path, cache: CacheStore | None,
                  probe: IsolationProbe) -> dict[str, Any]:
    """Check one outgoing ref. Never modifies the user's checkout."""
    started = time.monotonic()
    result: dict[str, Any] = {
        "local_ref": ref.local_ref, "remote_ref": ref.remote_ref,
        "local_sha": ref.local_sha, "remote_sha": ref.remote_sha,
        "is_new": ref.is_new, "is_deletion": ref.is_deletion,
        "is_tag": ref.is_tag,
        "causes": [], "checks": [], "notes": [], "disclosures": [],
        "verdict": "allow", "source": "fresh",
    }

    def block(key: str, message: str, *, affected: str | None = None,
              repro: str | None = None) -> None:
        result["verdict"] = "block"
        result["causes"].append(
            _cause(key, message, affected=affected,
                   elapsed_s=round(time.monotonic() - started, 3), repro=repro))

    if ref.is_deletion:
        result["notes"].append(
            f"{ref.local_ref}: ref deletion — no candidate code to test; "
            "confirm the deletion is intentional")
        return result

    # 1. Base resolution (offline; blocks with recovery guidance).
    base = resolve_base(repo, ref, integration_base=options.integration_base)
    result["base"] = {"kind": base.kind, "sha": base.sha, "scope": base.scope,
                      "notes": base.notes, "divergent": base.divergent}
    for note in base.notes:
        result["notes"].append(note)
    if base.blocking:
        for message in base.errors:
            key = ("missing-history" if "not present locally" in message
                   else "unknown-integration-base" if "integration base" in message
                   else "base-ambiguous")
            block(key, message,
                  repro=f"git fetch {ref.remote_name or 'origin'}")
        return result

    # 2. Disposable snapshot of the candidate commit: every inspection below
    #    reads the candidate tree, never the live checkout (a dirty tree or an
    #    intact HEAD cannot mask or fake the candidate state).
    try:
        snapshot = create_snapshot(repo, ref.local_sha, workdir)
    except RuntimeError as exc:
        block("snapshot-failed", str(exc),
              repro=f"git rev-parse --verify {ref.local_sha}")
        return result
    result["snapshot"] = str(snapshot)
    try:
        # 3. Static inspection of the candidate as data (trusted side).
        static = _static_checks(snapshot, options.inventory)
        result["static"] = static
        if static.get("workflows") is not None and not static["workflows"]["ok"]:
            for message in static["workflows"]["errors"]:
                block("workflow-invalid", message,
                      repro="python scripts/ci_preflight.py validate-ci")
        if static.get("drift") is not None and not static["drift"]["ok"]:
            block("workflow-drift",
                  "workflow drifted from the reviewed inventory: "
                  + _drift_detail(static["drift"]),
                  repro="python scripts/pre_push_check.py inventory")
        if ref.is_tag:
            tag_name = ref.local_ref.removeprefix("refs/tags/")
            tag_errors = validate_tag_version(snapshot, tag_name)
            result["tag_version"] = {
                "tag": tag_name,
                "ok": not tag_errors,
                "errors": tag_errors,
            }
            if tag_errors:
                block(
                    "release-tag-mismatch",
                    f"{ref.local_ref}: tag/version contract failed: "
                    + "; ".join(tag_errors),
                    repro=(
                        f"git show {ref.local_sha}:pyproject.toml && "
                        f"git show {ref.local_sha}:pedacito/__init__.py && "
                        f"git show {ref.local_sha}:CHANGELOG.md"))
        if result["verdict"] == "block":
            return result

        # 4. Diff classification (read-only): direct push vs PR merge-base.
        changes = classify_diff(repo, base.sha or ref.local_sha, ref.local_sha)
        result["diff"] = {
            "scope": base.scope,
            "base": base.sha,
            "head": ref.local_sha,
            "changed": changes.changed,
            "added": changes.added,
            "modified": changes.modified,
            "deleted": changes.deleted,
            "renamed": [list(pair) for pair in changes.renamed],
        }

        # 4b. Divergent base: block with the merge-base diff above plus
        #     merge/rebase recovery guidance (not a blind fetch).
        if base.divergent:
            remote = ref.remote_name or "origin"
            branch = ref.remote_ref.removeprefix("refs/heads/")
            block("diverged-base",
                  f"{ref.local_ref}: push is non-fast-forward — the remote ref "
                  f"carries commits this push does not; the merge-base diff "
                  f"({(base.sha or '')[:12]}..{ref.local_sha[:12]}, "
                  f"{len(changes.changed)} file(s)) is reported above. "
                  "Recovery: merge or rebase the remote branch, then re-check.",
                  repro=(f"git fetch {remote} && git merge {remote}/{branch}"
                         f"   # or: git rebase {remote}/{branch}"))
            return result

        if options.skip_candidate:
            result["notes"].append("--skip-candidate: static checks only")
            return result

        # 5. Selection (failed discovery blocks; never zero tests).
        commands, disclosures = select_candidate_commands(
            snapshot, changes)
        result["disclosures"] = disclosures
        for disclosure in disclosures:
            if "discovery failed" in disclosure:
                block("discovery-failed", disclosure,
                      repro="python -m pytest --collect-only -q")
        if result["verdict"] == "block":
            return result
        result["planned_commands"] = [list(c["argv"]) for c in commands]

        # 6. Cache lookup (successful deterministic checks only).
        binding = build_binding(repo, ref, base, changes, commands, snapshot)
        key = CacheStore.build_key(binding)
        result["cache_key"] = key
        entry = cache.get(key) if cache is not None else None
        if entry is not None:
            result["source"] = "cache"
            result["checks"] = entry["result"].get("checks", [])
            result["notes"].append(
                "reused a matching successful deterministic result; "
                "failures and timing results are never reused")
            return result

        # 7. Run candidate commands only inside the enforced boundary.
        if commands:
            if not probe.available:
                block("isolation-unavailable",
                      "required isolation is unavailable; candidate execution "
                      "is blocked (fail-safe): " + "; ".join(probe.reasons),
                      repro="python scripts/pre_push_check.py selftest")
                return result
            env = scrubbed_env(workdir / "sandbox-env")
            env["PYTHONPATH"] = str(snapshot)
            spent = 0.0
            for command in commands:
                if spent >= options.budget_s:
                    block("budget-exceeded",
                          f"total check budget ({options.budget_s}s) exhausted; "
                          "remaining coverage is deferred, not dropped",
                          affected=command["name"])
                    break
                outcome = run_isolated(
                    command["argv"], snapshot, timeout_s=options.timeout_s,
                    workdir=workdir, env=env, probe=probe, hide_paths=(repo,),
                    allow_nonempty_sandbox=True)
                outcome["name"] = command["name"]
                result["checks"].append(sanitize_result(outcome))
                spent += outcome.get("elapsed_s", 0.0)
                if not outcome["ok"]:
                    diagnostic = outcome.get("diagnostic") or _first_error_line(
                        outcome.get("stderr", "")) or _first_error_line(
                        outcome.get("stdout", ""))
                    block("candidate-check-failed",
                          f"{command['name']}: {diagnostic or 'failed'}",
                          affected=command["name"],
                          repro=" ".join(_quote(arg) for arg in command["argv"]))
        if result["verdict"] == "block":
            return result

        # 8. Cache the success (deterministic commands only).
        cacheable = all(command.get("cacheable", True) for command in commands)
        if cache is not None and cacheable:
            cache.put(key, binding, {"checks": result["checks"]})
        return result
    finally:
        if not options.keep_snapshots:
            remove_snapshot(snapshot)


def _first_error_line(text: str) -> str:
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped and ("error" in stripped.lower() or "failed" in stripped.lower()
                         or "assert" in stripped.lower()):
            return sanitize_text(stripped, 300)
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return sanitize_text(lines[-1] if lines else "", 300)


def _quote(arg: str) -> str:
    if re.search(r"[\s'\"]", arg):
        return "'" + arg.replace("'", "'\\''") + "'"
    return arg


def revalidate(repo: Path, refs: Sequence[RefUpdate]) -> list[dict[str, Any]]:
    """Re-check outgoing SHAs and bases immediately before allowing a push."""
    findings: list[dict[str, Any]] = []
    for ref in refs:
        if ref.is_deletion:
            continue
        current = rev_parse(repo, ref.local_ref)
        entry = {"local_ref": ref.local_ref, "expected": ref.local_sha,
                 "actual": current, "ok": current == ref.local_sha}
        if not ref.is_new:
            entry["base_ok"] = commit_exists(repo, ref.remote_sha)
            entry["ok"] = entry["ok"] and entry["base_ok"]
        findings.append(entry)
    return findings


def check_refs(repo: str | Path, refs: Sequence[RefUpdate],
               options: CheckOptions | None = None) -> dict[str, Any]:
    """Full pre-push check for every outgoing ref; returns the JSON report."""
    options = options or CheckOptions()
    started = time.monotonic()
    repo = Path(repo).resolve()
    probe = options.probe or probe_isolation()
    cache = CacheStore(options.cache_dir) if options.cache_dir else None
    report: dict[str, Any] = {
        "schema": ENGINE_SCHEMA, "root": str(repo),
        "refs": [], "verdict": "allow", "elapsed_s": 0,
        "isolation": {"mechanism": probe.mechanism,
                      "reasons": list(probe.reasons)},
        "notes": [],
    }
    # Snapshots and sandboxes must live outside the sandbox-hidden prefixes.
    workdir, workdir_created = resolve_workdir(
        options.work_dir, report["notes"], prefix="pedacito-prepush-",
        protected_roots=(repo,))
    try:
        hits = misses = 0
        for ref in refs:
            ref_result = check_one_ref(repo, ref, options, workdir=workdir,
                                       cache=cache, probe=probe)
            report["refs"].append(ref_result)
            if ref_result.get("source") == "cache":
                hits += 1
            else:
                misses += 1
            if ref_result["verdict"] != "allow":
                report["verdict"] = "block"
        # Revalidate immediately before the final verdict.
        findings = revalidate(repo, refs)
        report["revalidation"] = findings
        for finding in findings:
            if not finding["ok"]:
                report["verdict"] = "block"
                report["refs"].append({
                    "local_ref": finding["local_ref"], "verdict": "block",
                    "causes": [_cause(
                        "revalidation-mismatch",
                        f"{finding['local_ref']} moved or its base vanished "
                        f"during the check (expected "
                        f"{finding['expected'][:12]}, actual "
                        f"{(finding['actual'] or 'gone')[:12]}); push "
                        "re-checked against a stale state",
                        repro=f"git rev-parse --verify {finding['local_ref']}")],
                    "checks": [], "notes": [], "disclosures": [],
                    "source": "fresh",
                })
        report["cache"] = {"hits": hits, "misses": misses,
                           "entries": len(cache) if cache else None}
        report["elapsed_s"] = round(time.monotonic() - started, 3)
        report["summary"] = render_summary(report)
        return report
    finally:
        if workdir_created:
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Workflow drift detection
# ---------------------------------------------------------------------------

def detect_workflow_drift(root: str | Path,
                          inventory: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Compare workflow files against the reviewed expected inventory.

    Reports deleted jobs, unexpected jobs, missing/renamed steps, newly
    ignored steps (continue-on-error) and disabled steps (literal
    ``if: false``). Matrix python-version gaps are reported for the test job.
    """
    inventory = inventory or EXPECTED_WORKFLOW_INVENTORY
    root = Path(root)
    report: dict[str, Any] = {"ok": True, "missing_jobs": [], "extra_jobs": [],
                              "missing_steps": {}, "missing_steps_flat": [],
                              "ignored_steps": [], "disabled_steps": [],
                              "matrix_gaps": [], "errors": []}
    workflow_rel = inventory.get("workflow", ci_preflight.CI_WORKFLOW)
    path = root / workflow_rel
    if not path.is_file():
        report["ok"] = False
        report["errors"].append(f"{workflow_rel}: missing")
        return report
    try:
        data = ci_preflight.load_workflow(path)
    except ci_preflight.WorkflowError as exc:
        report["ok"] = False
        report["errors"].append(f"{workflow_rel}: {exc}")
        return report
    jobs = data.get("jobs") or {}
    expected_jobs = inventory.get("jobs") or {}
    for job in sorted(set(expected_jobs) - set(jobs)):
        report["missing_jobs"].append(job)
    for job in sorted(set(jobs) - set(expected_jobs)):
        report["extra_jobs"].append(job)
    for job, expected in expected_jobs.items():
        if job not in jobs:
            continue
        observed_steps = [step.get("name") for step in jobs[job].get("steps", [])
                          if isinstance(step, dict) and step.get("name")]
        expected_steps = expected.get("steps", [])
        missing = [name for name in expected_steps if name not in observed_steps]
        if missing:
            report["missing_steps"][job] = missing
            report["missing_steps_flat"].extend(f"{job}:{name}" for name in missing)
        expected_ignored = set(expected.get("ignored_steps", []))
        for step in jobs[job].get("steps", []):
            if not isinstance(step, dict):
                continue
            name = step.get("name")
            qualified = f"{job}:{name}"
            if name in expected_ignored or qualified in expected_ignored:
                continue
            if step.get("continue-on-error"):
                report["ignored_steps"].append(qualified)
            condition = str(step.get("if", "")).strip().lower()
            if condition == "false":
                report["disabled_steps"].append(qualified)
    expected_versions = (expected_jobs.get("test") or {}).get("python_versions")
    if expected_versions and "test" in jobs:
        observed: set[str] = set()
        matrix = jobs["test"].get("strategy", {}).get("matrix", {}) or {}
        versions = matrix.get("python-version") or []
        observed.update(str(v).strip('"') for v in versions
                        if isinstance(v, (str, int, float)))
        for include in matrix.get("include", []) or []:
            if isinstance(include, dict) and include.get("python-version"):
                observed.add(str(include["python-version"]).strip('"'))
        gaps = [v for v in expected_versions if v not in observed]
        if gaps:
            report["matrix_gaps"] = gaps
    if workflow_rel == ci_preflight.RELEASE_WORKFLOW:
        report["errors"].extend(ci_preflight.validate_release_workflow_data(
            data, rel=workflow_rel))

    # Additional reviewed workflows (release.yml): job/step drift plus the
    # release-specific integrity invariants.
    additional = inventory.get("additional_workflows") or {}
    for rel, expected in additional.items():
        path = root / rel
        if not path.is_file():
            report["errors"].append(f"{rel}: missing")
            continue
        try:
            data = ci_preflight.load_workflow(path)
        except ci_preflight.WorkflowError as exc:
            report["errors"].append(f"{rel}: {exc}")
            continue
        jobs = data.get("jobs") or {}
        expected_jobs = expected.get("jobs") or {}
        for job in sorted(set(expected_jobs) - set(jobs)):
            report["missing_jobs"].append(job)
        for job in sorted(set(jobs) - set(expected_jobs)):
            report["extra_jobs"].append(job)
        for job, job_expected in expected_jobs.items():
            if job not in jobs:
                continue
            observed_steps = [
                step.get("name") for step in jobs[job].get("steps", [])
                if isinstance(step, dict) and step.get("name")
            ]
            missing = [name for name in job_expected.get("steps", [])
                       if name not in observed_steps]
            if missing:
                report["missing_steps"][job] = missing
                report["missing_steps_flat"].extend(
                    f"{job}:{name}" for name in missing)
            expected_ignored = set(job_expected.get("ignored_steps", []))
            for step in jobs[job].get("steps", []):
                if not isinstance(step, dict):
                    continue
                name = step.get("name")
                qualified = f"{job}:{name}"
                if name in expected_ignored or qualified in expected_ignored:
                    continue
                if step.get("continue-on-error"):
                    report["ignored_steps"].append(qualified)
                condition = str(step.get("if", "")).strip().lower()
                if condition == "false":
                    report["disabled_steps"].append(qualified)
        if expected.get("enforce_release_invariants", True):
            inv_errors = ci_preflight.validate_release_workflow_data(
                data, rel=rel)
            report["errors"].extend(inv_errors)

    report["ok"] = not (report["missing_jobs"] or report["extra_jobs"]
                        or report["missing_steps_flat"] or report["ignored_steps"]
                        or report["disabled_steps"] or report["matrix_gaps"]
                        or report["errors"])
    return report


# ---------------------------------------------------------------------------
# Release-merge rehearsal
# ---------------------------------------------------------------------------

def default_prereq_probe(module: str) -> bool:
    """Trusted-side check that a tool module is importable (no installs)."""
    try:
        import importlib.util
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def find_interpreters() -> list[str]:
    """Supported interpreters present on this machine (compatibility probes)."""
    found: list[str] = []
    for version in ("3.11", "3.12", "3.13", "3.14"):
        for name in (f"python{version}", "python3"):
            path = shutil.which(name)
            if not path:
                continue
            proc = subprocess.run([path, "--version"], capture_output=True,
                                  text=True, timeout=15, check=False)
            if proc.returncode == 0 and version in (proc.stdout + proc.stderr):
                if path not in found:
                    found.append(path)
                break
    return found


RELEASE_REHEARSAL_ITEMS: list[dict[str, Any]] = [
    {"id": "full-tree-ruff", "kind": "sandbox", "required": True,
     "prereq": "ruff",
     "argv": [sys.executable, "-m", "ruff", "check", "pedacito/", "tests/", "scripts/"]},
    {"id": "workflow-validation", "kind": "static", "required": True},
    {"id": "shard-manifest", "kind": "static", "required": True},
    {"id": "workflow-drift", "kind": "static", "required": True},
    {"id": "quality-gates-full", "kind": "sandbox", "required": True,
     "prereq": "pytest",
     "argv": [sys.executable, "scripts/quality_gate.py", "--all", "--multiplier", "2.0"]},
    {"id": "compatibility-probes", "kind": "sandbox", "required": True,
     "prereq": "pytest"},
    {"id": "clean-dist-build", "kind": "sandbox", "required": True,
     "prereq": ("build", "setuptools"),
     "argv": [sys.executable, "-m", "build", "--no-isolation"]},
    {"id": "twine-check", "kind": "sandbox", "required": True,
     "prereq": "twine",
     "argv": [sys.executable, "-m", "twine", "check", "dist/*"]},
    {"id": "wheel-assets", "kind": "sandbox", "required": True,
     "prereq": (),
     "argv": [sys.executable, "scripts/ci_preflight.py", "wheel",
              "--dist", "dist"]},
    {"id": "manifest-verify", "kind": "sandbox", "required": True,
     "prereq": (),
     "argv": [sys.executable, "scripts/evidence_validator.py", "manifest",
              "verify", "--manifest", "dist/artifact-manifest.json",
              "--dist", "dist"],
     "record_argv": [sys.executable, "scripts/evidence_validator.py",
                     "manifest", "record", "--dist", "dist", "--repo", ".",
                     "--immutable", "--out", "dist/artifact-manifest.json"]},
    {"id": "release-hygiene", "kind": "sandbox", "required": True,
     "prereq": "pytest",
     "argv": [sys.executable, "-m", "pytest", "-q",
              "tests/test_release_hygiene.py",
              "tests/test_v080_release_hygiene.py",
              "tests/test_release_integrity_workflow.py"]},
    {"id": "wheel-smoke-isolated", "kind": "sandbox", "required": True,
     "prereq": "pip"},
    {"id": "full-pytest-final-gate", "kind": "deferred", "required": False,
     "note": "reserved for the final release gate; reuse matching final-gate "
             "evidence instead of rerunning per work package"},
    {"id": "github-matrix", "kind": "remote-pending", "required": False,
     "note": "mandatory on the pushed SHA; runs only after the push"},
    {"id": "pip-audit", "kind": "remote-pending", "required": False,
     "note": "needs network and explicit authorization; freshness recorded "
             "separately, never cached"},
]


def build_rehearsal_plan(root: str | Path, merge_sha: str | None = None,
                         *, probes: Callable[[str], bool] | None = None,
                         inventory: Mapping[str, Any] | None = None,
                         options: CheckOptions | None = None) -> dict[str, Any]:
    """Build the release-merge rehearsal plan for an intended merge commit.

    A missing required local prerequisite blocks the rehearsal; genuinely
    remote-only checks are listed as pending. Plan building never executes
    candidate code.
    """
    probes = probes or default_prereq_probe
    options = options or CheckOptions()
    root = Path(root).resolve()
    plan: dict[str, Any] = {
        "schema": ENGINE_SCHEMA, "root": str(root), "merge_sha": merge_sha,
        "items": [], "blocked": False, "pending_remote": [], "notes": [],
    }
    if not merge_sha:
        plan["notes"].append(
            "no merge SHA given: the rehearsal requires the intended local "
            "merge commit (git merge --no-ff <release-branch>, then pass its "
            "SHA with --merge-sha)")
        plan["blocked"] = True
    if merge_sha:
        if not commit_exists(root, merge_sha):
            plan["notes"].append(
                f"merge SHA {merge_sha[:12]} is not present locally; create the "
                "intended merge first (git merge --no-ff <release-branch>)")
            plan["blocked"] = True
        else:
            parents = git(root, "rev-list", "--parents", "-n", "1", merge_sha)
            parent_count = len(parents.stdout.split()) - 1 if parents.returncode == 0 else 0
            if parent_count < 2:
                plan["notes"].append(
                    f"{merge_sha[:12]} is not a merge commit; rehearsing a "
                    "single-commit tip (release merges are expected)")
            if parent_count >= 1:
                try:
                    changes = classify_diff(root, f"{merge_sha}^1", merge_sha)
                    plan["changed_vs_first_parent"] = changes.changed
                except RuntimeError as exc:
                    plan["notes"].append(f"merge diff unavailable: {exc}")
    probe_result = probe_isolation() if options.probe is None else options.probe
    if not probe_result.available:
        plan["notes"].append(
            "isolation unavailable: sandboxed rehearsal items are blocked "
            "('python scripts/pre_push_check.py selftest')")
    for item in RELEASE_REHEARSAL_ITEMS:
        entry = dict(item)
        if entry["kind"] == "sandbox":
            raw_prereq = entry.get("prereq", ())
            required_modules = (
                (raw_prereq,) if isinstance(raw_prereq, str) and raw_prereq
                else tuple(raw_prereq or ()))
            missing_prereqs = [mod for mod in required_modules
                               if not probes(mod)]
            if not probe_result.available:
                entry["status"] = "blocked-isolation"
            elif missing_prereqs:
                entry["status"] = "blocked-missing-prereq"
                entry["prereq_missing"] = (
                    missing_prereqs[0] if len(missing_prereqs) == 1
                    else missing_prereqs)
            else:
                entry["status"] = "ready"
            if entry["required"] and entry["status"].startswith("blocked"):
                plan["blocked"] = True
        elif entry["kind"] == "static":
            entry["status"] = "ready"
        elif entry["kind"] == "remote-pending":
            entry["status"] = "pending-remote"
            plan["pending_remote"].append(entry["id"])
        else:
            entry["status"] = "deferred"
        plan["items"].append(entry)
    plan["interpreters"] = find_interpreters()
    return plan


def run_rehearsal(plan: Mapping[str, Any], root: str | Path,
                  options: CheckOptions | None = None) -> dict[str, Any]:
    """Execute the ready static and sandboxed rehearsal items.

    Static items run trusted-side (read-only); sandboxed items run only
    inside the enforced boundary on a disposable snapshot of the merge SHA.
    """
    options = options or CheckOptions()
    root = Path(root).resolve()
    probe = options.probe or probe_isolation()
    executed: list[dict[str, Any]] = []
    ok = not plan.get("blocked", False)
    snapshot: Path | None = None
    workdir, workdir_created = resolve_workdir(
        options.work_dir, prefix="pedacito-rehearse-",
        protected_roots=(root,))
    merge_sha = plan.get("merge_sha")
    try:
        if merge_sha and commit_exists(root, merge_sha):
            snapshot = create_snapshot(root, merge_sha, workdir)
        # Static items inspect the candidate (merge) tree, never the live
        # checkout, when a snapshot of the merge SHA exists.
        inspect_root = snapshot if snapshot is not None else root
        for item in plan.get("items", []):
            if item.get("status") != "ready":
                continue
            started = time.monotonic()
            entry = {"id": item["id"], "kind": item["kind"]}
            if item["kind"] == "static":
                if item["id"] == "workflow-validation":
                    outcome = {"ok": ci_preflight.validate_workflows(
                        inspect_root)["ok"], "detail": ""}
                elif item["id"] == "shard-manifest":
                    manifest = ci_preflight.shard_manifest(inspect_root)
                    outcome = {"ok": manifest["ok"],
                               "detail": "; ".join(manifest["errors"])}
                elif item["id"] == "workflow-drift":
                    drift = detect_workflow_drift(inspect_root,
                                                  options.inventory)
                    outcome = {"ok": drift["ok"], "detail": json.dumps(
                        {k: v for k, v in drift.items() if v and k != "ok"},
                        default=str)}
                else:
                    outcome = {"ok": False, "detail": "unknown static item"}
            else:
                if snapshot is None:
                    outcome = {"ok": False,
                               "detail": "no snapshot of the merge SHA"}
                elif item["id"] == "compatibility-probes":
                    outcome = _run_compatibility_probes(snapshot, probe,
                                                        options, workdir,
                                                        hide_paths=(root,))
                elif item["id"] == "manifest-verify":
                    outcome = _run_manifest_verify(
                        snapshot, workdir, probe, options,
                        merge_sha=merge_sha, hide_paths=(root,))
                elif item["id"] == "wheel-smoke-isolated":
                    outcome = _run_wheel_smoke(snapshot, workdir, probe, options,
                                               hide_paths=(root,))
                else:
                    argv = _expand_argv(item.get("argv", []), snapshot)
                    env = scrubbed_env(workdir / "sandbox-env")
                    env["PYTHONPATH"] = str(snapshot)
                    outcome = run_isolated(argv, snapshot,
                                           workdir=workdir,
                                           timeout_s=options.timeout_s,
                                           env=env, probe=probe,
                                           hide_paths=(root,),
                                           allow_nonempty_sandbox=True)
            entry.update(outcome)
            entry["elapsed_s"] = round(time.monotonic() - started, 3)
            entry = sanitize_result(entry)
            executed.append(entry)
            if item.get("required") and not outcome.get("ok"):
                ok = False
        return {"schema": ENGINE_SCHEMA, "ok": ok, "executed": executed,
                "pending_remote": plan.get("pending_remote", []),
                "notes": plan.get("notes", [])}
    finally:
        if snapshot is not None and not options.keep_snapshots:
            remove_snapshot(snapshot)
        if workdir_created:
            shutil.rmtree(workdir, ignore_errors=True)


def _expand_argv(argv: Sequence[str], snapshot: Path) -> list[str]:
    """Expand shell-style glob arguments against the snapshot directory."""
    import glob as globlib
    expanded: list[str] = []
    for arg in argv:
        if "*" in arg or "?" in arg:
            matches = sorted(globlib.glob(str(snapshot / arg)))
            expanded.extend(matches if matches else [arg])
        else:
            expanded.append(arg)
    return expanded


def _run_manifest_verify(snapshot: Path, workdir: Path,
                         probe: IsolationProbe, options: CheckOptions,
                         *, merge_sha: str | None = None,
                         hide_paths: Sequence[str | Path] = ()
                         ) -> dict[str, Any]:
    """Record the once-built dist manifest and verify exact bytes +
    independent sdist validation inside the rehearsal sandbox."""
    commit = merge_sha
    if not commit or not re.fullmatch(r"[0-9a-f]{40}", commit):
        proc = git(snapshot, "rev-parse", "HEAD")
        commit = proc.stdout.strip() if proc.returncode == 0 else ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        return {"ok": False, "detail": "no 40-hex commit available for manifest"}
    env = scrubbed_env(workdir / "sandbox-env")
    env["PYTHONPATH"] = str(snapshot)
    record_argv = [
        sys.executable, "scripts/evidence_validator.py", "manifest", "record",
        "--dist", "dist", "--repo", ".", "--commit", commit, "--immutable",
        "--out", "dist/artifact-manifest.json",
    ]
    record = run_isolated(
        record_argv, snapshot, workdir=workdir,
        timeout_s=options.timeout_s, env=env, probe=probe,
        hide_paths=hide_paths, allow_nonempty_sandbox=True)
    if not record.get("ok"):
        record["id_detail"] = "manifest record failed"
        return record
    verify_argv = [
        sys.executable, "scripts/evidence_validator.py", "manifest", "verify",
        "--manifest", "dist/artifact-manifest.json", "--dist", "dist",
    ]
    verify = run_isolated(
        verify_argv, snapshot, workdir=workdir,
        timeout_s=options.timeout_s, env=env, probe=probe,
        hide_paths=hide_paths, allow_nonempty_sandbox=True)
    verify["record_ok"] = True
    return verify


def _run_wheel_smoke(snapshot: Path, workdir: Path, probe: IsolationProbe,
                     options: CheckOptions,
                     *, hide_paths: Sequence[str | Path] = ()) -> dict[str, Any]:
    """Install the freshly built wheel into an isolated target (no deps, no
    network) and prove the installed package imports outside the checkout."""
    wheels = sorted((snapshot / "dist").glob("*.whl")) if (snapshot / "dist").is_dir() else []
    if not wheels:
        return {"ok": False, "detail": "no wheel found in dist/ (build first)"}
    target = workdir / "wheel-target"
    shutil.rmtree(target, ignore_errors=True)
    install = run_isolated(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--quiet",
         "--target", str(target), str(wheels[0])],
        workdir, workdir=workdir, timeout_s=options.timeout_s,
        env=scrubbed_env(workdir / "sandbox-env"), probe=probe,
        hide_paths=hide_paths, allow_nonempty_sandbox=True)
    if not install["ok"]:
        return install
    smoke = run_isolated(
        [sys.executable, "-c",
         "import pedacito; print(pedacito.__version__)"],
        workdir, workdir=workdir, timeout_s=60,
        env=scrubbed_env(workdir / "sandbox-env",
                         extra={"PYTHONPATH": str(target)}),
        probe=probe, hide_paths=hide_paths, allow_nonempty_sandbox=True)
    smoke["wheel"] = wheels[0].name
    return smoke


def _run_compatibility_probes(snapshot: Path, probe: IsolationProbe,
                              options: CheckOptions,
                              workdir: Path,
                              *, hide_paths: Sequence[str | Path] = ()
                              ) -> dict[str, Any]:
    """Tiny import probe on each available supported interpreter.

    The scrubbed sandbox environment lives under ``workdir`` (never inside
    the snapshot) so sandbox home/config/cache/tmp cannot dirty the candidate
    tree before the distribution build.
    """
    probe_code = ("import sys; sys.path.insert(0, %r); "
                  "import pedacito; print(pedacito.__version__)")
    results = []
    ok = True
    for interpreter in find_interpreters():
        argv = [interpreter, "-c", probe_code % str(snapshot)]
        outcome = run_isolated(argv, snapshot, workdir=workdir, timeout_s=60,
                               env=scrubbed_env(workdir / "sandbox-env"),
                               probe=probe, hide_paths=hide_paths,
                               allow_nonempty_sandbox=True)
        outcome["interpreter"] = interpreter
        results.append(sanitize_result(outcome))
        ok = ok and outcome["ok"]
    return {"ok": ok, "detail": json.dumps(results, default=str)}


# ---------------------------------------------------------------------------
# Chained hook template (never installed by this module)
# ---------------------------------------------------------------------------

HOOK_TEMPLATE = """#!/bin/sh
# Pedacito pre-push hook (WP-9622) — generated by:
#   python scripts/pre_push_check.py hook-template
#
# Owner opt-in, per repository:
#   1. If a pre-push hook already exists, move it aside first:
#        mv .git/hooks/pre-push .git/hooks/pre-push.local
#      (in linked worktrees use the common git dir from
#       `git rev-parse --git-common-dir`)
#   2. Save this script as <git-dir>/hooks/pre-push and chmod +x it.
#
# The chained hook forwards the original ref input byte-intact to the previous
# hook (if any) and then to the Pedacito check; the push is blocked if either
# one fails. This file is never installed automatically.
set -u
gitdir=$(git rev-parse --git-common-dir 2>/dev/null) || exit 2
case "$gitdir" in
  /*) : ;;
  *) gitdir="$(pwd)/$gitdir" ;;
esac
input_file=$(mktemp) || exit 2
trap 'rm -f "$input_file"' EXIT
cat > "$input_file"
rc=0
prev="$gitdir/hooks/pre-push.local"
if [ -x "$prev" ]; then
  "$prev" "$@" < "$input_file" || rc=1
fi
__PYTHON__ __ENGINE__ check --stdin-file "$input_file" --remote-name "${1:-}" --remote-url "${2:-}" || rc=1
exit $rc
"""


def hook_template(engine_path: str | None = None,
                  python: str | None = None) -> str:
    """Render the chained hook; embedded paths are shell-quoted."""
    return (HOOK_TEMPLATE
            .replace("__PYTHON__", shlex.quote(python or sys.executable))
            .replace("__ENGINE__", shlex.quote(
                str(engine_path or Path(__file__).resolve()))))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _add_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", default=".",
                        help="repository to inspect (default: current directory)")


def _add_common(parser: argparse.ArgumentParser) -> None:
    _add_root(parser)
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    parser.add_argument("--cache-dir", default=None,
                        help="directory for the deterministic result cache")
    parser.add_argument("--work-dir", default=None,
                        help="directory for disposable snapshots (default: temp)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S,
                        help="per-command timeout seconds")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET_S,
                        help="total check budget seconds")
    parser.add_argument("--inventory", default=None,
                        help="expected workflow inventory JSON file")


def _load_inventory(path: str | None) -> Mapping[str, Any] | None:
    if not path:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("inventory must be a JSON object")
    return data


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser(
        "check", help="check outgoing refs (pre-push stdin or --ref args)")
    _add_common(check)
    check.add_argument("--stdin", action="store_true",
                       help="read pre-push ref lines from stdin")
    check.add_argument("--stdin-file", default=None,
                       help="read pre-push ref lines from a file")
    check.add_argument("--ref", action="append", default=[],
                       metavar="LOCAL_REF LOCAL_SHA REMOTE_REF REMOTE_SHA",
                       help="explicit ref update (repeatable)")
    check.add_argument("--remote-name", default=None)
    check.add_argument("--remote-url", default=None)
    check.add_argument("--integration-base", default=None,
                       help="verified integration base SHA for new branches")
    check.add_argument("--skip-candidate", action="store_true",
                       help="static checks only; never run candidate code")

    sub.add_parser("selftest", help="verify the isolation boundary")

    inventory = sub.add_parser(
        "inventory", help="detect workflow drift against the expected inventory")
    _add_root(inventory)
    inventory.add_argument("--json", action="store_true")
    inventory.add_argument("--inventory", default=None)

    rehearse = sub.add_parser(
        "rehearse", help="release-merge rehearsal plan (and optional run)")
    _add_common(rehearse)
    rehearse.add_argument("--merge-sha", default=None,
                          help="the intended local merge commit")
    rehearse.add_argument("--plan-only", action="store_true",
                          help="build the plan without executing anything")

    hook = sub.add_parser(
        "hook-template", help="print a chained pre-push hook (does not install)")
    hook.add_argument("--engine", default=str(Path(__file__).resolve()))
    hook.add_argument("--python", default=sys.executable)
    return parser


def _parse_ref_args(refs: Sequence[str], remote_name: str | None,
                    remote_url: str | None) -> list[RefUpdate]:
    parsed: list[RefUpdate] = []
    for raw in refs:
        parts = raw.split()
        if len(parts) != 4:
            raise ValueError(
                f"--ref expects 4 fields (local_ref local_sha remote_ref "
                f"remote_sha), got {len(parts)}: {raw!r}")
        parsed.append(RefUpdate(*parts, remote_name=remote_name,
                                remote_url=remote_url))
    return parsed


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        inventory = _load_inventory(getattr(args, "inventory", None))
    except (OSError, ValueError) as exc:
        print(f"error: inventory: {exc}", file=sys.stderr)
        return 2

    if args.command == "hook-template":
        print(hook_template(engine_path=args.engine, python=args.python))
        return 0

    if args.command == "selftest":
        outcome = selftest()
        print(json.dumps(outcome, indent=2, ensure_ascii=False, default=str))
        return 0 if outcome["ok"] else 1

    if args.command == "inventory":
        drift = detect_workflow_drift(args.root, inventory)
        if args.json:
            print(json.dumps(drift, indent=2, ensure_ascii=False, default=str))
        else:
            print("workflow drift: " + ("none detected" if drift["ok"]
                                        else "DETECTED"))
            for key in ("missing_jobs", "extra_jobs", "missing_steps_flat",
                        "ignored_steps", "disabled_steps", "matrix_gaps", "errors"):
                for item in drift.get(key, []):
                    print(f"  {key}: {item}")
        return 0 if drift["ok"] else 1

    if args.command == "rehearse":
        options = CheckOptions(
            timeout_s=args.timeout, budget_s=args.budget,
            cache_dir=args.cache_dir, work_dir=args.work_dir,
            inventory=inventory)
        plan = build_rehearsal_plan(args.root, args.merge_sha,
                                    inventory=inventory, options=options)
        if args.plan_only:
            report = {"schema": ENGINE_SCHEMA, "plan": plan}
        else:
            try:
                report = {"schema": ENGINE_SCHEMA, "plan": plan,
                          "run": run_rehearsal(plan, args.root, options)}
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        else:
            print(f"rehearsal plan: {'BLOCKED' if plan['blocked'] else 'ready'}")
            for item in plan["items"]:
                print(f"  [{item['status']}] {item['id']} ({item['kind']})")
            for note in plan["notes"]:
                print(f"  note: {note}")
            run = report.get("run")
            if run:
                print(f"rehearsal run: {'PASS' if run['ok'] else 'FAIL'}")
                for entry in run["executed"]:
                    print(f"  [{'ok' if entry.get('ok') else 'FAIL'}] {entry['id']}")
        blocked = plan["blocked"] or not report.get("run", {"ok": True})["ok"]
        return 1 if blocked else 0

    if args.command == "check":
        refs: list[RefUpdate] = []
        try:
            if args.stdin:
                refs.extend(parse_pre_push_stdin(sys.stdin.read()))
            if args.stdin_file:
                refs.extend(parse_pre_push_stdin(
                    Path(args.stdin_file).read_text(encoding="utf-8")))
            refs.extend(_parse_ref_args(args.ref, args.remote_name, args.remote_url))
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not refs:
            print("error: no refs given (use --stdin, --stdin-file or --ref)",
                  file=sys.stderr)
            return 2
        # Attach remote name/url to refs parsed from stdin as well.
        refs = [RefUpdate(r.local_ref, r.local_sha, r.remote_ref, r.remote_sha,
                          remote_name=args.remote_name, remote_url=args.remote_url)
                for r in refs]
        options = CheckOptions(
            timeout_s=args.timeout, budget_s=args.budget,
            cache_dir=args.cache_dir, work_dir=args.work_dir,
            inventory=inventory, integration_base=args.integration_base,
            skip_candidate=args.skip_candidate)
        try:
            report = check_refs(args.root, refs, options)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        else:
            for line in report["summary"]:
                print(line)
        return 0 if report["verdict"] == "allow" else 1

    return 2


if __name__ == "__main__":
    sys.exit(main())