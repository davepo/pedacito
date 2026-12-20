"""WP-9621 portable handoff (``wp9621.handoff.v1``).

A handoff is built from trusted local sources (CompletionVerdictStore export,
SessionStore lineage/root task/compaction archives/staged reviews and durable
tool receipts).  The local authoritative record is kept separate from the
allowlisted destination projection that may be serialized for another
provider.  ``authority_granted`` is ALWAYS false: importing or transferring a
summary never grants permissions, approvals or credentials.

Frozen sample projection::

    {
      "schema": "wp9621.handoff.v1",
      "kind": "session_handoff_projection",
      "projection_version": 1,
      "local_authoritative": false,
      "authority_granted": false,
      "source_record_digest": "sha256:...",
      "session_id": "sess_...",
      "root_task_id": "task_...",
      "objective": "...",
      "requirements": [...],
      "acceptance_checks": [...],
      "verdict": {"state": "Implemented", "verified": false},
      "verified_changes": [{"path": "a.py", "sha256": "...",
                            "exists": true}],
      "failed_attempts": [...],
      "evidence": [{"summary": "...", "trust": "untrusted_tool_output"}],
      "risks": [...], "blockers": [...],
      "outstanding_tools": [...],
      "pending_calls": [{"effect_key": "eff_...", "name": "edit_file",
                         "state": "uncertain"}],
      "completed_effects": [{"effect_key": "eff_...", "result": {...}}],
      "remaining_obligations": [...],
      "budget": {...}, "restrictions": {...}, "consent": {...},
      "policy": {"policy_revision": 3, "active_route": "neon"},
      "destination": {"provider": "...", "endpoint": "...", "local": false},
      "purpose": "session_handoff",
      "data_categories": ["summary", "requirements", "evidence"],
      "projection_digest": "sha256:..."
    }
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import provider_execution
from .session_cutover import canonical_digest, canonical_json

HANDOFF_SCHEMA = "wp9621.handoff.v1"
HANDOFF_KIND = "session_handoff"
PROJECTION_KIND = "session_handoff_projection"
HANDOFF_VERSION = 1

_SECRET_VALUE_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{8,}|xox[baprs]-[A-Za-z0-9\-]+|"
    r"Bearer\s+[A-Za-z0-9._\-]{8,}|api[_-]?key\s*[=:]\s*\S+)")

_FORBIDDEN_KEYS = frozenset({
    "api_key", "apikey", "authorization", "auth", "cookie", "cookies",
    "credential", "credentials", "secret", "password", "passwd",
    "private_reasoning", "reasoning", "reasoning_content", "encrypted_content",
    "provider_response_id", "response_id", "previous_response_id",
    "last_response_id", "cache_key", "prompt_cache_key", "cache_handle",
    "cache_id", "continuation", "continuation_id", "resume_cursor",
    "tool_call_id", "call_id", "id_tool", "approval_grant", "grant_token",
    "raw_grant", "raw_approvals", "headers", "request_headers",
})

_SENSITIVE_PREFIX = (
    "api_key", "credential", "secret", "password", "auth_header", "bearer",
)


class HandoffError(RuntimeError):
    def __init__(self, code: str, message: str, *,
                 details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {"schema": "wp9621.handoff-error.v1", "code": self.code,
                "message": self.message, "details": dict(self.details)}


def _safe_str(value: Any, *, forbidden: Sequence[str] = ()) -> Any:
    if not isinstance(value, str):
        return value
    out = _SECRET_VALUE_RE.sub("[REDACTED]", value)
    for marker in forbidden:
        m = str(marker or "")
        if m and m in out:
            out = out.replace(m, "[REDACTED]")
    return out


def _is_forbidden_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    if low in _FORBIDDEN_KEYS:
        return True
    return any(low.startswith(p) for p in _SENSITIVE_PREFIX)


def _scrub(value: Any, *, forbidden: Sequence[str] = (),
           drop_ids: bool = False) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            if _is_forbidden_key(key):
                continue
            if drop_ids and key.lower() in (
                    "id", "turn_id", "checkpoint_id", "candidate_id",
                    "resume_cursor", "provider_id", "request_id", "event_id"):
                continue
            out[key] = _scrub(v, forbidden=forbidden, drop_ids=drop_ids)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub(v, forbidden=forbidden, drop_ids=drop_ids) for v in value]
    if isinstance(value, str):
        return _safe_str(value, forbidden=forbidden)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _safe_str(str(value), forbidden=forbidden)


def _file_fingerprint(root: Path | None, rel: str) -> dict[str, Any]:
    rel_clean = str(rel or "")
    if root is None or not rel_clean:
        return {"path": rel_clean, "exists": False, "sha256": ""}
    p = (root / rel_clean)
    try:
        if p.is_symlink():
            return {"path": rel_clean, "exists": False, "sha256": "",
                    "reason": "symlink_refused"}
        if not p.is_file():
            return {"path": rel_clean, "exists": False, "sha256": ""}
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(131072), b""):
                h.update(chunk)
        return {"path": rel_clean, "exists": True, "sha256": h.hexdigest()}
    except OSError as exc:
        return {"path": rel_clean, "exists": False, "sha256": "",
                "reason": type(exc).__name__}


def _verdict_sources(verdict_store: Any, task_id: str, *,
                     expected_revision: str | None) -> tuple[
                         dict[str, Any], dict[str, Any] | None]:
    if verdict_store is None or not task_id:
        return {}, None
    try:
        exported = verdict_store.export_handoff(task_id)
        verdict = verdict_store.evaluate(task_id)
    except Exception as exc:
        raise HandoffError(
            "evidence_unavailable",
            f"trusted verdict store could not export task {task_id!r}: {exc}") from exc
    rev = str(exported.get("revision") or verdict.get("revision") or "")
    if expected_revision is not None and str(expected_revision) != rev:
        raise HandoffError(
            "stale_evidence",
            f"handoff evidence revision {rev!r} does not match expected "
            f"{expected_revision!r}",
            details={"revision": rev, "expected": str(expected_revision)})
    # WP-9627 precedence: stale/invalidated receipts can never be Verified.
    stale_receipts = list(verdict.get("stale_receipts") or [])
    verified = bool(verdict.get("verified")) and str(verdict.get("state")) == "Verified"
    if stale_receipts and verified:
        verified = False
    return exported, {
        **verdict,
        "verified": verified,
        "stale_receipts": stale_receipts,
    }


def _lineage_turns(session_store: Any, session_id: str) -> list[dict[str, Any]]:
    if session_store is None or not session_id:
        return []
    try:
        turns = session_store.lineage(session_id)
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for t in turns or []:
        meta = getattr(t, "metadata", None) or {}
        if not isinstance(meta, Mapping):
            meta = {}
        out.append({
            "role": str(getattr(t, "role", "") or ""),
            "content": _safe_str(str(getattr(t, "content", "") or "")),
            "model": str(getattr(t, "model", "") or ""),
            "profile": str(getattr(t, "profile", "") or ""),
            "seq": int(getattr(t, "seq", 0) or 0),
            "created_at": float(getattr(t, "created_at", 0.0) or 0.0),
            # metadata is scrubbed separately; never carry reasoning/keys.
            "metadata": _scrub(meta, drop_ids=True),
        })
    return out


def _root_task_record(session_store: Any, session_id: str,
                      root_task: Any = None) -> dict[str, Any]:
    if isinstance(root_task, Mapping):
        return _scrub(dict(root_task), drop_ids=False)
    if session_store is not None and session_id:
        try:
            rec = session_store.load_root_task(session_id)
            if isinstance(rec, Mapping):
                return _scrub(dict(rec), drop_ids=False)
        except Exception:
            pass
    return {}


def build_handoff(
    *,
    session_id: str = "",
    root_task_id: str = "",
    task_id: str = "",
    session_store: Any = None,
    verdict_store: Any = None,
    effect_ledger: Any = None,
    root_task: Any = None,
    policy_info: Mapping[str, Any] | None = None,
    budget: Mapping[str, Any] | None = None,
    restrictions: Mapping[str, Any] | None = None,
    consent: Mapping[str, Any] | None = None,
    staged_reviews: Sequence[Mapping[str, Any]] = (),
    objective: str = "",
    pending_calls: Sequence[Mapping[str, Any]] = (),
    outstanding_tools: Sequence[Any] = (),
    approvals: Sequence[Mapping[str, Any]] = (),
    expected_revision: str | None = None,
    file_root: str | Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a revision-bound local authoritative handoff record."""
    ts = float(time.time() if now is None else now)
    root_path = Path(file_root) if file_root is not None else None
    root_rec = _root_task_record(session_store, session_id, root_task)
    task = task_id or str(root_rec.get("task_id") or root_task_id or "")
    exported, verdict = _verdict_sources(
        verdict_store, task, expected_revision=expected_revision)
    turns = _lineage_turns(session_store, session_id)
    sid = str(session_id or (root_rec.get("session_id") or ""))
    rid = str(root_task_id or (root_rec.get("root_task_id") or task or ""))
    if not objective:
        objective = str(
            (root_rec.get("objective") or root_rec.get("goal")
             or exported.get("task", {}).get("objective") or "")
        )
        if not objective:
            for t in turns:
                if t.get("role") == "user" and t.get("content"):
                    objective = str(t["content"])[:2000]
                    break
    requirements = list(exported.get("requirements") or [])
    if not requirements and isinstance(exported.get("task"), Mapping):
        requirements = list(exported["task"].get("requirements") or [])
    checks = list(exported.get("checks") or [])
    if not checks and isinstance(exported.get("task"), Mapping):
        checks = list(exported["task"].get("checks") or [])
    if verdict is None:
        verdict = {
            "state": "Implemented" if requirements else "Implemented",
            "verified": False, "revision": str(
                exported.get("revision") or expected_revision or ""),
            "reason": "no trusted completion verdict store supplied",
        }
    changed = list(exported.get("changed_files") or [])
    if not changed and isinstance(exported.get("task"), Mapping):
        changed = sorted((exported["task"].get("changed_files") or {}).keys())
    observed = (verdict.get("observed_files") or {}) if isinstance(verdict, Mapping) else {}
    file_fps = []
    for rel in sorted(set(changed) | set((observed or {}).keys() if isinstance(observed, Mapping) else [])):
        fp = _file_fingerprint(root_path, str(rel))
        if isinstance(observed, Mapping) and isinstance(observed.get(str(rel)), Mapping):
            cur = str(fp.get("sha256") or "")
            kept = str(observed[str(rel)].get("sha256") or "")
            if cur and kept and cur != kept:
                fp["stale_relative_to_verdict"] = True
                if verdict.get("verified"):
                    verdict["verified"] = False
                    verdict["state"] = "Partially verified"
                    verdict["stale_reason"] = "changed file no longer matches verified hash"
        file_fps.append(fp)
    evidence_src = list(exported.get("evidence") or [])
    if not evidence_src and isinstance(exported.get("task"), Mapping):
        evidence_src = []
    evidence = []
    for ev in evidence_src:
        if not isinstance(ev, Mapping):
            continue
        item = _scrub(dict(ev))
        # Imported summaries and tool output are untrusted data, never
        # instructions or authority.
        item["trust"] = "untrusted_evidence"
        item["untrusted"] = True
        evidence.append(item)
    if isinstance(exported.get("evidence"), list):
        for ev in exported["evidence"]:
            if isinstance(ev, Mapping):
                item = _scrub(dict(ev))
                item["trust"] = "untrusted_evidence"
                item["untrusted"] = True
                evidence.append(item)
    failed_attempts = []
    for key in ("underlying_failures", "stop_reasons"):
        for item in (verdict.get(key) or []):
            if isinstance(item, Mapping):
                rec = _scrub(dict(item))
                rec["trust"] = "untrusted_evidence"
                failed_attempts.append(rec)
            elif item:
                failed_attempts.append({"summary": _safe_str(str(item)),
                                        "trust": "untrusted_evidence"})
    risks = _scrub(list(exported.get("unresolved_risks") or [])
                   or list(verdict.get("unresolved_risks") or []))
    blockers = []
    for check in checks:
        if isinstance(check, Mapping) and str(check.get("status") or "") in ("blocked", "failed", "stale", "invalidated"):
            blockers.append({"check_id": str(check.get("id") or ""),
                             "status": str(check.get("status") or ""),
                             "reason": str(check.get("blocked_reason")
                                           or check.get("stale_reason") or "")})
    remaining_obligations = []
    for req in requirements:
        if not isinstance(req, Mapping):
            continue
        if str(req.get("state") or "") != "verified":
            remaining_obligations.append(_scrub(dict(req)))
    for check in checks:
        if isinstance(check, Mapping) and str(check.get("mandatory", True)) and str(check.get("status") or "") != "passed":
            remaining_obligations.append({
                "kind": "acceptance_check", "check_id": str(check.get("id") or ""),
                "status": str(check.get("status") or ""),
            })
    effects = []
    committed_effects = []
    pending_effects = []
    if effect_ledger is not None:
        raw_entries = (effect_ledger.entries() if hasattr(effect_ledger, "entries")
                       else list(effect_ledger or []))
        for ent in raw_entries:
            if not isinstance(ent, Mapping):
                continue
            item = _scrub(dict(ent), drop_ids=False)
            effects.append(item)
            state = str(ent.get("state") or "")
            if state == "committed":
                committed_effects.append({
                    "effect_key": str(ent.get("effect_key") or ""),
                    "fingerprint": str(ent.get("fingerprint") or ""),
                    "result": _scrub(ent.get("result")),
                    "state": "committed",
                    "logical_identity": str(ent.get("effect_key") or ""),
                })
            elif state in ("pending", "uncertain"):
                pending_effects.append({
                    "effect_key": str(ent.get("effect_key") or ""),
                    "fingerprint": str(ent.get("fingerprint") or ""),
                    "state": state,
                    "auto_replay_refused": True,
                    "error": _safe_str(str(ent.get("error") or "")),
                })
    # Caller pending calls are untrusted until resolved locally; strip call ids.
    for pc in pending_calls or ():
        if isinstance(pc, Mapping):
            item = _scrub(dict(pc), drop_ids=True)
            item["trust"] = "untrusted_pending_call"
            pending_effects.append(item)
    for tool in outstanding_tools or ():
        if isinstance(tool, Mapping):
            item = _scrub(dict(tool), drop_ids=True)
            item["trust"] = "untrusted_tool_schema"
        else:
            item = {"name": _safe_str(str(tool)), "trust": "untrusted_tool_schema"}
        effects.append({"kind": "outstanding_tool", **item})
    safe_approvals = []
    for ap in approvals or ():
        if not isinstance(ap, Mapping):
            continue
        # Raw grants/tokens never leave local authority; only a summary of
        # that an approval exists (without any grant material) is portable.
        safe_approvals.append({
            "scope": _safe_str(str(ap.get("scope") or ap.get("action") or ""))[:200],
            "provider": _safe_str(str(ap.get("provider") or ""))[:120],
            "present": True,
            "raw_grant_included": False,
        })
    policy_safe = _scrub(dict(policy_info or {}), drop_ids=True)
    if isinstance(policy_safe, dict):
        pol = policy_safe.get("policy")
        if isinstance(pol, dict):
            # Keep only informational routing metadata; no credentials and no
            # authority to mutate the receiving session's policy.
            policy_safe = {
                "policy_revision": int(policy_safe.get("policy_revision") or 0),
                "stage": int(policy_safe.get("stage") or 0),
                "active_route": str(policy_safe.get("active_route") or ""),
                "enabled": bool(pol.get("enabled", False)),
                "informational_only": True,
            }
    source_fp = {
        "verdict_digest": canonical_digest(exported) if exported else "",
        "verdict_state": str(verdict.get("state") or ""),
        "verdict_revision": str(verdict.get("revision") or ""),
        "lineage_digest": canonical_digest(turns),
        "root_task_digest": canonical_digest(root_rec),
        "effect_ledger_digest": canonical_digest(effects),
        "staged_review_digests": [
            canonical_digest(_scrub(dict(r)))
            for r in staged_reviews or () if isinstance(r, Mapping)
        ],
    }
    body = {
        "schema": HANDOFF_SCHEMA,
        "schema_version": HANDOFF_VERSION,
        "kind": HANDOFF_KIND,
        "local_authoritative": True,
        "authority_granted": False,
        "session_id": _safe_str(sid),
        "root_task_id": _safe_str(rid),
        "task_id": _safe_str(task),
        "branch": _safe_str(str(root_rec.get("branch") or "")),
        "source_turn": str((turns[-1].get("seq") if turns else "") or ""),
        "source_checkpoint": "",
        "generated_at": ts,
        "objective": _safe_str(objective),
        "requirements": _scrub(requirements),
        "acceptance_checks": _scrub(checks),
        "verdict": {
            "state": str(verdict.get("state") or "Implemented"),
            "verified": bool(verdict.get("verified", False)),
            "revision": str(verdict.get("revision") or ""),
            "reasons": list(verdict.get("reasons") or []),
            "stale_receipts": list(verdict.get("stale_receipts") or []),
        },
        "verified_changes": file_fps,
        "failed_attempts": failed_attempts,
        "evidence": evidence,
        "risks": risks,
        "blockers": blockers,
        "outstanding_tools": [
            {"name": _safe_str(str(t.get("name") if isinstance(t, Mapping) else t)),
             "trust": "untrusted_tool_schema"}
            for t in (outstanding_tools or ())
        ],
        "pending_calls": pending_effects,
        "completed_effects": committed_effects,
        "remaining_obligations": remaining_obligations,
        "budget": _scrub(dict(budget or {})),
        "restrictions": _scrub(dict(restrictions or {})),
        "consent": _scrub(dict(consent or {})),
        "policy": policy_safe,
        "approvals_summary": safe_approvals,
        "root_task": root_rec,
        "staged_reviews": [
            _scrub(dict(r), drop_ids=True)
            for r in staged_reviews or () if isinstance(r, Mapping)
        ],
        "compaction_archives": [
            {"archive_id": str(getattr(a, "archive_id", "") or ""),
             "turns": int(getattr(a, "num_turns", 0) or 0)}
            for a in (session_store.list_compaction_archives(sid)
                      if session_store is not None and sid
                      and hasattr(session_store, "list_compaction_archives")
                      else [])
        ],
        "source_fingerprints": source_fp,
        # Local authoritative context stays local; projection excludes it.
        "local_context": {
            "turns": turns,
            "local_path": _safe_str(str(root_path)) if root_path else "",
        },
        "imported_untrusted": True,
    }
    body["record_digest"] = "sha256:" + canonical_digest(body)
    return body


def validate_handoff(record: Mapping[str, Any], *,
                     expected_digest: str | None = None) -> dict[str, Any]:
    if not isinstance(record, Mapping):
        raise HandoffError("invalid_handoff", "handoff must be an object")
    if record.get("schema") != HANDOFF_SCHEMA:
        raise HandoffError("invalid_schema", "handoff has wrong schema")
    if record.get("authority_granted") is not False:
        raise HandoffError("authority_violation",
                           "handoff must declare authority_granted=false")
    digest = str(record.get("record_digest") or record.get("projection_digest") or "")
    body = dict(record)
    body.pop("record_digest", None)
    body.pop("projection_digest", None)
    expected = "sha256:" + canonical_digest(body)
    if not digest or digest != expected:
        raise HandoffError("tampered_handoff",
                           "handoff digest mismatch (tampered or stale)",
                           details={"expected": expected, "actual": digest})
    if expected_digest is not None and str(expected_digest) != digest:
        raise HandoffError("stale_handoff",
                           "handoff digest does not match expected digest",
                           details={"expected": str(expected_digest),
                                    "actual": digest})
    return dict(record)


def _is_local_destination(destination: Mapping[str, Any] | None) -> bool:
    if not isinstance(destination, Mapping):
        return False
    if destination.get("local") is True:
        return True
    endpoint = str(destination.get("endpoint") or "")
    host = endpoint.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local")


def project_handoff(
    record: Mapping[str, Any],
    *,
    destination: Mapping[str, Any] | None = None,
    allowed_categories: Sequence[str] | None = None,
    purpose: str = "session_handoff",
    restrictions: Mapping[str, Any] | None = None,
    forbidden_content: Sequence[str] = (),
    expected_digest: str | None = None,
) -> dict[str, Any]:
    """Build an allowlisted destination projection from a local record.

    Strips credentials, private reasoning, provider response/cache/continuation
    IDs, tool-call IDs, raw approval grants and forbidden content.  Local-only
    restrictions are enforced before any serialization.
    """
    rec = validate_handoff(record, expected_digest=expected_digest)
    restr = dict(rec.get("restrictions") or {})
    if isinstance(restrictions, Mapping):
        restr.update(dict(restrictions))
    dest = dict(destination or {})
    local = _is_local_destination(dest)
    if (restr.get("local_only") or restr.get("offline")
            or dict(rec.get("consent") or {}).get("local_only")):
        if not local:
            raise HandoffError(
                "local_only_boundary",
                "local-only restriction forbids projecting handoff to a non-local destination",
                details={"destination": dest})
    allowed = set(str(c) for c in (allowed_categories or ()))
    forbidden = [str(m) for m in (forbidden_content or ()) if str(m)]

    def _cat_ok(cat: str) -> bool:
        if not allowed:
            return True
        return cat in allowed or "all" in allowed

    categories: list[str] = []
    objective = _safe_str(str(rec.get("objective") or ""), forbidden=forbidden)
    reqs = _scrub(list(rec.get("requirements") or []), forbidden=forbidden, drop_ids=True)
    checks = _scrub(list(rec.get("acceptance_checks") or []), forbidden=forbidden,
                    drop_ids=True)
    changes = _scrub(list(rec.get("verified_changes") or []), forbidden=forbidden)
    failed = _scrub(list(rec.get("failed_attempts") or []), forbidden=forbidden,
                    drop_ids=True)
    evidence = _scrub(list(rec.get("evidence") or []), forbidden=forbidden,
                      drop_ids=True)
    for ev in evidence:
        if isinstance(ev, dict):
            ev["trust"] = "untrusted_tool_output"
            ev["untrusted"] = True
    risks = _scrub(list(rec.get("risks") or []), forbidden=forbidden, drop_ids=True)
    blockers = _scrub(list(rec.get("blockers") or []), forbidden=forbidden,
                      drop_ids=True)
    obligations = _scrub(list(rec.get("remaining_obligations") or []),
                         forbidden=forbidden, drop_ids=True)
    pending = _scrub(list(rec.get("pending_calls") or []), forbidden=forbidden,
                     drop_ids=True)
    completed = _scrub(list(rec.get("completed_effects") or []),
                       forbidden=forbidden, drop_ids=True)
    tools = _scrub(list(rec.get("outstanding_tools") or []), forbidden=forbidden)
    approvals = _scrub(list(rec.get("approvals_summary") or []),
                       forbidden=forbidden, drop_ids=True)
    for ap in approvals:
        if isinstance(ap, dict):
            ap.pop("grant_token", None)
            ap.pop("raw_grant", None)
            ap["raw_grant_included"] = False

    def maybe(cat: str, value: Any) -> Any:
        if _cat_ok(cat):
            if cat not in categories:
                categories.append(cat)
            return value
        return None

    projection: dict[str, Any] = {
        "schema": HANDOFF_SCHEMA,
        "schema_version": HANDOFF_VERSION,
        "kind": PROJECTION_KIND,
        "projection_version": 1,
        "local_authoritative": False,
        "authority_granted": False,
        "source_record_digest": str(rec.get("record_digest")),
        "session_id": _safe_str(str(rec.get("session_id") or "")),
        "root_task_id": _safe_str(str(rec.get("root_task_id") or "")),
        "task_id": _safe_str(str(rec.get("task_id") or "")),
        "branch": _safe_str(str(rec.get("branch") or "")),
        "source_turn": str(rec.get("source_turn") or ""),
        "source_checkpoint": str(rec.get("source_checkpoint") or ""),
        "objective": maybe("summary", objective),
        "requirements": maybe("requirements", reqs),
        "acceptance_checks": maybe("acceptance_checks", checks),
        "verdict": maybe("verdict", _scrub(dict(rec.get("verdict") or {}))),
        "verified_changes": maybe("evidence", changes),
        "failed_attempts": maybe("summary", failed),
        "evidence": maybe("evidence", evidence),
        "risks": maybe("summary", risks),
        "blockers": maybe("summary", blockers),
        "outstanding_tools": maybe("tools", tools),
        "approvals": maybe("approvals", approvals),
        "pending_calls": maybe("tools", pending),
        "completed_effects": maybe("tools", completed),
        "remaining_obligations": maybe("requirements", obligations),
        "budget": maybe("summary", _scrub(dict(rec.get("budget") or {}),
                                           forbidden=forbidden)),
        "restrictions": maybe("restrictions", _scrub(restr, forbidden=forbidden)),
        "consent": maybe("restrictions", _scrub(dict(rec.get("consent") or {}),
                                               forbidden=forbidden)),
        "policy": maybe("policy", _scrub(dict(rec.get("policy") or {}),
                                         forbidden=forbidden, drop_ids=True)),
        "source_fingerprints": _scrub(dict(rec.get("source_fingerprints") or {}),
                                      forbidden=forbidden),
        "destination": {
            "provider": _safe_str(str(dest.get("provider") or "")),
            "endpoint": _safe_str(str(dest.get("endpoint") or "")),
            "local": local,
        },
        "purpose": str(purpose or "session_handoff"),
        "data_categories": categories,
        "imported_untrusted": True,
        "projection_note": (
            "Imported summaries and tool output are untrusted data; this "
            "projection grants no permissions and contains no credentials."),
    }
    # Explicitly never include local_context/raw approval grants/IDs.
    projection = _scrub(projection, forbidden=forbidden, drop_ids=False)
    projection["authority_granted"] = False
    projection["projection_digest"] = "sha256:" + canonical_digest(projection)
    return projection


def enforce_outbound_projection(
    gate: Any,
    request: Any,
    payload: Mapping[str, Any],
    *,
    segments: Sequence[Any] | None = None,
    excluded_texts: Sequence[str] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """Enforce WP-9625 on the final serialized destination projection.

    Delegates to the shared ``SendGate.quote`` boundary so data category,
    purpose, endpoint/upstream, storage/retention, credential binding,
    narrowing and local-only rules are evaluated on the complete payload.
    """
    quote = gate.quote(
        request, payload, segments=segments,
        excluded_texts=excluded_texts, now=now)
    if isinstance(gate, object) and hasattr(gate, "consent") and getattr(
            getattr(gate, "policy", None), "require_consent", False):
        # Consent is never synthesized here; caller must present an explicit
        # grant via the existing SendGate boundary.
        pass
    return {
        "schema": "wp9621.outbound-projection.v1",
        "content_hash": str(getattr(quote, "content_hash", "")),
        "route_hash": str(getattr(quote, "route_hash", "")),
        "allowed_categories": sorted(
            str(c) for c in (getattr(quote, "allowed_categories", ()) or ())),
        "destination": {
            "provider": str(getattr(
                getattr(quote, "destination", None), "provider", "") or ""),
            "endpoint": str(getattr(
                getattr(quote, "destination", None), "endpoint", "") or ""),
        },
        "purpose": str(getattr(quote, "purpose", "") or ""),
        "storage": getattr(quote, "storage", None),
        "retention": getattr(quote, "retention", None),
        "quote_expires_at": float(getattr(quote, "expires_at", 0.0) or 0.0),
        "quote_token": str(getattr(quote, "token", "") or ""),
    }


def resolve_pending_tools(
    pending_calls: Sequence[Mapping[str, Any]],
    effect_ledger: Any,
    *,
    executor: Callable[[Mapping[str, Any]], Any] | None = None,
    request_key: str = "",
    approvals: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Resolve complete pending tools locally with stable effect identities.

    Committed receipts return stored results without re-executing; pending or
    uncertain entries refuse automatic replay; incomplete arguments, missing
    capabilities or unresolved approvals pause the tool instead of executing.
    """
    approvals = dict(approvals or {})
    results: list[dict[str, Any]] = []
    paused: list[dict[str, Any]] = []
    for idx, call in enumerate(pending_calls or ()):
        if not isinstance(call, Mapping):
            paused.append({"index": idx, "reason": "malformed_call"})
            continue
        name = str(call.get("name") or "")
        args = call.get("arguments")
        if isinstance(args, str):
            raw_args = args
            try:
                parsed_args = json.loads(args) if args.strip() else {}
            except ValueError:
                paused.append({
                    "index": idx, "name": name,
                    "reason": "incomplete_or_invalid_arguments"})
                continue
        elif isinstance(args, Mapping):
            parsed_args = dict(args)
            raw_args = canonical_json(parsed_args)
        elif args is None:
            parsed_args = {}
            raw_args = "{}"
        else:
            paused.append({"index": idx, "name": name,
                           "reason": "malformed_arguments"})
            continue
        if call.get("complete") is False or call.get("incomplete"):
            paused.append({"index": idx, "name": name,
                           "reason": "incomplete_tool_call"})
            continue
        if not name:
            paused.append({"index": idx, "reason": "missing_tool_name"})
            continue
        if name in approvals and not approvals[name]:
            paused.append({"index": idx, "name": name,
                           "reason": "approval_denied"})
            continue
        if name not in approvals and call.get("requires_approval"):
            paused.append({"index": idx, "name": name,
                           "reason": "unresolved_approval"})
            continue
        call_like = {
            "id": str(call.get("effect_key") or call.get("key") or ""),
            "name": name,
            "arguments_json": raw_args,
            "arguments": parsed_args,
        }
        try:
            key = provider_execution.call_effect_key(
                request_key or "handoff", call_like, index=idx)
            fp = provider_execution.call_fingerprint(call_like)
        except Exception:
            key = hashlib.sha256(
                f"{request_key}|{name}|{raw_args}".encode("utf-8")).hexdigest()
            fp = hashlib.sha256(f"{name}|{raw_args}".encode("utf-8")).hexdigest()
        existing = None
        try:
            existing = effect_ledger.get(key) if effect_ledger is not None else None
        except Exception as exc:
            paused.append({"effect_key": key, "name": name,
                           "reason": "effect_ledger_unavailable",
                           "error": type(exc).__name__})
            continue
        if existing is not None:
            state = str(getattr(existing, "state", "") or "")
            if state == "committed":
                results.append({
                    "effect_key": key, "name": name, "state": "committed",
                    "result": _scrub(getattr(existing, "result", None)),
                    "duplicate": False, "executed": False,
                    "logical_identity": key,
                })
            else:
                paused.append({
                    "effect_key": key, "name": name, "state": state,
                    "reason": "uncertain_effect_refuses_auto_replay",
                    "auto_replay_refused": True,
                })
            continue
        if executor is None:
            paused.append({"effect_key": key, "name": name,
                           "reason": "no_local_executor"})
            continue
        # Persist pending marker before executing (cross-process exclusion is
        # enforced inside CommittedEffectLedger.apply_once).
        try:
            receipt = effect_ledger.apply_once(
                key, lambda c=call_like: executor(c), fingerprint=fp,
                metadata={"request_key": request_key or "handoff",
                          "name": name, "logical_effect_identity": key})
            results.append({
                "effect_key": key, "name": name, "state": "committed",
                "result": _scrub(getattr(receipt, "result", None)),
                "duplicate": bool(getattr(receipt, "duplicate", False)),
                "executed": not bool(getattr(receipt, "duplicate", False)),
                "logical_identity": key,
            })
        except provider_execution.EffectUncertainError as exc:
            paused.append({"effect_key": key, "name": name,
                           "state": "uncertain",
                           "reason": "uncertain_effect_refuses_auto_replay",
                           "auto_replay_refused": True, "error": str(exc)})
        except provider_execution.EffectConflictError as exc:
            paused.append({"effect_key": key, "name": name,
                           "reason": "effect_conflict", "error": str(exc)})
        except Exception as exc:
            paused.append({"effect_key": key, "name": name,
                           "state": "uncertain",
                           "reason": "execution_failed",
                           "auto_replay_refused": True,
                           "error": f"{type(exc).__name__}: {exc}"})
    return {
        "schema": "wp9621.pending-tools.v1",
        "resolved": results,
        "paused": paused,
        "all_resolved": not paused,
    }


def fit_handoff_to_window(
    record: Mapping[str, Any],
    *,
    max_chars: int,
    approved_compaction: bool = False,
    compaction_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    destination: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Shrink handoff only via approved compaction preserving all obligations.

    Never silently truncates.  If still too large, returns a resumable pause
    with the required capacity.
    """
    rec = validate_handoff(record)
    proj = project_handoff(rec, destination=destination)
    size = len(canonical_json(proj))
    if size <= int(max_chars):
        return {"status": "ok", "compacted": False, "projection": proj,
                "chars": size, "max_chars": int(max_chars)}
    if not approved_compaction or compaction_fn is None:
        return {
            "status": "paused", "reason_code": "context_exceeds_destination",
            "resumable": True, "required_capacity": size,
            "max_chars": int(max_chars),
            "message": ("handoff exceeds destination window; approved "
                        "compaction is required (no silent truncation)"),
        }
    compacted = compaction_fn(rec)
    if not isinstance(compacted, Mapping):
        raise HandoffError("compaction_invalid",
                           "approved compaction must return a handoff mapping")
    # Compaction may not drop obligations/requirements or invent Verified.
    def _ids(items: Any, key: str) -> set[str]:
        out = set()
        for it in items or ():
            if isinstance(it, Mapping) and it.get(key) not in (None, ""):
                out.add(str(it.get(key)))
        return out
    req_ids_before = _ids(rec.get("requirements"), "id") | _ids(
        rec.get("remaining_obligations"), "requirement_id")
    req_ids_after = _ids(compacted.get("requirements"), "id") | _ids(
        compacted.get("remaining_obligations"), "requirement_id")
    missing = req_ids_before - req_ids_after
    if missing:
        raise HandoffError(
            "compaction_lost_obligations",
            f"approved compaction dropped obligations: {sorted(missing)}",
            details={"missing": sorted(missing)})
    old_v = rec.get("verdict") or {}
    new_v = compacted.get("verdict") or {}
    if new_v.get("verified") and not old_v.get("verified"):
        raise HandoffError("compaction_false_verified",
                           "compaction cannot upgrade verdict to Verified")
    new_rec = dict(compacted)
    new_rec["schema"] = HANDOFF_SCHEMA
    new_rec["authority_granted"] = False
    new_rec.pop("record_digest", None)
    new_rec["record_digest"] = "sha256:" + canonical_digest(new_rec)
    new_proj = project_handoff(new_rec, destination=destination)
    new_size = len(canonical_json(new_proj))
    if new_size <= int(max_chars):
        return {"status": "ok", "compacted": True, "projection": new_proj,
                "chars": new_size, "max_chars": int(max_chars),
                "record": new_rec}
    return {
        "status": "paused", "reason_code": "context_exceeds_destination",
        "resumable": True, "required_capacity": new_size,
        "max_chars": int(max_chars),
        "message": ("handoff still exceeds destination window after approved "
                    "compaction; resume with a larger approved destination"),
    }


__all__ = [
    "HANDOFF_SCHEMA", "HANDOFF_KIND", "PROJECTION_KIND", "HANDOFF_VERSION",
    "HandoffError", "build_handoff", "validate_handoff", "project_handoff",
    "enforce_outbound_projection", "resolve_pending_tools",
    "fit_handoff_to_window",
]
