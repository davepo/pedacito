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
import os
import platform
import random
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# --------------------------------------------------------------------------- #
# Frozen protocol constants (from the approved WP-9309 G6c plan)
# --------------------------------------------------------------------------- #

SCHEMA_VERSION = 1
WORK_PACKAGE = "WP-9309"
GATE = "G6c"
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
    "arrival alone is never a useful action. Because the current product "
    "harness records steps without per-step timestamps, the observed epoch is "
    "reported as a bound: lower = previous call return, upper = request time "
    "of the call whose messages first carried the action's observation (or "
    "the final call return when no later call exists). Unobservable values "
    "stay null with a missing flag."
)

PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                  "https_proxy", "all_proxy")
CREDENTIAL_ENV_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                       "GEMINI_API_KEY", "GOOGLE_API_KEY", "AZURE_OPENAI_API_KEY",
                       "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                       "GITHUB_TOKEN", "GH_TOKEN", "HF_TOKEN",
                       "TOGETHER_API_KEY", "MISTRAL_API_KEY", "XAI_API_KEY",
                       "OPENROUTER_API_KEY")

RUNNER_VERSION = "wp9309-g6c-1"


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
    """Violations of the network/credential isolation contract."""
    env = os.environ if env is None else env
    problems: list[str] = []
    for name in PROXY_ENV_VARS:
        if env.get(name):
            problems.append(f"proxy variable set: {name}")
    for name in CREDENTIAL_ENV_VARS:
        if env.get(name):
            problems.append(f"provider credential present: {name}")
    return problems


# --------------------------------------------------------------------------- #
# Guarded loopback HTTP (only the exact frozen endpoint may be contacted)
# --------------------------------------------------------------------------- #

class ForbiddenTrafficError(RuntimeError):
    """Any destination other than the exact trusted loopback endpoint."""


class GuardedHTTP:
    """HTTP client that refuses every destination but the frozen endpoint."""

    def __init__(self, endpoint: str):
        from urllib.parse import urlparse
        if not endpoint.startswith("http://"):
            raise ValueError("endpoint must be plain http")
        parsed = urlparse(endpoint)
        if parsed.scheme != "http" or not is_loopback_host(parsed.hostname or ""):
            raise ForbiddenTrafficError(f"endpoint not loopback: {endpoint}")
        self.endpoint = endpoint.rstrip("/")
        self._prefixes = (self.endpoint,)

    def allows(self, url: str) -> bool:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if parsed.scheme != "http":
            return False
        host = parsed.hostname or ""
        if not is_loopback_host(host):
            return False
        full = f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}"
        return any(full.rstrip("/").startswith(prefix) for prefix in self._prefixes)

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
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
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
                                "harness": "pedacito",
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


def collect_candidate_identity() -> dict:
    """Identity of the pedacito build this runner would score with."""
    import pedacito
    identity = {
        "version": getattr(pedacito, "__version__", ""),
        "import_path": str(Path(pedacito.__file__).resolve()),
        "python": sys.version.split()[0],
    }
    in_tree = str(REPO_ROOT) in identity["import_path"]
    identity["resolves_to_repo_tree"] = in_tree
    identity["install_mode"] = (
        "repo-source-editable" if in_tree else "installed")
    identity["missing_flags"] = []
    if in_tree:
        identity["missing_flags"].append(
            "candidate imports from the repository source tree (editable "
            "install); scored runs require a wheel-installed isolated "
            "environment")
    commit = branch = None
    if (REPO_ROOT / ".git").exists():
        for attr, cmd in (("commit", ["git", "rev-parse", "HEAD"]),
                          ("branch", ["git", "branch", "--show-current"])):
            try:
                proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True,
                                      text=True, timeout=10)
                if proc.returncode == 0:
                    if attr == "commit":
                        commit = proc.stdout.strip()
                    else:
                        branch = proc.stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                pass
    identity["source_commit"] = commit
    identity["source_branch"] = branch
    return identity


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

    try:
        from pedacito import comparison
        probes = comparison.probe_comparators()
        add("comparator-probes", True,
            "offline probe complete (no model calls)",
            probes={k: v.get("status") for k, v in (probes or {}).items()},
            note="BLOCKED_INCOMPATIBLE/BLOCKED_UNAVAILABLE reported honestly; "
                 "no hosted fallback")
    except Exception as exc:
        probes = {"error": f"{type(exc).__name__}: {exc}"}
        add("comparator-probes", False, str(exc))

    sandbox = bwrap_smoke()
    add("bwrap-sandbox", sandbox.get("ok"),
        "disposable sandbox enforcement verified" if sandbox.get("ok")
        else "bwrap enforcement incomplete; bwrap-dependent graders BLOCKED",
        **{k: v for k, v in sandbox.items() if k != "ok"})

    candidate = collect_candidate_identity()
    add("candidate-identity", True,
        f"pedacito {candidate['version']} via {candidate['install_mode']} "
        f"@ {candidate['source_commit']}", **candidate)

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

    evidence_root = (config.get("paths") or {}).get("evidence_root")
    outside_repo = bool(evidence_root) and REPO_ROOT not in Path(evidence_root).parents \
        and Path(evidence_root) != REPO_ROOT
    add("evidence-outside-repo", outside_repo,
        f"evidence_root={evidence_root}")

    statuses = [c["status"] for c in checks]
    report = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "gate": GATE,
        "runner_version": RUNNER_VERSION,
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
        "sandbox": sandbox,
        "candidate": candidate,
        "negative_controls": {
            "ok": bool(controls.get("ok")),
            "controls": sorted((controls.get("controls") or {}).keys()),
        },
        "verdict": ("PASS" if "BLOCKED" not in statuses and "FAIL" not in statuses
                    else "PASS_WITH_BLOCKED" if "FAIL" not in statuses else "FAIL"),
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
                          frozen_at: str | None = None) -> tuple[dict, list[dict], list[str]]:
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
            "vram": "sampled from sysfs when readable; otherwise null with flag",
            "rss": "resource.getrusage per attempt",
            "sampling_interval_s": 0.5,
        },
    }

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "gate": GATE,
        "runner_version": RUNNER_VERSION,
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
        "arms": arms,
        "extensions": {
            "context_32768": "unexecuted-by-default",
            "tier_35b_optional": "unexecuted-by-default",
            "comparator_arms": "scheduled only when READY with verified isolated "
                               "local profile",
            "hosted_hybrid_lanes": "unexecuted (forbidden)",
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
    return errors


def resolve_arms(comparators: dict, environments: dict) -> dict[str, list[str]]:
    """Arm schedule per corpus. Comparator arms join only when READY with a
    verified compatible profile and a configured isolated environment; an
    unavailable comparator is recorded, never replaced by hosted inference."""
    arms = {"development": ["candidate"], "lh7": ["candidate", "baseline_v092"]}
    comparators = comparators if isinstance(comparators, dict) else {}
    for name in COMPARATOR_HARNESSES:
        probe = comparators.get(name) or {}
        if probe.get("status") == "READY" and probe.get("compatible") \
                and environments.get(name):
            arms["lh7"].append(name)
    if environments.get("baseline_v095"):
        arms["lh7"].append("baseline_v095")
    return arms


def resolve_arm_spec(arm: str, config: dict) -> dict:
    """Decide how a cell's arm executes — the single guard that keeps a
    non-candidate arm from ever running candidate code (plan §4B: never modify
    candidate behavior to make an older baseline appear compatible).

    Returns {"kind": "candidate"} for the candidate arm; {"kind": "isolated",
    "env", "artifact"} for a non-candidate arm with a verified isolated
    environment/command; or {"kind": "blocked", "reason", "detail"} when the
    environment is absent (…-arm-unconfigured) or unverified (…-arm-unverified).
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
        wheel_sha = env.get("wheel_sha256")
        python = env.get("python") or env.get("path")
        if command:
            return {"kind": "isolated", "env": env,
                    "artifact": {"wheel_sha256": wheel_sha,
                                 "version": env.get("version"),
                                 "install_path": python, "arm": arm}}
        return {"kind": "blocked", "reason": f"{arm}-arm-unverified",
                "artifact": None,
                "detail": "isolated environment has no verified dispatch "
                          "command; candidate harness must never stand in"}
    return {"kind": "blocked", "reason": f"{arm}-arm-unverified",
            "artifact": None,
            "detail": "environment given as a bare path without a verified "
                      "dispatch command"}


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
    _require_outside_repo(out)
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

    candidate = collect_candidate_identity()
    wheels = collect_wheel_identities({
        "v0.9.2": (config.get("wheels") or {}).get("baseline_v092"),
        "v0.9.5": (config.get("wheels") or {}).get("baseline_v095_published"),
    })
    server = {"endpoint": (config.get("server") or {}).get("endpoint", ""),
              "version": None, "backend": None, "args": None,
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
    try:
        from pedacito import comparison
        comparators = comparison.probe_comparators()
    except Exception as exc:
        comparators = {"error": f"{type(exc).__name__}: {exc}"}

    environments = config.get("environments") or {}
    arms = resolve_arms(comparators, environments)

    run_id = args.run_id or f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-freeze"
    phase = args.phase or "development-calibration"
    manifest, schedule, errors = build_frozen_manifest(
        run_id=run_id, measurement_phase=phase,
        dev_manifest=dev_manifest, dev_registry=dev_registry,
        lh7_corpus=lh7_corpus, candidate=candidate, baseline_wheels=wheels,
        server=server, hardware=hardware, models=models,
        comparators=comparators, arms=arms,
        dev_source_path=str(dev_manifest_path) if dev_manifest_path else None,
        lh7_source_path=str(lh7_path) if lh7_path else None)
    errors += validate_frozen_manifest(manifest, schedule)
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


def _require_outside_repo(path: Path) -> None:
    resolved = path.resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise SystemExit(f"evidence path must live outside the repository: {path}")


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


def validate_receipt(rec: dict, *, manifest: dict, task_digests: dict,
                     expected_artifact_sha: str | None) -> list[str]:
    """Resume-time receipt validation; any problem quarantines the receipt."""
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
    if expected_artifact_sha:
        artifact = rec.get("artifact") or {}
        if artifact.get("wheel_sha256") not in (None, expected_artifact_sha):
            problems.append("candidate artifact mismatch")
    digests = task_digests.get(rec.get("task_key"))
    if digests:
        if rec.get("fixture_sha256") not in (None, digests.get("fixture_sha256")):
            problems.append("fixture digest mismatch")
        if rec.get("grader_sha256") not in (None, digests.get("grader_sha256")):
            problems.append("grader digest mismatch")
    return problems


def plan_resume(*, manifest: dict, schedule: list[dict],
                attempts: list[dict], task_digests: dict,
                expected_artifact_sha: str | None) -> dict:
    """Decide per cell: complete / rerun (interrupted or missing) / quarantine."""
    valid: list[dict] = []
    quarantined: list[dict] = []
    for rec in attempts:
        problems = validate_receipt(rec, manifest=manifest,
                                    task_digests=task_digests,
                                    expected_artifact_sha=expected_artifact_sha)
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
    sampler: object = None           # optional telemetry sampler
    # Wall-clock cap (seconds) per harness attempt; 0/None disables. Injectable
    # so tests can exercise the timeout fast.
    wall_timeout_s: object = WALL_CLOCK_TIMEOUT_S
    # (fn, timeout_s) -> result; default runs fn directly, the live path wraps
    # fn in a best-effort watchdog so a hung harness cannot exceed the cap.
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


def make_vram_sampler(interval_s: float = 0.5):
    """Best-effort discrete VRAM sampling from sysfs; null when unreadable."""
    vendor = Path("/sys/class/drm/card1/device")

    def read_bytes():
        try:
            return int((vendor / "mem_info_vram_used").read_text().strip())
        except (OSError, ValueError):
            return None

    def sample() -> dict:
        value = read_bytes()
        return {"peak_vram_gb": round(value / (1024 ** 3), 4)
                if value is not None else None,
                "sampling_interval_s": interval_s,
                "missing_flags": [] if value is not None
                else ["vram-unreadable"]}
    return sample


def rss_mb() -> float | None:
    try:
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
        return round(usage.ru_maxrss / 1024.0, 1)
    except Exception:
        return None


class FirstUsefulActionTracker:
    """Predeclared first-useful-action observation (see the manifest
    definition). Response arrival alone never counts. Steps without product
    timestamps yield bounded epochs; unobservable values stay null."""

    def __init__(self, relevant_files: set[str]):
        self.relevant_files = {p.replace("\\", "/") for p in relevant_files}
        self.call_times: list[dict] = []
        self._seen_hashes: set[str] = set()
        self.observed: dict | None = None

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
            return result

        def chat_json(*args, **kwargs):
            messages = args[0] if args else kwargs.get("messages")
            entry = _record("request", messages)
            try:
                result = orig_chat_json(*args, **kwargs)
            finally:
                entry["return_epoch"] = time.time()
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

    def finalize(self, steps: list, reply: str, changed: list | None) -> dict:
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
                  "missing_flags": []}
        if kind is None:
            result["missing_flags"].append("first-useful-action-unobservable")
        elif self.call_times:
            result["epoch_lower"] = self.call_times[0].get("return_epoch")
            result["epoch_upper"] = self.call_times[-1].get("return_epoch")
            result["note"] = "bounded epoch per the predeclared measurement method"
        return result

    def first_response_epoch(self) -> float | None:
        for entry in self.call_times:
            if entry.get("return_epoch"):
                return entry["return_epoch"]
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
    return {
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
                      timeout_s: int = GRADER_TIMEOUT_S) -> dict:
    """Independent grading with protected external checks.

    holdout_script, answer assertions, preservation constraints and forbidden
    paths are read here — from the hash-verified corpus — never exposed to the
    harness. Human intent rubrics stay pending and never auto-pass.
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
        cmd = [sys.executable, "-c", script]
        if bwrap:
            cmd = bwrap + ["--", ] + cmd
        env = {k: v for k, v in os.environ.items()
               if k not in CREDENTIAL_ENV_VARS and k not in PROXY_ENV_VARS}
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
    even if run_single_attempt raises before composing its receipt."""
    return {
        "receipt_version": SCHEMA_VERSION,
        "run_id": manifest.get("run_id"),
        "cell_id": cell["cell_id"],
        "lane": cell["lane"],
        "corpus": cell["corpus"],
        "harness": cell["harness"],
        "arm": cell["arm"],
        "task_key": cell["task_key"],
        "model": {"tier": cell["tier"], "model_id": cell.get("model_id")},
        "context": cell["context"],
        "repetition": cell["repetition"],
        "seed": SEED,
        "cold_warm": cell["cold_warm"],
        "root_id": cell["cell_id"],
        "attempt_id": f"{cell['cell_id']}#att{attempt_index}",
        "environment_fingerprint": environment_fingerprint(manifest),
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
        "missing_flags": ["attempt-crash-fallback"],
    }


def run_single_attempt(cell: dict, *, manifest: dict, deps: ExecuteDeps,
                       events: list[dict], lh7_corpus: dict, config: dict,
                       instance: Path, bwrap_enabled: bool,
                       attempt_index: int,
                       telemetry_log: AttemptLog | None = None,
                       graders_dir: Path | None = None) -> tuple[dict, dict]:
    """One attempt (primary or retry) of a cell. Returns (receipt, result).

    Never raises stop-rule errors except WrongModelError /
    ForbiddenTrafficError / SandboxEscapeError, which propagate to the lane.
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

    task_digests: dict = {}
    for corpus_name in ("development", "lh7"):
        for item in manifest.get("corpora", {}).get(corpus_name, {}).get("tasks", []):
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
    if deps.server is not None:
        health = deps.server.health() or {}
        loaded = health.get("all_models_loaded") or []
        loaded_blob = json.dumps(health.get("model_loaded") or loaded or [])
        if cold_warm == "cold":
            if loaded:
                unload = deps.server.unload()
                events.append({"event": "unload", "cell_id": cell["cell_id"],
                               "ok": unload.get("ok"), "utc": utc_now_iso()})
                if not unload.get("ok"):
                    receipt = _blocked_receipt(cell, manifest, task_key, tier,
                                               model_id, context, cold_warm,
                                               attempt_index, attempt_id,
                                               start_mono, start_epoch,
                                               "unload-failed",
                                               elapsed_s=deps.clock()
                                               - start_mono)
                    return receipt, {"status": "blocked",
                                     "reason": "unload-failed",
                                     "eligible_retry": True}
            load = deps.server.load(model_id, context=context)
            events.append({"event": "load", "cell_id": cell["cell_id"],
                           "ok": load.get("ok"), "loaded": load.get("loaded"),
                           "utc": utc_now_iso()})
            if not load.get("ok"):
                receipt = _blocked_receipt(cell, manifest, task_key, tier,
                                           model_id, context, cold_warm,
                                           attempt_index, attempt_id,
                                           start_mono, start_epoch,
                                           "model-load-failed",
                                           elapsed_s=deps.clock()
                                           - start_mono)
                return receipt, {"status": "blocked",
                                 "reason": "model-load-failed",
                                 "eligible_retry": True}
        else:
            if model_id and model_id not in loaded_blob:
                if not loaded_blob.strip("[]") or "null" in loaded_blob:
                    # nothing loaded (e.g. after a window resume): reload
                    # rather than treating absence as the wrong model
                    load = deps.server.load(model_id, context=context)
                    events.append({"event": "warm-reload",
                                   "cell_id": cell["cell_id"],
                                   "ok": load.get("ok"), "utc": utc_now_iso()})
                    if not load.get("ok"):
                        receipt = _blocked_receipt(
                            cell, manifest, task_key, tier, model_id, context,
                            cold_warm, attempt_index, attempt_id, start_mono,
                            start_epoch, "warm-model-load-failed",
                            elapsed_s=deps.clock() - start_mono)
                        return receipt, {"status": "blocked",
                                         "reason": "warm-model-load-failed",
                                         "eligible_retry": True}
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

    base_receipt = {
        "receipt_version": SCHEMA_VERSION,
        "run_id": manifest.get("run_id"),
        "cell_id": cell["cell_id"],
        "lane": cell["lane"],
        "corpus": corpus,
        "harness": cell["harness"],
        "arm": arm,
        "artifact": (arm_spec.get("artifact")
                     if arm_spec["kind"] == "isolated" else {
                         "wheel_sha256": (manifest.get("candidate") or {}).get(
                             "wheel_sha256"),
                         "version": (manifest.get("candidate") or {}).get(
                             "version"),
                         "install_path": (manifest.get("candidate") or {}).get(
                             "import_path"),
                     }),
        "task_key": task_key,
        "model": {"tier": tier, "model_id": model_id},
        "context": context,
        "repetition": cell["repetition"],
        "seed": SEED,
        "cold_warm": cold_warm,
        "physical_model_state": ("loaded" if cold_warm == "warm" else "fresh-load"),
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
            "build_log": []}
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

    def _cand(fn, *args):
        """Candidate harness call under the wall-clock cap when a watchdog
        wrapper is injected (the live path); otherwise a direct call."""
        if deps.run_with_timeout:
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
            tracker = FirstUsefulActionTracker(relevant_files)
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
            tracker = FirstUsefulActionTracker(relevant_files)
            if status == "measured":
                if arm_spec["kind"] == "isolated":
                    harness_result = (
                        deps.run_isolated_arm(arm_spec, adapter, task, "lh7",
                                              None, None, workspace, meta)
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
                    bwrap=_bwrap_grader_sandbox(config, workspace, None)
                    if bwrap_enabled else None)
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
                         "human_intent_status":
                         grading.get("human_intent_status")})
            else:
                grading = {}
                tracker = FirstUsefulActionTracker(relevant_files)
            base_receipt["harness_view_sha256"] = sha256_json(harness_view)
    except (WrongModelError, ForbiddenTrafficError, SandboxEscapeError):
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

    sampler = deps.sampler
    telemetry = sampler() if sampler else {"peak_vram_gb": None,
                                           "sampling_interval_s": None,
                                           "missing_flags": ["vram-unreadable"]}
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
            "missing_flags": telemetry.get("missing_flags", []),
        })
    steps = _safe_iterable(harness_result.get("steps"))
    reply = _safe_str(harness_result.get("replies")) or \
        _safe_str(harness_result.get("reply"))
    changed = _safe_iterable(harness_result.get("changed")) or \
        _safe_iterable(harness_result.get("changed_files"))
    first_useful = tracker.finalize(steps, reply, changed) \
        if status == "measured" and tracker is not None else {
            "kind": None, "detail": "", "observed": False,
            "epoch_lower": None, "epoch_upper": None,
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
    receipt = dict(base_receipt)
    receipt.update({
        "receipt_kind": "attempt-final",
        "adapter": adapter,
        "timestamps": {
            "start_epoch": start_epoch,
            "start_mono": start_mono,
            "finish_epoch": time.time(),
            "finish_mono": deps.clock(),
            "elapsed_s": round(elapsed, 3),
            "setup_seconds": round(setup_seconds, 3),
        },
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
    receipt["missing_flags"].append("redundant-calls-unobservable")
    if telemetry.get("missing_flags"):
        receipt["missing_flags"].extend(telemetry["missing_flags"])
    if corpus == "lh7" and graded_passed:
        receipt["grading"]["verified"] = False
        receipt["grading"]["pending_human_review"] = True
    if corpus == "development" and graded_passed is False and status == "measured":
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
        artifact = {
            "wheel_sha256": (manifest.get("candidate") or {}).get("wheel_sha256"),
            "version": (manifest.get("candidate") or {}).get("version"),
            "install_path": (manifest.get("candidate") or {}).get("import_path"),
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
                telemetry_log=telemetry_log, graders_dir=graders_dir)
        except (WrongModelError, ForbiddenTrafficError, SandboxEscapeError):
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
    plan = {"complete": [], "rerun": [c["cell_id"] for c in schedule],
            "interrupted_cells": [], "valid_receipts": attempts,
            "quarantined": []}
    if resume:
        plan = plan_resume(manifest=manifest, schedule=schedule,
                           attempts=attempts, task_digests=task_digests,
                           expected_artifact_sha=expected_artifact)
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
        except (WrongModelError, ForbiddenTrafficError, SandboxEscapeError) as exc:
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
    plan = plan_resume(manifest=manifest, schedule=schedule, attempts=attempts,
                       task_digests=task_digests,
                       expected_artifact_sha=expected_artifact)
    add("receipt-hashes", not plan["quarantined"],
        f"{len(plan['quarantined'])} quarantined receipts"
        if plan["quarantined"] else "all receipt hashes and identities valid")
    add("resume-compatibility", True,
        f"{len(plan['complete'])} complete, {len(plan['rerun'])} to run, "
        f"{len(plan['interrupted_cells'])} interrupted-with-elapsed preserved")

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

    cleanup_path = out / "cleanup.json"
    add("cleanup-recorded", cleanup_path.is_file(),
        "cleanup.json present" if cleanup_path.is_file()
        else "no cleanup record yet (run incomplete or stopped)")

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
        "human_approvals": 0, "human_corrections": None,
        "model_repairs": 0, "redundant_calls": None,
        "prompt_tokens": None, "output_tokens": None, "cached_tokens": None,
        "peak_vram_gb": None, "peak_rss_mb": None,
        "pending_human_review": 0,
        "scheduled_cell_ids": [], "root_verified": {},
    }


def validate_attempts_for_scoring(attempts: list[dict],
                                  manifest: dict) -> tuple[list, list]:
    """Validate every receipt against the manifest identity, run id, task
    fixture/grader digests and receipt hash BEFORE scoring. Invalid receipts
    are quarantined (never scored). Returns (valid, quarantined)."""
    task_digests: dict = {}
    for corpus_name in ("development", "lh7"):
        for item in manifest.get("corpora", {}).get(corpus_name, {}).get("tasks", []):
            task_digests[item["task_key"]] = item
    valid: list[dict] = []
    quarantined: list[dict] = []
    for rec in attempts:
        problems = validate_receipt(rec, manifest=manifest,
                                    task_digests=task_digests,
                                    expected_artifact_sha=None)
        if problems:
            bad = dict(rec)
            bad["quarantine_reasons"] = problems
            quarantined.append(bad)
        else:
            valid.append(rec)
    return valid, quarantined


def build_scorecard(attempts: list[dict], schedule: list[dict],
                    manifest: dict, historical_v095: dict | None = None) -> dict:
    """Per corpus x harness x model x context x cold/warm x repetition.

    One root per scheduled cell. ALL receipts for a cell (primary, retries,
    and blocked/unfinished attempts) contribute to elapsed time; tokens,
    repairs and memory aggregate across every finished attempt. A root is
    verified only when its final outcome passed AND no passing attempt carries
    pending human-intent review (a retry that passes pending stays pending).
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
            verified = passed_final and not pending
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
            if fu.get("epoch_upper") and starts:
                bucket["first_useful_seconds"].append(fu["epoch_upper"] - min(starts))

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
    _require_outside_repo(out)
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
    print(f"preflight: verdict={report['verdict']} "
          f"pass={report['summary']['pass']} blocked={report['summary']['blocked']} "
          f"inference_performed=False")
    for check in report["checks"]:
        if check["status"] != "PASS":
            print(f"  {check['status']}: {check['name']} — {check['detail'][:160]}")
    return 0 if report["verdict"] in ("PASS", "PASS_WITH_BLOCKED") else 1


def cmd_execute(args) -> int:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schedule_doc = json.loads(
        (manifest_path.parent / "schedule.json").read_text(encoding="utf-8"))
    schedule = schedule_doc.get("cells", [])
    config = load_config(args.config) if args.config else {}
    out = Path(args.out) if args.out else manifest_path.parent
    _require_outside_repo(out)
    # Isolate HOME/XDG onto a disposable instance BEFORE any pedacito import:
    # pedacito.config freezes the user-config path from XDG_CONFIG_HOME at
    # import time, so personal configuration must never be reachable here.
    live_instance = out / "instance-live"
    isolate_environment(live_instance)
    errors = validate_frozen_manifest(manifest, schedule)
    if errors:
        print("manifest invalid: " + "; ".join(errors), file=sys.stderr)
        return 2
    if args.lane not in ("development", "lh7"):
        print("lane must be development or lh7", file=sys.stderr)
        return 2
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
    """Point HOME/XDG at a disposable instance and strip provider credentials
    and proxy variables so no personal configuration is reused and no egress
    path survives (plan §3.8). Must run before the first ``pedacito.config``
    import: the user config path resolves from XDG_CONFIG_HOME (or ~/.config)
    at import time. Returns the instance dirs plus the removed env names."""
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
    for name in list(PROXY_ENV_VARS) + list(CREDENTIAL_ENV_VARS):
        if name in os.environ:
            del os.environ[name]
    return dirs


def _default_run_with_timeout(fn, timeout_s):
    """Best-effort wall-clock watchdog: run fn in a worker thread and raise
    WallClockTimeout if it exceeds timeout_s. CPython cannot force-kill the
    abandoned thread; this bounds the CALLER's wait so a hung harness cannot
    exceed the attempt cap (documented limitation)."""
    if not timeout_s or timeout_s <= 0:
        return fn()
    from concurrent.futures import (ThreadPoolExecutor,
                                    TimeoutError as FutTimeout)
    ex = ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(fn)
    try:
        return fut.result(timeout=timeout_s)
    except FutTimeout:
        raise WallClockTimeout(f"harness exceeded {timeout_s}s wall clock")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _production_run_isolated_arm(arm_spec, adapter, payload, kind, client, cfg,
                                 workdir, meta):
    """Dispatch a non-candidate arm to its verified isolated environment
    command — never the candidate harness. The command receives the task
    payload and loopback context via env vars and must print a single JSON
    metrics row on stdout. Failures/timeouts are recorded honestly."""
    env_spec = arm_spec.get("env") or {}
    command = env_spec.get("command")
    if not command:
        return {"passed": False, "failure": "isolated-arm-no-command"}
    workdir = Path(workdir)
    payload_path = workdir / ".wp9309_payload.json"
    try:
        payload_path.write_text(json.dumps(payload, sort_keys=True,
                                           ensure_ascii=False),
                                encoding="utf-8")
    except OSError as exc:
        return {"passed": False,
                "failure": f"isolated-arm-payload-write: {exc}"}
    run_env = {k: v for k, v in os.environ.items()
               if k not in CREDENTIAL_ENV_VARS and k not in PROXY_ENV_VARS}
    run_env.update({
        "WP9309_TASK_KEY": str(meta.get("task_key", "")),
        "WP9309_ADAPTER": str(adapter or ""),
        "WP9309_KIND": str(kind or ""),
        "WP9309_PAYLOAD": str(payload_path),
        "WP9309_ENDPOINT": str(meta.get("endpoint", "")),
        "WP9309_MODEL_ID": str(meta.get("model_id", "")),
        "WP9309_CONTEXT": str(meta.get("context", "")),
        "WP9309_WORKSPACE": str(workdir),
        "WP9309_ARM": str((arm_spec.get("artifact") or {}).get("arm", "")),
    })
    home_map = {"home": "HOME", "config": "XDG_CONFIG_HOME",
                "state": "XDG_STATE_HOME", "data": "XDG_DATA_HOME",
                "cache": "XDG_CACHE_HOME"}
    for key, var in home_map.items():
        if env_spec.get(key):
            run_env[var] = str(env_spec[key])
    cmd = command if isinstance(command, list) else [command]
    timeout = WALL_CLOCK_TIMEOUT_S
    try:
        proc = subprocess.run(cmd, cwd=str(workdir), env=run_env,
                              capture_output=True, text=True,
                              timeout=timeout + 30)
    except subprocess.TimeoutExpired:
        raise WallClockTimeout(f"isolated arm exceeded {timeout}s wall clock")
    except OSError as exc:
        return {"passed": False, "failure": f"isolated-arm-exec: {exc}"}
    row = None
    for line in reversed((proc.stdout or "").splitlines()):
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
                            f"{(proc.stderr or proc.stdout or '')[:160]}")}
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
        env={k: v for k, v in os.environ.items()
             if k not in CREDENTIAL_ENV_VARS and k not in PROXY_ENV_VARS},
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


def cmd_report(args) -> int:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schedule_doc = json.loads(
        (manifest_path.parent / "schedule.json").read_text(encoding="utf-8"))
    out = Path(args.out) if args.out else manifest_path.parent
    attempts, _ = read_jsonl(out / "attempts.jsonl")
    # Validate EVERY receipt against the manifest identity, run id, task
    # digests and receipt hash before scoring; quarantine invalid ones so a
    # corrupt/cross-run receipt is never scored (plan §5/§6).
    valid, quarantined = validate_attempts_for_scoring(attempts, manifest)
    if quarantined:
        with open(out / "quarantine.jsonl", "a", encoding="utf-8") as handle:
            for rec in quarantined:
                handle.write(json.dumps(rec, sort_keys=True,
                                        ensure_ascii=False) + "\n")
    historical = None
    if args.v095 and Path(args.v095).is_file():
        historical = json.loads(Path(args.v095).read_text(encoding="utf-8"))
    scorecard = build_scorecard(valid, schedule_doc.get("cells", []),
                                manifest, historical_v095=historical)
    scorecard["excluded_receipts"] = {
        "total_read": len(attempts),
        "scored": len(valid),
        "quarantined_invalid": len(quarantined),
        "quarantine_reasons": sorted({r for rec in quarantined
                                      for r in rec.get("quarantine_reasons", [])}),
    }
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
    p.set_defaults(func=cmd_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())