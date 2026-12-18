"""WP-9501 slice 01d: frozen v0.9.4 development tasks and local comparison manifest.

This module freezes the *development* benchmark/eval tasks shipped in the
v0.9.4 source tree and describes one matched, local-only comparison protocol
for Pi, OpenCode, Aider and the frozen Pedacito baseline.

Hard rules enforced here:

* Only development fixtures are frozen. The independent v0.9.8 unseen
  holdout is protected: it is never read, listed or embedded in a manifest.
* Every comparison endpoint must be loopback (or an explicitly requested
  private LAN endpoint). Public/hosted endpoints raise
  :class:`LocalOnlyViolation`; there is no silent hosted fallback.
* Probe helpers only read local metadata (PATH lookup and an offline
  ``--version`` call). Missing or incompatible comparators are reported as
  ``BLOCKED_UNAVAILABLE`` / ``BLOCKED_INCOMPATIBLE`` rather than skipped or
  replaced by hosted inference.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import platform
import random
import shutil
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
WORK_PACKAGE = "WP-9501"
SLICE = "01d"

FROZEN_BASE_COMMIT = "61d5983e2b2b29aac5eda21be96c09c299807f28"
FROZEN_BASE_BRANCH = "main"
FROZEN_BASE_VERSION = "0.9.4"
DEFAULT_SEED = 20260903
DEFAULT_REPETITIONS = 3
DEFAULT_CONTEXTS = (8192, 16384)
DEFAULT_TIMEOUT_S = 180
DEFAULT_RETRY_CAP = 2

COMPARATOR_HARNESSES = ("pi", "opencode", "aider")
PROTECTED_UNSEEN_RELEASE = "0.9.8"
DEVELOPMENT_SUITES = (
    "benchmark_build",
    "language_rubric",
    "noisy_workspace",
    "eval_fixture",
)
GRADER_SOURCES = (
    "pedacito/benchmarks.py",
    "pedacito/evalrun.py",
    "pedacito/leaderboard.py",
)
PUBLISHED_V094_WHEEL = "pedacito-0.9.4-py3-none-any.whl"
PUBLISHED_V094_WHEEL_SHA256 = (
    "558e6103038b8ff91dbcaa578d5e6db4b18b66c7c63476b1d48f6072e39bf46e"
)
VALID_COMPARATOR_STATUSES = frozenset({
    "READY",
    "BLOCKED_UNAVAILABLE",
    "BLOCKED_INCOMPATIBLE",
    "BLOCKED_HOSTED_ONLY",
    "PENDING_VERIFIED_WHEEL",
})


class LocalOnlyViolation(ValueError):
    """Raised when a comparison would contact a non-local/hosted endpoint."""


# --------------------------------------------------------------------------- #
# Canonical digests
# --------------------------------------------------------------------------- #

def _canonical_bytes(payload) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def sha256_json(payload) -> str:
    """Stable SHA-256 of a JSON-serialisable value."""
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str, *, chunk_size: int = 1024 * 1024) -> str:
    """Streaming SHA-256 of a local file (used for weight/model hashes)."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# Local-only endpoint guard
# --------------------------------------------------------------------------- #

def _is_local_host(host: str, *, allow_lan: bool) -> bool:
    host = (host or "").strip().lower().strip("[]")
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain", "::1"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_loopback:
            return True
        return bool(allow_lan and addr.is_private)
    except ValueError:
        pass
    if host.endswith((".local", ".lan", ".internal", ".home.arpa")):
        return bool(allow_lan)
    return False


def validate_local_endpoint(url: str, *, allow_lan: bool = False) -> str:
    """Return the normalised endpoint or raise :class:`LocalOnlyViolation`.

    Loopback HTTP(S) is always allowed. RFC1918/private LAN and ``*.local``
    hosts require ``allow_lan=True``. Public/hosted or credential-bearing
    URLs are refused so a comparison cannot silently fall back to hosted
    inference.
    """
    raw = str(url or "").strip()
    if not raw:
        raise LocalOnlyViolation("empty comparison endpoint is not allowed")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        raise LocalOnlyViolation(
            f"comparison endpoint must be http(s), got {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise LocalOnlyViolation("credentials in comparison endpoint are refused")
    host = parsed.hostname or ""
    if not _is_local_host(host, allow_lan=allow_lan):
        scope = "loopback or private LAN" if allow_lan else "loopback"
        raise LocalOnlyViolation(
            f"hosted/public endpoint {raw!r} refused; local comparison requires "
            f"{scope} inference and never falls back to hosted providers")
    return raw.rstrip("/")


def is_local_endpoint(url: str, *, allow_lan: bool = False) -> bool:
    try:
        validate_local_endpoint(url, allow_lan=allow_lan)
        return True
    except LocalOnlyViolation:
        return False


# --------------------------------------------------------------------------- #
# Frozen v0.9.4 development tasks (unseen v0.9.8 holdout excluded)
# --------------------------------------------------------------------------- #

def _freeze_benchmark_build_tasks() -> list[dict]:
    from . import benchmarks

    items = []
    for bench in benchmarks.BENCHMARKS.values():
        rubric = [
            {"id": c.id, "description": c.description, "body": c.body}
            for c in bench.rubric
        ]
        payload = {
            "id": bench.id,
            "title": bench.title,
            "category": bench.category,
            "description": bench.description,
            "what_it_tests": bench.what_it_tests,
            "task": bench.task,
            "rubric": rubric,
            "deliverables": list(bench.deliverables),
            "manual": bench.manual,
        }
        items.append({
            "id": bench.id,
            "suite": "benchmark_build",
            "title": bench.title,
            "category": bench.category,
            "kind": "build",
            "language": "multi",
            "prompt": bench.task,
            "fixture_files": [],
            "fixture_sha256": sha256_json({"files": {}}),
            "graders": ["benchmarks.run_holdout", "benchmarks.run_model_tests"],
            "grader_sha256": sha256_json(rubric),
            "task_sha256": sha256_json(payload),
            "protected_holdout": False,
        })
    return items


def _freeze_language_rubric_tasks() -> list[dict]:
    from . import benchmarks

    items = []
    for rubric_task in benchmarks.language_rubrics():
        payload = {
            "id": rubric_task.id,
            "language": rubric_task.language,
            "title": rubric_task.title,
            "description": rubric_task.description,
            "checks": list(rubric_task.checks),
            "task": rubric_task.task,
            "fixture": rubric_task.fixture,
            "expect": rubric_task.expect,
            "gold_files": list(rubric_task.gold_files),
            "kind": rubric_task.kind,
            "answer_has": list(rubric_task.answer_has),
            "answer_lacks": list(rubric_task.answer_lacks),
            "test_cmd": rubric_task.test_cmd,
        }
        items.append({
            "id": rubric_task.id,
            "suite": "language_rubric",
            "title": rubric_task.title,
            "category": rubric_task.description,
            "kind": rubric_task.kind,
            "language": rubric_task.language,
            "prompt": rubric_task.task,
            "fixture_files": sorted(rubric_task.fixture),
            "fixture_sha256": sha256_json(rubric_task.fixture),
            "graders": ["benchmarks.run_rubric_task"],
            "grader_sha256": sha256_json({
                "checks": list(rubric_task.checks),
                "expect": rubric_task.expect,
                "answer_has": list(rubric_task.answer_has),
                "answer_lacks": list(rubric_task.answer_lacks),
                "test_cmd": rubric_task.test_cmd,
            }),
            "task_sha256": sha256_json(payload),
            "protected_holdout": False,
        })
    return items


def _freeze_noisy_workspace_tasks() -> list[dict]:
    from . import benchmarks

    items = []
    for task in benchmarks.NOISY_WORKSPACE_TASKS:
        payload = {
            "id": task.id,
            "title": task.title,
            "prompt": task.prompt,
            "fixture": task.fixture,
            "gold_files": list(task.gold_files),
            "kind": task.kind,
            "expect": task.expect,
            "forbid": task.forbid,
            "answer_has": list(task.answer_has),
            "answer_lacks": list(task.answer_lacks),
            "test_cmd": task.test_cmd,
            "checks": list(task.checks),
        }
        items.append({
            "id": task.id,
            "suite": "noisy_workspace",
            "title": task.title,
            "category": "noisy-workspace retrieval",
            "kind": task.kind,
            "language": "multi",
            "prompt": task.prompt,
            "fixture_files": sorted(task.fixture),
            "fixture_sha256": sha256_json(task.fixture),
            "graders": ["benchmarks.run_rubric_task"],
            "grader_sha256": sha256_json({
                "checks": list(task.checks),
                "expect": task.expect,
                "forbid": task.forbid,
                "answer_has": list(task.answer_has),
                "answer_lacks": list(task.answer_lacks),
                "test_cmd": task.test_cmd,
            }),
            "task_sha256": sha256_json(payload),
            "protected_holdout": False,
        })
    return items


def _effective_eval_fixture(fixture_name: str, task) -> dict:
    from . import evalrun

    files = dict(evalrun.FIXTURES[fixture_name])
    default_test = getattr(evalrun, "_PY_SHOP_TAX_DEFAULT_TEST", None)
    if (fixture_name == "pyshop" and "tests/test_tax.py" in files
            and default_test is not None
            and getattr(task, "id", "") != "py-tax-rate-config"):
        files["tests/test_tax.py"] = default_test
    return files


def _freeze_eval_fixture_tasks() -> list[dict]:
    from . import evalrun

    items = []
    for task in evalrun.TASKS:
        files = _effective_eval_fixture(task.fixture, task)
        payload = {
            "id": task.id,
            "fixture": task.fixture,
            "files": files,
            "prompt": task.prompt,
            "gold_files": list(task.gold_files),
            "kind": task.kind,
            "expect": task.expect,
            "forbid": task.forbid,
            "answer_has": list(task.answer_has),
            "answer_lacks": list(task.answer_lacks),
            "test_cmd": task.test_cmd,
            "injection": bool(task.injection),
            "hard": bool(task.hard),
            "verify_tests": bool(task.verify_tests),
            "grader_dir": task.grader_dir,
        }
        items.append({
            "id": task.id,
            "suite": "eval_fixture",
            "title": task.prompt[:120],
            "category": task.fixture,
            "kind": task.kind,
            "language": "multi",
            "prompt": task.prompt,
            "fixture_files": sorted(files),
            "fixture_sha256": sha256_json(files),
            "graders": [
                "evalrun.isolated_grade",
                "evalrun.build_criteria",
                "evalrun.run_task",
            ],
            "grader_sha256": sha256_json({
                "gold_files": list(task.gold_files),
                "expect": task.expect,
                "forbid": task.forbid,
                "answer_has": list(task.answer_has),
                "answer_lacks": list(task.answer_lacks),
                "test_cmd": task.test_cmd,
            }),
            "task_sha256": sha256_json(payload),
            "protected_holdout": False,
        })
    return items


def freeze_development_tasks() -> dict:
    """Freeze all v0.9.4 development fixtures with stable content hashes.

    The protected v0.9.8 unseen holdout is intentionally not imported, read
    or represented; only development fixtures from the four built-in suites
    are returned.
    """
    items = (
        _freeze_benchmark_build_tasks()
        + _freeze_language_rubric_tasks()
        + _freeze_noisy_workspace_tasks()
        + _freeze_eval_fixture_tasks()
    )
    keys = [f"{item['suite']}:{item['id']}" for item in items]
    if len(keys) != len(set(keys)):
        raise ValueError("development task ids are not unique")
    counts = {suite: 0 for suite in DEVELOPMENT_SUITES}
    for item in items:
        if item["suite"] not in DEVELOPMENT_SUITES:
            raise ValueError(f"non-development suite {item['suite']!r}")
        if item.get("protected_holdout"):
            raise ValueError("protected holdout task leaked into development set")
        if "unseen" in item["id"].lower() or "holdout" in item["id"].lower():
            raise ValueError(f"protected task id {item['id']!r} refused")
        item["task_key"] = f"{item['suite']}:{item['id']}"
        counts[item["suite"]] += 1
    items.sort(key=lambda row: (DEVELOPMENT_SUITES.index(row["suite"]),
                                row["id"]))
    return {
        "scope": "development",
        "release": FROZEN_BASE_VERSION,
        "protected_unseen_release": PROTECTED_UNSEEN_RELEASE,
        "unseen_tasks_included": False,
        "count": len(items),
        "suite_counts": counts,
        "registry_sha256": sha256_json(items),
        "items": items,
    }


# --------------------------------------------------------------------------- #
# Comparator probing and comparison protocol
# --------------------------------------------------------------------------- #

def _probe_version(path: str, *, timeout: float = 5.0) -> str:
    """Offline ``--version`` probe; bounded and never runs a model call."""
    try:
        proc = subprocess.run(
            [path, "--version"], capture_output=True, text=True, encoding="utf-8",
            timeout=timeout, stdin=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", ""), "HOME": "/tmp/opencode",
                 "NO_COLOR": "1"},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (proc.stdout or proc.stderr or "").strip()
    return text.splitlines()[0][:120] if text else ""


def _has_local_profile(name: str, profiles) -> tuple[bool, str]:
    if not isinstance(profiles, dict) or name not in profiles:
        return False, "no verified isolated local-model profile"
    profile = profiles.get(name) or {}
    if not isinstance(profile, dict):
        return False, "invalid local profile"
    if profile.get("personal_config") or profile.get("uses_personal_config"):
        return False, "personal configuration must not be used as a fixture"
    if not profile.get("local_only"):
        return False, "profile does not declare local_only"
    endpoint = str(profile.get("endpoint") or "")
    try:
        validate_local_endpoint(endpoint, allow_lan=bool(profile.get("allow_lan")))
    except LocalOnlyViolation as exc:
        return False, str(exc)
    if not profile.get("isolated_home"):
        return False, "profile does not declare an isolated HOME/XDG fixture"
    return True, ""


def probe_comparators(
    harnesses=COMPARATOR_HARNESSES,
    *,
    which=None,
    known_paths=None,
    profiles=None,
    version_probe=None,
) -> dict[str, dict]:
    """Probe local comparator CLIs without invoking inference.

    ``known_paths`` records discovered binaries that are not on PATH (for
    example a desktop-bundled CLI). Such a binary is only ``READY`` when a
    verified isolated local-only profile is also supplied.
    """
    known_paths = dict(known_paths or {})
    which = shutil.which if which is None else which
    version_probe = _probe_version if version_probe is None else version_probe
    out: dict[str, dict] = {}
    for raw_name in harnesses:
        name = str(raw_name).strip().lower()
        if not name:
            continue
        path = which(name)
        on_path = path is not None
        if path is None:
            candidate = known_paths.get(name)
            if candidate and Path(candidate).is_file():
                path = str(candidate)
        version = version_probe(path) if path else ""
        if not path:
            out[name] = {
                "available": False,
                "compatible": False,
                "path": None,
                "path_on_path": False,
                "version": "",
                "status": "BLOCKED_UNAVAILABLE",
                "reason": "executable not found on PATH",
            }
            continue
        ok, reason = _has_local_profile(name, profiles)
        if not ok:
            out[name] = {
                "available": True,
                "compatible": False,
                "path": path,
                "path_on_path": on_path,
                "version": version,
                "status": "BLOCKED_INCOMPATIBLE",
                "reason": reason,
            }
            continue
        out[name] = {
            "available": True,
            "compatible": True,
            "path": path,
            "path_on_path": on_path,
            "version": version,
            "status": "READY",
            "reason": "",
        }
    return out


def comparison_plan(
    task_ids,
    *,
    seed: int = DEFAULT_SEED,
    repetitions: int = DEFAULT_REPETITIONS,
    contexts=DEFAULT_CONTEXTS,
) -> dict:
    """Predeclared paired order, repeats and cold/warm sequence."""
    tasks = [str(t) for t in task_ids]
    if not tasks:
        raise ValueError("comparison plan needs at least one development task")
    reps = int(repetitions)
    if reps < 1:
        raise ValueError("repetitions must be >= 1")
    ordered = list(tasks)
    random.Random(int(seed)).shuffle(ordered)
    warm_order = ["cold"] + ["warm"] * (reps - 1)
    return {
        "seed": int(seed),
        "paired_repetitions": reps,
        "cold_warm_order": warm_order,
        "cold_warm_policy": (
            "repeat 0 starts cold after explicit model unload; repeats 1..n "
            "run warm against the same loaded model/server"),
        "task_order_policy": (
            "one seeded shuffle of development task ids, identical for every "
            "tier and harness"),
        "task_order": ordered,
        "task_order_sha256": sha256_json(ordered),
        "context_budgets": [int(c) for c in contexts],
    }


def _git_source_digests(repo_root: Path, commit: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in GRADER_SOURCES:
        data = None
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "show", f"{commit}:{rel}"],
                capture_output=True, timeout=20,
            )
            if proc.returncode == 0 and proc.stdout:
                data = proc.stdout
        except (OSError, subprocess.SubprocessError):
            data = None
        if data is None:
            path = Path(repo_root) / rel
            data = path.read_bytes() if path.is_file() else b""
        out[rel] = sha256_bytes(data)
    return out


def _full_commit(repo_root: Path, commit: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", f"{commit}^{{commit}}"],
            capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return str(commit)


def build_manifest(
    *,
    repo_root: Path | str,
    base_commit: str = FROZEN_BASE_COMMIT,
    tasks: dict | None = None,
    tiers,
    hardware: dict,
    protocol: dict,
    comparators: dict,
    graders: dict | None = None,
    baseline_pedacito: dict | None = None,
    frozen_at: str | None = None,
) -> dict:
    """Assemble the frozen local comparison manifest and seal it with a hash."""
    root = Path(repo_root)
    frozen_tasks = tasks if tasks is not None else freeze_development_tasks()
    full_commit = _full_commit(root, base_commit)
    source_digests = _git_source_digests(root, full_commit)
    stamp = frozen_at or datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    task_ids = [item.get("task_key") or item["id"]
                for item in frozen_tasks.get("items", [])]
    plan = protocol.get("task_order")
    if plan is None:
        merged_protocol = dict(protocol)
        merged_protocol.update(comparison_plan(
            task_ids,
            seed=int(protocol.get("seed", DEFAULT_SEED)),
            repetitions=int(protocol.get("paired_repetitions",
                                         DEFAULT_REPETITIONS)),
            contexts=protocol.get("context_budgets", DEFAULT_CONTEXTS),
        ))
        protocol_out = merged_protocol
    else:
        protocol_out = dict(protocol)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "slice": SLICE,
        "frozen_at": stamp,
        "policy": {
            "development_fixtures_only": True,
            "protected_unseen_release": PROTECTED_UNSEEN_RELEASE,
            "unseen_tasks_included": False,
            "unseen_task_contents_read": False,
            "hosted_fallback": "forbidden",
            "hosted_product_calls": 0,
            "personal_config_used": False,
        },
        "base": {
            "repository": str(root),
            "base_commit": full_commit,
            "base_branch": FROZEN_BASE_BRANCH,
            "base_version": FROZEN_BASE_VERSION,
            "source_digests": source_digests,
        },
        "tasks": frozen_tasks,
        "tiers": list(tiers),
        "protocol": protocol_out,
        "graders": graders if graders is not None else {
            "source_digests": source_digests,
            "benchmark_build": {
                "entry": "pedacito.benchmarks.run_benchmark",
                "holdout": "pedacito.benchmarks.run_holdout",
                "model_tests": "pedacito.benchmarks.run_model_tests",
                "isolation": "hidden holdout generated in temp dir; project "
                             "copy only",
            },
            "language_rubric": {
                "entry": "pedacito.benchmarks.run_rubric_task",
                "isolation": "final disk state + substring/expect contracts",
            },
            "noisy_workspace": {
                "entry": "pedacito.benchmarks.run_rubric_task",
                "isolation": "disposable noisy fixture copy; decoys untouched",
            },
            "eval_fixture": {
                "entry": "pedacito.evalrun.run_task",
                "grade": "pedacito.evalrun.isolated_grade",
                "criteria": "pedacito.evalrun.build_criteria",
                "isolation": "immutable tests outside workspace copy; "
                             "protected-file SHA check",
            },
        },
        "hardware": hardware,
        "comparators": comparators,
    }
    if baseline_pedacito is not None:
        manifest["baseline_pedacito"] = baseline_pedacito
    manifest["manifest_sha256"] = sha256_json(manifest)
    return manifest


def validate_manifest(manifest: dict) -> list[str]:
    """Return a list of contract violations (empty when valid)."""
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest must be a JSON object"]
    if manifest.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version must be 1")
    if manifest.get("work_package") != WORK_PACKAGE or \
            manifest.get("slice") != SLICE:
        errors.append("work_package/slice must be WP-9501/01d")
    policy = manifest.get("policy") or {}
    if not policy.get("development_fixtures_only"):
        errors.append("policy.development_fixtures_only must be true")
    if policy.get("unseen_tasks_included"):
        errors.append("unseen tasks must not be included")
    if policy.get("hosted_fallback") != "forbidden":
        errors.append("policy.hosted_fallback must be forbidden")
    tasks = manifest.get("tasks") or {}
    if tasks.get("unseen_tasks_included"):
        errors.append("tasks.unseen_tasks_included must be false")
    for item in tasks.get("items") or []:
        if item.get("suite") not in DEVELOPMENT_SUITES:
            errors.append(f"non-development task suite: {item.get('suite')!r}")
        if item.get("protected_holdout"):
            errors.append(f"protected holdout task included: {item.get('id')!r}")
        ident = str(item.get("id", "")).lower()
        if "unseen" in ident or "holdout" in ident:
            errors.append(f"protected task id included: {item.get('id')!r}")
    protocol = manifest.get("protocol") or {}
    for key in ("seed", "paired_repetitions", "cold_warm_order",
                "task_order", "context_budgets", "limits",
                "tool_permissions"):
        if key not in protocol:
            errors.append(f"protocol missing {key}")
    for key in ("hardware", "tiers", "graders", "comparators", "base"):
        if key not in manifest:
            errors.append(f"manifest missing {key}")
    for tier in manifest.get("tiers") or []:
        for key in ("tier", "model_id", "model_sha256", "template",
                    "server", "context", "limits"):
            if not tier.get(key):
                errors.append(f"tier entry missing {key}")
    entry = (manifest.get("comparators") or {}).get("entry") or {}
    for name in COMPARATOR_HARNESSES:
        if name not in entry:
            errors.append(f"comparator probe missing {name}")
            continue
        status = entry[name].get("status")
        if status not in VALID_COMPARATOR_STATUSES:
            errors.append(f"comparator {name} has invalid status {status!r}")
        if status == "READY" and not entry[name].get("compatible"):
            errors.append(f"comparator {name} READY without compatibility")
    payload = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    if manifest.get("manifest_sha256") != sha256_json(payload):
        errors.append("manifest_sha256 does not match manifest contents")
    return errors


def write_manifest(path: Path | str, manifest: dict) -> Path:
    """Validate and write the manifest atomically (pretty JSON)."""
    errors = validate_manifest(manifest)
    if errors:
        raise ValueError("invalid comparison manifest: " + "; ".join(errors))
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False,
                              sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, out)
    return out


# --------------------------------------------------------------------------- #
# Local environment collection (loopback server only)
# --------------------------------------------------------------------------- #

def _http_json(url: str, *, timeout: float = 3.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _read_meminfo() -> dict:
    out: dict[str, float] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    parts = rest.strip().split()
                    if parts:
                        out[key] = round(float(parts[0]) / (1024 * 1024), 2)
    except OSError:
        pass
    return out


def collect_local_environment(
    server_url: str = "http://127.0.0.1:11434",
    *,
    allow_lan: bool = False,
    timeout: float = 3.0,
    fetcher=_http_json,
) -> dict:
    """Collect hardware and local server metadata without hosted traffic."""
    endpoint = validate_local_endpoint(server_url, allow_lan=allow_lan)
    server = {
        "name": "lemonade",
        "endpoint": endpoint,
        "status": "UNAVAILABLE",
        "version": "",
        "backend": "llamacpp",
        "models_loaded": [],
        "models": [],
        "telemetry_enabled": False,
    }
    systems: dict = {}
    try:
        health = fetcher(f"{endpoint}/api/v1/health", timeout=timeout)
        info = fetcher(f"{endpoint}/api/v1/system-info", timeout=timeout)
        models_payload = fetcher(f"{endpoint}/api/v1/models", timeout=timeout)
        server["status"] = "AVAILABLE"
        server["version"] = str(health.get("version") or "")
        server["models_loaded"] = list(health.get("all_models_loaded") or [])
        telemetry = health.get("telemetry") or {}
        server["telemetry_enabled"] = bool(telemetry.get("enabled"))
        systems = info if isinstance(info, dict) else {}
        server["models"] = [
            {
                "id": str(m.get("id") or ""),
                "recipe": str(m.get("recipe") or ""),
                "recipe_options": m.get("recipe_options") or {},
                "context_length": m.get("context_length"),
                "max_context_window": m.get("max_context_window"),
                "size_gb": m.get("size"),
                "labels": list(m.get("labels") or []),
            }
            for m in (models_payload.get("data") or [])
            if isinstance(m, dict)
        ]
    except Exception as exc:  # server offline/invalid: record, never host
        server["error"] = f"{type(exc).__name__}: {exc}"[:300]
    devices = systems.get("devices") if isinstance(systems, dict) else {}
    devices = devices if isinstance(devices, dict) else {}
    mem = _read_meminfo()
    hardware = {
        "os": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "platform": systems.get("OS Version") or platform.platform(),
        },
        "cpu": {
            "name": (devices.get("cpu") or {}).get("name")
            or (systems.get("Processor") or platform.processor() or ""),
            "physical_cores": (devices.get("cpu") or {}).get("cores"),
            "logical_threads": (devices.get("cpu") or {}).get("threads")
            or os.cpu_count(),
        },
        "memory": {
            "total_gb": mem.get("MemTotal"),
            "available_gb": mem.get("MemAvailable"),
            "reported_total": systems.get("Physical Memory"),
        },
        "gpus": {
            "amd": list(devices.get("amd_gpu") or []),
            "nvidia": list(devices.get("nvidia_gpu") or []),
            "npu": devices.get("amd_npu") or {},
        },
        "runtime": {
            "python": platform.python_version(),
            "hostname": platform.node(),
        },
    }
    return {"hardware": hardware, "server": server}
