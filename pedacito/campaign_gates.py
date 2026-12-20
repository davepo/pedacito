"""WP-8402: zero-tool-loop review packets, tiered gates and escalation caps.

This module is the gate layer that wraps a :class:`~pedacito.campaign.WorkPackage`
between "applied" and "signed off". Three pieces, all deterministic and local
where possible:

1. :class:`ReviewPacket` / :class:`ReviewPacketBuilder` /
   :func:`build_review_packet` -- assemble a compact, bounded, *pre-filtered*
   packet from Pedacito's native observability stack (checkpoint + git diffs,
   verify/lang-gate/LSP/test outputs, autopsy, trace/prompt telemetry, and the
   ``perf_budget.json`` delta). Every text field passes through the canonical
   union secret scrubber (``safety.redact`` + ``security.redact_secrets_in_text``,
   i.e. ``security.scrub``), and the packet records ``redaction_hits`` plus a
   final ``redacted_clean`` re-scan.

2. :class:`TieredGateEvaluator` -- a **single bounded turn** sign-off. It passes
   ``tools=[]`` and a one-shot prompt contract to an injectable ``llm_caller``
   (or a default ``LLMClient`` adapter) and parses one structured verdict
   (``approved`` / ``rejected`` / ``needs_repair`` / ``escalate``). There is no
   multi-turn repo-exploration loop. :func:`make_gate_hook` adapts it to
   ``CampaignRunner(..., gate_hook=...)``.

3. :class:`RepairEscalationController` -- hard repair caps with a deterministic
   ``autofix``/``codemod`` ladder first, at most one escalation to a stronger
   profile, and a clean rollback to the last green ratchet/checkpoint with the
   failed candidate reference preserved and a structured operator notification.

4. :class:`ProfilePolicyEnforcer` -- resolves planner/worker/escalation/gate
   profiles via :mod:`pedacito.roles`, :mod:`pedacito.cost_router` and
   :mod:`pedacito.leases`, and enforces the hard local-only boundary when
   ``auto_route_allow_hosted`` is off.

Every heavy Pedacito import is lazy (inside functions/methods), so
``import pedacito`` cold startup is untouched.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# vocabulary
# --------------------------------------------------------------------------- #

GateTier = Literal["tier1", "tier2"]
GateVerdict = Literal[
    "approved", "rejected", "needs_repair", "escalate", "request_changes",
]

_GATE_VERDICTS: tuple[str, ...] = (
    "approved", "rejected", "needs_repair", "escalate", "request_changes",
)
_GATE_TIERS: tuple[str, ...] = ("tier1", "tier2")

# Bounds. A review packet is *compact*: each field is truncated deterministically
# (head-first) so a hostile or generated diff can never blow the gate prompt.
MAX_DIFF_CHARS = 6000
MAX_TEST_CHARS = 6000
MAX_ITEM_CHARS = 400
MAX_ITEMS = 50
DEFAULT_PROMPT_BUDGET = 16000
DEFAULT_GATE_MAX_TOKENS = 512

PACKET_SCHEMA = "pedacito.review-packet/1"

# The single-turn gate contract. The model is told, in the prompt itself, that
# it has no tools and exactly one turn -- the evaluator never offers tool calls.
_GATE_SYSTEM_PROMPT = (
    "You are Pedacito's single-turn campaign gate reviewer. This is a SINGLE "
    "TURN review: you have NO tools and cannot read the repository, run "
    "commands, or make follow-up requests. Decide from the pre-filtered review "
    "packet alone and reply with exactly one JSON object matching the schema. "
    "Never invent files, logs, secrets or commands; when the packet is not "
    "sufficient to approve, say so via the verdict instead of guessing. "
    "An optional linter/tool marked 'n/a (optional tool not installed)' is "
    "NEVER a rejection reason: a missing optional tool is not a failing gate. "
    "If the review packet's TEST OUTPUT shows passing tests, never claim that "
    "no test execution results were provided. A diff ending in "
    "'[truncated by packet budget]' was cut for SIZE, not missing: the "
    "CHANGED FILES list and TEST OUTPUT stay authoritative, so never reject "
    "solely because a diff is truncated. When the packet shows the work "
    "package's edits applied (changed files plus a diff) and green tests, an "
    "AUTOPSY entry from an earlier run claiming the edit was not applied is "
    "stale evidence, not a defect."
)

_GATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict"],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": list(_GATE_VERDICTS),
        },
        "reasons": {"type": "array", "items": {"type": "string"}},
        "required_fixes": {"type": "array", "items": {"type": "string"}},
        "risk_level": {
            "type": "string",
            "enum": ["low", "medium", "high", "critical"],
        },
    },
}

# Profile roles this module routes (``gate`` is a campaign-gates concept; the
# recovery rung in roles.py is ``escalate``).
_ROLE_KEYS = {
    "worker": "worker",
    "planner": "planner",
    "escalation": "escalate",
    "gate": "gate",
}

# High-stakes work packages are tier1: architecture/security/concurrency/release.
_TIER1_WORDS = (
    "security", "auth", "authentication", "authorization", "secret",
    "credential", "concurrency", "race", "deadlock", "thread", "async",
    "release", "architecture", "refactor", "migrat", "sandbox", "permission",
    "crypto", "encrypt", "injection", "boundary", "cross-cutting",
)

# Self-hosted runtime labels (mirrors config.endpoints._LOCAL_PROVIDER_LABELS).
# Anything NOT in this set is treated as a hosted provider indicator when a
# profile has no base_url of its own.
_LOCAL_PROVIDER_LABELS = frozenset((
    "local", "llamacpp", "llama.cpp", "lemonade", "lemond", "vllm", "lmstudio",
    "ollama", "strata", "avalon",
))

# Hostedness is an ENDPOINT property, never a model-id property: a local GGUF
# whose id starts with "google/gemma-...", "openai/gpt-oss-...", "qwen/..." or
# "deepseek/..." is served from the user's box and must stay local. Only an
# explicit hosted signal (a non-local provider label, an ``api_key_env``, or a
# non-default ``api_key``) marks a profile with no base_url of its own.


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #

class GateError(RuntimeError):
    """Base class for campaign-gate failures."""


class HostedRoutingBlockedError(GateError):
    """A hosted profile was requested while ``auto_route_allow_hosted`` is off.

    Raised (or a strict local fallback chosen) so a local-only run can never
    silently dispatch planner/worker/escalation/gate work to a hosted API."""


class RepairEscalationError(GateError):
    """Repair escalation exhausted its caps (reported, never raised by default)."""


# --------------------------------------------------------------------------- #
# secret redaction (canonical union scrubber + counters)
# --------------------------------------------------------------------------- #

def _scrub_text(text: Any, stats: dict[str, int]) -> str:
    """Redact one string through the canonical union and count hits.

    Equivalent to ``security.scrub`` / ``safety.scrub`` (``safety.redact`` then
    ``security.redact_secrets_in_text``), with the added redaction-hit count the
    review packet must carry.
    """
    raw = str(text or "")
    if not raw:
        return raw
    from . import safety, security

    redacted = safety.redact(raw)
    hits = redacted.count("[REDACTED]") - raw.count("[REDACTED]")
    final = security.redact_secrets_in_text(redacted)
    hits += final.count("<REDACTED_SECRET>") - redacted.count("<REDACTED_SECRET>")
    stats["hits"] += max(0, hits)
    return final


def _scrub_any(value: Any, stats: dict[str, int]) -> Any:
    """Recursively redact strings inside a JSON-ish payload (dicts/lists).

    Dict keys are redacted too -- a secret-shaped key can never pass through."""
    if isinstance(value, str):
        return _scrub_text(value, stats)
    if isinstance(value, dict):
        return {_scrub_text(k, stats): _scrub_any(v, stats)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_any(v, stats) for v in value]
    return value


def _truncate(text: str, cap: int) -> str:
    text = str(text or "")
    if len(text) <= cap:
        return text
    return text[:max(0, cap - 30)] + "\n...[truncated by packet budget]"


def _truncate_list(items: Any, cap: int = MAX_ITEMS,
                   item_cap: int = MAX_ITEM_CHARS) -> list[str]:
    out: list[str] = []
    for item in items or ():
        if len(out) >= cap:
            out.append(f"...[{max(0, len(list(items or ())) - cap)} more]")
            break
        out.append(_truncate(str(item), item_cap))
    return out


def _has_residual_secrets(text: str) -> bool:
    """True when the canonical secret scanner still finds a raw secret."""
    try:
        from . import security
        return bool(security.scan_text_for_secrets(text))
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# review packet
# --------------------------------------------------------------------------- #

@dataclass
class ReviewPacket:
    """A compact, bounded, fully redacted review packet for one work package."""

    schema: str = PACKET_SCHEMA
    wp_id: str = ""
    tier: GateTier = "tier2"
    project_root: str = ""
    is_git: bool = False
    changed_files: list[str] = field(default_factory=list)
    checkpoint_diff: str = ""
    git_diff: str = ""
    verify_findings: list[str] = field(default_factory=list)
    lang_gate_summaries: list[str] = field(default_factory=list)
    lsp_diagnostics: list[str] = field(default_factory=list)
    test_output: str = ""
    autopsy: dict[str, Any] = field(default_factory=dict)
    telemetry: dict[str, Any] = field(default_factory=dict)
    perf_budget_delta: dict[str, Any] = field(default_factory=dict)
    redaction_hits: int = 0
    redacted_clean: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "wp_id": self.wp_id,
            "tier": self.tier,
            "project_root": self.project_root,
            "is_git": bool(self.is_git),
            "changed_files": list(self.changed_files),
            "checkpoint_diff": self.checkpoint_diff,
            "git_diff": self.git_diff,
            "verify_findings": list(self.verify_findings),
            "lang_gate_summaries": list(self.lang_gate_summaries),
            "lsp_diagnostics": list(self.lsp_diagnostics),
            "test_output": self.test_output,
            "autopsy": dict(self.autopsy),
            "telemetry": dict(self.telemetry),
            "perf_budget_delta": dict(self.perf_budget_delta),
            "redaction_hits": int(self.redaction_hits),
            "redacted_clean": bool(self.redacted_clean),
        }

    def to_prompt_text(self, max_chars: int = DEFAULT_PROMPT_BUDGET) -> str:
        """A bounded, deterministic prompt rendering of the packet."""
        sections: list[str] = []
        sections.append(
            f"REVIEW PACKET wp={self.wp_id} tier={self.tier} "
            f"git={'yes' if self.is_git else 'no'}")
        if self.changed_files:
            sections.append("CHANGED FILES\n" + "\n".join(
                f"- {f}" for f in self.changed_files))
        if self.checkpoint_diff:
            sections.append("CHECKPOINT DIFF\n" + self.checkpoint_diff)
        if self.git_diff:
            sections.append("GIT DIFF\n" + self.git_diff)
        if self.verify_findings:
            sections.append("VERIFY FINDINGS\n" + "\n".join(
                f"- {f}" for f in self.verify_findings))
        if self.lang_gate_summaries:
            sections.append("LANG GATES\n" + "\n".join(
                f"- {s}" for s in self.lang_gate_summaries))
        if self.lsp_diagnostics:
            sections.append("LSP DIAGNOSTICS\n" + "\n".join(
                f"- {d}" for d in self.lsp_diagnostics))
        if self.test_output:
            sections.append("TEST OUTPUT\n" + self.test_output)
        if self.autopsy:
            sections.append("AUTOPSY\n" + json.dumps(
                self.autopsy, ensure_ascii=False, sort_keys=True, default=str))
        if self.telemetry:
            sections.append("TELEMETRY\n" + json.dumps(
                self.telemetry, ensure_ascii=False, sort_keys=True, default=str))
        if self.perf_budget_delta:
            sections.append("PERF BUDGET DELTA\n" + json.dumps(
                self.perf_budget_delta, ensure_ascii=False, sort_keys=True,
                default=str))
        text = "\n\n".join(sections)
        # Re-scrub the assembled text so even a directly constructed or mutated
        # packet cannot leak a secret through a field the builder did not scrub.
        text = _scrub_text(text, {"hits": 0})
        budget = max(1, int(max_chars or DEFAULT_PROMPT_BUDGET))
        if len(text) > budget:
            marker = "\n...[truncated: review packet budget]"
            text = text[: max(0, budget - len(marker))] + marker
        return text


_UNSET = object()


# --------------------------------------------------------------------------- #
# packet builder
# --------------------------------------------------------------------------- #

class ReviewPacketBuilder:
    """Assemble a :class:`ReviewPacket` from the native observability stack.

    Every collector is lazy and injectable: pass an explicit value (or a
    callable/object) for any field and the builder skips the corresponding
    filesystem/model work, which keeps the tests deterministic and offline.
    """

    def __init__(self, root: Path | str, *, cfg: Any = None,
                 wp: Any = None, tier: GateTier = "tier2"):
        self.root = Path(root)
        self.cfg = cfg
        self.wp = wp
        self.tier = tier

    # -- collectors ---------------------------------------------------------
    def _is_git(self) -> bool:
        try:
            from . import gitinfo
            return bool(gitinfo.is_repo(self.root))
        except Exception:
            return False

    def _collect_checkpoint_diff(self, checkpoint_id: str) -> str:
        if not checkpoint_id:
            return ""
        try:
            from . import checkpoints
            result = checkpoints.diff_checkpoint(
                self.root, checkpoint_id, against="workspace")
            return str(result.get("diff") or "")
        except Exception as exc:
            logger.debug("checkpoint diff failed: %s", exc)
            return ""

    def _collect_git_diff(self) -> str:
        if not self._is_git():
            return ""
        if not subprocess_list("git"):
            return ""
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.root), "diff", "--no-color", "--"],
                shell=False, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=10, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return (proc.stdout or "") + (proc.stderr or "")

    def _collect_changed_files(self, checkpoint_id: str,
                               git_diff: str) -> list[str]:
        out: list[str] = []
        if checkpoint_id:
            try:
                from . import checkpoints
                result = checkpoints.diff_checkpoint(
                    self.root, checkpoint_id, against="workspace")
                for f in result.get("changed") or ():
                    if f and f not in out:
                        out.append(f)
            except Exception:
                pass
        for line in str(git_diff or "").splitlines():
            if not line.startswith("+++") and not line.startswith("---"):
                continue
            path = line[4:].strip()
            if path.startswith("b/") or path.startswith("a/"):
                path = path[2:]
            if path and path not in ("/dev/null",) and path not in out:
                out.append(path)
        # H5-11: the runner's authoritative changed-files list is fresh
        # post-apply evidence even when the checkpoint/git diff collectors
        # come up empty (e.g. a worktree whose checkpoint store lives at the
        # campaign root). Never let the packet claim "nothing changed".
        for f in (getattr(self.wp, "changed_files", None) or []):
            f = str(f or "").strip()
            if f and f not in out:
                out.append(f)
        return out[:MAX_ITEMS]

    def _collect_verify(self) -> list[str]:
        # verify.py's `check` needs an agent + dry-run results; the caller
        # supplies findings (or an agent) when they exist. Default: none.
        return []

    def _collect_lang_gates(self, changed: list[str]) -> list[str]:
        if not changed or self.cfg is None:
            return []
        try:
            from . import lang_gates
            results = lang_gates.run_lang_gates(
                self.root, changed, cfg=self.cfg)
        except Exception as exc:
            logger.debug("lang gates failed: %s", exc)
            return []
        summaries: list[str] = []
        for r in results:
            status = str(getattr(r, "status", "") or "")
            if status == "passed":
                continue
            if status == "unavailable":
                # CLI-08: an optional tool that is missing/uninstalled is
                # 'n/a', never a failing gate the reviewer can reject on.
                summaries.append(
                    f"{getattr(r, 'tool', '')}: n/a (optional tool not "
                    f"installed) -- {getattr(r, 'raw_summary', '')}")
                continue
            summaries.append(
                f"{getattr(r, 'tool', '')}: {status} -- "
                f"{getattr(r, 'raw_summary', '')}")
        return summaries

    def _collect_lsp(self, changed: list[str]) -> list[str]:
        if not changed or self.cfg is None:
            return []
        if not (getattr(self.cfg, "lsp_diagnostics_gate", False)
                and getattr(self.cfg, "allow_lsp", False)):
            return []
        try:
            import time
            from . import env_resolve, lsp
            environment = env_resolve.resolve_environment(self.root)
            deadline = time.monotonic() + 30.0
            status, diagnostics = lsp.collect_gate_diagnostics(
                self.root, changed, cfg=self.cfg, environment=environment,
                deadline=deadline)
        except Exception as exc:
            logger.debug("lsp gate failed: %s", exc)
            return []
        if status != "ok":
            return []
        return [f"{d.file}:{d.line}: {d.message}" for d in diagnostics]

    def _collect_autopsy(self, autopsy_result: Any) -> dict[str, Any]:
        try:
            from . import autopsy as autopsy_mod
            if autopsy_result is _UNSET or autopsy_result is None:
                autopsy_result = autopsy_mod.autopsy(self.root, "last")
            payload = dict(autopsy_mod.payload(autopsy_result))
        except Exception as exc:
            logger.debug("autopsy failed: %s", exc)
            return {}
        # WP-8522 / BUG-005: a cleanly-completed run leaves no typed failure
        # evidence, so the deterministic autopsy reports category='unknown',
        # incomplete=True. In the review-packet context (the WP reached the
        # gate, i.e. it applied) that is a *clean* WP, not a crash -- rewrite
        # it so the zero-tool-loop reviewer never rejects a valid WP on a
        # misleading autopsy.
        if payload.get("category") == "unknown" and payload.get("incomplete"):
            return {
                "category": "clean",
                "evidence": [],
                "next_steps": [],
                "incomplete": False,
                "status": "ok",
            }
        return payload

    def _collect_telemetry(self, trace: Any, prompt_report: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        try:
            from . import trace_store
            if trace is _UNSET or trace is None:
                trace = trace_store.build_execution_trace(self.root)
            data = trace_store.trace_to_dict(trace)
            tokens_in = sum(int(s.get("tokens_in") or 0)
                            for s in data.get("spans") or [])
            tokens_out = sum(int(s.get("tokens_out") or 0)
                             for s in data.get("spans") or [])
            cache_read = sum(int(s.get("cache_read_tokens") or 0)
                             for s in data.get("spans") or [])
            out["trace"] = {
                "model": data.get("model", ""),
                "provider": data.get("provider", ""),
                "total_duration_ms": data.get("total_duration_ms", 0.0),
                "kv_cache_hit_pct": data.get("kv_cache_hit_pct", 0.0),
                "prefix_hash": data.get("prefix_hash", ""),
                "autopsy_category": data.get("autopsy_category", ""),
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "cache_read_tokens": cache_read,
            }
        except Exception as exc:
            logger.debug("trace telemetry failed: %s", exc)
        try:
            from . import prompt_inspect
            if prompt_report is _UNSET or prompt_report is None:
                prompt_report = prompt_inspect.latest_report(self.root)
            if prompt_report is not None:
                meta = prompt_inspect.trace_metadata(prompt_report)
                out["prompt"] = {
                    "prefix_hash": meta.get("prefix_hash", ""),
                    "prefix_boundary_idx": meta.get("prefix_boundary_idx", 2),
                    "sections": meta.get("sections", []),
                    "schema_actions": meta.get("schema_actions", []),
                }
        except Exception as exc:
            logger.debug("prompt telemetry failed: %s", exc)
        return out

    def _collect_perf_budget(self, perf_budget: Any,
                             baseline: dict[str, Any] | None) -> dict[str, Any]:
        if perf_budget is not _UNSET and perf_budget is not None:
            data = perf_budget
        else:
            data = self._read_perf_budget_file()
        if not isinstance(data, dict):
            return {}
        delta: dict[str, Any] = {}
        if baseline:
            for key, value in data.items():
                if isinstance(value, (int, float)) and key in baseline:
                    try:
                        delta[key] = value - float(baseline[key])
                    except (TypeError, ValueError):
                        pass
        return {"budget": data, "baseline": dict(baseline or {}), "delta": delta}

    def _read_perf_budget_file(self) -> dict[str, Any]:
        path = self.root / "perf_budget.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _collect_test_output(self, wp: Any) -> str:
        """The real executed test evidence from the work package, used when the
        caller did not pass an explicit ``test_output`` (CLI-08): the WP's
        declared ``test_command`` plus its captured ``_test_output``, so the
        gate always sees the tests that actually ran. When there are zero test
        files on disk, the suite is marked honestly skipped instead of leaving
        a suspicious empty failure section (WP-8522 / BUG-005)."""
        if wp is None:
            return ""
        micro = getattr(wp, "micro_facts", None)
        micro = micro if isinstance(micro, dict) else {}
        command = str(getattr(wp, "test_command", "") or "").strip()
        output = str(micro.get("_test_output") or "").strip()
        no_test_files = not self._has_test_files_on_disk()
        if not command and not output:
            return ("skipped (no test files exist on disk yet)"
                    if no_test_files else "")
        parts: list[str] = []
        if command:
            parts.append(f"command: {command}")
        if output:
            parts.append(output)
        elif no_test_files:
            parts.append("skipped (no test files exist on disk yet)")
        return "\n".join(parts)

    def _has_test_files_on_disk(self) -> bool:
        """Best-effort (never raising) probe: does the project have any test
        file on disk? Backed by :func:`pedacito.campaign.has_test_files`."""
        try:
            from .campaign import has_test_files
            return bool(has_test_files(self.root))
        except Exception:
            return True

    # -- build --------------------------------------------------------------
    def build(
        self,
        *,
        checkpoint_id: str = "",
        test_output: Any = _UNSET,
        autopsy_result: Any = _UNSET,
        trace: Any = _UNSET,
        prompt_report: Any = _UNSET,
        perf_budget: Any = _UNSET,
        perf_budget_baseline: dict[str, Any] | None = None,
        verify_findings: Any = _UNSET,
        lang_gate_summaries: Any = _UNSET,
        lsp_diagnostics: Any = _UNSET,
        git_diff: Any = _UNSET,
        checkpoint_diff: Any = _UNSET,
        changed_files: Any = _UNSET,
        tier: GateTier | None = None,
    ) -> ReviewPacket:
        """Collect and build the packet, redacting every text field."""
        stats: dict[str, int] = {"hits": 0}

        is_git = self._is_git()

        if checkpoint_diff is _UNSET:
            checkpoint_diff = self._collect_checkpoint_diff(checkpoint_id)
        if git_diff is _UNSET:
            git_diff = self._collect_git_diff()
        if changed_files is _UNSET:
            changed_files = self._collect_changed_files(checkpoint_id, git_diff)

        if verify_findings is _UNSET:
            verify_findings = self._collect_verify()
        if lang_gate_summaries is _UNSET:
            lang_gate_summaries = self._collect_lang_gates(
                list(changed_files or []))
        if lsp_diagnostics is _UNSET:
            lsp_diagnostics = self._collect_lsp(list(changed_files or []))
        if test_output is _UNSET:
            test_output = self._collect_test_output(self.wp)

        autopsy = self._collect_autopsy(autopsy_result)
        # H5-11: a stale autopsy from an earlier run (incomplete / unknown,
        # e.g. "edit not applied" after an interrupted task) must not
        # false-fail a WP whose FRESH post-apply diff and changed-files list
        # prove the edits landed. The deterministic diff evidence wins.
        if autopsy and (autopsy.get("incomplete")
                        or str(autopsy.get("category") or "")
                        in ("", "unknown")):
            if changed_files and (checkpoint_diff or git_diff):
                autopsy = {
                    "category": "clean",
                    "evidence": [],
                    "next_steps": [],
                    "incomplete": False,
                    "status": "ok",
                    "note": "stale incomplete autopsy superseded by fresh "
                            "post-apply diff evidence",
                }
        telemetry = self._collect_telemetry(trace, prompt_report)
        perf = self._collect_perf_budget(perf_budget, perf_budget_baseline)

        wp = self.wp
        wp_id = str(getattr(wp, "wp_id", "") or "") if wp is not None else ""
        chosen_tier = tier or self.tier or "tier2"

        packet = ReviewPacket(
            schema=PACKET_SCHEMA,
            wp_id=_scrub_text(wp_id, stats),
            tier=chosen_tier,
            project_root=_scrub_text(str(self.root), stats),
            is_git=is_git,
            changed_files=[_scrub_text(f, stats)
                           for f in _truncate_list(changed_files)],
            checkpoint_diff=_truncate(
                _scrub_text(checkpoint_diff, stats), MAX_DIFF_CHARS),
            git_diff=_truncate(_scrub_text(git_diff, stats), MAX_DIFF_CHARS),
            verify_findings=[_scrub_text(f, stats)
                             for f in _truncate_list(verify_findings)],
            lang_gate_summaries=[_scrub_text(s, stats)
                                 for s in _truncate_list(lang_gate_summaries)],
            lsp_diagnostics=[_scrub_text(d, stats)
                             for d in _truncate_list(lsp_diagnostics)],
            test_output=_truncate(_scrub_text(test_output, stats),
                                  MAX_TEST_CHARS),
            autopsy=_scrub_any(autopsy, stats),
            telemetry=_scrub_any(telemetry, stats),
            perf_budget_delta=_scrub_any(perf, stats),
            redaction_hits=int(stats["hits"]),
            redacted_clean=True,
        )
        packet.redacted_clean = not _has_residual_secrets(
            json.dumps(packet.to_dict(), ensure_ascii=False, default=str))
        return packet


def build_review_packet(root: Path | str, **kwargs: Any) -> ReviewPacket:
    """Convenience wrapper: build one :class:`ReviewPacket` for ``root``."""
    builder = ReviewPacketBuilder(root, cfg=kwargs.pop("cfg", None),
                                  wp=kwargs.pop("wp", None),
                                  tier=kwargs.pop("tier", "tier2"))
    return builder.build(**kwargs)


def subprocess_list(name: str) -> bool:
    import shutil
    return shutil.which(name) is not None


# --------------------------------------------------------------------------- #
# tier classification
# --------------------------------------------------------------------------- #

def classify_tier(wp: Any) -> GateTier:
    """tier1 for high-stakes (architecture/security/concurrency/release) WPs,
    tier2 for routine work. Deterministic keyword/extension heuristic."""
    text = " ".join([
        str(getattr(wp, "title", "") or ""),
        str(getattr(wp, "description", "") or ""),
        " ".join(str(f) for f in (getattr(wp, "target_files", None) or [])),
    ]).lower()
    if any(word in text for word in _TIER1_WORDS):
        return "tier1"
    return "tier2"


# --------------------------------------------------------------------------- #
# gate decision / evaluator
# --------------------------------------------------------------------------- #

@dataclass
class GateDecision:
    """One parsed gate verdict."""

    verdict: GateVerdict
    tier: GateTier = "tier2"
    reasons: list[str] = field(default_factory=list)
    required_fixes: list[str] = field(default_factory=list)
    risk_level: str = "medium"
    profile_used: str = ""
    token_usage: dict[str, Any] = field(default_factory=dict)
    raw: str = ""

    @property
    def approved(self) -> bool:
        return self.verdict == "approved"

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "tier": self.tier,
            "reasons": list(self.reasons),
            "required_fixes": list(self.required_fixes),
            "risk_level": self.risk_level,
            "profile_used": self.profile_used,
            "token_usage": dict(self.token_usage),
        }


_VERDICT_ALIASES = {
    "approved": "approved", "approve": "approved", "pass": "approved",
    "ok": "approved", "accept": "approved", "accepted": "approved",
    "rejected": "rejected", "reject": "rejected", "deny": "rejected",
    "denied": "rejected", "fail": "rejected", "failed": "rejected",
    "no": "rejected", "needs_repair": "needs_repair", "repair": "needs_repair",
    "needs-repair": "needs_repair", "needs repair": "needs_repair",
    "fix": "needs_repair", "escalate": "escalate", "escalation": "escalate",
    "request_changes": "request_changes",
    "request changes": "request_changes",
    "request-changes": "request_changes",
    "needs changes": "request_changes",
}

# The clean fail-closed reason used whenever the judge output is empty,
# truncated, or unparseable (BUG-006): never leak raw reasoning, never approve.
_UNPARSEABLE_REASON = (
    "Review gate returned unparseable verdict; requiring explicit re-review "
    "or operator sign-off."
)

# H5-12: the one JSON-only reminder sent when the first verdict is unparseable.
_JSON_RETRY_REMINDER = (
    "Your previous reply could not be parsed as a gate verdict. Reply again "
    "with ONLY one JSON object -- no prose, no code fences -- matching: "
    '{"verdict": "approved|rejected|needs_repair|escalate|request_changes", '
    '"reasons": ["..."], "required_fixes": ["..."], '
    '"risk_level": "low|medium|high|critical"}. '
    "Base the verdict on the same review packet."
)

# H5-12: the caveat attached when deterministic evidence carries the approval
# after the judge stayed unparseable through the one retry.
_DETERMINISTIC_FALLBACK_REASON = (
    "Review gate verdict was unparseable after one JSON-only retry; approved "
    "on deterministic evidence (edits applied, no failing gates, no test "
    "failures). Caveat: operator sign-off recommended."
)


def _test_output_green(text: Any) -> bool | None:
    """True when captured test output shows a green run, False when it shows
    a failure, None when there is no usable signal (absent/skipped output).
    Zero-count forms ("0 failed", "# fail 0", "errors: 0") are NOT failures."""
    t = str(text or "").strip()
    if not t or t.lower().startswith("skipped"):
        return None
    low = t.lower()
    # Nonzero failure counts win over any pass markers.
    for m in re.finditer(
            r"(\d+)\s+(?:tests?\s+)?(?:failed|failing|failures?|errors?)\b",
            low):
        if int(m.group(1)) > 0:
            return False
    for m in re.finditer(
            r"\b(?:failed|failing|failures?|errors?|fail)\s*[:=]?\s*(\d+)",
            low):
        if int(m.group(1)) > 0:
            return False
    if re.search(r"\bnot ok\b|traceback|assertionerror|\bexit [1-9]\d*\b",
                 low):
        return False
    if re.search(r"\b(?:failed|failure|error)\b", low):
        return False
    if re.search(r"\b(?:passed|pass|ok|success(?:ful|fully)?)\b|✓", low):
        return True
    return None


def _deterministic_green(packet: ReviewPacket) -> bool:
    """H5-12 fallback predicate: the work landed AND every deterministic gate
    is green with no explicit defect. Any failing signal (verify findings, a
    real lang-gate failure, LSP diagnostics, a typed autopsy failure, red
    tests) refuses the fallback -- it can never override a concrete defect."""
    if not (packet.changed_files or packet.checkpoint_diff or packet.git_diff):
        return False
    if packet.verify_findings:
        return False
    for summary in packet.lang_gate_summaries:
        if "n/a" not in str(summary):
            return False
    if packet.lsp_diagnostics:
        return False
    autopsy = packet.autopsy or {}
    category = str(autopsy.get("category") or "")
    if category and category not in ("clean", "unknown"):
        return False
    if autopsy.get("incomplete"):
        return False
    if _test_output_green(packet.test_output) is False:
        return False
    return True


_THINK_CLOSE_RE = re.compile(r"</think(?:ing)?>", re.IGNORECASE)
_BRACKET_THINK_CLOSE_RE = re.compile(r"\[/thinking\]", re.IGNORECASE)


def _strip_thinking(text: str) -> str:
    """Remove ``<think>...</think>`` / ``[thinking]...[/thinking]`` reasoning
    blocks (and any unclosed opening block) so chain-of-thought can never leak
    into JSON parsing or into ``GateDecision.reasons`` (BUG-006 / R-402).

    Hosted models (Gemini/DeepSeek) occasionally wrap the verdict in a
    reasoning block with a slightly different spelling, so every variant is
    stripped before JSON extraction or bare-text reading."""
    body = str(text or "")
    # Closed reasoning blocks: drop the tags AND their content.
    body = re.sub(r"<think(?:ing)?>.*?</think(?:ing)?>", "", body,
                  flags=re.DOTALL | re.IGNORECASE)
    body = re.sub(r"\[thinking\].*?\[/thinking\]", "", body,
                  flags=re.DOTALL | re.IGNORECASE)
    # An unclosed opening tag swallows everything after it (it is a reasoning
    # dump, not a verdict).
    body = re.sub(r"<think(?:ing)?>.*$", "", body,
                  flags=re.DOTALL | re.IGNORECASE)
    body = re.sub(r"\[thinking\].*$", "", body,
                  flags=re.DOTALL | re.IGNORECASE)
    # Stray closing tags are dropped.
    body = _THINK_CLOSE_RE.sub("", body)
    body = _BRACKET_THINK_CLOSE_RE.sub("", body)
    return body


def _strip_fences(text: str) -> str:
    """Remove leading/trailing Markdown code fences (```, ````, ~~~) and any
    language tag, so a fenced JSON reply parses no matter the fence length."""
    body = str(text or "").strip()
    lines = body.splitlines()
    while lines and re.match(r"^\s*(```+|~~~+)\s*[A-Za-z0-9_+.-]*\s*$", lines[0]):
        lines = lines[1:]
    while lines and re.match(r"^\s*(```+|~~~+)\s*$", lines[-1]):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _extract_json(text: str) -> Any:
    body = _strip_fences(text)
    if not body:
        return None
    start = body.find("{")
    end = body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(body[start:end + 1])
    except ValueError:
        return None


_VERDICT_KEYS = ("verdict", "decision")


def _verdict_field(data: dict[str, Any]) -> Any:
    """The verdict value from a parsed JSON object, accepting ``verdict`` or
    ``decision`` keys case-insensitively so Gemini/DeepSeek replies whose
    object uses ``{"decision": "approved"}`` (or ``{"VERDICT": ...}``) parse."""
    if not isinstance(data, dict):
        return None
    for raw_key, value in data.items():
        if str(raw_key).strip().lower() in _VERDICT_KEYS:
            return value
    return None


def _recognised_verdict(value: Any) -> bool:
    """True when ``value`` is an explicit verdict (alias match), not the
    fail-closed default."""
    key = str(value or "").strip().lower()
    if not key:
        return False
    if key in _VERDICT_ALIASES:
        return True
    return any(re.search(r"\b" + re.escape(alias) + r"\b", key)
               for alias in _VERDICT_ALIASES)


def _normalise_verdict(value: Any) -> GateVerdict:
    key = str(value or "").strip().lower()
    if key in _VERDICT_ALIASES:
        return _VERDICT_ALIASES[key]  # type: ignore[return-value]
    # Word-boundary match so a reasoning sentence can never trip an alias like
    # "ok"/"pass" inside an unrelated word ("looking", "passage") (BUG-006).
    for alias, canonical in _VERDICT_ALIASES.items():
        if re.search(r"\b" + re.escape(alias) + r"\b", key):
            return canonical  # type: ignore[return-value]
    return "request_changes"   # fail closed on an unparseable verdict


def _bare_text_verdict(text: str) -> tuple[GateVerdict, bool]:
    """A strict verdict reading of a non-JSON reply.

    Only a short, clean reply that is essentially just a verdict word (or a
    word-boundary alias) is accepted. A longer sentence of reasoning -- even
    one that asks what the verdict "likely" is, or contains a verdict word as
    a substring -- fails closed to ``request_changes`` (BUG-006).
    """
    raw = " ".join(str(text or "").split()).strip()
    if not raw:
        return "request_changes", False
    if "?" in raw or len(raw) > 60:
        return "request_changes", False
    # H5-12: a hedged short reply ("probably approved") is not a clear
    # verdict -- fail closed instead of substring-approving it.
    if _PROSE_HEDGE_RE.search(raw):
        return "request_changes", False
    clean = raw.lower().strip(".!;:")
    if not clean:
        return "request_changes", False
    if clean in _VERDICT_ALIASES:
        return _VERDICT_ALIASES[clean], True  # type: ignore[return-value]
    found: set[str] = set()
    for alias, canonical in _VERDICT_ALIASES.items():
        m = re.search(r"\b" + re.escape(alias) + r"\b", clean)
        if m:
            prefix = clean[max(0, m.start() - 24):m.start()]
            if _PROSE_NEGATION_RE.search(prefix):
                return "request_changes", False
            found.add(canonical)
    if len(found) == 1:
        return next(iter(found)), True  # type: ignore[return-value]
    # Zero aliases, or two conflicting verdict words: not a clear verdict.
    return "request_changes", False


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    text = str(value or "").strip()
    return [text] if text else []


# H5-12: clear verdict declarations in review prose. Only an explicit,
# unhedged, unnegated declaration is extracted; questions, hedges and
# conflicting declarations stay unparseable (fail closed, then one retry).
_PROSE_HEDGE_RE = re.compile(
    r"\b(?:likely|probably|possibly|maybe|might|unclear|unsure|"
    r"not sure|cannot decide|can't decide|hard to say|seems?|appears?|"
    r"looks like|suggests?)\b", re.IGNORECASE)
_PROSE_NEGATION_RE = re.compile(
    r"\b(?:not|never|cannot|can't|don't|do not|doesn't|does not|"
    r"wouldn't|would not|won't|will not|isn't|is not|no)\s+$",
    re.IGNORECASE)
_PROSE_VERDICT_WORDS = {
    "approved": "approved", "approve": "approved", "pass": "approved",
    "passed": "approved", "accept": "approved", "accepted": "approved",
    "lgtm": "approved",
    "rejected": "rejected", "reject": "rejected", "deny": "rejected",
    "denied": "rejected", "fail": "rejected", "failed": "rejected",
    "needs_repair": "needs_repair", "needs repair": "needs_repair",
    "repair": "needs_repair",
    "escalate": "escalate",
    "request_changes": "request_changes",
    "request changes": "request_changes",
}
_PROSE_DECLARATION_RES = (
    # "Verdict: PASS", "the decision is approved", "verdict = reject"
    re.compile(
        r"\b(?:verdict|decision)\s*(?:is\s*|[:=\-]\s*)"
        r"(approved|approve|pass|passed|rejected|reject|fail|failed|"
        r"needs_repair|needs repair|repair|escalate|request_changes|"
        r"request changes)\b", re.IGNORECASE),
    # "I approve", "we reject this change"
    re.compile(r"\b(?:i|we)\s+(?:hereby\s+)?"
               r"(approve|accept|reject|deny)\b", re.IGNORECASE),
    # "this work package is approved"
    re.compile(
        r"\b(?:this|the)\s+(?:work package|wp|change|diff|patch|"
        r"submission)\s+is\s+(approved|accepted|rejected)\b", re.IGNORECASE),
    # A leading verdict word followed by punctuation: "APPROVE. The diff ..."
    re.compile(
        r"^\s*(approved|approve|pass|rejected|reject|fail|needs repair|"
        r"request changes)\s*[.!:\-]", re.IGNORECASE),
    # Review shorthand.
    re.compile(r"\b(lgtm)\b", re.IGNORECASE),
)


def _prose_verdict(text: str) -> tuple[GateVerdict, bool]:
    """Extract a clear PASS/APPROVE/FAIL/REJECT declaration from review prose
    (H5-12). A question, a hedge ("likely", "probably"), a negation or two
    conflicting declarations is ambiguous: returns ``matched=False`` so the
    caller fails closed (and may retry once with a JSON-only reminder)."""
    raw = " ".join(str(text or "").split()).strip()
    if not raw or len(raw) > 600 or "?" in raw:
        return "request_changes", False
    if _PROSE_HEDGE_RE.search(raw):
        return "request_changes", False
    found: set[str] = set()
    for pattern in _PROSE_DECLARATION_RES:
        for m in pattern.finditer(raw):
            word = str(m.group(1) or "").strip().lower()
            verdict = _PROSE_VERDICT_WORDS.get(word)
            if verdict is None:
                continue
            prefix = raw[max(0, m.start() - 24):m.start()]
            if _PROSE_NEGATION_RE.search(prefix):
                continue
            found.add(verdict)
    if len(found) == 1:
        return next(iter(found)), True  # type: ignore[return-value]
    return "request_changes", False


def parse_gate_verdict(raw: Any) -> GateDecision:
    """Parse a structured verdict from a model reply (JSON or bare text).

    Chain-of-thought is stripped first; an empty, truncated or unparseable
    reply fails closed to ``request_changes`` (never ``approved``) with a
    clean reason and zero raw reasoning leaked into ``reasons`` (BUG-006)."""
    if isinstance(raw, dict):
        text = str(raw.get("text") or raw.get("content") or "")
        usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    else:
        text = str(raw or "")
        usage = {}
    # Strip reasoning BEFORE JSON extraction AND before reasons are built.
    text = _strip_thinking(text)
    data = _extract_json(text)
    if isinstance(data, dict):
        raw_verdict = _verdict_field(data)
        if not _recognised_verdict(raw_verdict):
            verdict: GateVerdict = "request_changes"
            reasons = [_UNPARSEABLE_REASON]
            fixes: list[str] = []
        else:
            verdict = _normalise_verdict(raw_verdict)
            reasons = _as_str_list(data.get("reasons"))
            fixes = _as_str_list(data.get("required_fixes")
                                 or data.get("required_fix")
                                 or data.get("fixes"))
        risk = str(data.get("risk_level") or "medium").strip().lower()
    else:
        verdict, matched = _bare_text_verdict(text)
        if not matched:
            # H5-12: a clear, unhedged verdict declaration in longer review
            # prose ("Verdict: PASS. The diff matches ...") is a real verdict.
            verdict, matched = _prose_verdict(text)
        if matched:
            reasons = [_truncate(text.strip(), MAX_ITEM_CHARS)] \
                if text.strip() else []
            fixes = []
        else:
            verdict = "request_changes"
            reasons = [_UNPARSEABLE_REASON]
            fixes = []
        risk = "medium"
    if risk not in ("low", "medium", "high", "critical"):
        risk = "medium"
    return GateDecision(
        verdict=verdict,
        reasons=reasons,
        required_fixes=fixes,
        risk_level=risk,
        token_usage=usage,
        raw=text,
    )


def _default_llm_caller(cfg: Any, profile: str = "") -> Callable[..., Any]:
    """A callable ``(messages, max_tokens, schema, tools) -> str`` over
    :class:`~pedacito.llm.LLMClient`. ``tools`` is accepted for the uniform
    contract but deliberately ignored -- the gate is single-turn, no tools.

    When ``profile`` names a configured role profile (``roles.gate``) that
    differs from the active profile, the client is built from that profile's
    derived config so the gate actually runs on the configured model (R-402).
    Real per-call token/cost usage is captured through the client's ``on_call``
    hook and exposed on the returned callable as ``_gate_usage``."""
    from . import roles as roles_mod
    from .llm import LLMClient

    client_cfg = cfg
    profile = str(profile or "").strip()
    active = str(getattr(cfg, "active_profile", "") or "").strip()
    if profile and profile != active:
        try:
            derived = roles_mod.derive_config(cfg, profile)
            if derived is not None:
                client_cfg = derived
        except Exception as exc:
            from . import model_policy as mp
            if isinstance(exc, mp.ModelPolicyError):
                raise
            pass
    # WP-9306 §3: gate calls inherit the root economy execution state (same
    # root allowances; never a fresh budget). Opt-in: inert without
    # cfg._economy_execution_state.
    try:
        from .tools.navigation import inherit_economy_state
        inherit_economy_state(cfg, client_cfg)
    except Exception:
        pass
    client = LLMClient(client_cfg)
    state: dict[str, Any] = {"usage": {}, "model": "", "provider": "",
                             "hosted": False}

    def _on_call(rec: Any) -> None:
        rec = rec or {}
        state["usage"] = {
            "prompt_tokens": int(rec.get("prompt_tokens") or 0),
            "completion_tokens": int(rec.get("completion_tokens") or 0),
            "cached_tokens": int(rec.get("cached_tokens") or 0),
            "cost": float(rec.get("cost") or 0.0),
        }
        state["model"] = str(rec.get("model") or "")
        state["provider"] = str(rec.get("provider") or "")
        state["hosted"] = bool(rec.get("hosted"))

    try:
        client.on_call = _on_call
    except Exception:
        pass

    def caller(messages: list[dict], max_tokens: int,
               schema: dict | None, tools: tuple) -> str:
        del tools
        # WP-9306 §3: the gate's single-turn judge call is admitted against
        # the root provider-attempt bound BEFORE it is sent (opt-in; a
        # refusal fails the gate closed rather than spending over the bound).
        try:
            from .tools.navigation import economy_state
            from .session_ctx import ECONOMY_ADMISSION_REQUEST
            _eco = economy_state(client_cfg)
            if _eco is not None and not _eco.admit(ECONOMY_ADMISSION_REQUEST):
                raise RuntimeError(
                    "economy execution bound reached: the provider-attempt "
                    "limit for this root task is reached")
        except RuntimeError:
            raise
        except Exception:
            pass
        # BUG-006: the gate judge is a structured-JSON call, so thinking is
        # disabled (matching WP-8105) to keep chain-of-thought out of the
        # verdict and the reasons.
        return client.chat(messages, max_tokens=max_tokens, json_schema=schema,
                           disable_thinking=True)

    # Expose the captured usage (and the client) so the evaluator can attach
    # the real token usage to the decision and log the call (R-402).
    caller._gate_usage = state  # type: ignore[attr-defined]
    caller._gate_client = client  # type: ignore[attr-defined]
    return caller


class TieredGateEvaluator:
    """Single-turn Tier 1 / Tier 2 sign-off over a :class:`ReviewPacket`.

    ``llm_caller`` is ``(messages, max_tokens, schema, tools) -> str`` and is
    invoked once per evaluation, always with ``tools=()`` -- plus at most ONE
    JSON-only reminder retry when the first verdict is unparseable (H5-12).
    There is no repository exploration loop and no multi-turn negotiation.
    """

    def __init__(self, *, cfg: Any = None,
                 llm_caller: Callable[..., Any] | None = None,
                 profile_used: str = "",
                 packet_budget: int = DEFAULT_PROMPT_BUDGET,
                 max_tokens: int = DEFAULT_GATE_MAX_TOKENS,
                 enforcer: "ProfilePolicyEnforcer | None" = None,
                 root: Path | str | None = None):
        self.cfg = cfg
        self._caller = llm_caller
        self.profile_used = profile_used
        self.packet_budget = packet_budget
        self.max_tokens = max_tokens
        self.enforcer = enforcer
        self.root = Path(root) if root else None
        self.turns = 0

    @property
    def llm_caller(self) -> Callable[..., Any]:
        if self._caller is None:
            self._caller = _default_llm_caller(self.cfg, self.profile_used)
        return self._caller

    def _resolve_enforcer(self) -> "ProfilePolicyEnforcer | None":
        if self.enforcer is not None:
            return self.enforcer
        if self.cfg is not None:
            self.enforcer = ProfilePolicyEnforcer(self.cfg)
            return self.enforcer
        return None

    def _emit_gate_call(self, root: Path | str, session_id: str,
                        profile: str, decision: GateDecision,
                        meta: dict[str, Any]) -> None:
        """Log the gate's model call to the session EventLog (R-402)."""
        try:
            from . import events as events_mod
            log = events_mod.get(root, self.cfg)
            payload: dict[str, Any] = {
                "site": "gate",
                "profile": str(profile or ""),
                "verdict": decision.verdict,
                "tier": decision.tier,
                "model": str(meta.get("model") or ""),
                "provider": str(meta.get("provider") or ""),
                "hosted": bool(meta.get("hosted") or False),
            }
            for key in ("prompt_tokens", "completion_tokens",
                        "cached_tokens", "cost"):
                if key in decision.token_usage:
                    payload[key] = decision.token_usage[key]
            log.emit("call", session_id=str(session_id or ""), **payload)
        except Exception:
            pass

    def evaluate(self, packet: ReviewPacket, *, wp: Any = None,
                 tier: GateTier | None = None,
                 root: Path | str | None = None,
                 session_id: str = "") -> GateDecision:
        chosen_tier = tier or packet.tier or "tier2"

        # Hard local-only boundary + policy check on the live gate call path.
        enforcer = self._resolve_enforcer()
        gate_profile = self.profile_used or ""
        if enforcer is not None:
            gate_profile = enforcer.enforce_local_profile(
                "gate", self.profile_used) or gate_profile
            enforcer.enforce_transition("gate:run", "", gate_profile)

        prompt = packet.to_prompt_text(self.packet_budget)
        stats: dict[str, int] = {"hits": 0}
        wp_label = ""
        if wp is not None:
            wp_id = _scrub_text(getattr(wp, "wp_id", "") or "", stats)
            wp_title = _scrub_text(getattr(wp, "title", "") or "", stats)
            wp_desc = _scrub_text(getattr(wp, "description", "") or "", stats)
            wp_label = f"Work package {wp_id}: {wp_title or wp_desc}"
            # H5-11: tell the reviewer the runner's post-apply status so an
            # applied WP is never judged as "edit not applied".
            wp_status = _scrub_text(getattr(wp, "status", "") or "", stats)
            if wp_status:
                wp_label += f" (runner status: {wp_status})"
        user = (
            f"{wp_label}\nTier: {chosen_tier}\n\nDecide the verdict for the "
            "review packet below. Approve only when the diffs, verification "
            "and telemetry are consistent with the work package.\n\n"
            + prompt
        )
        messages = [
            {"role": "system", "content": _GATE_SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ]
        self.turns += 1
        caller = self._caller
        if caller is None:
            caller = _default_llm_caller(self.cfg, gate_profile)
            self._caller = caller
        raw = caller(messages, int(self.max_tokens), _GATE_SCHEMA, ())
        decision = parse_gate_verdict(raw)

        def _usage_snapshot() -> dict[str, Any]:
            try:
                state = getattr(caller, "_gate_usage", None)
                if isinstance(state, dict):
                    usage = state.get("usage")
                    if isinstance(usage, dict):
                        return dict(usage)
            except Exception:
                pass
            return {}

        first_usage = _usage_snapshot()
        retried = False
        if (decision.verdict == "request_changes"
                and decision.reasons == [_UNPARSEABLE_REASON]):
            # H5-12: ONE JSON-only reminder retry when the first reply is
            # unparseable (never for an explicit rejection/repair verdict).
            retried = True
            reminder = messages + [
                {"role": "assistant", "content": str(raw or "")[:400]},
                {"role": "user", "content": _JSON_RETRY_REMINDER},
            ]
            self.turns += 1
            raw_retry = caller(reminder, int(self.max_tokens),
                               _GATE_SCHEMA, ())
            retry_decision = parse_gate_verdict(raw_retry)
            if not (retry_decision.verdict == "request_changes"
                    and retry_decision.reasons == [_UNPARSEABLE_REASON]):
                decision = retry_decision
            elif _deterministic_green(packet):
                # All deterministic gates green and no explicit defect: a
                # clean pass with an operator-sign-off caveat, instead of a
                # dead-end "unparseable verdict" block.
                decision = GateDecision(
                    verdict="approved",
                    reasons=[_DETERMINISTIC_FALLBACK_REASON],
                    risk_level="medium",
                    raw=str(raw_retry or ""),
                )
        decision.tier = chosen_tier
        decision.profile_used = gate_profile or self.profile_used

        # R-402: attach the real per-call token usage captured by the default
        # caller, then log the call to the session EventLog.
        meta: dict[str, Any] = {"model": "", "provider": "", "hosted": False}
        try:
            state = getattr(caller, "_gate_usage", None)
            if isinstance(state, dict):
                usage = state.get("usage")
                if isinstance(usage, dict):
                    # H5-12: when the reminder retry fired, bill BOTH calls.
                    merged = dict(usage)
                    if retried:
                        for key, value in first_usage.items():
                            if isinstance(value, (int, float)):
                                merged[key] = merged.get(key, 0) + value
                    if any(merged.values()):
                        decision.token_usage = merged
                meta["model"] = str(state.get("model") or "")
                meta["provider"] = str(state.get("provider") or "")
                meta["hosted"] = bool(state.get("hosted") or False)
        except Exception:
            pass

        eff_root = root or self.root
        if not eff_root:
            try:
                eff_root = packet.project_root or None
            except Exception:
                eff_root = None
        if eff_root:
            self._emit_gate_call(
                eff_root, session_id, gate_profile or self.profile_used,
                decision, meta)
        return decision


def make_gate_hook(evaluator: TieredGateEvaluator | None = None, *,
                   cfg: Any = None, llm_caller: Callable[..., Any] | None = None,
                   tier: GateTier | None = None,
                   packet_builder: ReviewPacketBuilder | None = None,
                   enforcer: "ProfilePolicyEnforcer | None" = None
                   ) -> Callable[..., Any]:
    """A ``gate_hook(wp, plan)`` compatible with ``CampaignRunner``.

    Returns ``False`` (blocking the package into ``gated``) for every verdict
    other than ``approved``, exactly as ``CampaignRunner._gate_verdict`` expects
    (a ``needs_repair`` verdict is routed to the repair controller by the
    runner). The decision is stashed on ``wp.micro_facts['gate_decision']``
    either way.
    """
    if evaluator is None:
        evaluator = TieredGateEvaluator(cfg=cfg, llm_caller=llm_caller,
                                        enforcer=enforcer)
    elif enforcer is not None and getattr(evaluator, "enforcer", None) is None:
        evaluator.enforcer = enforcer

    def hook(wp: Any, plan: Any) -> bool:
        root = Path(getattr(plan, "project_root", ".") or ".")
        chosen_tier = tier or classify_tier(wp)
        # H5-11: in worktree mode the edits live in the WP's worktree, not
        # the campaign root -- collect the fresh post-apply evidence (diff,
        # autopsy, tests) from there so the packet never shows a stale
        # "nothing applied" view of work that actually landed.
        packet_root = root
        worktree = str(getattr(wp, "worktree_path", "") or "")
        if worktree:
            try:
                if Path(worktree).is_dir():
                    packet_root = Path(worktree)
            except OSError:
                pass
        builder = packet_builder or ReviewPacketBuilder(
            packet_root, cfg=cfg, wp=wp, tier=chosen_tier)
        packet = builder.build(
            checkpoint_id=getattr(wp, "checkpoint_id", "") or "",
            tier=chosen_tier)
        session_id = str(getattr(plan, "campaign_id", "") or "")
        decision = evaluator.evaluate(
            packet, wp=wp, tier=chosen_tier, root=root,
            session_id=session_id)
        try:
            micro = getattr(wp, "micro_facts", None)
            if isinstance(micro, dict):
                micro["gate_decision"] = decision.to_dict()
        except Exception:
            pass
        return decision.approved

    return hook


# --------------------------------------------------------------------------- #
# repair escalation controller
# --------------------------------------------------------------------------- #

@dataclass
class RepairOutcome:
    """The result of one :class:`RepairEscalationController.run` call."""

    ok: bool
    status: str                 # autofixed | repaired | escalated | failed
    repair_attempts: int = 0
    escalated: bool = False
    failed_candidate_ref: str = ""
    notification: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "status": self.status,
            "repair_attempts": int(self.repair_attempts),
            "escalated": bool(self.escalated),
            "failed_candidate_ref": self.failed_candidate_ref,
            "notification": dict(self.notification),
        }


def _default_rollback(root: Path, wp: Any) -> str:
    """Roll back to the last green ratchet step and restore the checkpoint."""
    refs: list[str] = []
    step = getattr(wp, "ratchet_id", None)
    try:
        from . import ratchet
        step_int = int(step) if step else int(ratchet.frontier(root) or 0)
        if step_int:
            ratchet.rollback(root, step_int)
            refs.append(f"ratchet:{step_int}")
    except Exception as exc:
        logger.debug("ratchet rollback failed: %s", exc)
    checkpoint = getattr(wp, "checkpoint_id", None)
    try:
        from . import checkpoints
        if checkpoint:
            checkpoints.restore_checkpoint(root, checkpoint)
            refs.append(f"checkpoint:{checkpoint}")
    except Exception as exc:
        logger.debug("checkpoint restore failed: %s", exc)
    return ";".join(refs) or "no-green-snapshot"


def _default_preserve_candidate(wp: Any) -> str:
    """A reference to the failed candidate for operator inspection."""
    worktree = getattr(wp, "worktree_path", None)
    if worktree:
        return f"worktree:{worktree}"
    checkpoint = getattr(wp, "checkpoint_id", None)
    if checkpoint:
        return f"checkpoint:{checkpoint}"
    return ""


class RepairEscalationController:
    """Deterministic-autofix-first repair with a hard cap and one escalation.

    Callables are all injectable so tests stay deterministic and offline:

    * ``autofix(root, files, cfg=...) -> AutofixResult`` -- the deterministic
      ladder (defaults to :func:`pedacito.autofix.run_autofix`).
    * ``codemod(root, files, cfg=...) -> bool`` -- the deterministic codemod
      ladder (default: disabled no-op).
    * ``repair(profile, wp) -> bool`` -- ONE model repair attempt (True = fixed).
    * ``verify(wp) -> bool`` -- re-check verification after a fix (True = green).
    * ``rollback(root, wp) -> str`` -- restore the last green snapshot.
    * ``preserve_candidate(wp) -> str`` -- capture the failed-candidate reference.
    * ``notify(payload) -> dict`` -- emit a structured operator notification.

    The loop is provably finite: at most ``max_repair_attempts`` worker repairs,
    then at most one escalation, then a rollback -- never an infinite loop.
    """

    def __init__(self, root: Path | str, *, cfg: Any = None,
                 max_repair_attempts: int = 2,
                 worker_profile: str = "",
                 escalation_profile: str = "",
                 autofix: Callable[..., Any] | None = None,
                 codemod: Callable[..., Any] | None = None,
                 repair: Callable[..., bool] | None = None,
                 verify: Callable[..., bool] | None = None,
                 rollback: Callable[..., str] | None = None,
                 preserve_candidate: Callable[..., str] | None = None,
                 notify: Callable[..., dict] | None = None,
                 policy_enforcer: Any = None,
                 enforcer: "ProfilePolicyEnforcer | None" = None):
        self.root = Path(root)
        self.cfg = cfg
        self.max_repair_attempts = max(0, int(max_repair_attempts))
        self.worker_profile = worker_profile
        self.escalation_profile = escalation_profile
        self.autofix = autofix
        self.codemod = codemod
        self.repair = repair
        self.verify = verify
        self.rollback = rollback or _default_rollback
        self.preserve_candidate = preserve_candidate or _default_preserve_candidate
        self.notify = notify
        self.policy_enforcer = (enforcer if enforcer is not None
                                else policy_enforcer)

    # -- helpers ------------------------------------------------------------
    def _enforcer(self) -> "ProfilePolicyEnforcer | None":
        if self.policy_enforcer is not None:
            return self.policy_enforcer
        if self.cfg is not None:
            self.policy_enforcer = ProfilePolicyEnforcer(self.cfg)
            return self.policy_enforcer
        return None

    def _verify(self, wp: Any) -> bool:
        if self.verify is None:
            return True
        try:
            return bool(self.verify(wp))
        except Exception as exc:
            logger.debug("verify failed: %s", exc)
            return False

    def _repair(self, profile: str, wp: Any) -> bool:
        if self.repair is None:
            logger.warning("no repair callable; treating repair as failed")
            return False
        try:
            return bool(self.repair(profile, wp))
        except Exception as exc:
            logger.debug("model repair failed: %s", exc)
            return False

    def _enforce(self, wp: Any, action: str, profile: str) -> None:
        """Enforce the policy boundary for a transition, WITHOUT swallowing a
        denial: :class:`GateError` / :class:`HostedRoutingBlockedError` abort."""
        enforcer = self._enforcer()
        if enforcer is None:
            return
        enforcer.enforce_transition(
            action, getattr(wp, "profile_tier", ""), profile)

    def _run_autofix(self, wp: Any, files: list[str]) -> bool:
        if not files:
            return False
        if self.autofix is None:
            if self.cfg is None:
                return False
            try:
                from . import autofix as autofix_mod
                result = autofix_mod.run_autofix(self.root, files, cfg=self.cfg)
            except Exception as exc:
                logger.debug("autofix failed: %s", exc)
                return False
            return bool(getattr(result, "verified", False))
        try:
            result = self.autofix(self.root, files, cfg=self.cfg)
        except Exception as exc:
            logger.debug("autofix failed: %s", exc)
            return False
        return bool(getattr(result, "verified", False))

    def _run_codemod(self, wp: Any, files: list[str]) -> bool:
        if self.codemod is None or not files:
            return False
        try:
            return bool(self.codemod(self.root, files, cfg=self.cfg))
        except Exception as exc:
            logger.debug("codemod failed: %s", exc)
            return False

    def _outcome(self, status: str, *, ok: bool, wp: Any,
                 attempts: int = 0, escalated: bool = False,
                 failed_candidate_ref: str = "",
                 notification: dict[str, Any] | None = None) -> RepairOutcome:
        return RepairOutcome(
            ok=ok, status=status, repair_attempts=attempts,
            escalated=bool(escalated), failed_candidate_ref=failed_candidate_ref,
            notification=dict(notification or {}))

    # -- main ---------------------------------------------------------------
    def run(self, wp: Any) -> RepairOutcome:
        files = list(getattr(wp, "target_files", None) or [])
        worker = self.worker_profile or getattr(wp, "profile_tier", "") or "worker"
        escalation = self.escalation_profile or "escalate"

        # Enforce the hard local-only boundary on the live repair/escalation
        # paths before any model spend. Denials (GateError / HostedRoutingBlockedError)
        # propagate -- they are never swallowed.
        enforcer = self._enforcer()
        if enforcer is not None:
            worker = enforcer.enforce_local_profile(
                "worker", self.worker_profile) \
                or self.worker_profile or getattr(wp, "profile_tier", "") \
                or "worker"
            escalation = enforcer.enforce_local_profile(
                "escalation", self.escalation_profile) \
                or self.escalation_profile or "escalate"

        # Phase 1: deterministic autofix/codemod first (zero model spend).
        if self._run_autofix(wp, files) and self._verify(wp):
            return self._outcome("autofixed", ok=True, wp=wp)
        if self._run_codemod(wp, files) and self._verify(wp):
            return self._outcome("autofixed", ok=True, wp=wp)

        # Phase 2: hard-capped worker model repairs. The cap is CUMULATIVE per
        # work package: a second ``run()`` call resumes from ``wp.repair_attempts``
        # instead of resetting to zero.
        attempts = int(getattr(wp, "repair_attempts", 0) or 0)
        while attempts < self.max_repair_attempts:
            attempts += 1
            wp.repair_attempts = attempts
            self._enforce(wp, "repair:attempt", worker)
            if self._repair(worker, wp) and self._verify(wp):
                return self._outcome("repaired", ok=True, wp=wp,
                                     attempts=attempts)

        # Phase 3: at most one escalation to the stronger profile.
        if not getattr(wp, "escalated", False):
            wp.escalated = True
            self._enforce(wp, "repair:escalate", escalation)
            if self._repair(escalation, wp) and self._verify(wp):
                return self._outcome("escalated", ok=True, wp=wp,
                                     attempts=attempts, escalated=True)

        # Phase 4: roll back cleanly, preserve the failed candidate, notify.
        ref = ""
        try:
            ref = str(self.preserve_candidate(wp) or "")
        except Exception as exc:
            logger.debug("preserve candidate failed: %s", exc)
        try:
            self.rollback(self.root, wp)
        except Exception as exc:
            logger.debug("rollback failed: %s", exc)
        wp.status = "failed"
        wp.error = (getattr(wp, "error", None)
                    or "repair cap exhausted; rolled back to the last green "
                       "checkpoint")
        try:
            micro = getattr(wp, "micro_facts", None)
            if isinstance(micro, dict):
                micro["failed_candidate_ref"] = ref
        except Exception:
            pass
        notification = self._notify(wp, ref)
        return self._outcome("failed", ok=False, wp=wp, attempts=attempts,
                             escalated=bool(getattr(wp, "escalated", False)),
                             failed_candidate_ref=ref,
                             notification=notification)

    def _notify(self, wp: Any, ref: str) -> dict[str, Any]:
        payload = {
            "event": "campaign_repair_escalation_exhausted",
            "wp_id": str(getattr(wp, "wp_id", "") or ""),
            "repair_attempts": int(getattr(wp, "repair_attempts", 0) or 0),
            "escalated": bool(getattr(wp, "escalated", False)),
            "failed_candidate_ref": ref,
            "status": "failed",
            "detail": (getattr(wp, "error", None)
                       or "repair escalation exhausted"),
        }
        if self.notify is not None:
            try:
                result = self.notify(payload)
                if isinstance(result, dict):
                    return result
            except Exception as exc:
                logger.debug("operator notify failed: %s", exc)
        return payload


# --------------------------------------------------------------------------- #
# profile policy enforcer (local-only boundary + leases)
# --------------------------------------------------------------------------- #

class ProfilePolicyEnforcer:
    """Resolve and enforce planner/worker/escalation/gate profiles.

    The hard boundary: with ``auto_route_allow_hosted`` off, a hosted profile
    for ANY of planner/worker/escalation/gate is refused (``HostedRoutingBlockedError``)
    or falls back strictly to an allowed local profile -- never a hosted API.
    Every profile/action transition is checked through :mod:`pedacito.policy`,
    and worker/gate execution can run under a :class:`~pedacito.leases.ModelLeaseManager`
    lease.
    """

    def __init__(self, cfg: Any = None, *, lease_manager: Any = None):
        self.cfg = cfg
        self._lease_manager = lease_manager

    # -- hosted boundary ----------------------------------------------------
    def allow_hosted(self) -> bool:
        return bool(getattr(self.cfg, "auto_route_allow_hosted", False)) \
            if self.cfg is not None else False

    def profile_hosted(self, name: str) -> bool:
        if not name or self.cfg is None:
            return False
        body = (getattr(self.cfg, "profiles", None) or {}).get(str(name)) or {}
        base_url = str(body.get("base_url") or "").strip()
        # A profile with no base_url of its own falls back to ``cfg.base_url``
        # in roles.profile_is_hosted below. A LOCAL fallback base_url (loopback
        # / LAN) is not hosted even when the model id starts with "google/
        # gemma-...", "openai/gpt-oss-...", "qwen/..." or "deepseek/..." -- the
        # endpoint, not the model id, decides. An explicit hosted indicator
        # (provider / api_key / api_key_env) must still win, so a hosted API
        # without a local base_url can never silently route through.
        if not base_url and self._has_hosted_indicator(name):
            return True
        try:
            from . import roles
            return bool(roles.profile_is_hosted(self.cfg, str(name)))
        except Exception:
            # Fail CLOSED: uncertainty reads as hosted, never as local.
            return True

    def _has_hosted_indicator(self, name: str) -> bool:
        """True when a profile with no base_url still carries an explicit
        hosted signal: a cloud provider label, an ``api_key_env``, or an
        ``api_key`` that is not the default local ``lm-studio`` placeholder.

        The model id and profile name are deliberately NOT signals here: a
        local GGUF named ``google/gemma-3-27b`` (the default ``Config().model``)
        or ``openai/gpt-oss-...`` is served from loopback/LAN and must never be
        misclassified as a hosted API. Hostedness is an endpoint property
        (``base_url`` / ``provider`` / ``api_key``), exactly as
        :func:`~pedacito.config.endpoints.is_hosted` decides it."""
        if self.cfg is None:
            return False
        body = (getattr(self.cfg, "profiles", None) or {}).get(str(name)) or {}
        provider = str(body.get("provider")
                       or getattr(self.cfg, "provider", "") or "").strip().lower()
        api_key_env = str(body.get("api_key_env")
                          or getattr(self.cfg, "api_key_env", "") or "").strip()
        api_key = str(body.get("api_key")
                      or getattr(self.cfg, "api_key", "") or "").strip()
        if api_key_env:
            return True
        if provider and provider not in _LOCAL_PROVIDER_LABELS:
            return True
        if api_key and api_key != "lm-studio":
            return True
        return False

    def resolve_role_name(self, role: str) -> str:
        key = _ROLE_KEYS.get(role, role)
        roles = getattr(self.cfg, "roles", None) or {} if self.cfg is not None \
            else {}
        name = str(roles.get(key) or "")
        if not name and role == "gate":
            name = str(getattr(self.cfg, "gate_profile", "") or ""
                       or roles.get("verifier") or "")
        if not name and role == "worker":
            name = str(getattr(self.cfg, "active_profile", "") or "")
        if not name and role == "escalation":
            name = str(getattr(self.cfg, "escalation_profile", "") or "escalate")
        return name

    def local_fallback(self, role: str, exclude: str = "") -> str:
        if self.cfg is None:
            return ""
        active = str(getattr(self.cfg, "active_profile", "") or "")
        if active and active != exclude and not self.profile_hosted(active):
            return active
        for name in (getattr(self.cfg, "profiles", None) or {}):
            if name == exclude:
                continue
            if not self.profile_hosted(str(name)):
                return str(name)
        return ""

    def campaign_hosted(self) -> bool:
        """True when the campaign's own active endpoint is a remote (hosted)
        API -- an explicit operator choice, never an automatic route."""
        if self.cfg is None:
            return False
        try:
            from .config import is_hosted
            return bool(is_hosted(self.cfg))
        except Exception:
            return False

    def scoped_rescue_context(self, root: Any = None):
        """WP-9613: session factory bound to this enforcer's cfg/root.

        Hosted work still requires explicit preview + one-use consent through
        ``ScopedRescueSession``; this only exposes the bounded contract to the
        campaign/gate layer.
        """
        if self.cfg is None:
            raise GateError("scoped rescue requires a configured campaign")
        from . import hybrid_routing as rescue
        rescue.check_cfg_rescue_consent(self.cfg)
        return rescue.rescue_session_from_cfg(self.cfg, root)

    def resolve_policy(self, role: str, name: str = ""):
        """WP-9618: resolve the configured model policy (None when unset)."""
        if self.cfg is None:
            return None
        try:
            from . import model_policy as mp
            if not mp.cfg_policy_mode(self.cfg):
                return None
            return mp.resolve_cfg_route(
                self.cfg, role=role,
                profile_ref=str(name or self.resolve_role_name(role)))
        except Exception as exc:
            from . import model_policy as mp
            if isinstance(exc, mp.ModelPolicyError):
                raise
            return None

    def enforce_local_profile(self, role: str, name: str = "") -> str:
        """Return the profile to dispatch to, or raise
        :class:`HostedRoutingBlockedError` when only a hosted one exists.

        R-402: a hosted *campaign* (``is_hosted(cfg)`` is True) is an explicit
        operator choice -- the review gate (and any other role) keeps the
        configured hosted profile rather than silently substituting a random
        local model. Only automatic routing (``auto_route_allow_hosted`` off)
        of a local-only campaign still falls back / refuses hosted."""
        resolved = str(name or self.resolve_role_name(role))
        # WP-9618: policy resolution happens before any dispatch. A denial
        # (hybrid consent missing/revoked, local-only, spend/deadline) raises
        # instead of falling back; a fixed pin/override selects its profile.
        policy_res = self.resolve_policy(role, resolved)
        if policy_res is not None:
            decision = policy_res.decision
            if decision is None or not decision.allowed:
                reasons = (", ".join(decision.reasons) if decision else "denied")
                raise HostedRoutingBlockedError(
                    f"model policy denied role {role!r}: {reasons}")
            if policy_res.selected_profile:
                resolved = policy_res.selected_profile
                return resolved
        if not resolved:
            return ""
        if self.profile_hosted(resolved) and not self.allow_hosted():
            if self.campaign_hosted():
                return resolved
            fallback = self.local_fallback(role, exclude=resolved)
            if fallback:
                return fallback
            raise HostedRoutingBlockedError(
                f"hosted profile {resolved!r} for role {role!r} is blocked: "
                "auto_route_allow_hosted is off and no local fallback exists")
        return resolved

    def resolve_profile(self, role: str) -> dict[str, Any]:
        name = self.resolve_role_name(role)
        policy_res = self.resolve_policy(role, name)
        policy_decision = None
        if policy_res is not None:
            if policy_res.decision is None or not policy_res.decision.allowed:
                reasons = (", ".join(policy_res.decision.reasons)
                           if policy_res.decision else "denied")
                raise HostedRoutingBlockedError(
                    f"model policy denied role {role!r}: {reasons}")
            if policy_res.selected_profile:
                name = policy_res.selected_profile
            policy_decision = policy_res.decision
        hosted = self.profile_hosted(name)
        cost_route: Any = None
        if name and self.cfg is not None:
            try:
                from . import cost_router
                cost_route = cost_router.select_cost_route(self.cfg, role=role)
            except Exception as exc:
                from . import model_policy as mp
                if isinstance(exc, mp.ModelPolicyError):
                    raise
                cost_route = None
        out = {"role": role, "profile": name, "hosted": hosted,
               "cost_route": cost_route}
        if policy_decision is not None:
            out["model_policy"] = policy_decision.to_dict()
        return out

    def enforce_transition(self, action: str, from_profile: str,
                           to_profile: str) -> Any:
        """Resolve the policy boundary for a profile/action transition.

        Returns the :class:`~pedacito.policy.PolicyDecision` (or None when the
        engine is inactive), and raises :class:`GateError` when it denies.
        """
        if self.cfg is None:
            return None
        try:
            from . import policy as policy_mod
            decision = policy_mod.enforce(
                self.cfg, "write", target=str(to_profile or ""),
                metadata={"action": action, "from_profile": from_profile})
        except GateError:
            raise
        except Exception as exc:
            raise GateError(
                f"policy evaluation failed on transition {action!r}: {exc}") \
                from exc
        if decision is not None and getattr(decision, "decision", "") == "deny":
            raise GateError(
                f"policy denied transition {action!r} -> {to_profile!r} "
                f"({getattr(decision, 'matched_rule', '')}): "
                f"{getattr(decision, 'reason', '')}")
        return decision

    # -- leases -------------------------------------------------------------
    def lease_manager(self) -> Any:
        if self._lease_manager is None:
            from . import leases
            self._lease_manager = leases.default_lease_manager()
        return self._lease_manager

    def _profile_endpoint(self, name: str) -> tuple[str, str]:
        cfg = self.cfg
        if cfg is None:
            return "http://127.0.0.1:1234/v1", ""
        body = (getattr(cfg, "profiles", None) or {}).get(name) or {}
        base = str(body.get("base_url") or getattr(cfg, "base_url", "")
                   or "http://127.0.0.1:1234/v1")
        model = str(body.get("model") or getattr(cfg, "model", "") or "")
        return base, model

    def acquire(self, session_id: str, base_url: str, model_id: str,
                **kwargs: Any) -> Any:
        return self.lease_manager().acquire(
            session_id, base_url, model_id, **kwargs)

    def run_under_lease(self, session_id: str, profile: str,
                        fn: Callable[[], Any]) -> Any:
        """Run ``fn`` while holding a lease for ``profile``'s model."""
        base_url, model = self._profile_endpoint(profile)
        lease = self.acquire(session_id, base_url, model)
        try:
            return fn()
        finally:
            lease.release()

    def run_worker(self, session_id: str, fn: Callable[[], Any],
                   *, profile: str = "") -> Any:
        name = self.enforce_local_profile("worker", profile)
        self.enforce_transition("worker:run", "", name)
        return self.run_under_lease(session_id, name or "worker", fn)

    def run_gate(self, session_id: str, fn: Callable[[], Any],
                 *, profile: str = "") -> Any:
        name = self.enforce_local_profile("gate", profile)
        self.enforce_transition("gate:run", "", name)
        return self.run_under_lease(session_id, name or "gate", fn)


__all__ = [
    "GateTier",
    "GateVerdict",
    "GateDecision",
    "GateError",
    "HostedRoutingBlockedError",
    "RepairEscalationError",
    "RepairOutcome",
    "ReviewPacket",
    "ReviewPacketBuilder",
    "RepairEscalationController",
    "TieredGateEvaluator",
    "ProfilePolicyEnforcer",
    "build_review_packet",
    "classify_tier",
    "make_gate_hook",
    "parse_gate_verdict",
]
