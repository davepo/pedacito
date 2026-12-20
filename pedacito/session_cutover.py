"""WP-9621 authoritative opt-in session cutover service.

This module is the frozen backend contract for ordered, owner-authorized
session cutover policies.  It stores only approved route references,
fingerprints and grant/credential-readiness booleans -- never credentials --
in a versioned ``routing`` section of the canonical billing ledger.  Policy
saves, stage edits, disables, pause records, stage advancement and the
dispatch reservation are committed in one ``BillingLedger._locked_state``
write.

Frozen schemas (sample payloads)
--------------------------------
Policy (``wp9621.policy.v1``)::

    {
      "schema": "wp9621.policy.v1",
      "revision": 3,
      "enabled": true,
      "initial_route": "astra",
      "rules": [
        {"id": "context", "metric": "next_input_tokens",
         "operator": "gte", "threshold": 270000, "destination": "neon"},
        {"id": "spend", "metric": "settled_micro_usd", "operator": "gte",
         "threshold": 10000000, "mode": "settled", "destination": "flash"}
      ],
      "destinations": {
        "astra": {"fingerprint": "sha256:...", "profile": "astra",
                  "provider": "openai", "model": "gpt-6.3-astra",
                  "endpoint": "https://...", "local": false,
                  "credential_ready": true}
      }
    }

Owner authority argument used by every owner-only API::

    {"owner": true, "actor": "owner", "delegated": false,
     "project_controlled": false, "read_only": false}

or the keyword ``owner=True`` (defaults fail closed: owner=False).

Status (``wp9621.status.v1``)::

    {
      "schema": "wp9621.status.v1",
      "policy_revision": 3, "stage": 2, "stage_revision": 4,
      "active_route": "flash", "active_route_fingerprint": "sha256:...",
      "source_revision": 12, "ledger_revision": 12,
      "policy": {...}, "counters": {...}, "pending_pause": null,
      "last_decision": {...}, "next_trigger": {...},
      "history_count": 4, "read_only": false
    }

Decision record (redacted, persisted as ``last_decision``)::

    {
      "schema": "wp9621.decision.v1",
      "reason_code": "rule_satisfied",
      "trigger": {"rule_id": "spend", "metric": "settled_micro_usd",
                  "operator": "gte", "threshold": 10000000,
                  "value": 10000000, "evidence": "exact"},
      "source_route": "neon", "destination_route": "flash",
      "skipped_stages": [1], "policy_revision": 3, "stage": 2,
      "stage_revision": 4, "source_revision": 11,
      "payload_digest": "sha256:...", "maximum_liability_micro_usd": 1234,
      "reservation_id": "res_...", "permit_id": "pmt_...",
      "timestamp": 1700000000.0
    }

Prepare result (``wp9621.prepare.v1``)::

    {
      "schema": "wp9621.prepare.v1", "status": "ready",
      "policy_revision": 3, "stage": 2, "stage_revision": 4,
      "source_revision": 11, "selected_route": "flash",
      "selected_route_fingerprint": "sha256:...",
      "selected_route_detail": {"profile": "flash", ...},
      "route_changed": true, "decision": {...},
      "permit": {"schema": "wp9621.dispatch-permit.v1", ...}
    }

Paused prepare returns ``status: "paused"`` with ``pause``:

    ``{"reason_code": "unknown_next_input", "blocking_reasons": [...],
        "resumable": true, "required_capacity": null,
        "message": "...", "counters": {...}}``

Errors use ``wp9621.error.v1``: ``{"code", "message", "reasons",
"details"}``.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
import uuid
from typing import Any, Mapping, Sequence

from . import billing

POLICY_SCHEMA = "wp9621.policy.v1"
STATE_SCHEMA = "wp9621.route-state.v1"
STATUS_SCHEMA = "wp9621.status.v1"
DECISION_SCHEMA = "wp9621.decision.v1"
PREVIEW_SCHEMA = "wp9621.preview.v1"
PREPARE_SCHEMA = "wp9621.prepare.v1"
PERMIT_SCHEMA = "wp9621.dispatch-permit.v1"
ERROR_SCHEMA = "wp9621.error.v1"

MAX_RULES = 64
TOKEN_METRICS = (
    "next_input_tokens", "cumulative_input_tokens",
    "cumulative_output_tokens", "cumulative_total_tokens",
)
SPEND_METRIC = "settled_micro_usd"
METRICS = TOKEN_METRICS + (SPEND_METRIC,)
OPERATORS = ("gte", "gt", "lte", "lt")
SPEND_MODES = ("settled", "preventive")
EXACT_EV = "exact"
BOUND_EV = "defensible_upper_bound"
UNKNOWN_EV = "unknown"

_ROUTE_EXCLUDED_KEYS = frozenset({
    "api_key", "api_key_env", "api_key_keyring", "api_key_ref",
    "authorization", "headers",
})


class CutoverError(RuntimeError):
    """Base typed WP-9621 error (fail closed, no silent fallback)."""

    def __init__(self, code: str, message: str, *,
                 reasons: Sequence[str] = (),
                 details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.reasons = tuple(str(r) for r in (reasons or ()))
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": ERROR_SCHEMA,
            "code": self.code,
            "message": self.message,
            "reasons": list(self.reasons),
            "details": dict(self.details),
        }


class CutoverValidationError(CutoverError):
    def __init__(self, message: str, **kw: Any) -> None:
        super().__init__("validation_failed", message, **kw)


class CutoverAuthorizationError(CutoverError):
    def __init__(self, code: str, message: str, **kw: Any) -> None:
        super().__init__(code, message, **kw)


class CutoverStaleError(CutoverError):
    def __init__(self, message: str, **kw: Any) -> None:
        super().__init__("stale_decision", message, **kw)


class CutoverPaused(CutoverError):
    def __init__(self, message: str, *, pause: Mapping[str, Any] | None = None,
                 **kw: Any) -> None:
        super().__init__(str(kw.pop("code", "cutover_paused")), message, **kw)
        self.pause = dict(pause or {})


class CutoverRefused(CutoverError):
    pass


def owner_authority(actor: str = "owner") -> dict[str, Any]:
    return {"owner": True, "actor": str(actor or "owner"),
            "delegated": False, "project_controlled": False,
            "read_only": False}


def _require_owner(
    *,
    authority: Mapping[str, Any] | None = None,
    owner: bool = False,
    actor: str = "",
    read_only: bool = False,
    delegated: bool = False,
    project_controlled: bool = False,
) -> dict[str, Any]:
    """Fail closed unless an explicit, non-delegated owner authority is given."""
    auth = dict(authority or {})
    is_owner = bool(auth.get("owner", False)) or bool(owner)
    if auth.get("read_only") or read_only:
        raise CutoverAuthorizationError(
            "read_only", "read-only handle cannot mutate or inspect cutover state")
    if auth.get("delegated") or delegated:
        raise CutoverAuthorizationError(
            "delegated_not_owner", "delegated workers cannot manage cutover policy")
    if auth.get("project_controlled") or project_controlled:
        raise CutoverAuthorizationError(
            "project_controlled_not_owner",
            "project-controlled mutations cannot manage cutover policy")
    if not is_owner or str(auth.get("actor") or actor or "owner") == "delegated":
        raise CutoverAuthorizationError(
            "owner_required", "cutover operation is owner-only")
    return {
        "owner": True,
        "actor": str(auth.get("actor") or actor or "owner"),
        "delegated": False,
        "project_controlled": False,
        "read_only": False,
    }


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str)


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def payload_digest(payload: Any) -> str:
    return canonical_digest(payload)


def _profile_body(cfg: Any, profile: str) -> Mapping[str, Any]:
    profiles = getattr(cfg, "profiles", None)
    if isinstance(profiles, Mapping):
        body = profiles.get(profile)
        if isinstance(body, Mapping):
            return body
    return {}


def _profile_context_tokens(cfg: Any, profile: str, route: Any) -> int:
    body = _profile_body(cfg, profile)
    for key in ("context_tokens", "context_window", "max_context_tokens"):
        if key in body:
            try:
                n = int(body.get(key) or 0)
                if n > 0:
                    return n
            except (TypeError, ValueError):
                pass
    same_ep = (str(getattr(cfg, "base_url", "") or "").rstrip("/")
               == str(getattr(route, "endpoint", "") or "").rstrip("/"))
    if same_ep:
        try:
            return int(getattr(cfg, "context_tokens", 0) or 0)
        except (TypeError, ValueError):
            return 0
    try:
        return int(body.get("max_output_tokens") or 0) and 0 or 0
    except (TypeError, ValueError):
        return 0


def _route_price_snapshot(cfg: Any, profile: str, route: Any) -> dict[str, Any]:
    body = _profile_body(cfg, profile)
    same_ep = (str(getattr(cfg, "base_url", "") or "").rstrip("/")
               == str(getattr(route, "endpoint", "") or "").rstrip("/"))
    out: dict[str, Any] = {}
    for key in ("price_input_per_mtok", "price_output_per_mtok",
                "price_cached_per_mtok", "price_cache_write_per_mtok",
                "price_version"):
        if key in body:
            out[key] = body.get(key)
        elif same_ep:
            out[key] = getattr(cfg, key, None)
        else:
            out[key] = None
    out["input_per_mtok"] = route.price_input_per_mtok
    out["output_per_mtok"] = route.price_output_per_mtok
    out["max_output_tokens"] = route.max_output_tokens
    out["model_version"] = str(getattr(route, "model_version", "") or "")
    out["provider"] = str(route.provider or "")
    out["endpoint"] = str(route.endpoint or "").rstrip("/")
    out["model"] = str(route.model or "")
    out["local"] = bool(route.local)
    out["credential_id"] = str(getattr(route, "credential_id", "") or "")
    out["allowed_categories"] = sorted(str(c)
                                       for c in (route.allowed_categories or ()))
    return out


def _credential_ready(cfg: Any, profile: str, route: Any) -> bool:
    if getattr(route, "local", False):
        return True
    body = _profile_body(cfg, profile)
    same_ep = (str(getattr(route, "endpoint", "") or "").rstrip("/")
               == str(getattr(cfg, "base_url", "") or "").rstrip("/"))
    # A target profile's own credential fields are authoritative; never
    # inherit another endpoint/profile's key.  Only the active base config
    # for the SAME endpoint may supply the credential.
    sources = [body] if body else [cfg]
    if same_ep and (not body or body is not cfg):
        sources.append(cfg)
    for src in sources:
        for key in ("api_key", "api_key_ref", "api_key_keyring",
                    "credential_id"):
            try:
                if str(getattr_or_key(src, key) or "").strip():
                    return True
            except Exception:
                continue
        env_name = str(getattr_or_key(src, "api_key_env") or "").strip()
        if env_name and os.environ.get(env_name):
            return True
    return False


def getattr_or_key(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _norm_url_model(model: str) -> str:
    raw = str(model or "").strip()
    if raw.startswith("models/"):
        raw = raw[len("models/"):].strip()
    return raw


def extract_url_addressed_model(url: str) -> str:
    """Return decoded model name from Gemini ``.../models/{model}:generateContent``
    or ``:streamGenerateContent`` URLs; ``""`` for body-addressed endpoints."""
    raw = str(url or "").split("?", 1)[0].strip()
    if not raw or "/models/" not in raw:
        return ""
    after_models = raw.rsplit("/models/", 1)[1]
    model_part, sep, action = after_models.rpartition(":")
    if not sep or action not in ("generateContent", "streamGenerateContent"):
        return ""
    from urllib.parse import unquote
    return _norm_url_model(unquote(model_part))


def _resolve_routes(cfg: Any) -> tuple[list[Any], dict[str, str], dict[str, Any]]:
    """Return (routes, profile_for_key, route_by_profile)."""
    from . import model_policy as mp
    routes, profile_for_key, _stale = mp.routes_from_cfg(cfg)
    by_profile: dict[str, Any] = {}
    for r in routes:
        prof = profile_for_key.get(r.key, "")
        if prof:
            by_profile[prof] = r
        by_profile.setdefault(r.key, r)
    return routes, profile_for_key, by_profile


def resolve_route_ref(cfg: Any, ref: str) -> tuple[Any | None, str]:
    """Resolve an approved destination reference against configured profiles."""
    ref = str(ref or "").strip()
    if not ref:
        return None, ""
    routes, profile_for_key, by_profile = _resolve_routes(cfg)
    if ref in by_profile:
        route = by_profile[ref]
        profile = profile_for_key.get(route.key, ref if ref in (getattr(cfg, "profiles", {}) or {}) else "")
        return route, profile or ref
    for r in routes:
        if r.key == ref:
            return r, profile_for_key.get(r.key, "")
    return None, ""


def _route_entry(cfg: Any, ref: str, *, require_ready: bool = False) -> tuple[dict[str, Any], Any, str]:
    route, profile = resolve_route_ref(cfg, ref)
    if route is None:
        raise CutoverValidationError(
            f"destination route {ref!r} is not an approved configured route",
            reasons=["destination_not_configured"], details={"route": ref})
    mode = str(getattr(cfg, "model_policy_mode", "") or "").strip().lower()
    if getattr(route, "local", False) is False and bool(
            getattr(cfg, "local_only", False)
            or getattr(cfg, "offline", False)
            or mode == "local_only"):
        raise CutoverValidationError(
            f"route {ref!r} is hosted but session is local-only/offline",
            reasons=["local_only_boundary"], details={"route": ref})
    if mode == "fixed_model":
        raise CutoverValidationError(
            "fixed model remains pinned; cutover chains are not allowed",
            reasons=["fixed_model_pinned"], details={"route": ref})
    if mode == "hybrid" and not getattr(route, "local", False):
        from .model_policy import consent_from_cfg
        consent = consent_from_cfg(cfg)
        status = consent.status() if consent is not None else "missing"
        if status != "active":
            raise CutoverValidationError(
                f"hybrid consent {status} cannot authorize hosted destination",
                reasons=["hybrid_consent_" + status], details={"route": ref})
        if consent is not None and consent.provider and consent.provider != route.provider:
            raise CutoverValidationError(
                "hybrid consent is scoped to another provider",
                reasons=["consent_provider_mismatch"], details={"route": ref})
    ready = bool(getattr(route, "available", True)) and _credential_ready(
        cfg, profile, route)
    if not bool(getattr(route, "available", True)):
        raise CutoverValidationError(
            f"destination route {ref!r} is unavailable",
            reasons=["route_unavailable"], details={"route": ref})
    if require_ready and not ready:
        reasons = ["credential_missing"] if not getattr(route, "local", False) else []
        if reasons:
            raise CutoverValidationError(
                f"destination route {ref!r} has no ready credential",
                reasons=reasons, details={"route": ref})
    prices = _route_price_snapshot(cfg, profile, route)
    fp_obj = {
        "profile": profile,
        "provider": str(route.provider or ""),
        "endpoint": str(route.endpoint or "").rstrip("/"),
        "model": str(route.model or ""),
        "local": bool(route.local),
        "prices": prices,
        "max_output_tokens": route.max_output_tokens,
        "model_version": str(getattr(route, "model_version", "") or ""),
        "credential_id": str(getattr(route, "credential_id", "") or ""),
        "allowed_categories": sorted(str(c)
                                     for c in (route.allowed_categories or ())),
    }
    entry = {
        "fingerprint": "sha256:" + canonical_digest(fp_obj),
        "profile": profile,
        "provider": str(route.provider or ""),
        "model": str(route.model or ""),
        "endpoint": str(route.endpoint or "").rstrip("/"),
        "local": bool(route.local),
        "credential_ready": ready,
        "prices": {
            "input_per_mtok": route.price_input_per_mtok,
            "output_per_mtok": route.price_output_per_mtok,
            "cached_per_mtok": prices.get("price_cached_per_mtok"),
            "cache_write_per_mtok": prices.get("price_cache_write_per_mtok"),
        },
        "context_tokens": _profile_context_tokens(cfg, profile, route),
        "max_output_tokens": route.max_output_tokens,
    }
    return entry, route, profile


def _validate_int(value: Any, *, name: str, positive: bool = True) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CutoverValidationError(
            f"{name} must be a strict integer",
            reasons=[f"invalid_{name}"], details={"field": name})
    if positive and value <= 0:
        raise CutoverValidationError(
            f"{name} must be positive",
            reasons=[f"invalid_{name}"], details={"field": name})
    if not positive and value < 0:
        raise CutoverValidationError(
            f"{name} must be non-negative",
            reasons=[f"invalid_{name}"], details={"field": name})
    return int(value)


def validate_policy(
    cfg: Any,
    policy_doc: Mapping[str, Any],
    *,
    require_ready: bool = False,
) -> dict[str, Any]:
    """Strictly validate and canonicalize a policy document."""
    if not isinstance(policy_doc, Mapping):
        raise CutoverValidationError("policy must be an object",
                                     reasons=["invalid_policy"])
    if policy_doc.get("schema") != POLICY_SCHEMA:
        raise CutoverValidationError(
            f"policy schema must be {POLICY_SCHEMA}",
            reasons=["invalid_schema"])
    allowed_keys = {"schema", "revision", "enabled", "initial_route",
                    "rules", "destinations", "description", "notes"}
    extra = set(policy_doc) - allowed_keys
    if extra:
        raise CutoverValidationError(
            f"unknown policy field(s): {sorted(extra)}",
            reasons=["unknown_policy_fields"], details={"fields": sorted(extra)})
    if not isinstance(policy_doc.get("enabled"), bool):
        raise CutoverValidationError("enabled must be boolean",
                                     reasons=["invalid_enabled"])
    revision = policy_doc.get("revision", 0)
    revision = _validate_int(revision, name="revision", positive=False)
    initial_route = str(policy_doc.get("initial_route") or "").strip()
    if not initial_route:
        raise CutoverValidationError("initial_route is required",
                                     reasons=["invalid_initial_route"])
    raw_rules = policy_doc.get("rules")
    if not isinstance(raw_rules, list):
        raise CutoverValidationError("rules must be a bounded list",
                                     reasons=["invalid_rules"])
    if len(raw_rules) > MAX_RULES:
        raise CutoverValidationError(
            f"rules list exceeds {MAX_RULES} entries",
            reasons=["rules_too_many"])
    destinations: dict[str, dict[str, Any]] = {}

    def _dest(ref: str) -> str:
        ref = str(ref or "").strip()
        if not ref or len(ref) > 200 or "\x00" in ref:
            raise CutoverValidationError("invalid destination reference",
                                         reasons=["invalid_destination"])
        if ref not in destinations:
            entry, _route, profile = _route_entry(cfg, ref,
                                                  require_ready=require_ready)
            # Canonicalize to the profile name when available; store fingerprints.
            canonical = profile or ref
            destinations[canonical] = entry
            if canonical != ref:
                destinations[ref] = entry
        return ref

    initial_ref = _dest(initial_route)
    seen_ids: set[str] = set()
    rules: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_rules):
        if not isinstance(raw, Mapping):
            raise CutoverValidationError(
                f"rule[{idx}] must be an object", reasons=["invalid_rule"],
                details={"index": idx})
        allowed_rule = {"id", "metric", "operator", "threshold",
                        "destination", "mode", "description"}
        bad = set(raw) - allowed_rule
        if bad:
            raise CutoverValidationError(
                f"rule[{idx}] has unknown field(s): {sorted(bad)}",
                reasons=["unknown_rule_fields"], details={"index": idx})
        rid = str(raw.get("id") or "").strip()
        if not rid or len(rid) > 80 or any(c.isspace() for c in rid):
            raise CutoverValidationError(
                f"rule[{idx}] id must be a bounded non-empty identifier",
                reasons=["invalid_rule_id"], details={"index": idx})
        if rid in seen_ids:
            raise CutoverValidationError(
                f"duplicate rule id {rid!r}",
                reasons=["duplicate_rule_id"], details={"rule_id": rid})
        seen_ids.add(rid)
        metric = str(raw.get("metric") or "")
        if metric not in METRICS:
            raise CutoverValidationError(
                f"rule {rid!r} has unknown metric {metric!r}",
                reasons=["unknown_metric"], details={"rule_id": rid})
        operator = str(raw.get("operator") or "")
        if operator not in OPERATORS:
            raise CutoverValidationError(
                f"rule {rid!r} has unknown operator {operator!r}",
                reasons=["unknown_operator"], details={"rule_id": rid})
        threshold = _validate_int(raw.get("threshold"), name="threshold")
        mode = raw.get("mode")
        if metric == SPEND_METRIC:
            mode = str(mode or "settled")
            if mode not in SPEND_MODES:
                raise CutoverValidationError(
                    f"rule {rid!r} has unknown spend mode {mode!r}",
                    reasons=["unknown_spend_mode"], details={"rule_id": rid})
        else:
            if mode not in (None, ""):
                raise CutoverValidationError(
                    f"rule {rid!r} mode is only valid for settled_micro_usd",
                    reasons=["mode_not_applicable"], details={"rule_id": rid})
            mode = None
        destination = _dest(str(raw.get("destination") or ""))
        rule = {
            "id": rid, "metric": metric, "operator": operator,
            "threshold": threshold, "destination": destination,
        }
        if mode is not None:
            rule["mode"] = mode
        if raw.get("description"):
            rule["description"] = str(raw["description"])[:300]
        rules.append(rule)
    # Resolve destinations by canonical profile names too.
    canonical_dest: dict[str, dict[str, Any]] = {}
    for ref, entry in destinations.items():
        canon = entry.get("profile") or ref
        canonical_dest[canon] = dict(entry)
        if ref != canon:
            canonical_dest.setdefault(ref, dict(entry))
    return {
        "schema": POLICY_SCHEMA,
        "revision": revision,
        "enabled": bool(policy_doc.get("enabled")),
        "initial_route": initial_ref,
        "rules": rules,
        "destinations": canonical_dest,
    }


def preview_policy(
    cfg: Any,
    policy_doc: Mapping[str, Any],
    *,
    ledger: Any = None,
    authority: Mapping[str, Any] | None = None,
    owner: bool = False,
    actor: str = "",
    read_only: bool = False,
    delegated: bool = False,
    project_controlled: bool = False,
) -> dict[str, Any]:
    """Owner-only dry-run preview: no state mutation, no inference."""
    _require_owner(authority=authority, owner=owner, actor=actor,
                   read_only=read_only, delegated=delegated,
                   project_controlled=project_controlled)
    try:
        policy = validate_policy(cfg, policy_doc, require_ready=False)
        ok = True
        errors: list[dict[str, Any]] = []
    except CutoverError as exc:
        policy = None
        ok = False
        errors = [exc.to_dict()]
    dests = []
    if isinstance(policy, dict):
        seen: set[str] = set()
        for ref, entry in sorted((policy.get("destinations") or {}).items()):
            canonical = str(entry.get("profile") or ref)
            if canonical in seen:
                continue
            seen.add(canonical)
            dests.append({
                "route": canonical,
                "fingerprint": entry.get("fingerprint"),
                "provider": entry.get("provider"),
                "model": entry.get("model"),
                "endpoint": entry.get("endpoint"),
                "local": entry.get("local"),
                "credential_ready": entry.get("credential_ready"),
                "prices": dict(entry.get("prices") or {}),
                "context_tokens": entry.get("context_tokens"),
                "max_output_tokens": entry.get("max_output_tokens"),
            })
    consequence = {
        "initial_stage": 0,
        "initial_route": policy.get("initial_route") if policy else None,
        "rules": [
            {"stage": i + 1, "rule_id": r["id"], "metric": r["metric"],
             "operator": r["operator"], "threshold": r["threshold"],
             "mode": r.get("mode"), "destination": r["destination"]}
            for i, r in enumerate((policy or {}).get("rules") or [])
        ],
        "previously_incurred_spend_preserved": True,
        "hard_caps_preserved": True,
        "note": ("Routing thresholds allow continued spending; independent "
                 "hard caps on every destination remain enforced."),
    }
    return {
        "schema": PREVIEW_SCHEMA,
        "ok": ok,
        "errors": errors,
        "policy": policy,
        "destinations": dests,
        "consequences": consequence,
        "authority": "owner-only",
        "inference_calls": 0,
    }


def _routing_state(state: Mapping[str, Any]) -> dict[str, Any]:
    routing = state.get("routing")
    if not isinstance(routing, dict):
        return {}
    return routing


def _stage_route(policy: Mapping[str, Any], stage: int) -> str:
    stage = int(stage)
    if stage <= 0:
        return str(policy.get("initial_route") or "")
    rules = list(policy.get("rules") or [])
    if stage > len(rules):
        raise CutoverValidationError("stage exceeds policy rules",
                                     reasons=["invalid_stage"])
    return str(rules[stage - 1].get("destination") or "")


def _copy_routing_for_write(state: dict[str, Any]) -> dict[str, Any]:
    routing = state.get("routing")
    if not isinstance(routing, dict):
        routing = {"schema": STATE_SCHEMA, "policy": None,
                   "policy_revision": 0, "stage": 0, "stage_revision": 0,
                   "active_route": "", "active_route_fingerprint": "",
                   "source_revision": 0, "last_decision": None,
                   "pending_pause": None, "permits": {}, "history": []}
        state["routing"] = routing
    routing.setdefault("schema", STATE_SCHEMA)
    routing.setdefault("permits", {})
    routing.setdefault("history", [])
    return routing


def _public_routing(routing: Mapping[str, Any]) -> dict[str, Any]:
    """Redacted status view; never exposes raw credentials."""
    out = {
        "schema": STATE_SCHEMA,
        "policy_revision": int(routing.get("policy_revision") or 0),
        "stage": int(routing.get("stage") or 0),
        "stage_revision": int(routing.get("stage_revision") or 0),
        "active_route": str(routing.get("active_route") or ""),
        "active_route_fingerprint": str(
            routing.get("active_route_fingerprint") or ""),
        "source_revision": int(routing.get("source_revision") or 0),
        "last_decision": routing.get("last_decision"),
        "pending_pause": routing.get("pending_pause"),
        "history_count": len(routing.get("history") or []),
        "policy": routing.get("policy"),
    }
    return out


def consolidate_ledgers(
    canonical: Any,
    sources: Sequence[Any],
    *,
    expected_revisions: Mapping[str, int] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Import earlier session/root receipts exactly once into ``canonical``.

    Legacy multi-ledger histories are consolidated only when a stable revision
    vector/provenance can be established (``expected_revisions`` maps ledger
    path/name -> expected revision); mismatch pauses visibly instead of
    silently summing or double-charging.  ``import_receipt`` deduplicates by
    entry_id/reservation_id.
    """
    vector: dict[str, int] = {}
    provenance: list[dict[str, Any]] = []
    ts = float(time.time() if now is None else now)
    expected = dict(expected_revisions or {})
    seen_sources: set[str] = set()
    paused: dict[str, Any] | None = None
    for src in sources:
        if src is None or src is canonical:
            continue
        path = str(getattr(src, "ledger_path", "") or "")
        if not path:
            paused = {"reason_code": "source_without_provenance",
                      "blocking_reasons": ["source_without_provenance"],
                      "resumable": True, "message": "source ledger has no stable path"}
            break
        if path in seen_sources:
            continue
        seen_sources.add(path)
        with src._locked_state(mutate=False) as st:
            rev = int(st.get("revision") or 0)
        vector[path] = rev
        expected_rev = expected.get(path, expected.get(Path(path).name))
        if expected_rev is not None and int(expected_rev) != rev:
            paused = {
                "reason_code": "stale_ledger_revision",
                "blocking_reasons": ["stale_ledger_revision"],
                "resumable": True,
                "message": f"source ledger revision {rev} != expected {expected_rev}",
                "details": {"ledger": Path(path).name,
                            "expected": int(expected_rev), "actual": rev},
            }
            break
    if paused is None:
        with canonical._locked_state(mutate=True) as cst:
            c_routing = _copy_routing_for_write(cst)
            c_routing["consolidation"] = {
                "schema": "wp9621.consolidation.v1",
                "revision_vector": dict(vector),
                "provenance": "canonical ledger import",
                "imported_at": ts,
            }
            c_routing["source_revision"] = int(cst.get("revision") or 0) + 1
    if paused is None:
        for src in sources:
            if src is None or src is canonical:
                continue
            path = str(getattr(src, "ledger_path", "") or "")
            if path in provenance:
                continue
            result = canonical.import_receipt(src, now=now)
            provenance.append({"ledger": Path(path).name,
                               "result": {k: result.get(k) for k in
                                          ("imported", "duplicates", "replaced")
                                          if k in result}})
    if paused is not None:
        return {"ok": False, "paused": True, "pause": paused,
                "revision_vector": vector}
    # Record provenance under the ledger lock after imports.
    with canonical._locked_state(mutate=True) as cst:
        c_routing = _copy_routing_for_write(cst)
        cons = c_routing.setdefault("consolidation", {})
        cons["provenance_records"] = provenance
        cons["source_revision"] = int(cst.get("revision") or 0) + 1
    return {"ok": True, "paused": False, "revision_vector": vector,
            "provenance": provenance}


def save_policy(
    ledger: Any,
    cfg: Any,
    policy_doc: Mapping[str, Any],
    *,
    expected_revision: int,
    authority: Mapping[str, Any] | None = None,
    owner: bool = False,
    actor: str = "",
    read_only: bool = False,
    delegated: bool = False,
    project_controlled: bool = False,
    explicit_stage: int | None = None,
    source_ledgers: Sequence[Any] = (),
    expected_ledger_revisions: Mapping[str, int] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Owner-only create/authorize or edit with compare-and-swap.

    Invalid edits leave the previous policy untouched.  Previously incurred
    spend, liability, ledger entries and hard caps are never reset.
    """
    auth = _require_owner(authority=authority, owner=owner, actor=actor,
                          read_only=read_only, delegated=delegated,
                          project_controlled=project_controlled)
    if getattr(ledger, "_read_only", False):
        raise CutoverAuthorizationError(
            "read_only", "read-only ledger handle cannot save cutover policy")
    policy = validate_policy(cfg, policy_doc, require_ready=True)
    if expected_revision is None or isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        raise CutoverValidationError("expected_revision must be an integer",
                                     reasons=["invalid_expected_revision"])
    ts = float(time.time() if now is None else now)
    # Pre-check the compare-and-swap BEFORE any consolidation/import so a
    # stale request performs zero canonical ledger mutations (WP-9621 F07).
    ledger_path = getattr(ledger, "ledger_path", None)
    try:
        ledger_exists = bool(ledger_path is not None and Path(ledger_path).exists())
    except Exception:
        ledger_exists = True
    if not ledger_exists:
        pre_current_rev = 0
    else:
        with ledger._locked_state(mutate=False) as pre_state:
            pre_routing = _routing_state(dict(pre_state))
            pre_current_rev = int(pre_routing.get("policy_revision") or 0)
    if expected_revision != pre_current_rev:
        raise CutoverStaleError(
            f"stale policy revision: expected {expected_revision}, "
            f"current {pre_current_rev}",
            details={"expected_revision": expected_revision,
                     "current_revision": pre_current_rev})
    if source_ledgers:
        cons = consolidate_ledgers(
            ledger, source_ledgers,
            expected_revisions=expected_ledger_revisions, now=now)
        if not cons.get("ok"):
            raise CutoverPaused(
                str((cons.get("pause") or {}).get("message") or
                    "ledger consolidation paused"),
                pause=cons.get("pause") or {}, code="consolidation_paused")
    result: dict[str, Any] = {}
    stale_error: CutoverError | None = None
    with ledger._locked_state(mutate=True) as state:
        routing = _copy_routing_for_write(state)
        current_rev = int(routing.get("policy_revision") or 0)
        if expected_revision != current_rev:
            stale_error = CutoverStaleError(
                f"stale policy revision: expected {expected_revision}, "
                f"current {current_rev}",
                details={"expected_revision": expected_revision,
                         "current_revision": current_rev})
        else:
            old_stage = int(routing.get("stage") or 0)
            n_rules = len(policy.get("rules") or [])
            if explicit_stage is not None:
                if isinstance(explicit_stage, bool) or not isinstance(explicit_stage, int):
                    raise CutoverValidationError(
                        "explicit_stage must be an integer",
                        reasons=["invalid_stage"])
                if explicit_stage < 0 or explicit_stage > n_rules:
                    raise CutoverValidationError(
                        f"explicit_stage must be in 0..{n_rules}",
                        reasons=["invalid_stage"])
                new_stage = explicit_stage
            else:
                # Preserve current stage when it is valid; initial save = 0.
                new_stage = min(old_stage, n_rules) if current_rev > 0 else 0
            new_policy = dict(policy)
            new_policy["revision"] = current_rev + 1
            # Stamp credential readiness at authorization time (fingerprints
            # already bind prices/endpoint/model/versions).
            for ref, entry in list((new_policy.get("destinations") or {}).items()):
                if isinstance(entry, dict):
                    new_policy["destinations"][ref] = {
                        **entry, "credential_ready": True}
            route_ref = _stage_route(new_policy, new_stage)
            route_entry = (new_policy.get("destinations") or {}).get(route_ref) or {}
            if not route_entry:
                raise CutoverValidationError(
                    "stage route has no approved destination fingerprint",
                    reasons=["destination_missing"])
            changed_stage = new_stage != old_stage or current_rev == 0
            routing.update({
                "schema": STATE_SCHEMA,
                "policy": new_policy,
                "policy_revision": current_rev + 1,
                "stage": new_stage,
                "stage_revision": int(routing.get("stage_revision") or 0) + (
                    1 if changed_stage else 0),
                "active_route": route_ref,
                "active_route_fingerprint": str(route_entry.get("fingerprint") or ""),
                "source_revision": int(state.get("revision") or 0) + 1,
                "pending_pause": None,
                "last_edit": {
                    "actor": auth["actor"],
                    "previous_stage": old_stage,
                    "resulting_stage": new_stage,
                    "explicit_stage": explicit_stage is not None,
                    "edited_at": ts,
                    "previously_incurred_spend_preserved": True,
                },
            })
            history = list(routing.get("history") or [])
            history.append({
                "event": "policy_saved", "policy_revision": current_rev + 1,
                "stage": new_stage, "actor": auth["actor"],
                "timestamp": ts, "explicit_stage": explicit_stage is not None,
            })
            del history[:-128]
            routing["history"] = history
            result = {
                "schema": STATUS_SCHEMA,
                "ok": True,
                "policy_revision": current_rev + 1,
                "revision": current_rev + 1,
                "stage": new_stage,
                "stage_revision": routing["stage_revision"],
                "active_route": route_ref,
                "active_route_fingerprint": routing["active_route_fingerprint"],
                "policy": new_policy,
                "authority": auth,
                "inference_calls": 0,
            }
    if stale_error is not None:
        raise stale_error
    return result


def edit_policy(
    ledger: Any,
    cfg: Any,
    policy_doc: Mapping[str, Any],
    *,
    expected_revision: int,
    resulting_stage: int,
    authority: Mapping[str, Any] | None = None,
    owner: bool = False,
    actor: str = "",
    read_only: bool = False,
    delegated: bool = False,
    project_controlled: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Explicit owner stage edit; consequence is returned with the result."""
    if resulting_stage is None:
        raise CutoverValidationError(
            "explicit owner edits must specify the resulting stage",
            reasons=["resulting_stage_required"])
    return save_policy(
        ledger, cfg, policy_doc, expected_revision=expected_revision,
        authority=authority, owner=owner, actor=actor, read_only=read_only,
        delegated=delegated, project_controlled=project_controlled,
        explicit_stage=resulting_stage, now=now)


def disable_policy(
    ledger: Any,
    cfg: Any = None,
    *,
    expected_revision: int,
    authority: Mapping[str, Any] | None = None,
    owner: bool = False,
    actor: str = "",
    read_only: bool = False,
    delegated: bool = False,
    project_controlled: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Owner-only disable preserving history, liability and hard caps."""
    auth = _require_owner(authority=authority, owner=owner, actor=actor,
                          read_only=read_only, delegated=delegated,
                          project_controlled=project_controlled)
    if getattr(ledger, "_read_only", False):
        raise CutoverAuthorizationError("read_only",
                                        "read-only ledger handle cannot disable")
    ts = float(time.time() if now is None else now)
    stale_error: CutoverError | None = None
    result: dict[str, Any] = {}
    with ledger._locked_state(mutate=True) as state:
        routing = _copy_routing_for_write(state)
        current_rev = int(routing.get("policy_revision") or 0)
        if expected_revision != current_rev:
            stale_error = CutoverStaleError(
                f"stale policy revision: expected {expected_revision}, "
                f"current {current_rev}")
        elif not isinstance(routing.get("policy"), dict):
            stale_error = CutoverStaleError("no cutover policy is configured")
        else:
            policy = dict(routing["policy"])
            policy["enabled"] = False
            policy["revision"] = current_rev + 1
            routing["policy"] = policy
            routing["policy_revision"] = current_rev + 1
            routing["stage_revision"] = int(routing.get("stage_revision") or 0) + 1
            routing["source_revision"] = int(state.get("revision") or 0) + 1
            routing["pending_pause"] = None
            # Preserve stage/active_route/history and NEVER touch entries,
            # reservations, max_cost_usd, daily/project caps or liability.
            history = list(routing.get("history") or [])
            history.append({"event": "policy_disabled",
                            "policy_revision": current_rev + 1,
                            "stage": int(routing.get("stage") or 0),
                            "actor": auth["actor"], "timestamp": ts,
                            "history_preserved": True,
                            "liability_preserved": True})
            del history[:-128]
            routing["history"] = history
            result = {
                "schema": STATUS_SCHEMA, "ok": True, "enabled": False,
                "policy_revision": current_rev + 1,
                "stage": int(routing.get("stage") or 0),
                "stage_revision": routing["stage_revision"],
                "history_preserved": True, "liability_preserved": True,
                "hard_caps_preserved": True, "authority": auth,
            }
    if stale_error is not None:
        raise stale_error
    return result


# ---------------------------------------------------------------- counters


def _counters_from_state(
    state: Mapping[str, Any],
    quote: Any | None = None,
    *,
    integrity: str = "ok",
    policy: Mapping[str, Any] | None = None,
    active_stage: int | None = None,
) -> dict[str, Any]:
    """Exact counters from one locked snapshot; never rounded display values."""
    totals = billing.BillingLedger._compute_totals(dict(state))
    entries = [e for e in (state.get("entries") or ())
               if isinstance(e, dict) and str(e.get("status") or "") != "refused"]
    corrupt = integrity == "corrupt"
    poisoned = bool(state.get("poisoned"))
    missing_receipts = int(totals.get("missing_receipts") or 0)
    unknown_micro = int(totals.get("unknown_micro_usd") or 0)
    unknown_tokens = False
    for ent in entries:
        if str(ent.get("status") or "") == "settled":
            if str(ent.get("billing_mode") or billing.BILLING_METERED_API) != billing.BILLING_METERED_API:
                continue
            if ent.get("actual_usd") is None or not ent.get("usage_reported", False):
                unknown_tokens = True
            if ent.get("usage_complete") is False or ent.get("usage_status") in ("partial", "missing"):
                unknown_tokens = True
            if ent.get("token_evidence") in ("unknown", "estimated"):
                unknown_tokens = True
    spend_unknown = bool(corrupt or poisoned or missing_receipts > 0
                         or unknown_micro > 0 or unknown_tokens)
    cum_unknown = bool(corrupt or poisoned or unknown_tokens)
    input_tokens = int(totals.get("prompt_tokens") or 0)
    output_tokens = int(totals.get("completion_tokens") or 0)
    total_tokens = input_tokens + output_tokens
    settled_micro = int(totals.get("metered_api_micro_usd") or 0)
    outstanding_micro = int(totals.get("reserved_micro_usd") or 0)
    next_value = None
    next_evidence = UNKNOWN_EV
    next_reasons: list[str] = []
    if quote is not None:
        next_value = int(getattr(quote, "bound_input_tokens", 0) or 0)
        conf = str(getattr(quote, "count_confidence", "") or "")
        unk = list(getattr(quote, "unknown_components", ()) or ())
        if conf == billing.COUNT_EXACT and not unk:
            next_evidence = EXACT_EV
        elif conf == billing.COUNT_DEFENSIBLE_UPPER_BOUND and not unk:
            next_evidence = BOUND_EV
        else:
            next_evidence = UNKNOWN_EV
            if conf == billing.COUNT_ADVISORY_ESTIMATE:
                next_reasons.append("advisory_only_input")
            if unk:
                next_reasons.extend(str(u) for u in unk)
            if not next_reasons:
                next_reasons.append("unproven_input_bound")
        if next_value is None or next_value < 0:
            next_value = None
            next_evidence = UNKNOWN_EV
            next_reasons.append("invalid_assembled_input")
    else:
        next_reasons.append("no_assembled_request")
    if corrupt:
        next_reasons.append("corrupt_ledger")
    if poisoned:
        next_reasons.append("ledger_poisoned")
    prospective_micro = None
    if quote is not None:
        ub = getattr(quote, "defensible_upper_bound_usd", None)
        if ub is None:
            ub = getattr(quote, "upper_bound_usd", None)
        if ub is not None:
            try:
                prospective_micro = billing.usd_to_micro(ub, rounding="ceil")
            except Exception:
                prospective_micro = None
        # Preventive evaluation reprices the ACTIVE stage's route and later
        # selectable destinations, never already-passed stages.  During
        # monotonic rebuild the caller passes the newly selected stage.
        if isinstance(policy, Mapping) and prospective_micro is not None:
            if active_stage is None:
                routing = _routing_state(state)
                active_stage = int(routing.get("stage") or 0)
            active_stage = int(active_stage or 0)
            n_rules = len(policy.get("rules") or [])
            eligible_routes: list[str] = []
            for st in range(max(0, active_stage), n_rules + 1):
                try:
                    ref = _stage_route(policy, st)
                except Exception:
                    continue
                if ref and ref not in eligible_routes:
                    eligible_routes.append(ref)
            if not eligible_routes:
                ref = str(policy.get("initial_route") or "")
                if ref:
                    eligible_routes.append(ref)
            inp = int(getattr(quote, "bound_input_tokens", 0) or 0)
            outp = int(getattr(quote, "max_output_tokens", 0) or 0)
            if outp <= 0:
                outp = int(getattr(quote, "bound_output_tokens", 0) or 0)
            for route_ref in eligible_routes:
                entry = (policy.get("destinations") or {}).get(route_ref)
                if not isinstance(entry, Mapping):
                    continue
                prices = entry.get("prices") or {}
                pin = prices.get("input_per_mtok")
                pout = prices.get("output_per_mtok")
                if pin is None or pout is None:
                    continue
                try:
                    from decimal import Decimal
                    usd = (Decimal(inp) * Decimal(str(pin)) +
                           Decimal(outp) * Decimal(str(pout))) / Decimal(1_000_000)
                    cand = billing.usd_to_micro(usd, rounding="ceil")
                    if cand is not None and cand > prospective_micro:
                        prospective_micro = int(cand)
                except Exception:
                    continue
    return {
        "next_input_tokens": {
            "value": next_value, "unit": "tokens",
            "evidence": next_evidence,
            "blocking_reasons": list(dict.fromkeys(next_reasons)),
        },
        "cumulative_input_tokens": {
            "value": input_tokens, "unit": "tokens",
            "evidence": UNKNOWN_EV if cum_unknown else EXACT_EV,
            "blocking_reasons": (
                ["corrupt_ledger"] if corrupt else []) + (
                ["ledger_poisoned"] if poisoned else []) + (
                ["unknown_token_evidence"] if unknown_tokens else []),
        },
        "cumulative_output_tokens": {
            "value": output_tokens, "unit": "tokens",
            "evidence": UNKNOWN_EV if cum_unknown else EXACT_EV,
            "blocking_reasons": (
                ["corrupt_ledger"] if corrupt else []) + (
                ["ledger_poisoned"] if poisoned else []) + (
                ["unknown_token_evidence"] if unknown_tokens else []),
        },
        "cumulative_total_tokens": {
            "value": total_tokens, "unit": "tokens",
            "evidence": UNKNOWN_EV if cum_unknown else EXACT_EV,
            "blocking_reasons": (
                ["corrupt_ledger"] if corrupt else []) + (
                ["ledger_poisoned"] if poisoned else []) + (
                ["unknown_token_evidence"] if unknown_tokens else []),
        },
        "settled_micro_usd": {
            "value": settled_micro, "unit": "micro_usd",
            "evidence": UNKNOWN_EV if spend_unknown else EXACT_EV,
            "blocking_reasons": (
                ["corrupt_ledger"] if corrupt else []) + (
                ["ledger_poisoned"] if poisoned else []) + (
                ["missing_receipts"] if missing_receipts > 0 else []) + (
                ["unknown_exposure"] if unknown_micro > 0 else []) + (
                ["unknown_token_evidence"] if unknown_tokens else []),
        },
        "outstanding_max_micro_usd": {
            "value": outstanding_micro, "unit": "micro_usd",
            "evidence": UNKNOWN_EV if (corrupt or poisoned or unknown_micro > 0) else EXACT_EV,
            "blocking_reasons": (
                ["corrupt_ledger"] if corrupt else []) + (
                ["ledger_poisoned"] if poisoned else []) + (
                ["unknown_exposure"] if unknown_micro > 0 else []),
        },
        "unknown_exposure_micro_usd": {
            "value": unknown_micro, "unit": "micro_usd",
            "evidence": UNKNOWN_EV if unknown_micro > 0 or corrupt or poisoned else EXACT_EV,
            "blocking_reasons": (
                ["corrupt_ledger"] if corrupt else []) + (
                ["ledger_poisoned"] if poisoned else []),
        },
        "prospective_max_micro_usd": {
            "value": prospective_micro, "unit": "micro_usd",
            "evidence": EXACT_EV if prospective_micro is not None else UNKNOWN_EV,
            "blocking_reasons": ([] if prospective_micro is not None
                                 else ["unbounded_prospective_cost"]),
        },
    }


def _metric_value(counters: Mapping[str, Any], rule: Mapping[str, Any],
                  *, preventive_base: int) -> tuple[int | None, str, list[str]]:
    metric = str(rule.get("metric") or "")
    if metric == SPEND_METRIC:
        if str(rule.get("mode") or "settled") == "preventive":
            settled = counters["settled_micro_usd"]
            out = counters["outstanding_max_micro_usd"]
            pros = counters["prospective_max_micro_usd"]
            unknown = counters["unknown_exposure_micro_usd"]
            reasons: list[str] = []
            for c in (settled, out, pros, unknown):
                if c["evidence"] == UNKNOWN_EV:
                    reasons.extend(c["blocking_reasons"])
            if reasons:
                return None, UNKNOWN_EV, list(dict.fromkeys(reasons))
            val = int(settled["value"] or 0) + int(out["value"] or 0) + int(pros["value"] or 0)
            return val, EXACT_EV, []
        c = counters["settled_micro_usd"]
        return c["value"], c["evidence"], list(c["blocking_reasons"])
    key = metric
    c = counters.get(key)
    if not c:
        return None, UNKNOWN_EV, ["unknown_metric"]
    return c["value"], c["evidence"], list(c["blocking_reasons"])


def _compare(value: int, operator: str, threshold: int) -> bool:
    if operator == "gte":
        return value >= threshold
    if operator == "gt":
        return value > threshold
    if operator == "lte":
        return value <= threshold
    if operator == "lt":
        return value < threshold
    return False


def _evaluate_decision(
    state: Mapping[str, Any],
    policy: Mapping[str, Any],
    routing: Mapping[str, Any],
    quote: Any,
    *,
    payload_digest_value: str = "",
    now: float | None = None,
    integrity: str = "ok",
) -> dict[str, Any]:
    stage = int(routing.get("stage") or 0)
    rules = list(policy.get("rules") or [])
    active_stage = stage
    counters = _counters_from_state(state, quote, integrity=integrity,
                                    policy=policy, active_stage=active_stage)
    satisfied: list[tuple[int, Mapping[str, Any], int, str]] = []
    satisfied_stages: set[int] = set()
    blocking: list[str] = []
    # Evaluate ALL later rules from the same snapshot, advancing monotonically
    # and repricing the selected destination before evaluating later rules.
    for idx in range(len(rules)):
        stage_for_rule = idx + 1
        if stage_for_rule <= active_stage:
            continue
        rule = rules[idx]
        val, ev, reasons = _metric_value(
            counters, rule, preventive_base=int(counters["settled_micro_usd"]["value"] or 0))
        if ev == UNKNOWN_EV:
            blocking.extend(reasons or ["unknown_metric_input"])
            continue
        if val is not None and _compare(int(val), str(rule["operator"]),
                                        int(rule["threshold"])):
            satisfied.append((stage_for_rule, rule, int(val), ev))
            satisfied_stages.add(stage_for_rule)
            active_stage = stage_for_rule
            counters = _counters_from_state(
                state, quote, integrity=integrity, policy=policy,
                active_stage=active_stage)
    if blocking:
        pause = {
            "reason_code": blocking[0],
            "blocking_reasons": list(dict.fromkeys(blocking)),
            "resumable": True,
            "required_capacity": None,
            "message": ("routing paused: unknown, advisory-only or unbounded "
                        "input/exposure cannot be evaluated safely"),
            "counters": counters,
            "stage": stage,
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage_revision": int(routing.get("stage_revision") or 0),
        }
        return {
            "status": "paused", "pause": pause, "counters": counters,
            "stage": stage, "selected_stage": stage,
            "selected_route": _stage_route(policy, stage),
            "decision": {
                "schema": DECISION_SCHEMA,
                "reason_code": "paused_" + str(pause["reason_code"]),
                "blocking_reasons": pause["blocking_reasons"],
                "policy_revision": int(routing.get("policy_revision") or 0),
                "stage": stage,
                "stage_revision": int(routing.get("stage_revision") or 0),
                "source_revision": int(state.get("revision") or 0),
                "payload_digest": payload_digest_value,
                "timestamp": float(time.time() if now is None else now),
            },
        }
    if satisfied:
        # Later satisfied rules take precedence; direct jump to highest stage.
        selected_stage, winner, value, evidence = max(
            satisfied, key=lambda item: item[0])
        skipped = [i + 1 for i in range(stage, selected_stage - 1)
                   if (i + 1) not in satisfied_stages]
        trigger = {
            "rule_id": winner["id"], "metric": winner["metric"],
            "operator": winner["operator"],
            "threshold": winner["threshold"],
            "mode": winner.get("mode"),
            "value": value, "evidence": evidence,
        }
        reason_code = "rule_satisfied"
    else:
        selected_stage = stage
        winner = None
        skipped = []
        trigger = None
        reason_code = "no_rule_satisfied" if stage > 0 or rules else "no_rules"
    selected_route = _stage_route(policy, selected_stage)
    source_route = _stage_route(policy, stage)
    return {
        "status": "ready",
        "pause": None,
        "counters": counters,
        "stage": stage,
        "selected_stage": selected_stage,
        "selected_route": selected_route,
        "source_route": source_route,
        "skipped_stages": skipped,
        "trigger": trigger,
        "decision": {
            "schema": DECISION_SCHEMA,
            "reason_code": reason_code,
            "trigger": trigger,
            "source_route": source_route,
            "destination_route": selected_route,
            "skipped_stages": skipped,
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage": selected_stage,
            "previous_stage": stage,
            "stage_revision": int(routing.get("stage_revision") or 0),
            "source_revision": int(state.get("revision") or 0),
            "payload_digest": payload_digest_value,
            "timestamp": float(time.time() if now is None else now),
        },
    }


def _payload_capabilities(
    payload: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Extract tool/vision capability facts from a rendered payload."""
    if not isinstance(payload, Mapping):
        return None
    has_tools = bool(payload.get("tools"))
    msgs = payload.get("messages")
    has_image = isinstance(msgs, list) and any(
        isinstance(m, Mapping) and isinstance(m.get("content"), list)
        and any(isinstance(p, Mapping)
                and str(p.get("type") or "").lower() in
                ("image_url", "image", "input_image", "document")
                for p in m.get("content") or [])
        for m in msgs)
    return {"checked": True, "has_tools": bool(has_tools),
            "has_vision": bool(has_image)}


def _quote_capabilities(quote: Any) -> dict[str, Any] | None:
    """Infer tool/vision presence from an already-issued quote as fallback."""
    if quote is None or not hasattr(quote, "tool_tokens"):
        return None
    try:
        has_tools = int(getattr(quote, "tool_tokens", 0) or 0) > 0
        has_vision = int(getattr(quote, "image_tokens", 0) or 0) > 0
    except Exception:
        return None
    return {"checked": True, "has_tools": has_tools,
            "has_vision": has_vision}


def _capacity_pause(
    cfg: Any,
    policy: Mapping[str, Any],
    route_ref: str,
    quote: Any,
    max_tokens: int,
    payload: Mapping[str, Any] | None,
    *,
    counters: Mapping[str, Any] | None = None,
    has_tools: bool | None = None,
    has_vision: bool | None = None,
) -> dict[str, Any] | None:
    """Check destination context/capability; pause instead of truncating."""
    route, profile = resolve_route_ref(cfg, route_ref)
    reasons: list[str] = []
    required = None
    window = 0
    if route is not None:
        window = _profile_context_tokens(cfg, profile, route)
        if window > 0:
            input_bound = int(getattr(quote, "bound_input_tokens", 0) or 0)
            out_bound = int(getattr(quote, "max_output_tokens", max_tokens) or 0)
            required = input_bound + out_bound
            if required > window:
                reasons.append("context_exceeds_destination")
                required = required
    # Incompatible tool/vision capabilities (explicit profile facts only;
    # unknown capabilities are not fabricated).
    body = _profile_body(cfg, profile)
    if has_tools is None or has_vision is None:
        facts = _payload_capabilities(payload)
        if facts is not None:
            if has_tools is None:
                has_tools = bool(facts.get("has_tools"))
            if has_vision is None:
                has_vision = bool(facts.get("has_vision"))
    if has_tools:
        for key in ("supports_tools", "tool_calling", "native_tools"):
            if key in body and body.get(key) is False:
                reasons.append("incompatible_tools")
                break
    if has_vision:
        for key in ("supports_vision", "vision"):
            if key in body and body.get(key) is False:
                reasons.append("incompatible_vision")
                break
    if not reasons:
        return None
    return {
        "reason_code": reasons[0],
        "blocking_reasons": list(dict.fromkeys(reasons)),
        "resumable": True,
        "required_capacity": required,
        "destination_window": window or None,
        "destination": route_ref,
        "message": ("destination cannot accept the complete request; compact "
                    "with approved compaction or resume on a capable approved "
                    "route (requirements are never silently truncated)"),
        "counters": dict(counters or {}),
    }


def _resolve_live_route(
    cfg: Any,
    policy: Mapping[str, Any],
    route_ref: str,
) -> tuple[dict[str, Any] | None, Any | None, str, list[str], bool]:
    """Validate a saved route against live cfg/config/pricing/credentials."""
    reasons: list[str] = []
    entry, route, profile = _route_entry(cfg, route_ref, require_ready=False)
    saved = (policy.get("destinations") or {}).get(route_ref)
    if not isinstance(saved, Mapping):
        # try canonical profile match
        for ref, cand in (policy.get("destinations") or {}).items():
            if isinstance(cand, Mapping) and str(cand.get("profile") or "") == route_ref:
                saved = cand
                break
    if not isinstance(saved, Mapping):
        reasons.append("destination_not_approved")
    elif str(saved.get("fingerprint") or "") != str(entry.get("fingerprint") or ""):
        reasons.append("route_changed")
    if not bool(getattr(route, "available", True)):
        reasons.append("route_unavailable")
    if not entry.get("credential_ready"):
        reasons.append("credential_unavailable")
    mode = str(getattr(cfg, "model_policy_mode", "") or "").strip().lower()
    if bool(getattr(cfg, "local_only", False)
            or getattr(cfg, "offline", False)
            or mode == "local_only") and not getattr(route, "local", False):
        reasons.append("local_only_boundary")
    return entry, route, profile, list(dict.fromkeys(reasons)), not reasons


def prepare_attempt(
    ledger: Any,
    cfg: Any,
    quote: Any,
    *,
    payload_digest_value: str = "",
    payload: Mapping[str, Any] | None = None,
    max_tokens: int = 0,
    now: float | None = None,
) -> dict[str, Any]:
    """Evaluate rules against the CURRENT assembled quote (never last quote).

    Runs on one read-only locked snapshot outside the final reservation lock.
    ``commit_attempt`` revalidates everything under the write lock.
    """
    with ledger._locked_state(mutate=False) as state:
        snap = dict(state)
        integrity = str(getattr(ledger, "state_integrity", "ok"))
    routing = _routing_state(snap)
    policy = routing.get("policy")
    if not isinstance(policy, dict):
        return {
            "schema": PREPARE_SCHEMA, "status": "disabled",
            "policy_revision": 0, "stage": 0, "stage_revision": 0,
            "source_revision": int(snap.get("revision") or 0),
            "selected_route": "", "selected_route_fingerprint": "",
            "route_changed": False, "decision": None, "counters": {},
        }
    if not policy.get("enabled", False):
        return {
            "schema": PREPARE_SCHEMA, "status": "disabled",
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage": int(routing.get("stage") or 0),
            "stage_revision": int(routing.get("stage_revision") or 0),
            "source_revision": int(snap.get("revision") or 0),
            "selected_route": str(routing.get("active_route") or ""),
            "selected_route_fingerprint": str(
                routing.get("active_route_fingerprint") or ""),
            "route_changed": False, "decision": None,
            "counters": _counters_from_state(snap, quote, integrity=integrity),
        }
    ev = _evaluate_decision(
        snap, policy, routing, quote,
        payload_digest_value=payload_digest_value, now=now, integrity=integrity)
    selected_ref = str(ev["selected_route"])
    if ev["status"] != "ready":
        return {
            "schema": PREPARE_SCHEMA, "status": "paused",
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage": int(routing.get("stage") or 0),
            "stage_revision": int(routing.get("stage_revision") or 0),
            "source_revision": int(snap.get("revision") or 0),
            "selected_route": selected_ref,
            "selected_route_fingerprint": "",
            "route_changed": False,
            "pause": ev["pause"], "decision": ev["decision"],
            "counters": ev["counters"],
        }
    try:
        entry, _route, profile, reasons, ok = _resolve_live_route(
            cfg, policy, selected_ref)
    except CutoverError as exc:
        entry, _route, profile, reasons, ok = None, None, "", list(exc.reasons) or [exc.code], False
    if not ok:
        pause = {
            "reason_code": reasons[0] if reasons else "route_invalid",
            "blocking_reasons": reasons,
            "resumable": True,
            "required_capacity": None,
            "message": "approved destination changed, unavailable or unauthorized; owner edit/resume required",
            "counters": ev["counters"],
        }
        return {
            "schema": PREPARE_SCHEMA, "status": "paused",
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage": int(routing.get("stage") or 0),
            "stage_revision": int(routing.get("stage_revision") or 0),
            "source_revision": int(snap.get("revision") or 0),
            "selected_route": selected_ref,
            "selected_route_fingerprint": "",
            "route_changed": False, "pause": pause,
            "decision": {**ev["decision"], "reason_code": "paused_" + pause["reason_code"]},
            "counters": ev["counters"],
        }
    cap_pause = _capacity_pause(
        cfg, policy, selected_ref, quote, max_tokens, payload,
        counters=ev["counters"])
    if cap_pause is not None:
        return {
            "schema": PREPARE_SCHEMA, "status": "paused",
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage": int(routing.get("stage") or 0),
            "stage_revision": int(routing.get("stage_revision") or 0),
            "source_revision": int(snap.get("revision") or 0),
            "selected_route": selected_ref,
            "selected_route_fingerprint": str(entry.get("fingerprint") or ""),
            "route_changed": False, "pause": cap_pause,
            "decision": {**ev["decision"], "reason_code": "paused_" + cap_pause["reason_code"]},
            "counters": ev["counters"],
        }
    route_endpoint = str(entry.get("endpoint") or "").rstrip("/")
    route_model = str(entry.get("model") or "")
    quote_model = str(getattr(quote, "model", "") or "")
    # Route change detection compares against the currently rendered quote.
    route_changed = bool(quote_model != route_model)
    return {
        "schema": PREPARE_SCHEMA,
        "status": "ready",
        "policy_revision": int(routing.get("policy_revision") or 0),
        "stage": int(routing.get("stage") or 0),
        "stage_revision": int(routing.get("stage_revision") or 0),
        "source_revision": int(snap.get("revision") or 0),
        "selected_stage": int(ev["selected_stage"]),
        "selected_route": selected_ref,
        "selected_route_fingerprint": str(entry.get("fingerprint") or ""),
        "selected_route_detail": {
            **dict(entry),
            "profile": profile or selected_ref,
            "endpoint": route_endpoint,
            "model": route_model,
        },
        "route_changed": route_changed,
        "quote_model": quote_model,
        "payload_capabilities": (
            _payload_capabilities(payload)
            or _quote_capabilities(quote)
            or {"checked": False, "has_tools": False, "has_vision": False}),
        "decision": dict(ev["decision"]),
        "counters": ev["counters"],
        "permit": {
            "schema": PERMIT_SCHEMA,
            "permit_id": f"pmt_{uuid.uuid4().hex[:16]}",
            "payload_digest": payload_digest_value,
            "route_ref": selected_ref,
            "route_fingerprint": str(entry.get("fingerprint") or ""),
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage": int(ev["selected_stage"]),
            "stage_revision": int(routing.get("stage_revision") or 0),
        },
    }


def record_pause(
    ledger: Any,
    pause: Mapping[str, Any],
    *,
    expected_policy_revision: int,
    payload_digest_value: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Persist a visible, resumable pause separately from stage advancement."""
    ts = float(time.time() if now is None else now)
    out: dict[str, Any] = {}
    with ledger._locked_state(mutate=True) as state:
        routing = _copy_routing_for_write(state)
        policy = routing.get("policy")
        if not isinstance(policy, dict) or not policy.get("enabled", False):
            out = {"ok": False, "reason": "policy_disabled"}
        elif int(routing.get("policy_revision") or 0) != int(expected_policy_revision):
            out = {"ok": False, "reason": "stale_policy_revision"}
        else:
            pause_rec = {
                **dict(pause),
                "schema": "wp9621.pause.v1",
                "stage": int(routing.get("stage") or 0),
                "policy_revision": int(routing.get("policy_revision") or 0),
                "stage_revision": int(routing.get("stage_revision") or 0),
                "payload_digest": payload_digest_value,
                "recorded_at": ts,
            }
            routing["pending_pause"] = pause_rec
            routing["source_revision"] = int(state.get("revision") or 0) + 1
            routing["last_decision"] = {
                "schema": DECISION_SCHEMA,
                "reason_code": "paused_" + str(pause.get("reason_code") or "unknown"),
                "blocking_reasons": list(pause.get("blocking_reasons") or []),
                "policy_revision": int(routing.get("policy_revision") or 0),
                "stage": int(routing.get("stage") or 0),
                "source_revision": int(state.get("revision") or 0) + 1,
                "payload_digest": payload_digest_value,
                "timestamp": ts,
            }
            history = list(routing.get("history") or [])
            history.append({"event": "paused",
                            "reason_code": pause.get("reason_code"),
                            "policy_revision": routing["policy_revision"],
                            "stage": routing["stage"], "timestamp": ts})
            del history[:-128]
            routing["history"] = history
            out = {"ok": True, "pending_pause": pause_rec,
                   "stage": routing["stage"],
                   "policy_revision": routing["policy_revision"]}
    return out


def commit_attempt(
    ledger: Any,
    cfg: Any,
    quote: Any,
    prepared: Mapping[str, Any],
    *,
    payload_digest_value: str,
    payload: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Atomically revalidate the prepared decision and commit stage+reservation.

    The routing stage/policy state and the billing reservation are written in
    the SAME ``_locked_state(mutate=True)`` transaction.  A stale draft is
    rejected with no state mutation or egress.
    """
    if not isinstance(prepared, Mapping) or prepared.get("schema") != PREPARE_SCHEMA:
        raise CutoverValidationError("invalid prepared decision",
                                     reasons=["invalid_prepare"])
    if prepared.get("status") != "ready":
        raise CutoverPaused(
            "stale or paused prepared decision cannot be committed",
            pause=prepared.get("pause") or {},
            reasons=["prepare_not_ready"])
    ts = float(time.time() if now is None else now)
    result: dict[str, Any] = {}
    rejection: CutoverError | None = None
    hook_updates: dict[str, Any] = {}

    def _check(state: dict[str, Any]) -> dict[str, Any]:
        nonlocal rejection
        routing = state.get("routing")
        if not isinstance(routing, dict):
            rejection = CutoverStaleError("cutover policy no longer exists")
            return {"allowed": False}
        policy = routing.get("policy")
        if not isinstance(policy, dict) or not policy.get("enabled", False):
            rejection = CutoverStaleError("cutover policy disabled/revoked",
                                          reasons=["policy_revoked"])
            return {"allowed": False}
        if int(routing.get("policy_revision") or 0) != int(prepared.get("policy_revision") or 0):
            rejection = CutoverStaleError(
                "policy revision changed after prepare",
                reasons=["stale_policy_revision"])
            return {"allowed": False}
        if (int(routing.get("stage") or 0) != int(prepared.get("stage") or 0)
                or int(routing.get("stage_revision") or 0) != int(prepared.get("stage_revision") or 0)):
            rejection = CutoverStaleError(
                "stage changed after prepare",
                reasons=["stale_stage_revision"])
            return {"allowed": False}
        if int(prepared.get("source_revision") or 0) != int(state.get("revision") or 0):
            rejection = CutoverStaleError(
                "ledger snapshot changed after prepare",
                reasons=["stale_source_revision"])
            return {"allowed": False}
        integrity = str(getattr(ledger, "state_integrity", "ok"))
        ev = _evaluate_decision(
            state, policy, routing, quote,
            payload_digest_value=payload_digest_value, now=ts,
            integrity=integrity)
        if ev["status"] == "paused":
            # Persist the pause state later via normal return (allowed False)
            # but distinguish from stale: record pause evidence in state.
            pause_rec = {
                **dict(ev["pause"]),
                "schema": "wp9621.pause.v1",
                "stage": int(routing.get("stage") or 0),
                "policy_revision": int(routing.get("policy_revision") or 0),
                "stage_revision": int(routing.get("stage_revision") or 0),
                "payload_digest": payload_digest_value,
                "recorded_at": ts,
            }
            routing["pending_pause"] = pause_rec
            routing["last_decision"] = {
                **dict(ev["decision"]), "stage": int(routing.get("stage") or 0),
            }
            routing["source_revision"] = int(state.get("revision") or 0) + 1
            rejection = CutoverPaused(
                str(ev["pause"].get("message") or "cutover paused"),
                pause=pause_rec,
                reasons=ev["pause"].get("blocking_reasons") or [])
            return {"allowed": False, "reason_code": str(ev["pause"].get("reason_code") or "cutover_paused"),
                    "message": str(ev["pause"].get("message") or "")}
        if (str(ev["selected_route"]) != str(prepared.get("selected_route") or "")
                or int(ev["selected_stage"]) != int(prepared.get("selected_stage", prepared.get("stage", 0)) or 0)):
            rejection = CutoverStaleError(
                "routing decision changed after prepare; rebuild required",
                reasons=["stale_decision"])
            return {"allowed": False}
        selected_ref = str(ev["selected_route"])
        try:
            entry, _route, _profile, reasons, ok = _resolve_live_route(
                cfg, policy, selected_ref)
        except CutoverError as exc:
            entry, _route, _profile, reasons, ok = None, None, "", list(exc.reasons) or [exc.code], False
        if not ok:
            pause_rec = {
                "reason_code": (reasons or ["route_invalid"])[0],
                "blocking_reasons": reasons,
                "resumable": True,
                "required_capacity": None,
                "message": "approved destination changed/unavailable/revoked; zero egress",
                "counters": ev["counters"],
                "schema": "wp9621.pause.v1",
                "stage": int(routing.get("stage") or 0),
                "policy_revision": int(routing.get("policy_revision") or 0),
                "stage_revision": int(routing.get("stage_revision") or 0),
                "payload_digest": payload_digest_value,
                "recorded_at": ts,
            }
            routing["pending_pause"] = pause_rec
            routing["source_revision"] = int(state.get("revision") or 0) + 1
            rejection = CutoverPaused(
                "approved destination changed/unavailable/revoked",
                pause=pause_rec, reasons=reasons, code="destination_invalid")
            return {"allowed": False, "reason_code": pause_rec["reason_code"],
                    "message": pause_rec["message"]}
        # Rebuild/reprice identity: quote must match selected route.
        if (str(getattr(quote, "model", "") or "") != str(entry.get("model") or "")):
            rejection = CutoverStaleError(
                "rendered payload route does not match selected destination",
                reasons=["route_rebuild_required"])
            return {"allowed": False}
        quote_endpoint = str(getattr(quote, "endpoint", "") or "")
        route_endpoint = str(entry.get("endpoint") or "").rstrip("/")
        if route_endpoint and not (
                quote_endpoint.rstrip("/") == route_endpoint
                or quote_endpoint.startswith(route_endpoint + "/")
                or quote_endpoint.startswith(route_endpoint + ":")):
            rejection = CutoverStaleError(
                "rendered payload endpoint does not match selected destination",
                reasons=["route_rebuild_required"])
            return {"allowed": False}
        cap_facts = _payload_capabilities(payload)
        if cap_facts is None:
            stored_cap = prepared.get("payload_capabilities")
            if isinstance(stored_cap, Mapping) and stored_cap.get("checked"):
                cap_facts = stored_cap
        if cap_facts is None:
            cap_facts = _quote_capabilities(quote)
        cap_pause = _capacity_pause(
            cfg, policy, selected_ref, quote,
            int(getattr(quote, "max_output_tokens", 0) or 0),
            payload if isinstance(payload, Mapping) else None,
            counters=ev["counters"],
            has_tools=(None if cap_facts is None
                       else bool(cap_facts.get("has_tools"))),
            has_vision=(None if cap_facts is None
                        else bool(cap_facts.get("has_vision"))))
        if cap_pause is not None:
            cap_pause = {**cap_pause, "schema": "wp9621.pause.v1",
                         "stage": int(routing.get("stage") or 0),
                         "policy_revision": int(routing.get("policy_revision") or 0),
                         "stage_revision": int(routing.get("stage_revision") or 0),
                         "payload_digest": payload_digest_value,
                         "recorded_at": ts}
            routing["pending_pause"] = cap_pause
            routing["source_revision"] = int(state.get("revision") or 0) + 1
            rejection = CutoverPaused(
                str(cap_pause.get("message") or "destination capacity refused"),
                pause=cap_pause, reasons=cap_pause.get("blocking_reasons") or [])
            return {"allowed": False, "reason_code": cap_pause["reason_code"],
                    "message": cap_pause["message"]}
        # Recheck credential/route entry fingerprint matches prepared.
        if str(entry.get("fingerprint") or "") != str(prepared.get("selected_route_fingerprint") or ""):
            rejection = CutoverStaleError("route fingerprint changed during prepare",
                                          reasons=["stale_route_fingerprint"])
            return {"allowed": False}
        hook_updates["ev"] = ev
        hook_updates["entry"] = entry
        hook_updates["selected_ref"] = selected_ref
        return {"allowed": True}

    def _update(state: dict[str, Any], res_id: str, q: Any, _decision: Any) -> None:
        routing = _copy_routing_for_write(state)
        ev = hook_updates["ev"]
        entry = hook_updates["entry"]
        selected_ref = hook_updates["selected_ref"]
        old_stage = int(routing.get("stage") or 0)
        new_stage = int(ev["selected_stage"])
        if new_stage < old_stage:
            # Monotonic: never downgrade.
            new_stage = old_stage
        stage_advanced = new_stage != old_stage
        if stage_advanced:
            routing["stage_revision"] = int(routing.get("stage_revision") or 0) + 1
        routing["stage"] = new_stage
        routing["active_route"] = selected_ref
        routing["active_route_fingerprint"] = str(entry.get("fingerprint") or "")
        routing["pending_pause"] = None
        new_revision = int(state.get("revision") or 0) + 1
        routing["source_revision"] = new_revision
        routing["ledger_revision"] = new_revision
        permit = dict(prepared.get("permit") or {})
        permit_id = str(permit.get("permit_id") or f"pmt_{uuid.uuid4().hex[:16]}")
        permit.update({
            "schema": PERMIT_SCHEMA,
            "permit_id": permit_id,
            "reservation_id": res_id,
            "attempt_id": str(getattr(q, "attempt_id", "") or ""),
            "payload_digest": payload_digest_value,
            "route_ref": selected_ref,
            "route_fingerprint": str(entry.get("fingerprint") or ""),
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage": new_stage,
            "stage_revision": int(routing.get("stage_revision") or 0),
            "state": "issued",
            "issued_at": ts,
        })
        permits = routing.setdefault("permits", {})
        if not isinstance(permits, dict):
            permits = {}
            routing["permits"] = permits
        permits[permit_id] = permit
        if len(permits) > 128:
            for old_key in sorted(permits)[:len(permits) - 128]:
                permits.pop(old_key, None)
        decision = dict(ev["decision"])
        decision.update({
            "schema": DECISION_SCHEMA,
            "stage": new_stage,
            "previous_stage": old_stage,
            "stage_revision": int(routing.get("stage_revision") or 0),
            "source_revision": new_revision,
            "payload_digest": payload_digest_value,
            "maximum_liability_micro_usd": (
                billing.usd_to_micro(getattr(q, "upper_bound_usd", None), rounding="ceil")
                if getattr(q, "upper_bound_usd", None) is not None else None),
            "reservation_id": res_id,
            "permit_id": permit_id,
            "timestamp": ts,
        })
        routing["last_decision"] = decision
        history = list(routing.get("history") or [])
        history.append({
            "event": "decision", "reason_code": decision.get("reason_code"),
            "stage": new_stage, "policy_revision": routing.get("policy_revision"),
            "trigger": decision.get("trigger"),
            "destination_route": selected_ref,
            "source_revision": new_revision,
            "reservation_id": res_id, "permit_id": permit_id,
            "timestamp": ts,
        })
        del history[:-128]
        routing["history"] = history
        res = state.get("active_reservations", {}).get(res_id)
        if isinstance(res, dict):
            res["cutover"] = {
                "permit_id": permit_id,
                "route_ref": selected_ref,
                "route_fingerprint": str(entry.get("fingerprint") or ""),
                "policy_revision": int(routing.get("policy_revision") or 0),
                "stage": new_stage,
                "payload_digest": payload_digest_value,
            }
        result.update({
            "schema": DECISION_SCHEMA,
            "reservation_id": res_id,
            "permit_id": permit_id,
            "permit": permit,
            "decision": decision,
            "selected_route": selected_ref,
            "selected_route_fingerprint": str(entry.get("fingerprint") or ""),
            "selected_route_detail": dict(prepared.get("selected_route_detail") or entry),
            "stage": new_stage,
            "stage_advanced": stage_advanced,
            "skipped_stages": list(ev.get("skipped_stages") or []),
            "policy_revision": int(routing.get("policy_revision") or 0),
            "stage_revision": int(routing.get("stage_revision") or 0),
            "ledger_revision": new_revision,
        })

    def _hook(state: dict[str, Any]) -> dict[str, Any]:
        nonlocal rejection
        try:
            out = _check(state)
        except CutoverError as exc:
            rejection = exc
            return {"allowed": False, "exception": exc,
                    "reason_code": exc.code, "message": exc.message}
        if isinstance(rejection, CutoverStaleError):
            # Stale drafts mutate nothing (no refusal entry, no revision bump).
            raise rejection
        if isinstance(out, dict) and not out.get("allowed", True) and rejection is not None:
            out = dict(out)
            out["exception"] = rejection
        return out

    try:
        ledger.reserve(
            quote, now=now, routing_check=_hook, routing_update=_update)
    except CutoverError:
        raise
    except billing.StrictBudgetRefusal as exc:
        raise CutoverRefused(
            "hard_cap_refused", str(exc),
            reasons=[getattr(exc, "reason_code", "strict_budget")],
            details={"cause_reason": getattr(exc, "reason_code", "")}) from exc
    if rejection is not None:
        raise rejection
    if not result:
        raise CutoverError("reservation_failed",
                           "cutover reservation did not commit")
    return result


def _resolve_live_route_from_cfg(
    cfg: Any,
    policy: Mapping[str, Any],
    route_ref: str,
) -> tuple[dict[str, Any] | None, Any | None, str, list[str], bool]:
    return _resolve_live_route(cfg, policy, route_ref)


def validate_dispatch(
    ledger: Any,
    cfg: Any,
    permit: Mapping[str, Any] | str,
    *,
    url: str = "",
    payload_digest_value: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Single-use final-wire authorization: consume permit or deny zero egress.

    Revalidates policy revocation/revision, stage/route fingerprint, changed
    endpoint/pricing/credential/local-only/consent and payload digest under
    the ledger write lock.  The lock is released BEFORE any network streaming.
    """
    ts = float(time.time() if now is None else now)
    permit_obj = dict(permit) if isinstance(permit, Mapping) else {}
    permit_id = str(permit_obj.get("permit_id") or ("" if isinstance(permit, Mapping) else permit))
    error: CutoverError | None = None
    out: dict[str, Any] = {}
    with ledger._locked_state(mutate=True) as state:
        routing = _copy_routing_for_write(state)
        policy = routing.get("policy")
        permits = routing.get("permits") or {}
        stored = permits.get(permit_id) if isinstance(permits, dict) else None
        reasons: list[str] = []
        if not isinstance(stored, dict):
            reasons.append("unknown_permit")
        else:
            if stored.get("state") != "issued":
                reasons.append("permit_already_used")
            if not isinstance(policy, dict) or not policy.get("enabled", False):
                reasons.append("policy_revoked")
            elif int(routing.get("policy_revision") or 0) != int(stored.get("policy_revision") or 0):
                reasons.append("policy_changed")
            if payload_digest_value and str(stored.get("payload_digest") or "") != str(payload_digest_value):
                reasons.append("payload_changed")
            if not payload_digest_value:
                reasons.append("payload_digest_missing")
            res_id = str(stored.get("reservation_id") or "")
            res = (state.get("active_reservations") or {}).get(res_id)
            if not isinstance(res, dict):
                reasons.append("reservation_missing")
            elif str(res.get("state") or "reserved") not in ("reserved",):
                # mark_dispatched hasn't happened yet; reserved is expected.
                if str(res.get("state") or "") == "dispatched":
                    reasons.append("already_dispatched")
            route_ref = str(stored.get("route_ref") or "")
            if isinstance(policy, dict):
                # Route fingerprint must still match live cfg + saved policy.
                try:
                    entry, route, _profile, lreasons, ok = _resolve_live_route(
                        cfg, policy, route_ref)
                    reasons.extend(lreasons)
                    if entry is not None and str(entry.get("fingerprint") or "") != str(stored.get("route_fingerprint") or ""):
                        reasons.append("route_changed")
                    if route is not None:
                        # Destination must match bound cfg endpoint/model.
                        route_ep = str(entry.get("endpoint") or "").rstrip("/") if entry else str(getattr(route, "endpoint", "") or "").rstrip("/")
                        cfg_ep = str(getattr(cfg, "base_url", "") or "").rstrip("/")
                        if route_ep and cfg_ep and route_ep != cfg_ep:
                            reasons.append("destination_mismatch")
                        if str(getattr(cfg, "model", "") or "") != str(getattr(route, "model", "") or ""):
                            reasons.append("destination_model_mismatch")
                        if url:
                            norm_url = str(url).split("?", 1)[0].rstrip("/")
                            if route_ep and not (
                                    norm_url == route_ep
                                    or norm_url.startswith(route_ep + "/")
                                    or norm_url.startswith(route_ep + ":")):
                                reasons.append("destination_mismatch")
                            url_model = extract_url_addressed_model(url)
                            route_model = str(getattr(route, "model", "") or "")
                            if (
                                url_model
                                and route_model
                                and url_model != _norm_url_model(route_model)
                            ):
                                reasons.append("destination_model_mismatch")
                except CutoverError as exc:
                    reasons.extend(exc.reasons or [exc.code])
            if int(routing.get("stage") or 0) != int(stored.get("stage") or 0):
                reasons.append("stage_changed")
        reasons = list(dict.fromkeys(reasons))
        if reasons:
            if isinstance(stored, dict):
                stored["state"] = "denied"
                stored["denied_reasons"] = reasons
                stored["denied_at"] = ts
            if policy is not None and any(r in reasons for r in (
                    "policy_revoked", "policy_changed", "route_changed",
                    "credential_unavailable", "local_only_boundary",
                    "consent_revoked", "consent_missing",
                    "destination_mismatch", "destination_model_mismatch")):
                if isinstance(policy, dict) and policy.get("enabled", False):
                    routing["pending_pause"] = {
                        "schema": "wp9621.pause.v1",
                        "reason_code": reasons[0],
                        "blocking_reasons": reasons,
                        "resumable": True,
                        "required_capacity": None,
                        "message": "dispatch blocked before egress; stale decision rejected",
                        "stage": int(routing.get("stage") or 0),
                        "policy_revision": int(routing.get("policy_revision") or 0),
                        "stage_revision": int(routing.get("stage_revision") or 0),
                        "payload_digest": payload_digest_value,
                        "recorded_at": ts,
                    }
            routing["source_revision"] = int(state.get("revision") or 0) + 1
            error = CutoverStaleError(
                "dispatch blocked before egress: " + ", ".join(reasons),
                reasons=reasons,
                details={"permit_id": permit_id, "reasons": reasons})
            # Wrap as CutoverRefused-like code
            error.code = "dispatch_denied"
        elif isinstance(stored, dict):
            # Consume permit, mark reservation dispatched in same write.
            stored["state"] = "consumed"
            stored["consumed_at"] = ts
            res_id = str(stored.get("reservation_id") or "")
            res = (state.get("active_reservations") or {}).get(res_id)
            if isinstance(res, dict):
                res["state"] = "dispatched"
                res["dispatched"] = True
                res["dispatched_at"] = ts
            out = {
                "schema": "wp9621.dispatch-authorization.v1",
                "ok": True,
                "permit_id": permit_id,
                "reservation_id": res_id,
                "payload_digest": payload_digest_value,
                "route_ref": stored.get("route_ref"),
                "route_fingerprint": stored.get("route_fingerprint"),
                "policy_revision": stored.get("policy_revision"),
                "stage": stored.get("stage"),
                "consumed_at": ts,
            }
    if error is not None:
        raise error
    return out


def resume_cutover(
    ledger: Any,
    cfg: Any,
    *,
    expected_revision: int | None = None,
    expected_stage_revision: int | None = None,
    resume_stage: int | None = None,
    authority: Mapping[str, Any] | None = None,
    owner: bool = False,
    actor: str = "",
    read_only: bool = False,
    delegated: bool = False,
    project_controlled: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Owner-only resume from a resumable pause without silent downgrade.

    Reconstructs from current authority/receipts; the selected stage is
    monotonic (an explicit ``resume_stage`` may only advance or stay).
    """
    auth = _require_owner(authority=authority, owner=owner, actor=actor,
                          read_only=read_only, delegated=delegated,
                          project_controlled=project_controlled)
    if getattr(ledger, "_read_only", False):
        raise CutoverAuthorizationError(
            "read_only", "read-only ledger handle cannot resume cutover")
    ts = float(time.time() if now is None else now)
    stale: CutoverError | None = None
    out: dict[str, Any] = {}
    with ledger._locked_state(mutate=True) as state:
        routing = _copy_routing_for_write(state)
        policy = routing.get("policy")
        current_rev = int(routing.get("policy_revision") or 0)
        if not isinstance(policy, dict):
            stale = CutoverStaleError("no cutover policy is configured")
        elif not policy.get("enabled", False):
            stale = CutoverStaleError("cutover policy is disabled; resume not allowed",
                                      reasons=["policy_disabled"])
        elif expected_revision is not None and int(expected_revision) != current_rev:
            stale = CutoverStaleError(
                "stale policy revision on resume",
                details={"expected_revision": expected_revision,
                         "current_revision": current_rev})
        elif (expected_stage_revision is not None
              and int(expected_stage_revision) != int(routing.get("stage_revision") or 0)):
            stale = CutoverStaleError("stale stage revision on resume")
        else:
            old_stage = int(routing.get("stage") or 0)
            n_rules = len(policy.get("rules") or [])
            if resume_stage is not None:
                if isinstance(resume_stage, bool) or not isinstance(resume_stage, int) or resume_stage < 0 or resume_stage > n_rules:
                    stale = CutoverValidationError("invalid resume_stage",
                                                   reasons=["invalid_stage"])
                elif resume_stage < old_stage:
                    stale = CutoverStaleError(
                        "resume cannot silently downgrade the stage",
                        reasons=["downgrade_refused"])
            if stale is None:
                new_stage = max(old_stage, int(resume_stage)) if resume_stage is not None else old_stage
                route_ref = _stage_route(policy, new_stage)
                try:
                    entry, _route, _profile, reasons, ok = _resolve_live_route(
                        cfg, policy, route_ref)
                except CutoverError as exc:
                    entry, _route, _profile, reasons, ok = None, None, "", list(exc.reasons) or [exc.code], False
                if not ok:
                    routing["pending_pause"] = {
                        "schema": "wp9621.pause.v1",
                        "reason_code": (reasons or ["route_invalid"])[0],
                        "blocking_reasons": reasons,
                        "resumable": True,
                        "required_capacity": None,
                        "message": "resume blocked: destination still invalid or unauthorized",
                        "stage": old_stage,
                        "policy_revision": current_rev,
                        "stage_revision": int(routing.get("stage_revision") or 0),
                        "recorded_at": ts,
                    }
                    routing["source_revision"] = int(state.get("revision") or 0) + 1
                    out = {"schema": STATUS_SCHEMA, "ok": False,
                           "resumed": False, "paused": True,
                           "pending_pause": routing["pending_pause"],
                           "reasons": reasons}
                    stale = None
                else:
                    changed = new_stage != old_stage
                    routing["stage"] = new_stage
                    if changed:
                        routing["stage_revision"] = int(routing.get("stage_revision") or 0) + 1
                    routing["active_route"] = route_ref
                    routing["active_route_fingerprint"] = str(entry.get("fingerprint") or "")
                    routing["pending_pause"] = None
                    routing["source_revision"] = int(state.get("revision") or 0) + 1
                    history = list(routing.get("history") or [])
                    history.append({"event": "resumed", "actor": auth["actor"],
                                    "stage": new_stage, "timestamp": ts})
                    del history[:-128]
                    routing["history"] = history
                    out = {
                        "schema": STATUS_SCHEMA, "ok": True, "resumed": True,
                        "paused": False, "policy_revision": current_rev,
                        "stage": new_stage,
                        "stage_revision": int(routing.get("stage_revision") or 0),
                        "active_route": route_ref,
                        "active_route_fingerprint": routing["active_route_fingerprint"],
                        "authority": auth,
                    }
    if stale is not None:
        raise stale
    return out


def get_status(
    ledger: Any,
    cfg: Any = None,
    *,
    authority: Mapping[str, Any] | None = None,
    owner: bool = False,
    actor: str = "",
    read_only: bool = False,
    delegated: bool = False,
    project_controlled: bool = False,
) -> dict[str, Any]:
    """Owner-only read-only status (zero inference, zero state mutation)."""
    _require_owner(authority=authority, owner=owner, actor=actor,
                   read_only=read_only, delegated=delegated,
                   project_controlled=project_controlled)
    with ledger._locked_state(mutate=False) as state:
        snap = dict(state)
        integrity = str(getattr(ledger, "state_integrity", "ok"))
    routing = _routing_state(snap)
    counters = _counters_from_state(snap, None, integrity=integrity)
    policy = routing.get("policy")
    rules_view: list[dict[str, Any]] = []
    next_trigger: dict[str, Any] | None = None
    if isinstance(policy, dict):
        stage = int(routing.get("stage") or 0)
        for i, r in enumerate(policy.get("rules") or []):
            if i + 1 <= stage:
                continue
            val, ev, reasons = _metric_value(
                counters, r,
                preventive_base=int(counters["settled_micro_usd"]["value"] or 0))
            item = {
                "stage": i + 1, "rule_id": r["id"],
                "metric": r["metric"], "operator": r["operator"],
                "threshold": r["threshold"], "mode": r.get("mode"),
                "destination": r["destination"],
                "current_value": val, "evidence": ev,
                "blocking_reasons": reasons,
                "eligible": bool(val is not None and ev != UNKNOWN_EV
                                 and _compare(int(val), str(r["operator"]),
                                              int(r["threshold"]))),
            }
            rules_view.append(item)
            if next_trigger is None and item["eligible"]:
                next_trigger = item
    out = {
        "schema": STATUS_SCHEMA,
        **_public_routing(routing),
        "ledger_revision": int(snap.get("revision") or 0),
        "ledger_integrity": integrity,
        "state_corrupt": integrity == "corrupt",
        "policy_enabled": bool(isinstance(policy, dict) and policy.get("enabled", False)),
        "counters": counters,
        "remaining_rules": rules_view,
        "next_trigger": next_trigger,
        "inference_calls": 0,
        "read_only": bool(getattr(ledger, "_read_only", False)),
    }
    return out


# --------------------------------------------------------------------------
# WP-9306 economy precedence against an active cutover chain
# --------------------------------------------------------------------------

ECONOMY_SCOPE_STAGE_LOCKED = "stage_locked"
ECONOMY_SCOPE_UNCONSTRAINED = "unconstrained"


def economy_cutover_scope(cutover_active: bool) -> str:
    """WP-9306 §2 precedence item 3: an ACTIVE WP-9621 policy selects the
    stage and destination. Economy may then optimize only permissible
    same-route settings; it can never move, skip, rewind or disable a stage
    or add a hosted hop. With no active chain the economy comparison of
    authorized hosted routes is unconstrained (still inside every hard
    boundary). Pure predicate; cutover contracts are untouched.
    """
    return ECONOMY_SCOPE_STAGE_LOCKED if cutover_active \
        else ECONOMY_SCOPE_UNCONSTRAINED


__all__ = [
    "POLICY_SCHEMA", "STATE_SCHEMA", "STATUS_SCHEMA", "DECISION_SCHEMA",
    "PREVIEW_SCHEMA", "PREPARE_SCHEMA", "PERMIT_SCHEMA", "ERROR_SCHEMA",
    "CutoverError", "CutoverValidationError", "CutoverAuthorizationError",
    "CutoverStaleError", "CutoverPaused", "CutoverRefused",
    "owner_authority", "validate_policy", "preview_policy", "save_policy",
    "edit_policy", "disable_policy", "get_status", "prepare_attempt",
    "commit_attempt", "validate_dispatch", "resume_cutover", "record_pause",
    "payload_digest", "canonical_digest", "resolve_route_ref",
    "consolidate_ledgers", "economy_cutover_scope",
    "ECONOMY_SCOPE_STAGE_LOCKED", "ECONOMY_SCOPE_UNCONSTRAINED",
]
