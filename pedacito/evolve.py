"""Automated code-level harness evolution (``pdc evolve``, WP-9021).

Pedacito's harness (prompts, retrieval/ranking, pre-exit verifiers, tool
wrappers) can be copy-and-adapted *one mechanism at a time* inside isolated git
worktrees, archived to ``.pedacito/evolve/<run_id>/`` as raw, directly
inspectable files, and promoted into the live tree only when an Eval Harness v3
``min_delta`` noise-margin gate clears.

The module is pure standard library and offline-safe: the built-in proposer and
evaluator never call a model, so the whole loop is testable with ``tmp_path``
fixtures. The operator supplies a model-backed ``propose_fn``/``evaluate_fn``
pair in production.

Security invariants (defense-in-depth, non-overridable):

* ``LOCKED_SECURITY_PATHS`` + :func:`is_evolution_allowed_path` HARD-BLOCK any
  proposal that touches a security, sandbox, policy, secret, taint, recovery or
  auth file, ``.git``/``.github`` metadata, or a path escaping the worktree.
* The ``retrieval`` and ``harness`` tracks each have an explicit allow-list
  (:func:`is_track_path`), and every touched path is re-verified by
  ``is_evolution_allowed_path`` before a proposal is applied *and* again before
  a promoted candidate is written back into the live root.
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import random
import shutil
import tempfile
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

__all__ = [
    "LOCKED_SECURITY_PATHS", "RETRIEVAL_TRACK_PATHS", "HARNESS_TRACK_PATHS",
    "EvolutionError", "EvolutionConfig", "EvolutionArchive",
    "is_evolution_allowed_path", "is_track_path",
    "compute_pareto_frontier", "propose_and_evaluate", "run_evolution",
    "promote_candidate", "retrieval_evaluator", "harness_evaluator",
    "render_run_summary",
]


class EvolutionError(RuntimeError):
    """An evolution run, proposal or archive operation cannot proceed."""


# ---------------------------------------------------------------------------
# Security-invariant lockouts (non-overridable)
# ---------------------------------------------------------------------------

#: Security/policy/secret/taint/recovery/auth files that evolution may NEVER
#: modify, matched exactly against a worktree-relative posix path.
LOCKED_SECURITY_PATHS = (
    "pedacito/security.py",
    "pedacito/policy.py",
    "pedacito/taint.py",
    "pedacito/safety.py",
    "pedacito/secrets_store.py",
    "pedacito/net.py",
    "pedacito/gitops.py",
    "pedacito/grounding_gate.py",
    "pedacito/evolve.py",
    "pedacito/config/schema.py",
    "pedacito/gui/server.py",
    "pedacito/tools/execution.py",
)

#: Glob patterns (posix) that are also hard-locked.
_LOCKED_GLOBS = (
    "pedacito/sandbox*.py",
    "pedacito/recovery*.py",
    "pedacito/permissions*.py",
)

#: Git-internal top-level directories are always locked.
_LOCKED_PREFIXES = (".git", ".github")

#: The pure-Python zero-extra-call retrieval track.
RETRIEVAL_TRACK_PATHS = frozenset({
    "pedacito/select.py",
    "pedacito/rank.py",
    "pedacito/context_manager.py",
    "pedacito/fold.py",
})

#: The general one-mechanism harness track (retrieval + prompts + verifiers +
#: tool wrappers). ``pedacito/loop/*`` is a directory prefix.
HARNESS_TRACK_PATHS = RETRIEVAL_TRACK_PATHS | frozenset({
    "pedacito/prompts.py",
    "pedacito/verify.py",
    "pedacito/tools/schema.py",
})

_HARNESS_DIR_PREFIXES = ("pedacito/loop/",)

_TRACK_TARGETS = {
    "retrieval": tuple(sorted(RETRIEVAL_TRACK_PATHS)),
    "harness": tuple(sorted(HARNESS_TRACK_PATHS)),
}


def _normalize_rel(rel_path) -> str | None:
    """Normalize a worktree-relative path, or ``None`` when it escapes.

    Rejects absolute paths (posix or a Windows drive), parent traversal
    (``..``), empty paths and backslash escapes (treated as separators).
    """
    if not isinstance(rel_path, str):
        return None
    rel = rel_path.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if rel.startswith("/"):
        return None
    if len(rel) >= 2 and rel[0].isalpha() and rel[1] == ":":
        return None  # Windows drive letter / absolute
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def is_evolution_allowed_path(rel_path) -> tuple[bool, str]:
    """The universal security gate for every touched file.

    Returns ``(allowed, reason)``. ``False`` means the path is a
    security/sandbox/policy/secret/taint/recovery/auth file, git metadata, or a
    path escaping the worktree -- and the mutation must be refused.
    """
    rel = _normalize_rel(rel_path)
    if rel is None:
        return False, f"path {rel_path!r} escapes the worktree"
    for prefix in _LOCKED_PREFIXES:
        if rel == prefix or rel.startswith(prefix + "/"):
            return False, f"{rel!r} is locked git metadata (.git/.github)"
    if rel in LOCKED_SECURITY_PATHS:
        return False, f"{rel!r} is a security-locked file"
    for pattern in _LOCKED_GLOBS:
        if fnmatch.fnmatchcase(rel, pattern):
            return False, f"{rel!r} matches the security-locked pattern {pattern!r}"
    return True, ""


def is_track_path(track, rel_path) -> tuple[bool, str]:
    """Whether ``rel_path`` is on the given evolution track's allow-list.

    The ``retrieval`` track is the zero-extra-call pure-Python track; the
    ``harness`` track additionally allows prompts, pre-exit verifiers/hints and
    tool wrappers.
    """
    rel = _normalize_rel(rel_path)
    if rel is None:
        return False, f"invalid path {rel_path!r}"
    if track == "retrieval":
        if rel in RETRIEVAL_TRACK_PATHS:
            return True, ""
        return False, f"{rel!r} is not on the retrieval track"
    if track == "harness":
        if rel in HARNESS_TRACK_PATHS:
            return True, ""
        if any(rel.startswith(prefix) for prefix in _HARNESS_DIR_PREFIXES):
            return True, ""
        return False, f"{rel!r} is not on the harness track"
    return False, f"unknown evolution track {track!r}"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class EvolutionConfig:
    """One evolution run's knobs (all offline-safe defaults)."""

    track: str = "retrieval"                 # "retrieval" | "harness"
    max_iterations: int = 5
    population_size: int = 1
    min_delta: float = 0.02
    metric: str = "pooled_criterion_pass_rate"
    max_context_tokens: int = 0
    use_worktree: bool = True
    seed: int = 42
    max_files: int = 1                        # one-mechanism discipline bound

    def validate(self) -> "EvolutionConfig":
        if self.track not in ("retrieval", "harness"):
            raise EvolutionError(
                f"unknown track {self.track!r}; choose retrieval or harness")
        if int(self.max_iterations) < 0:
            raise EvolutionError("max_iterations must be >= 0")
        if int(self.population_size) < 1:
            raise EvolutionError("population_size must be >= 1")
        if int(self.max_files) < 1:
            raise EvolutionError("max_files must be >= 1")
        if not isinstance(self.min_delta, (int, float)) or self.min_delta < 0:
            raise EvolutionError("min_delta must be a finite number >= 0")
        if not isinstance(self.metric, str) or not self.metric.strip():
            raise EvolutionError("metric must be a non-empty string")
        return self


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stable_seed(*parts) -> int:
    """A deterministic int seed from strings (hashlib, not ``hash()``)."""
    digest = hashlib.sha256("\x00".join(str(p) for p in parts).encode("utf-8"))
    return int(digest.hexdigest()[:12], 16)


# ---------------------------------------------------------------------------
# Filesystem-backed experience archive
# ---------------------------------------------------------------------------

class EvolutionArchive:
    """The ``.pedacito/evolve/<run_id>/`` experience archive.

    Every artifact is a plain file (JSON, unified diff, raw code snapshot,
    redacted trace) written atomically through ``fileio.write_bytes``, so it is
    directly inspectable with ``grep``/``read`` and never lossy.
    """

    def __init__(self, root, run_id: str | None = None):
        self.root = Path(root).expanduser()
        self.run_id = run_id
        self.base = self.root / ".pedacito" / "evolve"

    # -- paths ---------------------------------------------------------------
    def _run_dir(self, run_id: str) -> Path:
        return self.base / str(run_id)

    def _candidates_dir(self, run_id: str) -> Path:
        return self._run_dir(run_id) / "candidates"

    def _candidate_dir(self, run_id: str, candidate_id: str) -> Path:
        return self._candidates_dir(run_id) / str(candidate_id)

    def _resolve_run(self, run_id: str | None) -> str:
        rid = run_id if run_id is not None else self.run_id
        if not rid:
            raise EvolutionError("no run selected; run `pdc evolve run` first")
        return str(rid)

    # -- low-level I/O -------------------------------------------------------
    @staticmethod
    def _write_json(path: Path, data) -> None:
        from . import fileio
        text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True)
        fileio.write_bytes(path, (text + "\n").encode("utf-8"))

    @staticmethod
    def _read_json(path: Path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise EvolutionError(f"missing archive file {path}") from exc
        except ValueError as exc:
            raise EvolutionError(f"invalid JSON in {path}: {exc}") from exc

    # -- runs ----------------------------------------------------------------
    def list_runs(self) -> list[str]:
        if not self.base.is_dir():
            return []
        return sorted(
            p.name for p in self.base.iterdir()
            if p.is_dir() and (p / "manifest.json").is_file())

    def latest_run_id(self) -> str | None:
        runs = self.list_runs()
        return runs[-1] if runs else None

    def init_run(self, track: str, baseline_scores: dict, *,
                 config: EvolutionConfig | None = None) -> str:
        """Create a new run directory, manifest and frontier (baseline only)."""
        run_id = f"ev_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_" \
                 f"{uuid4().hex[:6]}"
        self.run_id = run_id
        run_dir = self._run_dir(run_id)
        (run_dir / "candidates").mkdir(parents=True, exist_ok=True)
        manifest = {
            "run_id": run_id,
            "track": track,
            "created_at": _now_stamp(),
            "config": asdict(config) if isinstance(config, EvolutionConfig)
            else (dict(config) if isinstance(config, dict) else {}),
        }
        self._write_json(run_dir / "manifest.json", manifest)
        self._write_json(run_dir / "frontier.json", {"frontier": ["baseline"]})
        self.record_candidate(
            "baseline", parent_id=None, mechanism="baseline", changed_files=[],
            diff_text="", file_snapshots={}, scores=baseline_scores or {},
            status="baseline", promoted=False)
        return run_id

    def _manifest(self, run_id: str) -> dict:
        return self._read_json(self._run_dir(run_id) / "manifest.json")

    # -- candidates ----------------------------------------------------------
    def record_candidate(self, candidate_id, *, parent_id, mechanism,
                         changed_files, diff_text, file_snapshots, scores,
                         traces=None, status="recorded", promoted=False,
                         comparison=None) -> dict:
        """Atomically persist one candidate (or rejection) into the archive."""
        from . import fileio, safety
        rid = self._resolve_run(None)
        cand_dir = self._candidate_dir(rid, candidate_id)
        cand_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "candidate_id": candidate_id,
            "parent_id": parent_id,
            "track": self._manifest(rid).get("track", ""),
            "mechanism": mechanism,
            "changed_files": list(changed_files or []),
            "status": status,
            "promoted": bool(promoted),
            "created_at": _now_stamp(),
        }
        if comparison is not None:
            meta["comparison"] = comparison
        self._write_json(cand_dir / "meta.json", meta)

        fileio.write_bytes(cand_dir / "diff.patch",
                           (str(diff_text or "") + "\n").encode("utf-8"))

        code_dir = cand_dir / "code"
        for rel, content in (file_snapshots or {}).items():
            norm = _normalize_rel(rel)
            if norm is None:
                continue  # never write outside the candidate dir
            target = code_dir / norm
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, str):
                content = content.encode("utf-8")
            fileio.write_bytes(target, bytes(content))

        self._write_json(cand_dir / "scores.json", scores or {})

        if traces:
            traces_dir = cand_dir / "traces"
            traces_dir.mkdir(parents=True, exist_ok=True)
            for name, text in (traces or {}).items():
                safe_name = _normalize_rel(str(name)) or "trace.txt"
                scrubbed = safety.scrub(str(text or ""))
                fileio.write_bytes(traces_dir / safe_name,
                                   scrubbed.encode("utf-8"))
        return meta

    def _load_meta(self, candidate_id, run_id: str) -> dict:
        return self._read_json(
            self._candidate_dir(run_id, candidate_id) / "meta.json")

    def load_candidate(self, candidate_id, run_id: str | None = None) -> dict:
        """A candidate as ``{candidate_id, meta, scores, diff, file_snapshots,
        comparison}``."""
        rid = self._resolve_run(run_id)
        cand_dir = self._candidate_dir(rid, candidate_id)
        meta = self._load_meta(candidate_id, rid)
        scores = self._read_json(cand_dir / "scores.json") \
            if (cand_dir / "scores.json").is_file() else {}
        diff = ""
        diff_path = cand_dir / "diff.patch"
        if diff_path.is_file():
            diff = diff_path.read_text(encoding="utf-8", errors="replace")
        snapshots = {}
        code_dir = cand_dir / "code"
        if code_dir.is_dir():
            for p in code_dir.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(code_dir).as_posix()
                    snapshots[rel] = p.read_bytes().decode(
                        "utf-8", errors="replace")
        return {
            "candidate_id": candidate_id,
            "meta": meta,
            "scores": scores,
            "diff": diff,
            "file_snapshots": snapshots,
            "comparison": meta.get("comparison"),
        }

    def list_candidates(self, run_id: str | None = None) -> list[dict]:
        rid = self._resolve_run(run_id)
        cand_root = self._candidates_dir(rid)
        if not cand_root.is_dir():
            return []
        metas = []
        for p in cand_root.iterdir():
            if p.is_dir() and (p / "meta.json").is_file():
                metas.append(self._load_meta(p.name, rid))
        metas.sort(key=lambda m: (m.get("created_at") or "", m["candidate_id"]))
        return metas

    def frontier(self, run_id: str | None = None) -> list[dict]:
        """The current Pareto frontier as candidate summaries."""
        rid = self._resolve_run(run_id)
        fpath = self._run_dir(rid) / "frontier.json"
        ids = []
        if fpath.is_file():
            ids = list((self._read_json(fpath) or {}).get("frontier") or [])
        out = []
        for cid in ids:
            try:
                cand = self.load_candidate(cid, rid)
            except EvolutionError:
                continue
            out.append(_candidate_summary(cand))
        return out

    def inspect_summary(self, candidate_id, run_id: str | None = None) -> dict:
        cand = self.load_candidate(candidate_id, run_id)
        return _candidate_summary(cand)

    def _chain(self, candidate_id, run_id: str) -> list[str]:
        """``[baseline, ..., candidate_id]`` ancestor chain."""
        chain = []
        seen = set()
        cid = candidate_id
        while cid:
            if cid in seen:
                break
            seen.add(cid)
            chain.append(cid)
            meta = self._load_meta(cid, run_id)
            parent = meta.get("parent_id")
            if not parent or parent == cid:
                break
            cid = str(parent)
        return list(reversed(chain))

    def cumulative_snapshots(self, candidate_id, run_id: str | None = None) -> dict:
        """All changed-file contents from the baseline up to ``candidate_id``."""
        rid = self._resolve_run(run_id)
        snapshots: dict[str, str] = {}
        for cid in self._chain(candidate_id, rid):
            cand = self.load_candidate(cid, rid)
            for rel, content in (cand.get("file_snapshots") or {}).items():
                snapshots[rel] = content
        return snapshots

    def _write_frontier(self, candidate_ids, run_id: str | None = None) -> None:
        rid = self._resolve_run(run_id)
        self._write_json(self._run_dir(rid) / "frontier.json",
                         {"frontier": list(candidate_ids)})


def _candidate_summary(cand: dict) -> dict:
    meta = cand.get("meta") or {}
    scores = cand.get("scores") or {}
    return {
        "candidate_id": cand.get("candidate_id"),
        "parent_id": meta.get("parent_id"),
        "track": meta.get("track"),
        "mechanism": meta.get("mechanism"),
        "status": meta.get("status"),
        "promoted": meta.get("promoted"),
        "changed_files": meta.get("changed_files"),
        "accuracy": _candidate_accuracy(cand),
        "cost": _candidate_cost(cand, "mean_prompt_tokens"),
        "scores": scores,
    }


# ---------------------------------------------------------------------------
# Pareto frontier (accuracy vs. context/token footprint)
# ---------------------------------------------------------------------------

def _score_value(scores: dict, key: str):
    if not isinstance(scores, dict):
        return None
    value = scores.get(key)
    if isinstance(value, dict):
        value = value.get("rate", value.get("score"))
    return value


def _candidate_accuracy(cand: dict) -> float:
    scores = cand.get("scores") if isinstance(cand, dict) else None
    value = _score_value(scores or {}, "pooled_criterion_pass_rate")
    if value is None and isinstance(scores, dict) and scores.get("rows"):
        try:
            from . import scorecard
            value = scorecard.dense_metrics(scores["rows"]).get(
                "pooled_criterion_pass_rate")
        except Exception:
            value = None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return float("-inf")
    return float(value)


def _mean_prompt_tokens(scores: dict) -> float:
    tc = (scores or {}).get("token_costs") or {}
    buckets = tc.get("buckets") or {}
    prompt = sum(int(buckets.get(k, 0) or 0)
                 for k in ("input", "cache_hit", "cache_write"))
    per_task = tc.get("per_task") or []
    n = len(per_task) or 1
    return prompt / n


def _candidate_cost(cand: dict, cost_key: str) -> float:
    scores = cand.get("scores") if isinstance(cand, dict) else None
    if isinstance(scores, dict):
        direct = _score_value(scores, cost_key)
        if isinstance(direct, (int, float)) and not isinstance(direct, bool):
            return float(direct)
        if cost_key == "mean_prompt_tokens" and scores.get("token_costs"):
            return _mean_prompt_tokens(scores)
    return float("inf")


def compute_pareto_frontier(candidates, *,
                            accuracy_key: str = "pooled_criterion_pass_rate",
                            cost_key: str = "mean_prompt_tokens") -> list[dict]:
    """The exact non-dominated set maximizing accuracy while minimizing cost.

    A candidate is dominated when another has ``accuracy >=`` its accuracy and
    ``cost <=`` its cost with at least one strict inequality, so a
    smaller-context candidate with equal/better accuracy is preserved on the
    frontier alongside the highest-accuracy candidates.
    """
    scored = []
    for cand in candidates or []:
        if not isinstance(cand, dict):
            continue
        acc = _candidate_accuracy(cand)
        if accuracy_key != "pooled_criterion_pass_rate":
            direct = _score_value(cand.get("scores") or {}, accuracy_key)
            if isinstance(direct, (int, float)) and not isinstance(direct, bool):
                acc = float(direct)
        cost = _candidate_cost(cand, cost_key)
        scored.append((acc, cost, cand))
    frontier: list[dict] = []
    for i, (ai, ci, ci_cand) in enumerate(scored):
        dominated = False
        for j, (aj, cj, _cj_cand) in enumerate(scored):
            if i == j:
                continue
            if aj >= ai and cj <= ci and (aj > ai or cj < ci):
                dominated = True
                break
        if not dominated:
            frontier.append(ci_cand)
    return frontier


# ---------------------------------------------------------------------------
# Isolated workspaces (git worktree, or a temp copy in non-git fixtures)
# ---------------------------------------------------------------------------

def _in_git_repo(root: Path) -> bool:
    try:
        from . import worktree
        worktree._root(root)
        return True
    except Exception:
        return False


def _isolated_workspace(root: Path, use_worktree: bool):
    """Return ``(workspace_path, cleanup_callable)``.

    Uses a real git worktree when in a git repo (and ``use_worktree``); falls
    back to a temporary copy of the tree otherwise (e.g. ``tmp_path`` test
    fixtures). The caller MUST invoke ``cleanup`` in a ``finally:`` block.
    """
    root = Path(root)
    if use_worktree and _in_git_repo(root):
        from . import worktree
        name = f"evolve-{os.getpid()}-{uuid4().hex[:6]}"
        path = worktree.create(root, name, dirty_policy="ignore")

        def cleanup() -> None:
            try:
                worktree.remove(root, name, force=True)
            except (OSError, ValueError):
                pass
        return path, cleanup

    tmp = Path(tempfile.mkdtemp(prefix="pedacito-evolve-"))
    ws = tmp / "ws"
    shutil.copytree(
        root, ws,
        ignore=shutil.ignore_patterns(".git", ".pedacito", "__pycache__",
                                      ".venv", "venv", "node_modules"))

    def cleanup() -> None:
        shutil.rmtree(tmp, ignore_errors=True)
    return ws, cleanup


def _write_snapshots(ws: Path, snapshots: dict) -> None:
    from . import fileio
    for rel, content in (snapshots or {}).items():
        norm = _normalize_rel(rel)
        if norm is None:
            continue
        target = ws / norm
        target.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(target, content.encode("utf-8"))


def _unified_diff(parent_snapshots: dict, changed: dict) -> str:
    chunks = []
    for rel in sorted(changed):
        old = parent_snapshots.get(rel, "")
        new = changed[rel]
        diff = difflib.unified_diff(
            old.splitlines(), new.splitlines(),
            fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm="")
        chunk = "\n".join(diff)
        if chunk:
            chunks.append(chunk)
    return "\n".join(chunks) + ("\n" if chunks else "")


# ---------------------------------------------------------------------------
# Offline-safe built-in proposer and evaluators
# ---------------------------------------------------------------------------

_DEFAULT_MECHANISMS = (
    "prompt-wording", "threshold-tuning", "ranking-weights",
    "retrieval-order", "fold-point", "hint-strength",
)


def _default_proposer(worktree_path: Path, parent: dict, *, rng, iteration):
    """Deterministic offline proposer: one small, safe edit to one track file.

    The edit appends a single marker comment (or creates a minimal stub when the
    file is absent), which keeps the proposal inspectable and side-effect free
    while exercising the full copy-and-adapt loop. Production callers supply a
    model-backed proposer instead.
    """
    track = (parent or {}).get("track") or "retrieval"
    targets = _TRACK_TARGETS.get(track, _TRACK_TARGETS["retrieval"])
    rel = targets[iteration % len(targets)]
    mechanism = _DEFAULT_MECHANISMS[iteration % len(_DEFAULT_MECHANISMS)]
    path = worktree_path / rel
    old = path.read_text(encoding="utf-8", errors="replace") if path.is_file() \
        else ""
    marker = f"# evolve-{iteration}: {mechanism} (offline candidate)"
    new = old.rstrip("\n") + "\n" + marker + "\n" if old.strip() \
        else marker + "\n"
    return {"mechanism": mechanism, "changed_files": {rel: new}}


def _synthetic_rows(rng, changed: dict, track: str) -> list[dict]:
    """A tiny deterministic task rubric for the offline evaluator."""
    ids = ("ret-1", "ret-2", "rank-1", "fold-1") if track == "retrieval" \
        else ("prompt-1", "verify-1", "tool-1", "rank-1")
    rows = []
    for i, tid in enumerate(ids):
        n_crit = 2 + i % 3
        criteria = []
        for c in range(n_crit):
            criteria.append({
                "name": f"{tid}.c{c + 1}",
                "passed": rng.random() < 0.72,
                "weight": 1.0,
            })
        prompt = 180 + int(rng.random() * 80)
        rows.append({
            "id": tid,
            "criteria": criteria,
            "passed": all(c["passed"] for c in criteria),
            "prompt_tokens": prompt,
            "completion_tokens": 40 + int(rng.random() * 60),
            "reasoning_tokens": 20 + int(rng.random() * 30),
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "seconds": 1.0 + rng.random() * 2.0,
            "material_hallucinations": 0,
            "minor_hallucinations": 0,
        })
    return rows


def _synthetic_transfer_matrix(rng, dense: dict) -> dict:
    from . import benchmarks
    profiles = {}
    for name in ("4b-9b", "24b-32b-moe", "hosted-frontier"):
        jitter = 0.95 + 0.10 * rng.random()
        profiles[name] = {
            "pooled_criterion_pass_rate":
                round(float(dense.get("pooled_criterion_pass_rate", 0)) * jitter, 4),
            "all_pass_rate":
                round(float(dense.get("all_pass_rate", 0)) * jitter, 4),
        }
    return benchmarks.build_transfer_matrix(profiles)


def _offline_evaluator(worktree_path: Path, candidate_meta: dict, *, track: str):
    """The offline-safe default evaluator (never calls a model).

    Verifies each changed file parses as Python, records ``llm_calls = 0``
    (the zero-extra-call guarantee for the retrieval track), and returns an
    Eval Harness v3 ``scores.json``-shaped dict: dense metrics, 5-bucket token
    costs, reliability bars and a transfer matrix (retrieval) or a thinking
    ablation (harness).
    """
    from . import scorecard
    changed = (candidate_meta or {}).get("changed_files") or {}
    mechanism = (candidate_meta or {}).get("mechanism") or "offline"

    # Zero-extra-call proof + syntax sanity for every touched file.
    syntax_errors = []
    for rel, content in changed.items():
        try:
            compile(str(content), rel, "exec")
        except SyntaxError as exc:
            syntax_errors.append(f"{rel}:{exc.lineno}: {exc.msg}")

    seed = _stable_seed(track, mechanism, *sorted(
        f"{k}={v}" for k, v in changed.items()))
    rng = random.Random(seed)
    rows = _synthetic_rows(rng, changed, track)
    if syntax_errors:
        for row in rows:
            for c in row["criteria"]:
                c["passed"] = False
            row["passed"] = False

    dense = scorecard.dense_metrics(rows)
    scores = dict(dense)
    scores.update({
        "token_costs": scorecard.aggregate_token_costs(rows),
        "reliability": scorecard.reliability_metrics(rows),
        "llm_calls": 0,
        "zero_extra_calls": True,
        "syntax_errors": syntax_errors,
        "evaluator": "offline_deterministic",
        "rows": rows,
    })
    if track == "retrieval":
        scores["transfer_matrix"] = _synthetic_transfer_matrix(rng, dense)
    else:
        from . import benchmarks
        scores["thinking_ablation"] = benchmarks.build_thinking_ablation(
            scores, scores)
    return scores


def retrieval_evaluator(worktree_path: Path, candidate_meta: dict) -> dict:
    """The zero-extra-call retrieval-track evaluator (pure Python, no LLM)."""
    return _offline_evaluator(worktree_path, candidate_meta, track="retrieval")


def harness_evaluator(worktree_path: Path, candidate_meta: dict) -> dict:
    """The general harness-track offline evaluator."""
    return _offline_evaluator(worktree_path, candidate_meta, track="harness")


def _track_evaluator(track: str):
    return harness_evaluator if track == "harness" else retrieval_evaluator


# ---------------------------------------------------------------------------
# Proposal + evaluation loop primitives
# ---------------------------------------------------------------------------

def _material_hallucination(scores: dict) -> bool:
    all_pass = _score_value(scores or {}, "all_pass_rate")
    gated = _score_value(scores or {}, "hallucination_gated_all_pass_rate")
    if (isinstance(all_pass, (int, float)) and not isinstance(all_pass, bool)
            and isinstance(gated, (int, float)) and not isinstance(gated, bool)):
        return float(gated) + 1e-9 < float(all_pass)
    return False


def _transfer_blocked(scores: dict) -> bool:
    tm = (scores or {}).get("transfer_matrix") or {}
    return bool(isinstance(tm, dict) and tm.get("transfers_cleanly") is False)


def propose_and_evaluate(root, parent: dict, cfg: EvolutionConfig, archive,
                         *, evaluate_fn=None, propose_fn=None, iteration=0,
                         rng: random.Random | None = None) -> dict:
    """Copy the frontier parent into an isolated workspace, propose and evaluate
    one mechanism, and archive the candidate (or rejection).

    Returns a candidate dict (``load_candidate`` shape) whose ``meta.status``
    is ``promoted``, ``evaluated``, ``rejected_security``, ``rejected_track``,
    ``rejected_mechanism``, ``rejected_hallucination`` or ``rejected_transfer``.
    The workspace is always cleaned up in ``finally:`` and ``root`` is never
    mutated during evaluation.
    """
    from . import fileio, scorecard

    cfg = cfg.validate()
    rng = rng or random.Random(cfg.seed + int(iteration))
    evaluate_fn = evaluate_fn or _track_evaluator(cfg.track)
    propose_fn = propose_fn or _default_proposer
    track = str(parent.get("track") or cfg.track)
    parent_id = str(parent.get("candidate_id") or "baseline")
    parent_scores = parent.get("scores") or {}

    def reject(status: str, reason: str, *, mechanism="", changed=None,
               comparison=None):
        archive.record_candidate(
            _new_candidate_id(iteration), parent_id=parent_id,
            mechanism=mechanism, changed_files=list(changed or {}),
            diff_text="", file_snapshots={},
            scores=parent_scores, status=status, promoted=False,
            comparison=comparison)
        return None

    ws, cleanup = _isolated_workspace(root, cfg.use_worktree)
    try:
        # Reconstruct the parent's state into the isolated workspace.
        parent_snapshots = archive.cumulative_snapshots(parent_id)
        _write_snapshots(ws, parent_snapshots)

        proposal = propose_fn(ws, parent, rng=rng, iteration=iteration)
        if not isinstance(proposal, dict):
            proposal = {}
        mechanism = str(proposal.get("mechanism") or "offline")
        changed = dict(proposal.get("changed_files") or {})

        # One-mechanism discipline + security/track verification on EVERY file.
        if not changed:
            reject("rejected_mechanism", "empty proposal", mechanism=mechanism)
            return None
        if len(changed) > cfg.max_files:
            reject("rejected_mechanism",
                   f"proposal touches {len(changed)} files (max {cfg.max_files})",
                   mechanism=mechanism, changed=changed)
            return None
        for rel in changed:
            allowed, reason = is_evolution_allowed_path(rel)
            if not allowed:
                reject("rejected_security", reason, mechanism=mechanism,
                       changed=changed)
                return None
            on_track, treason = is_track_path(track, rel)
            if not on_track:
                reject("rejected_track", treason, mechanism=mechanism,
                       changed=changed)
                return None

        # Apply the one-mechanism change into the isolated workspace only.
        for rel, content in changed.items():
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            fileio.write_bytes(target, str(content).encode("utf-8"))

        candidate_meta = {"mechanism": mechanism, "track": track,
                          "changed_files": changed}
        scores = evaluate_fn(ws, candidate_meta) or {}
        if not isinstance(scores, dict):
            scores = {}

        diff_text = _unified_diff(parent_snapshots, changed)
        comparison = scorecard.compare_scorecards(
            parent_scores, scores, min_delta=cfg.min_delta, metric=cfg.metric)

        hallucination_blocked = _material_hallucination(scores)
        transfer_blocked = _transfer_blocked(scores)

        if hallucination_blocked:
            status = "rejected_hallucination"
        elif transfer_blocked:
            status = "rejected_transfer"
        elif not comparison.get("promoted"):
            status = "evaluated"
        else:
            status = "promoted"
        promoted = status == "promoted"

        candidate_id = _new_candidate_id(iteration)
        archive.record_candidate(
            candidate_id, parent_id=parent_id, mechanism=mechanism,
            changed_files=list(changed), diff_text=diff_text,
            file_snapshots=changed, scores=scores, status=status,
            promoted=promoted, comparison=comparison,
            traces=_trace_dict(mechanism, scores, comparison, status))
        return archive.load_candidate(candidate_id)
    finally:
        cleanup()


def _new_candidate_id(iteration) -> str:
    return f"cand-{int(iteration):03d}-{uuid4().hex[:8]}"


def _trace_dict(mechanism, scores, comparison, status) -> dict:
    return {
        "proposal.txt": f"mechanism: {mechanism}\nstatus: {status}\n",
        "evaluation.json": json.dumps(
            {"mechanism": mechanism, "status": status,
             "comparison": comparison,
             "pooled_criterion_pass_rate":
                 _score_value(scores, "pooled_criterion_pass_rate"),
             "llm_calls": scores.get("llm_calls", 0)},
            indent=2, ensure_ascii=False),
    }


def _sample_parents(frontier: list[dict], population_size: int,
                    rng: random.Random) -> list[dict]:
    if not frontier:
        return []
    if population_size <= 1:
        best = max(frontier, key=lambda c: (
            _candidate_accuracy(c), -_candidate_cost(c, "mean_prompt_tokens")))
        return [best]
    n = min(int(population_size), len(frontier))
    return rng.sample(list(frontier), n)


def run_evolution(root, *, cfg: EvolutionConfig | None = None,
                  evaluate_fn=None, propose_fn=None, baseline_scores=None,
                  archive: EvolutionArchive | None = None, dry_run: bool = False,
                  log=None) -> dict:
    """Run the one-mechanism copy-and-adapt loop and return its summary.

    The loop starts from the baseline (the live root, or ``baseline_scores``
    when supplied), samples parents across the Pareto frontier (diverse search
    when ``population_size > 1``), and promotes only candidates that clear the
    ``min_delta`` gate without hallucination or transfer regression.
    """
    cfg = (cfg or EvolutionConfig()).validate()
    evaluate_fn = evaluate_fn or _track_evaluator(cfg.track)
    propose_fn = propose_fn or _default_proposer
    rng = random.Random(cfg.seed)

    if archive is None:
        if dry_run:
            archive = EvolutionArchive(
                Path(tempfile.mkdtemp(prefix="pedacito-evolve-dry-")))
        else:
            archive = EvolutionArchive(root)

    def emit(msg: str) -> None:
        if log is not None:
            try:
                log(msg)
            except Exception:
                pass

    if baseline_scores is None:
        ws, cleanup = _isolated_workspace(root, cfg.use_worktree)
        try:
            baseline_scores = evaluate_fn(
                ws, {"mechanism": "baseline", "track": cfg.track,
                     "changed_files": {}})
        finally:
            cleanup()

    run_id = archive.init_run(cfg.track, baseline_scores or {}, config=cfg)
    baseline = archive.load_candidate("baseline")
    pool = [baseline]
    for iteration in range(int(cfg.max_iterations)):
        frontier = compute_pareto_frontier(pool)
        parents = _sample_parents(frontier, cfg.population_size, rng)
        for parent in parents:
            candidate = propose_and_evaluate(
                root, parent, cfg, archive, evaluate_fn=evaluate_fn,
                propose_fn=propose_fn, iteration=iteration, rng=rng)
            if candidate is None:
                continue
            pool.append(candidate)
            status = candidate["meta"].get("status")
            emit(f"evolve [{run_id}] iter {iteration}: "
                 f"{candidate['candidate_id']} {status}")
        frontier = compute_pareto_frontier(pool)
        archive._write_frontier([c["candidate_id"] for c in frontier])

    frontier = compute_pareto_frontier(pool)
    archive._write_frontier([c["candidate_id"] for c in frontier])
    return {
        "run_id": run_id,
        "track": cfg.track,
        "candidates": [c["candidate_id"] for c in archive.list_candidates()],
        "frontier": [_candidate_summary(c) for c in frontier],
        "baseline": _candidate_summary(baseline),
        "archive_root": str(archive.base),
    }


# ---------------------------------------------------------------------------
# Explicit promotion into the live root
# ---------------------------------------------------------------------------

def promote_candidate(root, run_id, candidate_id, *, dry_run: bool = True) -> dict:
    """Preview (default) or apply a promoted candidate's patch to ``root``.

    R12-NEW-03: enforces the promotion gate before any write -- the candidate
    must have ``meta.promoted is True`` / ``status == "promoted"`` and a
    comparison that cleared ``min_delta`` with no hallucination block or
    negative delta. A rejected/evaluated candidate, a missing candidate id,
    or a malformed archive returns ``ok=False`` with an actionable reason
    instead of raising a traceback.

    Re-verifies ``is_evolution_allowed_path`` on every cumulative changed file
    before writing, and writes only through atomic ``fileio.write_bytes``.
    """
    from . import fileio
    archive = EvolutionArchive(root, run_id=run_id)
    try:
        cand = archive.load_candidate(candidate_id, run_id)
        snapshots = archive.cumulative_snapshots(candidate_id, run_id)
    except EvolutionError as exc:
        return {"ok": False, "candidate_id": candidate_id,
                "dry_run": dry_run,
                "reason": (f"candidate {candidate_id!r} not found or "
                           f"unreadable in run {run_id!r}: {exc}")}
    meta = cand.get("meta") or {}
    status = str(meta.get("status") or "")
    comparison = meta.get("comparison")
    comparison = comparison if isinstance(comparison, dict) else {}
    reason = ""
    if meta.get("promoted") is not True:
        detail = str(comparison.get("reason") or "").strip()
        reason = (f"candidate {candidate_id!r} was not promoted "
                  f"(status={status or 'unknown'})")
        if detail:
            reason += f": {detail}"
    elif status and status != "promoted":
        reason = (f"candidate {candidate_id!r} has status {status!r}, not "
                  "'promoted'")
    elif comparison.get("hallucination_blocked"):
        reason = ("candidate was blocked by the hallucination-gated "
                  "all-pass regression gate")
    elif comparison.get("promoted") is False:
        reason = (f"candidate comparison did not clear the promotion gate: "
                  f"{comparison.get('reason') or 'promoted=false'}")
    else:
        delta = comparison.get("delta")
        min_delta = comparison.get("min_delta")
        if isinstance(delta, (int, float)) and not isinstance(delta, bool) \
                and delta < 0:
            reason = (f"candidate has negative metric delta {delta:.4f} "
                      "(refusing promotion)")
        elif isinstance(delta, (int, float)) \
                and not isinstance(delta, bool) \
                and isinstance(min_delta, (int, float)) \
                and not isinstance(min_delta, bool) \
                and delta + 1e-9 < min_delta:
            reason = (f"candidate delta {delta:.4f} is below min_delta "
                      f"{min_delta:.4f} (refusing promotion)")
    if reason:
        return {"ok": False, "candidate_id": candidate_id,
                "dry_run": dry_run, "status": status,
                "reason": reason,
                "changed_files": sorted(snapshots)}
    diff = _unified_diff({}, snapshots)

    for rel in snapshots:
        allowed, reason = is_evolution_allowed_path(rel)
        if not allowed:
            return {"ok": False, "candidate_id": candidate_id,
                    "dry_run": dry_run, "reason": reason,
                    "changed_files": sorted(snapshots)}

    if dry_run:
        return {"ok": True, "dry_run": True, "candidate_id": candidate_id,
                "changed_files": sorted(snapshots), "diff": diff}

    applied = []
    for rel, content in snapshots.items():
        target = Path(root).expanduser() / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(target, str(content).encode("utf-8"))
        applied.append(rel)
    return {"ok": True, "dry_run": False, "candidate_id": candidate_id,
            "changed_files": applied, "diff": diff}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_run_summary(result: dict) -> str:
    lines = [
        f"evolve run {result.get('run_id')} (track: {result.get('track')})",
        f"archive: {result.get('archive_root')}",
        "",
        "Pareto frontier (accuracy vs. mean prompt tokens):",
    ]
    for c in result.get("frontier") or []:
        acc = c.get("accuracy")
        acc_txt = f"{acc:.3f}" if isinstance(acc, (int, float)) else "n/a"
        cost = c.get("cost")
        cost_txt = f"{cost:.1f}" if isinstance(cost, (int, float)) else "n/a"
        lines.append(
            f"  {c.get('candidate_id'):<20} {c.get('mechanism'):<16} "
            f"{c.get('status'):<12} acc={acc_txt} tokens={cost_txt}")
    return "\n".join(lines)
