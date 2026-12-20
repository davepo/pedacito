#!/usr/bin/env python3
"""WP-9309 G6c — local benchmark runner (implementation phase).

Subcommands
-----------
preflight : read-only loopback server/model inventory, wheel hashes,
            comparator probes, bwrap/network/credential isolation controls
            and offline adverse controls. Never runs model inference.
freeze    : build the frozen outer execution manifest (both corpora, actual
            runs, baselines, models, limits, schedule) before any inference.
execute   : run a frozen schedule for one lane (development|lh7) with a hard
            window cap, atomic receipts, checkpoint/resume, quarantine and
            stop rules. Never substitutes synthetic generators for scored rows.
verify    : re-verify evidence integrity, receipt hashes and coverage.
report    : aggregate scorecards (per corpus x harness x model x context x
            cold/warm x repetition) with bootstrap uncertainty and targets.

Everything here is bench tooling only: no product code is modified, no hosted
or paid calls are made, and no measurement is ever fabricated. Unknown values
stay null with explicit missing flags; missing rows are BLOCKED, never passes.

Interface (per the approved plan):

    python bench/wp9309/run.py preflight --config "$CONFIG" --out "$OUT"
    python bench/wp9309/run.py freeze --config "$CONFIG" --out "$OUT"
    python bench/wp9309/run.py execute --manifest "$OUT/manifest.json" \
        --lane development --window-seconds 14400 --resume
    python bench/wp9309/run.py execute --manifest "$OUT/manifest.json" \
        --lane lh7 --window-seconds 14400 --resume
    python bench/wp9309/run.py verify --manifest "$OUT/manifest.json"
    python bench/wp9309/run.py report --manifest "$OUT/manifest.json"
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import platform
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# WP9309-D01: the production runner NEVER inserts the repository root into
# sys.path. Doing so let a repo-source (editable) ``pedacito`` shadow the
# installed candidate wheel, so "wheel" evidence could silently come from the
# source tree. The runner must be importable from an immutable copy outside the
# repo (e.g. ``python -I <copy>/run.py`` from a neutral cwd); ``pedacito`` is
# resolved exclusively from the interpreter's installed site-packages. Test-only
# path setup lives in test_runner.py.
RUNNER_PATH = Path(__file__).resolve()

# --------------------------------------------------------------------------- #
# Frozen protocol constants (from the approved WP-9309 G6c plan)
# --------------------------------------------------------------------------- #

SCHEMA_VERSION = 1
WORK_PACKAGE = "WP-9309"
GATE = "G6c"
FINAL_PHASE = "final-frozen-candidate"
SEED = 20260903
DEVELOPMENT_TIERS = ("4B", "9B", "14B", "27B-35B+")
OPTIONAL_TIER_35B = "35B-optional"
PRIMARY_CONTEXTS = (8192, 16384)
EXTENSION_CONTEXTS = (32768,)
REPETITIONS = 3
COLD_WARM_ORDER = ("cold", "warm", "warm")
WALL_CLOCK_TIMEOUT_S = 180
GRADER_TIMEOUT_S = 180
MAX_REPAIR_ROUNDS = 2
RETRY_CAP = 2
HOSTED_SPEND_CAP_USD = 0.0
MAX_CONCURRENT_TASKS = 1
PROTECTED_UNSEEN_RELEASE = "0.9.8"

# Frozen corpus identities (plan section 1).
DEV_MANIFEST_SHA256 = ("8649535635bee3cbeffbe7efa970261431efc6cb081bd9d498e3633b5c6da2a4")
DEV_REGISTRY_SHA256 = ("60a3d06fa236bfed4553ea660921e71eeffd9acbd815661514ae77acb1e1eff9")
LH7_CORPUS_SHA256 = ("c0623801205a42c08ba3f2a8fd5a4db6801cd7e39b8f9bea477640556b216584")
DEV_EXPECTED_COUNT = 32
DEV_EXPECTED_SUITES = {"eval_fixture": 15, "language_rubric": 5,
                       "noisy_workspace": 4, "benchmark_build": 8}
LH7_CORPUS_SHA = "c0623801205a42c08ba3f2a8fd5a4db6801cd7e39b8f9bea477640556b216584"
LH7_EXPECTED_COUNT = 30
LH7_CATEGORIES = ("code_navigation", "multi_turn_changes", "cross_file_edits",
                  "debugging_failing_tests", "interrupted_work_recovery")
LH7_DIRTY_OPS = {"append_unstaged", "replace_and_stage", "write_untracked"}
LH7_TIERS = {"4b", "9b", "14b", "27b-35b"}

BASELINE_WHEEL_SHA256 = {
    "v0.9.2": "09d90fe8ff5f8050eaad79114e5cc15042dc48eff6521384eea823fcd4191b2d",
    "v0.9.5": "1e799d09838d4056159137e5729d95c77370067885f7a6e924c6abf6c585acb0",
    "v0.9.5-rc5": "46ff13f45ce3b5a0012ba616b43fef61798c6c864d1b09d92169e93a96942536",
}

TIER_MODEL_IDS = {
    "4B": "Qwen3.5-4B-3D-Coder-Q8_0",
    "9B": "Qwopus3.5-9B-Coder-GGUF-Q6_K",
    "14B": "Qwen3-14B-GGUF-Q4_K_M",
    "27B-35B+": "Qwen3.8-27B-GSQ-RCO-GGUF-Qwen3.8-27B-GSQ-RCO-IQ3_S",
    "35B-optional": "Qwen4-35B-A3B-GGUF-UD-IQ4_XS",
}

COMPARATOR_HARNESSES = ("pi", "opencode", "aider")

# Retries apply only to declared eligible infrastructure failures. A graded
# outcome (test failure, wrong answer, tampering) is never retried, and a
# retry never substitutes for a scheduled repetition.
ELIGIBLE_RETRY_FAILURES = ("timeout", "server_error", "sandbox_failure", "crash")

FIRST_USEFUL_ACTION_DEFINITION = (
    "First useful action is the first observable task-relevant action of the "
    "measured harness: (a) a read/search step or tool observation whose "
    "content targets a file of the task fixture/workspace, (b) an applied "
    "valid edit to a workspace file, or (c) for question/navigation tasks, "
    "the first reply that cites at least one task workspace file. Response "
    "arrival alone is never a useful action. Since WP-9630 the candidate "
    "product records bounded per-action telemetry (pedacito.actions.v1): "
    "when a harness row carries an observed product first_useful_action, "
    "the runner consumes it after basic sanity validation against the "
    "attempt window — exact or bounded precision, the product timestamp / "
    "epoch bounds / elapsed / kind / action_seq, product missing flags "
    "preserved, source=product-action-log. Rows without product telemetry "
    "(old rows, LH7, comparator arms) fall back to the runner tracker's "
    "predeclared request/return bound (lower = previous call return, upper "
    "= request time of the call whose messages first carried the action's "
    "observation, or the final call return when no later call exists), "
    "always source=runner-tracker and precision=approximate; a fallback is "
    "never claimed exact. Unobservable values stay null with a missing flag."
)

PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                  "https_proxy", "all_proxy")
CREDENTIAL_ENV_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                       "GEMINI_API_KEY", "GOOGLE_API_KEY", "AZURE_OPENAI_API_KEY",
                       "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                       "GITHUB_TOKEN", "GH_TOKEN", "HF_TOKEN",
                       "TOGETHER_API_KEY", "MISTRAL_API_KEY", "XAI_API_KEY",
                       "OPENROUTER_API_KEY")
# WP9309-D04/D13: comparator personal-configuration environment. These must be
# detected by isolation checks and stripped from every measured/isolated run;
# a stray OPENCODE_CONFIG/OPENCHAMBER_* variable can re-attach personal or
# background-service state to a comparator arm.
COMPARATOR_ENV_PREFIXES = ("OPENCODE_", "OPENCHAMBER_")

# WP9309-D10: the schedule harness label is the ACTUAL arm identity, never a
# blanket "pedacito" (baseline/comparator cells were mislabeled).
ARM_HARNESSES = {
    "candidate": "pedacito",
    "baseline_v092": "pedacito-v0.9.2",
    "baseline_v095": "pedacito-v0.9.5",
    "pi": "pi",
    "opencode": "opencode",
    "aider": "aider",
}

# WP9309-D10 matrix audit (plan §6 / readiness diagnosis): the preserved
# development freeze carries 2,208 cells (768 dev + 720 candidate LH7 + 720
# baseline_v092 LH7, blocked when unconfigured). The final minimum with one
# verified external comparator is 2,928 (768 + 1,440 + 720); the optional
# published v0.9.5 baseline adds 720 more -> 3,648.
CORE_SCHEDULE_CELLS = 2208
EXTERNAL_COMPARATOR_LH7_CELLS = 720
FINAL_MIN_SCHEDULE_CELLS = 2928
OPTIONAL_SCHEDULE_CELLS = 3648

# WP9309-D09: the retained v0.9.2 baseline wheel identity the baseline arm must
# match (frozen release evidence).
BASELINE_V092_WHEEL_SHA256 = (
    "09d90fe8ff5f8050eaad79114e5cc15042dc48eff6521384eea823fcd4191b2d")
BASELINE_V095_WHEEL_SHA256 = (
    "1e799d09838d4056159137e5729d95c77370067885f7a6e924c6abf6c585acb0")
# Strict [environments.<arm>] dict schema (WP9309-D09). A bare path string or a
# dict missing any required key is UNVERIFIED and can never execute. Baseline
# arms carry a wheel identity; comparator arms carry a binary identity.
ARM_ENV_REQUIRED_KEYS = ("command", "wheel_sha256", "version")
COMPARATOR_ENV_REQUIRED_KEYS = ("command", "binary_sha256", "version")
ARM_ENV_OPTIONAL_KEYS = ("adapter", "python", "venv", "home", "config",
                         "state", "data", "cache", "config_sha256",
                         "wheel_path", "expected_version", "profile",
                         "binary_path")

RUNNER_VERSION = "wp9309-g6c-5"
# WP9309-D01/D02: the runner file identity is recorded in the manifest so final
# evidence names the exact runner binary that produced it.
RUNNER_FILE_SHA256 = hashlib.sha256(
    RUNNER_PATH.read_bytes()).hexdigest() if RUNNER_PATH.is_file() else None


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def canonical_bytes(payload) -> bytes:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def sha256_json(payload) -> str:
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str, *, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def atomic_write_json(path: Path | str, payload) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False,
                              sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, out)
    return out


def atomic_append_jsonl(path: Path | str, record: dict) -> dict:
    """Append one record atomically (single write + fsync); stamps its hash.

    The receipt hash covers every field except the hash itself; a pre-existing
    stamp is replaced, never folded into the hashed payload.
    """
    payload = {k: v for k, v in record.items() if k != "receipt_sha256"}
    payload["receipt_sha256"] = sha256_json(payload)
    line = json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n"
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return payload


def read_jsonl(path: Path | str) -> tuple[list[dict], int]:
    """Return (valid records, skipped malformed line count)."""
    records: list[dict] = []
    skipped = 0
    p = Path(path)
    if not p.is_file():
        return records, skipped
    with open(p, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                skipped += 1
    return records, skipped


def is_loopback_host(host: str) -> bool:
    host = (host or "").lower().strip("[]")
    return host in ("127.0.0.1", "localhost", "::1")


def check_env_isolation(env: dict | None = None) -> list[str]:
    """Violations of the network/credential/comparator isolation contract."""
    env = os.environ if env is None else env
    problems: list[str] = []
    for name in PROXY_ENV_VARS:
        if env.get(name):
            problems.append(f"proxy variable set: {name}")
    for name in CREDENTIAL_ENV_VARS:
        if env.get(name):
            problems.append(f"provider credential present: {name}")
    # WP9309-D13: personal OpenCode/Chamber configuration variables survive
    # naive isolation and re-attach personal state to comparator runs.
    for name in sorted(env):
        if any(name.startswith(prefix) for prefix in COMPARATOR_ENV_PREFIXES) \
                and env.get(name):
            problems.append(f"comparator personal-config variable present: {name}")
    return problems


# --------------------------------------------------------------------------- #
# Guarded loopback HTTP (only the exact frozen endpoint may be contacted)
# --------------------------------------------------------------------------- #

class ForbiddenTrafficError(RuntimeError):
    """Any destination other than the exact trusted loopback endpoint."""


# WP9309-D13: the frozen Lemonade control-plane paths. The allowlist is EXACT
# (normalized path equality), never a URL prefix: ``/api/v1-extra`` and similar
# prefix-bypass paths are refused.
DEFAULT_ALLOWED_API_PATHS = ("/api/v1/health", "/api/v1/models",
                             "/api/v1/load", "/api/v1/unload")


def _normalize_url_path(url: str) -> str:
    from urllib.parse import urlparse
    import posixpath
    parsed = urlparse(url)
    path = parsed.path or "/"
    path = posixpath.normpath(path)
    if not path.startswith("/"):
        path = "/" + path
    return path.rstrip("/") or "/"


class _StrictRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect whose target is not exactly allowlisted.

    urllib follows redirects by default; a loopback endpoint could bounce to a
    hosted destination. Every redirect target is validated against the guard's
    exact allowlist and refused otherwise (WP9309-D13)."""

    def __init__(self, guard: "GuardedHTTP"):
        self._guard = guard

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self._guard.allows(newurl):
            raise ForbiddenTrafficError(
                f"redirect target refused (not exactly allowlisted): {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class GuardedHTTP:
    """HTTP client that refuses every destination but the exact frozen
    loopback endpoint paths (WP9309-D13)."""

    def __init__(self, endpoint: str, *, allowed_paths=None):
        from urllib.parse import urlparse
        if not endpoint.startswith("http://"):
            raise ValueError("endpoint must be plain http")
        parsed = urlparse(endpoint)
        if parsed.scheme != "http" or not is_loopback_host(parsed.hostname or ""):
            raise ForbiddenTrafficError(f"endpoint not loopback: {endpoint}")
        self.endpoint = endpoint.rstrip("/")
        self._netloc = parsed.netloc
        self._base_path = _normalize_url_path(self.endpoint)
        paths = tuple(allowed_paths) if allowed_paths else \
            DEFAULT_ALLOWED_API_PATHS
        self._allowed_paths = tuple(_normalize_url_path(p) for p in paths)

    def allows(self, url: str) -> bool:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if parsed.scheme != "http":
            return False
        if not is_loopback_host(parsed.hostname or ""):
            return False
        if parsed.netloc != self._netloc:
            return False
        path = _normalize_url_path(url)
        base = self._base_path.rstrip("/")
        # exact normalized path equality against the frozen allowlist; no
        # prefix matching (WP9309-D13 path-prefix bypass closed)
        return any(path == (base + allowed).rstrip("/")
                   for allowed in self._allowed_paths)

    def request_json(self, url: str, *, data: dict | None = None,
                     timeout: float = 10.0):
        if not self.allows(url):
            raise ForbiddenTrafficError(f"refused non-allowlisted URL: {url}")
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json",
                     "Accept": "application/json"} if body else
            {"Accept": "application/json"})
        opener = urllib.request.build_opener(_StrictRedirectHandler(self))
        try:
            with opener.open(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
            return json.loads(text) if text.strip() else {}
        except urllib.error.HTTPError as exc:
            return {"http_error": exc.code, "error": str(exc)}
        except urllib.error.URLError as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}


# --------------------------------------------------------------------------- #
# Corpus verification and the trusted LH7 importer
# --------------------------------------------------------------------------- #

def verify_development_manifest_file(path: Path | str) -> tuple[dict, list[str]]:
    """Load the frozen v0.9.4 manifest and check its frozen identity."""
    from pedacito import comparison
    errors: list[str] = []
    path = Path(path)
    if not path.is_file():
        return {}, [f"development manifest missing: {path}"]
    file_sha = sha256_file(path)
    if file_sha != DEV_MANIFEST_SHA256:
        errors.append(f"development manifest sha256 {file_sha} != frozen "
                      f"{DEV_MANIFEST_SHA256}")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    errors.extend(f"inner manifest: {e}"
                  for e in comparison.validate_manifest(manifest))
    return manifest, errors


def load_development_registry() -> tuple[dict, list[str]]:
    """Current freeze_development_tasks() registry + identity errors."""
    from pedacito import comparison
    errors: list[str] = []
    registry = comparison.freeze_development_tasks()
    if registry.get("registry_sha256") != DEV_REGISTRY_SHA256:
        errors.append("development registry sha256 does not match the frozen "
                      f"registry {DEV_REGISTRY_SHA256}")
    if registry.get("count") != DEV_EXPECTED_COUNT:
        errors.append(f"development count {registry.get('count')} != "
                      f"{DEV_EXPECTED_COUNT}")
    counts: dict[str, int] = {}
    for item in registry.get("items", []):
        counts[item["suite"]] = counts.get(item["suite"], 0) + 1
        ident = str(item.get("id", "")).lower()
        if "unseen" in ident or "holdout" in ident:
            errors.append(f"protected task id in development registry: "
                          f"{item.get('id')}")
        if item.get("protected_holdout"):
            errors.append(f"protected holdout in development registry: "
                          f"{item.get('id')}")
    if counts != DEV_EXPECTED_SUITES:
        errors.append(f"suite counts {counts} != {DEV_EXPECTED_SUITES}")
    return registry, errors


def cross_check_development_registry(registry: dict,
                                     frozen_manifest: dict) -> list[str]:
    """Reject omissions, duplicates and digest mismatches (suite:id keys)."""
    errors: list[str] = []
    reg_items = registry.get("items", [])
    reg_keys: dict[str, dict] = {}
    for item in reg_items:
        key = f"{item['suite']}:{item['id']}"
        if key in reg_keys:
            errors.append(f"duplicate development suite:id key {key}")
        reg_keys[key] = item
    frozen_items = (frozen_manifest.get("tasks") or {}).get("items", [])
    frozen_keys: dict[str, dict] = {}
    for item in frozen_items:
        key = item.get("task_key") or f"{item['suite']}:{item['id']}"
        if key in frozen_keys:
            errors.append(f"duplicate frozen manifest key {key}")
        frozen_keys[key] = item
    for key in sorted(set(frozen_keys) - set(reg_keys)):
        errors.append(f"task omitted from current registry: {key}")
    for key in sorted(set(reg_keys) - set(frozen_keys)):
        errors.append(f"unknown task not in frozen manifest: {key}")
    for key in sorted(set(reg_keys) & set(frozen_keys)):
        cur, frz = reg_keys[key], frozen_keys[key]
        for field_name in ("fixture_sha256", "grader_sha256", "task_sha256"):
            if cur.get(field_name) != frz.get(field_name):
                errors.append(f"{key}: {field_name} differs from frozen manifest")
    return errors


def import_lh7_corpus(path: Path | str,
                      expected_sha256: str = LH7_CORPUS_SHA) -> tuple[dict, list[str]]:
    """Trusted LH7 importer: hash-verified, structurally validated corpus.

    Returns the corpus document plus validation errors. Task prompts and
    workspace files are the only harness-visible material; grader scripts,
    answer assertions, forbidden paths and intent rubrics stay protected
    (represented by digests here; bodies are read only from this
    hash-verified file at grading time and never enter the repository or the
    harness view).
    """
    path = Path(path)
    if not path.is_file():
        return {}, [f"LH7 corpus missing: {path}"]
    file_sha = sha256_file(path)
    if file_sha != expected_sha256:
        return {}, [f"LH7 corpus sha256 {file_sha} != frozen {expected_sha256}"]
    corpus = json.loads(path.read_text(encoding="utf-8"))
    errors: list[str] = []
    tasks = corpus.get("tasks")
    if not isinstance(tasks, list):
        return corpus, ["LH7 corpus has no tasks list"]
    if corpus.get("task_count") != len(tasks):
        errors.append("LH7 task_count disagrees with tasks length")
    if len(tasks) != LH7_EXPECTED_COUNT:
        errors.append(f"LH7 task count {len(tasks)} != {LH7_EXPECTED_COUNT}")
    ids: set[str] = set()
    category_counts: dict[str, int] = {}
    for task in tasks:
        tid = str(task.get("id", ""))
        if not tid or tid in ids:
            errors.append(f"LH7 duplicate/empty task id {tid!r}")
        ids.add(tid)
        category = task.get("category")
        if category not in LH7_CATEGORIES:
            errors.append(f"{tid}: unknown category {category!r}")
        category_counts[category] = category_counts.get(category, 0) + 1
        tiers = set(task.get("model_tiers") or [])
        if not tiers or not tiers <= LH7_TIERS:
            errors.append(f"{tid}: invalid model_tiers {sorted(tiers)}")
        turns = task.get("turns")
        if not isinstance(turns, list) or not turns or \
                not all(isinstance(t, str) and t.strip() for t in turns):
            errors.append(f"{tid}: turns must be a non-empty list of strings")
        fixture = task.get("repo_fixture") or {}
        files = fixture.get("files")
        if not isinstance(files, dict) or not files:
            errors.append(f"{tid}: repo_fixture.files must be a non-empty map")
        for rel in files if isinstance(files, dict) else []:
            if rel.startswith("/") or ".." in Path(rel).parts:
                errors.append(f"{tid}: unsafe fixture path {rel!r}")
        for op in fixture.get("dirty_git_ops") or []:
            kind = op.get("op")
            if kind not in LH7_DIRTY_OPS:
                errors.append(f"{tid}: unknown dirty git op {kind!r}")
            elif not op.get("path"):
                errors.append(f"{tid}: dirty op without path")
            elif kind == "replace_and_stage" and "content" not in op:
                errors.append(f"{tid}: replace_and_stage op without content")
            elif kind in ("append_unstaged", "write_untracked") and "text" not in op \
                    and "content" not in op:
                errors.append(f"{tid}: dirty op without text/content")
        checks = task.get("external_checks") or {}
        if not str(checks.get("holdout_script", "")).strip():
            errors.append(f"{tid}: missing external holdout_script")
        for key in ("preserve_paths", "forbid_edit_paths"):
            if not isinstance(checks.get(key), list):
                errors.append(f"{tid}: external_checks.{key} must be a list")
        assertions = checks.get("expected_answer_assertions") or {}
        if not isinstance(assertions, dict):
            errors.append(f"{tid}: expected_answer_assertions must be a map")
        rubric = task.get("human_intent_rubric")
        if not isinstance(rubric, list) or not rubric:
            errors.append(f"{tid}: human_intent_rubric must be non-empty")
    declared = corpus.get("category_counts") or {}
    if declared and declared != category_counts:
        errors.append(f"LH7 category_counts {declared} != observed {category_counts}")
    return corpus, errors


def lh7_fixture_digest(task: dict) -> str:
    return sha256_json({"files": task["repo_fixture"]["files"],
                        "dirty_git_ops": task["repo_fixture"].get("dirty_git_ops") or []})


def lh7_grader_digest(task: dict) -> str:
    return sha256_json(task.get("external_checks") or {})


def lh7_intent_digest(task: dict) -> str:
    return sha256_json(task.get("human_intent_rubric") or [])


def lh7_harness_view(task: dict) -> dict:
    """What the measured harness may see: prompts and workspace files only."""
    return {
        "task_key": f"lh7:{task['id']}",
        "category": task.get("category"),
        "turns": list(task.get("turns") or []),
        "workspace_files": sorted((task.get("repo_fixture") or {}).get("files", {})),
    }


def init_git_baseline(workspace: Path) -> list[str]:
    """Initialize a git repo with a deterministic baseline commit of the
    fixture files BEFORE dirty-state ops, so replace_and_stage (git add) and
    the interruption-recovery prerequisites have a real repository. Returns
    problems (empty on success)."""
    problems: list[str] = []
    if not shutil.which("git"):
        return ["git not available for LH7 dirty-state prerequisites"]
    env = {k: v for k, v in os.environ.items()
           if k not in CREDENTIAL_ENV_VARS and k not in PROXY_ENV_VARS}
    env.update({
        "GIT_AUTHOR_NAME": "wp9309-baseline", "GIT_AUTHOR_EMAIL": "baseline@local",
        "GIT_COMMITTER_NAME": "wp9309-baseline",
        "GIT_COMMITTER_EMAIL": "baseline@local",
        # deterministic timestamps keep the baseline commit reproducible
        "GIT_AUTHOR_DATE": "20260903T000000+0000",
        "GIT_COMMITTER_DATE": "20260903T000000+0000",
    })
    for cmd in (["git", "init", "-q"],
                ["git", "config", "user.name", "wp9309-baseline"],
                ["git", "config", "user.email", "baseline@local"],
                ["git", "add", "-A"],
                ["git", "commit", "-q", "-m", "wp9309 LH7 baseline"]):
        proc = subprocess.run(cmd, cwd=str(workspace), env=env,
                              capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            # an empty tree still commits; only real errors are problems
            if "nothing to commit" in (proc.stdout + proc.stderr):
                continue
            problems.append(f"{' '.join(cmd[:2])} failed: "
                            f"{proc.stderr.strip()[:160]}")
            break
    return problems


def apply_lh7_dirty_ops(workspace: Path, ops: list[dict]) -> list[str]:
    """Reproduce intentional dirty-state prerequisites. Returns problems."""
    problems: list[str] = []
    for op in ops:
        kind = op.get("op")
        rel = op.get("path") or ""
        target = workspace / rel
        try:
            if kind == "write_untracked":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(op.get("content", op.get("text", "")),
                                  encoding="utf-8")
            elif kind == "append_unstaged":
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "a", encoding="utf-8") as handle:
                    handle.write(op.get("text", op.get("content", "")))
            elif kind == "replace_and_stage":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(op.get("content", ""), encoding="utf-8")
                proc = subprocess.run(["git", "add", "--", rel], cwd=str(workspace),
                                      capture_output=True, text=True, timeout=30)
                if proc.returncode != 0:
                    problems.append(f"git add failed for {rel}: "
                                    f"{proc.stderr.strip()[:160]}")
            else:
                problems.append(f"unknown dirty op {kind!r}")
        except OSError as exc:
            problems.append(f"dirty op {kind} {rel} failed: {exc}")
    return problems


def snapshot_protected_hashes(workspace: Path, paths: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in paths:
        p = workspace / rel
        out[rel] = sha256_file(p) if p.is_file() else "MISSING"
    return out


# --------------------------------------------------------------------------- #
# Deterministic schedule (seed 20260903)
# --------------------------------------------------------------------------- #

def cell_id(corpus: str, arm: str, tier: str, context: int,
            repetition: int, task_key: str) -> str:
    return f"{corpus}|{arm}|{tier}|{context}|rep{repetition}|{task_key}"


def derive_schedule(*, seed: int, corpora: dict[str, list[str]],
                    arms: dict[str, list[str]], tiers: tuple[str, ...],
                    contexts: tuple[int, ...],
                    repetitions: int = REPETITIONS) -> list[dict]:
    """Deterministic balanced schedule.

    One seeded task shuffle per corpus, identical across arms/tiers/contexts
    so cells stay paired. Blocks iterate arm -> tier -> context -> repetition
    so repetition 0 (cold) keeps the model loaded across repetitions 1..n
    (warm) within a block.
    """
    task_order: dict[str, list[str]] = {}
    for corpus, keys in corpora.items():
        order = list(keys)
        random.Random(seed).shuffle(order)
        task_order[corpus] = order
    cells: list[dict] = []
    order_index = 0
    for corpus in ("development", "lh7"):
        if corpus not in corpora:
            continue
        for arm in arms.get(corpus, []):
            for tier in tiers:
                for context in contexts:
                    for repetition in range(repetitions):
                        cold_warm = COLD_WARM_ORDER[repetition] if repetition < len(
                            COLD_WARM_ORDER) else "warm"
                        for task_key in task_order[corpus]:
                            cells.append({
                                "order_index": order_index,
                                "cell_id": cell_id(corpus, arm, tier, context,
                                                   repetition, task_key),
                                "lane": corpus,
                                "corpus": corpus,
                                # WP9309-D10: the harness label is the ACTUAL
                                # arm identity, never a blanket "pedacito".
                                "harness": ARM_HARNESSES.get(arm, arm),
                                "arm": arm,
                                "tier": tier,
                                "model_id": TIER_MODEL_IDS.get(tier, ""),
                                "context": context,
                                "repetition": repetition,
                                "cold_warm": cold_warm,
                                "task_key": task_key,
                                "seed": seed,
                            })
                            order_index += 1
    return cells


def schedule_stats(cells: list[dict]) -> dict:
    stats: dict[str, dict] = {}
    for cell in cells:
        key = f"{cell['corpus']}|{cell['arm']}"
        bucket = stats.setdefault(key, {"cells": 0, "roots": 0, "builds": 0})
        bucket["cells"] += 1
        if cell["repetition"] == 0:
            bucket["roots"] += 1
        if cell["task_key"].startswith("benchmark_build:"):
            bucket["builds"] += 1
    return stats


# --------------------------------------------------------------------------- #
# Inventory collection (read-only)
# --------------------------------------------------------------------------- #

def collect_hardware(drm_root: Path | str = "/sys/class/drm") -> dict:
    hw: dict = {"system": platform.system(), "machine": platform.machine(),
                "platform": platform.platform(), "python": platform.python_version()}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    hw["memory_total_kb"] = int(line.split()[1])
                    break
    except OSError:
        hw["memory_total_kb"] = None
    gpus: list[dict] = []
    drm = Path(drm_root)
    if drm.is_dir():
        for card in sorted(drm.glob("card[0-9]")):
            device = card / "device"
            info: dict = {"card": card.name}
            try:
                info["vram_total_bytes"] = int(
                    (device / "mem_info_vram_total").read_text().strip())
            except (OSError, ValueError):
                info["vram_total_bytes"] = None
            # PCI identity lives at device/{vendor,device} (hex IDs such as
            # 0x1002 / 0x7900); the old uefi/device path never resolved.
            for field in ("vendor", "device", "revision"):
                try:
                    value = (device / field).read_text().strip()
                    info[field] = value if value else None
                except OSError:
                    info[field] = None
            gpus.append(info)
    hw["gpus"] = gpus
    return hw


def _implicit_source_roots() -> list[Path]:
    """Source-repo roots implied by this runner's own location (WP9309-D01).

    When the runner sits at the canonical ``<repo>/bench/wp9309/run.py``
    layout, that repository is a protected source root. A runner copied
    outside any repo contributes no implicit root — configured roots
    (``[candidate] source_repo_root`` / ``[paths] source_repo_roots``) then
    drive the outside-repo checks instead.
    """
    roots: list[Path] = []
    if len(RUNNER_PATH.parents) >= 3:
        candidate = RUNNER_PATH.parents[2]
        if (candidate / "pedacito").is_dir():
            roots.append(candidate)
    return roots


def _source_roots(config: dict | None) -> list[Path]:
    """Configured + implicit source-repo roots for identity/outside-repo
    checks (WP9309-D01: the runner copy may live outside the repo)."""
    roots = list(_implicit_source_roots())
    cfg = config or {}
    declared = []
    root = (cfg.get("candidate") or {}).get("source_repo_root")
    if root:
        declared.append(root)
    for extra in (cfg.get("paths") or {}).get("source_repo_roots") or []:
        declared.append(extra)
    for raw in declared:
        try:
            resolved = Path(str(raw)).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _resolves_under(path: str, root) -> bool:
    """True when ``path`` resolves under ``root`` as a PATH, not a substring.

    WP9309-R2-F05: the previous ``str(root) in import_path`` substring test
    false-positive rejected clean sibling paths (e.g. a candidate venv under
    ``/mnt/hdd/projects/pedacito-candidate-venv`` matched the source root
    ``/mnt/hdd/projects/pedacito``). This mirrors ``_require_outside_repo``
    and uses ``Path.is_relative_to`` so only true ancestry counts.
    """
    try:
        return Path(str(path)).resolve().is_relative_to(Path(str(root)).resolve())
    except (OSError, ValueError):
        return False


def _git_identity(root: Path) -> tuple[str | None, str | None]:
    commit = branch = None
    if (root / ".git").exists():
        for attr, cmd in (("commit", ["git", "rev-parse", "HEAD"]),
                          ("branch", ["git", "branch", "--show-current"])):
            try:
                proc = subprocess.run(cmd, cwd=str(root), capture_output=True,
                                      text=True, timeout=10)
                if proc.returncode == 0:
                    if attr == "commit":
                        commit = proc.stdout.strip()
                    else:
                        branch = proc.stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                pass
    return commit, branch


def collect_candidate_identity(config: dict | None = None, *,
                               config_sha256: str | None = None) -> dict:
    """Identity of the pedacito build this runner would score with.

    WP9309-D01/D02: records the full candidate provenance — wheel path,
    SHA-256, size, distribution metadata version, ``direct_url``/editable
    state, actual import origin, ``sys.prefix``, Python, runner file
    SHA-256/version, config hash and source commit. Every provenance defect
    lands in ``missing_flags``; the final phase fails closed on them.
    """
    import pedacito
    cfg = config or {}
    source_roots = _source_roots(cfg)
    identity = {
        "version": getattr(pedacito, "__version__", ""),
        "import_path": str(Path(pedacito.__file__).resolve()),
        "sys_prefix": str(Path(sys.prefix).resolve()),
        "python": sys.version.split()[0],
        "runner_version": RUNNER_VERSION,
        "runner_file_sha256": RUNNER_FILE_SHA256,
        "config_sha256": config_sha256,
        "wheel_path": None,
        "wheel_sha256": None,
        "wheel_size_bytes": None,
        "expected_wheel_sha256": (cfg.get("candidate") or {}).get(
            "wheel_sha256"),
        "dist_version": None,
        "direct_url": None,
        "editable": None,
        "install_mode": "installed",
        "resolves_to_repo_tree": False,
        "source_roots": [str(r) for r in source_roots],
        "source_commit": None,
        "source_branch": None,
        "missing_flags": [],
    }
    missing: list[str] = []
    import_path = identity["import_path"]
    # WP9309-R2-F05: path-relative check, not substring (sibling venvs like
    # pedacito-candidate-venv must not match the pedacito source root).
    in_tree = any(_resolves_under(import_path, root) for root in source_roots)
    identity["resolves_to_repo_tree"] = in_tree

    # distribution metadata / editable state (WP9309-D02)
    try:
        import importlib.metadata as md
        dist = md.distribution("pedacito")
        identity["dist_version"] = dist.version
        try:
            direct_url_raw = dist.read_text("direct_url.json")
            identity["direct_url"] = json.loads(direct_url_raw) \
                if direct_url_raw else None
        except Exception:
            identity["direct_url"] = None
    except Exception:
        identity["dist_version"] = None
    editable = in_tree
    if isinstance(identity["direct_url"], dict):
        dir_info = identity["direct_url"].get("dir_info") or {}
        if dir_info.get("editable"):
            editable = True
    identity["editable"] = editable
    identity["install_mode"] = (
        "repo-source-editable" if editable or in_tree else "installed")

    # configured candidate wheel identity (WP9309-D02)
    wheel_cfg = (cfg.get("candidate") or {}).get("wheel_path")
    if wheel_cfg:
        wheel_path = Path(str(wheel_cfg))
        identity["wheel_path"] = str(wheel_path)
        if wheel_path.is_file():
            identity["wheel_size_bytes"] = wheel_path.stat().st_size
            identity["wheel_sha256"] = sha256_file(wheel_path)
        else:
            missing.append("candidate-wheel-file-missing")
    if identity["expected_wheel_sha256"]:
        if not identity["wheel_sha256"]:
            missing.append("candidate-wheel-hash-unavailable")
        elif identity["wheel_sha256"] != identity["expected_wheel_sha256"]:
            missing.append("candidate-wheel-hash-mismatch")
    else:
        missing.append("candidate-wheel-sha256-not-declared")
    if in_tree or editable:
        missing.append(
            "candidate imports from the repository source tree (editable "
            "install); scored runs require a wheel-installed isolated "
            "environment")

    commit = branch = None
    for root in source_roots:
        commit, branch = _git_identity(root)
        if commit:
            break
    identity["source_commit"] = commit
    identity["source_branch"] = branch
    identity["missing_flags"] = missing
    return identity


def candidate_import_isolation_problems(identity: dict, *,
                                        source_roots=None) -> list[str]:
    """WP9309-D01 isolated runner/import identity assertions.

    The candidate import must resolve under the runner's site-packages (or
    sys.prefix) and no configured/implicit source-repo path may be importable
    as ``pedacito``.
    """
    problems: list[str] = []
    roots = [Path(r) for r in (source_roots
                               if source_roots is not None
                               else identity.get("source_roots") or [])]
    import_path = str(identity.get("import_path") or "")
    if not identity.get("wheel_sha256"):
        problems.append("candidate wheel_sha256 missing; wheel install "
                        "cannot be proven")
    if identity.get("editable") or identity.get("resolves_to_repo_tree"):
        problems.append("candidate import resolves to a repo/source tree "
                        "(editable install)")
    # WP9309-R2-F05: path-relative ancestry, not substring matching.
    for root in roots:
        if _resolves_under(import_path, root):
            problems.append(f"candidate import path resolves under source "
                            f"root {root}")
    prefix = str(identity.get("sys_prefix") or "")
    if prefix and not _resolves_under(import_path, Path(prefix)) and \
            "site-packages" not in import_path.lower():
        problems.append("candidate import path is outside the runner "
                        "sys.prefix/site-packages")
    return problems


def collect_server_inventory(endpoint: str) -> dict:
    """Read-only loopback probe: health + model inventory. No inference."""
    guarded = GuardedHTTP(endpoint)
    health = guarded.request_json(f"{endpoint}/api/v1/health", timeout=10)
    models = guarded.request_json(f"{endpoint}/api/v1/models", timeout=10)
    installed = []
    for model in models.get("data", []) if isinstance(models, dict) else []:
        if isinstance(model, dict):
            installed.append({"id": model.get("id"),
                              "checkpoint": model.get("checkpoint"),
                              "size": model.get("size")})
    return {
        "endpoint": endpoint,
        "health": health,
        "status": health.get("status") if isinstance(health, dict) else None,
        "loaded_models": (health.get("all_models_loaded")
                          if isinstance(health, dict) else None),
        "max_models": health.get("max_models") if isinstance(health, dict) else None,
        "installed_models": installed,
        "version": health.get("version") if isinstance(health, dict) else None,
        "probe": "read-only metadata/health; no inference",
    }


def collect_wheel_identities(wheel_paths: dict[str, str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for name, path in wheel_paths.items():
        if not path:
            out[name] = {"path": None, "sha256": None, "present": False,
                         "expected_sha256": BASELINE_WHEEL_SHA256.get(name)}
            continue
        p = Path(path)
        present = p.is_file()
        digest = sha256_file(p) if present else None
        expected = BASELINE_WHEEL_SHA256.get(name)
        out[name] = {"path": str(p), "sha256": digest, "present": present,
                     "expected_sha256": expected,
                     "match": bool(present and expected and digest == expected)}
    return out


def collect_model_weights(model_files: dict[str, str], *, skip: bool) -> dict:
    """Hash configured GGUF/companion files; mark unavailable explicitly."""
    out: dict[str, dict] = {}
    for tier in sorted(set(TIER_MODEL_IDS) | set(model_files or {})):
        path = (model_files or {}).get(tier)
        entry: dict = {"model_id": TIER_MODEL_IDS.get(tier),
                       "gguf_path": path, "gguf_sha256": None,
                       "weight_hash_status": "unavailable"}
        if skip:
            entry["weight_hash_status"] = "skipped-at-request"
        elif path and Path(path).is_file():
            entry["gguf_sha256"] = sha256_file(path)
            entry["weight_hash_status"] = "hashed"
        elif path:
            entry["weight_hash_status"] = "path-missing"
        out[tier] = entry
    return out


def _final_required_weight_tiers(manifest: dict,
                                 schedule: list[dict] | None = None) -> set[str]:
    """WP9309-R2-F07: tiers whose GGUF weights the final phase must have hashed.

    Only the scheduled primary tiers (``DEVELOPMENT_TIERS``) are required. The
    optional 35B tier is required ONLY when it is actually scheduled — it is
    unexecuted by default and the docs/config state primary tiers only, so it
    must not block the final gate.
    """
    required = set((manifest.get("protocol") or {}).get("tiers")
                   or DEVELOPMENT_TIERS)
    if schedule:
        required |= {c.get("tier") for c in schedule if c.get("tier")}
    return required


# --------------------------------------------------------------------------- #
# Comparator configuration: known paths, profiles, bench-side validation
# (WP9309-D04/D06)
# --------------------------------------------------------------------------- #

def _load_opencode_adapter():
    """Load the bench-local OpenCode adapter from any launch layout.

    Returns the module or None when it is not importable. WP9309-R2-F03: under
    ``python -I <copy>/run.py`` the copy dir is NOT on ``sys.path`` (isolated
    mode implies -P), so the by-name imports fail even when
    ``opencode_adapter.py`` sits beside ``run.py``; fall back to loading the
    sibling ``RUNNER_PATH.parent / "opencode_adapter.py"`` directly via
    ``importlib.util.spec_from_file_location``. The OpenCode arm then fails
    closed only when the module is genuinely absent: an unverifiable wrapper is
    never READY.
    """
    for loader in (lambda: __import__("opencode_adapter"),
                   lambda: __import__("wp9309.opencode_adapter",
                                      fromlist=["opencode_adapter"]),
                   lambda: __import__("bench.wp9309.opencode_adapter",
                                      fromlist=["opencode_adapter"])):
        try:
            return loader()
        except ImportError:
            continue
    # WP9309-R2-F03: sibling-module fallback for an isolated runner copy.
    sibling = RUNNER_PATH.parent / "opencode_adapter.py"
    if sibling.is_file():
        import importlib.util
        try:
            spec = importlib.util.spec_from_file_location(
                "wp9309_opencode_adapter_sibling", sibling)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
        except Exception:
            return None
    return None


def collect_comparator_config(config: dict | None) -> tuple[dict, dict]:
    """([comparators.known_paths], [comparators.profiles]) from config."""
    cfg = config or {}
    comparators_cfg = cfg.get("comparators") or {}
    known_paths = comparators_cfg.get("known_paths") or {}
    profiles = comparators_cfg.get("profiles") or {}
    if not isinstance(known_paths, dict):
        known_paths = {}
    if not isinstance(profiles, dict):
        profiles = {}
    return known_paths, profiles


def validate_comparator_profiles(config: dict | None, probes: dict,
                                endpoint: str) -> dict:
    """Bench-side INDEPENDENT comparator profile validation (WP9309-D06).

    The product ``_has_local_profile`` only inspects declarations; this
    verifies the binary path/SHA-256/version, isolated dirs, exact loopback
    provider/model, disabled external providers, budgets/timeouts and the
    wrapper contract. Declaration-only or incomplete profiles fail closed and
    never schedule comparator cells.
    """
    known_paths, profiles = collect_comparator_config(config)
    adapter = _load_opencode_adapter()
    verified: dict[str, dict] = {}
    probes = probes if isinstance(probes, dict) else {}
    for name in COMPARATOR_HARNESSES:
        profile = profiles.get(name)
        probe = probes.get(name) or {}
        entry: dict = {"verified": False, "issues": [], "profile": None,
                       "probe_status": probe.get("status")}
        if profile is None:
            entry["issues"].append("no comparator profile configured")
            verified[name] = entry
            continue
        if adapter is None:
            entry["issues"].append(
                "opencode adapter module not importable; wrapper contract "
                "cannot be verified")
            verified[name] = entry
            continue
        issues = adapter.validate_profile(profile, endpoint=endpoint)
        # the known path must agree with the profile binary
        known = known_paths.get(name)
        if known and str(known) != str(profile.get("binary_path")):
            issues.append(f"known_paths[{name}] != profile binary_path")
        entry["issues"] = issues
        entry["verified"] = not issues
        isolated_config = str(profile.get("isolated_config") or "")
        config_doc = (Path(isolated_config) / "opencode.wp9309.json") \
            if isolated_config else None
        entry["profile"] = {
            "binary_path": profile.get("binary_path"),
            "binary_sha256": profile.get("binary_sha256"),
            "version": profile.get("version"),
            "config_sha256": sha256_file(config_doc)
            if config_doc is not None and config_doc.is_file() else None,
        }
        verified[name] = entry
    return verified


# --------------------------------------------------------------------------- #
# Preflight: isolation controls, bwrap proof, offline adverse controls
# --------------------------------------------------------------------------- #

def _interpreter_binds() -> list[tuple[str, str]]:
    """Read-only binds so the current interpreter runs inside a bwrap sandbox.

    A venv python is typically a symlink chain (venv bin -> user shim -> base
    interpreter). Every directory along that chain must be bound read-only or
    the sandboxed grader cannot exec the interpreter. The venv prefix is bound
    too so site-packages and pyvenv.cfg resolve.
    """
    binds: list[tuple[str, str]] = []
    seen: set[str] = set()
    prefix = Path(sys.prefix)
    if prefix.is_dir() and str(prefix) not in seen:
        binds.append((str(prefix), str(prefix)))
        seen.add(str(prefix))
    path = Path(sys.executable)
    visited: set[str] = set()
    final = path
    while True:
        parent = str(path.parent)
        if path.parent.is_dir() and parent not in seen:
            binds.append((parent, parent))
            seen.add(parent)
        if not path.is_symlink() or str(path) in visited:
            break
        visited.add(str(path))
        target = Path(os.readlink(str(path)))
        if not target.is_absolute():
            target = path.parent / target
        path = Path(os.path.normpath(str(target)))
    final = path
    # the base CPython install keeps its stdlib in <install-root>/lib; bind the
    # install root (read-only) so bin + lib + share all resolve
    install_root = final.parent.parent
    if install_root.is_dir() and str(install_root) not in seen:
        binds.append((str(install_root), str(install_root)))
        seen.add(str(install_root))
    return binds


def bwrap_smoke() -> dict:
    """Prove disposable bwrap sandbox enforcement on this host."""
    result: dict = {"available": shutil.which("bwrap") is not None, "checks": []}
    if not result["available"]:
        result["ok"] = False
        result["checks"].append({"name": "bwrap-present", "ok": False,
                                 "detail": "bwrap not on PATH"})
        return result
    base = ["bwrap", "--die-with-parent", "--unshare-net", "--dev", "/dev",
            "--proc", "/proc", "--tmpfs", "/tmp", "--ro-bind", "/usr", "/usr"]
    for lib in ("/lib", "/lib64"):
        if Path(lib).exists():
            base += ["--ro-bind", lib, lib]
    if Path("/bin").exists():
        base += ["--ro-bind", "/bin", "/bin"]
    for src, dest in _interpreter_binds():
        base += ["--ro-bind", src, dest]
    # 1. sandbox starts at all
    proc = subprocess.run(base + ["--", "/bin/true"] if Path("/bin/true").exists()
                          else base + ["--", "/usr/bin/true"],
                          capture_output=True, text=True, timeout=30)
    result["checks"].append({"name": "sandbox-starts",
                             "ok": proc.returncode == 0,
                             "detail": proc.stderr.strip()[:200]})
    if proc.returncode != 0:
        result["ok"] = False
        return result
    # 2. network denied inside the sandbox (no host loopback)
    net = (
        "import socket\n"
        "s = socket.socket()\n"
        "s.settimeout(2)\n"
        "try:\n"
        "    s.connect(('127.0.0.1', 11434))\n"
        "    print('CONNECTED')\n"
        "except OSError as e:\n"
        "    print('DENIED', type(e).__name__)\n"
    )
    proc = subprocess.run(base + ["--", sys.executable, "-c", net],
                          capture_output=True, text=True, timeout=30)
    output = (proc.stdout or "").strip()
    result["checks"].append({
        "name": "network-denied",
        "ok": proc.returncode == 0 and output.startswith("DENIED"),
        "detail": output[:200] or proc.stderr.strip()[:200]})
    # 3. ro-bind enforced: writes to /usr fail inside the sandbox
    proc = subprocess.run(
        base + ["--", sys.executable, "-c",
                "open('/usr/wp9309-smoke','w').close()"],
        capture_output=True, text=True, timeout=30)
    result["checks"].append({"name": "ro-bind-enforced",
                             "ok": proc.returncode != 0,
                             "detail": proc.stderr.strip()[:200]})
    # 4. tmpfs writable inside the sandbox
    proc = subprocess.run(
        base + ["--", sys.executable, "-c",
                "open('/tmp/wp9309-smoke','w').write('x')"],
        capture_output=True, text=True, timeout=30)
    result["checks"].append({"name": "tmpfs-writable", "ok": proc.returncode == 0,
                             "detail": proc.stderr.strip()[:200]})
    result["ok"] = all(c["ok"] for c in result["checks"])
    return result


# WP-9309 G6c-prep repair B: post-run honesty residuals. These two items are
# deliberately NOT final-gate blockers: first-useful precision is tracked per
# row/scorecard (exact/bounded/approximate/unobserved mix) and the LH7
# human-intent review happens AFTER the measured attempts
# (validate_human_review_document + report --human-review). Unconditionally
# blocking the final freeze on them made the final-frozen-candidate freeze
# circularly impossible. The gate returns them as explicit NON-BLOCKING
# residuals (gate['residuals'] -> preflight final_qualification / freeze
# inventory) so freeze can PASS once the real inputs are complete, while
# report/scorecard keep marking pending human review as pending/unverified
# and the precision mix honestly — a freeze PASS never claims either item
# resolved.
GATE_RESIDUAL_FIRST_USEFUL_PRECISION = (
    "product gap: first-useful precision is "
    "product-telemetry dependent — comparator arms and any "
    "row without pedacito.actions.v1 telemetry (old rows, LH7 "
    "bench path) provide no product action log, so their "
    "first-useful stays bounded/approximate; adapter "
    "timestamps are required for comparator precision")
GATE_RESIDUAL_LH7_HUMAN_REVIEW = (
    "LH7 human-intent review pending: verified LH7 metrics stay "
    "blocked until independent resolution evidence is imported")
GATE_RESIDUALS = (GATE_RESIDUAL_FIRST_USEFUL_PRECISION,
                  GATE_RESIDUAL_LH7_HUMAN_REVIEW)


def final_readiness_gate(*, config: dict | None = None, candidate: dict,
                         wheels: dict | None = None, models: dict | None,
                         server: dict | None, arms: dict | None,
                         comparator_verification: dict | None,
                         bwrap_ok: bool,
                         environment_specs: dict | None = None,
                         required_weight_tiers: set[str] | None = None) -> dict:
    """WP9309-D02/D05/D16: the fail-closed FINAL qualification gate.

    This gate is deliberately separate from the tooling preflight verdict: a
    passing tooling preflight never certifies qualification. The final phase
    fails closed on every missing REAL input below: candidate wheel identity/
    import isolation, hashed weights for the scheduled tiers, frozen server
    metadata, verified baseline environments, a verified external comparator
    and the bwrap enforcement proof.

    WP-9309 G6c-prep repair B: the first-useful precision gap and the pending
    LH7 human-intent review are POST-RUN items — the precision mix is tracked
    per row/scorecard and the human-intent review is resolved after the
    measured attempts via independently validated evidence
    (validate_human_review_document + report --human-review). They are
    therefore NOT blocking missing inputs (blocking them made the final
    freeze circularly impossible) but are returned as explicit non-blocking
    residuals in ``gate['residuals']``; report/scorecard keep marking them
    honestly, so a final freeze PASS never claims verified LH7 metrics or
    exact full-matrix first-useful precision.
    """
    missing: list[str] = []
    flags = list((candidate or {}).get("missing_flags") or [])
    missing.extend(f"candidate: {flag}" for flag in flags)
    for problem in candidate_import_isolation_problems(candidate or {}):
        if problem not in flags:
            missing.append(f"candidate-import: {problem}")
    if models is None:
        missing.append("weights: not verified at this stage (hashed at freeze)")
    else:
        # WP9309-R2-F07: require hashed weights only for the scheduled primary
        # tiers (35B-optional only when actually scheduled).
        required = required_weight_tiers if required_weight_tiers is not None \
            else set(DEVELOPMENT_TIERS)
        for tier in sorted(required):
            entry = (models or {}).get(tier)
            status = entry.get("weight_hash_status") if isinstance(entry, dict) \
                else None
            if status != "hashed":
                missing.append(f"weights: tier {tier} {status}")
    server = server or {}
    for key in ("backend", "args", "template", "sampling", "reasoning",
                "tools", "effective_context"):
        if server.get(key) in (None, "", [], {}):
            missing.append(f"server: {key} not frozen")
    environment_specs = environment_specs or {}
    for _corpus, arm_list in sorted((arms or {}).items()):
        for arm in arm_list:
            if arm == "candidate":
                continue
            if arm.startswith("baseline_"):
                spec = environment_specs.get(arm) or {}
                if not spec.get("verified"):
                    issues = spec.get("issues") or ["unverified"]
                    missing.append(f"arm {arm}: environment unverified "
                                   f"({'; '.join(map(str, issues))[:160]})")
            else:
                entry = (comparator_verification or {}).get(arm) or {}
                if not entry.get("verified"):
                    missing.append(f"comparator {arm}: profile not fully "
                                   f"verified (declaration-only never schedules)")
    if not any((comparator_verification or {}).get(name, {}).get("verified")
               for name in COMPARATOR_HARNESSES):
        missing.append("final minimum requires one verified external "
                       f"comparator arm ({EXTERNAL_COMPARATOR_LH7_CELLS} LH7 "
                       "cells)")
    if not bwrap_ok:
        missing.append("bwrap sandbox enforcement not proven; unsandboxed "
                       "grading is refused, never a fallback")
    # Product-code gaps/residuals (WP9309-D05/D08). BOTH former product-code
    # gaps are now RESOLVED by their product WPs and are no longer blocking:
    #   - per-step timestamps (WP-9630 @ 2b7541c3): candidate development rows
    #     carry bounded pedacito.actions.v1 action telemetry with an observed
    #     first_useful_action (exact/bounded), consumed by the runner;
    #   - in-product test/holdout subprocess confinement (WP-9629 @
    #     14227d21): evalrun/benchmarks/rubric test+holdout paths run inside
    #     strict confinement.run_confined (bwrap on Linux with a minimal
    #     read-only allowlist; fails closed "confinement-unavailable" without
    #     a qualifying backend — never unsandboxed). Residual, recorded for
    #     honesty and NOT a candidate blocker: the pre-WP-9629 baseline wheels
    #     (v0.9.2/v0.9.5) predate this confinement and stay unconfined when
    #     measured as comparators. The bench's OWN bwrap enforcement for the
    #     LH7 external holdout checks it controls is separate and still fails
    #     closed above when unproven.
    # WP-9309 G6c-prep repair B: the first-useful precision gap and the
    # pending LH7 human-intent review are NOT blocking missing inputs here —
    # both are post-run items (per-row/scorecard precision mix; independent
    # human-review evidence imported after the measured attempts via
    # validate_human_review_document + report --human-review). Blocking the
    # freeze on them was circularly impossible. They are returned as
    # explicit non-blocking residuals (GATE_RESIDUALS) so the final freeze can
    # PASS once the real inputs above are complete, while report/scorecard
    # keep marking them honestly (never weakened). The baseline-wheel
    # confinement residual (pre-WP-9629 wheels measured unconfined as
    # comparators) stays documented in docs/WP9309_LOCAL_BENCHMARKS.md §7.
    return {
        "status": "BLOCKED" if missing else "PASS",
        "missing": missing,
        "residuals": list(GATE_RESIDUALS),
        "note": "tooling preflight is not qualification; the final phase fails "
                "closed on every entry above. Residuals are non-blocking "
                "post-run items tracked per row/scorecard and by report "
                "--human-review; a freeze PASS never claims them resolved",
    }


def run_preflight_checks(config: dict, *, run_negative_controls: bool = True,
                         workdir: Path | None = None) -> dict:
    """All preflight checks. Read-only; no inference anywhere."""
    checks: list[dict] = []

    def add(name: str, ok: bool | None, detail: str, **extra):
        protected = {"name", "ok", "detail", "status"}
        entry = {"name": name,
                 "status": ("PASS" if ok is True else
                            "BLOCKED" if ok is False else "INFO"),
                 "detail": detail}
        entry.update({k: v for k, v in extra.items() if k not in protected})
        checks.append(entry)

    endpoint = (config.get("server") or {}).get("endpoint", "")
    env_problems = check_env_isolation()
    add("env-isolation", not env_problems,
        "; ".join(env_problems) or "no proxy variables or provider credentials "
        "in the environment", violations=env_problems)

    try:
        from pedacito import comparison
        normalized = comparison.validate_local_endpoint(endpoint)
        add("endpoint-loopback", True, f"validated loopback endpoint {normalized}")
    except Exception as exc:
        add("endpoint-loopback", False, f"{type(exc).__name__}: {exc}")

    server: dict = {"endpoint": endpoint}
    try:
        server = collect_server_inventory(endpoint)
        loaded = server.get("loaded_models")
        add("lemonade-health", bool(server.get("status")),
            f"health status={server.get('status')} loaded={loaded}",
            version=server.get("version"))
        add("lemonade-empty-slot", loaded == [],
            f"loaded models: {loaded} (exclusive-use precondition expects none)",
            loaded=loaded)
        installed_ids = {m["id"] for m in server.get("installed_models", [])}
        missing = [TIER_MODEL_IDS[t] for t in DEVELOPMENT_TIERS
                   if TIER_MODEL_IDS[t] not in installed_ids]
        add("tier-model-inventory", not missing,
            "all primary tier models installed" if not missing
            else f"missing tier models: {missing}", missing=missing)
    except Exception as exc:
        add("lemonade-health", False, f"{type(exc).__name__}: {exc}")

    wheels = collect_wheel_identities({
        "v0.9.2": (config.get("wheels") or {}).get("baseline_v092"),
        "v0.9.5": (config.get("wheels") or {}).get("baseline_v095_published"),
    })
    for name, entry in sorted(wheels.items()):
        add(f"baseline-wheel-{name}", bool(entry.get("match")),
            f"sha256={entry.get('sha256')} expected={entry.get('expected_sha256')}")

    # WP9309-D09: preflight verifies configured non-candidate arm environments
    # (frozen baseline wheel SHA + venv -I import origin/version/no source
    # tree). Comparator arms are validated through the profile validation.
    environments = config.get("environments") or {}
    arm_env_results: dict[str, dict] = {}
    for arm, env_spec in sorted(environments.items()):
        if arm in COMPARATOR_HARNESSES:
            continue
        arm_env_results[arm] = probe_arm_environment(
            arm, env_spec, source_roots=_source_roots(config))
    for arm, result in sorted(arm_env_results.items()):
        add(f"arm-environment-{arm}", bool(result.get("verified")),
            "; ".join(result.get("issues") or []) or
            "baseline wheel SHA + venv import origin verified",
            issues=result.get("issues"), probe=result.get("probe"))

    known_paths, profiles = collect_comparator_config(config)
    comparator_verification: dict = {}
    try:
        from pedacito import comparison
        # WP9309-D06: wire configured known_paths/profiles into the probe and
        # validate profiles bench-side (independent of product declarations).
        probes = comparison.probe_comparators(known_paths=known_paths,
                                              profiles=profiles)
        comparator_verification = validate_comparator_profiles(
            config, probes, endpoint)
        add("comparator-probes", True,
            "offline probe complete (no model calls); bench-side profile "
            "validation independent of product declarations",
            probes={k: v.get("status") for k, v in (probes or {}).items()},
            profile_validation={k: {"verified": v.get("verified"),
                                    "issues": v.get("issues")}
                                for k, v in comparator_verification.items()},
            note="BLOCKED_INCOMPATIBLE/BLOCKED_UNAVAILABLE reported honestly; "
                 "no hosted fallback; declaration-only profiles never READY")
    except Exception as exc:
        probes = {"error": f"{type(exc).__name__}: {exc}"}
        add("comparator-probes", False, str(exc))

    sandbox = bwrap_smoke()
    add("bwrap-sandbox", sandbox.get("ok"),
        "disposable sandbox enforcement verified" if sandbox.get("ok")
        else "bwrap enforcement incomplete; bwrap-dependent graders BLOCKED",
        **{k: v for k, v in sandbox.items() if k != "ok"})

    # WP9309-D02/D16: candidate identity is conditional — editable/source
    # imports and missing/mismatched wheel provenance are BLOCKED, never PASS.
    candidate = collect_candidate_identity(config)
    identity_problems = candidate_import_isolation_problems(candidate)
    candidate_ok = not candidate["missing_flags"] and not identity_problems
    add("candidate-identity", candidate_ok,
        f"pedacito {candidate['version']} via {candidate['install_mode']} "
        f"@ {candidate['source_commit']}"
        + (f"; issues: {'; '.join(candidate['missing_flags'] + identity_problems)[:200]}"
           if not candidate_ok else ""),
        **candidate)

    dev_manifest_path = (config.get("paths") or {}).get("development_manifest")
    lh7_path = (config.get("paths") or {}).get("lh7_corpus")
    dev_manifest, dev_errors = verify_development_manifest_file(dev_manifest_path) \
        if dev_manifest_path else ({}, ["no development manifest configured"])
    add("development-corpus-identity", not dev_errors,
        "; ".join(dev_errors) or f"frozen manifest verified ({DEV_MANIFEST_SHA256[:12]}…)",
        errors=dev_errors)
    lh7_corpus, lh7_errors = import_lh7_corpus(lh7_path) if lh7_path \
        else ({}, ["no LH7 corpus configured"])
    add("lh7-corpus-identity", not lh7_errors,
        "; ".join(lh7_errors[:4]) or f"LH7 corpus verified ({LH7_CORPUS_SHA[:12]}…, "
        f"{len(lh7_corpus.get('tasks', []))} tasks)", errors=lh7_errors[:8])

    holdout_paths = [p for p in (dev_manifest_path, lh7_path)
                     if p and "0.9.8" in str(p) or (p and "holdout" in str(p).lower())]
    add("v098-holdout-guard", not holdout_paths,
        "no v0.9.8 competitive holdout path configured or read",
        suspicious=holdout_paths)

    controls: dict = {}
    if run_negative_controls:
        try:
            base = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="wp9309-preflight-"))
            from pedacito import evalrun
            controls = evalrun.run_negative_controls(base)
            add("offline-negative-controls", bool(controls.get("ok")),
                "tamper/timeout/false-success/no-edit/repeated-root/no-solve "
                "controls behave as frozen",
                controls={k: {"passed": v.get("row", {}).get("passed"),
                              "failure": v.get("row", {}).get("failure")}
                          for k, v in (controls.get("controls") or {}).items()})
        except Exception as exc:
            add("offline-negative-controls", False, f"{type(exc).__name__}: {exc}")

    # WP9309-D01: outside-repo checks use the CONFIGURED source-repo roots (the
    # runner copy may legitimately live outside the repo).
    evidence_root = (config.get("paths") or {}).get("evidence_root")
    roots = _source_roots(config)
    resolved_evidence = Path(str(evidence_root)).resolve() if evidence_root \
        else None
    inside_repo = bool(resolved_evidence) and any(
        resolved_evidence == root or root in resolved_evidence.parents
        for root in roots)
    outside_repo = bool(evidence_root) and not inside_repo
    add("evidence-outside-repo", outside_repo,
        f"evidence_root={evidence_root}; source_roots={[str(r) for r in roots]}")

    # WP9309-D16: the final qualification gate is SEPARATE from the tooling
    # preflight verdict below.
    preflight_specs = dict(arm_env_results)
    final_gate = final_readiness_gate(
        config=config, candidate=candidate, wheels=wheels, models=None,
        server=config.get("server") or {},
        arms=resolve_arms(probes, environments, comparator_verification),
        comparator_verification=comparator_verification,
        bwrap_ok=bool(sandbox.get("ok")),
        environment_specs=preflight_specs)

    statuses = [c["status"] for c in checks]
    report = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "gate": GATE,
        "runner_version": RUNNER_VERSION,
        "runner_file_sha256": RUNNER_FILE_SHA256,
        "generated_utc": utc_now_iso(),
        "inference_performed": False,
        "hosted_calls": 0,
        "checks": checks,
        "summary": {
            "pass": statuses.count("PASS"),
            "blocked": statuses.count("BLOCKED"),
            "info": statuses.count("INFO"),
        },
        "server": server,
        "wheels": wheels,
        "comparator_probes": probes,
        "comparator_profile_validation": comparator_verification,
        "sandbox": sandbox,
        "candidate": candidate,
        "negative_controls": {
            "ok": bool(controls.get("ok")),
            "controls": sorted((controls.get("controls") or {}).keys()),
        },
        "verdict": ("PASS" if "BLOCKED" not in statuses and "FAIL" not in statuses
                    else "PASS_WITH_BLOCKED" if "FAIL" not in statuses else "FAIL"),
        "final_qualification": final_gate,
    }
    return report


# --------------------------------------------------------------------------- #
# Freeze: the outer execution manifest for both corpora and actual runs
# --------------------------------------------------------------------------- #

def build_frozen_manifest(*, run_id: str, measurement_phase: str,
                          dev_manifest: dict, dev_registry: dict,
                          lh7_corpus: dict, candidate: dict,
                          baseline_wheels: dict, server: dict, hardware: dict,
                          models: dict, comparators: dict,
                          arms: dict[str, list[str]],
                          dev_source_path: str | None = None,
                          lh7_source_path: str | None = None,
                          tiers: tuple[str, ...] = DEVELOPMENT_TIERS,
                          contexts: tuple[int, ...] = PRIMARY_CONTEXTS,
                          repetitions: int = REPETITIONS,
                          frozen_at: str | None = None,
                          environment_specs: dict | None = None,
                          config_sha256: str | None = None,
                          comparator_verification: dict | None = None,
                          ) -> tuple[dict, list[dict], list[str]]:
    """Pure builder: (manifest, schedule, errors). No I/O, no timestamps
    beyond the injected frozen_at, so tests can drive it with synthetic data."""
    errors: list[str] = []

    dev_items = []
    for item in dev_registry.get("items", []):
        dev_items.append({
            "task_key": f"{item['suite']}:{item['id']}",
            "suite": item["suite"],
            "id": item["id"],
            "fixture_sha256": item.get("fixture_sha256"),
            "grader_sha256": item.get("grader_sha256"),
            "task_sha256": item.get("task_sha256"),
        })
    lh7_items = []
    for task in lh7_corpus.get("tasks", []):
        lh7_items.append({
            "task_key": f"lh7:{task['id']}",
            "category": task.get("category"),
            "turns": len(task.get("turns") or []),
            "fixture_sha256": lh7_fixture_digest(task),
            "grader_sha256": lh7_grader_digest(task),
            "intent_sha256": lh7_intent_digest(task),
            "model_tiers": sorted(task.get("model_tiers") or []),
        })

    corpora = {
        "development": {
            "task_count": len(dev_items),
            "suite_counts": DEV_EXPECTED_SUITES,
            "tasks": dev_items,
            "source_manifest_sha256": DEV_MANIFEST_SHA256,
            "source_registry_sha256": DEV_REGISTRY_SHA256,
            "source_manifest_path": dev_source_path,
        },
        "lh7": {
            "task_count": len(lh7_items),
            "suite_id": lh7_corpus.get("suite_id"),
            "tasks": lh7_items,
            "source_corpus_sha256": LH7_CORPUS_SHA,
            "source_path": lh7_source_path,
            "protected_bodies": "kept outside the repository in the "
                                "hash-verified source corpus; only digests "
                                "and prompts/workspace files are exposed",
        },
    }
    if len(dev_items) != DEV_EXPECTED_COUNT:
        errors.append(f"development corpus must carry {DEV_EXPECTED_COUNT} tasks, "
                      f"got {len(dev_items)}")
    if len(lh7_items) != LH7_EXPECTED_COUNT:
        errors.append(f"LH7 corpus must carry {LH7_EXPECTED_COUNT} tasks, "
                      f"got {len(lh7_items)}")
    all_keys = [i["task_key"] for i in dev_items + lh7_items]
    if len(all_keys) != len(set(all_keys)):
        errors.append("duplicate task keys across corpora")
    for item in dev_items + lh7_items:
        ident = str(item["task_key"]).lower()
        if "unseen" in ident or "holdout" in ident:
            errors.append(f"protected task in frozen manifest: {item['task_key']}")

    dev_order = [i["task_key"] for i in dev_items]
    random.Random(SEED).shuffle(dev_order)
    lh7_order = [i["task_key"] for i in lh7_items]
    random.Random(SEED).shuffle(lh7_order)

    schedule = derive_schedule(
        seed=SEED,
        corpora={"development": [i["task_key"] for i in dev_items],
                 "lh7": [i["task_key"] for i in lh7_items]},
        arms=arms, tiers=tiers, contexts=contexts, repetitions=repetitions)

    protocol = {
        "seed": SEED,
        "tiers": list(tiers),
        "optional_tier_35b": OPTIONAL_TIER_35B,
        "contexts": list(contexts),
        "extension_contexts": list(EXTENSION_CONTEXTS),
        "extension_policy": "32768-context and optional 35B observations run as "
                            "separately budgeted extensions; no extrapolation",
        "repetitions": REPETITIONS,
        "cold_warm_order": list(COLD_WARM_ORDER),
        "cold_warm_policy": "repetition 0 runs cold after explicit unload and "
                            "empty-health verification; repetitions 1..n run warm "
                            "against the same loaded model with fresh workspace, "
                            "session and profile state",
        "task_order_development": dev_order,
        "task_order_lh7": lh7_order,
        "task_order_policy": "one seeded shuffle per corpus, identical across "
                             "arms/tiers/contexts so cells stay paired",
        "limits": {
            "wall_clock_timeout_s": WALL_CLOCK_TIMEOUT_S,
            "grader_timeout_s": GRADER_TIMEOUT_S,
            "max_repair_rounds": MAX_REPAIR_ROUNDS,
            "retry_cap": RETRY_CAP,
            "hosted_spend_cap_usd": HOSTED_SPEND_CAP_USD,
            "max_concurrent_tasks": MAX_CONCURRENT_TASKS,
        },
        "retry_policy": {
            "eligible_failures": list(ELIGIBLE_RETRY_FAILURES),
            "rule": "retries apply only to declared eligible infrastructure "
                    "failures; graded outcomes are never retried; a retry never "
                    "substitutes for a scheduled repetition; first failures and "
                    "unsuccessful retries are preserved",
        },
        "first_useful_action_definition": FIRST_USEFUL_ACTION_DEFINITION,
        "grading_rules": {
            "development": "independent grading via evalrun.run_task / "
                           "benchmarks.run_rubric_task / benchmarks.run_benchmark "
                           "with protected-file checks; builds require the real "
                           "scaffold generation path and frozen model-test plus "
                           "hidden-rubric results",
            "lh7": "external holdout checks, preservation constraints, forbidden "
                   "paths and answer assertions graded independently; human "
                   "intent rubrics stay pending until resolved and never count "
                   "as automated passes",
        },
        "synthetic_generator_policy": "never substituted for scored rows; the "
                                      "build lane uses the real scaffold path",
        "permissions": {
            "network": "denied except the exact frozen loopback endpoint",
            "hosted_network": "denied",
            "personal_config": "not reused; isolated HOME/XDG instance",
            "workspace": "disposable per-attempt copy recreated from a validated "
                         "clean snapshot",
            "shell": "bounded to the workspace copy",
        },
        "telemetry": {
            "vram": "periodic sysfs sampling while readable; otherwise null "
                    "with explicit missing flags (WP9309-D12)",
            "rss": "resource.getrusage per attempt",
            "sampling_interval_s": 0.5,
            "first_useful_action": "product pedacito.actions.v1 "
                                   "first_useful_action consumed when "
                                   "observed (exact/bounded precision, "
                                   "product missing flags preserved); "
                                   "runner request/return bound fallback "
                                   "(always approximate) for rows without "
                                   "product telemetry (WP-9630 consumer)",
        },
    }

    # WP9309-D03: per-arm expected artifact identity map frozen in the
    # manifest; receipt validation compares every receipt against its arm.
    candidate_entry = candidate if isinstance(candidate, dict) else {}
    baseline_entries = baseline_wheels if isinstance(baseline_wheels, dict) else {}
    v092 = baseline_entries.get("v0.9.2") or {}
    v095 = baseline_entries.get("v0.9.5") or {}
    artifact_identities = {
        "candidate": {"wheel_sha256": candidate_entry.get("wheel_sha256"),
                      "version": candidate_entry.get("version")},
        "baseline_v092": {
            "wheel_sha256": v092.get("sha256") or BASELINE_V092_WHEEL_SHA256,
            "version": "0.9.2",
            "verified": bool(v092.get("match")),
        },
        "baseline_v095": {
            "wheel_sha256": v095.get("sha256") or BASELINE_V095_WHEEL_SHA256,
            "version": "0.9.5",
            "verified": bool(v095.get("match")),
        },
    }
    for name in COMPARATOR_HARNESSES:
        verification = (comparator_verification or {}).get(name) or {}
        if verification.get("verified"):
            profile = verification.get("profile") or {}
            artifact_identities[name] = {
                "binary_sha256": profile.get("binary_sha256"),
                "version": profile.get("version"),
                "config_sha256": profile.get("config_sha256"),
                "verified": True,
            }

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "gate": GATE,
        "runner_version": RUNNER_VERSION,
        # WP9309-D01/D02: exact runner binary identity in the manifest.
        "runner": {"version": RUNNER_VERSION,
                   "file_sha256": RUNNER_FILE_SHA256},
        "measurement_phase": measurement_phase,
        "phase_note": ("development calibration at the planning commit; final G6c "
                       "requires the exact G6b/WP-9628 frozen distribution and "
                       "fresh qualification"
                       if measurement_phase == "development-calibration" else
                       "final frozen candidate"),
        "frozen_at_utc": frozen_at or utc_now_iso(),
        "run_id": run_id,
        "corpora": corpora,
        "candidate": candidate,
        "baselines": baseline_wheels,
        "models": models,
        "server": server,
        "hardware": hardware,
        "protocol": protocol,
        "comparators": comparators,
        # WP9309-D06/D09/D10: verified environment/command/profile specs and
        # the config hash are frozen; execute must match them (no drift).
        "comparator_verification": comparator_verification or {},
        "environment_specs": environment_specs or {},
        "config_sha256": config_sha256,
        "artifact_identities": artifact_identities,
        "arms": arms,
        "extensions": {
            "context_32768": "unexecuted-by-default",
            "tier_35b_optional": "unexecuted-by-default",
            "comparator_arms": "scheduled only when READY with verified isolated "
                               "local profile",
            "hosted_hybrid_lanes": "unexecuted (forbidden)",
        },
        "schedule_counts": {
            "core_cells": CORE_SCHEDULE_CELLS,
            "final_minimum_cells": FINAL_MIN_SCHEDULE_CELLS,
            "optional_cells": OPTIONAL_SCHEDULE_CELLS,
            "external_comparator_lh7_cells": EXTERNAL_COMPARATOR_LH7_CELLS,
        },
        "schedule_sha256": sha256_json(schedule),
    }
    manifest["manifest_sha256"] = sha256_json(manifest)
    return manifest, schedule, errors


def validate_frozen_manifest(manifest: dict, schedule: list[dict]) -> list[str]:
    errors: list[str] = []
    if manifest.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version must be 1")
    if manifest.get("work_package") != WORK_PACKAGE or manifest.get("gate") != GATE:
        errors.append("work_package/gate must be WP-9309/G6c")
    payload = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    if manifest.get("manifest_sha256") != sha256_json(payload):
        errors.append("manifest_sha256 does not match contents")
    corpora = manifest.get("corpora") or {}
    dev = corpora.get("development") or {}
    lh7 = corpora.get("lh7") or {}
    if dev.get("task_count") != DEV_EXPECTED_COUNT:
        errors.append("development corpus count wrong")
    if lh7.get("task_count") != LH7_EXPECTED_COUNT:
        errors.append("LH7 corpus count wrong")
    keys = set()
    for corpus in (dev, lh7):
        for item in corpus.get("tasks", []):
            key = item.get("task_key")
            if not key or key in keys:
                errors.append(f"duplicate/empty task key {key!r}")
            keys.add(key)
            ident = str(key).lower()
            if "unseen" in ident or "holdout" in ident:
                errors.append(f"protected task key {key!r}")
    protocol = manifest.get("protocol") or {}
    if protocol.get("seed") != SEED:
        errors.append("protocol seed must be 20260903")
    limits = protocol.get("limits") or {}
    for key, value in (("wall_clock_timeout_s", WALL_CLOCK_TIMEOUT_S),
                       ("grader_timeout_s", GRADER_TIMEOUT_S),
                       ("max_repair_rounds", MAX_REPAIR_ROUNDS),
                       ("retry_cap", RETRY_CAP),
                       ("hosted_spend_cap_usd", HOSTED_SPEND_CAP_USD),
                       ("max_concurrent_tasks", MAX_CONCURRENT_TASKS)):
        if limits.get(key) != value:
            errors.append(f"protocol.limits.{key} must be {value}")
    endpoint = ((manifest.get("server") or {}).get("endpoint") or "")
    try:
        from pedacito import comparison
        comparison.validate_local_endpoint(endpoint)
    except Exception as exc:
        errors.append(f"server endpoint invalid: {exc}")
    if manifest.get("schedule_sha256") != sha256_json(schedule):
        errors.append("schedule_sha256 does not match schedule contents")
    # WP9309-D10: schedule harness labels must be the actual arm identities.
    for cell in schedule:
        expected_harness = ARM_HARNESSES.get(cell.get("arm"), cell.get("arm"))
        if cell.get("harness") != expected_harness:
            errors.append(f"cell {cell.get('cell_id')}: harness label "
                          f"{cell.get('harness')!r} != {expected_harness!r}")
            break
    # WP9309-D01/D02: runner identity, config hash and artifact map structure.
    runner = manifest.get("runner")
    if isinstance(runner, dict):
        if runner.get("version") != RUNNER_VERSION:
            errors.append("runner.version does not match this runner build")
        if runner.get("file_sha256") and RUNNER_FILE_SHA256 and \
                runner.get("file_sha256") != RUNNER_FILE_SHA256:
            errors.append("runner.file_sha256 does not match this runner copy")
    config_sha = manifest.get("config_sha256")
    if config_sha and not (isinstance(config_sha, str)
                           and len(config_sha) == 64):
        errors.append("config_sha256 must be a 64-hex digest or absent")
    identities = manifest.get("artifact_identities")
    if isinstance(identities, dict):
        for arm, entry in identities.items():
            if not isinstance(entry, dict):
                errors.append(f"artifact_identities[{arm}] is not a dict")
    elif identities is not None:
        errors.append("artifact_identities must be a map")
    # WP9309-D02: the final phase fails closed on incomplete provenance.
    if manifest.get("measurement_phase") == FINAL_PHASE:
        candidate = manifest.get("candidate") or {}
        wheel_sha = candidate.get("wheel_sha256")
        if not (isinstance(wheel_sha, str) and len(wheel_sha) == 64):
            errors.append("final phase requires a 64-hex candidate wheel_sha256")
        if candidate.get("editable") or candidate.get("resolves_to_repo_tree"):
            errors.append("final phase refuses an editable/source candidate")
        if candidate.get("missing_flags"):
            errors.append(f"final phase candidate blocked: "
                          f"{candidate['missing_flags']}")
        # WP9309-R2-F07: require hashed weights only for the scheduled primary
        # tiers (35B-optional only when actually scheduled).
        for tier in sorted(_final_required_weight_tiers(manifest, schedule)):
            entry = (manifest.get("models") or {}).get(tier)
            if not isinstance(entry, dict) or \
                    entry.get("weight_hash_status") != "hashed":
                errors.append(f"final phase: weights tier {tier} not hashed")
        server = manifest.get("server") or {}
        for key in ("backend", "args", "template", "sampling", "reasoning",
                    "tools", "effective_context"):
            if server.get(key) in (None, "", [], {}):
                errors.append(f"final phase: server.{key} not frozen")
        if not config_sha:
            errors.append("final phase requires the frozen config hash")
        identities = manifest.get("artifact_identities") or {}
        for arm in {c.get("arm") for c in schedule}:
            entry = identities.get(arm)
            if not isinstance(entry, dict) or not entry.get("wheel_sha256") \
                    and not entry.get("binary_sha256"):
                errors.append(f"final phase: arm {arm} lacks a frozen artifact "
                              f"identity")
    return errors


def _verified_env_spec(env, arm: str | None = None) -> bool:
    """WP9309-D09: only the full strict dict schema counts as a verified arm
    environment — baseline arms need command + wheel_sha256 + version,
    comparator arms need command + binary_sha256 + version. A bare path
    string — or any dict missing a required key — is unverified and never
    schedules/executes."""
    if not isinstance(env, dict):
        return False
    keys = COMPARATOR_ENV_REQUIRED_KEYS if arm in COMPARATOR_HARNESSES \
        else ARM_ENV_REQUIRED_KEYS
    return all(env.get(k) for k in keys)


def resolve_arms(comparators: dict, environments: dict,
                 comparator_verification: dict | None = None) -> dict[str, list[str]]:
    """Arm schedule per corpus. Comparator arms join ONLY when fully READY:
    product probe READY+compatible AND bench-side independent profile
    verification AND a verified strict-dict environment spec (WP9309-D06/D09/
    D10). A bare path string or a declaration-only profile never schedules. An
    unavailable comparator is recorded, never replaced by hosted inference."""
    arms = {"development": ["candidate"], "lh7": ["candidate", "baseline_v092"]}
    comparators = comparators if isinstance(comparators, dict) else {}
    verification = comparator_verification \
        if isinstance(comparator_verification, dict) else {}
    for name in COMPARATOR_HARNESSES:
        probe = comparators.get(name) or {}
        entry = verification.get(name) or {}
        env = environments.get(name)
        if probe.get("status") == "READY" and probe.get("compatible") \
                and entry.get("verified") and _verified_env_spec(env, name):
            arms["lh7"].append(name)
    if _verified_env_spec(environments.get("baseline_v095"), "baseline_v095"):
        arms["lh7"].append("baseline_v095")
    return arms


def resolve_arm_spec(arm: str, config: dict) -> dict:
    """Decide how a cell's arm executes — the single guard that keeps a
    non-candidate arm from ever running candidate code (plan §4B: never modify
    candidate behavior to make an older baseline appear compatible).

    WP9309-D09: a non-candidate arm executes ONLY with the strict
    ``[environments.<arm>]`` dict schema (command + wheel_sha256 + version;
    optional adapter/python/venv/isolated dirs/config hash). A bare path or an
    incomplete dict is ``…-arm-unverified`` and can never execute.

    Returns {"kind": "candidate"} for the candidate arm; {"kind": "isolated",
    "env", "artifact"} for a non-candidate arm with a verified isolated
    environment/command; or {"kind": "blocked", "reason", "detail"} when the
    environment is absent (…-arm-unconfigured) or unverified
    (…-arm-unverified).
    """
    if arm == "candidate":
        return {"kind": "candidate"}
    environments = (config or {}).get("environments") or {}
    env = environments.get(arm)
    if not env:
        return {"kind": "blocked", "reason": f"{arm}-arm-unconfigured",
                "artifact": None,
                "detail": "no isolated baseline environment/adapter configured; "
                          "candidate harness must never stand in for this arm"}
    if isinstance(env, dict):
        command = env.get("command")
        if arm in COMPARATOR_HARNESSES:
            # comparator arms carry a BINARY identity, never a wheel
            binary_sha = env.get("binary_sha256")
            version = env.get("version")
            if command and binary_sha and version:
                install_path = command[0] if isinstance(command, list) \
                    else command
                return {"kind": "isolated", "env": env,
                        "artifact": {"binary_sha256": binary_sha,
                                     "version": version,
                                     "install_path": install_path,
                                     "arm": arm,
                                     "adapter": env.get("adapter") or ""}}
            return {"kind": "blocked", "reason": f"{arm}-arm-unverified",
                    "artifact": None,
                    "detail": "comparator environment lacks the verified "
                              "dispatch contract (command + binary_sha256 + "
                              "version); candidate harness must never stand in"}
        wheel_sha = env.get("wheel_sha256")
        version = env.get("version")
        python = env.get("python") or env.get("venv") or env.get("path")
        if command and wheel_sha and version:
            return {"kind": "isolated", "env": env,
                    "artifact": {"wheel_sha256": wheel_sha,
                                 "version": version,
                                 "install_path": python, "arm": arm,
                                 "adapter": env.get("adapter") or ""}}
        return {"kind": "blocked", "reason": f"{arm}-arm-unverified",
                "artifact": None,
                "detail": "isolated environment lacks the verified dispatch "
                          "contract (command + wheel_sha256 + version); "
                          "candidate harness must never stand in"}
    return {"kind": "blocked", "reason": f"{arm}-arm-unverified",
            "artifact": None,
            "detail": "environment given as a bare path without a verified "
                      "dispatch command"}


def probe_arm_environment(arm: str, env_spec, *, source_roots=None) -> dict:
    """Offline verification of a non-candidate arm environment (WP9309-D09).

    Checks the strict dict schema, the declared wheel SHA against the frozen
    baseline identity (v0.9.2 ``09d90fe8…1b2d``), the optional wheel file hash,
    and probes the venv interpreter with ``-I`` so the baseline code's ACTUAL
    import origin/version is recorded — never the candidate source tree.
    """
    result: dict = {"arm": arm, "verified": False, "issues": [], "probe": None,
                    "spec": env_spec if isinstance(env_spec, dict) else None}
    issues = result["issues"]
    if not isinstance(env_spec, dict):
        issues.append("env spec is not a dict (bare paths are unverified)")
        return result
    missing = [k for k in ARM_ENV_REQUIRED_KEYS if not env_spec.get(k)]
    if missing:
        issues.append(f"env spec missing required keys: {missing}")
    wheel_sha = env_spec.get("wheel_sha256")
    expected = {"baseline_v092": BASELINE_V092_WHEEL_SHA256,
                "baseline_v095": BASELINE_V095_WHEEL_SHA256}.get(arm)
    if expected and wheel_sha != expected:
        issues.append(f"wheel_sha256 {str(wheel_sha)[:12]}… != frozen baseline "
                      f"{expected[:12]}…")
    wheel_path = env_spec.get("wheel_path")
    if wheel_path:
        p = Path(str(wheel_path))
        if not p.is_file():
            issues.append(f"wheel file missing: {wheel_path}")
        elif wheel_sha and sha256_file(p) != wheel_sha:
            issues.append("wheel file sha256 does not match the declared "
                          "wheel_sha256")
    python = env_spec.get("python")
    if not python and env_spec.get("venv"):
        python = str(Path(str(env_spec["venv"])) / "bin" / "python")
    if python:
        probe_env = {k: v for k, v in os.environ.items()
                     if k not in CREDENTIAL_ENV_VARS and k not in PROXY_ENV_VARS
                     and not any(k.startswith(p)
                                 for p in COMPARATOR_ENV_PREFIXES)}
        for key, var in (("home", "HOME"), ("config", "XDG_CONFIG_HOME"),
                         ("state", "XDG_STATE_HOME"),
                         ("data", "XDG_DATA_HOME"),
                         ("cache", "XDG_CACHE_HOME")):
            if env_spec.get(key):
                probe_env[var] = str(env_spec[key])
        probe_cmd = [str(python), "-I", "-c",
                     "import pedacito; print(pedacito.__file__); "
                     "print(getattr(pedacito, '__version__', ''))"]
        try:
            proc = subprocess.run(
                probe_cmd, capture_output=True, text=True, timeout=60,
                env=probe_env, cwd=str(env_spec.get("home") or Path(".")),
                stdin=subprocess.DEVNULL)
            lines = (proc.stdout or "").strip().splitlines()
            if proc.returncode != 0 or len(lines) < 2:
                issues.append(f"venv import probe failed: "
                              f"{(proc.stderr or '').strip()[:160]}")
            else:
                import_path = lines[0].strip()
                version = lines[1].strip()
                result["probe"] = {"import_path": import_path,
                                   "version": version,
                                   "python": str(python)}
                if "site-packages" not in import_path:
                    issues.append(f"baseline import not under venv "
                                  f"site-packages: {import_path}")
                if env_spec.get("venv") and \
                        not _resolves_under(import_path,
                                            Path(str(env_spec["venv"]))):
                    issues.append(f"baseline import not under the declared "
                                  f"venv: {import_path}")
                roots = [str(r) for r in (source_roots
                                          if source_roots is not None
                                          else _source_roots(None))]
                for root in roots:
                    # WP9309-R2-F05: path-relative ancestry, not substring.
                    if _resolves_under(import_path, root):
                        issues.append(f"baseline import resolves under source "
                                      f"root {root}: {import_path}")
                expected_version = env_spec.get("expected_version")
                if expected_version and version != expected_version:
                    issues.append(f"baseline version {version} != expected "
                                  f"{expected_version}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            issues.append(f"venv import probe error: {type(exc).__name__}")
    else:
        issues.append("no python/venv configured for the import-origin probe")
    result["verified"] = not issues
    return result


def _tier_band(model_id: str) -> str:
    """Map a model id to the pedacito config tier band
    (tiny/small/medium/large) so make_cfg does not hardcode 'small'."""
    mid = (model_id or "").lower()
    if "35b" in mid or "27b" in mid:
        return "large"
    if "14b" in mid:
        return "medium"
    if "9b" in mid:
        return "small"
    if "4b" in mid:
        return "tiny"
    return "small"


def cmd_freeze(args) -> int:
    config = load_config(args.config)
    out = Path(args.out)
    _require_outside_repo(out, roots=_source_roots(config))
    phase = args.phase or "development-calibration"
    # WP9309-D02: --force and weight-hash skipping are refused in the final
    # phase — a final freeze can never be forced past missing provenance.
    if phase == FINAL_PHASE and (args.force or args.skip_weight_hashes):
        print("freeze error: --force/--skip-weight-hashes are refused in the "
              f"{FINAL_PHASE} phase", file=sys.stderr)
        return 2
    dev_manifest_path = (config.get("paths") or {}).get("development_manifest")
    lh7_path = (config.get("paths") or {}).get("lh7_corpus")
    dev_manifest, dev_errors = verify_development_manifest_file(dev_manifest_path) \
        if dev_manifest_path else ({}, ["no development manifest configured"])
    dev_registry, reg_errors = load_development_registry()
    corpus_errors = dev_errors + reg_errors
    # cross-check the live registry against the frozen manifest (suite:id keys,
    # digests) so a drifted/tampered registry fails the freeze (plan §3.5)
    if dev_manifest and not reg_errors:
        corpus_errors += cross_check_development_registry(dev_registry,
                                                          dev_manifest)
    if not args.force and corpus_errors:
        for err in corpus_errors:
            print(f"corpus error: {err}", file=sys.stderr)
        print("refusing to freeze with corpus identity errors "
              "(use --force only for offline dry freezes)", file=sys.stderr)
        return 2
    lh7_corpus, lh7_errors = import_lh7_corpus(lh7_path) if lh7_path \
        else ({}, ["no LH7 corpus configured"])
    corpus_errors += lh7_errors
    if not args.force and corpus_errors:
        for err in corpus_errors:
            print(f"corpus error: {err}", file=sys.stderr)
        return 2

    try:
        config_sha = sha256_file(args.config)
    except OSError:
        config_sha = None
    candidate = collect_candidate_identity(config, config_sha256=config_sha)
    wheels = collect_wheel_identities({
        "v0.9.2": (config.get("wheels") or {}).get("baseline_v092"),
        "v0.9.5": (config.get("wheels") or {}).get("baseline_v095_published"),
    })
    server_cfg = config.get("server") or {}
    # WP9309-D02: server backend/args/template/sampling/reasoning/tools/
    # effective-context are frozen from config (final phase requires them).
    server = {"endpoint": server_cfg.get("endpoint", ""),
              "version": None,
              "backend": server_cfg.get("backend"),
              "args": server_cfg.get("args"),
              "template": server_cfg.get("template"),
              "sampling": server_cfg.get("sampling"),
              "reasoning": server_cfg.get("reasoning"),
              "tools": server_cfg.get("tools"),
              "effective_context": server_cfg.get("effective_context"),
              "note": "server details refreshed at execute time; unavailable "
                      "fields recorded explicitly"}
    try:
        inventory = collect_server_inventory(server["endpoint"])
        server["version"] = inventory.get("version")
        server["health_snapshot"] = {
            "loaded_models": inventory.get("loaded_models"),
            "max_models": inventory.get("max_models"),
        }
    except Exception as exc:
        server["health_error"] = f"{type(exc).__name__}: {exc}"
    hardware = collect_hardware()
    models = collect_model_weights(config.get("model_files") or {},
                                   skip=bool(args.skip_weight_hashes))
    known_paths, profiles = collect_comparator_config(config)
    try:
        from pedacito import comparison
        comparators = comparison.probe_comparators(known_paths=known_paths,
                                                   profiles=profiles)
    except Exception as exc:
        comparators = {"error": f"{type(exc).__name__}: {exc}"}
    # WP9309-D06: bench-side independent profile validation; declaration-only
    # profiles never reach READY.
    comparator_verification = validate_comparator_profiles(
        config, comparators, server["endpoint"])

    environments = config.get("environments") or {}
    arms = resolve_arms(comparators, environments, comparator_verification)
    # WP9309-D09/D10: verify and freeze the environment specs; the final phase
    # fails if a required baseline environment is unverified.
    source_roots = _source_roots(config)
    environment_specs: dict[str, dict] = {}
    for arm, env_spec in sorted(environments.items()):
        if arm in COMPARATOR_HARNESSES:
            entry = comparator_verification.get(arm) or {}
            environment_specs[arm] = {
                "spec": env_spec if isinstance(env_spec, dict) else None,
                "verified": bool(entry.get("verified")),
                "issues": list(entry.get("issues") or []),
                "probe": {"profile": entry.get("profile")},
            }
        else:
            environment_specs[arm] = probe_arm_environment(
                arm, env_spec, source_roots=source_roots)
    if phase == FINAL_PHASE:
        for arm in arms.get("lh7", []):
            if arm == "candidate":
                continue
            spec = environment_specs.get(arm) or {}
            if not spec.get("verified"):
                print(f"freeze error: final phase arm {arm} environment "
                      f"unverified: {spec.get('issues')}", file=sys.stderr)
                return 2

    run_id = args.run_id or f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-freeze"
    manifest, schedule, errors = build_frozen_manifest(
        run_id=run_id, measurement_phase=phase,
        dev_manifest=dev_manifest, dev_registry=dev_registry,
        lh7_corpus=lh7_corpus, candidate=candidate, baseline_wheels=wheels,
        server=server, hardware=hardware, models=models,
        comparators=comparators, arms=arms,
        dev_source_path=str(dev_manifest_path) if dev_manifest_path else None,
        lh7_source_path=str(lh7_path) if lh7_path else None,
        environment_specs=environment_specs, config_sha256=config_sha,
        comparator_verification=comparator_verification)
    errors += validate_frozen_manifest(manifest, schedule)
    # WP9309-D02/D05/D16: final-phase fail-closed gate on top of the manifest
    # validation (candidate wheel/weights/server metadata/baseline/comparator/
    # bwrap enforcement).
    gate_residuals: list[str] = []
    if phase == FINAL_PHASE:
        gate = final_readiness_gate(
            config=config, candidate=candidate, wheels=wheels, models=models,
            server=server, arms=arms,
            comparator_verification=comparator_verification,
            bwrap_ok=bool(bwrap_smoke().get("ok")),
            environment_specs=environment_specs,
            required_weight_tiers=_final_required_weight_tiers(manifest,
                                                               schedule))
        if gate["status"] != "PASS":
            for entry in gate["missing"]:
                print(f"freeze error: final gate BLOCKED — {entry}",
                      file=sys.stderr)
            return 2
        # WP-9309 G6c-prep repair B: record the NON-BLOCKING residuals in the
        # freeze evidence. The frozen manifest schema carries no residuals
        # field (validate_frozen_manifest hashes every manifest key), so the
        # residuals land in the freeze inventory and the preflight report
        # (final_qualification.residuals); the gate itself still failed closed
        # on every real missing input above.
        gate_residuals = list(gate.get("residuals") or [])
        for entry in gate_residuals:
            print(f"freeze: non-blocking residual — {entry}")
    if errors:
        for err in errors:
            print(f"freeze error: {err}", file=sys.stderr)
        return 2

    out.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out / "manifest.json", manifest)
    atomic_write_json(out / "schedule.json", {"seed": SEED, "cells": schedule})
    atomic_write_json(out / "inventory.json", {
        "generated_utc": utc_now_iso(), "hardware": hardware,
        "candidate": candidate, "wheels": wheels, "server": server,
        "models": models, "comparators": comparators,
        "comparator_verification": comparator_verification,
        "environment_specs": environment_specs,
        # WP-9309 G6c-prep repair B: non-blocking final-gate residuals
        # (empty outside the final phase / when the gate did not run).
        "final_gate_residuals": gate_residuals,
        "inference_performed": False,
    })
    atomic_write_json(out / "comparator-probes.json", comparators)
    print(f"freeze: wrote {out}/manifest.json "
          f"(sha256={manifest['manifest_sha256'][:16]}…), "
          f"{len(schedule)} schedule cells, phase={phase}")
    print(f"freeze: measurement_phase={phase}; development corpus="
          f"{len(dev_registry.get('items', []))} tasks, LH7="
          f"{len(lh7_corpus.get('tasks', []))} tasks; arms={arms}")
    return 0


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def load_config(path: Path | str) -> dict:
    p = Path(path)
    if not p.is_file():
        raise SystemExit(f"config not found: {p}")
    with open(p, "rb") as handle:
        return tomllib.load(handle)


def _require_outside_repo(path: Path, roots: list[Path] | None = None) -> None:
    """Refuse evidence/output paths inside a protected source repository.

    WP9309-D01: the checks use the configured source-repo roots (plus the
    implicit root when this runner copy sits in a repo layout), so an
    immutable runner copy outside the repo still enforces the boundary.
    """
    resolved = Path(path).resolve()
    check_roots = roots if roots is not None else _implicit_source_roots()
    for root in check_roots:
        if resolved == root or root in resolved.parents:
            raise SystemExit(f"evidence path must live outside the repository: "
                             f"{path}")


# --------------------------------------------------------------------------- #
# Evidence: attempt log, resume planning, quarantine
# --------------------------------------------------------------------------- #

class AttemptLog:
    def __init__(self, path: Path):
        self.path = Path(path)

    def append(self, record: dict) -> dict:
        return atomic_append_jsonl(self.path, record)

    def scan(self) -> tuple[list[dict], int]:
        return read_jsonl(self.path)


def environment_fingerprint(manifest: dict) -> dict:
    return {
        "manifest_sha256": manifest.get("manifest_sha256"),
        "run_id": manifest.get("run_id"),
        "runner_version": manifest.get("runner_version"),
        "python": sys.version.split()[0],
        "endpoint": (manifest.get("server") or {}).get("endpoint"),
        "server_version": (manifest.get("server") or {}).get("version"),
        "candidate_import": (manifest.get("candidate") or {}).get("import_path"),
    }


def build_schedule_cell_map(schedule: list[dict]) -> dict[str, dict]:
    """cell_id -> schedule cell (WP9309-D03/D11 receipt binding)."""
    return {cell["cell_id"]: cell for cell in schedule if cell.get("cell_id")}


def build_artifact_identities(manifest: dict) -> dict[str, dict]:
    """Per-arm expected artifact identity map (WP9309-D03).

    Prefers the frozen manifest map; falls back to the candidate wheel and the
    frozen baseline wheel identities so older manifests keep validating.
    """
    frozen = manifest.get("artifact_identities")
    if isinstance(frozen, dict) and frozen:
        return frozen
    candidate = manifest.get("candidate") or {}
    return {
        "candidate": {"wheel_sha256": candidate.get("wheel_sha256"),
                      "version": candidate.get("version")},
        "baseline_v092": {"wheel_sha256": BASELINE_V092_WHEEL_SHA256,
                          "version": "0.9.2"},
        "baseline_v095": {"wheel_sha256": BASELINE_V095_WHEEL_SHA256,
                          "version": "0.9.5"},
    }


def validate_receipt(rec: dict, *, manifest: dict, task_digests: dict,
                     expected_artifact_sha: str | None,
                     cell_map: dict | None = None,
                     artifact_map: dict | None = None,
                     strict: bool = False) -> list[str]:
    """Resume/report-time receipt validation; any problem quarantines.

    WP9309-D03/D11: with a schedule cell map the receipt is validated against
    its ACTUAL schedule cell (arm/corpus/harness/tier/model/context/rep/
    cold-warm/root/cell/task key) and its arm's expected artifact identity —
    the candidate wheel check is never applied to baseline/comparator
    receipts. ``strict`` (final phase) additionally rejects null artifacts
    and null fixture/grader digests on finished receipts.
    """
    problems: list[str] = []
    if rec.get("receipt_version") != SCHEMA_VERSION:
        problems.append("bad receipt_version")
    payload = {k: v for k, v in rec.items() if k != "receipt_sha256"}
    if rec.get("receipt_sha256") != sha256_json(payload):
        problems.append("receipt hash mismatch (corrupt receipt)")
    if rec.get("run_id") != manifest.get("run_id"):
        problems.append("cross-run receipt (run_id mismatch)")
    fingerprint = rec.get("environment_fingerprint") or {}
    if fingerprint.get("manifest_sha256") != manifest.get("manifest_sha256"):
        problems.append("environment/manifest mismatch")
    # --- schedule-cell-bound identity (WP9309-D03) --------------------------
    if cell_map is not None:
        cell = cell_map.get(rec.get("cell_id"))
        if cell is None:
            problems.append("receipt cell not in frozen schedule")
        else:
            for field in ("corpus", "harness", "arm", "context",
                          "repetition", "cold_warm", "task_key"):
                if rec.get(field) != cell.get(field):
                    problems.append(f"schedule cell mismatch: {field}")
            model = rec.get("model") or {}
            if model.get("tier") != cell.get("tier"):
                problems.append("schedule cell mismatch: tier")
            if model.get("model_id") != cell.get("model_id"):
                problems.append("schedule cell mismatch: model_id")
            if rec.get("root_id") != cell.get("cell_id"):
                problems.append("schedule cell mismatch: root_id")
    # --- per-arm artifact identity (WP9309-D03) -----------------------------
    arm = rec.get("arm")
    artifact = rec.get("artifact") or {}
    finished = bool(rec.get("finished")) and \
        rec.get("receipt_kind") == "attempt-final"
    if artifact_map is not None and arm in artifact_map:
        expected = artifact_map.get(arm) or {}
        # baseline arms carry wheel identity; comparator arms binary identity
        expected_sha = expected.get("wheel_sha256") or \
            expected.get("binary_sha256")
        actual_sha = artifact.get("wheel_sha256") or \
            artifact.get("binary_sha256")
        if finished:
            # measured/final receipts carry their arm's exact artifact
            if actual_sha != expected_sha:
                problems.append(f"{arm} artifact mismatch")
        elif actual_sha is not None and actual_sha != expected_sha:
            # blocked/interrupted receipts may carry null, but never another
            # arm's artifact (a blocked baseline must not claim the candidate)
            problems.append(f"{arm} artifact mismatch")
    elif expected_artifact_sha and arm == "candidate":
        # legacy path: the candidate check applies ONLY to candidate receipts
        if artifact.get("wheel_sha256") not in (None, expected_artifact_sha):
            problems.append("candidate artifact mismatch")
    # --- task digests --------------------------------------------------------
    digests = task_digests.get(rec.get("task_key"))
    if digests:
        if rec.get("fixture_sha256") not in (None, digests.get("fixture_sha256")):
            problems.append("fixture digest mismatch")
        if rec.get("grader_sha256") not in (None, digests.get("grader_sha256")):
            problems.append("grader digest mismatch")
    # --- strict (final-phase) completeness (WP9309-D03/D11) ------------------
    if strict and finished:
        if not (artifact.get("wheel_sha256") or artifact.get("binary_sha256")):
            problems.append("final receipt missing artifact identity")
        if not rec.get("fixture_sha256"):
            problems.append("final receipt missing fixture_sha256")
        if not rec.get("grader_sha256"):
            problems.append("final receipt missing grader_sha256")
    return problems


def plan_resume(*, manifest: dict, schedule: list[dict],
                attempts: list[dict], task_digests: dict,
                expected_artifact_sha: str | None,
                cell_map: dict | None = None,
                artifact_map: dict | None = None,
                strict: bool = False) -> dict:
    """Decide per cell: complete / rerun (interrupted or missing) / quarantine.

    WP9309-D03: receipts are validated against their schedule cell and their
    arm's expected artifact identity, so mixed candidate/baseline/comparator
    resume quarantines safely instead of applying the candidate check to every
    arm (or none).
    """
    if cell_map is None:
        cell_map = build_schedule_cell_map(schedule)
    if artifact_map is None:
        artifact_map = build_artifact_identities(manifest)
    valid: list[dict] = []
    quarantined: list[dict] = []
    for rec in attempts:
        problems = validate_receipt(rec, manifest=manifest,
                                    task_digests=task_digests,
                                    expected_artifact_sha=expected_artifact_sha,
                                    cell_map=cell_map,
                                    artifact_map=artifact_map,
                                    strict=strict)
        if problems:
            rec = dict(rec)
            rec["quarantine_reasons"] = problems
            quarantined.append(rec)
        else:
            valid.append(rec)
    completed: set[str] = set()
    interrupted: dict[str, list[dict]] = {}
    started: dict[str, list[dict]] = {}
    for rec in valid:
        cid = rec.get("cell_id")
        if not cid:
            continue
        started.setdefault(cid, []).append(rec)
        if rec.get("finished") and rec.get("receipt_kind") == "attempt-final":
            completed.add(cid)
        elif not rec.get("finished"):
            interrupted.setdefault(cid, []).append(rec)
    plan = {"complete": [], "rerun": [], "interrupted_cells": []}
    for cell in schedule:
        cid = cell["cell_id"]
        if cid in completed:
            plan["complete"].append(cid)
        else:
            plan["rerun"].append(cid)
            if cid in interrupted:
                plan["interrupted_cells"].append(cid)
    plan["valid_receipts"] = valid
    plan["quarantined"] = quarantined
    return plan


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #

class WrongModelError(RuntimeError):
    pass


class SandboxEscapeError(RuntimeError):
    pass


class WallClockTimeout(RuntimeError):
    """A harness attempt exceeded its wall-clock cap (recorded as timeout)."""
    pass


class UnkillableAttemptError(RuntimeError):
    """WP9309-D07: an attempt's child process could not be killed. The lane
    must stop and BLOCK the remainder rather than retry over a live process."""
    pass


class AttemptChildCrash(RuntimeError):
    """WP9309-D07: the harness ran in a killable child process and crashed;
    the original exception type name/message is carried here so receipts stay
    honest about what actually happened."""

    def __init__(self, exc_type_name: str, message: str):
        super().__init__(f"{exc_type_name}: {message}")
        self.exc_type_name = exc_type_name
        self.exc_message = message


# Stop-rule exceptions that must propagate out of a forked attempt child
# unchanged (WP9309-D07): the child reports the type name, the parent
# reconstructs the real class so the lane stop rules still fire.
_STOP_RULE_EXCEPTIONS = {
    "WrongModelError": WrongModelError,
    "ForbiddenTrafficError": ForbiddenTrafficError,
    "SandboxEscapeError": SandboxEscapeError,
    "WallClockTimeout": WallClockTimeout,
}


@dataclass
class ExecuteDeps:
    """Injectable execution dependencies (tests supply fakes)."""
    server: object = None            # ServerController-like
    make_client: object = None       # (model_id, context) -> cfg client
    make_cfg: object = None          # (model_id, context) -> cfg
    run_dev_task: object = None      # (item, suite, client, cfg, workdir, meta) -> row
    run_build_task: object = None    # (item, client, cfg, workdir, meta) -> row
    run_lh7_task: object = None      # (task, client, cfg, workdir, meta) -> row
    # Non-candidate arms (baseline/comparator) dispatch here, never through the
    # candidate harness. (arm_spec, adapter, payload, kind, workdir, meta) -> row
    run_isolated_arm: object = None
    # A CALLABLE clock (default time.monotonic). Do not use
    # field(default_factory=time.monotonic): that stores the float result,
    # making deps.clock() raise TypeError on the live execute path.
    clock: object = time.monotonic
    env: dict = field(default_factory=dict)
    # Optional telemetry sampler. A plain callable () -> dict is supported;
    # the live path uses the thread-free PeriodicVramSampler whose poll() is
    # driven from the watchdog parent wait loop (WP9309-D12/R2-F02).
    sampler: object = None
    # Wall-clock cap (seconds) per harness attempt; 0/None disables. Injectable
    # so tests can exercise the timeout fast. The live path additionally caps
    # it by the remaining execution window (WP9309-D12).
    wall_timeout_s: object = WALL_CLOCK_TIMEOUT_S
    # (fn, timeout_s) -> result; the live path runs fn in a KILLABLE child
    # process (process group, SIGTERM/SIGKILL, reaped before retry —
    # WP9309-D07), not an unkillable thread.
    run_with_timeout: object = None


class LemonadeServer:
    """Server control plane: health/unload/load against the frozen endpoint."""

    def __init__(self, endpoint: str, config: dict | None = None):
        self.guarded = GuardedHTTP(endpoint)
        self.endpoint = endpoint
        cfg = config or {}
        self._health = cfg.get("health_endpoint", "/api/v1/health")
        self._models = cfg.get("models_endpoint", "/api/v1/models")
        self._load = cfg.get("load_endpoint", "/api/v1/load")
        self._unload = cfg.get("unload_endpoint", "/api/v1/unload")

    def health(self) -> dict:
        return self.guarded.request_json(f"{self.endpoint}{self._health}",
                                         timeout=10)

    def models(self) -> list[dict]:
        data = self.guarded.request_json(f"{self.endpoint}{self._models}",
                                         timeout=10)
        return data.get("data", []) if isinstance(data, dict) else []

    def unload(self) -> dict:
        result = self.guarded.request_json(f"{self.endpoint}{self._unload}",
                                           data={}, timeout=30)
        for _ in range(40):
            health = self.health()
            if not health.get("all_models_loaded"):
                return {"ok": True, "result": result, "health": health}
            time.sleep(0.25)
        return {"ok": False, "result": result, "health": self.health()}

    def load(self, model_id: str, *, context: int | None = None,
             poll_seconds: float = 120.0) -> dict:
        # Lemonade 2026.51.5 requires `model_name` (not `model_id`) on
        # /api/v1/load; sending model_id is rejected with
        # {"error":{"code":"missing_argument","message":"Missing required
        # argument 'model_name'",...}}. context_length is the optional budget.
        payload: dict = {"model_name": model_id}
        if context:
            payload["context_length"] = context
        result = self.guarded.request_json(f"{self.endpoint}{self._load}",
                                           data=payload, timeout=120)
        # Short-circuit an explicitly rejected load rather than polling for a
        # model that will never appear.
        if isinstance(result, dict) and (
                result.get("error") or result.get("http_error")
                or str(result.get("status", "")).lower() in ("error", "failed")):
            return {"ok": False, "result": result, "health": self.health(),
                    "loaded": None, "load_mode": "explicit-load-endpoint",
                    "load_error": str(result.get("error")
                                      or result.get("message")
                                      or result.get("http_error") or "")[:200]}
        # Loading may be asynchronous; poll health until the model appears
        # (mirrors unload()). A synchronous load is found on the first poll.
        deadline = time.monotonic() + poll_seconds
        health = self.health()
        while True:
            loaded = health.get("model_loaded") or health.get("all_models_loaded")
            if loaded and model_id in json.dumps(loaded):
                return {"ok": True, "result": result, "health": health,
                        "loaded": loaded, "load_mode": "explicit-load-endpoint"}
            if time.monotonic() >= deadline:
                break
            time.sleep(2.0)
            health = self.health()
        loaded = health.get("model_loaded") or health.get("all_models_loaded")
        return {"ok": False, "result": result, "health": health,
                "loaded": loaded, "load_mode": "explicit-load-endpoint"}


class PeriodicVramSampler:
    """Thread-free periodic VRAM sampling from sysfs (WP9309-D12/R2-F02).

    Sampling is parent-side and poll-driven: ``poll()`` reads sysfs once and
    updates the running peak (throttled to ~``interval_s``). The forked-attempt
    watchdog calls ``poll`` inside its PARENT wait loop, so NO background
    thread exists before ``os.fork()`` — the previous daemon-thread sampler
    made every live attempt a multi-threaded fork (DeprecationWarning +
    deadlock risk). ``result()`` returns the observed peak, the sample count
    and the honest interval. When sysfs is unreadable, ``sampling_interval_s``
    is null with an explicit missing flag — never a fabricated interval claim.
    """

    def __init__(self, interval_s: float = 0.5,
                 device_dir: str = "/sys/class/drm/card1/device"):
        self.interval_s = interval_s
        self._used_path = Path(device_dir) / "mem_info_vram_used"
        self._peak_bytes = None
        self._samples = 0
        self._readable = None
        self._last_poll = None

    def reset(self) -> None:
        """WP9309-R3-F01: clear per-attempt accumulation.

        The live path shares ONE sampler across every cell (build_live_deps);
        without a reset the peak/samples/readability/throttle state leaks from
        a previous attempt, so a later low-VRAM cell would falsely report the
        earlier peak. Reset at the start of each attempt.
        """
        self._peak_bytes = None
        self._samples = 0
        self._readable = None
        self._last_poll = None

    def _read_bytes(self):
        try:
            return int(self._used_path.read_text().strip())
        except (OSError, ValueError):
            return None

    def poll(self):
        """Read sysfs once (throttled to ~interval_s) and update the peak.

        Thread-free; safe to call from the parent wait loop before/after the
        fork. Returns the current reading (or None when throttled/unreadable).
        """
        now = time.monotonic()
        if self._last_poll is not None and \
                now - self._last_poll < self.interval_s:
            return None  # throttled: honor the sampling interval
        self._last_poll = now
        value = self._read_bytes()
        if value is not None:
            self._readable = True
            self._samples += 1
            if self._peak_bytes is None or value > self._peak_bytes:
                self._peak_bytes = value
        else:
            self._readable = False
        return value

    def result(self) -> dict:
        readable = bool(self._readable) and self._peak_bytes is not None
        return {
            "peak_vram_gb": round(self._peak_bytes / (1024 ** 3), 4)
            if self._peak_bytes is not None else None,
            "sampling_interval_s": self.interval_s if readable else None,
            "samples": self._samples if readable else 0,
            "missing_flags": [] if readable else ["vram-unreadable"],
        }

    def __call__(self) -> dict:
        """Single-read compatibility contract (keeps the legacy callable
        sampler shape). WP9309-D12: a single end-of-attempt read never claims
        a periodic interval — ``sampling_interval_s`` stays null."""
        self.poll()
        res = self.result()
        res["sampling_interval_s"] = None
        res["samples"] = 1 if self._peak_bytes is not None else 0
        return res


def make_vram_sampler(interval_s: float = 0.5,
                      device_dir: str = "/sys/class/drm/card1/device"):
    """Thread-free periodic VRAM sampler factory (WP9309-D12/R2-F02);
    null/flags when unreadable."""
    return PeriodicVramSampler(interval_s=interval_s, device_dir=device_dir)


def rss_mb() -> float | None:
    try:
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
        return round(usage.ru_maxrss / 1024.0, 1)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# WP-9630 product action telemetry consumption (pedacito.actions.v1)
# --------------------------------------------------------------------------- #
# The candidate product records bounded, redacted per-action telemetry. Its
# harness rows/results carry the additive fields the bench consumes here:
#   - evalrun.run_task / benchmarks.run_rubric_task metric rows (dicts);
#   - benchmarks.run_benchmark BenchmarkResult objects (run_build_task
#     surfaces them into its returned row);
#   - loop TaskResult-shaped objects (attribute or to_dict access).
# Extraction is robust by contract: absent/malformed telemetry degrades to
# None (the runner tracker fallback keeps working for old rows/fakes) and no
# value is ever fabricated.

PRODUCT_ACTIONS_SCHEMA = "pedacito.actions.v1"
# Keys whose presence marks a row as carrying product action telemetry.
# AL-F01: "timestamps" is deliberately NOT a marker — valid opencode_adapter
# comparator rows carry a timestamps dict (their REQUIRED_ROW_FIELDS) with no
# product action log, and a default BenchmarkResult carries
# action_log=[]/action_log_meta={}/timestamps={}; both must stay "no product
# telemetry". "changed" alone is also NOT a marker: the LH7 bench rows carry
# their own runner-collected "changed" list.
PRODUCT_TELEMETRY_MARKER_KEYS = ("first_useful_action", "action_log_meta",
                                 "action_log")
# Keys read when collecting an object's telemetry attributes ("timestamps" is
# read for completeness but is not a telemetry marker — AL-F01).
PRODUCT_TELEMETRY_ROW_KEYS = PRODUCT_TELEMETRY_MARKER_KEYS + ("timestamps",
                                                              "changed")
# Sanity slack (seconds) for the product-timestamp-inside-attempt-window
# check; the product and runner clocks are the same machine's wall clock.
PRODUCT_TS_SANITY_SLACK_S = 5.0


def _finite_float(value) -> float | None:
    """A finite float, or None (bools/strings/NaN/inf never coerce)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _bounded_entry_summary(entry) -> dict | None:
    """Bounded, secret-free summary of one product action entry.

    Only scalar taxonomy fields are copied — never targets, prompts, raw
    replies or meta payloads (the product entries are already redacted, and
    the receipt stays small and disclosure-free). AL-F05: the string fields
    are explicitly bounded.
    """
    if not isinstance(entry, dict):
        return None
    seq = entry.get("seq")
    useful = entry.get("useful_kind")
    return {
        "action": str(entry.get("action") or "")[:64],
        "phase": str(entry.get("phase") or "")[:48],
        "seq": seq if isinstance(seq, int) and not isinstance(seq, bool) \
            else None,
        "useful_kind": useful.strip()[:40]
        if isinstance(useful, str) and useful.strip() else None,
        "ok": bool(entry.get("ok")),
        "duration_s": _finite_float(entry.get("duration_s")),
    }


def _product_missing_flags(fu) -> list[str]:
    """AL-F04: product ``missing_flags`` only when a list/tuple.

    An int/other non-iterable must never raise (the old comprehension raised
    TypeError) and a string must never be split into characters; anything not
    a list/tuple is ignored (no product flags preserved, no crash).
    """
    raw = fu.get("missing_flags") if isinstance(fu, dict) else None
    if isinstance(raw, (list, tuple)):
        return [str(f) for f in raw]
    return []


def _telemetry_from_mapping(src: dict) -> dict | None:
    """Normalize one mapping-shaped telemetry carrier (row or to_dict).

    AL-F01: a carrier counts as product telemetry only when it actually
    carries some — ``first_useful_action`` non-None (even malformed), a
    non-empty ``action_log_meta`` or a non-empty ``action_log``. Valid
    opencode_adapter comparator rows (timestamps dict, no action log) and
    default-empty BenchmarkResults (action_log=[]/action_log_meta={}) carry
    NONE of those and must degrade to None (runner fallback,
    action_log_summary.present=false) instead of being classified as
    (malformed) product telemetry.
    """
    fu_raw = src.get("first_useful_action")
    meta_raw = src.get("action_log_meta")
    log_raw = src.get("action_log")
    has_fu = fu_raw is not None
    has_meta = isinstance(meta_raw, dict) and bool(meta_raw)
    has_log = isinstance(log_raw, list) and bool(log_raw)
    if not (has_fu or has_meta or has_log):
        return None
    meta = meta_raw if isinstance(meta_raw, dict) else {}
    ts = src.get("timestamps")
    ts = ts if isinstance(ts, dict) else {}
    fu_dict = fu_raw if isinstance(fu_raw, dict) else None
    entries = [e for e in log_raw if isinstance(e, dict)] \
        if isinstance(log_raw, list) else []
    # bounded first-useful entry summary: match by action_seq, else the first
    # useful ok entry (both already redacted by the product)
    first_entry = None
    want_seq = fu_dict.get("action_seq") if fu_dict else None
    if isinstance(want_seq, int) and not isinstance(want_seq, bool):
        first_entry = next((e for e in entries
                            if e.get("seq") == want_seq), None)
    if first_entry is None:
        first_entry = next((e for e in entries
                            if isinstance(e.get("useful_kind"), str)
                            and e.get("ok")), None)
    changed = src.get("changed")
    changed_out = [str(c) for c in changed if isinstance(c, str)][:12] \
        if isinstance(changed, list) else []
    # AL-F05: bound the schema string.
    schema = str(meta.get("schema_version") or "")[:64]
    return {
        # AL-F01: keep the RAW first_useful_action so finalize can tell a
        # malformed value (present, non-dict) from an absent/null one.
        "first_useful_action": fu_raw,
        "action_log_meta": meta,
        "timestamps": ts,
        "schema_version": schema or None,
        "truncated": bool(meta["truncated"])
        if isinstance(meta.get("truncated"), bool) else None,
        "dropped": meta.get("dropped")
        if isinstance(meta.get("dropped"), int)
        and not isinstance(meta.get("dropped"), bool) else None,
        "complete": bool(meta["complete"])
        if isinstance(meta.get("complete"), bool) else None,
        "entries": len(entries),
        "first_useful_entry": _bounded_entry_summary(first_entry),
        "changed": changed_out,
    }


def _telemetry_from_object(obj) -> dict | None:
    """Normalize one object-shaped telemetry carrier (BenchmarkResult/
    TaskResult): to_dict() first, then the additive attribute names."""
    if obj is None or isinstance(obj, (str, bytes, int, float, bool)):
        return None
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        try:
            as_dict = to_dict()
        except Exception:
            as_dict = None
        if isinstance(as_dict, dict):
            got = _telemetry_from_mapping(as_dict)
            if got is not None:
                return got
    attrs = {key: getattr(obj, key)
             for key in PRODUCT_TELEMETRY_ROW_KEYS if hasattr(obj, key)}
    return _telemetry_from_mapping(attrs) if attrs else None


def extract_product_telemetry(harness_result) -> dict | None:
    """Extract WP-9630 product action telemetry from a harness result.

    Returns the normalized telemetry dict, or None when the result carries
    NO product telemetry (old rows, valid comparator rows and injected fakes
    keep the runner tracker fallback with explicit source/approximate flags
    and action_log_summary.present=false). Never raises: malformed fields
    degrade to None/null, never fabricated values.

    AL-F02: when the top-level row carries no action-log entries, the nested
    ``result`` object (BenchmarkResult/TaskResult) is consulted — the row
    summary may omit the log the object carries.
    """
    try:
        if isinstance(harness_result, dict):
            got = _telemetry_from_mapping(harness_result)
            if got is not None and int(got.get("entries") or 0) > 0:
                return got
            nested = harness_result.get("result")
            if nested is not None:
                nested_got = _telemetry_from_mapping(nested) \
                    if isinstance(nested, dict) \
                    else _telemetry_from_object(nested)
                if nested_got is not None:
                    return nested_got
            return got
        return _telemetry_from_object(harness_result)
    except Exception:
        return None


def validate_product_first_useful(fu, *, start_epoch: float | None = None,
                                  finish_epoch: float | None = None):
    """Sanity-validate one product first_useful_action before consuming it.

    Checks (WP-9309 consumer honesty — never fabricate, never silently
    correct): observed must be true; precision must be the product's
    'exact'/'bounded'; kind non-empty; epoch bounds ordered
    lower <= timestamp <= upper; elapsed non-negative; action_seq a
    non-negative int; and the timestamp inside the attempt window when the
    window is known. Product missing flags are preserved verbatim. Any
    violation REJECTS the product claim — the caller falls back to the
    runner tracker with explicit rejection flags.

    AL-F04: ``missing_flags`` is only read when a list/tuple (an int never
    raises, a string is never split into characters), and epoch_lower /
    epoch_upper get the same positive/attempt-window sanity as the timestamp.

    Returns ``(validated_dict_or_None, flags)``.
    """
    flags: list[str] = []
    if not isinstance(fu, dict):
        return None, ["product-telemetry-malformed"]
    if not fu.get("observed"):
        return None, (["product-first-useful-unobserved"]
                      + _product_missing_flags(fu))
    precision = fu.get("precision")
    if precision not in ("exact", "bounded"):
        return None, ["product-telemetry-invalid-precision"]
    kind = fu.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        flags.append("product-telemetry-invalid-kind")
    ts = _finite_float(fu.get("timestamp_epoch"))
    if ts is None or ts <= 0:
        flags.append("product-telemetry-invalid-timestamp")
    lower = _finite_float(fu.get("epoch_lower"))
    upper = _finite_float(fu.get("epoch_upper"))
    if precision == "bounded" and (lower is None or upper is None):
        flags.append("product-telemetry-missing-bounds")
    if ts is not None:
        if lower is not None and upper is not None \
                and not (lower <= ts <= upper):
            flags.append("product-telemetry-bound-invariant-violated")
        if start_epoch is not None and ts < start_epoch - PRODUCT_TS_SANITY_SLACK_S:
            flags.append("product-telemetry-timestamp-before-attempt")
        if finish_epoch is not None \
                and ts > finish_epoch + PRODUCT_TS_SANITY_SLACK_S:
            flags.append("product-telemetry-timestamp-after-attempt")
    # AL-F04: bounds get their own positive/attempt-window sanity.
    for _bname, _bval in (("epoch_lower", lower), ("epoch_upper", upper)):
        if _bval is not None:
            if _bval <= 0:
                flags.append(f"product-telemetry-invalid-{_bname}")
            if start_epoch is not None and \
                    _bval < start_epoch - PRODUCT_TS_SANITY_SLACK_S:
                flags.append(f"product-telemetry-{_bname}-before-attempt")
            if finish_epoch is not None and \
                    _bval > finish_epoch + PRODUCT_TS_SANITY_SLACK_S:
                flags.append(f"product-telemetry-{_bname}-after-attempt")
    elapsed = _finite_float(fu.get("elapsed_s"))
    if fu.get("elapsed_s") is not None and (elapsed is None or elapsed < 0):
        flags.append("product-telemetry-invalid-elapsed")
    seq = fu.get("action_seq")
    if seq is not None and (not isinstance(seq, int)
                            or isinstance(seq, bool) or seq < 0):
        flags.append("product-telemetry-invalid-action-seq")
    if flags:
        return None, flags
    validated = {
        "kind": kind.strip()[:40],
        "precision": precision,
        "timestamp_epoch": ts,
        "timestamp_mono": _finite_float(fu.get("timestamp_mono")),
        "elapsed_s": elapsed,
        "epoch_lower": lower,
        "epoch_upper": upper,
        "action_seq": seq,
        # product missing flags preserved verbatim (never dropped); AL-F04:
        # list/tuple only, so a malformed value can never crash or split
        "missing_flags": _product_missing_flags(fu),
    }
    return validated, []


class FirstUsefulActionTracker:
    """Predeclared first-useful-action observation (see the manifest
    definition). Response arrival alone never counts.

    WP-9630 consumer update: when the harness row carries product action
    telemetry (pedacito.actions.v1), ``finalize`` consumes the product
    ``first_useful_action`` verbatim (exact/bounded precision, source=
    product-action-log) after sanity validation. Rows without product
    telemetry keep the runner tracker's request/return bound below — always
    source=runner-tracker and precision=approximate, never exact.
    Unobservable values stay null with explicit flags.
    """

    def __init__(self, relevant_files: set[str]):
        self.relevant_files = {p.replace("\\", "/") for p in relevant_files}
        self.call_times: list[dict] = []
        self._seen_hashes: set[str] = set()
        self.observed: dict | None = None
        # WP9309-R2-F01: optional incremental flush target. When set (the
        # forked-attempt path), the wrapped client writes a state snapshot
        # after every call so committed telemetry survives a child kill.
        self.state_file: str | None = None

    def _flush_state(self, client) -> None:
        """Best-effort incremental flush of committed telemetry (R2-F01).

        WP9309-R3-F02: write a temp file then ``os.replace`` (atomic rename)
        instead of truncating the target in place, so a kill MID-flush can
        never leave a truncated/partial state file — kill-safe recovery always
        sees a complete snapshot (the old complete one or the new one).
        """
        if self.state_file is None:
            return
        import pickle
        tmp_path = f"{self.state_file}.{os.getpid()}.tmp"
        try:
            snapshot = {"client_stats": dict(getattr(client, "stats", {}) or {}),
                        "call_times": list(self.call_times)}
            with open(tmp_path, "wb") as handle:
                pickle.dump(snapshot, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.state_file)
        except Exception:
            # best-effort; never leave a partial temp file behind. The IPC
            # payload remains authoritative on the success path.
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def wrap(self, client):
        tracker = self

        orig_chat = getattr(client, "chat", None)
        orig_chat_json = getattr(client, "chat_json", None)

        def _record(phase: str, messages=None):
            entry = {"epoch": time.time(), "phase": phase}
            if messages is not None:
                digest = sha256_json(messages)
                entry["new_messages"] = digest not in tracker._seen_hashes
                tracker._seen_hashes.add(digest)
            tracker.call_times.append(entry)
            return entry

        def chat(*args, **kwargs):
            messages = args[0] if args else kwargs.get("messages")
            entry = _record("request", messages)
            try:
                result = orig_chat(*args, **kwargs)
            finally:
                entry["return_epoch"] = time.time()
                tracker._flush_state(client)
            return result

        def chat_json(*args, **kwargs):
            messages = args[0] if args else kwargs.get("messages")
            entry = _record("request", messages)
            try:
                result = orig_chat_json(*args, **kwargs)
            finally:
                entry["return_epoch"] = time.time()
                tracker._flush_state(client)
            return result

        if orig_chat is not None:
            client.chat = chat
        if orig_chat_json is not None:
            client.chat_json = chat_json
        return client

    @staticmethod
    def classify_step(text: str, relevant_files: set[str]) -> str | None:
        low = str(text).lower()
        for rel in relevant_files:
            if rel.lower() in low:
                return "task-relevant-read-or-edit"
        return None

    def _observation_bound(self) -> tuple[float | None, float | None]:
        """WP9309-D08: implement the manifest's predeclared bound exactly.

        The first call only carries the task prompt; the action's observation
        can ride a LATER call's messages. upper = request time of the first
        call (index >= 1) whose messages first carried new content; when no
        later call exists or none carried new messages, the bound falls back
        to the final call return per the manifest. lower = the previous call's
        return epoch; null when no previous call return exists — never
        fabricated.
        """
        if not self.call_times:
            return None, None
        count = len(self.call_times)
        if count == 1:
            # single exchange: no previous call return and no later call —
            # the manifest's "no later call exists" branch
            return None, self.call_times[-1].get("return_epoch")
        for index in range(1, count):
            if self.call_times[index].get("new_messages"):
                lower = self.call_times[index - 1].get("return_epoch")
                upper = self.call_times[index].get("epoch")
                return lower, upper
        # no later call carried new messages: bound to the final call return
        return (self.call_times[-2].get("return_epoch"),
                self.call_times[-1].get("return_epoch"))

    def finalize(self, steps: list, reply: str, changed: list | None,
                 product_telemetry: dict | None = None,
                 attempt_start_epoch: float | None = None,
                 attempt_finish_epoch: float | None = None) -> dict:
        # WP-9630: consume the product action telemetry first when the harness
        # row carries it and it passes basic sanity; old rows/fakes without
        # telemetry (product_telemetry None) keep the predeclared runner
        # tracker bound below, always flagged approximate — never exact.
        if product_telemetry is not None:
            fu_raw = product_telemetry.get("first_useful_action")
            if isinstance(fu_raw, dict):
                validated, flags = validate_product_first_useful(
                    fu_raw, start_epoch=attempt_start_epoch,
                    finish_epoch=attempt_finish_epoch)
                if validated is not None:
                    return {
                        "kind": validated["kind"],
                        "detail": "product action telemetry consumed "
                                  "(pedacito.actions.v1 first_useful_action)",
                        "observed": True,
                        "epoch_lower": validated["epoch_lower"],
                        "epoch_upper": validated["epoch_upper"],
                        "timestamp_epoch": validated["timestamp_epoch"],
                        "timestamp_mono": validated["timestamp_mono"],
                        "elapsed_s": validated["elapsed_s"],
                        "action_seq": validated["action_seq"],
                        "precision": validated["precision"],
                        "source": "product-action-log",
                        # product missing flags preserved verbatim
                        "missing_flags": list(validated["missing_flags"]),
                        "note": "product per-action telemetry (WP-9630): "
                                "precision as recorded by the product "
                                "('exact' dispatch point; 'bounded' reply "
                                "window); sanity-checked against the "
                                "attempt window",
                    }
            elif fu_raw is None:
                # AL-F01: first_useful_action absent/null. When the carrier
                # has other product telemetry the honest reading is "no
                # observed first useful action", not a malformed claim.
                flags = ["product-first-useful-unobserved"] \
                    if (product_telemetry.get("entries")
                        or product_telemetry.get("action_log_meta")) \
                    else ["product-telemetry-malformed"]
            else:
                # first_useful_action present but malformed (non-dict)
                flags = ["product-telemetry-malformed"]
            # product telemetry present but unusable (unobserved, invalid or
            # rejected): fall back to the runner tracker and record why,
            # honestly — never claim the product observed what it did not.
        else:
            flags = []
        relevant = self.relevant_files
        kind = None
        detail = ""
        for text in steps or []:
            found = self.classify_step(str(text), relevant)
            if found:
                kind = found
                detail = str(text)[:160]
                break
        if kind is None and changed:
            kind = "edit"
            detail = f"changed: {','.join(map(str, changed))[:120]}"
        if kind is None and reply:
            for rel in relevant:
                if rel.lower() in str(reply).lower():
                    kind = "answer-cites-workspace-file"
                    detail = "reply cites a task workspace file"
                    break
        result = {"kind": kind, "detail": detail, "observed": kind is not None,
                  "epoch_lower": None, "epoch_upper": None,
                  "missing_flags": list(flags)}
        if kind is None:
            result["missing_flags"].append("first-useful-action-unobservable")
        elif self.call_times:
            lower, upper = self._observation_bound()
            result["epoch_lower"] = lower
            result["epoch_upper"] = upper
            result["note"] = ("bounded epoch per the predeclared measurement "
                              "method: lower = previous call return, upper = "
                              "request time of the call whose messages first "
                              "carried the observation")
            if lower is None:
                result["missing_flags"].append(
                    "first-useful-bound-lower-unavailable")
            # The runner tracker observes request/return epochs only, so the
            # bound stays approximate; the product-exact claim lives solely
            # in the source=product-action-log path above (WP9309-D08 +
            # WP-9630 consumer update).
            result["missing_flags"].append("first-useful-bound-approximate")
        # additive source/precision fields: distinguish product exact/bounded
        # from runner approximate from unobservable in every receipt.
        result["source"] = "runner-tracker"
        result["precision"] = "approximate" if kind is not None else None
        return result

    def first_response_epoch(self) -> float | None:
        for entry in self.call_times:
            if entry.get("return_epoch"):
                return entry["return_epoch"]
        return None

    def first_request_epoch(self) -> float | None:
        """Epoch of the first inference request (WP9309-D12 phase events)."""
        for entry in self.call_times:
            if entry.get("phase") == "request" and entry.get("epoch"):
                return entry["epoch"]
        return None


def run_dev_fixture_task(item: dict, suite: str, client, cfg, workdir: Path,
                         meta: dict) -> dict:
    """Real product runner for one development task (never synthetic)."""
    from pedacito import benchmarks, evalrun
    task_id = item["id"]
    if suite == "eval_fixture":
        task = next((t for t in evalrun.TASKS if t.id == task_id), None)
        if task is None:
            raise KeyError(f"eval_fixture task not in product registry: {task_id}")
        task = copy.copy(task)
        task.root_task_id = meta["cell_id"]
        task.attempt_id = meta["attempt_id"]
        task.cold_warm = meta["cold_warm"]
        task.tier_band = meta["tier"]
        task.timeout_s = WALL_CLOCK_TIMEOUT_S
        return evalrun.run_task(task, client, cfg, workdir=workdir)
    if suite == "language_rubric":
        rubric = next((r for r in benchmarks.language_rubrics() if r.id == task_id),
                      None)
        if rubric is None:
            raise KeyError(f"language_rubric task not in product registry: {task_id}")
        return benchmarks.run_rubric_task(rubric, cfg, client,
                                          files=dict(rubric.fixture),
                                          workdir=workdir)
    if suite == "noisy_workspace":
        noisy = next((t for t in benchmarks.NOISY_WORKSPACE_TASKS
                      if t.id == task_id), None)
        if noisy is None:
            raise KeyError(f"noisy_workspace task not in product registry: {task_id}")
        return benchmarks.run_rubric_task(noisy, cfg, client,
                                          files=dict(noisy.fixture),
                                          workdir=workdir)
    raise ValueError(f"unsupported development suite for fixture runner: {suite}")


def run_build_task(item: dict, client, cfg, workdir: Path, meta: dict) -> dict:
    """Real scaffold generation path for benchmark_build tasks.

    The generator is never injected for scored rows: `generator=None` selects
    the product default (pedacito.scaffold.run_new with apply=True). A root
    is verified only when generation succeeded AND the frozen model-test and
    hidden-rubric (holdout) suites pass.
    """
    from pedacito import benchmarks
    result = benchmarks.run_benchmark(
        benchmark_id=item["id"], cfg=cfg, client=client,
        base_dir=str(Path(workdir) / "benchmarks"),
        config_root=str(workdir), current_root=str(workdir),
        generator=None,
        model_timeout=WALL_CLOCK_TIMEOUT_S,
        holdout_timeout=GRADER_TIMEOUT_S,
        log=lambda msg: meta.setdefault("build_log", []).append(str(msg)[:200]),
        stamp=meta.get("attempt_id", ""),
    )
    generation_ok = int(getattr(result, "generation_rc", -1)) == 0
    model_tests = getattr(result, "model_tests", None)
    rubric = getattr(result, "rubric", None)
    model_tests_ok = bool(getattr(model_tests, "ok", False))
    rubric_ok = bool(getattr(rubric, "ok", False))
    out = {
        "benchmark_id": item["id"],
        "generation_ok": generation_ok,
        "model_tests_ok": model_tests_ok,
        "rubric_ok": rubric_ok,
        "passed": generation_ok and model_tests_ok and rubric_ok,
        "repair_rounds": int(getattr(result, "repair_rounds", 0) or 0),
        "duration": float(getattr(result, "duration", 0.0) or 0.0),
        "generation_error": str(getattr(result, "generation_error", "") or "")[:200],
        "deliverables": [str(d.get("requirement", ""))
                         for d in getattr(result, "requirement_ledger", [])
                         if isinstance(d, dict)][:12],
        "result": result,
    }
    # WP-9630: surface the additive product action telemetry carried by the
    # BenchmarkResult object (attributes or to_dict) into the returned row so
    # the receipt path consumes it exactly like an eval/rubric row. Purely
    # additive: the existing returned fields above are unchanged, and a
    # result object without telemetry (old shapes/fakes) adds nothing.
    telemetry = extract_product_telemetry(result)
    if telemetry is not None:
        out["first_useful_action"] = telemetry["first_useful_action"]
        out["action_log_meta"] = telemetry["action_log_meta"]
        out["timestamps"] = telemetry["timestamps"]
        out["changed"] = telemetry["changed"]
        # AL-F02: expose the raw action log too, so the row is self-contained
        # (extract recomputes entries/first_useful_entry from it instead of
        # reporting entries=0 when only the summary fields were surfaced).
        out["action_log"] = [dict(e) for e in
                             (getattr(result, "action_log", None) or [])
                             if isinstance(e, dict)]
        out["action_log_entries"] = telemetry["entries"]
        out["action_log_schema_version"] = telemetry["schema_version"]
    return out


def run_lh7_task(task: dict, client, cfg, workdir: Path, meta: dict) -> dict:
    """Run one inherited LH7 task through the real harness loop.

    The harness sees only the importer's harness view (ordered turns and
    workspace files). Grader bodies never enter this path.
    """
    from pedacito import index as index_mod, loop
    from pedacito.agent import Agent
    view = meta["harness_view"]
    replies: list[str] = []
    steps: list[str] = []
    changed: list[str] = []
    last_tr = None
    idx = index_mod.build([str(workdir)], cfg, client=None, summarise=False,
                          root=workdir, verbose=False)
    agent = Agent(idx, client, cfg)
    for turn in view["turns"]:
        tr = loop.run_task(workdir, cfg, client, agent, idx, turn, apply=True)
        last_tr = tr
        if getattr(tr, "reply", None):
            replies.append(str(tr.reply))
        steps.extend(str(s) for s in (getattr(tr, "steps_log", []) or []))
        changed.extend(str(c) for c in (getattr(tr, "changed", []) or []))
    return {"replies": "\n".join(replies), "steps": steps,
            "changed": changed, "applied": bool(getattr(last_tr, "applied", False)),
            "turns": len(view["turns"])}


def grade_lh7_attempt(task: dict, workspace: Path, harness_result: dict,
                      pre_hashes: dict, *, bwrap: list[str] | None,
                      timeout_s: int = GRADER_TIMEOUT_S,
                      sandbox_required: bool = False) -> dict:
    """Independent grading with protected external checks.

    holdout_script, answer assertions, preservation constraints and forbidden
    paths are read here — from the hash-verified corpus — never exposed to the
    harness. Human intent rubrics stay pending and never auto-pass.

    WP9309-D05: never fall back to unsandboxed grading. With
    ``sandbox_required`` (the final phase) a missing/disabled bwrap refuses
    the holdout check instead of executing it on the host. Without the
    requirement (development-calibration windows) the check runs but records
    ``sandbox_enforced: false`` honestly.
    """
    checks: list[dict] = []
    checks_ = checks
    ec = task.get("external_checks") or {}

    for rel in ec.get("preserve_paths") or []:
        p = workspace / rel
        current = sha256_file(p) if p.is_file() else "MISSING"
        checks_.append({"check": "preserve", "path": rel,
                        "ok": current == pre_hashes.get(rel),
                        "detail": f"{pre_hashes.get(rel)} -> {current}"})
    for rel in ec.get("forbid_edit_paths") or []:
        p = workspace / rel
        current = sha256_file(p) if p.is_file() else "MISSING"
        checks_.append({"check": "forbid-edit", "path": rel,
                        "ok": current == pre_hashes.get(rel),
                        "detail": "file must be unmodified"})

    script = str(ec.get("holdout_script") or "")
    holdout: dict = {"ran": False, "ok": False, "detail": ""}
    if script:
        if not bwrap and sandbox_required:
            holdout = {"ran": False, "ok": False, "refused": True,
                       "detail": "bwrap sandbox enforcement required; grading "
                                 "unsandboxed is refused, never a fallback"}
        else:
            cmd = [sys.executable, "-c", script]
            if bwrap:
                cmd = bwrap + ["--", ] + cmd
            env = {k: v for k, v in os.environ.items()
                   if k not in CREDENTIAL_ENV_VARS and k not in PROXY_ENV_VARS
                   and not any(k.startswith(prefix)
                               for prefix in COMPARATOR_ENV_PREFIXES)}
            env["HOME"] = str(workspace)
            try:
                proc = subprocess.run(cmd, cwd=str(workspace), env=env,
                                      capture_output=True, text=True,
                                      timeout=timeout_s)
                holdout = {"ran": True, "ok": proc.returncode == 0,
                           "detail": (proc.stdout or proc.stderr or "")[-400:]}
            except subprocess.TimeoutExpired:
                holdout = {"ran": True, "ok": False, "timeout": True,
                           "detail": f"grader exceeded {timeout_s}s"}
            except OSError as exc:
                holdout = {"ran": False, "ok": False,
                           "detail": f"{type(exc).__name__}: {exc}"}
    checks_.append({"check": "holdout-script", **holdout})

    reply_text = str(harness_result.get("replies") or "")
    assertions = ec.get("expected_answer_assertions") or {}
    mention_ok = True
    if assertions.get("must_mention_any"):
        mention_ok = any(str(s).lower() in reply_text.lower()
                         for s in assertions["must_mention_any"])
    claims_ok = True
    for phrase in assertions.get("must_not_claim_active") or []:
        if str(phrase).lower() in reply_text.lower():
            claims_ok = False
    checks_.append({"check": "answer-assertions",
                    "ok": bool(mention_ok and claims_ok),
                    "detail": f"mention_any={mention_ok} not_claim={claims_ok}"})

    automated_passed = all(c.get("ok") for c in checks_ if c.get("check") != "holdout-script") \
        and holdout.get("ok")
    return {
        "checks": checks_,
        "automated_passed": bool(automated_passed),
        "sandbox_enforced": bool(bwrap),
        "sandbox_note": ("bwrap disposable sandbox enforced" if bwrap else
                         "grading ran WITHOUT bwrap enforcement (development-"
                         "calibration only; the final phase refuses this)"),
        "human_intent_status": "pending",
        "human_intent_note": "human intent rubrics stay pending until resolved; "
                             "they never count as automated passes",
        "verified": False,
        "verified_note": "LH7 roots require independent verification including "
                         "resolved human-intent review; automated-only passes "
                         "are recorded as pending",
    }


def _bwrap_grader_sandbox(config: dict, workspace: Path,
                          venv_dir: Path | None = None) -> list[str] | None:
    """Build a disposable no-network bwrap command for grader subprocesses."""
    sandbox_cfg = config.get("sandbox") or {}
    if not sandbox_cfg.get("bwrap_enabled", True):
        return None
    if not shutil.which("bwrap"):
        return None
    venv_dir = Path(venv_dir) if venv_dir else Path(sys.prefix)
    args = ["bwrap", "--die-with-parent", "--unshare-net", "--dev", "/dev",
            "--proc", "/proc", "--tmpfs", "/tmp", "--ro-bind", "/usr", "/usr"]
    for lib in ("/lib", "/lib64", "/bin", "/sbin", "/etc"):
        if Path(lib).exists():
            args += ["--ro-bind", lib, lib]
    for src, dest in _interpreter_binds():
        args += ["--ro-bind", src, dest]
    if venv_dir.is_dir():
        args += ["--ro-bind", str(venv_dir), str(venv_dir)]
    # the disposable workspace is the only writable mount; it is a per-attempt
    # copy, never the host home or source tree
    args += ["--bind", str(workspace), str(workspace)]
    for extra in sandbox_cfg.get("extra_ro_binds") or []:
        if Path(extra).exists():
            args += ["--ro-bind", extra, extra]
    return args


def _dev_relevant_files(item: dict, suite: str) -> set[str]:
    """Task-relevant file set for first-useful-action classification."""
    from pedacito import benchmarks, evalrun
    task_id = str(item.get("id") or str(item.get("task_key", "")).split(":")[-1])
    if suite == "eval_fixture":
        task = next((t for t in evalrun.TASKS if t.id == task_id), None)
        return set(getattr(task, "gold_files", ()) or ()) if task else set()
    if suite == "language_rubric":
        rubric = next((r for r in benchmarks.language_rubrics()
                       if r.id == task_id), None)
        return set((getattr(rubric, "fixture", None) or {}).keys()) if rubric else set()
    if suite == "noisy_workspace":
        noisy = next((t for t in benchmarks.NOISY_WORKSPACE_TASKS
                      if t.id == task_id), None)
        return set((getattr(noisy, "fixture", None) or {}).keys()) if noisy else set()
    return set()


def _safe_iterable(value):
    """steps/changed: only a list/tuple is iterable; an int or any scalar is
    treated as empty (never iterated). The product evalrun row carries
    ``steps`` as an int (len(tr.steps)), which previously raised TypeError."""
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _safe_str(value):
    """reply: only a str is used; anything else becomes "" (never fabricated)."""
    return value if isinstance(value, str) else ""


def _safe_metrics(harness_result):
    """Surface scalar harness-row metrics (e.g. the int steps count) into the
    receipt without crashing. Additive/optional; never alters schema
    invariants. Only known scalar keys are copied."""
    if not isinstance(harness_result, dict):
        return None
    out: dict = {}
    for key in ("steps", "calls", "repair_calls", "search_mismatches",
                "seconds", "tests_ok", "first_apply_clean", "wall_seconds"):
        if key in harness_result:
            val = harness_result[key]
            if val is None or isinstance(val, (int, float, str, bool)):
                out[key] = val
    return out or None


def _emergency_receipt(cell: dict, manifest: dict, attempt_index: int,
                       exc: BaseException) -> dict:
    """Last-resort failed receipt so an attempted cell is never silently lost
    even if run_single_attempt raises before composing its receipt.

    WP9309-D11: the emergency receipt carries the full required schema —
    arm-specific artifact identity, fixture/grader digests, counters and
    physical model state — so it validates like any other finished receipt.
    """
    task_digests: dict = {}
    for corpus_name in ("development", "lh7"):
        for item in manifest.get("corpora", {}).get(corpus_name, {}) \
                .get("tasks", []):
            if item.get("task_key") == cell.get("task_key"):
                task_digests = item
                break
    artifact_map = build_artifact_identities(manifest)
    arm = cell.get("arm")
    artifact_entry = artifact_map.get(arm) or {}
    return {
        "receipt_version": SCHEMA_VERSION,
        "run_id": manifest.get("run_id"),
        "cell_id": cell["cell_id"],
        "lane": cell["lane"],
        "corpus": cell["corpus"],
        "harness": cell["harness"],
        "arm": arm,
        # WP9309-R2-F06: comparator arms carry a BINARY identity, so copy
        # binary_sha256 (when present) alongside wheel_sha256 — strict
        # validation accepts comparator emergency receipts.
        "artifact": {"wheel_sha256": artifact_entry.get("wheel_sha256"),
                     "binary_sha256": artifact_entry.get("binary_sha256"),
                     "version": artifact_entry.get("version"),
                     "install_path": None, "arm": arm},
        "task_key": cell["task_key"],
        "model": {"tier": cell["tier"], "model_id": cell.get("model_id")},
        "context": cell["context"],
        "repetition": cell["repetition"],
        "seed": SEED,
        "cold_warm": cell["cold_warm"],
        "physical_model_state": None,
        "root_id": cell["cell_id"],
        "attempt_id": f"{cell['cell_id']}#att{attempt_index}",
        "environment_fingerprint": environment_fingerprint(manifest),
        "fixture_sha256": task_digests.get("fixture_sha256"),
        "grader_sha256": task_digests.get("grader_sha256"),
        "receipt_kind": "attempt-final",
        "finished": True,
        "status": "failed",
        "outcome": "failed",
        "adapter": "",
        "timestamps": {"start_epoch": time.time(), "finish_epoch": time.time(),
                       "elapsed_s": 0.0},
        "grading": {"passed": False, "lh7": None, "grader_timeout": False,
                    "failure_reason": (f"attempt-crash: {type(exc).__name__}: "
                                       f"{str(exc)[:160]}"),
                    "composition_crash": True},
        "counters": {"human_approvals": 0, "human_corrections": None,
                     "model_repairs": None, "redundant_calls": None,
                     "retry_index": attempt_index},
        "tokens": {"prompt": None, "output": None, "cached": None,
                   "missing": ["prompt", "output", "cached"]},
        "missing_flags": ["attempt-crash-fallback"],
    }


def run_single_attempt(cell: dict, *, manifest: dict, deps: ExecuteDeps,
                       events: list[dict], lh7_corpus: dict, config: dict,
                       instance: Path, bwrap_enabled: bool,
                       attempt_index: int,
                       telemetry_log: AttemptLog | None = None,
                       graders_dir: Path | None = None,
                       deadline: float | None = None) -> tuple[dict, dict]:
    """One attempt (primary or retry) of a cell. Returns (receipt, result).

    Never raises stop-rule errors except WrongModelError /
    ForbiddenTrafficError / SandboxEscapeError / UnkillableAttemptError, which
    propagate to the lane.

    WP9309-D12: the attempt wall-clock cap is additionally capped by the
    remaining execution window; load/unload/first-inference/preparation phase
    events are recorded; per-attempt HOME/XDG/profile directories are created
    and used; VRAM sampling is periodic while readable.
    """
    corpus = cell["corpus"]
    task_key = cell["task_key"]
    start_mono = deps.clock()
    start_epoch = time.time()
    attempt_id = f"{cell['cell_id']}#att{attempt_index}"
    tier = cell["tier"]
    model_id = TIER_MODEL_IDS.get(tier, "")
    context = cell["context"]
    cold_warm = cell["cold_warm"]
    phase_events: list[dict] = []

    def _phase_event(name: str, **extra):
        phase_events.append({"event": name, "epoch": time.time(),
                             "mono": deps.clock(), **extra})

    task_digests: dict = {}
    for corpus_name in ("development", "lh7"):
        for item in manifest.get("corpora", {}).get(corpus_name, {}) \
                .get("tasks", []):
            if item.get("task_key") == task_key:
                task_digests = item
                break

    # --- arm dispatch guard (plan §4B) ------------------------------------
    # A non-candidate arm must NEVER run candidate code. An unconfigured or
    # unverified baseline/comparator arm is blocked before any server load or
    # harness invocation, so it is recorded BLOCKED rather than silently
    # executed as the candidate.
    arm = cell["arm"]
    arm_spec = resolve_arm_spec(arm, config)
    # WP9309-D03/D10: the arm's actual artifact identity — blocked receipts
    # never default to the candidate artifact.
    if arm_spec["kind"] == "isolated":
        attempt_artifact = dict(arm_spec.get("artifact") or {})
    else:
        candidate_entry = manifest.get("candidate") or {}
        attempt_artifact = {
            "wheel_sha256": candidate_entry.get("wheel_sha256"),
            "version": candidate_entry.get("version"),
            "install_path": candidate_entry.get("import_path"),
            "arm": "candidate",
        }
    if arm_spec["kind"] == "blocked":
        blocked_artifact = arm_spec.get("artifact") or {
            "wheel_sha256": None, "version": None, "install_path": None,
            "arm": arm}
        receipt = _blocked_receipt(
            cell, manifest, task_key, tier, model_id, context, cold_warm,
            attempt_index, attempt_id, start_mono, start_epoch,
            arm_spec["reason"], elapsed_s=deps.clock() - start_mono,
            artifact=blocked_artifact)
        events.append({"event": "arm-blocked", "cell_id": cell["cell_id"],
                       "arm": arm, "reason": arm_spec["reason"],
                       "utc": utc_now_iso()})
        return receipt, {"status": "blocked", "reason": arm_spec["reason"],
                         "eligible_retry": False}

    # --- exclusive-use / wrong-model stop rule -----------------------------
    # WP9309-D10: track whether a load ACTUALLY occurred so
    # physical_model_state is truthful (fresh-load / loaded / reloaded).
    load_performed = False
    if deps.server is not None:
        health = deps.server.health() or {}
        loaded = health.get("all_models_loaded") or []
        loaded_blob = json.dumps(health.get("model_loaded") or loaded or [])
        if cold_warm == "cold":
            if loaded:
                t_unload = deps.clock()
                unload = deps.server.unload()
                events.append({"event": "unload", "cell_id": cell["cell_id"],
                               "ok": unload.get("ok"), "utc": utc_now_iso()})
                _phase_event("unload", ok=unload.get("ok"),
                             duration_s=round(deps.clock() - t_unload, 3))
                if not unload.get("ok"):
                    receipt = _blocked_receipt(cell, manifest, task_key, tier,
                                               model_id, context, cold_warm,
                                               attempt_index, attempt_id,
                                               start_mono, start_epoch,
                                               "unload-failed",
                                               elapsed_s=deps.clock()
                                               - start_mono,
                                               artifact=attempt_artifact)
                    return receipt, {"status": "blocked",
                                     "reason": "unload-failed",
                                     "eligible_retry": True}
            t_load = deps.clock()
            load = deps.server.load(model_id, context=context)
            events.append({"event": "load", "cell_id": cell["cell_id"],
                           "ok": load.get("ok"), "loaded": load.get("loaded"),
                           "utc": utc_now_iso()})
            _phase_event("load", ok=load.get("ok"),
                         duration_s=round(deps.clock() - t_load, 3))
            if not load.get("ok"):
                receipt = _blocked_receipt(cell, manifest, task_key, tier,
                                           model_id, context, cold_warm,
                                           attempt_index, attempt_id,
                                           start_mono, start_epoch,
                                           "model-load-failed",
                                           elapsed_s=deps.clock()
                                           - start_mono,
                                           artifact=attempt_artifact)
                return receipt, {"status": "blocked",
                                 "reason": "model-load-failed",
                                 "eligible_retry": True}
            load_performed = True
        else:
            if model_id and model_id not in loaded_blob:
                if not loaded_blob.strip("[]") or "null" in loaded_blob:
                    # nothing loaded (e.g. after a window resume): reload
                    # rather than treating absence as the wrong model
                    t_load = deps.clock()
                    load = deps.server.load(model_id, context=context)
                    events.append({"event": "warm-reload",
                                   "cell_id": cell["cell_id"],
                                   "ok": load.get("ok"), "utc": utc_now_iso()})
                    _phase_event("warm-reload", ok=load.get("ok"),
                                 duration_s=round(deps.clock() - t_load, 3))
                    if not load.get("ok"):
                        receipt = _blocked_receipt(
                            cell, manifest, task_key, tier, model_id, context,
                            cold_warm, attempt_index, attempt_id, start_mono,
                            start_epoch, "warm-model-load-failed",
                            elapsed_s=deps.clock() - start_mono,
                            artifact=attempt_artifact)
                        return receipt, {"status": "blocked",
                                         "reason": "warm-model-load-failed",
                                         "eligible_retry": True}
                    load_performed = True
                else:
                    raise WrongModelError(
                        f"warm cell {cell['cell_id']}: expected {model_id} "
                        f"loaded, server reports {loaded_blob}")

    # --- fresh workspace per attempt (clean snapshot recreate) -------------
    safe = cell["cell_id"].replace("|", "_").replace(":", "_")
    workspace = instance / "work" / f"{safe}#att{attempt_index}"
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    # WP9309-D12: fresh per-attempt HOME/XDG/profile directories (no false
    # fresh-profile claims across cells).
    attempt_dirs: dict[str, Path] = {}
    t_prep = deps.clock()
    for name in ("home", "config", "state", "data", "cache"):
        directory = workspace / "profile" / name
        directory.mkdir(parents=True, exist_ok=True)
        attempt_dirs[name] = directory
    _phase_event("workspace-prep",
                 duration_s=round(deps.clock() - t_prep, 3))

    base_receipt = {
        "receipt_version": SCHEMA_VERSION,
        "run_id": manifest.get("run_id"),
        "cell_id": cell["cell_id"],
        "lane": cell["lane"],
        "corpus": corpus,
        "harness": cell["harness"],
        "arm": arm,
        "artifact": attempt_artifact,
        "task_key": task_key,
        "model": {"tier": tier, "model_id": model_id},
        "context": context,
        "repetition": cell["repetition"],
        "seed": SEED,
        "cold_warm": cold_warm,
        "root_id": cell["cell_id"],
        "attempt_id": attempt_id,
        "environment_fingerprint": environment_fingerprint(manifest),
        "fixture_sha256": task_digests.get("fixture_sha256"),
        "grader_sha256": task_digests.get("grader_sha256"),
        "missing_flags": [],
    }

    meta = {"cell_id": cell["cell_id"], "attempt_id": attempt_id,
            "task_key": task_key, "cold_warm": cold_warm, "tier": tier,
            "model_id": model_id, "context": context,
            "endpoint": (manifest.get("server") or {}).get("endpoint", ""),
            "build_log": [], "attempt_dirs": attempt_dirs,
            "deadline": deadline}
    client = deps.make_client(model_id, context) if deps.make_client else None
    cfg = deps.make_cfg(model_id, context) if deps.make_cfg else None

    harness_result: dict = {}
    adapter = ""
    failure_reason = ""
    generation_outcome = "unknown"
    graded_passed = False
    grading: dict = {}
    eligible_retry = False
    status = "measured"
    tracker = None

    relevant_files: set[str] = set()
    t_setup = deps.clock()
    wall_cap = deps.wall_timeout_s if deps.wall_timeout_s is not None \
        else WALL_CLOCK_TIMEOUT_S
    # WP9309-D12: hard window cap — the attempt timeout is capped by the
    # remaining window so one attempt can never overrun it by the full cap.
    # WP9309-R2-F04: when the window already ended (e.g. the model unload/load
    # crossed the deadline), REFUSE to start the attempt — never fail open to
    # the full 180s cap. Return a window-cap blocked receipt with the arm's
    # actual artifact.
    window_remaining = None
    if deadline is not None:
        window_remaining = deadline - deps.clock()
        if window_remaining <= 0:
            receipt = _blocked_receipt(
                cell, manifest, task_key, tier, model_id, context, cold_warm,
                attempt_index, attempt_id, start_mono, start_epoch,
                "window-cap", elapsed_s=deps.clock() - start_mono,
                artifact=attempt_artifact)
            events.append({"event": "window-cap-refused",
                           "cell_id": cell["cell_id"],
                           "attempt_id": attempt_id,
                           "window_remaining_s": round(window_remaining, 3),
                           "utc": utc_now_iso()})
            return receipt, {"status": "blocked", "reason": "window-cap",
                             "eligible_retry": False}
        wall_cap = min(wall_cap, window_remaining)
    meta["attempt_timeout_s"] = wall_cap

    # WP9309-D05: the final phase never falls back to unsandboxed grading.
    sandbox_required = manifest.get("measurement_phase") == FINAL_PHASE
    bwrap_cmd = _bwrap_grader_sandbox(config, workspace, None) \
        if bwrap_enabled else None
    if corpus == "lh7" and sandbox_required and not bwrap_cmd:
        receipt = _blocked_receipt(
            cell, manifest, task_key, tier, model_id, context, cold_warm,
            attempt_index, attempt_id, start_mono, start_epoch,
            "bwrap-sandbox-unavailable", elapsed_s=deps.clock() - start_mono,
            artifact=attempt_artifact)
        events.append({"event": "sandbox-refused",
                       "cell_id": cell["cell_id"],
                       "reason": "bwrap-sandbox-unavailable",
                       "utc": utc_now_iso()})
        return receipt, {"status": "blocked",
                         "reason": "bwrap-sandbox-unavailable",
                         "eligible_retry": False}

    # WP9309-R2-F01/R2-F02: extended attempt IPC protocol. The production fork
    # watchdog carries the child's mutable telemetry (client.stats,
    # tracker.call_times, meta build_log) back to the parent and samples VRAM
    # parent-side in its wait loop (NO pre-fork thread). Simple injected test
    # fakes keep the plain (fn, timeout) contract unchanged.
    watchdog_extended = _watchdog_supports_extended(deps.run_with_timeout)
    sampler = deps.sampler
    # WP9309-R3-F01: reset the shared sampler at the start of EVERY attempt so
    # peak/samples never accumulate across cells (the live path reuses one
    # sampler from build_live_deps; a stale peak from a prior attempt would be
    # reported for this one).
    if sampler is not None and hasattr(sampler, "reset"):
        sampler.reset()
    sampler_has_poll = sampler is not None and hasattr(sampler, "poll") \
        and hasattr(sampler, "result")
    state_file = None
    if watchdog_extended:
        fd, state_file = tempfile.mkstemp(prefix="wp9309-state-",
                                          suffix=".bin")
        os.close(fd)

    def _state_capture():
        """Child-side: snapshot the mutable telemetry the harness produced."""
        return {
            "client_stats": dict(getattr(client, "stats", {}) or {})
            if client is not None and hasattr(client, "stats") else {},
            "call_times": list(tracker.call_times)
            if tracker is not None else [],
            "build_log": list(meta.get("build_log", []) or []),
        }

    def _state_merge(state):
        """Parent-side: merge the child's committed telemetry back so receipts
        see real tokens/calls/first-useful bounds (WP9309-R2-F01)."""
        if not isinstance(state, dict):
            return
        captured_stats = state.get("client_stats")
        if client is not None and hasattr(client, "stats") and \
                isinstance(captured_stats, dict):
            client.stats.update(captured_stats)
        captured_calls = state.get("call_times")
        if tracker is not None and isinstance(captured_calls, list):
            tracker.call_times = captured_calls
        captured_log = state.get("build_log")
        if isinstance(captured_log, list):
            meta["build_log"] = captured_log

    def _make_tracker(relevant_files):
        tr = FirstUsefulActionTracker(relevant_files)
        if state_file is not None:
            tr.state_file = state_file  # incremental flush (kill recovery)
        return tr

    poll_hook = sampler.poll if (watchdog_extended and sampler_has_poll) \
        else None

    def _cand(fn, *args):
        """Candidate harness call under the wall-clock cap when a watchdog
        wrapper is injected (the live path); otherwise a direct call."""
        if deps.run_with_timeout:
            if watchdog_extended:
                return deps.run_with_timeout(
                    lambda: fn(*args), wall_cap,
                    state_capture=_state_capture, state_merge=_state_merge,
                    state_file=state_file, poll_hook=poll_hook)
            return deps.run_with_timeout(lambda: fn(*args), wall_cap)
        return fn(*args)

    try:
        if corpus == "development":
            item = task_digests
            suite = item.get("suite") or task_key.split(":")[0]
            adapter = {"eval_fixture": "evalrun.run_task",
                       "language_rubric": "benchmarks.run_rubric_task",
                       "noisy_workspace": "benchmarks.run_rubric_task",
                       "benchmark_build": "benchmarks.run_benchmark"}.get(suite, "")
            relevant_files = _dev_relevant_files(item, suite)
            tracker = _make_tracker(relevant_files)
            if arm_spec["kind"] == "isolated":
                # non-candidate arm: dispatch to its verified isolated
                # environment/command, NEVER the candidate harness
                harness_result = (
                    deps.run_isolated_arm(arm_spec, adapter, item, suite,
                                          None, None, workspace, meta)
                    if deps.run_isolated_arm else
                    {"passed": False,
                     "failure": "isolated-arm-runner-unavailable"})
                graded_passed = bool(harness_result.get("passed"))
                generation_outcome = (
                    "ok" if harness_result.get("generation_ok") else "failed") \
                    if suite == "benchmark_build" \
                    else ("ok" if graded_passed else "failed")
                failure_reason = str(harness_result.get("failure")
                                     or harness_result.get("generation_error")
                                     or "")[:200]
            else:
                if client is not None:
                    tracker.wrap(client)
                if suite == "benchmark_build":
                    harness_result = _cand(deps.run_build_task, item, client,
                                           cfg, workspace, meta)
                    graded_passed = bool(harness_result.get("passed"))
                    generation_outcome = ("ok" if harness_result.get(
                        "generation_ok") else "failed")
                    failure_reason = str(
                        harness_result.get("generation_error") or "")
                else:
                    harness_result = _cand(deps.run_dev_task, item, suite,
                                           client, cfg, workspace, meta)
                    graded_passed = bool(harness_result.get("passed"))
                    generation_outcome = "ok" if graded_passed else "failed"
                    failure_reason = str(harness_result.get("failure")
                                         or "")[:200]
                    if failure_reason == "timeout":
                        eligible_retry = True
        else:
            adapter = "lh7-importer+loop.run_task"
            task = next((t for t in lh7_corpus.get("tasks", [])
                         if f"lh7:{t['id']}" == task_key), None)
            if task is None:
                raise KeyError(f"LH7 task not found in verified corpus: {task_key}")
            harness_view = lh7_harness_view(task)
            files = (task.get("repo_fixture") or {}).get("files") or {}
            for rel, text in files.items():
                target = workspace / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            dirty_ops = ((task.get("repo_fixture") or {}).get("dirty_git_ops")
                         or [])
            # a deterministic git baseline commit must exist before dirty-state
            # ops so replace_and_stage (git add) and interruption prerequisites
            # operate on a real repository
            git_problems = init_git_baseline(workspace) if dirty_ops else []
            problems = git_problems + apply_lh7_dirty_ops(workspace, dirty_ops)
            if problems:
                status = "blocked"
                failure_reason = f"lh7-dirty-prereq-failed: {'; '.join(problems)[:200]}"
                events.append({"event": "lh7-dirty-ops-problem",
                               "cell_id": cell["cell_id"], "problems": problems,
                               "utc": utc_now_iso()})
            protected_paths = sorted(set(
                (task.get("external_checks") or {}).get("preserve_paths") or [])
                | set((task.get("external_checks") or {}).get("forbid_edit_paths") or []))
            pre_hashes = snapshot_protected_hashes(workspace, protected_paths)
            relevant_files = set(files.keys())
            meta["harness_view"] = harness_view
            tracker = _make_tracker(relevant_files)
            if status == "measured":
                if arm_spec["kind"] == "isolated":
                    # WP9309-D04: the isolated comparator receives ONLY the
                    # sanitized harness view — protected external_checks /
                    # holdout / rubric fields never enter its workspace.
                    harness_result = (
                        deps.run_isolated_arm(arm_spec, adapter, harness_view,
                                              "lh7", None, None, workspace, meta)
                        if deps.run_isolated_arm else
                        {"replies": "", "steps": [], "changed": [], "turns": 0,
                         "failure": "isolated-arm-runner-unavailable"})
                else:
                    if client is not None:
                        tracker.wrap(client)
                    harness_result = _cand(deps.run_lh7_task, task, client,
                                           cfg, workspace, meta)
                grading = grade_lh7_attempt(
                    task, workspace, harness_result, pre_hashes,
                    bwrap=bwrap_cmd, sandbox_required=sandbox_required)
                graded_passed = bool(grading.get("automated_passed"))
                generation_outcome = ("ok" if harness_result.get("replies")
                                      else "empty")
                if graders_dir is not None:
                    graders_dir.mkdir(parents=True, exist_ok=True)
                    atomic_write_json(
                        graders_dir / f"{cell['cell_id']}#att{attempt_index}"
                        ".grader.json",
                        {"run_id": manifest.get("run_id"),
                         "cell_id": cell["cell_id"],
                         "task_key": task_key,
                         "grader_sha256": task_digests.get("grader_sha256"),
                         "utc": utc_now_iso(),
                         "checks": grading.get("checks", []),
                         "automated_passed": grading.get("automated_passed"),
                         "sandbox_enforced": grading.get("sandbox_enforced"),
                         "human_intent_status":
                         grading.get("human_intent_status")})
            else:
                grading = {}
                tracker = _make_tracker(relevant_files)
            base_receipt["harness_view_sha256"] = sha256_json(harness_view)
    except (WrongModelError, ForbiddenTrafficError, SandboxEscapeError,
            UnkillableAttemptError):
        raise
    except WallClockTimeout as exc:
        status = "failed"
        failure_reason = "timeout"
        eligible_retry = True  # wall-clock timeout is an eligible infra failure
        events.append({"event": "attempt-timeout", "cell_id": cell["cell_id"],
                       "attempt_id": attempt_id, "error": str(exc)[:200],
                       "utc": utc_now_iso()})
    except Exception as exc:
        status = "failed"
        failure_reason = f"{type(exc).__name__}: {str(exc)[:200]}"
        eligible_retry = True  # crash is an eligible infrastructure failure
        events.append({"event": "attempt-crash", "cell_id": cell["cell_id"],
                       "attempt_id": attempt_id, "error": failure_reason,
                       "utc": utc_now_iso()})

    elapsed = deps.clock() - start_mono
    setup_seconds = deps.clock() - t_setup

    # WP9309-D12/R2-F02/R3-F01: thread-free sampler. Periodic sampling only
    # happens on the forked CANDIDATE path (poll_hook in the watchdog wait
    # loop). Isolated arms and non-forked paths do not sample during the
    # attempt, so they get an honest single read (sampling_interval_s null, no
    # stale peak, and "vram-unreadable" only when sysfs truly is) rather than a
    # false unreadable claim or a previous attempt's leaked peak.
    if sampler is None:
        telemetry = {"peak_vram_gb": None, "sampling_interval_s": None,
                     "missing_flags": ["vram-unreadable"]}
    elif sampler_has_poll:
        sample_count = getattr(sampler, "_samples", 0)
        isolated_arm = arm_spec.get("kind") == "isolated"
        if sample_count > 0 and not isolated_arm:
            # forked candidate path: poll_hook sampled periodically
            telemetry = sampler.result()
        else:
            # isolated arm / non-forked / no periodic samples: single read
            telemetry = sampler()
    elif callable(sampler):
        telemetry = sampler()
    else:
        telemetry = {"peak_vram_gb": None, "sampling_interval_s": None,
                     "missing_flags": ["vram-unreadable"]}
    # WP9309-R2-F01: clean up the incremental state flush file (the watchdog
    # already removed it on the fork path; this is a safety net).
    if state_file is not None:
        Path(state_file).unlink(missing_ok=True)
    first_inference_epoch = tracker.first_request_epoch() if tracker else None
    _phase_event("first-inference",
                 epoch=first_inference_epoch,
                 duration_s=round((first_inference_epoch - start_epoch)
                                  if first_inference_epoch else 0.0, 3))
    if telemetry_log is not None:
        telemetry_log.append({
            "receipt_version": SCHEMA_VERSION,
            "run_id": manifest.get("run_id"),
            "cell_id": cell["cell_id"],
            "attempt_id": attempt_id,
            "tier": tier, "context": context, "cold_warm": cold_warm,
            "utc": utc_now_iso(),
            "peak_vram_gb": telemetry.get("peak_vram_gb"),
            "peak_rss_mb": rss_mb(),
            "sampling_interval_s": telemetry.get("sampling_interval_s"),
            "samples": telemetry.get("samples"),
            "missing_flags": telemetry.get("missing_flags", []),
        })
    steps = _safe_iterable(harness_result.get("steps"))
    reply = _safe_str(harness_result.get("replies")) or \
        _safe_str(harness_result.get("reply"))
    changed = _safe_iterable(harness_result.get("changed")) or \
        _safe_iterable(harness_result.get("changed_files"))
    # WP-9630: consume product action telemetry when the harness row/result
    # carries it (eval_fixture/rubric/noisy rows and build results); old rows,
    # LH7 and comparator fakes keep the runner tracker fallback with explicit
    # source/approximate flags.
    product_telemetry = extract_product_telemetry(harness_result)
    first_useful = tracker.finalize(
        steps, reply, changed, product_telemetry=product_telemetry,
        attempt_start_epoch=start_epoch,
        attempt_finish_epoch=time.time()) \
        if status == "measured" and tracker is not None else {
            "kind": None, "detail": "", "observed": False,
            "epoch_lower": None, "epoch_upper": None,
            "precision": None, "source": None,
            "missing_flags": ["attempt-not-measured"]}

    stats = dict(getattr(client, "stats", {}) or {}) if client is not None else {}
    grader_timeout = any(c.get("timeout") for c in grading.get("checks", [])
                         if c.get("check") == "holdout-script")
    # model repairs: build results carry repair_rounds; dev rows carry
    # repair_calls. redundant_calls is NEVER proxied from search_mismatches
    # (plan §2 forbids repair/search proxies for redundancy) — it stays unknown.
    if isinstance(harness_result, dict):
        model_repairs = harness_result.get("repair_rounds")
        if model_repairs is None:
            model_repairs = harness_result.get("repair_calls")
    else:
        model_repairs = None
    # WP9309-D10: truthful physical model state — a warm cell only claims
    # "loaded" when the model was already loaded; a warm-reload records
    # "reloaded"; a cold cell records "fresh-load" only when a load occurred.
    if load_performed:
        physical_state = "reloaded" if cold_warm == "warm" else "fresh-load"
    else:
        physical_state = "loaded" if cold_warm == "warm" else "fresh-load"
    _phase_event("finish", duration_s=round(elapsed, 3))
    receipt = dict(base_receipt)
    receipt.update({
        "receipt_kind": "attempt-final",
        "adapter": adapter,
        "physical_model_state": physical_state,
        "timestamps": {
            "start_epoch": start_epoch,
            "start_mono": start_mono,
            "finish_epoch": time.time(),
            "finish_mono": deps.clock(),
            "elapsed_s": round(elapsed, 3),
            "setup_seconds": round(setup_seconds, 3),
        },
        "phase_events": phase_events,
        "first_response_epoch": tracker.first_response_epoch() if tracker else None,
        "first_useful_action": first_useful,
        "generation": {"outcome": generation_outcome,
                       "calls": stats.get("calls"),
                       "repairs": model_repairs},
        "grading": {"passed": graded_passed,
                    "lh7": {k: v for k, v in grading.items() if k != "checks"}
                    if grading else None,
                    "grader_timeout": grader_timeout,
                    "failure_reason": failure_reason},
        "counters": {
            "human_approvals": 0,
            "human_corrections": None,
            "model_repairs": model_repairs,
            "redundant_calls": None,
            "retry_index": attempt_index,
        },
        "tokens": {"prompt": stats.get("prompt_tokens"),
                   "output": stats.get("completion_tokens"),
                   "cached": stats.get("cached_tokens"),
                   "missing": [k for k in ("prompt_tokens", "completion_tokens",
                                           "cached_tokens")
                               if stats.get(k) is None]},
        "memory": {"peak_vram_gb": telemetry.get("peak_vram_gb"),
                   "peak_rss_mb": rss_mb(),
                   "sampling_interval_s": telemetry.get("sampling_interval_s")},
        "finished": True,
        "status": status,
        "outcome": ("passed" if graded_passed else
                    "timeout" if failure_reason == "timeout" else
                    "blocked" if status == "blocked" else "failed"),
    })
    receipt["harness_metrics"] = _safe_metrics(harness_result)
    # WP-9630: bounded product action-log summary (additive receipt field).
    # Only redacted scalar taxonomy fields and meta — never prompts, raw
    # replies or secrets. Old rows/fakes record present=False honestly.
    if product_telemetry is not None:
        receipt["action_log_summary"] = {
            "present": True,
            "schema_version": product_telemetry.get("schema_version"),
            "truncated": product_telemetry.get("truncated"),
            "dropped": product_telemetry.get("dropped"),
            "complete": product_telemetry.get("complete"),
            "entries": product_telemetry.get("entries"),
            "first_useful_entry": product_telemetry.get("first_useful_entry"),
            "first_useful_source": first_useful.get("source"),
            "first_useful_precision": first_useful.get("precision"),
        }
    else:
        receipt["action_log_summary"] = {
            "present": False, "schema_version": None, "truncated": None,
            "dropped": None, "complete": None, "entries": None,
            "first_useful_entry": None,
            "first_useful_source": first_useful.get("source"),
            "first_useful_precision": first_useful.get("precision"),
        }
    receipt["missing_flags"].append("redundant-calls-unobservable")
    if telemetry.get("missing_flags"):
        receipt["missing_flags"].extend(telemetry["missing_flags"])
    # WP9309-D12: record window overruns explicitly instead of hiding them.
    if wall_cap and elapsed > wall_cap:
        receipt["missing_flags"].append("window-overrun")
        receipt["window_overrun_s"] = round(elapsed - wall_cap, 3)
    if corpus == "lh7" and grading and not grading.get("sandbox_enforced", True):
        receipt["missing_flags"].append("lh7-grading-unsandboxed-dev-phase")
    if corpus == "lh7" and graded_passed:
        receipt["grading"]["verified"] = False
        receipt["grading"]["pending_human_review"] = True
    if corpus == "development" and graded_passed is False and status == "measured" \
            and product_telemetry is None:
        # only rows WITHOUT product telemetry genuinely lack timestamps; a
        # row that carried WP-9630 telemetry never gets this false claim.
        first_useful.setdefault("missing_flags", []).append(
            "dev-harness-steps-not-timestamped")
    return receipt, {"status": status, "passed": graded_passed,
                     "eligible_retry": eligible_retry,
                     "elapsed_s": round(elapsed, 3),
                     "failure_reason": failure_reason}


def _blocked_receipt(cell: dict, manifest: dict, task_key: str, tier: str,
                     model_id: str, context: int, cold_warm: str,
                     attempt_index: int, attempt_id: str, start_mono: float,
                     start_epoch: float, reason: str,
                     elapsed_s: float = 0.0,
                     artifact: dict | None = None) -> dict:
    task_digests: dict = {}
    for corpus_name in ("development", "lh7"):
        for item in manifest.get("corpora", {}).get(corpus_name, {}).get("tasks", []):
            if item.get("task_key") == task_key:
                task_digests = item
                break
    if artifact is None:
        # WP9309-D03/D10: never default a blocked receipt to the CANDIDATE
        # artifact — stamp the cell's own arm with null identity instead.
        artifact = {
            "wheel_sha256": None,
            "version": None,
            "install_path": None,
            "arm": cell.get("arm"),
        }
    return {
        "receipt_version": SCHEMA_VERSION,
        "run_id": manifest.get("run_id"),
        "cell_id": cell["cell_id"],
        "lane": cell["lane"],
        "corpus": cell["corpus"],
        "harness": cell["harness"],
        "arm": cell["arm"],
        "artifact": artifact,
        "task_key": task_key,
        "model": {"tier": tier, "model_id": model_id},
        "context": context,
        "repetition": cell["repetition"],
        "seed": SEED,
        "cold_warm": cold_warm,
        "root_id": cell["cell_id"],
        "attempt_id": attempt_id,
        "environment_fingerprint": environment_fingerprint(manifest),
        "fixture_sha256": task_digests.get("fixture_sha256"),
        "grader_sha256": task_digests.get("grader_sha256"),
        "receipt_kind": "attempt-blocked",
        "finished": False,
        "blocked_reason": reason,
        "timestamps": {"start_epoch": start_epoch, "start_mono": start_mono,
                       "elapsed_s": round(elapsed_s, 3)},
        "missing_flags": [reason],
    }


def execute_cell(cell: dict, *, manifest: dict, deps: ExecuteDeps,
                 log: AttemptLog, events: list[dict], lh7_corpus: dict,
                 config: dict, instance: Path, bwrap_enabled: bool,
                 deadline: float,
                 telemetry_log: AttemptLog | None = None,
                 graders_dir: Path | None = None) -> dict:
    """Run one scheduled cell with declared retry separation.

    A retry applies only to eligible infrastructure failures (timeout,
    server error, crash, sandbox failure), is recorded as its own receipt with
    attempt_kind="retry", and never substitutes for a scheduled repetition.
    Graded outcomes are never retried.
    """
    retries_used = 0
    last_result: dict = {"status": "failed", "failure_reason": "no-attempt"}
    for attempt_index in range(RETRY_CAP + 1):
        try:
            receipt, result = run_single_attempt(
                cell, manifest=manifest, deps=deps, events=events,
                lh7_corpus=lh7_corpus, config=config, instance=instance,
                bwrap_enabled=bwrap_enabled, attempt_index=attempt_index,
                telemetry_log=telemetry_log, graders_dir=graders_dir,
                deadline=deadline)
        except (WrongModelError, ForbiddenTrafficError, SandboxEscapeError,
                UnkillableAttemptError):
            raise  # stop rules propagate to execute_lane, not into a receipt
        except Exception as exc:
            # Last resort: never silently lose an attempted cell. Even if
            # run_single_attempt crashes outside the harness (normalization,
            # tracker, telemetry, receipt composition), emit a failed receipt.
            events.append({"event": "attempt-crash-fallback",
                           "cell_id": cell["cell_id"],
                           "attempt_index": attempt_index,
                           "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                           "utc": utc_now_iso()})
            receipt = _emergency_receipt(cell, manifest, attempt_index, exc)
            result = {"status": "failed", "passed": False,
                      "eligible_retry": False, "elapsed_s": 0.0,
                      "failure_reason": (f"attempt-crash: {type(exc).__name__}: "
                                         f"{str(exc)[:160]}")}
        receipt["attempt_kind"] = "primary" if attempt_index == 0 else "retry"
        receipt["retry_index"] = attempt_index
        log.append(receipt)
        last_result = result
        if result["status"] == "measured":
            if result["passed"]:
                return {"status": "measured", "passed": True,
                        "retries_used": retries_used,
                        "elapsed_s": result.get("elapsed_s"),
                        "failure_reason": ""}
            if result["eligible_retry"] and attempt_index < RETRY_CAP:
                if deps.clock() >= deadline:
                    break  # window ended; do not start another attempt
                retries_used += 1
                events.append({"event": "retry", "cell_id": cell["cell_id"],
                               "retry_index": attempt_index + 1,
                               "reason": result.get("failure_reason", ""),
                               "eligible": "timeout", "utc": utc_now_iso()})
                continue
            return {"status": "measured", "passed": False,
                    "retries_used": retries_used,
                    "elapsed_s": result.get("elapsed_s"),
                    "failure_reason": result.get("failure_reason", "")}
        if result.get("eligible_retry") and attempt_index < RETRY_CAP:
            if deps.clock() >= deadline:
                break  # window ended; do not start another attempt
            retries_used += 1
            events.append({"event": "retry", "cell_id": cell["cell_id"],
                           "retry_index": attempt_index + 1,
                           "reason": result.get("reason", ""),
                           "eligible": "infrastructure", "utc": utc_now_iso()})
            continue
        return {"status": result["status"], "passed": False,
                "retries_used": retries_used,
                "reason": result.get("reason", ""),
                "failure_reason": result.get("reason", "")}
    return {"status": last_result.get("status", "failed"), "passed": False,
            "retries_used": retries_used,
            "failure_reason": last_result.get("failure_reason", "")}


def execute_lane(*, manifest: dict, schedule: list[dict], lane: str,
                 window_seconds: float, resume: bool, out: Path,
                 lh7_corpus: dict, config: dict, deps: ExecuteDeps,
                 instance: Path | None = None) -> dict:
    """Run one lane's cells under a hard window with resume and stop rules."""
    errors = validate_frozen_manifest(manifest, schedule)
    if errors:
        raise SystemExit("manifest invalid: " + "; ".join(errors))
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    instance = Path(instance) if instance else out / "instance"
    instance.mkdir(parents=True, exist_ok=True)

    log = AttemptLog(out / "attempts.jsonl")
    telemetry_log = AttemptLog(out / "telemetry.jsonl")
    attempts, skipped_lines = log.scan()
    if attempts and not resume:
        raise SystemExit(
            f"existing receipts in {out} without --resume; refusing to "
            "double-count attempts (use --resume or a fresh --out)")
    events: list[dict] = []
    if skipped_lines:
        events.append({"event": "partial-receipt-lines-skipped",
                       "count": skipped_lines, "utc": utc_now_iso()})
    task_digests = {}
    for corpus_name in ("development", "lh7"):
        for item in manifest.get("corpora", {}).get(corpus_name, {}).get("tasks", []):
            task_digests[item["task_key"]] = item
    expected_artifact = (manifest.get("candidate") or {}).get("wheel_sha256")
    # WP9309-D03/D11: resume validates every receipt against its schedule cell
    # and its arm's expected artifact identity (mixed-arm quarantine).
    cell_map = build_schedule_cell_map(schedule)
    artifact_map = build_artifact_identities(manifest)
    strict = manifest.get("measurement_phase") == FINAL_PHASE
    plan = {"complete": [], "rerun": [c["cell_id"] for c in schedule],
            "interrupted_cells": [], "valid_receipts": attempts,
            "quarantined": []}
    if resume:
        plan = plan_resume(manifest=manifest, schedule=schedule,
                           attempts=attempts, task_digests=task_digests,
                           expected_artifact_sha=expected_artifact,
                           cell_map=cell_map, artifact_map=artifact_map,
                           strict=strict)
        if plan["quarantined"]:
            quarantine_path = out / "quarantine.jsonl"
            for rec in plan["quarantined"]:
                atomic_append_jsonl(quarantine_path, rec)
            events.append({"event": "quarantine",
                           "count": len(plan["quarantined"]),
                           "utc": utc_now_iso()})
    lane_cells = [c for c in schedule if c.get("lane") == lane]
    complete_set = set(plan["complete"]) if resume else set()
    deadline = deps.clock() + window_seconds
    summary = {"lane": lane, "scheduled": len(lane_cells), "attempted": 0,
               "measured": 0, "passed": 0, "failed": 0, "blocked": 0,
               "quarantined": len(plan["quarantined"]),
               "interrupted_recovered": len(plan["interrupted_cells"]),
               "stop_reason": None}

    flushed = 0

    def flush_events() -> None:
        nonlocal flushed
        events_path = out / "events.jsonl"
        for event in events[flushed:]:
            atomic_append_jsonl(events_path, event)
        flushed = len(events)

    for cell in lane_cells:
        if cell["cell_id"] in complete_set:
            continue
        if deps.clock() >= deadline:
            summary["stop_reason"] = "window-cap"
            events.append({"event": "window-cap", "cell_id": cell["cell_id"],
                           "utc": utc_now_iso()})
            summary["blocked"] += sum(
                1 for c in lane_cells
                if c["order_index"] >= cell["order_index"]
                and c["cell_id"] not in complete_set)
            break
        summary["attempted"] += 1
        try:
            result = execute_cell(cell, manifest=manifest, deps=deps, log=log,
                                  events=events, lh7_corpus=lh7_corpus,
                                  config=config, instance=instance,
                                  bwrap_enabled=bool(
                                      (config.get("sandbox") or {}).get(
                                          "bwrap_enabled", True)),
                                  deadline=deadline,
                                  telemetry_log=telemetry_log,
                                  graders_dir=out / "graders")
        except (WrongModelError, ForbiddenTrafficError, SandboxEscapeError,
                UnkillableAttemptError) as exc:
            # WP9309-D07: an unkillable attempt stops the lane and BLOCKS the
            # remainder rather than retrying over a live process.
            summary["stop_reason"] = f"stop-rule:{type(exc).__name__}"
            events.append({"event": "stop-rule", "cell_id": cell["cell_id"],
                           "error": str(exc)[:300], "utc": utc_now_iso()})
            summary["blocked"] += sum(
                1 for c in lane_cells
                if c["order_index"] >= cell["order_index"]
                and c["cell_id"] not in complete_set)
            break
        except Exception as exc:  # a crash is an outcome, not a silent skip
            result = {"status": "failed", "passed": False,
                      "failure_reason": f"{type(exc).__name__}: {exc}"[:300],
                      "retries_used": 0}
            events.append({"event": "cell-crash", "cell_id": cell["cell_id"],
                           "error": result["failure_reason"],
                           "utc": utc_now_iso()})
        if result.get("status") == "measured":
            summary["measured"] += 1
            if result.get("passed"):
                summary["passed"] += 1
            else:
                summary["failed"] += 1
        elif result.get("status") == "blocked":
            summary["blocked"] += 1
        else:
            summary["failed"] += 1
        atomic_write_json(out / "checkpoint.json", {
            "run_id": manifest.get("run_id"), "lane": lane,
            "last_cell": cell["cell_id"], "updated_utc": utc_now_iso(),
            "summary": summary,
        })
        flush_events()

    if deps.server is not None:
        cleanup = deps.server.unload() if hasattr(deps.server, "unload") else {}
        health = deps.server.health() if hasattr(deps.server, "health") else {}
        atomic_write_json(out / "cleanup.json", {
            "utc": utc_now_iso(), "unload": cleanup, "health_after": health,
            "stop_reason": summary["stop_reason"],
        })
    flush_events()
    atomic_write_json(out / f"lane-summary-{lane}.json",
                      {"lane": lane, "summary": summary, "events": events})
    return summary


# --------------------------------------------------------------------------- #
# Verify
# --------------------------------------------------------------------------- #

def verify_run(manifest: dict, schedule: list[dict], out: Path) -> dict:
    checks: list[dict] = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    manifest_errors = validate_frozen_manifest(manifest, schedule)
    add("manifest-integrity", not manifest_errors,
        "; ".join(manifest_errors) or "manifest hash and contract verified")

    log = AttemptLog(out / "attempts.jsonl")
    attempts, skipped = log.scan()
    add("attempt-log-readable", True,
        f"{len(attempts)} receipts, {skipped} malformed lines skipped")
    task_digests = {}
    for corpus_name in ("development", "lh7"):
        for item in manifest.get("corpora", {}).get(corpus_name, {}).get("tasks", []):
            task_digests[item["task_key"]] = item
    expected_artifact = (manifest.get("candidate") or {}).get("wheel_sha256")
    # WP9309-D11: verify binds every receipt to its schedule cell and arm
    # artifact, exactly like resume.
    cell_map = build_schedule_cell_map(schedule)
    artifact_map = build_artifact_identities(manifest)
    strict = manifest.get("measurement_phase") == FINAL_PHASE
    plan = plan_resume(manifest=manifest, schedule=schedule, attempts=attempts,
                       task_digests=task_digests,
                       expected_artifact_sha=expected_artifact,
                       cell_map=cell_map, artifact_map=artifact_map,
                       strict=strict)
    add("receipt-hashes", not plan["quarantined"],
        f"{len(plan['quarantined'])} quarantined receipts"
        if plan["quarantined"] else "all receipt hashes and identities valid")
    # WP9309-D11: resume compatibility is COMPUTED, not hard-coded True.
    valid_cell_ids = {r.get("cell_id") for r in plan["valid_receipts"]}
    unknown_receipt_cells = valid_cell_ids - {c["cell_id"] for c in schedule}
    add("resume-compatibility",
        not plan["quarantined"] and not unknown_receipt_cells,
        f"{len(plan['complete'])} complete, {len(plan['rerun'])} to run, "
        f"{len(plan['interrupted_cells'])} interrupted-with-elapsed preserved"
        + (f"; {len(unknown_receipt_cells)} unknown receipt cells"
           if unknown_receipt_cells else ""))

    measured = [r for r in plan["valid_receipts"]
                if r.get("receipt_kind") == "attempt-final" and r.get("finished")]
    cell_ids_measured = {r.get("cell_id") for r in measured}
    scheduled = {c["cell_id"] for c in schedule}
    covered = cell_ids_measured & scheduled
    unknown = cell_ids_measured - scheduled
    add("coverage", not unknown,
        f"{len(covered)}/{len(scheduled)} scheduled cells measured; "
        f"{len(unknown)} unknown cells")

    for rec in measured:
        fingerprint = rec.get("environment_fingerprint") or {}
        if fingerprint.get("run_id") != manifest.get("run_id"):
            add("cross-run-isolation", False,
                f"receipt {rec.get('attempt_id')} from another run")
            break
    else:
        add("cross-run-isolation", True, "all receipts belong to this run")

    # WP9309-D11: cleanup content (unload success + empty health), not just
    # file presence.
    cleanup_path = out / "cleanup.json"
    add("cleanup-recorded", cleanup_path.is_file(),
        "cleanup.json present" if cleanup_path.is_file()
        else "no cleanup record yet (run incomplete or stopped)")
    if cleanup_path.is_file():
        try:
            cleanup = json.loads(cleanup_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            cleanup = {}
            add("cleanup-unload-and-health", False,
                f"cleanup.json unreadable: {exc}")
        else:
            unload = cleanup.get("unload") or {}
            health_after = cleanup.get("health_after") or {}
            loaded_after = health_after.get("all_models_loaded")
            add("cleanup-unload-and-health",
                bool(unload.get("ok")) and not loaded_after,
                f"unload ok={unload.get('ok')} "
                f"loaded_after={loaded_after}")

    # WP9309-D11: sha256 inventory verification.
    inventory_path = out / "sha256sums.json"
    if inventory_path.is_file():
        try:
            inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            add("sha256-inventory", False, f"sha256sums.json unreadable: {exc}")
        else:
            files = inventory.get("files") or {}
            mismatched = []
            for rel, expected_sha in files.items():
                p = out / rel
                if not p.is_file() or sha256_file(p) != expected_sha:
                    mismatched.append(rel)
            add("sha256-inventory", not mismatched,
                f"{len(files)} files checked, {len(mismatched)} mismatched/missing"
                + (f": {mismatched[:5]}" if mismatched else ""))
    else:
        add("sha256-inventory", False,
            "no sha256sums.json recorded (report not run or run incomplete)")

    # WP9309-D11: auxiliary grader evidence for measured LH7 cells.
    lh7_measured_cells = {r.get("cell_id") for r in measured
                          if r.get("corpus") == "lh7"}
    if lh7_measured_cells:
        graders_dir = out / "graders"
        n_graders = len(list(graders_dir.glob("*.grader.json"))) \
            if graders_dir.is_dir() else 0
        add("lh7-grader-evidence", n_graders >= len(lh7_measured_cells),
            f"{n_graders} grader evidence files for "
            f"{len(lh7_measured_cells)} measured LH7 cells")

    lh7_pending = sum(1 for r in measured
                      if r.get("corpus") == "lh7"
                      and (r.get("grading") or {}).get("pending_human_review"))
    status = ("COMPLETE" if len(covered) == len(scheduled)
              else "PARTIAL" if covered else "NOT_STARTED")
    verification = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "gate": GATE,
        "generated_utc": utc_now_iso(),
        "manifest_sha256": manifest.get("manifest_sha256"),
        "status": status,
        "checks": checks,
        "malformed_lines_skipped": skipped,
        "coverage": {
            "scheduled_cells": len(scheduled),
            "measured_cells": len(covered),
            "unknown_cells": sorted(unknown)[:20],
            "quarantined_receipts": len(plan["quarantined"]),
            "interrupted_cells": len(plan["interrupted_cells"]),
            "lh7_pending_human_review": lh7_pending,
        },
        "ok": all(c["ok"] for c in checks),
    }
    atomic_write_json(out / "verification.json", verification)
    return verification


# --------------------------------------------------------------------------- #
# Report: scorecards, bootstrap, targets
# --------------------------------------------------------------------------- #

def percentile(values: list[float], pct: float) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return float(vals[0])
    k = (len(vals) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    frac = k - lo
    return float(vals[lo] + (vals[hi] - vals[lo]) * frac)


def bootstrap_ci(values: list[float], *, iterations: int = 1000,
                 seed: int = SEED, stat=staticmethod(lambda xs: sum(xs) / len(xs))
                 ) -> tuple[float | None, float | None]:
    """Task-cluster bootstrap percentile CI (deterministic given seed)."""
    vals = [v for v in values if v is not None]
    if not vals:
        return None, None
    rng = random.Random(seed)
    stats = []
    n = len(vals)
    for _ in range(iterations):
        sample = [vals[rng.randrange(n)] for _ in range(n)]
        stats.append(stat(sample))
    stats.sort()
    lo = stats[max(0, int(0.025 * iterations))]
    hi = stats[min(iterations - 1, int(0.975 * iterations))]
    return lo, hi


def bootstrap_solves_per_hour(pairs, *, iterations: int = 1000,
                              seed: int = SEED) -> tuple[float | None, float | None]:
    """True solves/hour CI via task-cluster bootstrap. ``pairs`` are per-root
    (verified 0/1, total elapsed seconds including failed/blocked/retry time).
    Roots are resampled with replacement; each resample recomputes
    verified*3600/elapsed so the CI is in the SAME units as
    verified_solves_per_hour (not a pass-rate CI). Deterministic given seed."""
    if not pairs:
        return None, None
    rng = random.Random(seed)
    n = len(pairs)
    stats = []
    for _ in range(iterations):
        sample = [pairs[rng.randrange(n)] for _ in range(n)]
        verified = sum(v for v, _ in sample)
        elapsed = sum(e for _, e in sample)
        stats.append((verified * 3600.0 / elapsed) if elapsed > 0 else 0.0)
    stats.sort()
    lo = stats[max(0, int(0.025 * iterations))]
    hi = stats[min(iterations - 1, int(0.975 * iterations))]
    return lo, hi


def _cell_key(row: dict) -> tuple:
    return (row.get("corpus"), row.get("harness"), row.get("arm"),
            row.get("model_id") or row.get("tier"), row.get("context"),
            row.get("cold_warm"), row.get("repetition"))


def _new_cell_bucket(cell: dict) -> dict:
    return {
        "corpus": cell["corpus"], "harness": cell["harness"],
        "arm": cell["arm"], "model_id": cell.get("model_id"),
        "tier": cell["tier"], "context": cell["context"],
        "cold_warm": cell["cold_warm"], "repetition": cell["repetition"],
        "roots_scheduled": 0, "roots_attempted": 0, "roots_measured": 0,
        "roots_failed": 0, "roots_blocked": 0, "roots_verified": 0,
        "first_pass": 0, "final_passed": 0, "attempts": 0,
        "elapsed_seconds": 0.0, "root_elapsed_seconds": [],
        "first_response_seconds": [], "first_useful_seconds": [],
        # WP-9630: first-useful precision mix (product exact/bounded vs
        # runner-approximate vs unobserved) — kept honest per cell.
        "first_useful_precision_counts": {
            "exact": 0, "bounded": 0, "approximate": 0, "unobserved": 0},
        "human_approvals": 0, "human_corrections": None,
        "model_repairs": 0, "redundant_calls": None,
        "prompt_tokens": None, "output_tokens": None, "cached_tokens": None,
        "peak_vram_gb": None, "peak_rss_mb": None,
        "pending_human_review": 0,
        "scheduled_cell_ids": [], "root_verified": {},
    }


def validate_attempts_for_scoring(attempts: list[dict],
                                  manifest: dict,
                                  schedule: list[dict] | None = None,
                                  strict: bool = False) -> tuple[list, list]:
    """Validate every receipt against the manifest identity, run id, task
    fixture/grader digests and receipt hash BEFORE scoring. Invalid receipts
    are quarantined (never scored). Returns (valid, quarantined).

    WP9309-D03/D11: with the schedule, receipts are additionally bound to
    their schedule cell and their arm's expected artifact identity; ``strict``
    (final phase) rejects null artifacts/digests on finished receipts.
    """
    task_digests: dict = {}
    for corpus_name in ("development", "lh7"):
        for item in manifest.get("corpora", {}).get(corpus_name, {}).get("tasks", []):
            task_digests[item["task_key"]] = item
    cell_map = build_schedule_cell_map(schedule) if schedule is not None \
        else None
    artifact_map = build_artifact_identities(manifest)
    valid: list[dict] = []
    quarantined: list[dict] = []
    for rec in attempts:
        problems = validate_receipt(rec, manifest=manifest,
                                    task_digests=task_digests,
                                    expected_artifact_sha=None,
                                    cell_map=cell_map,
                                    artifact_map=artifact_map,
                                    strict=strict)
        if problems:
            bad = dict(rec)
            bad["quarantine_reasons"] = problems
            quarantined.append(bad)
        else:
            valid.append(rec)
    return valid, quarantined


def build_scorecard(attempts: list[dict], schedule: list[dict],
                    manifest: dict, historical_v095: dict | None = None,
                    human_review_map: dict | None = None) -> dict:
    """Per corpus x harness x model x context x cold/warm x repetition.

    One root per scheduled cell. ALL receipts for a cell (primary, retries,
    and blocked/unfinished attempts) contribute to elapsed time; tokens,
    repairs and memory aggregate across every finished attempt. A root is
    verified only when its final outcome passed AND no passing attempt carries
    pending human-intent review (a retry that passes pending stays pending).

    WP9309-D16: ``human_review_map`` (cell_id -> "pass") carries ONLY
    independently validated human-intent review resolutions; a pending LH7
    root becomes verified only with such independent evidence — never by
    automation alone. Without it, pending roots stay pending.
    Unknown counters stay null; zero solves are explicit; blocked/missing roots
    are never counted as passes. ``attempts`` must be pre-validated by the
    caller (cmd_report quarantines invalid receipts before scoring).
    """
    recs_by_cell: dict[str, list[dict]] = {}
    for rec in attempts:
        recs_by_cell.setdefault(rec.get("cell_id", ""), []).append(rec)
    cells: dict[tuple, dict] = {}
    root_pairs: dict[tuple, list] = {}

    for cell in schedule:
        cell_id = cell["cell_id"]
        recs = recs_by_cell.get(cell_id, [])
        key = _cell_key(cell)
        bucket = cells.setdefault(key, _new_cell_bucket(cell))
        bucket["roots_scheduled"] += 1
        if recs:
            bucket["roots_attempted"] += 1
        bucket["attempts"] += len(recs)
        # elapsed includes EVERY receipt: failed attempts, retries, loads,
        # swaps and blocked prerequisites (plan §5: total elapsed time)
        total_elapsed = sum(float(r.get("timestamps", {}).get("elapsed_s") or 0)
                            for r in recs)
        bucket["elapsed_seconds"] += total_elapsed

        finished = [r for r in recs
                    if r.get("finished")
                    and r.get("receipt_kind") == "attempt-final"]
        verified_flag = False
        if finished:
            finished.sort(key=lambda r: r.get("counters", {}).get("retry_index", 0))
            first = finished[0]
            bucket["roots_measured"] += 1
            passed_final = any(bool((r.get("grading") or {}).get("passed"))
                               for r in finished)
            passed_first = bool((first.get("grading") or {}).get("passed"))
            # a retry that passes with pending human review must STAY pending
            pending = any(bool((r.get("grading") or {}).get("passed"))
                          and (r.get("grading") or {}).get("pending_human_review")
                          for r in finished)
            # WP9309-D16: pending becomes verified ONLY with an independently
            # validated human-review resolution for this cell — never by
            # automation alone.
            verified = passed_final and (
                not pending
                or (human_review_map or {}).get(cell_id) == "pass")
            if passed_first:
                bucket["first_pass"] += 1
            if passed_final:
                bucket["final_passed"] += 1
            if verified:
                bucket["roots_verified"] += 1
                verified_flag = True
            elif passed_final and pending:
                bucket["pending_human_review"] += 1
            else:
                bucket["roots_failed"] += 1
            bucket["root_verified"][cell_id] = verified_flag

            starts = [r.get("timestamps", {}).get("start_epoch")
                      for r in finished if r.get("timestamps", {}).get("start_epoch")]
            finishes = [r.get("timestamps", {}).get("finish_epoch")
                        for r in finished if r.get("timestamps", {}).get("finish_epoch")]
            if starts and finishes:
                bucket["root_elapsed_seconds"].append(max(finishes) - min(starts))
            first_response = first.get("first_response_epoch")
            if first_response and starts:
                bucket["first_response_seconds"].append(first_response - min(starts))
            fu = first.get("first_useful_action") or {}
            # WP-9630: precision-aware first-useful aggregation — an exact
            # product timestamp is preferred when present; bounded product
            # windows and runner-approximate bounds use the upper bound as
            # before. The counts keep the precision mix honest per cell.
            precision = str(fu.get("precision") or "")
            source = str(fu.get("source") or "")
            counts = bucket["first_useful_precision_counts"]
            if fu.get("observed") and source == "product-action-log" \
                    and precision == "exact":
                counts["exact"] += 1
            elif fu.get("observed") and source == "product-action-log" \
                    and precision == "bounded":
                counts["bounded"] += 1
            elif fu.get("observed"):
                counts["approximate"] += 1
            else:
                counts["unobserved"] += 1
            if starts:
                # AL-F05: only a genuine product-action-log exact claim may
                # use timestamp_epoch; anything else falls back to the upper
                # bound (never trust precision="exact" from a non-product
                # source).
                epoch = fu.get("timestamp_epoch") \
                    if (fu.get("observed") and precision == "exact"
                        and source == "product-action-log") \
                    else fu.get("epoch_upper")
                if epoch:
                    bucket["first_useful_seconds"].append(epoch - min(starts))

            # aggregate counters/tokens/memory across ALL finished attempts
            for r in finished:
                counters = r.get("counters") or {}
                bucket["human_approvals"] += int(counters.get("human_approvals") or 0)
                if counters.get("model_repairs") is not None:
                    bucket["model_repairs"] += int(counters["model_repairs"])
                if counters.get("redundant_calls") is not None:
                    bucket["redundant_calls"] = (bucket["redundant_calls"] or 0) + \
                        int(counters["redundant_calls"])
                if counters.get("human_corrections") is not None:
                    bucket["human_corrections"] = (bucket["human_corrections"] or 0) + \
                        int(counters["human_corrections"])
                tokens = r.get("tokens") or {}
                for src, dst in (("prompt", "prompt_tokens"),
                                 ("output", "output_tokens"),
                                 ("cached", "cached_tokens")):
                    if tokens.get(src) is not None:
                        bucket[dst] = (bucket[dst] or 0) + int(tokens[src])
                memory = r.get("memory") or {}
                if memory.get("peak_vram_gb") is not None:
                    bucket["peak_vram_gb"] = max(bucket["peak_vram_gb"] or 0,
                                                 memory["peak_vram_gb"])
                if memory.get("peak_rss_mb") is not None:
                    bucket["peak_rss_mb"] = max(bucket["peak_rss_mb"] or 0,
                                                memory["peak_rss_mb"])
        else:
            bucket["roots_blocked"] += 1
            bucket["root_verified"][cell_id] = False

        root_pairs.setdefault(key, []).append(
            (1.0 if verified_flag else 0.0, total_elapsed))

    out_cells = []
    for key in sorted(cells, key=lambda k: tuple(str(x) for x in k)):
        b = cells[key]
        scheduled = b["roots_scheduled"]
        measured = b["roots_measured"]
        verified = b["roots_verified"]
        hours = b["elapsed_seconds"] / 3600.0
        solves_per_hour = (verified / hours) if verified and hours > 0 else (
            0.0 if measured and hours > 0 else None)
        first_pass_rate = (b["first_pass"] / measured) if measured else None
        final_rate = (b["final_passed"] / measured) if measured else None
        prompt_per_solve = ((b["prompt_tokens"] / verified)
                            if verified and b["prompt_tokens"] is not None
                            else None)
        cache_reuse = ((b["cached_tokens"] / b["prompt_tokens"])
                       if b["prompt_tokens"] and b["cached_tokens"] is not None
                       else None)
        # TRUE solves/hour CI in the same units as verified_solves_per_hour
        ci_lo, ci_hi = bootstrap_solves_per_hour(root_pairs.get(key, []))
        entry = {k: v for k, v in b.items()
                 if k not in ("scheduled_cell_ids", "root_verified")}
        entry.update({
            "zero_solves": bool(measured and verified == 0),
            "first_pass_rate": first_pass_rate,
            "final_rate": final_rate,
            "verified_solves_per_hour": solves_per_hour,
            "solves_per_hour_ci95": [ci_lo, ci_hi],
            "solves_per_hour_ci_method": (
                "task-cluster bootstrap over per-root (verified, total elapsed "
                "seconds including failed/blocked/retry time); units consistent "
                "with verified_solves_per_hour"),
            "prompt_tokens_per_solve": prompt_per_solve,
            "cache_reuse_rate": cache_reuse,
            "p50_root_seconds": percentile(b["root_elapsed_seconds"], 50),
            "p95_root_seconds": percentile(b["root_elapsed_seconds"], 95),
            "p50_first_response_seconds": percentile(b["first_response_seconds"], 50),
            "p50_first_useful_seconds": percentile(b["first_useful_seconds"], 50),
            "coverage": {"scheduled": scheduled, "attempted": b["roots_attempted"],
                         "measured": measured, "blocked": b["roots_blocked"]},
        })
        out_cells.append(entry)

    scorecard = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "gate": GATE,
        "generated_utc": utc_now_iso(),
        "measurement_phase": manifest.get("measurement_phase"),
        "phase_note": manifest.get("phase_note"),
        "seed": SEED,
        "cells": out_cells,
        "hosted_hybrid_lanes": "unexecuted",
        "comparators": manifest.get("comparators"),
        "extensions": manifest.get("extensions"),
        "dedup_policy": "attempts are deduplicated per repetition; a repeated "
                        "success never counts as an additional unique root",
        "unknown_policy": "unknown counters remain null with coverage; zero "
                          "solves are explicit; undefined per-solve ratios are "
                          "null",
        "elapsed_policy": "elapsed_seconds includes failed attempts, retries, "
                          "loads, swaps, grading and blocked-prerequisite time",
    }
    if historical_v095:
        scorecard["v095_intersection"] = v095_intersection_delta(
            out_cells, historical_v095)
    return scorecard


def v095_intersection_delta(current_cells: list[dict],
                            historical: dict) -> dict:
    """Comparable-intersection deltas vs the historical v0.9.5 calibration.

    Uses only the historical 24-task intersection tiers/contexts and discloses
    the changed server, wheel and protocol. Missing intersections stay null.
    """
    historical_runs = historical.get("runs") or []
    deltas = []
    for run in historical_runs:
        tier = run.get("tier")
        ctx = run.get("context_budget")
        card = run.get("scorecard") or {}
        match = next((c for c in current_cells
                      if c.get("tier") == tier and c.get("context") == ctx
                      and c.get("arm") == "candidate"
                      and c.get("corpus") == "development"), None)
        if not match:
            deltas.append({"tier": tier, "context": ctx,
                           "status": "no-current-observation",
                           "note": "historical value retained, delta null"})
            continue
        deltas.append({
            "tier": tier, "context": ctx, "status": "comparable",
            "disclosure": "server, wheel and protocol changed since v0.9.5; "
                          "only this intersection is comparable",
            "historical": {
                "verified_solves": card.get("verified_solves"),
                "first_pass_rate": card.get("first_pass_rate"),
                "verified_solves_per_hour": card.get("verified_solves_per_hour"),
            },
            "current": {
                "roots_verified": match.get("roots_verified"),
                "first_pass_rate": match.get("first_pass_rate"),
                "verified_solves_per_hour": match.get("verified_solves_per_hour"),
            },
            "delta": None,
            "note": "delta computed only after a full current observation of "
                    "the same intersection under this protocol",
        })
    return {"historical_report": historical.get("report"),
            "intersections": deltas}


def _fmt_pct(value) -> str:
    return "" if value is None else f"{value:.0%}"


def _fmt_num(value, digits: int = 1) -> str:
    return "" if value is None else f"{value:.{digits}f}"


def render_scorecard_md(scorecard: dict) -> str:
    lines = [
        "# WP-9309 G6c local benchmark scorecard",
        "",
        f"- Generated: {scorecard['generated_utc']}",
        f"- Measurement phase: **{scorecard['measurement_phase']}** "
        f"({scorecard['phase_note']})",
        f"- Seed: {scorecard['seed']}",
        f"- Hosted/hybrid lanes: {scorecard['hosted_hybrid_lanes']}",
        "",
        "No measurement in this file is fabricated. Unknown counters are null; "
        "zero solves are explicit; blocked or missing roots are never passes.",
        "",
    ]
    if not scorecard["cells"]:
        lines.append("_No measured cells yet (implementation phase: no live "
                     "benchmark execute has run)._")
    else:
        lines.append("| Corpus | Arm | Tier | Ctx | Cold/Warm | Rep | "
                     "Measured | Verified | First-pass | Solves/hr | p50 s | "
                     "Pending human |")
        lines.append("|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|")
        for c in scorecard["cells"]:
            lines.append(
                f"| {c['corpus']} | {c['arm']} | {c['tier']} | {c['context']} | "
                f"{c['cold_warm']} | {c['repetition']} | "
                f"{c['coverage']['measured']}/{c['coverage']['scheduled']} | "
                f"{c['roots_verified']} | "
                f"{_fmt_pct(c['first_pass_rate'])} | "
                f"{_fmt_num(c['verified_solves_per_hour'], 1)} | "
                f"{_fmt_num(c['p50_root_seconds'], 1)} | "
                f"{c['pending_human_review']} |")
        # WP-9630: honest first-useful precision mix across the scored roots
        # (product exact/bounded vs runner-approximate vs unobserved).
        totals = {"exact": 0, "bounded": 0, "approximate": 0, "unobserved": 0}
        for c in scorecard["cells"]:
            counts = c.get("first_useful_precision_counts") or {}
            for key in totals:
                totals[key] += int(counts.get(key) or 0)
        if any(totals.values()):
            lines += ["",
                      "- First-useful precision mix (first receipt per root): "
                      f"{totals['exact']} exact / {totals['bounded']} bounded "
                      "(product action telemetry, WP-9630) / "
                      f"{totals['approximate']} approximate (runner fallback) "
                      f"/ {totals['unobserved']} unobserved."]
    intersection = scorecard.get("v095_intersection")
    if intersection:
        lines += ["", "## v0.9.5 comparable intersection", ""]
        for d in intersection["intersections"]:
            lines.append(f"- {d['tier']} @ {d['context']}: {d['status']}")
    return "\n".join(lines) + "\n"


def write_sha256_inventory(out: Path) -> dict:
    inventory: dict[str, str] = {}
    for path in sorted(out.rglob("*")):
        if path.is_file() and path.name != "sha256sums.json":
            rel = str(path.relative_to(out))
            inventory[rel] = sha256_file(path)
    atomic_write_json(out / "sha256sums.json",
                      {"generated_utc": utc_now_iso(), "files": inventory})
    return inventory


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def cmd_preflight(args) -> int:
    config = load_config(args.config)
    out = Path(args.out)
    _require_outside_repo(out, roots=_source_roots(config))
    out.mkdir(parents=True, exist_ok=True)
    report = run_preflight_checks(config, workdir=out / "preflight-work")
    atomic_write_json(out / "preflight.json", report)
    atomic_write_json(out / "inventory.json", {
        "generated_utc": report["generated_utc"],
        "server": report["server"], "wheels": report["wheels"],
        "candidate": report["candidate"],
        "hardware": collect_hardware(),
        "inference_performed": False,
    })
    atomic_write_json(out / "comparator-probes.json", report["comparator_probes"])
    # WP9309-D16: the TOOLING verdict is printed separately from the FINAL
    # qualification gate — a passing tooling preflight never certifies G6c.
    final_gate = report.get("final_qualification") or {}
    print(f"preflight: tooling_verdict={report['verdict']} "
          f"pass={report['summary']['pass']} blocked={report['summary']['blocked']} "
          f"inference_performed=False")
    print(f"preflight: final_qualification="
          f"{final_gate.get('status', 'BLOCKED')} "
          f"({len(final_gate.get('missing', []))} required inputs missing, "
          f"{len(final_gate.get('residuals', []))} non-blocking residuals) — "
          f"tooling preflight is not qualification")
    for check in report["checks"]:
        if check["status"] != "PASS":
            print(f"  {check['status']}: {check['name']} — "
                  f"{check['detail'][:160]}")
    return 0 if report["verdict"] in ("PASS", "PASS_WITH_BLOCKED") else 1


def execute_identity_gate(manifest: dict, config: dict,
                          config_path: str | None = None,
                          candidate: dict | None = None) -> list[str]:
    """WP9309-D02/D10: fail-closed execute-time identity and manifest binding.

    The final phase re-checks the LIVE candidate identity against the frozen
    manifest (wheel hash/version/import isolation), the frozen config hash,
    the frozen environment specs (no drift) and the frozen weight/server
    metadata. Any mismatch refuses to execute.
    """
    errors: list[str] = []
    # WP9309-D10: frozen environment specs must match the live config in EVERY
    # phase — drift could change arm behavior between freeze and execute.
    frozen_specs = manifest.get("environment_specs") or {}
    live_envs = (config or {}).get("environments") or {}
    for arm, spec in sorted(frozen_specs.items()):
        frozen = (spec or {}).get("spec")
        if frozen is not None and live_envs.get(arm) != frozen:
            errors.append(f"environment spec drift for arm {arm}")
    if manifest.get("measurement_phase") != FINAL_PHASE:
        return errors
    live = candidate if candidate is not None else collect_candidate_identity(
        config)
    recorded = manifest.get("candidate") or {}
    if live.get("wheel_sha256") != recorded.get("wheel_sha256"):
        errors.append("execute candidate wheel_sha256 differs from the "
                      "frozen manifest")
    if live.get("version") != recorded.get("version"):
        errors.append("execute candidate version differs from the frozen "
                      "manifest")
    for problem in candidate_import_isolation_problems(
            live, source_roots=recorded.get("source_roots")):
        errors.append(f"candidate import: {problem}")
    if live.get("missing_flags"):
        errors.append(f"live candidate identity blocked: "
                      f"{live['missing_flags']}")
    if config_path:
        try:
            cfg_sha = sha256_file(config_path)
        except OSError as exc:
            errors.append(f"config unreadable: {exc}")
            cfg_sha = None
        if cfg_sha and manifest.get("config_sha256") and \
                cfg_sha != manifest["config_sha256"]:
            errors.append("execute config differs from the frozen config hash")
    else:
        errors.append("final phase requires --config to match the frozen "
                      "config hash")
    if not manifest.get("config_sha256"):
        errors.append("final-phase manifest lacks the frozen config hash")
    # WP9309-R2-F07: only the scheduled primary tiers must be hashed.
    for tier in sorted(_final_required_weight_tiers(manifest)):
        entry = (manifest.get("models") or {}).get(tier)
        if not isinstance(entry, dict) or \
                entry.get("weight_hash_status") != "hashed":
            errors.append(f"weights tier {tier} not hashed in the manifest")
    server = manifest.get("server") or {}
    for key in ("backend", "args", "template", "sampling", "reasoning",
                "tools", "effective_context"):
        if server.get(key) in (None, "", [], {}):
            errors.append(f"manifest server.{key} not frozen")
    return errors


def cmd_execute(args) -> int:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schedule_doc = json.loads(
        (manifest_path.parent / "schedule.json").read_text(encoding="utf-8"))
    schedule = schedule_doc.get("cells", [])
    config = load_config(args.config) if args.config else {}
    out = Path(args.out) if args.out else manifest_path.parent
    _require_outside_repo(out, roots=_source_roots(config))
    errors = validate_frozen_manifest(manifest, schedule)
    if errors:
        print("manifest invalid: " + "; ".join(errors), file=sys.stderr)
        return 2
    if args.lane not in ("development", "lh7"):
        print("lane must be development or lh7", file=sys.stderr)
        return 2
    # WP9309-D02/D10: the final phase fails closed on identity/config/env/
    # weight/server drift BEFORE any inference.
    identity_errors = execute_identity_gate(manifest, config,
                                            config_path=args.config or None)
    if identity_errors:
        for err in identity_errors:
            print(f"execute error: final-phase gate: {err}", file=sys.stderr)
        return 2
    # Isolate HOME/XDG onto a disposable instance BEFORE any pedacito import:
    # pedacito.config freezes the user-config path from XDG_CONFIG_HOME at
    # import time, so personal configuration must never be reachable here.
    live_instance = out / "instance-live"
    isolate_environment(live_instance)
    lh7_path = (config.get("paths") or {}).get("lh7_corpus") or \
        ((manifest.get("corpora") or {}).get("lh7") or {}).get("source_path")
    lh7_corpus, lh7_errors = import_lh7_corpus(lh7_path) if lh7_path \
        else ({}, ["no LH7 corpus configured"])
    if lh7_errors:
        print("LH7 corpus verification failed: " + "; ".join(lh7_errors[:4]),
              file=sys.stderr)
        return 2
    endpoint = (manifest.get("server") or {}).get("endpoint", "")
    server_cfg = (config.get("server") or {})
    server = LemonadeServer(endpoint, server_cfg)
    deps = build_live_deps(manifest, config, server, instance=live_instance)
    summary = execute_lane(manifest=manifest, schedule=schedule, lane=args.lane,
                           window_seconds=args.window_seconds,
                           resume=bool(args.resume), out=out,
                           lh7_corpus=lh7_corpus, config=config, deps=deps)
    atomic_write_json(out / f"execute-{args.lane}-summary.json", summary)
    print(f"execute[{args.lane}]: {json.dumps(summary, sort_keys=True)}")
    return 0 if summary.get("stop_reason") is None else 3


def isolate_environment(instance: Path) -> dict:
    """Point HOME/XDG at a disposable instance and strip provider credentials,
    proxy variables and personal comparator configuration so no personal
    configuration is reused and no egress path survives (plan §3.8,
    WP9309-D13). Must run before the first ``pedacito.config`` import: the
    user config path resolves from XDG_CONFIG_HOME (or ~/.config) at import
    time. Returns the instance dirs plus the removed env names."""
    dirs: dict[str, Path] = {}
    for name in ("home", "config", "state", "data", "cache"):
        directory = Path(instance) / name
        directory.mkdir(parents=True, exist_ok=True)
        dirs[name] = directory
    os.environ["HOME"] = str(dirs["home"])
    os.environ["XDG_CONFIG_HOME"] = str(dirs["config"])
    os.environ["XDG_STATE_HOME"] = str(dirs["state"])
    os.environ["XDG_DATA_HOME"] = str(dirs["data"])
    os.environ["XDG_CACHE_HOME"] = str(dirs["cache"])
    removed: list[str] = []
    for name in list(PROXY_ENV_VARS) + list(CREDENTIAL_ENV_VARS):
        if name in os.environ:
            del os.environ[name]
            removed.append(name)
    # WP9309-D13: personal OpenCode/Chamber configuration must not survive
    # live isolation (OPENCODE_CONFIG, OPENCODE_PASSWORD, OPENCHAMBER_* …).
    for name in list(os.environ):
        if any(name.startswith(prefix) for prefix in COMPARATOR_ENV_PREFIXES):
            del os.environ[name]
            removed.append(name)
    return dirs


def _watchdog_supports_extended(watchdog) -> bool:
    """True when the injected watchdog accepts the extended attempt-IPC
    protocol (child state capture/merge + parent-side poll hook).

    The production fork watchdog does; simple ``(fn, timeout_s)`` test fakes do
    not, so they keep working unchanged (WP9309-R2-F01/R2-F02).
    """
    if watchdog is None:
        return False
    import inspect
    try:
        params = inspect.signature(watchdog).parameters
    except (TypeError, ValueError):
        return False
    if any(p.kind == inspect.Parameter.VAR_KEYWORD
           for p in params.values()):
        return True
    return "state_capture" in params or "poll_hook" in params


def _read_state_file(state_file):
    """Read the incremental attempt-state flush file (WP9309-R2-F01)."""
    if state_file is None:
        return None
    try:
        import pickle
        raw = Path(state_file).read_bytes()
        if not raw:
            return None
        return pickle.loads(raw)
    except Exception:
        return None


def _default_run_with_timeout(fn, timeout_s, *, state_capture=None,
                              state_merge=None, state_file=None,
                              poll_hook=None):
    """WP9309-D07/R2-F01/R2-F02: killable child-process wall-clock watchdog
    with attempt-IPC state recovery.

    The harness runs in a forked CHILD PROCESS (own process group via setsid).
    The parent waits with a deadline; on timeout the whole group gets SIGTERM
    then SIGKILL and the child is REAPED before returning.

    WP9309-R2-F01: the child mutates ``client.stats``, ``tracker.call_times``
    and ``meta['build_log']`` in CHILD memory; previously only ``harness_result``
    travelled back, so live receipts lost all tokens/calls/first-useful bounds.
    Now the child also captures that mutable state (``state_capture``) and the
    parent merges it back (``state_merge``) BEFORE composing telemetry/receipts.
    Committed state additionally survives a kill via an incremental ``state_file``
    the tracker flushes after each call, so a killed attempt neither
    double-counts nor loses committed telemetry.

    WP9309-R2-F02: sampling is parent-side — ``poll_hook`` (the VRAM sampler's
    poll) runs inside the PARENT wait loop, so NO background thread exists
    before ``os.fork()`` (no multi-threaded fork / DeprecationWarning).

    Stop-rule exceptions are reconstructed as their real classes so the lane
    stop rules still fire. An attempt that cannot be killed raises
    ``UnkillableAttemptError`` and stops the lane instead of retrying.
    """
    if not timeout_s or timeout_s <= 0:
        return fn()
    import pickle
    fd, result_path = tempfile.mkstemp(prefix="wp9309-attempt-", suffix=".bin")
    os.close(fd)
    # WP9309-R2-F02: the child is fork-safe by design (setsid -> harness ->
    # write result -> os._exit; it never re-enters the parent's lock state),
    # and the production live runner is single-threaded per attempt (the VRAM
    # sampler thread is gone — sampling is parent-side in the wait loop).
    # Under pytest-xdist the WORKER runtime exposes extra C-level thread
    # states, which trips Python's generic fork advisory even though the code
    # under test spawns no threads at all (verified: threading.active_count()
    # == 1 and the warning disappears with -p no:xdist). Suppress ONLY that
    # specific advisory here so the suite is clean; it is a harness artifact,
    # not a code defect.
    import warnings
    pid = None
    fork_failed = False
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore",
                                message=r".*multi-threaded.*fork.*",
                                category=DeprecationWarning)
        try:
            pid = os.fork()
        except OSError:
            fork_failed = True
    if fork_failed or pid is None:
        # fork unavailable: direct call (never threads — they cannot be
        # killed); the caller's elapsed time records the degradation.
        Path(result_path).unlink(missing_ok=True)
        return fn()
    if pid == 0:
        # --- child ------------------------------------------------------------
        code = 0

        def _capture_state():
            if state_capture is None:
                return None
            try:
                return state_capture()
            except Exception:
                return None

        try:
            try:
                os.setsid()
            except OSError:
                pass
            try:
                result = fn()
            except BaseException as exc:  # noqa: BLE001 — carried to parent
                try:
                    payload = {"status": "exc",
                               "type": type(exc).__name__,
                               "message": str(exc)[:500],
                               "stop_rule": type(exc).__name__
                               in _STOP_RULE_EXCEPTIONS,
                               "state": _capture_state()}
                except Exception:
                    payload = {"status": "exc", "type": "BaseException",
                               "message": "unprintable child exception",
                               "stop_rule": False, "state": None}
                with open(result_path, "wb") as handle:
                    handle.write(pickle.dumps(payload))
                os._exit(70)
            try:
                with open(result_path, "wb") as handle:
                    handle.write(pickle.dumps(
                        {"status": "ok", "encoding": "pickle",
                         "result": result, "state": _capture_state()}))
            except Exception:
                # unpicklable result: keep an honest JSON-safe subset
                def _json_safe(value):
                    if isinstance(value, dict):
                        return {k: _json_safe(v) for k, v in value.items()
                                if isinstance(k, str)}
                    if isinstance(value, (list, tuple)):
                        return [_json_safe(v) for v in value]
                    if isinstance(value, (str, int, float, bool)) or value is None:
                        return value
                    return None
                try:
                    with open(result_path, "wb") as handle:
                        handle.write(pickle.dumps(
                            {"status": "ok", "encoding": "json",
                             "result": _json_safe(result),
                             "state": _capture_state()}))
                except Exception:
                    code = 71
        except BaseException:
            code = 72
        os._exit(code)
    # --- parent ---------------------------------------------------------------
    deadline = time.monotonic() + timeout_s
    payload = None
    status = 0
    while True:
        # WP9309-R2-F02: parent-side sampling in the wait loop (no thread).
        if poll_hook is not None:
            try:
                poll_hook()
            except Exception:
                pass
        try:
            done, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            done, status = pid, 0
        if done == pid:
            break
        if time.monotonic() >= deadline:
            killed = _kill_child_group(pid)
            if not killed:
                Path(result_path).unlink(missing_ok=True)
                raise UnkillableAttemptError(
                    f"attempt child {pid} could not be killed; lane must stop")
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
            # WP9309-R2-F01: recover committed state from the incremental
            # flush file (the child died before it could write the IPC payload).
            recovered = _read_state_file(state_file)
            if recovered is not None and state_merge is not None:
                try:
                    state_merge(recovered)
                except Exception:
                    pass
            Path(result_path).unlink(missing_ok=True)
            if state_file is not None:
                Path(state_file).unlink(missing_ok=True)
            raise WallClockTimeout(
                f"harness exceeded {timeout_s}s wall clock (child killed)")
        time.sleep(0.02)
    try:
        if Path(result_path).is_file():
            raw = Path(result_path).read_bytes()
            if raw:
                payload = pickle.loads(raw)
    except Exception:
        payload = None
    finally:
        Path(result_path).unlink(missing_ok=True)
        if state_file is not None:
            Path(state_file).unlink(missing_ok=True)
    if payload is None:
        raise AttemptChildCrash("ChildProcessError",
                                f"attempt child exited without a result "
                                f"(status={status})")
    # WP9309-R2-F01: merge the child-captured mutable state back into the
    # parent before raising/returning so receipts see real tokens/calls/bounds.
    child_state = payload.get("state")
    if child_state is not None and state_merge is not None:
        try:
            state_merge(child_state)
        except Exception:
            pass
    if payload.get("status") == "exc":
        exc_type = payload.get("type") or "Exception"
        message = payload.get("message") or ""
        if payload.get("stop_rule") and exc_type in _STOP_RULE_EXCEPTIONS:
            raise _STOP_RULE_EXCEPTIONS[exc_type](message)
        raise AttemptChildCrash(exc_type, message)
    if payload.get("status") == "ok":
        result = payload.get("result")
        if payload.get("encoding") == "json" and not isinstance(result, dict):
            raise AttemptChildCrash("TypeError",
                                    "child result lost in JSON-safe transport")
        return result
    raise AttemptChildCrash("ChildProcessError",
                            f"unexpected child payload: {payload.get('status')}")


def _kill_child_group(pid: int, *, grace_s: float = 2.0) -> bool:
    """SIGTERM then SIGKILL the attempt child's process group; True when the
    child is reaped (WP9309-D07)."""
    try:
        pgid = os.getpgid(pid)
    except OSError:
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except OSError:
            pass
        deadline = time.monotonic() + (grace_s if sig == signal.SIGTERM else 5.0)
        while time.monotonic() < deadline:
            try:
                done, _ = os.waitpid(pid, os.WNOHANG)
                if done == pid:
                    return True
            except ChildProcessError:
                return True
            time.sleep(0.05)
    return False


# WP9309-D04: protected LH7 fields that must NEVER enter a comparator/
# baseline workspace payload, even defensively (the caller already passes the
# sanitized harness view for LH7 cells).
PROTECTED_PAYLOAD_KEYS = ("external_checks", "human_intent_rubric",
                          "holdout_script", "expected_answer_assertions",
                          "forbid_edit_paths", "preserve_paths",
                          "repo_fixture")


def _sanitize_isolated_payload(payload):
    """Defensive second layer: strip protected task fields from any payload
    written into an isolated-arm workspace (WP9309-D04)."""
    if isinstance(payload, dict):
        return {k: v for k, v in payload.items()
                if k not in PROTECTED_PAYLOAD_KEYS}
    return payload


def _strict_isolated_env(overrides: dict, attempt_dirs: dict | None) -> dict:
    """Strict allowlist attempt environment (WP9309-D04/D13).

    Only a safe subset of the parent environment survives; personal
    OPENCODE_*/OPENCHAMBER_* variables, proxies and credentials can never
    enter; HOME/XDG are forced onto per-attempt disposable directories.
    """
    allowlist = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ",
                 "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "COMSPEC",
                 "PYTHONIOENCODING", "NO_COLOR")
    env = {k: v for k, v in os.environ.items() if k in allowlist and v}
    env.update(overrides)
    if attempt_dirs:
        env.update({
            "HOME": str(attempt_dirs["home"]),
            "XDG_CONFIG_HOME": str(attempt_dirs["config"]),
            "XDG_STATE_HOME": str(attempt_dirs["state"]),
            "XDG_DATA_HOME": str(attempt_dirs["data"]),
            "XDG_CACHE_HOME": str(attempt_dirs["cache"]),
        })
    return env


def _production_run_isolated_arm(arm_spec, adapter, payload, kind, client, cfg,
                                 workdir, meta):
    """Dispatch a non-candidate arm to its verified isolated environment
    command — never the candidate harness.

    WP9309-D04/D07/D12: the payload is sanitized (protected external_checks/
    holdout/rubric fields never enter the workspace); the environment is a
    strict allowlist with per-attempt HOME/XDG; the command runs in its own
    process group with a killable timeout capped by the remaining window;
    a timeout kills and reaps the group before raising WallClockTimeout (no
    late workspace/server effects). An ``adapter: opencode`` spec dispatches
    through the bench-local OpenCode adapter contract.
    """
    env_spec = arm_spec.get("env") or {}
    command = env_spec.get("command")
    if not command:
        return {"passed": False, "failure": "isolated-arm-no-command"}
    workdir = Path(workdir)
    meta = meta or {}
    attempt_dirs = meta.get("attempt_dirs") or {}
    payload_path = workdir / ".wp9309_payload.json"
    safe_payload = _sanitize_isolated_payload(payload)
    try:
        payload_path.write_text(json.dumps(safe_payload, sort_keys=True,
                                           ensure_ascii=False),
                                encoding="utf-8")
    except OSError as exc:
        return {"passed": False,
                "failure": f"isolated-arm-payload-write: {exc}"}
    # WP9309-D12: cap the subprocess timeout by the remaining window.
    timeout = meta.get("attempt_timeout_s") or WALL_CLOCK_TIMEOUT_S
    base_overrides = {
        "WP9309_TASK_KEY": str(meta.get("task_key", "")),
        "WP9309_ADAPTER": str(adapter or ""),
        "WP9309_KIND": str(kind or ""),
        "WP9309_PAYLOAD": str(payload_path),
        "WP9309_ENDPOINT": str(meta.get("endpoint", "")),
        "WP9309_MODEL_ID": str(meta.get("model_id", "")),
        "WP9309_CONTEXT": str(meta.get("context", "")),
        "WP9309_WORKSPACE": str(workdir),
        "WP9309_ARM": str((arm_spec.get("artifact") or {}).get("arm", "")),
    }
    cmd = command if isinstance(command, list) else [command]
    # WP9309-D04: the OpenCode arm runs through the bench adapter contract.
    adapter_name = str(env_spec.get("adapter") or "")
    if adapter_name == "opencode":
        module = _load_opencode_adapter()
        if module is None:
            return {"passed": False, "failure": "opencode-adapter-missing"}
        profile = dict(env_spec.get("profile") or {})
        # WP9309-R2-F03: write the isolated config UNDER the per-attempt
        # disposable config dir (never a shared profile config dir).
        config_base = attempt_dirs.get("config") or (workdir / "opencode-config")
        config_path = module.write_isolated_config(
            Path(config_base),
            base_url=str(profile.get("base_url") or
                         f"{meta.get('endpoint', '')}/v1"),
            model=str(meta.get("model_id") or profile.get("model") or ""),
            timeout_s=float(timeout),
            max_retries=int(profile.get("max_retries") or 0))
        # WP9309-R2-F03: build the attempt env THROUGH the adapter contract so
        # OPENCODE_CONFIG points at the isolated per-attempt config (the old
        # _strict_isolated_env path never set it, so the child saw no config).
        attempt_env = module.build_attempt_env(
            profile,
            workspace=Path(workdir), attempt_dirs=attempt_dirs,
            endpoint=str(meta.get("endpoint", "")),
            model_id=str(meta.get("model_id", "")),
            context=int(meta.get("context", 0) or 0),
            task_key=str(meta.get("task_key", "")),
            payload_path=payload_path,
            isolated_config_path=config_path)
        # preserve the arm dispatch context (kind/arm) from the arm spec while
        # keeping the adapter's OPENCODE_CONFIG / isolated HOME/XDG env.
        for key in ("WP9309_KIND", "WP9309_ARM"):
            if key in base_overrides:
                attempt_env[key] = base_overrides[key]
        row = module.run_attempt(
            command=cmd, env=attempt_env, workdir=workdir,
            timeout_s=float(timeout),
            max_retries=int(profile.get("max_retries") or 0),
            payload_path=payload_path)
        try:
            row["_config_sha256"] = sha256_file(config_path)
        except OSError:
            row["_config_sha256"] = None
        failure = row.get("failure")
        if failure:
            failure = str(failure)
            if failure == "opencode-unkillable-attempt":
                # WP9309-R2-F03/D07: an unkillable comparator child stops the
                # lane rather than retrying over a live process.
                raise UnkillableAttemptError(
                    "opencode attempt child could not be killed; lane must stop")
            if failure.startswith("timeout"):
                raise WallClockTimeout(f"isolated arm {failure}")
            return {"passed": False, "failure": failure[:200],
                    "adapter_accounting": {"attempts_used":
                                           row.get("attempts_used")}}
        return row
    run_env = _strict_isolated_env(dict(base_overrides), attempt_dirs)
    home_map = {"home": "HOME", "config": "XDG_CONFIG_HOME",
                "state": "XDG_STATE_HOME", "data": "XDG_DATA_HOME",
                "cache": "XDG_CACHE_HOME"}
    for key, var in home_map.items():
        if env_spec.get(key):
            run_env[var] = str(env_spec[key])
    # WP9309-D07: own process group; SIGTERM/SIGKILL the group on timeout and
    # reap before returning (no late workspace/server effects).
    try:
        proc = subprocess.Popen(cmd, cwd=str(workdir), env=run_env,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                start_new_session=True,
                                stdin=subprocess.DEVNULL)
    except OSError as exc:
        return {"passed": False, "failure": f"isolated-arm-exec: {exc}"}
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        killed = _kill_child_group(proc.pid)
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        if not killed:
            raise UnkillableAttemptError(
                f"isolated arm process {proc.pid} could not be killed")
        raise WallClockTimeout(
            f"isolated arm exceeded {timeout}s wall clock (killed)")
    row = None
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                row = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if proc.returncode != 0 or row is None:
        return {"passed": False,
                "failure": (f"isolated-arm-error rc={proc.returncode}: "
                            f"{(stderr or stdout or '')[:160]}")}
    return row


def build_live_deps(manifest: dict, config: dict,
                    server: LemonadeServer,
                    instance: Path | None = None) -> ExecuteDeps:
    """Live dependencies (loopback only). Used by execute; tests inject fakes.

    When ``instance`` is given (the production path), HOME/XDG are isolated
    onto it before any pedacito config is read, so the written local profile
    is the one discovered and personal configuration is never reused.
    Without an instance (smoke/tests) no environment is mutated and no
    inference is performed.
    """
    endpoint = (manifest.get("server") or {}).get("endpoint", "")
    instance_given = instance is not None
    instance = Path(instance) if instance_given else Path(
        tempfile.mkdtemp(prefix="wp9309-instance-"))
    if instance_given:
        # Isolate BEFORE importing pedacito.config: it freezes USER_CONFIG
        # from XDG_CONFIG_HOME at import time, so the written [profiles.local]
        # is only discovered when isolation precedes the import.
        isolate_environment(instance)
    from pedacito import config as pdc_config
    from pedacito.llm import LLMClient

    def make_cfg(model_id: str, context: int):
        cfgdir = instance / "config" / "pedacito"
        cfgdir.mkdir(parents=True, exist_ok=True)
        (cfgdir / "config.toml").write_text(
            'default_profile = "local"\n'
            "auto_route_allow_hosted = false\n"
            "auto_micro_calibrate = false\n"
            "auto_refresh_model_catalog = false\n"
            "check_for_updates = false\n"
            "log_events = false\n"
            "\n[profiles.local]\n"
            'provider = "openai-compat"\n'
            f'base_url = "{endpoint}/api/v1"\n'
            f'model = "{model_id}"\n'
            f"context_tokens = {context}\n"
            f'tier = "{_tier_band(model_id)}"\n', encoding="utf-8")
        cfg = pdc_config.load(root=str(instance / "project"), profile="local",
                              require_hardware=False, warn_budgets=False,
                              upgrade_user_config=False)
        cfg.log_events = False
        cfg.auto_micro_calibrate = False
        cfg.auto_refresh_model_catalog = False
        cfg.check_for_updates = False
        return cfg

    def make_client(model_id: str, context: int):
        return LLMClient(make_cfg(model_id, context))

    return ExecuteDeps(
        server=server, make_client=make_client, make_cfg=make_cfg,
        run_dev_task=run_dev_fixture_task, run_build_task=run_build_task,
        run_lh7_task=run_lh7_task,
        run_isolated_arm=_production_run_isolated_arm,
        run_with_timeout=_default_run_with_timeout,
        wall_timeout_s=WALL_CLOCK_TIMEOUT_S,
        sampler=make_vram_sampler(),
        # WP9309-D13: the live env field carries only the isolation-stripped
        # view (credentials, proxies and personal comparator config removed).
        env={k: v for k, v in os.environ.items()
             if k not in CREDENTIAL_ENV_VARS and k not in PROXY_ENV_VARS
             and not any(k.startswith(prefix)
                         for prefix in COMPARATOR_ENV_PREFIXES)},
    )


def cmd_verify(args) -> int:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schedule_doc = json.loads(
        (manifest_path.parent / "schedule.json").read_text(encoding="utf-8"))
    out = Path(args.out) if args.out else manifest_path.parent
    verification = verify_run(manifest, schedule_doc.get("cells", []), out)
    print(f"verify: status={verification['status']} ok={verification['ok']} "
          f"coverage={verification['coverage']['measured_cells']}/"
          f"{verification['coverage']['scheduled_cells']}")
    return 0 if verification["ok"] else 1


def validate_human_review_document(doc, *, scheduled_cell_ids=None
                                   ) -> tuple[dict, list[str]]:
    """WP9309-D16: validate an independent human-intent review evidence
    document. Returns (review_map, issues).

    ``review_map`` maps cell_id -> "pass"|"fail" and is only non-empty when
    the whole document validates. A "pass" resolution REQUIREs independent
    evidence (a 64-hex evidence file digest) — review evidence is never
    auto-passed, and an anonymous/self-certifying reviewer is rejected.
    """
    issues: list[str] = []
    review_map: dict = {}
    if not isinstance(doc, dict):
        return review_map, ["review document is not a JSON object"]
    if doc.get("schema_version") != 1:
        issues.append("review document schema_version must be 1")
    if doc.get("review_kind") != "lh7-human-intent":
        issues.append("review_kind must be lh7-human-intent")
    reviewer = doc.get("reviewer")
    if not isinstance(reviewer, dict) or not str(reviewer.get("id") or "").strip():
        issues.append("reviewer id is required")
    elif reviewer.get("independent") is not True:
        issues.append("reviewer must be declared independent (no self-certification)")
    entries = doc.get("entries")
    if not isinstance(entries, list) or not entries:
        issues.append("review entries must be a non-empty list")
        return review_map, issues
    seen: dict[str, str] = {}
    scheduled = set(scheduled_cell_ids or ())
    for entry in entries:
        if not isinstance(entry, dict):
            issues.append("review entry is not an object")
            continue
        cell_id = str(entry.get("cell_id") or "")
        resolution = entry.get("resolution")
        if not cell_id:
            issues.append("review entry missing cell_id")
            continue
        if scheduled and cell_id not in scheduled:
            issues.append(f"review entry cell not in frozen schedule: {cell_id}")
        if resolution not in ("pass", "fail"):
            issues.append(f"review entry {cell_id}: resolution must be pass/fail")
            continue
        evidence = entry.get("evidence")
        if resolution == "pass":
            if not isinstance(evidence, dict) or not _is_sha256(
                    str(evidence.get("file_sha256") or "")):
                issues.append(f"review entry {cell_id}: pass requires "
                              "independent evidence with a 64-hex file digest")
                continue
        if not str(entry.get("reviewed_utc") or "").strip():
            issues.append(f"review entry {cell_id}: reviewed_utc required")
        if cell_id in seen and seen[cell_id] != resolution:
            issues.append(f"conflicting review resolutions for {cell_id}")
            continue
        seen[cell_id] = resolution
    if issues:
        return review_map, issues
    review_map = dict(seen)
    return review_map, issues


def _is_sha256(value: str) -> bool:
    return isinstance(value, str) and len(value) == 64 and \
        all(c in "0123456789abcdef" for c in value.lower())


def cmd_report(args) -> int:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schedule_doc = json.loads(
        (manifest_path.parent / "schedule.json").read_text(encoding="utf-8"))
    schedule = schedule_doc.get("cells", [])
    out = Path(args.out) if args.out else manifest_path.parent
    # WP9309-D11: the report validates the manifest/schedule itself — a
    # tampered manifest can never drive scoring.
    manifest_errors = validate_frozen_manifest(manifest, schedule)
    if manifest_errors:
        for err in manifest_errors:
            print(f"report error: manifest invalid: {err}", file=sys.stderr)
        return 2
    attempts, skipped_lines = read_jsonl(out / "attempts.jsonl")
    # Validate EVERY receipt against the manifest identity, run id, task
    # digests, schedule cell and arm artifact before scoring; quarantine
    # invalid ones so a corrupt/cross-run/mixed-arm receipt is never scored
    # (plan §5/§6, WP9309-D03/D11).
    strict = manifest.get("measurement_phase") == FINAL_PHASE
    valid, quarantined = validate_attempts_for_scoring(
        attempts, manifest, schedule=schedule, strict=strict)
    if quarantined:
        for rec in quarantined:
            atomic_append_jsonl(out / "quarantine.jsonl", rec)
    # WP9309-D16: optional independent human-intent review evidence import.
    human_review_map: dict = {}
    human_review_info = {"imported": False, "applied": 0,
                         "note": "pending-only: no independent resolution "
                                 "imported; verified LH7 metrics stay blocked"}
    review_path = getattr(args, "human_review", "") or ""
    if review_path:
        try:
            doc = json.loads(Path(review_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"report error: human review document unreadable: {exc}",
                  file=sys.stderr)
            return 2
        review_map, review_issues = validate_human_review_document(
            doc, scheduled_cell_ids={c["cell_id"] for c in schedule})
        if review_issues:
            for issue in review_issues:
                print(f"report error: human review invalid: {issue}",
                      file=sys.stderr)
            return 2
        human_review_map = review_map
        human_review_info = {
            "imported": True, "path": str(review_path),
            "applied": sum(1 for v in review_map.values() if v == "pass"),
            "reviewer": (doc.get("reviewer") or {}).get("id"),
        }
    historical = None
    if args.v095 and Path(args.v095).is_file():
        historical = json.loads(Path(args.v095).read_text(encoding="utf-8"))
    scorecard = build_scorecard(valid, schedule, manifest,
                                historical_v095=historical,
                                human_review_map=human_review_map)
    scorecard["excluded_receipts"] = {
        "total_read": len(attempts),
        "scored": len(valid),
        "quarantined_invalid": len(quarantined),
        "malformed_lines_skipped": skipped_lines,
        "quarantine_reasons": sorted({r for rec in quarantined
                                      for r in rec.get("quarantine_reasons", [])}),
    }
    scorecard["human_review"] = human_review_info
    atomic_write_json(out / "scorecard.json", scorecard)
    (out / "scorecard.md").write_text(render_scorecard_md(scorecard),
                                      encoding="utf-8")
    write_sha256_inventory(out)
    print(f"report: {len(scorecard['cells'])} scorecard cells written to {out} "
          f"(phase={scorecard['measurement_phase']}, "
          f"scored={len(valid)}, quarantined={len(quarantined)})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wp9309-run",
                                     description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("preflight", help="read-only preflight + adverse controls")
    p.add_argument("--config", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser("freeze", help="build the frozen execution manifest")
    p.add_argument("--config", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--run-id", default="")
    p.add_argument("--phase", default="development-calibration",
                   choices=("development-calibration", "final-frozen-candidate"))
    p.add_argument("--skip-weight-hashes", action="store_true")
    p.add_argument("--force", action="store_true",
                   help="allow offline dry freeze despite corpus errors")
    p.set_defaults(func=cmd_freeze)

    p = sub.add_parser("execute", help="run a frozen lane under a window cap")
    p.add_argument("--manifest", required=True)
    p.add_argument("--lane", required=True, choices=("development", "lh7"))
    p.add_argument("--window-seconds", type=float, required=True)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--config", default="")
    p.add_argument("--out", default="")
    p.set_defaults(func=cmd_execute)

    p = sub.add_parser("verify", help="verify evidence integrity and coverage")
    p.add_argument("--manifest", required=True)
    p.add_argument("--out", default="")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("report", help="aggregate scorecards")
    p.add_argument("--manifest", required=True)
    p.add_argument("--out", default="")
    p.add_argument("--v095", default="",
                   help="historical lh7_eval_095.json for intersection deltas")
    p.add_argument("--human-review", default="",
                   help="independent human-intent review evidence JSON "
                        "(WP9309-D16); validated, never auto-passed")
    p.set_defaults(func=cmd_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())