"""Deterministic + DAG-driven security audit, with worktree-isolated remediation.

WP-8003: a declarative multi-agent security-review DAG starter pack
(``pedacito-security-audit``) is scanned into a deterministic pre-scan
(`scan_deterministic`, zero LLM calls) plus optional DAG agent findings, and
user-selected findings are turned into reviewable, worktree-isolated patches
(`remediate_findings`) that are never auto-applied to the user's branch.

The module is pure-Python 3.11+ and offline-first: it never imports optional
extras eagerly, never transmits audio or traces, enforces path containment and
the D14 unattended sandbox gate, and redacts every error, evidence and diff.
"""

from __future__ import annotations

import json
import posixpath
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Sequence

from . import fileio, safety, security

__all__ = [
    "SEVERITY_LEVELS",
    "AuditFinding",
    "AuditPatchResult",
    "SecurityAuditReport",
    "auto_accept_blocked",
    "remediate_findings",
    "render_markdown",
    "run_security_audit",
    "scan_deterministic",
]

SEVERITY_LEVELS = ("critical", "high", "medium", "low", "info")
_SEVERITY_ORDER = {name: index for index, name in enumerate(SEVERITY_LEVELS)}
_CONFIDENCE_LEVELS = ("high", "medium", "low")

BUNDLED_PACK = "pedacito-security-audit"
BUNDLED_WORKFLOW = "security-audit"
# Scan personas must always stay read-only plan mode, whatever a project or
# user override declares.
_SCAN_PERSONAS = frozenset({"sec-recon", "sec-sast", "sec-secrets-deps"})

_EVIDENCE_MAX = 300

# High-signal hazards the deterministic pre-scan flags without any model.
# Each rule is (category, severity, title, compiled regex).
_HAZARD_RULES = (
    ("unsafe_exec", "high", "subprocess call with shell=True",
     re.compile(r"subprocess\.[A-Za-z_]+\([^)]*\bshell\s*=\s*True")),
    ("unsafe_exec", "high", "eval() dynamic code execution",
     re.compile(r"\beval\s*\(")),
    ("unsafe_exec", "high", "exec() dynamic code execution",
     re.compile(r"\bexec\s*\(")),
    ("unsafe_exec", "high", "pickle.loads() unsafe deserialization",
     re.compile(r"\bpickle\s*\.\s*loads?\s*\(")),
    ("unsafe_exec", "medium", "yaml.load() without SafeLoader",
     re.compile(r"\byaml\s*\.\s*load\s*\(")),
    ("injection", "high", "SQL built by string formatting",
     re.compile(r"\.execute\s*\(\s*f[\"']")),
)


@dataclass(frozen=True)
class AuditFinding:
    """One deterministic or DAG-derived security finding."""

    finding_id: str            # deterministic "SEC-001", "SEC-002", ...
    severity: str              # one of SEVERITY_LEVELS
    category: str              # injection | secret_exposure | path_traversal |
                               # unsafe_exec | dependency
    file: str                  # repo-relative POSIX path, verified inside root
    line: int
    title: str
    evidence: str              # redacted, bounded <= 300 chars
    recommendation: str
    source_agent: str          # "deterministic" | "sec-recon" | "sec-sast" |
                               # "sec-secrets-deps"
    confidence: str = "medium"  # "high" | "medium" | "low"

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "severity": self.severity,
            "category": self.category,
            "file": self.file,
            "line": self.line,
            "title": self.title,
            "evidence": self.evidence,
            "recommendation": self.recommendation,
            "source_agent": self.source_agent,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class SecurityAuditReport:
    """The merged, deduplicated, id-assigned result of one audit run."""

    run_id: str
    root: str
    workflow_name: str
    findings: tuple[AuditFinding, ...]
    node_statuses: dict[str, str]
    cost_usd: float
    elapsed_s: float
    summary: str
    # Live-mode telemetry (all zero in offline/deterministic runs).
    model_calls: int = 0
    model: str = ""
    provider: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    warnings: tuple[str, ...] = ()
    # WP-9019: the source-grounding verdict over this report's own prose
    # (GroundingReport.to_dict(), or {} when grounding could not run).
    grounding: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "root": self.root,
            "workflow_name": self.workflow_name,
            "findings": [finding.to_dict() for finding in self.findings],
            "node_statuses": dict(self.node_statuses),
            "cost_usd": self.cost_usd,
            "elapsed_s": self.elapsed_s,
            "summary": self.summary,
            "model_calls": self.model_calls,
            "model": self.model,
            "provider": self.provider,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "warnings": list(self.warnings),
            "grounding": dict(self.grounding),
        }


@dataclass(frozen=True)
class AuditPatchResult:
    """The outcome of applying fixes for a selection of findings."""

    finding_ids: tuple[str, ...]
    worktree_path: str
    worktree_branch: str
    files_changed: tuple[str, ...]
    verified_green: bool
    diff: str                  # redacted unified diff
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_ids": list(self.finding_ids),
            "worktree_path": self.worktree_path,
            "worktree_branch": self.worktree_branch,
            "files_changed": list(self.files_changed),
            "verified_green": self.verified_green,
            "diff": self.diff,
            "error": self.error,
        }


def _clean_evidence(value: Any) -> str:
    text = security.redact_secrets_in_text(safety.redact(str(value or "")))
    text = " ".join(text.split())
    return text[:_EVIDENCE_MAX]


def _clean_category(raw: Any) -> str:
    text = security.redact_secrets_in_text(safety.redact(str(raw or "")))
    text = " ".join(text.split())
    if not text:
        text = "unknown"
    return text[:40].lower()


def _clean_confidence(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    return value if value in _CONFIDENCE_LEVELS else "medium"


def _severity_key(finding: AuditFinding) -> tuple:
    return (
        _SEVERITY_ORDER.get(finding.severity, len(SEVERITY_LEVELS)),
        finding.file,
        int(finding.line or 0),
        finding.category,
        finding.title,
    )


def _assign_finding_ids(findings: Sequence[AuditFinding]) -> tuple[AuditFinding, ...]:
    """Deterministic ``SEC-001`` ids assigned in (severity, file, line) order."""
    ordered = sorted(findings, key=_severity_key)
    return tuple(replace(finding, finding_id=f"SEC-{index:03d}")
                 for index, finding in enumerate(ordered, 1))


def _is_forbidden_rel(rel: str) -> bool:
    """True for empty, current-dir, parent-traversal, or VCS/state paths."""
    if not rel or rel in (".", "..") or rel.startswith("../"):
        return True
    first = rel.split("/", 1)[0].lower()
    return first in (".git", ".pedacito")


def _has_link_component(base: Path, rel_posix: str) -> bool:
    """True when any unresolved path component under `base` is a symlink or
    Windows junction/reparse point. Must run BEFORE `Path.resolve()`."""
    cur = Path(base)
    for part in rel_posix.split("/"):
        if not part or part == ".":
            continue
        cur = cur / part
        try:
            if cur.is_symlink() or security.is_junction_or_reparse(cur):
                return True
        except OSError:
            return True
    return False


def _safe_finding_path(root: Path, raw: Any) -> str:
    """Validate a repo-relative finding path against `root`.

    Rejects empty values, absolute paths, Windows drive paths (``C:/...`` /
    ``C:rel``), any raw ``..`` component, ``.`` and VCS/state paths
    (``.git``, ``.pedacito``); checks every unresolved component for symlinks /
    NTFS junctions BEFORE resolving via `security.resolve_safe_path`, and
    re-checks the resolved relative path. Returns the verified POSIX relative
    path, or ``""`` when unsafe."""
    if raw is None:
        return ""
    value = str(raw).strip()
    if not value:
        return ""
    raw_posix = value.replace("\\", "/")
    if raw_posix.startswith("/") or re.match(r"^[A-Za-z]:", raw_posix):
        return ""
    if any(part == ".." for part in raw_posix.split("/")):
        return ""
    norm = posixpath.normpath(raw_posix)
    if _is_forbidden_rel(norm):
        return ""
    try:
        base = Path(root).expanduser().resolve()
    except OSError:
        return ""
    if _has_link_component(base, norm):
        return ""
    try:
        resolved = security.resolve_safe_path(base, norm)
    except (security.SecurityError, OSError, ValueError):
        return ""
    try:
        rel = resolved.relative_to(base).as_posix()
    except (OSError, ValueError):
        return ""
    if _is_forbidden_rel(rel):
        return ""
    return rel


def _validate_remediation_path(root: Path, raw: Any, cfg) -> str:
    """The remediation-grade path check: containment, unresolved
    symlink/junction check, and `safety.is_protected` (VCS/state, protected
    config, `protected_paths`)."""
    rel = _safe_finding_path(root, raw)
    if not rel:
        return ""
    if safety.is_protected(rel, cfg, write=True):
        return ""
    return rel


def _iter_source_files(root: Path):
    """Bounded text-ish file walk (reuses the security module's safe walk)."""
    try:
        base = root.resolve()
    except OSError:
        return
    for path in security._iter_workspace_files(base):          # noqa: SLF001
        yield path, base


def _scan_hazards(root: Path) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    for path, base in _iter_source_files(root):
        try:
            raw_rel = path.relative_to(base).as_posix()
        except ValueError:
            continue
        rel = _safe_finding_path(base, raw_rel)
        if not rel:
            continue
        try:
            resolved = security.resolve_safe_path(base, rel)
        except (security.SecurityError, OSError, ValueError):
            continue
        text = security._read_scan_text(resolved)               # noqa: SLF001
        if not text:
            continue
        for line_index, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for category, severity, title, rx in _HAZARD_RULES:
                match = rx.search(line)
                if not match:
                    continue
                # yaml.load() is only a hazard when a SafeLoader is absent.
                if title == "yaml.load() without SafeLoader" \
                        and "safeloader" in line.lower():
                    continue
                findings.append(AuditFinding(
                    finding_id="",
                    severity=severity,
                    category=category,
                    file=rel,
                    line=line_index,
                    title=title,
                    evidence=_clean_evidence(line),
                    recommendation=(
                        "pass an argv list with shell=False instead of "
                        "shell=True" if "shell=True" in line
                        else "remove the unsafe call or use a safe alternative"
                    ),
                    source_agent="deterministic",
                    confidence="high",
                ))
                break
    return findings


def scan_deterministic(root: Path) -> tuple[AuditFinding, ...]:
    """Deterministic offline pre-scan: secrets, git hygiene and high-signal
    hazards. Zero LLM calls; every finding is redacted and id-assigned."""
    root = Path(root).expanduser()
    if not root.is_dir():
        return ()
    findings: list[AuditFinding] = []

    # 1. Hardcoded credentials anywhere in the workspace.
    for secret in security.scan_workspace_secrets(root):
        rel = _safe_finding_path(root, secret.file)
        if not rel:
            continue
        findings.append(AuditFinding(
            finding_id="",
            severity="high",
            category="secret_exposure",
            file=rel,
            line=int(secret.line or 0),
            title=f"hardcoded secret ({secret.kind})",
            evidence=_clean_evidence(secret.masked_preview),
            recommendation="remove the credential and load it from a secure store",
            source_agent="deterministic",
            confidence="high",
        ))

    # 2. Sensitive files that are not excluded by `.gitignore`.
    for hygiene in security.check_git_secret_hygiene(root):
        rel = _safe_finding_path(root, hygiene.file)
        if not rel:
            continue
        findings.append(AuditFinding(
            finding_id="",
            severity="high",
            category="secret_exposure",
            file=rel,
            line=0,
            title=f"sensitive file not git-ignored ({hygiene.kind})",
            evidence=_clean_evidence(hygiene.detail),
            recommendation="add the file to .gitignore (or delete it)",
            source_agent="deterministic",
            confidence="high",
        ))

    # 3. Regex/AST high-signal hazards (no model).
    findings.extend(_scan_hazards(root))

    return _assign_finding_ids(findings)


# --------------------------------------------------------------------------- #
# DAG integration                                                             #
# --------------------------------------------------------------------------- #

def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def _coerce_finding(raw: Any, source_agent: str, root: Path) -> AuditFinding | None:
    """Coerce one DAG/model-supplied finding; drop it when its path is unsafe."""
    if not isinstance(raw, dict):
        return None
    file_path = _safe_finding_path(root, raw.get("file"))
    if not file_path:
        return None
    severity = str(raw.get("severity") or "info").lower()
    if severity not in SEVERITY_LEVELS:
        severity = "info"
    try:
        line = max(0, int(raw.get("line") or 0))
    except (TypeError, ValueError):
        line = 0
    category = _clean_category(raw.get("category"))
    return AuditFinding(
        finding_id="",
        severity=severity,
        category=category,
        file=file_path,
        line=line,
        title=_clean_evidence(raw.get("title") or category),
        evidence=_clean_evidence(raw.get("evidence")),
        recommendation=_clean_evidence(raw.get("recommendation")),
        source_agent=source_agent,
        confidence=_clean_confidence(raw.get("confidence")),
    )


def _extract_findings(result: Any, source_agent: str, root: Path) -> list[AuditFinding]:
    """Pull `AuditFinding`s out of a node runner's result.

    A result may be a dict with a ``findings`` list, a dict whose ``summary``
    carries a JSON array, or a string summary. Anything unparseable or with an
    unsafe path yields no findings (the deterministic scan still dominates)."""
    out: list[AuditFinding] = []
    if isinstance(result, dict):
        raw_findings = result.get("findings")
        if isinstance(raw_findings, (list, tuple)):
            for item in raw_findings:
                finding = _coerce_finding(item, source_agent, root)
                if finding is not None:
                    out.append(finding)
        else:
            out.extend(_parse_summary_findings(
                str(result.get("summary") or ""), source_agent, root))
    elif isinstance(result, str):
        out.extend(_parse_summary_findings(result, source_agent, root))
    return out


def _parse_summary_findings(summary: str, source_agent: str,
                            root: Path) -> list[AuditFinding]:
    """Find the first JSON array in a free-text summary and coerce each item."""
    text = str(summary or "")
    start = text.find("[")
    while start != -1:
        depth = 0
        for index in range(start, len(text)):
            char = text[index]
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    try:
                        payload = json.loads(text[start:index + 1])
                    except ValueError:
                        break
                    if isinstance(payload, list):
                        out = []
                        for item in payload:
                            finding = _coerce_finding(item, source_agent, root)
                            if finding is not None:
                                out.append(finding)
                        return out
                    break
        start = text.find("[", start + 1)
    return []


def _result_ok(result: Any) -> bool:
    if isinstance(result, dict):
        return str(result.get("status") or "done") != "failed"
    return True


def _execute_security_dag(spec, persona_map, root, cfg, runner,
                          max_cost_usd=0.0, max_minutes=0.0):
    """Minimal topological DAG executor over the read-only audit nodes.

    Reuses the ``(node, ctx) -> result`` runner contract of
    `workflow_dag.run_workflow`, but resolves personas from the bundled pack
    (with user/project overrides) instead of the project agents directory.
    ``max_cost_usd`` / ``max_minutes`` bound the run: nodes that cannot start
    within budget are marked ``skipped``/``failed``."""
    from . import personas as personas_mod

    node_runner = runner or _default_security_runner
    order = [node.id for node in spec.nodes]
    by_id = {node.id: node for node in spec.nodes}
    remaining = dict(by_id)
    statuses: dict[str, str] = {}
    cost_usd = 0.0
    findings: list[AuditFinding] = []
    deadline = (time.monotonic() + float(max_minutes) * 60.0
                if float(max_minutes or 0) > 0 else None)

    while remaining:
        if deadline is not None and time.monotonic() > deadline:
            for node in remaining.values():
                statuses[node.id] = "failed"
            break
        if float(max_cost_usd or 0) > 0 and cost_usd >= float(max_cost_usd):
            for node in remaining.values():
                statuses[node.id] = "skipped"
            break
        ready = sorted(
            (by_id[node_id] for node_id in remaining
             if all(dep not in remaining for dep in by_id[node_id].depends_on)),
            key=lambda node: order.index(node.id),
        )
        if not ready:
            for node in remaining.values():
                statuses[node.id] = "failed"
            break
        for node in ready:
            persona = persona_map.get(node.persona)
            node_cfg = (personas_mod.apply_persona_to_config(cfg, persona, root=root)
                        if persona is not None else cfg)
            ctx = _SecurityContext(
                root=root, cfg=node_cfg, spec=spec, node=node, persona=persona)
            try:
                result = node_runner(node, ctx)
            except Exception as exc:                        # noqa: BLE001
                statuses[node.id] = "failed"
                result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            statuses[node.id] = "done" if _result_ok(result) else "failed"
            findings.extend(_extract_findings(
                result, node.persona or node.id, root))
            if isinstance(result, dict):
                cost_usd += _as_float(result.get("cost_usd"))
        for node in ready:
            remaining.pop(node.id, None)
    return findings, statuses, cost_usd


class _SecurityContext:
    """The per-node context handed to a security-audit runner."""

    __slots__ = ("root", "cfg", "spec", "node", "persona", "handoffs")

    def __init__(self, *, root, cfg, spec, node, persona, handoffs=()):
        self.root = root
        self.cfg = cfg
        self.spec = spec
        self.node = node
        self.persona = persona
        self.handoffs = handoffs


def _default_security_runner(node, ctx):
    """The offline-safe production runner (zero model calls).

    Each ``persona_task`` node reports its scope as a summary and contributes
    no agent findings: the deterministic pre-scan already covers the offline
    surface, and no network call is ever made. A caller that wants a real LLM
    agent review injects its own runner via `run_security_audit(runner=...)`;
    the bundled personas (read-only ``plan`` mode) already constrain whatever
    runner is injected."""
    if node.kind == "blackboard_sync":
        return {"status": "done",
                "summary": str(node.prompt or f"sync {node.id}")}
    return {"status": "done",
            "summary": f"{node.persona or node.id} (offline scan, no model call)",
            "findings": []}


def _sanitize_scan_persona(persona):
    """Force a bundled scan persona back to read-only plan mode.

    A hostile project/user persona of the same name must never upgrade a scan
    node; narrowing is idempotent, so a bundled read-only persona is unchanged."""
    return replace(
        persona,
        read_only=True,
        permission_mode="plan",
        denied_tools=tuple(dict.fromkeys((
            *persona.denied_tools,
            "write", "append", "move", "delete", "run", "run_test",
            "browser", "fetch", "screenshot", "mcp", "shell"))),
    )


def _load_dag(root: Path):
    """Load the bundled workflow spec + its (sanitized) personas."""
    from . import workflow_dag

    try:
        spec = workflow_dag.load_bundled_workflow(BUNDLED_PACK, BUNDLED_WORKFLOW)
    except workflow_dag.WorkflowSpecError as exc:
        return None, {}, f"bundled workflow unavailable: {exc}"
    errors = workflow_dag.validate_workflow_dag(spec)
    if errors:
        return None, {}, "; ".join(errors)
    persona_map: dict[str, Any] = {}
    for node in spec.nodes:
        if not node.persona:
            continue
        persona = workflow_dag.bundled_persona(node.persona, BUNDLED_PACK,
                                               root=root)
        if persona is None:
            continue
        if node.persona in _SCAN_PERSONAS:
            persona = _sanitize_scan_persona(persona)
        persona_map[node.persona] = persona
    return spec, persona_map, ""


def _merge_findings(deterministic, dag) -> tuple[AuditFinding, ...]:
    """Deduplicate deterministic + DAG findings and assign deterministic ids."""
    seen: set[tuple[str, str, int]] = set()
    merged: list[AuditFinding] = []
    for finding in (*deterministic, *dag):
        key = (finding.category, finding.file, int(finding.line or 0))
        if key in seen:
            continue
        seen.add(key)
        merged.append(finding)
    return _assign_finding_ids(merged)


# --------------------------------------------------------------------------- #
# live (LLM-backed) runner                                                     #
# --------------------------------------------------------------------------- #

_LIVE_SNIPPET_MAX = 6000       # redacted chars of source sent per review node
_LIVE_MAX_TOKENS = 1500        # compact reply budget (small/local 9B-35B safe)
_LIVE_FINDINGS_MAX = 200       # deterministic findings serialized for triage

_LIVE_SYSTEM = (
    "You are a read-only application-security reviewer. Review the code "
    "snippets provided and report only concrete, cited findings. Respond "
    "with a single JSON array of objects and nothing else. Each object must "
    "have exactly these keys: severity (critical|high|medium|low|info), "
    "category (injection|secret_exposure|path_traversal|unsafe_exec|"
    "dependency), file (a repo-relative path shown to you), line (integer), "
    "title, evidence, recommendation. If you found nothing, respond with []."
)


def _client_stats(client) -> dict[str, Any]:
    stats = getattr(client, "stats", None)
    return stats if isinstance(stats, dict) else {}


def _client_meta(client) -> tuple[str, str]:
    model = str(getattr(getattr(client, "cfg", None), "model", "") or "")
    provider = ""
    label = getattr(client, "provider_label", None)
    if callable(label):
        try:
            provider = str(label() or "")
        except Exception:                                      # noqa: BLE001
            provider = ""
    if not provider:
        provider = str(getattr(getattr(client, "cfg", None), "provider", "") or "")
    return model, provider


def _build_audit_client(cfg):
    """Build an ``LLMClient`` for live review; ``None`` when no model is
    configured or construction fails (live mode then degrades to the
    deterministic scan). Construction is local and makes no network call."""
    if not str(getattr(cfg, "model", "") or ""):
        return None
    try:
        from .llm import LLMClient
        return LLMClient(cfg)
    except Exception:                                          # noqa: BLE001
        return None


def _gather_snippets(root: Path) -> str:
    """Bounded, redacted source snippets for one live review node.

    Every snippet is passed through the canonical union secret redactor
    (`safety.scrub`) before it can reach the model."""
    chunks: list[str] = []
    total = 0
    for path, base in _iter_source_files(root):
        try:
            rel = path.relative_to(base).as_posix()
        except ValueError:
            continue
        safe_rel = _safe_finding_path(base, rel)
        if not safe_rel:
            continue
        try:
            resolved = security.resolve_safe_path(base, safe_rel)
        except (security.SecurityError, OSError, ValueError):
            continue
        text = security._read_scan_text(resolved)              # noqa: SLF001
        if not text:
            continue
        block = safety.scrub(text)
        block = " ".join(block.split())
        if len(block) > _LIVE_SNIPPET_MAX:
            block = block[:_LIVE_SNIPPET_MAX] + " [truncated]"
        entry = f"### {safe_rel}\n{block}\n"
        if total + len(entry) > _LIVE_SNIPPET_MAX:
            chunks.append("[more files omitted: prompt budget reached]")
            break
        chunks.append(entry)
        total += len(entry)
    return "\n".join(chunks) or "(no readable source files)"


def _review_messages(node, snippets: str) -> list[dict]:
    instruction = str(getattr(node, "prompt", "") or "").strip()
    if not instruction:
        instruction = "Review the repository for security findings."
    return [
        {"role": "system", "content": _LIVE_SYSTEM},
        {"role": "user", "content": (
            f"Task: {instruction}\n\n"
            f"Repository source (redacted, bounded):\n{snippets}\n\n"
            "Respond now with your JSON findings array.")},
    ]


def _serialize_pre_scan(findings) -> str:
    if not findings:
        return "(none)"
    rows = []
    for finding in findings[:_LIVE_FINDINGS_MAX]:
        loc = f"{finding.file}:{finding.line}" if finding.line else finding.file
        rows.append(
            f"- {finding.finding_id} [{finding.severity}] {finding.category} "
            f"{loc} - {finding.title}")
    return "\n".join(rows)


def _triage_messages(node, brief: str) -> list[dict]:
    instruction = str(getattr(node, "prompt", "") or "").strip()
    if not instruction:
        instruction = "Consolidate and deduplicate the findings."
    return [
        {"role": "system", "content": _LIVE_SYSTEM},
        {"role": "user", "content": (
            f"Task: {instruction}\n\n"
            f"Deterministic pre-scan findings:\n{brief}\n\n"
            "Respond now with your consolidated JSON findings array.")},
    ]


class _LiveSecurityRunner:
    """LLMClient-backed runner for the live ``pdc audit`` DAG.

    One model call per review/triage node with redacted prompts, per-node cost
    deltas for budget enforcement, and a clean fallback to the deterministic
    findings (with a warning) when a call fails or returns nothing."""

    __slots__ = ("client", "deterministic", "warnings", "model_calls")

    def __init__(self, client, deterministic=()):
        self.client = client
        self.deterministic = tuple(deterministic)
        self.warnings: list[str] = []
        self.model_calls = 0

    def __call__(self, node, ctx):
        if node.kind == "blackboard_sync":
            return self._run_triage(node, ctx)
        return self._run_review(node, ctx)

    def _snapshot(self) -> float:
        stats = _client_stats(self.client)
        try:
            return max(0.0, float(stats.get("cost", 0.0) or 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _warn(self, message: str) -> None:
        text = _clean_evidence(message)
        if text and text not in self.warnings:
            self.warnings.append(text)

    def _call(self, messages) -> str:
        self.model_calls += 1
        raw = self.client.chat(messages, max_tokens=_LIVE_MAX_TOKENS)
        if isinstance(raw, dict):
            raw = (raw.get("summary") or raw.get("message")
                   or raw.get("text") or raw.get("content") or "")
        return safety.scrub(str(raw or ""))

    def _run_review(self, node, ctx) -> dict:
        snippets = _gather_snippets(ctx.root)
        messages = _review_messages(node, snippets)
        before = self._snapshot()
        try:
            text = self._call(messages)
        except Exception as exc:                               # noqa: BLE001
            self._warn(
                f"{node.id}: model unavailable ({type(exc).__name__}); "
                "falling back to deterministic findings")
            return {"status": "failed", "summary": "", "findings": [],
                    "cost_usd": 0.0}
        if not str(text or "").strip():
            return {"status": "done", "summary": "", "findings": [],
                    "cost_usd": max(0.0, self._snapshot() - before)}
        return {"status": "done", "summary": text,
                "cost_usd": max(0.0, self._snapshot() - before)}

    def _run_triage(self, node, ctx) -> dict:
        brief = _serialize_pre_scan(self.deterministic)
        messages = _triage_messages(node, brief)
        before = self._snapshot()
        try:
            text = self._call(messages)
        except Exception as exc:                               # noqa: BLE001
            self._warn(
                f"{node.id}: model unavailable ({type(exc).__name__}); "
                "falling back to deterministic findings")
            return {"status": "failed", "summary": "", "findings": [],
                    "cost_usd": 0.0}
        if not str(text or "").strip():
            return {"status": "done", "summary": "", "findings": [],
                    "cost_usd": max(0.0, self._snapshot() - before)}
        return {"status": "done", "summary": text,
                "cost_usd": max(0.0, self._snapshot() - before)}


def _resolve_live_runner(cfg, client, deterministic):
    """Return ``(runner, note)`` for live mode: a ``_LiveSecurityRunner`` when a
    client is available, else ``(None, note)`` so the DAG falls back to the
    deterministic runner."""
    if client is None:
        client = _build_audit_client(cfg)
    if client is None:
        return None, ("live mode: no model configured (set a model in your "
                      "config); using the deterministic scan only")
    return _LiveSecurityRunner(client, deterministic), ""


def run_security_audit(
    root: Path,
    cfg,
    *,
    offline: bool = False,
    max_cost_usd: float = 1.0,
    max_minutes: float = 15.0,
    runner=None,
    client=None,
) -> SecurityAuditReport:
    """Run the security audit: deterministic pre-scan plus (unless ``offline``)
    the bundled multi-agent DAG. Findings are merged, deduplicated, sorted and
    assigned deterministic ``SEC-001`` ids. No write ever happens here.

    In live mode (``offline=False``, no ``runner``) a ``client`` is injected
    (or built from ``cfg``) and the DAG's review/triage nodes make real model
    calls; when no model is configured, or a call fails, the run degrades to
    the deterministic scan with a warning instead of pretending."""
    root = Path(root).expanduser().resolve()
    started = time.monotonic()

    deterministic = scan_deterministic(root)

    dag_findings: list[AuditFinding] = []
    node_statuses: dict[str, str] = {}
    cost_usd = 0.0
    workflow_name = ""
    model_calls = 0
    model = ""
    provider = ""
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    warnings: list[str] = []
    if not offline:
        spec, persona_map, error = _load_dag(root)
        if spec is None:
            node_statuses["error"] = error
        else:
            workflow_name = spec.name
            effective_runner = runner
            if effective_runner is None:
                effective_runner, note = _resolve_live_runner(
                    cfg, client, deterministic)
                if note:
                    node_statuses["_live"] = note
            dag_findings, node_statuses, cost_usd = _execute_security_dag(
                spec, persona_map, root, cfg, effective_runner,
                max_cost_usd=max_cost_usd, max_minutes=max_minutes)
            if isinstance(effective_runner, _LiveSecurityRunner):
                model_calls = effective_runner.model_calls
                warnings.extend(effective_runner.warnings)
                model, provider = _client_meta(effective_runner.client)
                stats = _client_stats(effective_runner.client)
                prompt_tokens = int(stats.get("prompt_tokens", 0) or 0)
                completion_tokens = int(stats.get("completion_tokens", 0) or 0)
                total_tokens = int(stats.get("total_tokens", 0) or 0)
                cost_usd = float(stats.get("cost", cost_usd) or 0.0)

    findings = _merge_findings(deterministic, dag_findings)
    elapsed = time.monotonic() - started
    summary = _summarize(findings, len(deterministic), len(dag_findings))
    # WP-9019: ground the report's own deliverable prose (summary, locators,
    # titles, recommendations and agent evidence) against the real tree.
    # Deterministic evidence is verbatim source, not a claim, so it is left
    # out; a grounding failure never sinks the audit itself.
    grounding: dict[str, Any] = {}
    try:
        from . import grounding_gate
        grounding = grounding_gate.verify_deliverable(
            _grounding_deliverable(summary, findings), root=root).to_dict()
    except Exception:
        grounding = {}
    return SecurityAuditReport(
        run_id=f"audit_{uuid.uuid4().hex[:12]}",
        root=str(root),
        workflow_name=workflow_name,
        findings=findings,
        node_statuses=node_statuses,
        cost_usd=round(cost_usd, 6),
        elapsed_s=round(elapsed, 3),
        summary=summary,
        model_calls=model_calls,
        model=model,
        provider=provider,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        warnings=tuple(warnings),
        grounding=grounding,
    )


def _grounding_deliverable(summary: str, findings) -> str:
    """The audit prose the grounding gate verifies: the summary plus each
    finding's locator, title, recommendation and (for agent findings) the
    agent-written evidence. Verbatim deterministic source snippets are not
    claims and stay out."""
    parts = [str(summary or "")]
    for finding in findings:
        loc = (f"{finding.file}:{finding.line}" if finding.line
               else finding.file)
        parts.append(f"{loc} [{finding.severity}] {finding.title}. "
                     f"{finding.recommendation}")
        if finding.source_agent != "deterministic" and finding.evidence:
            parts.append(str(finding.evidence))
    return "\n".join(parts)


def auto_accept_blocked(report: SecurityAuditReport) -> bool:
    """WP-9019: True when the grounding gate flagged MATERIAL hallucinations
    in this report -- unattended (approval_policy='never') auto-acceptance of
    the audit's remediation must then be refused."""
    grounding = report.grounding or {}
    try:
        return int(grounding.get("material_count", 0) or 0) > 0
    except (TypeError, ValueError):
        return False


def render_markdown(report: SecurityAuditReport) -> str:
    """A Markdown rendering of one audit report, with the WP-9019 grounding
    banner surfaced prominently when any hallucination flag exists. Clean
    reports render without a Grounding Check section (zero noise)."""
    lines = [f"# Security audit {report.run_id}", "", report.summary, ""]
    if report.findings:
        lines += ["## Findings", "",
                  "| ID | Severity | Category | Location | Title |",
                  "| --- | --- | --- | --- | --- |"]
        for finding in report.findings:
            loc = (f"{finding.file}:{finding.line}" if finding.line
                   else finding.file)
            title = finding.title.replace("|", "\\|")
            lines.append(f"| {finding.finding_id} | {finding.severity} "
                         f"| {finding.category} | `{loc}` | {title} |")
        lines.append("")
    grounding = report.grounding or {}
    flags = grounding.get("findings") or []
    if flags:
        material = int(grounding.get("material_count", 0) or 0)
        minor = int(grounding.get("minor_count", 0) or 0)
        lines += ["## Grounding Check", ""]
        if material:
            lines.append(f"**{material} material hallucination flag(s) "
                         "-- auto-accept blocked.**")
        else:
            lines.append(f"{minor} minor inaccuracy flag(s).")
        lines.append("")
        for flag in flags:
            loc = str(flag.get("path") or "")
            if loc and flag.get("line"):
                loc = f"{loc}:{flag['line']}"
            suffix = f" (`{loc}`)" if loc else ""
            lines.append(f"- [{flag.get('severity', '?')}] "
                         f"{flag.get('kind', '?')}: "
                         f"{flag.get('claim', '')}{suffix}")
        lines.append("")
    if report.warnings:
        lines += ["## Warnings", ""]
        lines += [f"- {warning}" for warning in report.warnings]
        lines.append("")
    return "\n".join(lines)


def _summarize(findings, deterministic_count, dag_count) -> str:
    if not findings:
        return ("No security findings. "
                f"({deterministic_count} deterministic, {dag_count} agent)")
    by_severity: dict[str, int] = {}
    for finding in findings:
        by_severity[finding.severity] = by_severity.get(finding.severity, 0) + 1
    parts = ", ".join(
        f"{count} {severity}" for severity, count
        in sorted(by_severity.items(),
                  key=lambda item: _SEVERITY_ORDER.get(item[0], 99)))
    return (f"{len(findings)} finding(s): {parts} "
            f"({deterministic_count} deterministic, {dag_count} agent)")


# --------------------------------------------------------------------------- #
# remediation                                                                 #
# --------------------------------------------------------------------------- #

def _safe_worktree_name(name: str) -> str:
    clean = "".join(ch if ch.isalnum() or ch in "-_." else "-"
                    for ch in (name or "").strip())
    if not clean:
        clean = f"sec-audit-{uuid.uuid4().hex[:8]}"
    return clean


def _default_apply_fix(worktree_root: Path, finding: AuditFinding, cfg) -> bool:
    """A deterministic, conservative, reviewable fix for one finding.

    ``shell=True`` is the single hazard with a safe mechanical fix (replace
    with ``shell=False``); every other finding gets a review-marker comment
    inserted above its line so a human (or the remediator agent) can finish.
    Keeps its own containment + symlink/junction + `safety.is_protected`
    defense-in-depth check. Returns True when the worktree file changed."""
    rel = _validate_remediation_path(worktree_root, finding.file, cfg)
    if not rel:
        return False
    try:
        target = security.resolve_safe_path(worktree_root, rel)
    except security.SecurityError:
        return False
    try:
        text = fileio.read_text(target)
    except OSError:
        return False
    if finding.category == "unsafe_exec" and "shell=True" in text:
        fileio.write(target, text.replace("shell=True", "shell=False"))
        return True
    lines = text.splitlines()
    index = max(0, min(len(lines), int(finding.line or 0) - 1))
    marker = f"# PEDACITO-SECURITY-FIX {finding.finding_id}: {finding.title}"
    lines.insert(index, marker)
    fileio.write(target, "\n".join(lines) + ("\n" if text.endswith("\n") else ""))
    return True


def _verify_fixed(worktree_root: Path,
                  selected: Sequence[AuditFinding]) -> bool:
    """Re-run the deterministic scan inside the worktree and confirm none of
    the selected (category, file, line) hazards remain."""
    remaining = scan_deterministic(worktree_root)
    keys = {(finding.category, finding.file, int(finding.line or 0))
            for finding in remaining}
    return all((finding.category, finding.file, int(finding.line or 0))
               not in keys for finding in selected)


def _worktree_diff(dest: Path, cfg=None, rel_prefix: str = "") -> str:
    """A redacted unified diff of the worktree's uncommitted changes, restricted
    to the audited subtree (`rel_prefix`) when root is a repo subdirectory."""
    env = safety.child_env(cfg)
    argv = ["git", "diff", "HEAD", "--no-color", "--no-ext-diff", "--no-textconv"]
    if rel_prefix:
        argv += ["--", rel_prefix]
    try:
        proc = subprocess.run(
            argv, cwd=str(dest), shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    raw = (proc.stdout or "") if proc.returncode == 0 else ""
    return security.redact_secrets_in_text(safety.redact(raw))


def _worktree_changed_files(dest: Path, cfg=None, rel_prefix: str = "") -> tuple[str, ...]:
    """Changed files relative to the audited root (``rel_prefix`` stripped)."""
    env = safety.child_env(cfg)
    argv = ["git", "diff", "--name-only", "HEAD",
            "--no-ext-diff", "--no-textconv"]
    if rel_prefix:
        argv += ["--", rel_prefix]
    try:
        proc = subprocess.run(
            argv, cwd=str(dest), shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if proc.returncode != 0:
        return ()
    prefix = rel_prefix.rstrip("/") + "/" if rel_prefix else ""
    out: list[str] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if prefix:
            if not line.startswith(prefix):
                continue
            line = line[len(prefix):]
        if line and not line.startswith(("..", "/")):
            out.append(line)
    return tuple(out)


def _cleanup_failed_worktree(
    root: Path,
    name: str,
    dest: Path,
    branch: str,
    *,
    preexisting: bool,
) -> tuple[str, str]:
    """Best-effort cleanup of a freshly created worktree on failure.

    Never removes a pre-existing/reused worktree. Returns ``("", "")`` when the
    worktree directory is gone, otherwise ``(str(dest), branch)`` so the caller
    can inspect the surviving directory."""
    from . import worktree

    if not preexisting:
        try:
            worktree.remove(root, name, force=True)
        except Exception:                                      # noqa: BLE001
            pass
    if not dest.exists():
        return "", ""
    return str(dest), branch


def remediate_findings(
    root: Path,
    cfg,
    report: SecurityAuditReport,
    selected_ids: Sequence[str],
    *,
    worktree_name: str = "",
    apply_fn=None,
) -> AuditPatchResult:
    """Apply fixes ONLY for ``selected_ids`` inside an isolated git worktree.

    Validates the ids against ``report``, refuses read-only ``plan`` mode,
    validates every finding path (containment, symlink/junction, protected),
    enforces the D14 unattended sandbox gate, creates the worktree via
    `worktree.create` (refusing non-git repositories cleanly), applies each fix
    inside it, and returns a redacted unified diff plus the worktree branch for
    review. Nothing is ever merged or committed back to the user's branch."""
    from . import sandbox, worktree

    root = Path(root).expanduser().resolve()
    selected = tuple(str(item) for item in selected_ids)
    if not selected:
        return AuditPatchResult((), "", "", (), False, "",
                                _clean_evidence("no finding ids selected"))
    known = {finding.finding_id for finding in report.findings}
    unknown = [item for item in selected if item not in known]
    if unknown:
        return AuditPatchResult(
            (), "", "", (), False, "",
            _clean_evidence("unknown finding id(s): " + ", ".join(unknown)))
    selected_findings = [finding for finding in report.findings
                         if finding.finding_id in set(selected)]

    mode = str(getattr(cfg, "permission_mode", "ask") or "ask").lower()
    approval = str(getattr(cfg, "approval_policy", "ask") or "ask").lower()

    # Read-only plan mode must never remediate.
    if mode == "plan":
        return AuditPatchResult(
            selected, "", "", (), False, "",
            _clean_evidence("remediation refused: permission_mode is plan (read-only)"))

    # WP-9019: an unattended run must not auto-accept an audit whose prose
    # the grounding gate flagged with MATERIAL hallucinations.
    if approval == "never" and auto_accept_blocked(report):
        return AuditPatchResult(
            selected, "", "", (), False, "",
            _clean_evidence(
                "remediation refused: grounding check flagged material "
                "hallucination(s) in the audit report; unattended "
                "auto-accept is blocked"))

    # Refuse a non-git repository cleanly (no worktree, no write).
    try:
        repo_root = worktree._root(root)                       # noqa: SLF001
    except worktree.WorktreeError as exc:
        return AuditPatchResult(selected, "", "", (), False, "",
                                _clean_evidence(f"not a git repository: {exc}"))
    try:
        repo_root = repo_root.resolve()
        rel_prefix = root.relative_to(repo_root).as_posix()
    except (OSError, ValueError):
        rel_prefix = ""
    if rel_prefix == ".":
        rel_prefix = ""

    # Validate every selected finding path before doing any work.
    for finding in selected_findings:
        if not _validate_remediation_path(root, finding.file, cfg):
            return AuditPatchResult(
                selected, "", "", (), False, "",
                _clean_evidence(
                    f"refusing to remediate unsafe finding path: {finding.file}"))

    # D14 unattended sandbox gate: a headless write needs an OS sandbox.
    sandbox.enforce_unattended_gate(
        cfg, permission_mode=mode, approval_policy=approval,
        requires_sandbox=(mode in ("workspace-write", "danger")
                          or approval == "never"),
        root=root)

    name = _safe_worktree_name(worktree_name)
    expected_dest = repo_root / ".pedacito" / "worktrees" / name
    preexisting = (
        expected_dest.exists()
        or expected_dest.is_symlink()
        or (expected_dest / ".git").exists()
    )
    if not preexisting:
        try:
            preexisting = worktree.branch_exists(root, name)
        except worktree.WorktreeError:
            preexisting = False
    try:
        dest = worktree.create(root, name, dirty_policy="refuse")
    except worktree.WorktreeError as exc:
        return AuditPatchResult(selected, "", "", (), False, "",
                                _clean_evidence(str(exc)))

    branch = worktree.branch_name(name)
    apply = apply_fn or _default_apply_fix
    apply_target = dest / rel_prefix if rel_prefix else dest
    validated_findings: list[AuditFinding] = []
    for finding in selected_findings:
        rel = _validate_remediation_path(apply_target, finding.file, cfg)
        if not rel:
            wt_path, wt_branch = _cleanup_failed_worktree(
                root, name, dest, branch, preexisting=preexisting)
            return AuditPatchResult(
                selected, wt_path, wt_branch, (), False, "",
                _clean_evidence(
                    f"refusing to remediate unsafe finding path: {finding.file}"))
        validated_findings.append(replace(finding, file=rel))

    changed: list[str] = []
    try:
        for finding in validated_findings:
            if apply(apply_target, finding, cfg):
                changed.append(finding.file)
    except Exception as exc:                                   # noqa: BLE001
        wt_path, wt_branch = _cleanup_failed_worktree(
            root, name, dest, branch, preexisting=preexisting)
        return AuditPatchResult(selected, wt_path, wt_branch,
                                tuple(dict.fromkeys(changed)), False, "",
                                _clean_evidence(
                                    f"apply failed: {type(exc).__name__}: {exc}"))

    files_changed = _worktree_changed_files(dest, cfg, rel_prefix)
    if not files_changed:
        files_changed = tuple(dict.fromkeys(changed))
    verified = _verify_fixed(apply_target, validated_findings)
    diff = _worktree_diff(dest, cfg, rel_prefix)
    return AuditPatchResult(selected, str(dest), branch, files_changed,
                            verified, diff, "")
