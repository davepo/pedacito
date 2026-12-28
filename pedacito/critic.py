"""Opt-in bounded read-only Independent Critic pass (WP-9901B).

The critic is a *fresh-context* second-opinion audit of a proposed diff against
the stated requirements and the test/lint evidence.  It never reuses the
worker transcript, never exposes any mutating tool, never writes the project
tree, and never imports edit/write helpers.

Public API
----------
``is_non_trivial_task(task, diff, changed_files=None) -> bool``
    Deterministic gate: docs-only, empty or no-op diffs are trivial and skip
    the critic with zero model calls.

``run_critic(root=None, cfg=None, *, task="", requirements=None, diff="",
test_evidence=None, lint_evidence=None, baseline=None, client=None,
worker_client=None, model_runner=None, profile=None, skip_trivial=True,
emit_receipt=True, **kwargs) -> dict``
    Returns a deterministic structured dict::

        {
          "verdict": "pass" | "fail",
          "gaps": [{"requirement", "detail", "severity"}, ...],
          "cost_usd": float,
          "tokens": int,
          "accuracy_delta": float,
          "cost_delta": float,
          "findings": [...],
          "read_only": True,
          "file_writes": int,
          "reviewer_profile": str,
          "skipped": bool,
          "reason": str,
        }

Deterministic delta definitions
-------------------------------
``accuracy_delta``
    ``current_accuracy - baseline_accuracy`` where ``current_accuracy`` is
    ``1.0`` for a passing verdict and ``0.0`` for a failing verdict and
    ``baseline_accuracy`` comes from ``baseline["accuracy"]``, else
    ``baseline["passed"]`` / ``baseline["tests_ok"]`` / ``baseline["ok"]``
    (1.0/0.0), else ``baseline["verdict"]`` (pass=1.0), else ``None`` (delta 0).
``cost_delta``
    ``cost_usd - baseline_cost_usd`` where ``baseline_cost_usd`` is
    ``baseline["cost_usd"]`` or ``baseline["cost"]`` (delta 0 without one).
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "run_critic",
    "is_non_trivial_task",
    "heuristic_gaps",
    "parse_critic_output",
    "LLMClient",
]

# Lazy/optional seam for profile lookup; tests may monkeypatch this symbol.
LLMClient = None

_DOC_EXTS = {".md", ".rst", ".txt", ".adoc"}
_DOC_DIRS = ("docs/", "doc/", "documentation/")
_SKIP_SNAPSHOT_DIRS = {
    ".git", ".pedacito", "node_modules", ".venv", "venv", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
    "site-packages", ".tox",
}
_MAX_DIFF_CHARS = 16000
_MAX_SNAPSHOT_FILES = 6000
_MAX_SNAPSHOT_BYTES = 512_000
_MAX_REQ = 40

_SYSTEM_PROMPT = (
    "You are Pedacito's Independent Critic, a read-only adversarial reviewer. "
    "You run in a fresh context with NO tools, NO filesystem writes and NO "
    "shell. Audit the proposed diff ONLY against the stated requirements and "
    "the supplied test/lint evidence. Do not invent files or commands. "
    "Respond with one strict JSON object and no prose: "
    '{"verdict":"pass"|"fail","gaps":[{"requirement":"...",'
    '"detail":"...","severity":"low"|"medium"|"high"}],"findings":["..."]}. '
    "Return pass only when every requirement is addressed and the evidence is "
    "green; otherwise return fail with one concrete gap per unresolved "
    "requirement or failing check."
)

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
    "for", "from", "get", "in", "into", "is", "it", "its", "of", "on", "or",
    "should", "so", "that", "the", "this", "to", "use", "using", "with",
    "without", "must", "needs", "need", "make", "sure", "when", "then",
    "please", "implement", "add", "update", "fix", "change", "support",
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _changed_files_from_diff(diff: str) -> list[str]:
    files: list[str] = []
    for line in str(diff or "").splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"^diff --git a/.+? b/(.+)$", line.rstrip())
            if m:
                files.append(m.group(1).strip())
        elif line.startswith("+++ b/"):
            name = line[len("+++ b/"):].strip()
            if name and name != "/dev/null":
                files.append(name)
        elif line.startswith("rename to "):
            name = line[len("rename to "):].strip()
            if name:
                files.append(name)
    return sorted(dict.fromkeys(f for f in files if f))


def _is_doc_path(path: str) -> bool:
    low = str(path or "").lower().strip()
    if not low:
        return False
    if low.startswith(_DOC_DIRS):
        return True
    ext = Path(low).suffix.lower()
    return ext in _DOC_EXTS or "/docs/" in f"/{low}" or "/doc/" in f"/{low}"


def _meaningful_changed_lines(diff: str) -> list[str]:
    lines: list[str] = []
    for line in str(diff or "").splitlines():
        if line.startswith(("+++", "---", "@@", "diff --git", "index ",
                            "new file", "deleted file", "rename ",
                            "similarity index", "old mode", "new mode")):
            continue
        if line.startswith(("+", "-")):
            body = line[1:].strip()
            if not body:
                continue
            if body.startswith(("#", "//", "/*", "*", "--", "<!--", ";")):
                continue
            lines.append(body)
    return lines


def _normalise_requirements(requirements: Any, task: str = "") -> list[str]:
    raw: list[str] = []
    if isinstance(requirements, dict):
        requirements = requirements.get("requirements") or requirements.get("items")
    if isinstance(requirements, str):
        raw = [requirements]
    elif isinstance(requirements, (list, tuple)):
        for item in requirements:
            if isinstance(item, dict):
                text = item.get("text") or item.get("requirement") or item.get("detail")
                if text:
                    raw.append(str(text))
            elif item:
                raw.append(str(item))
    if not raw and str(task or "").strip():
        text = str(task).strip()
        parts = [p.strip(" -*\t") for p in re.split(r"[\n;]+", text) if p.strip(" -*\t")]
        raw = parts or [text]
    out: list[str] = []
    for item in raw:
        for line in str(item).splitlines():
            clean = line.strip(" -*\t")
            if clean and clean not in out:
                out.append(clean)
        if len(out) >= _MAX_REQ:
            break
    return out[: _MAX_REQ]


def _keywords(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]*", str(text or "").lower())
    out: list[str] = []
    for word in words:
        base = word.strip(".-/")
        if len(base) < 3 or base in _STOPWORDS:
            continue
        if base not in out:
            out.append(base)
    if not out:
        # Short requirements like "add z" still get one meaningful token.
        for word in words:
            base = word.strip(".-/")
            if base and base not in _STOPWORDS and base not in out:
                out.append(base)
    return out


def is_non_trivial_task(task: Any = "", diff: str = "", *,
                        changed_files: Any = None,
                        requirements: Any = None) -> bool:
    """Whether a task/diff warrants the opt-in critic pass.

    Trivial (returns ``False``): empty diff with no changed files, docs-only
    changes, or a tiny no-op (whitespace/comment-only) diff.  A structured
    record dict is also accepted as the first argument.
    """
    if isinstance(task, dict):
        rec = task
        task = rec.get("task") or rec.get("title") or rec.get("issue_ref") or ""
        if not diff:
            diff = rec.get("diff") or rec.get("local_diff") or ""
            impl = rec.get("implementation")
            if not diff and isinstance(impl, dict):
                diff = impl.get("diff") or impl.get("patch") or ""
        if changed_files is None:
            changed_files = rec.get("changed_files") or rec.get("changed")
    files: list[str] = []
    if isinstance(changed_files, str):
        files = [changed_files]
    elif isinstance(changed_files, (list, tuple, set)):
        files = [str(f) for f in changed_files if str(f or "").strip()]
    diff = str(diff or "")
    diff_files = _changed_files_from_diff(diff)
    if diff_files:
        files = sorted(dict.fromkeys(list(files) + list(diff_files)))
    if files and all(_is_doc_path(f) for f in files):
        return False
    if not diff.strip():
        # A code file list without a diff could still be a non-trivial task,
        # but an empty/no diff with no meaningful changed path is skipped.
        if not files:
            return False
        meaningful_files = [f for f in files if not _is_doc_path(f)]
        if not meaningful_files:
            return False
        if not str(task or "").strip():
            return False
        return True
    if not _meaningful_changed_lines(diff):
        return False
    return True


def _evidence_failed(evidence: Any) -> tuple[bool, str]:
    if evidence is None:
        return False, ""
    if isinstance(evidence, bool):
        return (not evidence), ("" if evidence else "evidence is false")
    if isinstance(evidence, dict):
        for key in ("passed", "ok", "tests_ok", "success"):
            if key in evidence and evidence.get(key) is not None:
                try:
                    ok = bool(evidence.get(key))
                except Exception:
                    ok = False
                if not ok:
                    return True, f"{key} is false"
        for key in ("returncode", "exit_code", "code"):
            if key in evidence and evidence.get(key) is not None:
                try:
                    rc = int(evidence.get(key))
                except (TypeError, ValueError):
                    rc = 1
                if rc != 0:
                    return True, f"{key}={rc}"
        for key in ("status", "state", "classification", "conclusion",
                    "result", "verdict"):
            val = str(evidence.get(key) or "").strip().lower()
            if val in ("failed", "failure", "error", "errored", "red",
                       "fail", "failing", "code_failure"):
                return True, f"{key}={val}"
            if val in ("passed", "pass", "success", "succeeded", "ok",
                       "green", "passed"):
                if not evidence.get("output") and not evidence.get("log"):
                    continue
        text = _evidence_text(evidence)
    elif isinstance(evidence, (list, tuple)):
        for item in evidence:
            failed, why = _evidence_failed(item)
            if failed:
                return True, why
        return False, ""
    else:
        text = str(evidence)
    if not text:
        return False, ""
    low = text.lower()
    if re.search(r"\b0\s+failed\b|\bno\s+failures?\b|\bno\s+errors?\b", low):
        return False, ""
    if re.search(r"\bfailed\b|\bfailure\b|\berror\b|\btraceback\b|"
                 r"assertionerror|exit\s+code\s+[1-9]\d*|npm\s+err!|"
                 r"\bexception\b", low):
        return True, "evidence reports a failure"
    return False, ""


def _evidence_text(evidence: Any) -> str:
    if evidence is None:
        return ""
    if isinstance(evidence, str):
        return evidence
    if isinstance(evidence, dict):
        parts = []
        for key in ("output", "stdout", "stderr", "text", "log", "message",
                    "detail"):
            if evidence.get(key):
                parts.append(str(evidence.get(key)))
        if parts:
            return "\n".join(parts)
        try:
            return json.dumps(evidence, default=str)
        except Exception:
            return str(evidence)
    if isinstance(evidence, (list, tuple)):
        return "\n".join(_evidence_text(x) for x in evidence)
    return str(evidence)


def heuristic_gaps(*, requirements: Any = None, diff: str = "",
                   test_evidence: Any = None, lint_evidence: Any = None,
                   task: str = "") -> list[dict[str, str]]:
    """Deterministic fallback: requirement coverage + test/lint evidence."""
    gaps: list[dict[str, str]] = []
    diff_low = str(diff or "").lower()
    for req in _normalise_requirements(requirements, task):
        kws = _keywords(req)
        if not kws:
            continue
        missing = [kw for kw in kws if kw not in diff_low]
        # A requirement is flagged when none of its significant keywords
        # appear in the proposed diff.
        if len(missing) == len(kws):
            gaps.append({
                "requirement": req,
                "detail": ("requirement keywords not found in proposed diff: "
                           + ", ".join(kws[:8])),
                "severity": "medium",
            })
        else:
            # Explicit file paths named by the requirement must appear.
            paths = re.findall(r"[\w./-]+\.[A-Za-z0-9]{1,8}", req)
            for rel in paths:
                if rel.lower() not in diff_low:
                    gaps.append({
                        "requirement": req,
                        "detail": f"required file not present in diff: {rel}",
                        "severity": "medium",
                    })
                    break
    failed, why = _evidence_failed(test_evidence)
    if failed:
        gaps.append({
            "requirement": "tests and verification must pass",
            "detail": f"test evidence indicates failure ({why})",
            "severity": "high",
        })
    lint_failed, lint_why = _evidence_failed(lint_evidence)
    if lint_failed:
        gaps.append({
            "requirement": "lint/typecheck must pass",
            "detail": f"lint evidence indicates failure ({lint_why})",
            "severity": "medium",
        })
    return gaps


def _extract_json_object(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    # Strip markdown code fences.
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    candidates = [raw]
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw[start:end + 1])
    for cand in candidates:
        try:
            value = json.loads(cand)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def parse_critic_output(text: Any) -> dict[str, Any] | None:
    """Parse model output into a normalised critic verdict, or ``None``."""
    data: Any = text
    if isinstance(data, dict):
        if "verdict" not in data and any(
                k in data for k in ("reply", "content", "text", "message",
                                    "output", "answer")):
            for key in ("reply", "content", "text", "message", "output",
                        "answer"):
                if data.get(key) is not None:
                    data = data[key]
                    break
            else:
                return None
        if isinstance(data, dict):
            # unwrap nested json/reply dict
            if "verdict" not in data:
                for key in ("reply", "content", "text", "result"):
                    if isinstance(data.get(key), (str, dict)):
                        nested = parse_critic_output(data.get(key))
                        if nested is not None:
                            return nested
                return None
            verdict = str(data.get("verdict") or "").strip().lower()
            if verdict not in ("pass", "fail"):
                return None
            gaps = data.get("gaps") or []
            if not isinstance(gaps, list):
                gaps = [gaps]
            norm_gaps: list[dict[str, str]] = []
            for gap in gaps:
                if isinstance(gap, dict):
                    req = str(gap.get("requirement") or gap.get("requirement_id")
                              or "").strip()
                    detail = str(gap.get("detail") or gap.get("message")
                                 or gap.get("description") or "").strip()
                    sev = str(gap.get("severity") or "medium").strip().lower()
                    if sev not in ("low", "medium", "high", "critical"):
                        sev = "medium"
                    norm_gaps.append({"requirement": req, "detail": detail,
                                      "severity": sev})
                elif gap:
                    norm_gaps.append({"requirement": "",
                                      "detail": str(gap),
                                      "severity": "medium"})
            findings = data.get("findings") or []
            if not isinstance(findings, list):
                findings = [findings]
            return {
                "verdict": verdict,
                "gaps": norm_gaps,
                "findings": [str(f) for f in findings if f is not None],
                "cost_usd": data.get("cost_usd", data.get("cost")),
                "tokens": data.get("tokens"),
                "prompt_tokens": data.get("prompt_tokens"),
                "completion_tokens": data.get("completion_tokens"),
            }
    if data is None:
        return None
    obj = _extract_json_object(str(data))
    if obj is None:
        return None
    return parse_critic_output(obj)


def _snapshot_files(root: Path) -> dict[str, tuple[int, int, str]]:
    """Read-only snapshot of project files (excludes .pedacito/.git/caches)."""
    out: dict[str, tuple[int, int, str]] = {}
    if not root.is_dir():
        return out
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_SNAPSHOT_DIRS]
        for name in filenames:
            if count >= _MAX_SNAPSHOT_FILES:
                return out
            p = Path(dirpath) / name
            try:
                rel = p.relative_to(root).as_posix()
                st = p.stat()
                if st.st_size <= _MAX_SNAPSHOT_BYTES:
                    try:
                        digest = hashlib.sha256(p.read_bytes()).hexdigest()
                    except OSError:
                        digest = ""
                else:
                    digest = ""
                out[rel] = (int(st.st_size), int(st.st_mtime_ns), digest)
            except (OSError, ValueError):
                continue
            count += 1
    return out


def _snapshot_diff(before: dict, after: dict) -> list[str]:
    changed: list[str] = []
    for rel in sorted(set(before) | set(after)):
        if before.get(rel) != after.get(rel):
            changed.append(rel)
    return changed


def _resolve_critic_args(args: tuple, kwargs: dict) -> tuple[Path, Any, dict]:
    kws = dict(kwargs)
    root = kws.pop("root", None)
    cfg = kws.pop("cfg", kws.pop("config", None))
    rest = list(args)
    # Prefer explicit types: Config-like object vs path-like root.
    remaining: list[Any] = []
    for item in rest:
        is_cfg = (hasattr(item, "critic_pass") or hasattr(item, "roles")
                  or hasattr(item, "base_url") or hasattr(item, "model"))
        if is_cfg and cfg is None:
            cfg = item
        elif isinstance(item, (Path, str, os.PathLike)) and root is None:
            root = item
        else:
            remaining.append(item)
    # Positional task/diff after root/cfg if provided.
    if remaining:
        if "task" not in kws or not kws.get("task"):
            kws["task"] = remaining.pop(0)
    if remaining:
        if not kws.get("diff"):
            kws["diff"] = remaining.pop(0)
    root_path = Path(root).expanduser().resolve() if root is not None else Path.cwd()
    return root_path, cfg, kws


def _resolve_reviewer_client(cfg: Any, worker_client: Any,
                             profile: str) -> tuple[Any, str]:
    """Resolve the optional distinct reviewer profile via roles/profile lookup."""
    if cfg is None:
        return worker_client, str(profile or "")
    roles_cfg = getattr(cfg, "roles", None) or {}
    if not isinstance(roles_cfg, dict):
        roles_cfg = {}
    explicit = str(profile or getattr(cfg, "critic_profile", "") or "").strip()
    role_name = ""
    if explicit:
        role_name = "critic"
    elif roles_cfg.get("critic"):
        role_name = "critic"
        explicit = str(roles_cfg.get("critic"))
    elif roles_cfg.get("reviewer"):
        role_name = "reviewer"
        explicit = str(roles_cfg.get("reviewer"))
    if not explicit:
        return worker_client, ""
    try:
        from . import roles as roles_mod
    except Exception:
        return worker_client, explicit
    try:
        if worker_client is not None:
            if role_name and roles_cfg.get(role_name) == explicit:
                client = roles_mod.client_for(cfg, role_name, worker_client)
            else:
                clone = copy.copy(cfg)
                clone.roles = {**roles_cfg, "critic": explicit}
                client = roles_mod.client_for(clone, "critic", worker_client)
            return client, explicit
        # Profile lookup without a worker client: derive the profile config and
        # construct a client (read-only config copy). Patched in tests through
        # `_make_llm_client`.
        if explicit in (getattr(cfg, "profiles", None) or {}):
            derived = roles_mod.derive_config(cfg, explicit)
            if derived is not None:
                try:
                    derived.allow_write = False
                    derived.allow_shell = False
                    derived.permission_mode = "plan"
                except Exception:
                    pass
                return _make_llm_client(derived), explicit
        client = roles_mod.client_for(cfg, role_name or "critic", worker_client)
        return client, explicit
    except Exception:
        return worker_client, explicit


def _make_llm_client(cfg: Any) -> Any:
    cls = LLMClient
    if cls is None:
        from .llm import LLMClient as cls
    return cls(cfg)


def _snapshot_stats(client: Any) -> dict[str, float]:
    st = getattr(client, "stats", None)
    if not isinstance(st, dict):
        return {}
    out: dict[str, float] = {}
    for key, val in st.items():
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out[key] = float(val)
    return out


def _delta_stats(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    if not before and not after:
        return {}
    out: dict[str, float] = {}
    for key in set(before) | set(after):
        out[key] = float(after.get(key, 0.0) - before.get(key, 0.0))
    return out


def _call_model(model_runner: Callable | None, client: Any,
                messages: list[dict[str, str]], *, cfg: Any, root: Path,
                max_tokens: int = 1200) -> tuple[Any, dict[str, Any]]:
    """Invoke exactly one bounded model turn with only system+user messages."""
    meta: dict[str, Any] = {}
    if callable(model_runner):
        try:
            sig = inspect.signature(model_runner)
            params = list(sig.parameters.values())
            names = set(sig.parameters)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            kwargs: dict[str, Any] = {}
            if "messages" in names or has_var_kw:
                kwargs["messages"] = messages
            if "cfg" in names or "config" in names or has_var_kw:
                if "cfg" in names:
                    kwargs["cfg"] = cfg
                elif "config" in names:
                    kwargs["config"] = cfg
            if "root" in names or has_var_kw:
                kwargs["root"] = root
            if "max_tokens" in names:
                kwargs["max_tokens"] = max_tokens
            if names and not has_var_kw and not has_var_pos and "messages" not in names:
                # Single positional signature: pass messages.
                result = model_runner(messages)
            elif kwargs:
                result = model_runner(**kwargs)
            elif has_var_pos or not params:
                result = model_runner(messages)
            else:
                result = model_runner(messages)
        except TypeError:
            result = model_runner(messages)
        if isinstance(result, dict):
            for key in ("cost_usd", "cost", "tokens", "prompt_tokens",
                        "completion_tokens", "total_tokens", "usage"):
                if key in result:
                    meta[key] = result[key]
        return result, meta
    if client is not None:
        chat = getattr(client, "chat", None)
        if callable(chat):
            try:
                reply = chat(messages, max_tokens, stream=False)
            except TypeError:
                try:
                    reply = chat(messages, max_tokens=max_tokens)
                except TypeError:
                    reply = chat(messages)
            return reply, meta
        for name in ("complete", "generate", "ask"):
            fn = getattr(client, name, None)
            if callable(fn):
                try:
                    reply = fn(messages, max_tokens=max_tokens)
                except TypeError:
                    reply = fn(messages)
                return reply, meta
    return None, meta


def _extract_reply(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        if "verdict" in result:
            return json.dumps(result)
        for key in ("reply", "content", "text", "message", "output",
                    "answer", "completion"):
            val = result.get(key)
            if val is not None:
                return _extract_reply(val)
        return json.dumps(result, default=str)
    for attr in ("reply", "content", "text", "message", "output"):
        val = getattr(result, attr, None)
        if val is not None:
            return str(val)
    return str(result)


def _coerce_tokens(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, dict):
        total = 0
        for key in ("total_tokens", "tokens"):
            if value.get(key) is not None:
                try:
                    total = max(total, int(value.get(key)))
                except (TypeError, ValueError):
                    pass
        if not total:
            try:
                total = int(value.get("prompt_tokens", 0) or 0) + int(
                    value.get("completion_tokens", 0) or 0)
            except (TypeError, ValueError):
                total = 0
        return total
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _baseline_accuracy(baseline: Any) -> float | None:
    if not isinstance(baseline, dict):
        return None
    if baseline.get("accuracy") is not None:
        try:
            return float(baseline.get("accuracy"))
        except (TypeError, ValueError):
            pass
    for key in ("passed", "tests_ok", "ok"):
        if key in baseline and baseline.get(key) is not None:
            return 1.0 if bool(baseline.get(key)) else 0.0
    verdict = str(baseline.get("verdict") or "").strip().lower()
    if verdict in ("pass", "passed", "success"):
        return 1.0
    if verdict in ("fail", "failed"):
        return 0.0
    if "gaps" in baseline and isinstance(baseline.get("gaps"), (list, tuple)):
        return 1.0 if not baseline.get("gaps") else 0.0
    return None


def _baseline_cost(baseline: Any) -> float | None:
    if not isinstance(baseline, dict):
        return None
    for key in ("cost_usd", "cost", "total_cost_usd", "spend_usd"):
        if baseline.get(key) is not None:
            try:
                return float(baseline.get(key))
            except (TypeError, ValueError):
                pass
    return None


def _record_receipt(root: Path, cfg: Any, result: dict[str, Any]) -> str:
    path_str = ""
    try:
        from . import events as events_mod
        log = events_mod.get(root, cfg)
        log.emit(
            "critic",
            verdict=result.get("verdict"),
            skipped=bool(result.get("skipped")),
            gaps=len(result.get("gaps") or []),
            cost_usd=result.get("cost_usd", 0.0),
            tokens=result.get("tokens", 0),
            accuracy_delta=result.get("accuracy_delta", 0.0),
            cost_delta=result.get("cost_delta", 0.0),
            reviewer_profile=result.get("reviewer_profile", ""),
            read_only=True,
            file_writes=int(result.get("file_writes", 0)),
            reason=str(result.get("reason") or "")[:500],
        )
    except Exception:
        pass
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        receipt_dir = root / ".pedacito" / "receipts"
        receipt_dir.mkdir(parents=True, exist_ok=True)
        path = receipt_dir / f"critic_{stamp}_{uuid.uuid4().hex[:8]}.json"
        payload = dict(result)
        payload["created_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False,
                                   default=str) + "\n", encoding="utf-8")
        path_str = str(path.relative_to(root))
    except Exception:
        path_str = ""
    return path_str


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------

def run_critic(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run one bounded, read-only, fresh-context critic pass.

    See module docstring for the deterministic result schema and delta rules.
    Explicitly passing ``model_runner`` or ``client`` is the only way a model
    is called; with no runner/client the deterministic heuristic is used.
    """
    root, cfg, kws = _resolve_critic_args(args, kwargs)
    task = str(kws.pop("task", kws.pop("task_text", "")) or "")
    diff = str(kws.pop("diff", kws.pop("proposed_diff", "")) or "")
    requirements = kws.pop("requirements", None)
    test_evidence = kws.pop("test_evidence", kws.pop("tests", None))
    lint_evidence = kws.pop("lint_evidence", kws.pop("lint", None))
    baseline = kws.pop("baseline", None)
    client = kws.pop("client", kws.pop("reviewer_client", None))
    worker_client = kws.pop("worker_client", kws.pop("default_client", None))
    model_runner = kws.pop("model_runner", kws.pop("runner", None))
    profile = str(kws.pop("profile", kws.pop("reviewer_profile", "")) or "")
    skip_trivial = bool(kws.pop("skip_trivial", True))
    emit_receipt = bool(kws.pop("emit_receipt", kws.pop("record_receipt", True)))
    changed_files = kws.pop("changed_files", kws.pop("changed", None))
    max_tokens = int(kws.pop("max_tokens", 1200) or 1200)

    reviewer_profile = str(profile or getattr(cfg, "critic_profile", "") or "")
    if not reviewer_profile and cfg is not None:
        roles_cfg = getattr(cfg, "roles", None) or {}
        if isinstance(roles_cfg, dict):
            reviewer_profile = str(roles_cfg.get("critic")
                                   or roles_cfg.get("reviewer") or "")

    base_result = {
        "verdict": "pass",
        "gaps": [],
        "cost_usd": 0.0,
        "tokens": 0,
        "accuracy_delta": 0.0,
        "cost_delta": 0.0,
        "findings": [],
        "read_only": True,
        "file_writes": 0,
        "reviewer_profile": reviewer_profile,
        "skipped": False,
        "reason": "",
    }

    if skip_trivial and not is_non_trivial_task(
            task, diff, changed_files=changed_files,
            requirements=requirements):
        reason = "empty diff"
        if changed_files:
            files = list(changed_files) if not isinstance(changed_files, str) \
                else [changed_files]
            if files and all(_is_doc_path(f) for f in files):
                reason = "docs-only change"
        elif _changed_files_from_diff(diff) and all(
                _is_doc_path(f) for f in _changed_files_from_diff(diff)):
            reason = "docs-only change"
        elif diff.strip():
            reason = "tiny no-op diff"
        base_result.update({
            "skipped": True,
            "reason": f"trivial task skipped: {reason}",
            "verdict": "pass",
        })
        if emit_receipt:
            try:
                base_result["receipt_path"] = _record_receipt(root, cfg, base_result)
            except Exception:
                pass
        return base_result

    if client is None and worker_client is not None:
        client = worker_client
    if model_runner is None and (worker_client is not None or profile
                                 or reviewer_profile):
        client, resolved_profile = _resolve_reviewer_client(
            cfg, client, profile or reviewer_profile)
    else:
        resolved_profile = reviewer_profile or ""
    if resolved_profile:
        base_result["reviewer_profile"] = resolved_profile
        reviewer_profile = resolved_profile

    # Strict read-only snapshot before anything can talk to a model.
    snap_before = _snapshot_files(root)
    req_list = _normalise_requirements(requirements, task)
    # The model sees ONLY this new system+user audit context (never the worker
    # transcript or any tool schema).
    user_prompt = (
        "Audit this proposed change.\n\n"
        "STATED REQUIREMENTS:\n"
        + ("\n".join(f"- {r}" for r in req_list) if req_list else "- (none given)")
        + "\n\nPROPOSED DIFF:\n```diff\n"
        + str(diff or "")[:_MAX_DIFF_CHARS]
        + "\n```\n\nTEST EVIDENCE:\n"
        + _evidence_text(test_evidence)[:4000]
        + "\n\nLINT EVIDENCE:\n"
        + _evidence_text(lint_evidence)[:2000]
    )
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    stats_before = _snapshot_stats(client)
    raw_reply: Any = None
    call_meta: dict[str, Any] = {}
    model_used = False
    if model_runner is not None or client is not None:
        model_used = True
        try:
            raw_reply, call_meta = _call_model(
                model_runner, client, messages, cfg=cfg, root=root,
                max_tokens=max_tokens)
        except Exception as exc:
            call_meta = {"error": f"{type(exc).__name__}: {exc}"}
            raw_reply = None
    stats_after = _snapshot_stats(client)
    delta = _delta_stats(stats_before, stats_after)

    parsed = parse_critic_output(_extract_reply(raw_reply)) if model_used else None
    parse_failed = bool(model_used) and parsed is None
    gaps: list[dict[str, str]] = []
    findings: list[str] = []
    fallback_used = False
    reason = ""
    if parsed is not None:
        gaps = list(parsed.get("gaps") or [])
        findings = list(parsed.get("findings") or [])
        verdict = str(parsed.get("verdict") or "pass")
        if verdict not in ("pass", "fail"):
            verdict = "pass"
        # Fail-closed deterministic evidence checks are merged so a model
        # cannot pass a proven-failing test run.
        ev_gaps = heuristic_gaps(requirements=req_list, diff=diff,
                                 test_evidence=test_evidence,
                                 lint_evidence=lint_evidence)
        strong_gaps = [g for g in ev_gaps if g.get("severity") == "high"]
        for gap in strong_gaps:
            if gap not in gaps:
                gaps.append(gap)
        if gaps:
            verdict = "fail"
        if parse_failed:
            fallback_used = True
    else:
        if model_used:
            fallback_used = True
            findings.append("critic model output was not valid JSON; used deterministic heuristic")
            reason = "fallback heuristic (invalid model output)"
        else:
            reason = "deterministic heuristic (no model client/runner)"
        gaps = heuristic_gaps(requirements=req_list, diff=diff,
                              test_evidence=test_evidence,
                              lint_evidence=lint_evidence)
        verdict = "fail" if gaps else "pass"

    # Detect any filesystem write performed during the model turn.
    snap_after = _snapshot_files(root)
    changed = _snapshot_diff(snap_before, snap_after)
    file_writes = len(changed)
    if file_writes:
        gap = {
            "requirement": "critic pass must be strictly read-only",
            "detail": "files changed during critic pass: " + ", ".join(changed[:8]),
            "severity": "high",
        }
        if gap not in gaps:
            gaps.append(gap)
        findings.append(gap["detail"])
        verdict = "fail"
        reason = reason or "file writes detected during read-only critic pass"

    # Cost/tokens extraction: client stats delta or returned metadata.
    cost = float(delta.get("cost", delta.get("cost_usd", 0.0)) or 0.0)
    tokens = 0
    if delta:
        tokens = int(delta.get("total_tokens", 0) or 0)
        if not tokens:
            tokens = int(delta.get("prompt_tokens", 0) or 0) + int(
                delta.get("completion_tokens", 0) or 0)
    for key in ("cost_usd", "cost"):
        if call_meta.get(key) is not None:
            try:
                cost = max(cost, float(call_meta.get(key)))
            except (TypeError, ValueError):
                pass
    if call_meta.get("tokens") is not None:
        tokens = max(tokens, _coerce_tokens(call_meta.get("tokens")))
    if call_meta.get("total_tokens") is not None:
        tokens = max(tokens, _coerce_tokens(call_meta.get("total_tokens")))
    if call_meta.get("prompt_tokens") is not None or call_meta.get("completion_tokens") is not None:
        tokens = max(tokens, int(call_meta.get("prompt_tokens", 0) or 0)
                     + int(call_meta.get("completion_tokens", 0) or 0))
    if parsed is not None:
        if parsed.get("cost_usd") is not None:
            try:
                cost = max(cost, float(parsed.get("cost_usd")))
            except (TypeError, ValueError):
                pass
        if parsed.get("tokens") is not None:
            tokens = max(tokens, _coerce_tokens(parsed.get("tokens")))
    cost = round(float(cost), 6)

    current_accuracy = 1.0 if verdict == "pass" else 0.0
    base_acc = _baseline_accuracy(baseline)
    accuracy_delta = round(
        current_accuracy - base_acc, 4) if base_acc is not None else 0.0
    base_cost = _baseline_cost(baseline)
    cost_delta = round(cost - base_cost, 6) if base_cost is not None else 0.0

    result: dict[str, Any] = {
        "verdict": verdict,
        "gaps": gaps,
        "cost_usd": cost,
        "tokens": int(tokens),
        "accuracy_delta": accuracy_delta,
        "cost_delta": cost_delta,
        "findings": findings,
        "read_only": True,
        "file_writes": file_writes,
        "reviewer_profile": reviewer_profile,
        "skipped": False,
        "reason": reason or ("heuristic fallback" if fallback_used else ""),
        "allow_write": False,
        "allow_shell": False,
        "mutating_tools": [],
        "fallback_used": fallback_used,
        "requirements": req_list,
        "changed_files": (
            list(changed_files) if isinstance(changed_files, (list, tuple))
            else ([changed_files] if changed_files else _changed_files_from_diff(diff))),
    }
    if call_meta.get("error"):
        result["model_error"] = call_meta["error"]
    if emit_receipt:
        try:
            result["receipt_path"] = _record_receipt(root, cfg, result)
        except Exception:
            pass
    return result
