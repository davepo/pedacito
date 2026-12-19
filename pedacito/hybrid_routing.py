"""Three-tier hybrid intent & specialty routing wiring (WP-8302).

This module is the single seam that consults the optional CPU semantic router
(:mod:`pedacito.semantic_router`, WP-8301) and decides, per call, whether its
verdict is authoritative or whether the caller should fall back to its own
deterministic/heuristic classifier.

It is deliberately import-light: ``model2vec`` and ``numpy`` are never imported
here, and :mod:`pedacito.semantic_router` is imported lazily inside the two
consult helpers. ``import pedacito.hybrid_routing`` therefore leaves
``sys.modules`` untouched, matching the WP-8301 lazy-loading invariant.

Every helper returns ``(advice, telemetry)``:

* ``advice`` is ``None`` when the caller must fall back to its own classifier.
* ``telemetry`` is a dict carrying the backwards-compatible routing fields that
  WP-8303 will display in Trace Inspector, ``prompt_inspect.py`` and the TUI
  ``/status`` view.

Telemetry field semantics (kept uniform across every caller):

``router_backend``
    ``"deterministic"`` -- a hard Tier-1 rule made the call.
    ``"model2vec"`` (or another registered backend) -- the semantic router won.
    ``"heuristic"`` -- the caller's keyword/heuristic classifier won.

``router_confidence``
    ``1.0`` for deterministic rules, the semantic model's confidence when the
    semantic router answered, and ``0.0`` when the semantic router did not
    authoritatively route (disabled, not installed, or error). A
    ``below_threshold`` fallback carries the model's REAL top confidence
    (BUG-001), so the TUI ``/status`` view and Trace Inspector show the actual
    score next to ``fallback: below_threshold`` instead of a misleading 0.00.

``router_fallback_reason``
    ``""`` for deterministic/semantic wins, else ``"disabled"``,
    ``"not_installed"``, ``"below_threshold"`` or ``"error"``.

The semantic router is strictly ADVISORY. These helpers never override
``auto_route_allow_hosted``, permission modes, or :meth:`PolicyEngine.
evaluate_escalation`; those invariants are enforced by the callers.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass, field, replace as _dataclass_replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

# Canonical chat-type routes the semantic router can emit. ``how`` is handled
# as a read-only side channel by callers (it is not a resolved route).
SEMANTIC_CHAT_ROUTES: tuple[str, ...] = ("ask", "task", "auto", "plan", "how")

DEFAULT_ROUTER_MODEL = "minishlab/potion-multilingual-128M"
DEFAULT_ROUTER_THRESHOLD = 0.65


def _semantic_router_module():
    """The semantic router module, imported lazily so ``model2vec``/``numpy``
    never enter ``sys.modules`` on a cold import."""
    from . import semantic_router

    return semantic_router


def resolve_semantic_config(cfg, *, enabled=None, model=None, threshold=None):
    """Resolve the effective semantic-router settings from kwargs, then config.

    Returns ``(enabled, model, threshold)``. Explicit keyword arguments win over
    the config object, which wins over the defaults. Every read is ``getattr``
    based with a safe default, so a config object with no semantic-router fields
    (WP-8302, before WP-8303 adds them) still works.
    """
    if enabled is None:
        enabled = bool(getattr(cfg, "semantic_router_enabled", False))
    else:
        enabled = bool(enabled)
    if model is None:
        model = str(getattr(cfg, "semantic_router_model", "") or DEFAULT_ROUTER_MODEL)
    else:
        model = str(model or DEFAULT_ROUTER_MODEL)
    if threshold is None:
        try:
            threshold = float(
                getattr(cfg, "semantic_router_threshold", DEFAULT_ROUTER_THRESHOLD)
                or DEFAULT_ROUTER_THRESHOLD)
        except (TypeError, ValueError):
            threshold = DEFAULT_ROUTER_THRESHOLD
    else:
        try:
            threshold = float(threshold)
        except (TypeError, ValueError):
            threshold = DEFAULT_ROUTER_THRESHOLD
    return enabled, model, threshold


def _telemetry(*, backend, model, confidence, latency_ms, reason):
    return {
        "router_backend": backend,
        "router_model": model,
        "router_confidence": confidence,
        "router_latency_ms": latency_ms,
        "router_fallback_reason": reason,
    }


def _fallback_telemetry(model, reason, *, latency_ms=0.0, confidence=0.0):
    """Heuristic-fallback telemetry. ``confidence`` defaults to 0.0 (disabled,
    not installed, error); a ``below_threshold`` fallback passes the model's
    real top confidence so telemetry shows the actual score (BUG-001)."""
    return _telemetry(backend="heuristic", model=model, confidence=confidence,
                      latency_ms=latency_ms, reason=reason)


def _map_backend_fallback(reason: str) -> str:
    low = (reason or "").lower()
    if "not installed" in low:
        return "not_installed"
    return "error"


def routing_snapshot(telemetry=None, *, route: str = "") -> dict:
    """A bounded, plain routing record for the status line, prompt reports and
    the execution trace. ``telemetry`` may carry the ``router_*`` keys (as an
    :class:`IntentRouteDecision` ``to_dict()`` or a ``semantic_*`` result does)
    and an optional ``specialty``. Never raises; missing fields read as empty."""
    t = telemetry if isinstance(telemetry, dict) else {}
    try:
        confidence = round(float(t.get("router_confidence") or 0.0), 4)
    except (TypeError, ValueError):
        confidence = 0.0
    try:
        latency_ms = round(float(t.get("router_latency_ms") or 0.0), 3)
    except (TypeError, ValueError):
        latency_ms = 0.0
    snap = {
        "route": str(route or t.get("resolved_route") or "")[:40],
        "specialty": str(t.get("specialty") or "")[:40],
        "backend": str(t.get("router_backend") or "")[:40],
        "model": str(t.get("router_model") or "")[:160],
        "confidence": confidence,
        "latency_ms": latency_ms,
        "fallback_reason": str(t.get("router_fallback_reason") or "")[:80],
    }
    tp = t.get("thinking_policy")
    if isinstance(tp, dict) and tp:
        snap["thinking_policy"] = {
            "requested_level": str(tp.get("requested_level") or "")[:24],
            "effective_level": str(tp.get("effective_level") or "")[:24],
            "clamped": bool(tp.get("clamped")),
            "reason": str(tp.get("reason") or "")[:200],
            "directive": str(tp.get("directive") or "")[:200],
            "allow_override": bool(tp.get("allow_override", True)),
        }
    return snap


def last_routing(cfg) -> dict:
    """The most recent routing record on ``cfg`` ({} when none has run yet).

    ``cfg._last_router_telemetry`` is the unified-chat route with its router
    telemetry; ``cfg._semantic_specialty_telemetry`` adds the specialty tag the
    specialty router recommended for the current task.
    """
    snap = dict(getattr(cfg, "_last_router_telemetry", None) or {})
    spec = getattr(cfg, "_semantic_specialty_telemetry", None)
    if isinstance(spec, dict) and spec.get("specialty"):
        if not snap:
            snap = routing_snapshot(spec)
        snap["specialty"] = str(spec.get("specialty"))[:40]
    tp = getattr(cfg, "_last_thinking_telemetry", None)
    if isinstance(tp, dict) and tp and "thinking_policy" not in snap:
        snap["thinking_policy"] = dict(tp)
    return snap


def semantic_chat_route(prompt, cfg, *, enabled=None, model=None, threshold=None):
    """Consult the semantic router for one chat-type route.

    Returns ``(route, telemetry)``. ``route`` is one of
    :data:`SEMANTIC_CHAT_ROUTES` when the semantic router answered confidently,
    else ``None`` (fall back to the caller's deterministic/heuristic classifier).
    Never raises: a missing package, an unknown backend, a load failure, a bad
    route, or a low-confidence answer all degrade into a structured fallback.
    """
    enabled, model, threshold = resolve_semantic_config(
        cfg, enabled=enabled, model=model, threshold=threshold)
    if not enabled:
        return None, _fallback_telemetry(model, "disabled")
    sem = _semantic_router_module()
    try:
        router = sem.get_semantic_router(model_name=model)
        result = router.route_chat(prompt)
    except Exception:
        return None, _fallback_telemetry(model, "error")
    backend = str(getattr(result, "backend", "") or "model2vec")
    confidence = float(getattr(result, "confidence", 0.0) or 0.0)
    latency_ms = float(getattr(result, "latency_ms", 0.0) or 0.0)
    route = str(getattr(result, "route", "") or "")
    reason = str(getattr(result, "fallback_reason", "") or "")
    if reason:
        # The backend itself declined (missing deps, load failure, ...).
        return None, _fallback_telemetry(
            model, _map_backend_fallback(reason), latency_ms=latency_ms)
    if route not in SEMANTIC_CHAT_ROUTES:
        return None, _fallback_telemetry(model, "error", latency_ms=latency_ms)
    if confidence < threshold:
        # BUG-001: keep the REAL top confidence alongside the fallback reason
        # so /status and Trace Inspector never display a misleading 0.00.
        return None, _fallback_telemetry(
            model, "below_threshold", latency_ms=latency_ms,
            confidence=confidence)
    return route, _telemetry(backend=backend, model=model, confidence=confidence,
                             latency_ms=latency_ms, reason="")


def semantic_specialty_route(prompt, cfg, *, enabled=None, model=None,
                             threshold=None):
    """Consult the semantic router for a specialty + complexity recommendation.

    Returns ``((specialty, complexity), telemetry)`` on a confident answer, or
    ``(None, telemetry)`` on fallback. ``specialty`` is a canonical tag (or
    ``""``), ``complexity`` is ``"simple"`` / ``"multi_file"`` / ``""``. The
    telemetry dict additionally carries ``specialty`` and ``complexity`` on a
    confident answer so callers can attach them to a routing decision.
    """
    enabled, model, threshold = resolve_semantic_config(
        cfg, enabled=enabled, model=model, threshold=threshold)
    if not enabled:
        return None, _fallback_telemetry(model, "disabled")
    sem = _semantic_router_module()
    try:
        router = sem.get_semantic_router(model_name=model)
        result = router.route_specialty(prompt)
    except Exception:
        return None, _fallback_telemetry(model, "error")
    backend = str(getattr(result, "backend", "") or "model2vec")
    confidence = float(getattr(result, "confidence", 0.0) or 0.0)
    latency_ms = float(getattr(result, "latency_ms", 0.0) or 0.0)
    specialty = str(getattr(result, "specialty", "") or "")
    complexity = str(getattr(result, "complexity", "") or "")
    reason = str(getattr(result, "fallback_reason", "") or "")
    if reason:
        return None, _fallback_telemetry(
            model, _map_backend_fallback(reason), latency_ms=latency_ms)
    if not specialty:
        return None, _fallback_telemetry(model, "error", latency_ms=latency_ms)
    if confidence < threshold:
        # BUG-001: keep the REAL top confidence alongside the fallback reason
        # so /status and Trace Inspector never display a misleading 0.00.
        return None, _fallback_telemetry(
            model, "below_threshold", latency_ms=latency_ms,
            confidence=confidence)
    telemetry = _telemetry(backend=backend, model=model, confidence=confidence,
                           latency_ms=latency_ms, reason="")
    telemetry["specialty"] = specialty
    telemetry["complexity"] = complexity
    return (specialty, complexity), telemetry


# ---------------------------------------------------------------------------
# WP-9613: explicit one-use scoped hybrid rescue contract
#
# This layer is deliberately import-light: WP-9625's outbound policy module is
# imported lazily by the rescue helpers below.  It never lets the advisory
# semantic router, a model assertion, or a hosted response widen permissions
# or apply edits.  Hosted consultation is opt-in, previewed with exact
# canonical bytes + hash, bound to a single-use nonce plus destination, max
# cost and source revision, and always returns to local application and
# independent local verification.
# ---------------------------------------------------------------------------

RESCUE_POLICIES: tuple[str, ...] = (
    "local_only",
    "local_preferred",
    "balanced",
    "quality_first",
    "custom",
)
DEFAULT_SCOPED_RESCUE_MAX_COST_USD = 2.0
OFFLINE_COMPARISON_LABEL = (
    "OFFLINE / SIMULATED comparison — not live model measurements"
)


def _op():
    """Lazily import WP-9625 outbound protection (keeps cold import light)."""
    from . import outbound_policy

    return outbound_policy


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cost_decimal(value: Any) -> Decimal:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("invalid_cost") from exc
    if not dec.is_finite() or dec < 0:
        raise ValueError("invalid_cost")
    return dec


def _cost_equal(left: Any, right: Any) -> bool:
    try:
        return _cost_decimal(left) == _cost_decimal(right)
    except ValueError:
        return False


def _validate_max_cost(value: Any, *, ceiling: Any = None) -> float:
    try:
        dec = _cost_decimal(value)
    except ValueError as exc:
        raise RescueDenied(("invalid_max_cost_bound",)) from exc
    if dec <= 0:
        raise RescueDenied(("max_cost_bound_must_be_positive",))
    if ceiling is not None and dec > _cost_decimal(ceiling):
        raise RescueDenied(("max_cost_exceeds_policy",))
    return float(dec)


class RescueError(Exception):
    """Base error for the scoped rescue contract (never includes raw content)."""

    kind = "rescue_error"

    def __init__(self, reasons: Iterable[str] = (), *, detail: str = ""):
        if isinstance(reasons, str):
            reasons = (reasons,)
        self.reasons = tuple(str(r) for r in (reasons or ()) if str(r))
        self.detail = str(detail or "")
        msg = self.detail or ", ".join(self.reasons) or self.kind
        super().__init__(msg)


class RescueDenied(RescueError):
    """The scoped rescue action is refused before any hosted egress."""

    kind = "rescue_denied"


class RescueConsentError(RescueError):
    """Consent binding/replay/scope check failed (zero hosted egress)."""

    kind = "rescue_consent_error"


class RescueStaleError(RescueConsentError):
    """Consultation or advice no longer matches the current source revision."""

    kind = "rescue_stale"


class OfflineUnavailable(RescueError):
    """No hosted endpoint is reachable; stay local and continue safely."""

    kind = "rescue_offline"


@dataclass(frozen=True)
class RescuePolicy:
    """Routing policy with explicit provider permissions for scoped rescue.

    ``local_only`` never permits hosted consultation.  ``custom`` requires an
    explicit non-empty ``allowed_providers`` list; every other hosted-capable
    policy also honors an optional explicit allow-list when provided.
    """

    name: str = "local_preferred"
    allowed_providers: tuple[str, ...] = ()
    max_cost_usd: float = DEFAULT_SCOPED_RESCUE_MAX_COST_USD

    def __post_init__(self):
        name = str(self.name or "").strip().lower()
        if name not in RESCUE_POLICIES:
            raise ValueError(f"unknown rescue policy: {name!r}")
        object.__setattr__(self, "name", name)
        if isinstance(self.allowed_providers, str):
            providers = (self.allowed_providers,)
        else:
            providers = tuple(self.allowed_providers or ())
        cleaned = tuple(sorted({
            str(p).strip().lower() for p in providers if str(p).strip()
        }))
        object.__setattr__(self, "allowed_providers", cleaned)
        if name == "custom" and not cleaned:
            raise ValueError("custom rescue policy requires explicit allowed_providers")
        ceiling = _validate_max_cost(self.max_cost_usd)
        object.__setattr__(self, "max_cost_usd", ceiling)

    @property
    def allows_hosted(self) -> bool:
        return self.name != "local_only"

    def allows_provider(self, provider: str) -> bool:
        if not self.allows_hosted:
            return False
        prov = str(provider or "").strip().lower()
        if not prov:
            return False
        if self.allowed_providers:
            return prov in self.allowed_providers
        return True

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "allowed_providers": list(self.allowed_providers),
            "max_cost_usd": self.max_cost_usd,
            "allows_hosted": self.allows_hosted,
        }


@dataclass(frozen=True)
class RescueBlocker:
    """A demonstrated local blocker that justifies offering a rescue preview."""

    reason: str
    local_model: str = ""
    evidence: str = ""
    failed_models: tuple[str, ...] = ()
    attempts: int = 1

    def __post_init__(self):
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "local_model",
                           str(self.local_model or "").strip())
        object.__setattr__(self, "evidence",
                           str(self.evidence or "").strip())
        failed = self.failed_models
        if isinstance(failed, str):
            failed = (failed,)
        object.__setattr__(self, "failed_models", tuple(
            str(m).strip() for m in (failed or ()) if str(m).strip()))

    @property
    def demonstrated(self) -> bool:
        return bool(self.reason) and int(self.attempts or 0) >= 1

    def to_dict(self) -> dict:
        return {
            "reason": self.reason[:300],
            "local_model": self.local_model[:160],
            "evidence": self.evidence[:400],
            "failed_models": list(self.failed_models),
            "attempts": int(self.attempts or 0),
            "demonstrated": self.demonstrated,
        }


def snapshot_files(paths: Iterable[str | Path]) -> dict[str, str]:
    """Hash current file bytes for revision binding (paths -> sha256)."""
    out: dict[str, str] = {}
    for path in paths or ():
        p = Path(path)
        out[str(path)] = _sha256_bytes(p.read_bytes())
    return out


def _normalize_file_sources(
    files: Mapping[str, Any] | Iterable[str | Path] | None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return ``(path_hashes, auto_rechecked_paths)``.

    A mapping provides explicit path -> content (str/bytes) snapshots.  An
    iterable of paths is read from disk now and re-read automatically at
    dispatch/apply time to detect changed files.
    """
    if files is None:
        return {}, ()
    if isinstance(files, Mapping):
        hashes: dict[str, str] = {}
        for key, value in files.items():
            name = str(key)
            if isinstance(value, (bytes, bytearray)):
                data = bytes(value)
            else:
                data = str(value).encode("utf-8")
            hashes[name] = _sha256_bytes(data)
        return hashes, ()
    paths = tuple(str(p) for p in files)
    return snapshot_files(paths), paths


def _coerce_destination(value: Any):
    op = _op()
    if isinstance(value, op.Destination):
        return value
    if isinstance(value, Mapping):
        return op.Destination(
            provider=str(value.get("provider") or ""),
            endpoint=str(value.get("endpoint") or ""),
            upstream=str(value.get("upstream") or ""),
            transport=str(value.get("transport") or "compatibility"),
            model=str(value.get("model") or ""),
            local=value.get("local"),
        )
    raise RescueDenied(("invalid_destination",))


def _coerce_segments(segments: Any, *, project: str = "") -> tuple[Any, ...]:
    op = _op()
    if segments is None:
        return ()
    if isinstance(segments, op.ContentSegment):
        return (segments,)
    if isinstance(segments, (str, bytes)):
        text = segments.decode("utf-8", "replace") if isinstance(
            segments, bytes) else segments
        return (op.make_segment("context:1", "history", text,
                                project=project),)
    if isinstance(segments, Mapping):
        out = []
        for idx, (key, value) in enumerate(segments.items()):
            sid = str(key)
            if isinstance(value, Mapping):
                kind = str(value.get("kind") or "history")
                text = value.get("text", value.get("content", ""))
                out.append(op.make_segment(
                    str(value.get("id") or sid), kind, str(text),
                    path=value.get("path"),
                    project=str(value.get("project") or project),
                    source=str(value.get("source") or ""),
                    role=str(value.get("role") or "user"),
                    name=str(value.get("name") or "")))
            else:
                pathlike = ("/" in sid or "\\" in sid
                            or sid.startswith("file:")
                            or sid.endswith((".py", ".md", ".txt", ".json",
                                             ".log")))
                if pathlike:
                    kind = "logs" if sid.endswith(".log") else "file_content"
                    path = sid[5:] if sid.startswith("file:") else sid
                else:
                    kind, path = "history", None
                out.append(op.make_segment(
                    f"segment:{idx}:{sid}", kind, str(value), path=path,
                    project=project))
        return tuple(out)
    out = []
    for idx, seg in enumerate(segments):
        if isinstance(seg, op.ContentSegment):
            out.append(seg)
        elif isinstance(seg, Mapping):
            kind = str(seg.get("kind") or "history")
            out.append(op.make_segment(
                str(seg.get("id") or f"segment:{idx}"), kind,
                str(seg.get("text", seg.get("content", ""))),
                path=seg.get("path"),
                project=str(seg.get("project") or project),
                source=str(seg.get("source") or ""),
                role=str(seg.get("role") or "user"),
                name=str(seg.get("name") or "")))
        else:
            out.append(op.make_segment(
                f"segment:{idx}", "history", str(seg), project=project))
    return tuple(out)


@dataclass
class RescuePreview:
    """User-visible preview of the exact outbound context and its binding."""

    preview_id: str
    policy: RescuePolicy
    blocker: RescueBlocker
    destination: Any = field(repr=False, compare=False)
    destination_dict: dict
    payload: Any = field(repr=False, compare=False)
    payload_bytes: bytes = field(repr=False, compare=False)
    payload_hash: str
    route_hash: str
    max_cost_usd: float
    allowed_categories: tuple[str, ...]
    blocked_categories: tuple[str, ...]
    allowed_sensitivity: str = "internal"
    segments: tuple[Any, ...] = field(default=(), repr=False, compare=False)
    dropped_segment_ids: tuple[str, ...] = ()
    file_hashes: dict[str, str] = field(default_factory=dict)
    file_paths: tuple[str, ...] = ()
    quote_token: str = ""
    created_at: float = 0.0
    expires_at: float = 0.0
    request: Any = field(default=None, repr=False, compare=False)
    extra: dict = field(default_factory=dict, repr=False, compare=False)
    project: str = ""
    purpose: str = "inference"
    credential_id: str = ""
    storage: bool = False
    retention: str = "none"
    narrowed_from: str = ""
    status: str = "pending"

    def to_dict(self, *, include_payload: bool = True) -> dict:
        out = {
            "preview_id": self.preview_id,
            "status": self.status,
            "policy": self.policy.to_dict(),
            "blocker_reason": self.blocker.reason[:300],
            "destination": dict(self.destination_dict),
            "payload_hash": self.payload_hash,
            "canonical_bytes_len": len(self.payload_bytes),
            "route_hash": self.route_hash,
            "max_cost_usd": self.max_cost_usd,
            "allowed_categories": list(self.allowed_categories),
            "blocked_categories": list(self.blocked_categories),
            "allowed_sensitivity": self.allowed_sensitivity,
            "dropped_segment_ids": list(self.dropped_segment_ids),
            "file_hashes": dict(self.file_hashes),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "narrowed_from": self.narrowed_from,
        }
        if include_payload:
            out["canonical_payload_json"] = self.payload_bytes.decode(
                "utf-8", "replace")
        return out


@dataclass
class ScopedConsent:
    """Single-use consent bound to exact payload, route, cost and revision."""

    nonce: str
    preview_id: str
    payload_hash: str
    route_hash: str
    provider: str
    endpoint: str
    endpoint_normalized: str
    upstream: str
    transport: str
    model: str
    destination_fingerprint: str
    max_cost_usd: float
    allowed_categories: tuple[str, ...]
    file_hashes: dict[str, str] = field(default_factory=dict)
    file_paths: tuple[str, ...] = ()
    issued_at: float = 0.0
    expires_at: float = 0.0
    max_uses: int = 1
    uses: int = 0
    used: bool = False
    revoked: bool = False
    used_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "nonce": self.nonce,
            "preview_id": self.preview_id,
            "payload_hash": self.payload_hash,
            "route_hash": self.route_hash,
            "provider": self.provider,
            "endpoint": self.endpoint,
            "endpoint_normalized": self.endpoint_normalized,
            "upstream": self.upstream,
            "transport": self.transport,
            "model": self.model,
            "destination_fingerprint": self.destination_fingerprint,
            "max_cost_usd": self.max_cost_usd,
            "allowed_categories": list(self.allowed_categories),
            "file_hashes": dict(self.file_hashes),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "max_uses": self.max_uses,
            "uses": self.uses,
            "used": self.used,
            "revoked": self.revoked,
        }


@dataclass
class ConsultationEnvelope:
    """Exact approved envelope handed to the transport (one use)."""

    consent: ScopedConsent
    preview: RescuePreview
    destination: Any
    request: Any
    payload: Any = field(repr=False)
    payload_bytes: bytes = field(repr=False)
    payload_hash: str
    route_hash: str
    quote: Any = field(repr=False)
    gate_consent: Any = field(repr=False, default=None)
    max_cost_usd: float = 0.0

    def to_dict(self) -> dict:
        return {
            "nonce": self.consent.nonce,
            "preview_id": self.preview.preview_id,
            "payload_hash": self.payload_hash,
            "route_hash": self.route_hash,
            "destination": self.destination.to_dict(),
            "bytes_len": len(self.payload_bytes),
            "max_cost_usd": self.max_cost_usd,
        }


@dataclass(frozen=True)
class RescueAdvice:
    """Untrusted hosted consultation result; never auto-applied."""

    consultation_id: str
    nonce: str
    preview_id: str
    text: str = field(repr=False)
    provider: str = ""
    endpoint: str = ""
    model: str = ""
    route_hash: str = ""
    payload_hash: str = ""
    destination_fingerprint: str = ""
    file_hashes: dict[str, str] = field(default_factory=dict)
    file_paths: tuple[str, ...] = ()
    max_cost_usd: float = 0.0
    cost_usd: float = 0.0
    created_at: float = 0.0
    baseline_revision: str = ""
    requires_local_verification: bool = True

    def to_dict(self) -> dict:
        return {
            "consultation_id": self.consultation_id,
            "nonce": self.nonce,
            "preview_id": self.preview_id,
            "provider": self.provider,
            "endpoint": self.endpoint,
            "model": self.model,
            "route_hash": self.route_hash,
            "payload_hash": self.payload_hash,
            "destination_fingerprint": self.destination_fingerprint,
            "file_hashes": dict(self.file_hashes),
            "baseline_revision": self.baseline_revision,
            "max_cost_usd": self.max_cost_usd,
            "cost_usd": self.cost_usd,
            "created_at": self.created_at,
            "requires_local_verification": self.requires_local_verification,
        }


@dataclass(frozen=True)
class ScopedRescueOutcome:
    """Result of one user action (decline/consult/offline fallback)."""

    status: str
    provider: str = ""
    endpoint: str = ""
    bytes_transferred: int = 0
    cost_usd: float = 0.0
    max_cost_usd: float = 0.0
    advice: RescueAdvice | None = None
    reason: str = ""
    nonce: str = ""
    preview_id: str = ""
    hosted_egress_attempted: bool = False
    requires_local_verification: bool = True

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "provider": self.provider,
            "endpoint": self.endpoint,
            "bytes_transferred": int(self.bytes_transferred),
            "cost_usd": float(self.cost_usd),
            "max_cost_usd": float(self.max_cost_usd),
            "advice": self.advice.to_dict() if self.advice else None,
            "reason": self.reason,
            "nonce": self.nonce,
            "preview_id": self.preview_id,
            "hosted_egress_attempted": bool(self.hosted_egress_attempted),
            "requires_local_verification": bool(
                self.requires_local_verification),
        }


@dataclass(frozen=True)
class LocalRetryResult:
    model: str
    destination: dict | None = None
    executed: bool = False
    success: bool | None = None
    output: Any = None
    reason: str = ""
    hosted_egress_bytes: int = 0

    def to_dict(self) -> dict:
        return {
            "action": "try_another_local_model",
            "model": self.model,
            "destination": self.destination,
            "executed": self.executed,
            "success": self.success,
            "output": self.output,
            "reason": self.reason,
            "hosted_egress_bytes": self.hosted_egress_bytes,
        }


@dataclass(frozen=True)
class LocalApplicationResult:
    status: str
    applied: bool
    verified: bool
    success: bool
    reason: str = ""
    evidence: Any = None
    apply_result: Any = None

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "applied": bool(self.applied),
            "verified": bool(self.verified),
            "success": bool(self.success),
            "reason": self.reason,
            "evidence": self.evidence,
        }


class ScopedRescueSession:
    """Stateful, one-use scoped rescue workflow with zero implicit egress."""

    def __init__(
        self,
        policy: RescuePolicy | str,
        outbound_policy: Any,
        *,
        allowed_providers: Iterable[str] = (),
        max_cost_usd: float | None = None,
        consent_store: Any = None,
        audit: Any = None,
        transport: Callable[[ConsultationEnvelope], Any] | None = None,
        request_session: Any = None,
        offline: bool = False,
        clock: Callable[[], float] | None = None,
    ):
        if isinstance(policy, RescuePolicy):
            if allowed_providers or max_cost_usd is not None:
                policy = RescuePolicy(
                    name=policy.name,
                    allowed_providers=tuple(allowed_providers)
                    or policy.allowed_providers,
                    max_cost_usd=(policy.max_cost_usd
                                  if max_cost_usd is None else max_cost_usd))
        else:
            policy = RescuePolicy(
                name=policy,
                allowed_providers=tuple(allowed_providers),
                max_cost_usd=(DEFAULT_SCOPED_RESCUE_MAX_COST_USD
                              if max_cost_usd is None else max_cost_usd))
        self.policy = policy
        self.outbound_policy = outbound_policy
        op = _op()
        self._clock = clock or time.time
        self.gate = op.SendGate(
            outbound_policy,
            audit=audit,
            consent_store=consent_store,
            session=request_session,
            clock=self._clock,
        )
        self.transport = transport
        self.offline = bool(offline)
        self._lock = threading.RLock()
        self._previews: dict[str, RescuePreview] = {}
        self._consents: dict[str, ScopedConsent] = {}
        self._advices: dict[str, RescueAdvice] = {}
        self.events: list[dict] = []
        self.egress_calls = 0
        self.egress_bytes = 0
        self.egress_cost_usd = 0.0

    def _now(self, now: float | None = None) -> float:
        return float(self._clock() if now is None else now)

    def _record(self, event: str, **fields: Any) -> None:
        entry = {"event": event}
        entry.update(fields)
        self.events.append(entry)
        try:
            self.gate.audit.record("rescue_" + event, **fields)
        except Exception:
            pass

    def _validate_policy_destination(self, destination: Any) -> Any:
        dest = _coerce_destination(destination)
        if not self.policy.allows_hosted:
            raise RescueDenied(("local_only", "policy_local_only"))
        if dest.is_local_endpoint():
            raise RescueDenied(("hosted_destination_required",))
        if not self.policy.allows_provider(dest.provider):
            raise RescueDenied(("provider_not_allowed",))
        return dest

    def preview(
        self,
        blocker: RescueBlocker,
        *,
        destination: Any,
        segments: Any = None,
        payload: Any = None,
        extra: Mapping[str, Any] | None = None,
        files: Mapping[str, Any] | Iterable[str | Path] | None = None,
        max_cost_usd: float | None = None,
        project: str = "",
        purpose: str = "inference",
        credential_id: str = "",
        storage: bool = False,
        retention: str = "none",
        now: float | None = None,
    ) -> RescuePreview:
        op = _op()
        now = self._now(now)
        if not isinstance(blocker, RescueBlocker) or not blocker.demonstrated:
            self._record("preview_denied", reasons=["blocker_not_demonstrated"])
            raise RescueDenied(("blocker_not_demonstrated",))
        try:
            dest = self._validate_policy_destination(destination)
        except RescueDenied as exc:
            self._record("preview_denied", reasons=list(exc.reasons),
                         provider=str(getattr(destination, "provider", "")))
            raise
        cost_value = (self.policy.max_cost_usd if max_cost_usd is None
                      else max_cost_usd)
        try:
            max_cost = _validate_max_cost(
                cost_value, ceiling=self.policy.max_cost_usd)
        except RescueDenied as exc:
            self._record("preview_denied", reasons=list(exc.reasons))
            raise
        segs = _coerce_segments(segments, project=project)
        if payload is None and not segs:
            self._record("preview_denied", reasons=["empty_outbound_context"])
            raise RescueDenied(("empty_outbound_context",))
        file_hashes, file_paths = _normalize_file_sources(files)
        return self._build_preview(
            blocker=blocker, destination=dest, segments=segs,
            payload_override=payload, extra=dict(extra or {}),
            file_hashes=file_hashes, file_paths=file_paths,
            max_cost_usd=max_cost, project=project, purpose=purpose,
            credential_id=credential_id, storage=storage,
            retention=retention, now=now, narrowed_from="")

    def _build_preview(
        self, *, blocker: RescueBlocker, destination: Any, segments: tuple,
        payload_override: Any, extra: dict, file_hashes: dict[str, str],
        file_paths: tuple[str, ...], max_cost_usd: float, project: str,
        purpose: str, credential_id: str, storage: bool, retention: str,
        now: float, narrowed_from: str,
    ) -> RescuePreview:
        op = _op()
        request = op.OutboundRequest(
            destination=destination,
            purpose=purpose,
            channel="hybrid",
            project=project,
            segments=tuple(segments),
            credential_id=credential_id,
            storage=storage,
            retention=retention,
        )
        decision = self.gate.evaluate(request)
        dropped_ids: list[str] = []
        if not decision.allowed:
            self._record("preview_denied", reasons=list(decision.reasons),
                         provider=destination.provider,
                         route_hash=decision.route_hash)
            raise RescueDenied(decision.reasons)
        if decision.action == "narrow":
            if payload_override is not None:
                self._record(
                    "preview_denied",
                    reasons=["payload_requires_segments_to_narrow"])
                raise RescueDenied(("payload_requires_segments_to_narrow",))
            kept, dropped = op.narrow_segments(
                segments, decision.allowed_categories,
                allowed_sensitivity=decision.allowed_sensitivity)
            dropped_ids = [seg.id for seg in dropped]
            if not kept:
                reasons = tuple(
                    ["narrowing_left_no_context"]
                    + [f"blocked:{c}" for c in sorted(decision.blocked_categories)])
                self._record("preview_denied", reasons=list(reasons))
                raise RescueDenied(reasons)
            segments = kept
            request = op.OutboundRequest(
                destination=destination,
                purpose=purpose,
                channel="hybrid",
                project=project,
                segments=tuple(segments),
                credential_id=credential_id,
                storage=storage,
                retention=retention,
            )
            decision = self.gate.evaluate(request)
            if not decision.allowed:
                self._record("preview_denied", reasons=list(decision.reasons))
                raise RescueDenied(decision.reasons)
        if payload_override is not None:
            payload_obj = payload_override
        else:
            payload_obj = op.messages_from_segments(segments, extra=extra)
        try:
            quote = self.gate.quote(request, payload_obj, now=now)
        except Exception as exc:
            reasons = tuple(getattr(exc, "reasons", ()) or (
                type(exc).__name__,))
            self._record("preview_denied", reasons=list(reasons),
                         provider=destination.provider)
            raise RescueDenied(reasons) from exc
        payload_bytes = op.serialize_payload(payload_obj)
        payload_hash = _sha256_bytes(payload_bytes)
        if quote.content_hash != payload_hash:
            self._record("preview_denied", reasons=["payload_hash_mismatch"])
            raise RescueDenied(("payload_hash_mismatch",))
        preview = RescuePreview(
            preview_id=secrets.token_hex(8),
            policy=self.policy,
            blocker=blocker,
            destination=destination,
            destination_dict=destination.to_dict(),
            payload=payload_obj,
            payload_bytes=payload_bytes,
            payload_hash=payload_hash,
            route_hash=quote.route_hash,
            max_cost_usd=float(max_cost_usd),
            allowed_categories=tuple(sorted(decision.allowed_categories)),
            blocked_categories=tuple(sorted(decision.blocked_categories)),
            allowed_sensitivity=decision.allowed_sensitivity,
            segments=tuple(segments),
            dropped_segment_ids=tuple(dropped_ids),
            file_hashes=dict(file_hashes),
            file_paths=tuple(file_paths),
            quote_token=quote.token,
            created_at=now,
            expires_at=float(quote.expires_at),
            request=request,
            extra=dict(extra),
            project=project,
            purpose=purpose,
            credential_id=credential_id,
            storage=storage,
            retention=retention,
            narrowed_from=narrowed_from,
            status="pending",
        )
        with self._lock:
            self._previews[preview.preview_id] = preview
        self._record(
            "preview",
            preview_id=preview.preview_id,
            payload_hash=payload_hash,
            route_hash=quote.route_hash,
            provider=destination.provider,
            max_cost_usd=preview.max_cost_usd,
            allowed_categories=list(preview.allowed_categories),
            dropped_segment_ids=list(dropped_ids),
            file_hashes=dict(file_hashes),
        )
        return preview

    def narrow(
        self,
        preview: RescuePreview | str,
        *,
        keep_segment_ids: Iterable[str] | None = None,
        allowed_categories: Iterable[str] | None = None,
        now: float | None = None,
    ) -> RescuePreview:
        """Create a strictly narrower preview from an existing one.

        Consent for the original full preview can never authorize this
        narrower payload (and vice versa): the approved payload hash changes.
        """
        op = _op()
        preview = self._get_preview(preview)
        if preview.status != "pending":
            raise RescueDenied((f"preview_{preview.status}",))
        if keep_segment_ids is None and allowed_categories is None:
            raise RescueDenied(("narrow_requires_selection",))
        if preview.expires_at and self._now(now) >= preview.expires_at:
            raise RescueDenied(("preview_expired",))
        segments = list(preview.segments)
        if keep_segment_ids is not None:
            wanted = {str(s) for s in keep_segment_ids}
            existing = {seg.id for seg in segments}
            unknown = wanted - existing
            if unknown:
                raise RescueDenied(("segment_not_in_preview",))
            segments = [seg for seg in segments if seg.id in wanted]
            if not segments:
                raise RescueDenied(("narrowing_left_no_context",))
        if allowed_categories is not None:
            wanted_cats = op.normalize_categories(allowed_categories)
            allowed_parent = set(preview.allowed_categories)
            if not wanted_cats <= allowed_parent:
                raise RescueDenied(("narrow_cannot_expand_categories",))
            kept, dropped = op.narrow_segments(
                segments, wanted_cats,
                allowed_sensitivity=preview.allowed_sensitivity)
            if not kept:
                raise RescueDenied(("narrowing_left_no_context",))
            segments = list(kept)
        new_preview = self._build_preview(
            blocker=preview.blocker,
            destination=preview.destination,
            segments=tuple(segments),
            payload_override=None,
            extra=dict(preview.extra),
            file_hashes=dict(preview.file_hashes),
            file_paths=tuple(preview.file_paths),
            max_cost_usd=preview.max_cost_usd,
            project=preview.project,
            purpose=preview.purpose,
            credential_id=preview.credential_id,
            storage=preview.storage,
            retention=preview.retention,
            now=self._now(now),
            narrowed_from=preview.preview_id,
        )
        return new_preview

    def decline(
        self, preview: RescuePreview | str, *, now: float | None = None,
    ) -> ScopedRescueOutcome:
        preview = self._get_preview(preview)
        with self._lock:
            preview.status = "declined"
            for consent in self._consents.values():
                if consent.preview_id == preview.preview_id:
                    consent.revoked = True
        self._record("declined", preview_id=preview.preview_id,
                     payload_hash=preview.payload_hash,
                     bytes_transferred=0)
        return ScopedRescueOutcome(
            status="declined",
            provider=preview.destination.provider,
            endpoint=preview.destination.endpoint,
            bytes_transferred=0,
            max_cost_usd=preview.max_cost_usd,
            reason="user_declined",
            preview_id=preview.preview_id,
            hosted_egress_attempted=False,
        )

    def try_another_local(
        self,
        model: str,
        *,
        destination: Any | None = None,
        runner: Callable[[str, Any | None], Any] | None = None,
        preview: RescuePreview | str | None = None,
        now: float | None = None,
    ) -> LocalRetryResult:
        """Try another local model instead of consulting a hosted provider.

        This path never invokes hosted transport; a hosted-looking destination
        is refused.  A successful local retry resolves the pending preview.
        """
        op = _op()
        model_name = str(model or "").strip()
        if not model_name:
            raise RescueDenied(("local_model_required",))
        dest = None
        if destination is not None:
            dest = _coerce_destination(destination)
            if not dest.is_local_endpoint():
                self._record("local_retry_denied",
                             reasons=["local_destination_required"])
                raise RescueDenied(("local_destination_required",))
        dest_dict = dest.to_dict() if dest is not None else None
        executed = False
        success: bool | None = None
        output = None
        reason = ""
        if runner is not None:
            executed = True
            try:
                raw = runner(model_name, dest)
            except Exception as exc:
                success = False
                reason = "runner_error:" + type(exc).__name__
            else:
                if isinstance(raw, Mapping):
                    success = bool(raw.get("success", False))
                    output = raw.get("output", raw.get("text"))
                    reason = str(raw.get("reason") or "")
                elif raw is None:
                    success = True
                else:
                    success = bool(raw)
                    output = raw if isinstance(raw, str) else None
        if preview is not None:
            pv = self._get_preview(preview)
            if success:
                with self._lock:
                    pv.status = "resolved_locally"
                    for consent in self._consents.values():
                        if consent.preview_id == pv.preview_id:
                            consent.revoked = True
        self._record(
            "local_retry", model=model_name,
            destination=dest_dict, executed=executed, success=success,
            hosted_egress_bytes=0,
            preview_id=(preview.preview_id if isinstance(preview, RescuePreview)
                        else (preview if isinstance(preview, str) else "")),
        )
        return LocalRetryResult(
            model=model_name, destination=dest_dict, executed=executed,
            success=success, output=output, reason=reason,
            hosted_egress_bytes=0)

    def authorize(
        self,
        preview: RescuePreview | str,
        *,
        nonce: str | None = None,
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> ScopedConsent:
        """Issue a single-use consent bound to the exact preview binding."""
        op = _op()
        now = self._now(now)
        preview = self._get_preview(preview)
        if preview.status != "pending":
            raise RescueConsentError((f"preview_{preview.status}",))
        if preview.expires_at and now >= preview.expires_at:
            raise RescueConsentError(("preview_expired",))
        # Re-check current policy (local-only can never be overridden).
        decision = self.gate.evaluate(preview.request)
        if not decision.allowed:
            self._record("authorize_denied",
                         reasons=list(decision.reasons),
                         preview_id=preview.preview_id)
            raise RescueDenied(decision.reasons)
        if not self.policy.allows_provider(preview.destination.provider):
            raise RescueDenied(("provider_not_allowed",))
        if preview.max_cost_usd > 0:
            _validate_max_cost(preview.max_cost_usd,
                               ceiling=self.policy.max_cost_usd)
        nonce_value = str(nonce or secrets.token_hex(16)).strip()
        if not nonce_value:
            raise RescueConsentError(("nonce_missing",))
        if ttl_s is not None:
            expires_at = now + max(1.0, float(ttl_s))
            if preview.expires_at:
                expires_at = min(expires_at, float(preview.expires_at))
        else:
            expires_at = float(preview.expires_at or (now + 300.0))
        if expires_at <= now:
            raise RescueConsentError(("consent_expired",))
        with self._lock:
            if nonce_value in self._consents:
                raise RescueConsentError(("nonce_reused",))
            dest = preview.destination
            consent = ScopedConsent(
                nonce=nonce_value,
                preview_id=preview.preview_id,
                payload_hash=preview.payload_hash,
                route_hash=preview.route_hash,
                provider=dest.provider,
                endpoint=dest.endpoint,
                endpoint_normalized=dest.normalized_endpoint(),
                upstream=dest.upstream,
                transport=dest.transport,
                model=dest.model,
                destination_fingerprint=dest.fingerprint(),
                max_cost_usd=float(preview.max_cost_usd),
                allowed_categories=tuple(preview.allowed_categories),
                file_hashes=dict(preview.file_hashes),
                file_paths=tuple(preview.file_paths),
                issued_at=now,
                expires_at=expires_at,
                max_uses=1,
            )
            self._consents[nonce_value] = consent
        self._record(
            "authorized",
            preview_id=preview.preview_id,
            nonce=nonce_value,
            payload_hash=consent.payload_hash,
            route_hash=consent.route_hash,
            provider=consent.provider,
            max_cost_usd=consent.max_cost_usd,
            expires_at=consent.expires_at,
            max_uses=1,
        )
        return consent

    def revoke(self, consent: ScopedConsent | str) -> bool:
        nonce = consent.nonce if isinstance(consent, ScopedConsent) else str(
            consent or "")
        with self._lock:
            cv = self._consents.get(nonce)
            if cv is None:
                return False
            cv.revoked = True
        self._record("consent_revoked", nonce=nonce)
        return True

    def _get_preview(self, preview: RescuePreview | str) -> RescuePreview:
        if isinstance(preview, RescuePreview):
            stored = self._previews.get(preview.preview_id)
            if stored is not None:
                return stored
            return preview
        stored = self._previews.get(str(preview))
        if stored is None:
            raise RescueDenied(("unknown_preview",))
        return stored

    def _check_files(
        self, baseline: Mapping[str, str], paths: Iterable[str],
        current_files: Mapping[str, Any] | Iterable[str | Path] | None,
    ) -> bool:
        if current_files is not None:
            current, _ = _normalize_file_sources(current_files)
            return dict(current) == dict(baseline)
        paths_tuple = tuple(paths or ())
        if paths_tuple:
            try:
                current = snapshot_files(paths_tuple)
            except OSError:
                return False
            return current == dict(baseline)
        if baseline:
            raise RescueStaleError(("current_files_required",))
        return True

    def dispatch(
        self,
        consent: ScopedConsent | str,
        *,
        payload: Any = None,
        payload_bytes: bytes | None = None,
        destination: Any | None = None,
        max_cost_usd: float | None = None,
        current_files: Mapping[str, Any] | Iterable[str | Path] | None = None,
        now: float | None = None,
        timeout: float = 10.0,
    ) -> ScopedRescueOutcome:
        """Redeem one-use consent and send the exact approved payload once."""
        op = _op()
        now = self._now(now)
        with self._lock:
            if isinstance(consent, str):
                cv = self._consents.get(consent)
            else:
                cv = self._consents.get(getattr(consent, "nonce", ""))
            if cv is None:
                self._record("dispatch_denied",
                             reasons=["unknown_consent"])
                raise RescueConsentError(("unknown_consent",))
            if cv.revoked:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["consent_revoked"])
                raise RescueConsentError(("consent_revoked",))
            if cv.expires_at <= now:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["consent_expired"])
                raise RescueConsentError(("consent_expired",))
            if cv.used or cv.uses >= cv.max_uses:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["consent_replayed"])
                raise RescueConsentError(("consent_replayed",))
            preview = self._previews.get(cv.preview_id)
            if preview is None:
                raise RescueConsentError(("unknown_preview",))
            if preview.status != "pending":
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=[f"preview_{preview.status}"])
                raise RescueConsentError((f"preview_{preview.status}",))
            if not self.policy.allows_hosted:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["local_only"])
                raise RescueDenied(("local_only", "policy_local_only"))
            dest = (preview.destination if destination is None
                    else _coerce_destination(destination))
            if dest.is_local_endpoint():
                raise RescueDenied(("hosted_destination_required",))
            if not self.policy.allows_provider(dest.provider):
                raise RescueDenied(("provider_not_allowed",))
            if (dest.fingerprint() != cv.destination_fingerprint
                    or dest.normalized_endpoint() != cv.endpoint_normalized
                    or dest.provider.lower() != cv.provider.lower()
                    or dest.upstream != cv.upstream
                    or dest.model != cv.model):
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["destination_changed", "route_changed"])
                raise RescueConsentError(("destination_changed",
                                          "route_changed"))
            route_request = _dataclass_replace(
                preview.request, destination=dest)
            if route_request.route_hash() != cv.route_hash:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["route_changed"])
                raise RescueConsentError(("route_changed",))
            requested_cost = (cv.max_cost_usd if max_cost_usd is None
                              else max_cost_usd)
            if not _cost_equal(requested_cost, cv.max_cost_usd):
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["max_cost_mismatch"])
                raise RescueConsentError(("max_cost_mismatch",))
            _validate_max_cost(requested_cost,
                               ceiling=self.policy.max_cost_usd)
            if payload is not None and payload_bytes is not None:
                raise RescueError(("ambiguous_payload",))
            if payload_bytes is not None:
                if not isinstance(payload_bytes, (bytes, bytearray)):
                    raise RescueError(("invalid_payload_bytes",))
                data = bytes(payload_bytes)
                payload_hash = _sha256_bytes(data)
                payload_obj = preview.payload
            elif payload is not None:
                data = op.serialize_payload(payload)
                payload_hash = _sha256_bytes(data)
                payload_obj = payload
            else:
                data = preview.payload_bytes
                payload_hash = preview.payload_hash
                payload_obj = preview.payload
            if payload_hash != cv.payload_hash:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["payload_hash_mismatch",
                                      "narrowed_vs_full_drift"])
                raise RescueConsentError((
                    "payload_hash_mismatch", "narrowed_vs_full_drift",
                    "consent_content_mismatch"))
            try:
                files_ok = self._check_files(
                    cv.file_hashes, cv.file_paths, current_files)
            except RescueStaleError as exc:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=list(exc.reasons), stale=True)
                raise
            if not files_ok:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["files_changed",
                                      "source_revision_changed"])
                raise RescueConsentError(("files_changed",
                                          "source_revision_changed"))
            if self.offline:
                self._record("offline_fallback", nonce=cv.nonce,
                             preview_id=preview.preview_id,
                             bytes_transferred=0)
                return ScopedRescueOutcome(
                    status="offline_fallback",
                    provider=dest.provider,
                    endpoint=dest.endpoint,
                    bytes_transferred=0,
                    max_cost_usd=cv.max_cost_usd,
                    reason="offline:no_hosted_egress",
                    nonce=cv.nonce,
                    preview_id=preview.preview_id,
                    hosted_egress_attempted=False,
                )
            try:
                quote = self.gate.quote(route_request, payload_obj, now=now)
            except Exception as exc:
                reasons = tuple(getattr(exc, "reasons", ()) or (
                    type(exc).__name__,))
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=list(reasons))
                raise RescueDenied(reasons) from exc
            if quote.content_hash != cv.payload_hash:
                raise RescueConsentError(("payload_hash_mismatch",))
            if quote.route_hash != cv.route_hash:
                raise RescueConsentError(("route_changed",))
            gate_grant = self.gate.consent(
                quote,
                ttl_s=max(1.0, cv.expires_at - now),
                max_uses=1,
                approved_by="scoped-rescue",
                now=now,
            )
            # Consume the nonce before any egress so concurrent replay fails.
            cv.used = True
            cv.uses += 1
            cv.used_at = now
            envelope = ConsultationEnvelope(
                consent=cv,
                preview=preview,
                destination=dest,
                request=route_request,
                payload=payload_obj,
                payload_bytes=data,
                payload_hash=cv.payload_hash,
                route_hash=cv.route_hash,
                quote=quote,
                gate_consent=gate_grant,
                max_cost_usd=cv.max_cost_usd,
            )
            self.egress_calls += 1
        # Network/transport call runs outside the session lock.
        try:
            if self.transport is not None:
                raw = self.transport(envelope)
            else:
                sent = self.gate.send(
                    quote, payload_obj, request=route_request,
                    url=dest.endpoint, consent=gate_grant,
                    timeout=timeout, now=now)
                raw = {
                    "status_code": sent.status_code,
                    "body": sent.body,
                    "bytes_sent": sent.bytes_sent,
                }
        except OfflineUnavailable as exc:
            self._record("offline_fallback", nonce=cv.nonce,
                         preview_id=preview.preview_id,
                         bytes_transferred=0, reason="offline_unavailable")
            return ScopedRescueOutcome(
                status="offline_fallback",
                provider=dest.provider,
                endpoint=dest.endpoint,
                bytes_transferred=0,
                max_cost_usd=cv.max_cost_usd,
                reason="offline_unavailable",
                nonce=cv.nonce,
                preview_id=preview.preview_id,
                hosted_egress_attempted=True,
            )
        except Exception as exc:
            reasons = tuple(getattr(exc, "reasons", ()) or (
                type(exc).__name__,))
            offline = any("send_failed" in r or "offline" in r.lower()
                          for r in reasons)
            status = "offline_fallback" if offline else "consultation_failed"
            self._record(status, nonce=cv.nonce,
                         preview_id=preview.preview_id,
                         reasons=list(reasons), bytes_transferred=0)
            return ScopedRescueOutcome(
                status=status,
                provider=dest.provider,
                endpoint=dest.endpoint,
                bytes_transferred=0,
                max_cost_usd=cv.max_cost_usd,
                reason=",".join(reasons) or type(exc).__name__,
                nonce=cv.nonce,
                preview_id=preview.preview_id,
                hosted_egress_attempted=True,
            )
        return self._finish_consultation(
            cv, preview, dest, envelope, raw, data, now)

    def _finish_consultation(
        self, cv: ScopedConsent, preview: RescuePreview, dest: Any,
        envelope: ConsultationEnvelope, raw: Any, data: bytes, now: float,
    ) -> ScopedRescueOutcome:
        bytes_sent = len(data)
        if isinstance(raw, Mapping) and (
                raw.get("offline") or raw.get("status") == "offline"):
            self._record("offline_fallback", nonce=cv.nonce,
                         preview_id=preview.preview_id,
                         bytes_transferred=0)
            return ScopedRescueOutcome(
                status="offline_fallback",
                provider=dest.provider,
                endpoint=dest.endpoint,
                bytes_transferred=0,
                max_cost_usd=cv.max_cost_usd,
                reason=str(raw.get("reason") or "offline"),
                nonce=cv.nonce,
                preview_id=preview.preview_id,
                hosted_egress_attempted=True,
            )
        result: dict = {}
        if isinstance(raw, Mapping):
            result = dict(raw)
            if "body" in result and "advice" not in result and \
                    "text" not in result:
                body = result.get("body")
                if isinstance(body, (bytes, bytearray)):
                    text_body = bytes(body).decode("utf-8", "replace")
                else:
                    text_body = str(body or "")
                try:
                    parsed = json.loads(text_body) if text_body else {}
                except ValueError:
                    parsed = {"advice": text_body}
                if isinstance(parsed, Mapping):
                    result.update(dict(parsed))
                else:
                    result.setdefault("advice", text_body)
            status_code = int(result.get("status_code") or 0)
            if status_code and status_code >= 400:
                self._record("consultation_failed", nonce=cv.nonce,
                             preview_id=preview.preview_id,
                             status_code=status_code,
                             bytes_transferred=bytes_sent)
                return ScopedRescueOutcome(
                    status="consultation_failed",
                    provider=dest.provider,
                    endpoint=dest.endpoint,
                    bytes_transferred=bytes_sent,
                    cost_usd=0.0,
                    max_cost_usd=cv.max_cost_usd,
                    reason=f"http_{status_code}",
                    nonce=cv.nonce,
                    preview_id=preview.preview_id,
                    hosted_egress_attempted=True,
                )
            if result.get("error"):
                self._record("consultation_failed", nonce=cv.nonce,
                             preview_id=preview.preview_id,
                             bytes_transferred=bytes_sent)
                return ScopedRescueOutcome(
                    status="consultation_failed",
                    provider=dest.provider,
                    endpoint=dest.endpoint,
                    bytes_transferred=bytes_sent,
                    cost_usd=0.0,
                    max_cost_usd=cv.max_cost_usd,
                    reason=str(result.get("error"))[:200],
                    nonce=cv.nonce,
                    preview_id=preview.preview_id,
                    hosted_egress_attempted=True,
                )
            advice_text = str(result.get(
                "advice", result.get("text", result.get("content", ""))))
            raw_cost = result.get(
                "cost_usd", result.get("cost", result.get("usage_cost", 0.0)))
        elif isinstance(raw, str):
            advice_text = raw
            raw_cost = 0.0
        else:
            advice_text = str(raw or "")
            raw_cost = 0.0
        try:
            cost_usd = float(_cost_decimal(raw_cost or 0.0))
        except ValueError:
            cost_usd = 0.0
        self.egress_bytes += bytes_sent
        self.egress_cost_usd += cost_usd
        if not _cost_equal(cost_usd, cv.max_cost_usd) and \
                _cost_decimal(cost_usd) > _cost_decimal(cv.max_cost_usd):
            self._record("cost_bound_exceeded", nonce=cv.nonce,
                         preview_id=preview.preview_id,
                         cost_usd=cost_usd,
                         max_cost_usd=cv.max_cost_usd,
                         bytes_transferred=bytes_sent)
            return ScopedRescueOutcome(
                status="cost_bound_exceeded",
                provider=dest.provider,
                endpoint=dest.endpoint,
                bytes_transferred=bytes_sent,
                cost_usd=cost_usd,
                max_cost_usd=cv.max_cost_usd,
                reason="reported_cost_exceeds_max_bound",
                nonce=cv.nonce,
                preview_id=preview.preview_id,
                hosted_egress_attempted=True,
            )
        revision = _sha256_bytes(_op().serialize_payload(cv.file_hashes))
        advice = RescueAdvice(
            consultation_id=secrets.token_hex(8),
            nonce=cv.nonce,
            preview_id=preview.preview_id,
            text=advice_text,
            provider=dest.provider,
            endpoint=dest.endpoint,
            model=dest.model,
            route_hash=cv.route_hash,
            payload_hash=cv.payload_hash,
            destination_fingerprint=cv.destination_fingerprint,
            file_hashes=dict(cv.file_hashes),
            file_paths=tuple(cv.file_paths),
            max_cost_usd=cv.max_cost_usd,
            cost_usd=cost_usd,
            created_at=now,
            baseline_revision=revision,
            requires_local_verification=True,
        )
        with self._lock:
            self._advices[advice.consultation_id] = advice
        self._record("consulted", nonce=cv.nonce,
                     preview_id=preview.preview_id,
                     consultation_id=advice.consultation_id,
                     provider=dest.provider,
                     cost_usd=cost_usd, max_cost_usd=cv.max_cost_usd,
                     bytes_transferred=bytes_sent,
                     payload_hash=cv.payload_hash)
        return ScopedRescueOutcome(
            status="consulted",
            provider=dest.provider,
            endpoint=dest.endpoint,
            bytes_transferred=bytes_sent,
            cost_usd=cost_usd,
            max_cost_usd=cv.max_cost_usd,
            advice=advice,
            reason="",
            nonce=cv.nonce,
            preview_id=preview.preview_id,
            hosted_egress_attempted=True,
            requires_local_verification=True,
        )

    def apply(
        self,
        advice_or_outcome: RescueAdvice | ScopedRescueOutcome,
        *,
        current_files: Mapping[str, Any] | Iterable[str | Path] | None = None,
        local_apply: Callable[[RescueAdvice], Any] | None = None,
        local_verifier: Callable[[RescueAdvice], Any] | None = None,
        now: float | None = None,
    ) -> LocalApplicationResult:
        """Return to local application and independent local verification.

        Hosted advice is untrusted input: it is refused when source files
        changed after the consultation, and it is never applied or marked
        complete without explicit local apply + independent verifier callbacks.
        """
        if isinstance(advice_or_outcome, ScopedRescueOutcome):
            outcome = advice_or_outcome
            if outcome.status != "consulted" or outcome.advice is None:
                return LocalApplicationResult(
                    status="refused", applied=False, verified=False,
                    success=False, reason="no_consulted_advice")
            advice = outcome.advice
        elif isinstance(advice_or_outcome, RescueAdvice):
            advice = advice_or_outcome
        else:
            raise RescueError(("invalid_advice",))
        stored = self._advices.get(advice.consultation_id)
        if stored is None or stored.nonce != advice.nonce or \
                stored.payload_hash != advice.payload_hash:
            raise RescueError(("unknown_advice",))
        try:
            files_ok = self._check_files(
                advice.file_hashes, advice.file_paths, current_files)
        except RescueStaleError as exc:
            self._record("stale_advice_refused",
                         consultation_id=advice.consultation_id,
                         reasons=list(exc.reasons))
            raise
        if not files_ok:
            self._record("stale_advice_refused",
                         consultation_id=advice.consultation_id,
                         reasons=["files_changed_after_consultation",
                                  "stale_advice"])
            raise RescueStaleError(("files_changed_after_consultation",
                                    "stale_advice"))
        if not callable(local_apply):
            raise RescueError(
                ("local_apply_required",),
                detail="hosted rescue advice cannot be applied without local application")
        if not callable(local_verifier):
            raise RescueError(
                ("local_verification_required",),
                detail="independent local verification is required")
        try:
            apply_result = local_apply(advice)
        except Exception as exc:
            self._record("local_apply_failed",
                         consultation_id=advice.consultation_id,
                         error_type=type(exc).__name__)
            return LocalApplicationResult(
                status="apply_failed", applied=False, verified=False,
                success=False, reason="local_apply_failed:" + type(exc).__name__)
        if apply_result is False:
            self._record("local_apply_failed",
                         consultation_id=advice.consultation_id,
                         error_type="explicit_false")
            return LocalApplicationResult(
                status="apply_failed", applied=False, verified=False,
                success=False, reason="local_apply_returned_false",
                apply_result=apply_result)
        self._record("local_applied", consultation_id=advice.consultation_id,
                     baseline_revision=advice.baseline_revision)
        verified = False
        evidence = None
        try:
            raw_verify = local_verifier(advice)
            if isinstance(raw_verify, Mapping):
                verified = bool(raw_verify.get(
                    "passed", raw_verify.get(
                        "verified", raw_verify.get("ok", False))))
                evidence = raw_verify.get("evidence", raw_verify)
            elif isinstance(raw_verify, tuple) and raw_verify:
                verified = bool(raw_verify[0])
                evidence = raw_verify[1] if len(raw_verify) > 1 else None
            else:
                verified = bool(raw_verify)
                evidence = raw_verify
        except Exception as exc:
            verified = False
            evidence = "local_verifier_error:" + type(exc).__name__
        status = "verified" if verified else "verification_failed"
        self._record(
            "local_verified" if verified else "local_verification_failed",
            consultation_id=advice.consultation_id,
            baseline_revision=advice.baseline_revision)
        return LocalApplicationResult(
            status=status,
            applied=True,
            verified=verified,
            success=verified,
            reason="" if verified else "local_verification_failed",
            evidence=evidence,
            apply_result=apply_result,
        )


# ---------------------------------------------------------------------------
# Matched offline/simulated comparison (local-only vs hosted-only vs hybrid)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ComparisonRow:
    task_id: str
    mode: str
    success: bool
    cost_usd: float
    corrections: int
    bytes_transferred: int
    label: str = OFFLINE_COMPARISON_LABEL

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "mode": self.mode,
            "success": bool(self.success),
            "cost_usd": round(float(self.cost_usd), 6),
            "corrections": int(self.corrections),
            "bytes_transferred": int(self.bytes_transferred),
            "label": self.label,
        }


def _format_comparison_table(rows: Iterable[ComparisonRow]) -> str:
    lines = [
        f"### {OFFLINE_COMPARISON_LABEL}",
        "",
        "| task | mode | success | cost_usd | corrections | bytes_transferred |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| {row.task_id} | {row.mode} | "
            f"{'yes' if row.success else 'no'} | "
            f"{row.cost_usd:.4f} | {row.corrections} | "
            f"{row.bytes_transferred} |")
    return "\n".join(lines)


def run_matched_offline_comparison(
    scenarios: Iterable[Mapping[str, Any]],
    *,
    policy: RescuePolicy | str = "balanced",
    outbound_policy: Any,
    destination: Any,
    max_cost_usd: float = DEFAULT_SCOPED_RESCUE_MAX_COST_USD,
    allowed_providers: Iterable[str] = (),
    transport: Callable[[ConsultationEnvelope], Any] | None = None,
) -> dict:
    """Run identical scripted tasks under three clearly labeled offline modes.

    This is an OFFLINE/SIMULATED comparison harness: scripted local/hosted
    outcomes are supplied per task, while the hybrid condition exercises the
    real preview -> consent -> single-use dispatch -> local application and
    independent verification contract.  No live provider is contacted unless
    a caller explicitly supplies ``transport``.
    """
    rows: list[ComparisonRow] = []
    for raw_scenario in scenarios:
        scenario = dict(raw_scenario)
        task_id = str(scenario.get("id") or scenario.get("task_id") or "task")
        local = dict(scenario.get("local") or {})
        hosted = dict(scenario.get("hosted") or {})
        segments = scenario.get("segments")
        if segments is None and scenario.get("prompt"):
            segments = str(scenario.get("prompt"))
        files = scenario.get("files")
        extra = scenario.get("extra") or {}
        task_max_cost = scenario.get("max_cost_usd", max_cost_usd)
        task_destination = scenario.get("destination", destination)
        local_model = str(scenario.get("local_model") or "local-model")
        local_success = bool(local.get("success", False))
        local_corrections = int(local.get("corrections", 0) or 0)
        local_cost = float(local.get("cost_usd", 0.0) or 0.0)
        local_bytes = int(local.get("bytes_transferred", 0) or 0)
        hosted_corrections = int(hosted.get("corrections", 0) or 0)
        hosted_cost = float(hosted.get("cost_usd", 0.0) or 0.0)
        advice_text = str(hosted.get("advice", "hosted advice text"))
        hosted_success = bool(hosted.get("verified_success",
                                         hosted.get("success", True)))
        hosted_only_bytes = int(hosted.get("bytes_transferred", 0) or 0)
        rows.append(ComparisonRow(
            task_id=task_id, mode="local_only", success=local_success,
            cost_usd=local_cost, corrections=local_corrections,
            bytes_transferred=local_bytes))

        captured: dict[str, Any] = {}

        def _scenario_transport(envelope, _hosted=hosted,
                                _captured=captured):
            _captured["envelope"] = envelope
            return {
                "advice": _hosted.get("advice", "hosted advice text"),
                "cost_usd": float(_hosted.get("cost_usd", 0.0) or 0.0),
            }

        session = ScopedRescueSession(
            policy,
            outbound_policy,
            allowed_providers=tuple(allowed_providers),
            max_cost_usd=max_cost_usd,
            transport=(transport if transport is not None
                       else _scenario_transport),
        )
        if local_success:
            rows.append(ComparisonRow(
                task_id=task_id, mode="hybrid", success=True,
                cost_usd=local_cost, corrections=local_corrections,
                bytes_transferred=local_bytes))
            hybrid_bytes = local_bytes
        else:
            try:
                preview = session.preview(
                    RescueBlocker(
                        reason=str(scenario.get("blocker_reason")
                                   or "local_model_blocked"),
                        local_model=local_model,
                        evidence="offline_simulated_local_failure"),
                    destination=task_destination,
                    segments=segments,
                    extra=extra,
                    files=files,
                    max_cost_usd=task_max_cost,
                    project=str(scenario.get("project") or ""),
                )
                consent = session.authorize(preview)
                outcome = session.dispatch(consent)
                if outcome.status != "consulted":
                    rows.append(ComparisonRow(
                        task_id=task_id, mode="hybrid", success=False,
                        cost_usd=float(outcome.cost_usd or 0.0),
                        corrections=local_corrections + 1,
                        bytes_transferred=int(outcome.bytes_transferred)))
                    hybrid_bytes = int(outcome.bytes_transferred)
                else:
                    def _apply(_advice):
                        return {"applied": True}

                    def _verify(_advice, _scenario=scenario):
                        return {
                            "passed": bool(_scenario.get(
                                "hybrid_verifies", True)),
                            "evidence": "offline_simulated_local_verification",
                        }

                    applied = session.apply(
                        outcome, local_apply=_apply, local_verifier=_verify)
                    if applied.success:
                        hybrid_success = True
                        hybrid_corrections = int(
                            scenario.get("hybrid_corrections",
                                         hosted_corrections))
                    else:
                        hybrid_success = False
                        hybrid_corrections = local_corrections + hosted_corrections + 1
                    rows.append(ComparisonRow(
                        task_id=task_id, mode="hybrid",
                        success=hybrid_success,
                        cost_usd=float(outcome.cost_usd),
                        corrections=hybrid_corrections,
                        bytes_transferred=int(outcome.bytes_transferred)))
                    hybrid_bytes = int(outcome.bytes_transferred)
            except RescueError:
                rows.append(ComparisonRow(
                    task_id=task_id, mode="hybrid", success=False,
                    cost_usd=0.0, corrections=local_corrections,
                    bytes_transferred=0))
                hybrid_bytes = 0
        # Hosted-only baseline: sent the same task context directly; byte
        # count defaults to the canonical context size used by the hybrid
        # preview when not explicitly supplied by the scenario.
        if not hosted_only_bytes:
            envelope = captured.get("envelope")
            if envelope is not None:
                hosted_only_bytes = len(envelope.payload_bytes)
            else:
                try:
                    op = _op()
                    tmp = session.preview(
                        RescueBlocker(reason="hosted_only_baseline",
                                      local_model=local_model),
                        destination=task_destination, segments=segments,
                        extra=extra, files=files,
                        max_cost_usd=task_max_cost,
                        project=str(scenario.get("project") or ""))
                    hosted_only_bytes = len(tmp.payload_bytes)
                except RescueError:
                    hosted_only_bytes = 0
        rows.append(ComparisonRow(
            task_id=task_id, mode="hosted_only",
            success=hosted_success, cost_usd=hosted_cost,
            corrections=hosted_corrections,
            bytes_transferred=hosted_only_bytes))
    ordered_modes = {"local_only": 0, "hosted_only": 1, "hybrid": 2}
    rows.sort(key=lambda r: (r.task_id, ordered_modes.get(r.mode, 9)))
    return {
        "label": OFFLINE_COMPARISON_LABEL,
        "evidence_kind": "offline_simulated",
        "live": False,
        "rows": rows,
        "table": _format_comparison_table(rows),
    }


__all__ = [
    "DEFAULT_ROUTER_MODEL",
    "DEFAULT_ROUTER_THRESHOLD",
    "SEMANTIC_CHAT_ROUTES",
    "resolve_semantic_config",
    "semantic_chat_route",
    "semantic_specialty_route",
    "routing_snapshot",
    "last_routing",
    "RESCUE_POLICIES",
    "DEFAULT_SCOPED_RESCUE_MAX_COST_USD",
    "OFFLINE_COMPARISON_LABEL",
    "RescueError",
    "RescueDenied",
    "RescueConsentError",
    "RescueStaleError",
    "OfflineUnavailable",
    "RescuePolicy",
    "RescueBlocker",
    "RescuePreview",
    "ScopedConsent",
    "ConsultationEnvelope",
    "RescueAdvice",
    "ScopedRescueOutcome",
    "LocalRetryResult",
    "LocalApplicationResult",
    "ScopedRescueSession",
    "ComparisonRow",
    "snapshot_files",
    "run_matched_offline_comparison",
]
