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

import base64
import contextlib
import errno
import hashlib
import json
import math
import os
import re
import secrets
import tempfile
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


_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----.*?"
    r"(?:-----END [A-Z0-9 _-]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_SECRET_VALUE_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]{8,}"
    r"|github_pat_[A-Za-z0-9_]{8,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{12,}"
    r"|xox[baprs]-[A-Za-z0-9-]{8,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/-]{8,}={0,2})")
_GLOB_META_RE = re.compile(r"[*?\[\]]")
_SAFE_FILE_META_KEYS: tuple[str, ...] = ("id", "path", "name", "kind")


def _redact_secret_text(value: Any) -> str:
    text = str(value or "")
    text = _PEM_PRIVATE_KEY_RE.sub("[REDACTED]", text)
    return _SECRET_VALUE_RE.sub("[REDACTED]", text)


def _workspace_root(root: str | Path | None) -> Path:
    if root is None:
        raise RescueDenied(("workspace_root_required",))
    try:
        return Path(root).expanduser().resolve()
    except OSError as exc:
        raise RescueDenied(("invalid_workspace_root",)) from exc


def _contained_path(
    root: str | Path, raw: Any, *,
    allow_absolute: bool = False,
    must_exist: bool = False,
) -> Path:
    """Resolve a caller path and require it to stay inside the workspace root.

    Absolute paths, ``..`` traversal and symlink escapes are refused unless the
    resolved target remains inside ``root`` (and ``allow_absolute`` is true for
    internal callers only).
    """
    root_p = _workspace_root(root)
    raw_s = str(raw or "").strip()
    if not raw_s or "\x00" in raw_s:
        raise RescueDenied(("invalid_path",))
    p = Path(raw_s)
    if p.is_absolute() and not allow_absolute:
        raise RescueDenied(("path_outside_workspace",
                            "absolute_path_not_allowed"))
    candidate = p if p.is_absolute() else (root_p / p)
    try:
        resolved = candidate.resolve(strict=must_exist)
    except FileNotFoundError as exc:
        raise RescueDenied(("file_not_found",)) from exc
    except OSError as exc:
        raise RescueDenied(("invalid_path",)) from exc
    if resolved != root_p and root_p not in resolved.parents:
        raise RescueDenied(("path_outside_workspace",))
    return resolved


def _contained_relative(root: str | Path, raw: Any) -> str:
    root_p = _workspace_root(root)
    resolved = _contained_path(root_p, raw)
    try:
        return resolved.relative_to(root_p).as_posix()
    except ValueError as exc:
        raise RescueDenied(("path_outside_workspace",)) from exc


def _validate_state_dir(
    workspace_root: str | Path, state_dir: Path,
) -> Path:
    """Validate durable state directory containment and reject symlinks."""
    base = _workspace_root(workspace_root)
    state_dir_p = Path(state_dir)
    if not state_dir_p.is_absolute():
        state_dir_p = base / state_dir_p
    try:
        rel = state_dir_p.relative_to(base)
    except ValueError as exc:
        raise RescueDenied(("state_path_outside_workspace",)) from exc
    if not rel.parts or any(part == ".." for part in rel.parts):
        raise RescueDenied(("state_path_outside_workspace",))
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise RescueDenied(("state_path_symlink_not_allowed",
                                "state_path_outside_workspace"))
        if cur.exists() and not cur.is_dir():
            raise RescueDenied(("invalid_state_dir",))
    try:
        resolved = state_dir_p.resolve(strict=False)
    except OSError as exc:
        raise RescueDenied(("invalid_state_dir",)) from exc
    if resolved == base or base not in resolved.parents:
        raise RescueDenied(("state_path_outside_workspace",))
    return resolved


def _validate_state_file(
    workspace_root: str | Path, state_dir: Path, target: Path,
) -> Path:
    """Validate a durable state/lock file under a contained state dir."""
    base = _workspace_root(workspace_root)
    state_dir_p = _validate_state_dir(workspace_root, state_dir)
    target_p = Path(target)
    if not target_p.is_absolute():
        target_p = state_dir_p / target_p
    try:
        rel = target_p.relative_to(state_dir_p)
    except ValueError as exc:
        raise RescueDenied(("state_path_outside_workspace",)) from exc
    if not rel.parts or any(part == ".." for part in rel.parts):
        raise RescueDenied(("state_path_outside_workspace",))
    cur = state_dir_p
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise RescueDenied(("state_path_symlink_not_allowed",
                                "state_path_outside_workspace"))
        if cur.exists() and not cur.is_dir():
            raise RescueDenied(("invalid_state_path",))
    leaf = state_dir_p / Path(*rel.parts)
    if leaf.is_symlink():
        raise RescueDenied(("state_path_symlink_not_allowed",
                            "state_path_outside_workspace"))
    if leaf.exists() and leaf.is_dir():
        raise RescueDenied(("invalid_state_path",))
    try:
        resolved = leaf.resolve(strict=False)
    except OSError as exc:
        raise RescueDenied(("invalid_state_path",)) from exc
    if state_dir_p not in resolved.parents or base not in resolved.parents:
        raise RescueDenied(("state_path_outside_workspace",))
    return resolved


def _filter_files_payload(files: Any, segments: Iterable[Any]) -> Any:
    """Reduce an extra ``files`` payload to the surviving segment content."""
    segs = list(segments or ())
    by_path: dict[str, Any] = {}
    by_id: dict[str, Any] = {}
    for seg in segs:
        by_id[str(seg.id)] = seg
        paths = tuple(getattr(seg.label, "paths", ()) or ())
        for p in paths:
            by_path[str(p)] = seg
        if isinstance(seg.id, str) and seg.id.startswith("file:"):
            by_path.setdefault(seg.id[5:], seg)

    def _match(entry: Any):
        if isinstance(entry, Mapping):
            for key in ("path", "name", "id"):
                raw = str(entry.get(key) or "")
                if raw:
                    if raw in by_id:
                        return by_id[raw]
                    if raw in by_path:
                        return by_path[raw]
                    if raw.startswith("file:") and raw in by_id:
                        return by_id[raw]
            return None
        raw = str(entry)
        if raw in by_id:
            return by_id[raw]
        if raw in by_path:
            return by_path[raw]
        return None

    if isinstance(files, Mapping):
        reduced: dict[str, Any] = {}
        for key, value in files.items():
            seg = _match(key)
            if seg is None:
                continue
            reduced[str(key)] = seg.text
        return reduced
    if isinstance(files, (list, tuple)):
        reduced_list: list[Any] = []
        for entry in files:
            seg = _match(entry)
            if seg is None:
                continue
            if isinstance(entry, Mapping):
                clean: dict[str, Any] = {}
                for key in _SAFE_FILE_META_KEYS:
                    val = entry.get(key)
                    if isinstance(val, str) and val:
                        clean[key] = val
                if "content" in entry and "text" not in entry:
                    clean["content"] = seg.text
                else:
                    clean["text"] = seg.text
                    if "content" in entry:
                        clean["content"] = seg.text
                reduced_list.append(clean)
            else:
                reduced_list.append(str(entry))
        return reduced_list
    return None


def _normalize_ws(text: str) -> str:
    return " ".join(str(text or "").split())


def _payload_contains_blocked_text(
    payload_bytes: bytes,
    blocked_texts: Iterable[str],
    kept_segments: Iterable[Any] = (),
) -> bool:
    """Inspect serialized bytes AND decoded JSON strings for dropped content."""
    op = _op()
    try:
        raw_text = payload_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return True
    decoded, truncated = op._extract_decoded_strings(raw_text)
    if truncated:
        return True
    texts = [raw_text, *decoded]
    normalized_texts = [_normalize_ws(chunk) for chunk in texts]
    kept_raw = [str(getattr(seg, "text", "") or "")
                for seg in (kept_segments or ())]
    kept_norm = [_normalize_ws(t) for t in kept_raw]
    for blocked in blocked_texts or ():
        body = str(blocked or "")
        if not body.strip():
            continue
        crlf_norm = body.replace("\r\n", "\n").replace("\r", "\n")
        candidates: list[str] = []
        for cand in (body, body.strip(), crlf_norm, crlf_norm.strip()):
            if cand and cand not in candidates:
                candidates.append(cand)
        for cand in candidates:
            if any(op._contains_token(chunk, cand) for chunk in texts):
                return True
        norm_body = _normalize_ws(body)
        if len(norm_body) >= 4 and not any(norm_body in kt for kt in kept_norm):
            if any(norm_body in nt for nt in normalized_texts):
                return True
        for line in crlf_norm.splitlines():
            stripped = line.strip()
            if len(stripped) < 4:
                continue
            if any(stripped in kt for kt in kept_raw):
                continue
            if any(op._contains_token(chunk, stripped) for chunk in texts):
                return True
            norm_line = _normalize_ws(stripped)
            if (len(norm_line) >= 4
                    and not any(norm_line in kt for kt in kept_norm)):
                if any(norm_line in nt for nt in normalized_texts):
                    return True
    return False


def _sanitize_extra(extra: Any, segments: Iterable[Any]) -> dict:
    """Strip reserved/leaky keys from caller extra payload fields."""
    if extra is None:
        return {}
    if not isinstance(extra, Mapping):
        raise RescueDenied(("invalid_payload_structure",))
    # Canonicalize the original mapping directly so duplicate-key evidence from
    # custom Mapping.items() and str-subclass key collisions are preserved
    # before reserved-field filtering.
    source = _canonicalize_json_value(extra)
    clean: dict[str, Any] = {}
    for key, value in source.items():
        if key == "messages":
            # Caller extra can never replace the narrowed messages list.
            continue
        if key == "files":
            reduced = _filter_files_payload(value, segments)
            if reduced not in (None, {}, []):
                clean["files"] = _canonicalize_json_value(reduced)
            continue
        clean[key] = value
    return clean


def _no_duplicate_keys_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate_json_key")
        out[key] = value
    return out


def _reject_json_constant(const: str) -> Any:
    raise ValueError("invalid_json_constant")


def _canonicalize_json_value(
    value: Any, *, max_depth: int = 128, max_nodes: int = 1_000_000,
    max_shared_nodes: int = 65_536,
    max_shared_chars: int = 16 * 1024 * 1024,
) -> Any:
    """Recursively normalize any Python value into a plain JSON value.

    Ancestor-container cycle detection allows valid shared-reference DAGs while
    rejecting true cycles. Shared-reference expansion is bounded so diamond
    DAGs and repeated large strings cannot amplify serialization work. All
    containers become exact built-in ``dict``/``list`` so serialization, wire
    inspection, and billing consume identical structures.
    """
    active: set[int] = set()
    seen_containers: dict[int, Any] = {}
    seen_strings: dict[int, Any] = {}
    nodes = 0
    shared_nodes = 0
    shared_chars = 0

    def _count_node(in_shared: bool) -> None:
        nonlocal nodes, shared_nodes
        nodes += 1
        if nodes > max_nodes:
            raise RescueDenied(("invalid_payload_structure",))
        if in_shared:
            shared_nodes += 1
            if shared_nodes > max_shared_nodes:
                raise RescueDenied(("invalid_payload_structure",))

    def _account_str(raw_obj: Any, s: str, in_shared: bool) -> None:
        nonlocal shared_chars
        if not s:
            return
        oid = id(raw_obj)
        previously_seen = oid in seen_strings
        if not previously_seen:
            seen_strings[oid] = raw_obj
        if in_shared or previously_seen:
            shared_chars += len(s)
            if shared_chars > max_shared_chars:
                raise RescueDenied(("invalid_payload_structure",))

    def _walk(val: Any, depth: int, in_shared: bool) -> Any:
        if val is None:
            _count_node(in_shared)
            return None
        if isinstance(val, bool):
            _count_node(in_shared)
            return bool(val)
        if isinstance(val, int):
            _count_node(in_shared)
            return val if type(val) is int else int.__int__(val)
        if isinstance(val, float):
            _count_node(in_shared)
            f = val if type(val) is float else float.__float__(val)
            if not math.isfinite(f):
                raise RescueDenied(("invalid_payload_json",))
            return f
        if isinstance(val, str):
            s = val if type(val) is str else str.__str__(val)
            _account_str(val, s, in_shared)
            _count_node(in_shared)
            try:
                s.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise RescueDenied(("invalid_payload_encoding",)) from exc
            return s
        if isinstance(val, Mapping):
            if depth >= max_depth:
                raise RescueDenied(("invalid_payload_structure",))
            oid = id(val)
            if oid in active:
                raise RescueDenied(("invalid_payload_structure",))
            child_shared = in_shared or (oid in seen_containers)
            seen_containers.setdefault(oid, val)
            _count_node(child_shared)
            active.add(oid)
            try:
                out: dict[str, Any] = {}
                for k, v in val.items():
                    if not isinstance(k, str):
                        raise RescueDenied(("invalid_payload_structure",))
                    ks = k if type(k) is str else str.__str__(k)
                    _account_str(k, ks, child_shared)
                    try:
                        ks.encode("utf-8")
                    except UnicodeEncodeError as exc:
                        raise RescueDenied(
                            ("invalid_payload_encoding",)) from exc
                    if ks in out:
                        raise RescueDenied(("duplicate_payload_json_key",))
                    out[ks] = _walk(v, depth + 1, child_shared)
                return out
            finally:
                active.remove(oid)
        if isinstance(val, (list, tuple)):
            if depth >= max_depth:
                raise RescueDenied(("invalid_payload_structure",))
            oid = id(val)
            if oid in active:
                raise RescueDenied(("invalid_payload_structure",))
            child_shared = in_shared or (oid in seen_containers)
            seen_containers.setdefault(oid, val)
            _count_node(child_shared)
            active.add(oid)
            try:
                return [_walk(item, depth + 1, child_shared) for item in val]
            finally:
                active.remove(oid)
        raise RescueDenied(("invalid_payload_structure",))

    try:
        try:
            return _walk(value, 0, False)
        except RecursionError as exc:
            raise RescueDenied(("invalid_payload_structure",)) from exc
    finally:
        seen_containers.clear()
        seen_strings.clear()


def _coerce_json_object_payload(payload_obj: Any) -> dict[str, Any]:
    """Strictly parse/validate any payload form into a canonical dict."""
    if isinstance(payload_obj, Mapping):
        return _canonicalize_json_value(payload_obj)
    if isinstance(payload_obj, (bytes, bytearray)):
        try:
            raw_text = bytes(payload_obj).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RescueDenied(("invalid_payload_encoding",)) from exc
    elif isinstance(payload_obj, str):
        try:
            payload_obj.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise RescueDenied(("invalid_payload_encoding",)) from exc
        raw_text = payload_obj
    else:
        raise RescueDenied(("payload_must_be_json_object",))
    try:
        parsed = json.loads(
            raw_text, object_pairs_hook=_no_duplicate_keys_hook,
            parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise RescueDenied(("invalid_payload_json",)) from exc
    except (TypeError, ValueError) as exc:
        if "duplicate_json_key" in str(exc):
            raise RescueDenied(("duplicate_payload_json_key",)) from exc
        raise RescueDenied(("invalid_payload_json",)) from exc
    if not isinstance(parsed, dict):
        raise RescueDenied(("payload_must_be_json_object",))
    return _canonicalize_json_value(parsed)


def _normalize_wire_payload(
    payload_obj: Any, dest: Any, *, max_output_tokens: int,
) -> tuple[dict[str, Any], int]:
    """Bind payload model/token/multiplicity fields to the priced destination."""
    effective_max_tokens = int(max_output_tokens or 0)
    payload_obj = _coerce_json_object_payload(payload_obj)

    dest_model = str(getattr(dest, "model", "") or "").strip()
    if "model" in payload_obj:
        raw_model = payload_obj["model"]
        if not isinstance(raw_model, str):
            raise RescueDenied(("invalid_payload_model",))
        req_model = raw_model.strip()
        if dest_model:
            if req_model != dest_model:
                raise RescueDenied(("payload_model_mismatch",))
        elif req_model:
            raise RescueDenied(("payload_model_mismatch",))
    if dest_model:
        payload_obj["model"] = dest_model

    count_values: list[tuple[str, Any]] = []
    for key in ("n", "best_of", "num_completions", "num_generations"):
        if key in payload_obj:
            count_values.append((key, payload_obj[key]))
    gen_cfg: dict[str, Any] | None = None
    if "generationConfig" in payload_obj:
        gen_cfg_raw = payload_obj["generationConfig"]
        if not isinstance(gen_cfg_raw, dict):
            raise RescueDenied(("invalid_generation_config",))
        gen_cfg = gen_cfg_raw
        if "candidateCount" in gen_cfg:
            count_values.append(("generationConfig.candidateCount",
                                 gen_cfg["candidateCount"]))
    for _label, raw_count in count_values:
        if (isinstance(raw_count, bool)
                or not isinstance(raw_count, int)
                or raw_count <= 0):
            raise RescueDenied(("invalid_completion_count",))
        if raw_count > 1:
            raise RescueDenied(("unsupported_multiple_completions",))

    policy_max_tokens = int(max_output_tokens or 0)
    present_top_keys: list[str] = []
    for tok_key in ("max_tokens", "max_completion_tokens",
                    "max_output_tokens"):
        if tok_key in payload_obj:
            present_top_keys.append(tok_key)
            raw_tok = payload_obj[tok_key]
            if isinstance(raw_tok, (bool, float)) or not isinstance(raw_tok, int):
                raise RescueDenied(("invalid_max_tokens",))
            req_tok = raw_tok
            if req_tok <= 0:
                raise RescueDenied(("invalid_max_tokens",))
            if req_tok > policy_max_tokens:
                raise RescueDenied(("max_tokens_exceeds_policy",))
            effective_max_tokens = min(effective_max_tokens, req_tok)
    gen_max_present = False
    if isinstance(gen_cfg, dict) and "maxOutputTokens" in gen_cfg:
        gen_max_present = True
        raw_tok = gen_cfg.get("maxOutputTokens")
        if isinstance(raw_tok, (bool, float)) or not isinstance(raw_tok, int):
            raise RescueDenied(("invalid_max_tokens",))
        req_tok = raw_tok
        if req_tok <= 0:
            raise RescueDenied(("invalid_max_tokens",))
        if req_tok > policy_max_tokens:
            raise RescueDenied(("max_tokens_exceeds_policy",))
        effective_max_tokens = min(effective_max_tokens, req_tok)
    for tok_key in present_top_keys:
        payload_obj[tok_key] = effective_max_tokens
    if gen_max_present and isinstance(gen_cfg, dict):
        gen_cfg["maxOutputTokens"] = effective_max_tokens
    payload_obj["max_tokens"] = effective_max_tokens
    return payload_obj, effective_max_tokens


def _extract_content_text(value: Any) -> str:
    if isinstance(value, str):
        return value if value.strip() else ""
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            text = ""
            if isinstance(item, str):
                text = item if item.strip() else ""
            elif isinstance(item, Mapping):
                raw_text = item.get("text")
                if isinstance(raw_text, str):
                    text = raw_text if raw_text.strip() else ""
                elif isinstance(raw_text, Mapping):
                    raw_val = raw_text.get("value")
                    if isinstance(raw_val, str) and raw_val.strip():
                        text = raw_val
                if not text:
                    raw_content = item.get("content")
                    if isinstance(raw_content, str) and raw_content.strip():
                        text = raw_content
            if text:
                parts.append(text)
        return "\n".join(parts)
    return ""


def _extract_advice_from_mapping(data: Mapping[str, Any]) -> str:
    for key in ("advice", "text", "output_text"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    content = _extract_content_text(data.get("content"))
    if content:
        return content
    choices = data.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, Mapping):
                continue
            message = choice.get("message")
            if isinstance(message, Mapping):
                text = _extract_content_text(message.get("content"))
                if text:
                    return text
            delta = choice.get("delta")
            if isinstance(delta, Mapping):
                text = _extract_content_text(delta.get("content"))
                if text:
                    return text
            text = _extract_content_text(choice.get("text"))
            if text:
                return text
    output = data.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, Mapping):
                continue
            text = _extract_content_text(item.get("content"))
            if text:
                return text
            text = _extract_content_text(item.get("text"))
            if text:
                return text
    candidates = data.get("candidates")
    if isinstance(candidates, list):
        for cand in candidates:
            if not isinstance(cand, Mapping):
                continue
            cand_content = cand.get("content")
            if isinstance(cand_content, Mapping):
                text = _extract_content_text(cand_content.get("parts"))
                if text:
                    return text
    return ""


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
        object.__setattr__(self, "reason",
                           _redact_secret_text(self.reason or "").strip())
        object.__setattr__(self, "local_model",
                           str(self.local_model or "").strip())
        object.__setattr__(self, "evidence",
                           _redact_secret_text(self.evidence or "").strip())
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


def snapshot_files(
    paths: Iterable[str | Path], *, root: str | Path | None = None,
) -> dict[str, str]:
    """Hash current file bytes for revision binding (paths -> sha256)."""
    out: dict[str, str] = {}
    for path in paths or ():
        if root is not None:
            p = _contained_path(root, path, must_exist=True)
        else:
            p = Path(path)
        try:
            data = p.read_bytes()
        except FileNotFoundError as exc:
            raise RescueDenied(("file_not_found",)) from exc
        except OSError as exc:
            raise RescueDenied(("file_unreadable",)) from exc
        out[str(path)] = _sha256_bytes(data)
    return out


def _normalize_file_sources(
    files: Mapping[str, Any] | Iterable[str | Path] | None,
    *,
    root: str | Path | None = None,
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
        disk_paths: list[str] = []
        disk_set: set[str] = set()
        items = [(str(key), value) for key, value in files.items()]
        # Pass 1: disk-backed entries are canonicalized and always win.
        for name, value in items:
            if value is not None:
                continue
            if root is not None:
                rel = _contained_relative(root, name)
                disk_snap = snapshot_files((rel,), root=root)
                hashes[rel] = disk_snap[rel]
            else:
                rel = name
                disk_snap = snapshot_files((name,), root=None)
                hashes[rel] = disk_snap[name]
            if rel not in disk_set:
                disk_set.add(rel)
                disk_paths.append(rel)
        # Pass 2: inline entries cannot overwrite a disk-backed canonical path.
        for name, value in items:
            if value is None:
                continue
            if root is not None and name:
                rel = _contained_relative(root, name)
            else:
                rel = name
            if rel in disk_set:
                continue
            if isinstance(value, (bytes, bytearray)):
                data = bytes(value)
            else:
                data = str(value).encode("utf-8")
            hashes[rel] = _sha256_bytes(data)
        return hashes, tuple(disk_paths)
    paths = tuple(str(p) for p in files)
    if root is not None:
        canonical: list[str] = []
        seen: set[str] = set()
        for p in paths:
            rel = _contained_relative(root, p)
            if rel not in seen:
                seen.add(rel)
                canonical.append(rel)
        paths = tuple(canonical)
    return snapshot_files(paths, root=root), paths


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
    estimated_upper_bound_usd: float | None = None
    billing_quote: dict = field(default_factory=dict, repr=False, compare=False)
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
            "estimated_upper_bound_usd": self.estimated_upper_bound_usd,
            "allowed_categories": list(self.allowed_categories),
            "blocked_categories": list(self.blocked_categories),
            "allowed_sensitivity": self.allowed_sensitivity,
            "dropped_segment_ids": list(self.dropped_segment_ids),
            "file_hashes": dict(self.file_hashes),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "narrowed_from": self.narrowed_from,
            "billing_quote": dict(self.billing_quote),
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
            "file_paths": list(self.file_paths),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "max_uses": self.max_uses,
            "uses": self.uses,
            "used": self.used,
            "revoked": self.revoked,
            "used_at": self.used_at,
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
        state_path: str | Path | None = None,
        billing_cfg: Any = None,
        billing_ledger: Any = None,
        max_output_tokens: int | None = None,
        workspace_root: str | Path | None = None,
        consent_cfg: Any = None,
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
        self.workspace_root = (
            _workspace_root(workspace_root) if workspace_root is not None
            else None)
        self._consent_cfg = consent_cfg
        if state_path is None or state_path == "":
            self.state_path = None
        else:
            self.state_path = None
            self.state_path, _ = self._validate_session_state_paths(
                state_path)
        self.billing_cfg = billing_cfg
        self.billing_ledger = billing_ledger
        if self.billing_ledger is None and billing_cfg is not None:
            try:
                from . import billing as billing_mod
                self.billing_ledger = billing_mod.current_ledger(billing_cfg)
            except Exception:
                self.billing_ledger = None
        try:
            self.max_output_tokens = int(
                max_output_tokens if max_output_tokens is not None
                else getattr(billing_cfg, "max_tokens_answer", 0) or 0)
        except (TypeError, ValueError):
            self.max_output_tokens = 0
        if self.max_output_tokens <= 0:
            self.max_output_tokens = 512
        self._lock = threading.RLock()
        self._previews: dict[str, RescuePreview] = {}
        self._consents: dict[str, ScopedConsent] = {}
        self._advices: dict[str, RescueAdvice] = {}
        self.events: list[dict] = []
        self.egress_calls = 0
        self.egress_bytes = 0
        self.egress_cost_usd = 0.0
        if self.state_path is not None:
            self.state_path, _ = self._validate_session_state_paths()
            self._load_state()

    def _validate_session_state_paths(
        self, candidate: str | Path | None = None,
    ) -> tuple[Path, Path]:
        raw = self.state_path if candidate is None else candidate
        if raw is None:
            raise RescueDenied(("invalid_state_path",))
        raw_s = str(raw)
        if not raw_s.strip() or "\x00" in raw_s:
            raise RescueDenied(("invalid_state_path",))
        raw_p = Path(raw_s)
        if self.workspace_root is not None:
            base = _workspace_root(self.workspace_root)
            if any(part == ".." for part in raw_p.parts):
                raise RescueDenied(("state_path_outside_workspace",))
            target = raw_p if raw_p.is_absolute() else (base / raw_p)
            try:
                rel = target.relative_to(base)
            except ValueError as exc:
                raise RescueDenied((
                    "state_path_outside_workspace",)) from exc
            if not rel.parts or any(part == ".." for part in rel.parts):
                raise RescueDenied(("state_path_outside_workspace",))
            cur = base
            for part in rel.parts[:-1]:
                cur = cur / part
                if cur.is_symlink():
                    raise RescueDenied((
                        "state_path_symlink_not_allowed",
                        "state_path_outside_workspace"))
                if cur.exists() and not cur.is_dir():
                    raise RescueDenied(("invalid_state_path",))
            lock_target = target.with_name(target.name + ".lock")
            for leaf in (target, lock_target):
                if leaf.is_symlink():
                    raise RescueDenied((
                        "state_path_symlink_not_allowed",
                        "state_path_outside_workspace"))
                if leaf.exists() and leaf.is_dir():
                    raise RescueDenied(("invalid_state_path",))
            try:
                resolved_state = target.resolve(strict=False)
                resolved_lock = lock_target.resolve(strict=False)
            except OSError as exc:
                raise RescueDenied(("invalid_state_path",)) from exc
            if (resolved_state == base
                    or base not in resolved_state.parents):
                raise RescueDenied(("state_path_outside_workspace",))
            if (resolved_lock == base
                    or base not in resolved_lock.parents):
                raise RescueDenied(("state_path_outside_workspace",))
            if resolved_lock != resolved_state.with_name(
                    resolved_state.name + ".lock"):
                raise RescueDenied(("state_path_outside_workspace",))
            self.state_path = resolved_state
            return resolved_state, resolved_lock
        anchored = (
            raw_p if raw_p.is_absolute()
            else (Path.cwd().resolve() / raw_p))
        lock_anchored = anchored.with_name(anchored.name + ".lock")
        for leaf in (anchored, lock_anchored):
            if leaf.is_symlink():
                raise RescueDenied(("state_path_symlink_not_allowed",))
            if leaf.exists() and leaf.is_dir():
                raise RescueDenied(("invalid_state_path",))
        try:
            resolved_state = (
                anchored.parent.resolve(strict=False) / anchored.name)
        except OSError as exc:
            raise RescueDenied(("invalid_state_path",)) from exc
        resolved_lock = resolved_state.with_name(
            resolved_state.name + ".lock")
        for leaf in (resolved_state, resolved_lock):
            if leaf.is_symlink():
                raise RescueDenied(("state_path_symlink_not_allowed",))
            if leaf.exists() and leaf.is_dir():
                raise RescueDenied(("invalid_state_path",))
        self.state_path = resolved_state
        return resolved_state, resolved_lock

    # -- durable state across restarts -------------------------------------
    @contextlib.contextmanager
    def _state_lock(self):
        lock_path = None
        fd = None
        if self.state_path is not None:
            _state_path, lock_path = self._validate_session_state_paths()
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            _state_path, lock_path = self._validate_session_state_paths()
            try:
                fd = os.open(
                    str(lock_path),
                    os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                    0o600)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise RescueDenied((
                        "state_path_symlink_not_allowed",)) from exc
                raise
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            try:
                if os.name == "nt":
                    import msvcrt
                    # Windows permits byte-range locks beyond EOF. Each
                    # fresh descriptor starts at offset zero.
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                # Dispatch must never consume a nonce without serialization.
                os.close(fd)
                raise
        try:
            yield
        finally:
            if fd is not None:
                try:
                    if os.name == "nt":
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
            del lock_path

    @contextlib.contextmanager
    def _transaction(self):
        """Atomic read-modify-write of durable state across sessions/processes."""
        with self._lock, self._state_lock():
            if self.state_path is not None:
                self._reload_state()
            yield
            self._save_state()

    def _preview_state(self, preview: RescuePreview) -> dict:
        return {
            "preview_id": preview.preview_id,
            "policy": preview.policy.to_dict(),
            "blocker": preview.blocker.to_dict(),
            "destination": {
                "provider": preview.destination.provider,
                "endpoint": preview.destination.endpoint,
                "upstream": preview.destination.upstream,
                "transport": preview.destination.transport,
                "model": preview.destination.model,
                "local": preview.destination.local,
            },
            "destination_dict": dict(preview.destination_dict),
            "payload_b64": base64.b64encode(preview.payload_bytes).decode("ascii"),
            "payload_hash": preview.payload_hash,
            "route_hash": preview.route_hash,
            "max_cost_usd": preview.max_cost_usd,
            "estimated_upper_bound_usd": preview.estimated_upper_bound_usd,
            "allowed_categories": list(preview.allowed_categories),
            "blocked_categories": list(preview.blocked_categories),
            "allowed_sensitivity": preview.allowed_sensitivity,
            "segments": [
                {"id": seg.id, "kind": seg.kind, "text": seg.text,
                 "path": (seg.label.paths[0] if seg.label.paths else None),
                 "project": seg.label.project,
                 "source": seg.label.source_kind, "role": seg.role,
                 "name": seg.name}
                for seg in preview.segments
            ],
            "dropped_segment_ids": list(preview.dropped_segment_ids),
            "file_hashes": dict(preview.file_hashes),
            "file_paths": list(preview.file_paths),
            "created_at": preview.created_at,
            "expires_at": preview.expires_at,
            "extra": dict(preview.extra),
            "project": preview.project,
            "purpose": preview.purpose,
            "credential_id": preview.credential_id,
            "storage": preview.storage,
            "retention": preview.retention,
            "narrowed_from": preview.narrowed_from,
            "status": preview.status,
            "billing_quote": dict(preview.billing_quote),
        }

    def _restore_preview(self, raw: Mapping[str, Any]) -> RescuePreview:
        op = _op()
        dest = _coerce_destination(raw.get("destination") or {})
        policy_raw = dict(raw.get("policy") or {})
        policy = RescuePolicy(
            name=str(policy_raw.get("name") or "local_preferred"),
            allowed_providers=tuple(policy_raw.get("allowed_providers") or ()),
            max_cost_usd=policy_raw.get("max_cost_usd",
                                        DEFAULT_SCOPED_RESCUE_MAX_COST_USD))
        blocker_raw = dict(raw.get("blocker") or {})
        blocker = RescueBlocker(
            reason=str(blocker_raw.get("reason") or ""),
            local_model=str(blocker_raw.get("local_model") or ""),
            evidence=str(blocker_raw.get("evidence") or ""),
            failed_models=tuple(blocker_raw.get("failed_models") or ()),
            attempts=int(blocker_raw.get("attempts") or 0))
        segments = tuple(
            op.make_segment(
                str(seg.get("id") or f"seg:{i}"),
                str(seg.get("kind") or "history"),
                str(seg.get("text") or ""),
                path=seg.get("path"),
                project=str(seg.get("project") or ""),
                source=str(seg.get("source") or ""),
                role=str(seg.get("role") or "user"),
                name=str(seg.get("name") or ""))
            for i, seg in enumerate(raw.get("segments") or ()))
        try:
            payload_bytes = base64.b64decode(
                str(raw.get("payload_b64") or ""), validate=True)
        except Exception as exc:
            raise RescueConsentError(("rescue_state_corrupt",)) from exc
        try:
            payload = json.loads(
                payload_bytes.decode("utf-8"),
                object_pairs_hook=_no_duplicate_keys_hook,
                parse_constant=_reject_json_constant)
        except (ValueError, UnicodeDecodeError, RecursionError):
            payload = payload_bytes
        request = op.OutboundRequest(
            destination=dest,
            purpose=str(raw.get("purpose") or "inference"),
            channel="hybrid",
            project=str(raw.get("project") or ""),
            segments=segments,
            credential_id=str(raw.get("credential_id") or ""),
            storage=bool(raw.get("storage")),
            retention=str(raw.get("retention") or "none"))
        return RescuePreview(
            preview_id=str(raw.get("preview_id") or ""),
            policy=policy, blocker=blocker, destination=dest,
            destination_dict=dict(raw.get("destination_dict") or dest.to_dict()),
            payload=payload, payload_bytes=payload_bytes,
            payload_hash=str(raw.get("payload_hash") or ""),
            route_hash=str(raw.get("route_hash") or ""),
            max_cost_usd=float(raw.get("max_cost_usd") or 0.0),
            estimated_upper_bound_usd=raw.get("estimated_upper_bound_usd"),
            billing_quote=dict(raw.get("billing_quote") or {}),
            allowed_categories=tuple(raw.get("allowed_categories") or ()),
            blocked_categories=tuple(raw.get("blocked_categories") or ()),
            allowed_sensitivity=str(raw.get("allowed_sensitivity") or "internal"),
            segments=segments,
            dropped_segment_ids=tuple(raw.get("dropped_segment_ids") or ()),
            file_hashes=dict(raw.get("file_hashes") or {}),
            file_paths=tuple(raw.get("file_paths") or ()),
            created_at=float(raw.get("created_at") or 0.0),
            expires_at=float(raw.get("expires_at") or 0.0),
            request=request, extra=dict(raw.get("extra") or {}),
            project=str(raw.get("project") or ""),
            purpose=str(raw.get("purpose") or "inference"),
            credential_id=str(raw.get("credential_id") or ""),
            storage=bool(raw.get("storage")),
            retention=str(raw.get("retention") or "none"),
            narrowed_from=str(raw.get("narrowed_from") or ""),
            status=str(raw.get("status") or "pending"))

    def _load_state(self) -> None:
        if self.state_path is None:
            return
        with self._state_lock():
            self._reload_state()

    def _reload_state(self) -> None:
        if self.state_path is None:
            return
        state_path, _lock_path = self._validate_session_state_paths()
        if not state_path.exists():
            return
        try:
            fd = os.open(
                str(state_path),
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise RescueDenied((
                    "state_path_symlink_not_allowed",)) from exc
            raise RescueConsentError(("rescue_state_corrupt",)) from exc
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                text_data = fh.read()
        except OSError as exc:
            raise RescueConsentError(("rescue_state_corrupt",)) from exc
        try:
            raw = json.loads(text_data)
        except ValueError as exc:
            raise RescueConsentError(("rescue_state_corrupt",)) from exc
        if not isinstance(raw, Mapping):
            raise RescueConsentError(("rescue_state_corrupt",))
        previews: dict[str, RescuePreview] = {}
        for item in raw.get("previews") or ():
            if isinstance(item, Mapping) and item.get("preview_id"):
                prev = self._restore_preview(item)
                previews[prev.preview_id] = prev
        consents: dict[str, ScopedConsent] = {}
        for item in raw.get("consents") or ():
            if not isinstance(item, Mapping) or not item.get("nonce"):
                continue
            consents[str(item["nonce"])] = ScopedConsent(
                nonce=str(item["nonce"]),
                preview_id=str(item.get("preview_id") or ""),
                payload_hash=str(item.get("payload_hash") or ""),
                route_hash=str(item.get("route_hash") or ""),
                provider=str(item.get("provider") or ""),
                endpoint=str(item.get("endpoint") or ""),
                endpoint_normalized=str(item.get("endpoint_normalized") or ""),
                upstream=str(item.get("upstream") or ""),
                transport=str(item.get("transport") or "compatibility"),
                model=str(item.get("model") or ""),
                destination_fingerprint=str(
                    item.get("destination_fingerprint") or ""),
                max_cost_usd=float(item.get("max_cost_usd") or 0.0),
                allowed_categories=tuple(item.get("allowed_categories") or ()),
                file_hashes=dict(item.get("file_hashes") or {}),
                file_paths=tuple(item.get("file_paths") or ()),
                issued_at=float(item.get("issued_at") or 0.0),
                expires_at=float(item.get("expires_at") or 0.0),
                max_uses=int(item.get("max_uses") or 1),
                uses=int(item.get("uses") or 0),
                used=bool(item.get("used")),
                revoked=bool(item.get("revoked")),
                used_at=float(item.get("used_at") or 0.0))
        advices: dict[str, RescueAdvice] = {}
        for item in raw.get("advices") or ():
            if not isinstance(item, Mapping) or not item.get("consultation_id"):
                continue
            advices[str(item["consultation_id"])] = RescueAdvice(
                consultation_id=str(item["consultation_id"]),
                nonce=str(item.get("nonce") or ""),
                preview_id=str(item.get("preview_id") or ""),
                text=str(item.get("text") or ""),
                provider=str(item.get("provider") or ""),
                endpoint=str(item.get("endpoint") or ""),
                model=str(item.get("model") or ""),
                route_hash=str(item.get("route_hash") or ""),
                payload_hash=str(item.get("payload_hash") or ""),
                destination_fingerprint=str(
                    item.get("destination_fingerprint") or ""),
                file_hashes=dict(item.get("file_hashes") or {}),
                file_paths=tuple(item.get("file_paths") or ()),
                max_cost_usd=float(item.get("max_cost_usd") or 0.0),
                cost_usd=float(item.get("cost_usd") or 0.0),
                created_at=float(item.get("created_at") or 0.0),
                baseline_revision=str(item.get("baseline_revision") or ""),
                requires_local_verification=bool(
                    item.get("requires_local_verification", True)))
        self._previews = previews
        self._consents = consents
        self._advices = advices

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        state_path, _lock_path = self._validate_session_state_paths()
        payload = {
            "version": 1,
            "previews": [self._preview_state(p) for p in self._previews.values()],
            "consents": [c.to_dict() for c in self._consents.values()],
            "advices": [
                {**a.to_dict(), "text": a.text,
                 "file_paths": list(a.file_paths)}
                for a in self._advices.values()
            ],
        }
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path, _lock_path = self._validate_session_state_paths()
        tmp = ""
        try:
            fd, tmp = tempfile.mkstemp(
                prefix=f".{state_path.name}.", suffix=".tmp",
                dir=str(state_path.parent))
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, state_path)
            tmp = ""
            try:
                os.chmod(state_path, 0o600)
            except OSError:
                pass
        except OSError as exc:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            raise RescueConsentError(("rescue_state_write_failed",)) from exc

    # -- pre-send billing bound / reservation / settlement -----------------
    _BILLING_PRICE_KEYS: tuple[str, ...] = (
        "price_input_per_mtok",
        "price_output_per_mtok",
        "price_cached_per_mtok",
        "price_cache_write_per_mtok",
        "price_cache_storage_per_mtok_hour",
        "price_storage_per_mtok_hour",
        "price_storage_per_mtok",
        "price_long_context_threshold",
        "price_long_context_input_multiplier",
        "price_long_context_output_multiplier",
    )

    def _destination_billing_cfg(self, cfg: Any, dest: Any) -> Any:
        """Price the actual destination route as hosted/metered, never local $0.

        Constructs a fresh mutable namespace (never fails open to ``cfg`` on
        frozen/immutable configs), keeps ``cfg.model`` intact for scope checks,
        and clears all ``price_*`` fields and price sources whenever provider,
        model, endpoint, or localness differs (or ``cfg.provider`` is empty or
        local).
        """
        from types import SimpleNamespace
        from .config.endpoints import _endpoint_is_local
        op = _op()
        try:
            orig_provider = str(
                getattr(cfg, "provider", "") or "").strip().lower()
            orig_model = str(getattr(cfg, "model", "") or "").strip()
            orig_base = str(getattr(cfg, "base_url", "") or "").strip()
            orig_billing_mode = str(
                getattr(cfg, "billing_mode", "") or "").strip().lower()
            orig_tier = str(
                getattr(cfg, "active_tier", "")
                or getattr(cfg, "tier", "") or "").strip().lower()
            orig_local_only = bool(getattr(cfg, "local_only", False))
            orig_active_profile = str(
                getattr(cfg, "active_profile", "") or "").strip()
            orig_sources_raw = getattr(cfg, "sources", None)
            orig_sources = (
                dict(orig_sources_raw)
                if isinstance(orig_sources_raw, Mapping) else {})
            orig_prices = {
                key: getattr(cfg, key, None)
                for key in self._BILLING_PRICE_KEYS}
            auto_refresh = bool(
                getattr(cfg, "auto_refresh_model_catalog", False))
        except Exception as exc:
            raise RescueDenied(("invalid_billing_config",)) from exc

        dest_provider = str(getattr(dest, "provider", "") or "").strip().lower()
        dest_model = str(getattr(dest, "model", "") or "").strip()
        dest_endpoint = str(getattr(dest, "endpoint", "") or "").strip()

        orig_provider_is_local = (
            not orig_provider
            or orig_provider in {
                "local", "localhost", "local_gpu", "ollama",
                "lmstudio", "vllm", "llamacpp"}
            or bool(_endpoint_is_local("https://example.invalid", orig_provider))
        )
        orig_is_non_metered = (
            orig_provider_is_local
            or orig_local_only
            or orig_tier == "local"
            or orig_billing_mode in (
                "local_gpu", "flat_rate_quota", "flat_rate",
                "subscription", "quota")
        )
        norm_orig_base = op.normalize_endpoint(orig_base) if orig_base else ""
        norm_dest_ep = (
            op.normalize_endpoint(dest_endpoint) if dest_endpoint else "")
        endpoint_matches = bool(
            norm_orig_base
            and norm_dest_ep
            and (norm_dest_ep == norm_orig_base
                 or norm_dest_ep.startswith(norm_orig_base + "/"))
        )
        orig_ep_local = (
            bool(_endpoint_is_local(orig_base, orig_provider))
            if orig_base else True)
        dest_ep_local = (
            bool(_endpoint_is_local(dest_endpoint, dest_provider))
            if dest_endpoint else False)
        localness_matches = (
            (not orig_is_non_metered) and (orig_ep_local == dest_ep_local))
        provider_matches = bool(
            orig_provider and dest_provider and orig_provider == dest_provider)
        model_matches = bool(
            orig_model and dest_model
            and orig_model.lower() == dest_model.lower())
        price_in_scope = (
            provider_matches
            and model_matches
            and endpoint_matches
            and localness_matches
        )

        ns_fields: dict[str, Any] = {
            "provider": str(getattr(dest, "provider", "") or ""),
            "base_url": dest_endpoint,
            "model": orig_model if dest_model else "",
            "billing_mode": "metered_api",
            "active_tier": "hosted",
            "tier": "hosted",
            "_hosted_server": True,
            "local_only": False,
            "active_profile": orig_active_profile if price_in_scope else "",
            "auto_refresh_model_catalog": auto_refresh,
        }
        if price_in_scope:
            clean_sources: dict[str, Any] = {}
            for k, v in orig_sources.items():
                if (str(k).startswith("price_")
                        and str(v or "").strip()
                        == "local endpoint (no hosted billing)"):
                    continue
                clean_sources[k] = v
            ns_fields["sources"] = clean_sources
            for key, val in orig_prices.items():
                if (str(orig_sources.get(key) or "").strip()
                        == "local endpoint (no hosted billing)"):
                    ns_fields[key] = None
                else:
                    ns_fields[key] = val
        else:
            ns_fields["sources"] = {
                k: v for k, v in orig_sources.items()
                if not str(k).startswith("price_")}
            for key in self._BILLING_PRICE_KEYS:
                ns_fields[key] = None
        return SimpleNamespace(**ns_fields)

    def _billing_estimate(self, payload_obj: Any, dest: Any,
                          max_cost_usd: float) -> tuple[Any, float]:
        from . import billing
        cfg = self.billing_cfg
        if cfg is None:
            return None, 0.0
        payload_obj, eff_max_tokens = _normalize_wire_payload(
            payload_obj, dest,
            max_output_tokens=int(self.max_output_tokens or 0))
        if not isinstance(payload_obj, dict):
            raise RescueDenied(("payload_must_be_json_object",))
        messages = None
        if isinstance(payload_obj.get("messages"), list):
            messages = list(payload_obj.get("messages"))
        billing_cfg = self._destination_billing_cfg(cfg, dest)
        wire_model = str(getattr(dest, "model", "") or "").strip()
        quote = billing.quote_attempt(
            billing_cfg,
            payload=payload_obj,
            messages=messages, max_tokens=eff_max_tokens,
            wire_model=wire_model,
            endpoint=str(getattr(dest, "endpoint", "") or ""),
            root_task_id=str(getattr(cfg, "_root_task_id", "") or ""))
        upper = quote.upper_bound_usd
        if upper is None or not quote.upper_bound_proven:
            # Unproven upper bound cannot be safely authorized under a cap.
            raise RescueDenied(("cost_bound_unproven", "max_cost_unknown"))
        upper = float(upper)
        ceiling = _cost_decimal(max_cost_usd)
        if _cost_decimal(upper) > ceiling:
            raise RescueDenied(("max_cost_exceeds_consent_bound",
                                "estimated_upper_bound_exceeds_max_cost"))
        cfg_cap = getattr(cfg, "max_cost", 0.0) or 0.0
        try:
            cfg_cap_d = _cost_decimal(cfg_cap)
        except ValueError:
            cfg_cap_d = Decimal("0")
        if cfg_cap_d > 0 and _cost_decimal(upper) > cfg_cap_d:
            raise RescueDenied(("estimated_upper_bound_exceeds_cfg_max_cost",))
        return quote, upper

    def _reserve_billing(self, billing_quote: Any) -> str | None:
        if billing_quote is None or self.billing_ledger is None:
            return None
        from . import billing
        try:
            return self.billing_ledger.reserve(billing_quote)
        except billing.StrictBudgetRefusal as exc:
            self._record("dispatch_denied",
                         reasons=["billing_" + str(
                             getattr(exc, "reason_code", "refused"))])
            raise RescueDenied((
                "billing_reservation_refused",
                "billing_" + str(getattr(exc, "reason_code", "refused")))) from exc

    def _release_billing(self, res_id: str | None, *, reason: str = "") -> None:
        if not res_id or self.billing_ledger is None:
            return
        try:
            self.billing_ledger.release_unbilled(res_id, reason=reason)
        except Exception:
            pass

    def _retain_billing(self, res_id: str | None, *, reason: str = "") -> None:
        if not res_id or self.billing_ledger is None:
            return
        try:
            self.billing_ledger.retain_ambiguous(res_id, reason=reason)
        except Exception:
            pass

    def _settle_billing(self, res_id: str | None, billing_quote: Any,
                        raw: Any) -> None:
        if not res_id or self.billing_ledger is None or billing_quote is None:
            return
        from . import billing
        result: dict = {}
        if isinstance(raw, Mapping):
            result = dict(raw)
            if "body" in result and "usage" not in result:
                body = result.get("body")
                text = (bytes(body).decode("utf-8", "replace")
                        if isinstance(body, (bytes, bytearray))
                        else str(body or ""))
                try:
                    parsed = json.loads(text) if text else {}
                except ValueError:
                    parsed = {}
                if isinstance(parsed, Mapping):
                    merged = dict(parsed)
                    merged.update(result)
                    result = merged
        status_code = int(result.get("status_code") or 0)
        if status_code >= 500 or result.get("error") or result.get("offline"):
            # Ambiguous outcome: bytes were sent and the provider may bill us.
            self._retain_billing(
                res_id, reason=(f"http_{status_code}" if status_code else "ambiguous"))
            return
        if status_code >= 400:
            self._release_billing(
                res_id, reason=f"http_{status_code}" if status_code else "error")
            return
        usage = result.get("usage") if isinstance(result.get("usage"), Mapping) else {}
        reported_cost = result.get(
            "cost_usd", result.get("cost", result.get("usage_cost")))
        try:
            attempt_cost = billing.compute_actual_cost(
                billing_quote, dict(usage or {}),
                prompt_est=int(getattr(billing_quote, "estimated_input_tokens", 0) or 0),
                out_tokens_est=0)
            if reported_cost is not None:
                cost_float = float(_cost_decimal(reported_cost))
                attempt_cost = billing.AttemptCost(
                    actual_usd=cost_float, estimated_usd=cost_float,
                    usage_reported=True, is_estimated=False,
                    prompt_tokens=attempt_cost.prompt_tokens,
                    completion_tokens=attempt_cost.completion_tokens,
                    fresh_input_tokens=attempt_cost.fresh_input_tokens,
                    cached_tokens=attempt_cost.cached_tokens,
                    cache_write_tokens=attempt_cost.cache_write_tokens,
                    reasoning_tokens=attempt_cost.reasoning_tokens,
                    provider_tool_usd=attempt_cost.provider_tool_usd,
                    billing_mode=attempt_cost.billing_mode,
                    price_status=attempt_cost.price_status)
            self.billing_ledger.settle(
                res_id, attempt_cost, site="hybrid_rescue",
                accepted=True)
        except Exception as exc:
            self._record("billing_settle_failed",
                         error_type=type(exc).__name__)
            # Settlement failed after bytes were sent: keep worst-case liability.
            self._retain_billing(res_id, reason="settle_failed")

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

    def _check_cfg_consent(self, provider: str = "") -> None:
        if self._consent_cfg is not None:
            check_cfg_rescue_consent(self._consent_cfg, provider)

    def _validate_policy_destination(self, destination: Any) -> Any:
        dest = _coerce_destination(destination)
        if not self.policy.allows_hosted:
            raise RescueDenied(("local_only", "policy_local_only"))
        if dest.is_local_endpoint():
            raise RescueDenied(("hosted_destination_required",))
        if not self.policy.allows_provider(dest.provider):
            raise RescueDenied(("provider_not_allowed",))
        self._check_cfg_consent(dest.provider)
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
        _op()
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
        if extra is not None and not isinstance(extra, Mapping):
            self._record("preview_denied",
                         reasons=["invalid_payload_structure"],
                         provider=str(getattr(destination, "provider", "")))
            raise RescueDenied(("invalid_payload_structure",))
        segs = _coerce_segments(segments, project=project)
        if payload is None and not segs:
            self._record("preview_denied", reasons=["empty_outbound_context"])
            raise RescueDenied(("empty_outbound_context",))
        file_hashes, file_paths = _normalize_file_sources(
            files, root=self.workspace_root)
        preview = self._build_preview(
            blocker=blocker, destination=dest, segments=segs,
            payload_override=payload,
            extra=extra if extra is not None else {},
            file_hashes=file_hashes, file_paths=file_paths,
            max_cost_usd=max_cost, project=project, purpose=purpose,
            credential_id=credential_id, storage=storage,
            retention=retention, now=now, narrowed_from="")
        with self._transaction():
            self._previews[preview.preview_id] = preview
        return preview

    def _build_preview(
        self, *, blocker: RescueBlocker, destination: Any, segments: tuple,
        payload_override: Any, extra: dict, file_hashes: dict[str, str],
        file_paths: tuple[str, ...], max_cost_usd: float, project: str,
        purpose: str, credential_id: str, storage: bool, retention: str,
        now: float, narrowed_from: str,
        dropped_texts: tuple[str, ...] = (),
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
        blocked_texts = [str(t) for t in dropped_texts if str(t)]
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
            blocked_texts.extend(str(seg.text) for seg in dropped
                                 if str(seg.text))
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
        try:
            safe_extra = _sanitize_extra(extra, segments)
        except RescueDenied as exc:
            self._record("preview_denied", reasons=list(exc.reasons),
                         provider=destination.provider)
            raise
        if payload_override is not None:
            payload_obj = payload_override
        else:
            payload_obj = op.messages_from_segments(segments, extra=safe_extra)
        # Bind wire model, token caps and completion multiplicity to the
        # priced destination/policy before quoting and before serialization.
        try:
            payload_obj, _effective_max_tokens = _normalize_wire_payload(
                payload_obj, destination,
                max_output_tokens=int(self.max_output_tokens or 0))
        except RescueDenied as exc:
            self._record("preview_denied", reasons=list(exc.reasons),
                         provider=destination.provider)
            raise
        try:
            quote = self.gate.quote(
                request, payload_obj, excluded_texts=blocked_texts, now=now)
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
        if blocked_texts and _payload_contains_blocked_text(
                payload_bytes, blocked_texts, kept_segments=segments):
            self._record(
                "preview_denied",
                reasons=["dropped_segment_content_in_payload"])
            raise RescueDenied(("dropped_segment_content_in_payload",))
        billing_quote = None
        estimated_upper = None
        if self.billing_cfg is not None:
            try:
                billing_quote, estimated_upper = self._billing_estimate(
                    payload_obj, destination, float(max_cost_usd))
            except RescueDenied as exc:
                self._record("preview_denied", reasons=list(exc.reasons),
                             provider=destination.provider)
                raise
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
            estimated_upper_bound_usd=estimated_upper,
            billing_quote=(billing_quote.to_dict() if billing_quote is not None else {}),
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
            extra=dict(safe_extra),
            project=project,
            purpose=purpose,
            credential_id=credential_id,
            storage=storage,
            retention=retention,
            narrowed_from=narrowed_from,
            status="pending",
        )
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
        with self._lock, self._state_lock():
            if self.state_path is not None:
                self._reload_state()
            preview = self._get_preview(preview)
            if preview.status != "pending":
                raise RescueDenied((f"preview_{preview.status}",))
            if keep_segment_ids is None and allowed_categories is None:
                raise RescueDenied(("narrow_requires_selection",))
            if preview.expires_at and self._now(now) >= preview.expires_at:
                raise RescueDenied(("preview_expired",))
            segments = list(preview.segments)
            dropped_texts: list[str] = []
            if keep_segment_ids is not None:
                wanted = {str(s) for s in keep_segment_ids}
                existing = {seg.id for seg in segments}
                unknown = wanted - existing
                if unknown:
                    raise RescueDenied(("segment_not_in_preview",))
                dropped_texts.extend(
                    seg.text for seg in segments
                    if seg.id not in wanted and seg.text)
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
                dropped_texts.extend(seg.text for seg in dropped if seg.text)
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
                dropped_texts=tuple(dropped_texts),
            )
            self._previews[new_preview.preview_id] = new_preview
            self._save_state()
        return new_preview

    def decline(
        self, preview: RescuePreview | str, *, now: float | None = None,
    ) -> ScopedRescueOutcome:
        preview_id = (preview.preview_id if isinstance(preview, RescuePreview)
                      else str(preview))
        with self._lock, self._state_lock():
            if self.state_path is not None:
                self._reload_state()
            preview = self._get_preview(preview_id)
            preview.status = "declined"
            for consent in self._consents.values():
                if consent.preview_id == preview.preview_id:
                    consent.revoked = True
            self._save_state()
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
        _op()
        model_name = str(model or "").strip()
        if not model_name:
            detail = (
                "local-retry requires a local model name (prerequisite: "
                "provide `\"model\": \"<local-model>\"` in the --spec JSON or "
                "pass `--model <local-model>`; for execution also supply a "
                "local destination and `run_local: true` / `--run-local`)")
            self._record("local_retry_denied",
                         reasons=["local_model_required"],
                         prerequisite="model")
            raise RescueDenied(("local_model_required",), detail=detail)
        dest = None
        if destination is not None:
            dest = _coerce_destination(destination)
            if not dest.is_local_endpoint():
                self._record("local_retry_denied",
                             reasons=["local_destination_required"],
                             prerequisite="local_destination")
                raise RescueDenied(
                    ("local_destination_required",),
                    detail=("local-retry requires a loopback/local destination "
                            "(prerequisite: provide `destination` with a "
                            "127.0.0.1/localhost endpoint or configure a local "
                            "profile)"))
        dest_dict = dest.to_dict() if dest is not None else None
        executed = False
        success: bool | None = None
        output = None
        reason = ""
        if runner is not None:
            if dest is None:
                raise RescueDenied(
                    ("local_destination_required",),
                    detail=("local-retry execution requires a local destination "
                            "(prerequisite: provide `destination` in --spec or "
                            "configure a local profile endpoint)"))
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
            preview_id = (preview.preview_id
                          if isinstance(preview, RescuePreview) else str(preview))
            if success:
                with self._lock, self._state_lock():
                    if self.state_path is not None:
                        self._reload_state()
                    pv = self._get_preview(preview_id)
                    pv.status = "resolved_locally"
                    for consent in self._consents.values():
                        if consent.preview_id == pv.preview_id:
                            consent.revoked = True
                    self._save_state()
                if isinstance(preview, RescuePreview):
                    preview.status = "resolved_locally"
            elif not isinstance(preview, RescuePreview):
                self._get_preview(preview)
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
        _op()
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
        preview_id = preview.preview_id
        with self._lock, self._state_lock():
            if self.state_path is not None:
                self._reload_state()
            preview = self._get_preview(preview_id)
            if preview.status != "pending":
                raise RescueConsentError((f"preview_{preview.status}",))
            if preview.expires_at and now >= preview.expires_at:
                raise RescueConsentError(("preview_expired",))
            self._check_cfg_consent(preview.destination.provider)
            decision = self.gate.evaluate(preview.request)
            if not decision.allowed:
                self._record("authorize_denied",
                             reasons=list(decision.reasons),
                             preview_id=preview.preview_id)
                raise RescueDenied(decision.reasons)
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
            self._save_state()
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
        with self._lock, self._state_lock():
            if self.state_path is not None:
                self._reload_state()
            cv = self._consents.get(nonce)
            if cv is None:
                return False
            cv.revoked = True
            self._save_state()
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
        paths_tuple = tuple(paths or ())
        if current_files is not None:
            current, _ = _normalize_file_sources(
                current_files, root=self.workspace_root)
            if dict(current) != dict(baseline):
                return False
            if paths_tuple:
                try:
                    disk_current = snapshot_files(
                        paths_tuple, root=self.workspace_root)
                except (OSError, RescueDenied):
                    return False
                for p in paths_tuple:
                    if disk_current.get(p) != baseline.get(p):
                        return False
            return True
        if paths_tuple:
            try:
                current = snapshot_files(
                    paths_tuple, root=self.workspace_root)
            except (OSError, RescueDenied):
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
        with self._lock, self._state_lock():
            self._reload_state()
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
            self._check_cfg_consent(dest.provider)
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
                raw_payload_input: Any = data
            elif payload is not None:
                if isinstance(payload, (bytes, bytearray)):
                    data = bytes(payload)
                    raw_payload_input = data
                elif isinstance(payload, str):
                    try:
                        data = payload.encode("utf-8")
                    except UnicodeEncodeError as exc:
                        self._record("dispatch_denied", nonce=cv.nonce,
                                     reasons=["invalid_payload_encoding"])
                        raise RescueDenied(
                            ("invalid_payload_encoding",)) from exc
                    raw_payload_input = data
                else:
                    try:
                        coerced_payload = _coerce_json_object_payload(payload)
                    except RescueDenied as exc:
                        self._record("dispatch_denied", nonce=cv.nonce,
                                     reasons=list(exc.reasons))
                        raise
                    data = op.serialize_payload(coerced_payload)
                    raw_payload_input = coerced_payload
                payload_hash = _sha256_bytes(data)
            else:
                data = preview.payload_bytes
                payload_hash = _sha256_bytes(data)
                raw_payload_input = data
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
                payload_obj, _eff_max_tokens = _normalize_wire_payload(
                    raw_payload_input, dest,
                    max_output_tokens=int(self.max_output_tokens or 0))
            except RescueDenied as exc:
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=list(exc.reasons))
                raise
            canonical_data = op.serialize_payload(payload_obj)
            if (canonical_data != data
                    or _sha256_bytes(canonical_data) != cv.payload_hash):
                self._record("dispatch_denied", nonce=cv.nonce,
                             reasons=["payload_hash_mismatch"])
                raise RescueConsentError(("payload_hash_mismatch",))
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
            billing_quote = None
            if self.billing_cfg is not None:
                try:
                    billing_quote, _upper = self._billing_estimate(
                        payload_obj, dest, cv.max_cost_usd)
                except RescueDenied as exc:
                    self._record("dispatch_denied", nonce=cv.nonce,
                                 reasons=list(exc.reasons))
                    raise
            ledger_res_id = None
            try:
                ledger_res_id = self._reserve_billing(billing_quote)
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
                self._save_state()
                envelope = ConsultationEnvelope(
                    consent=cv,
                    preview=preview,
                    destination=dest,
                    request=route_request,
                    payload=payload_obj,
                    payload_bytes=canonical_data,
                    payload_hash=cv.payload_hash,
                    route_hash=cv.route_hash,
                    quote=quote,
                    gate_consent=gate_grant,
                    max_cost_usd=cv.max_cost_usd,
                )
                self.egress_calls += 1
            except Exception:
                self._release_billing(ledger_res_id, reason="pre_dispatch_failed")
                raise
        # Network/transport call runs outside the session lock.
        if ledger_res_id and self.billing_ledger is not None:
            try:
                self.billing_ledger.mark_dispatched(ledger_res_id)
            except Exception:
                pass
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
        except OfflineUnavailable:
            self._release_billing(ledger_res_id, reason="offline")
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
            # Any transport error after dispatch/bytes may have left the
            # process is ambiguous; retain the worst-case reservation instead
            # of silently releasing liability.
            self._retain_billing(
                ledger_res_id,
                reason="send_failed" if offline else "ambiguous_transport_error")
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
        self._settle_billing(ledger_res_id, billing_quote, raw)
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
        advice_text = ""
        raw_cost: Any = 0.0
        if isinstance(raw, Mapping):
            result = dict(raw)
            if "body" in result:
                body = result.get("body")
                if isinstance(body, (bytes, bytearray)):
                    text_body = bytes(body).decode("utf-8", "replace")
                else:
                    text_body = str(body or "")
                marker = object()
                parsed: Any = marker
                if text_body:
                    try:
                        parsed = json.loads(text_body)
                    except ValueError:
                        parsed = marker
                if parsed is marker:
                    advice_text = text_body if text_body.strip() else ""
                elif isinstance(parsed, Mapping):
                    outer_status = result.get("status_code")
                    outer_bytes = result.get("bytes_sent")
                    outer_advice = {
                        key: result[key]
                        for key in ("advice", "text", "output_text")
                        if isinstance(result.get(key), str)
                        and result[key].strip()
                    }
                    result.update(dict(parsed))
                    if outer_status is not None:
                        result["status_code"] = outer_status
                    if outer_bytes is not None:
                        result["bytes_sent"] = outer_bytes
                    for key, value in outer_advice.items():
                        result[key] = value
                    advice_text = _extract_advice_from_mapping(result)
                elif isinstance(parsed, str):
                    advice_text = parsed if parsed.strip() else ""
                else:
                    advice_text = ""
            else:
                advice_text = _extract_advice_from_mapping(result)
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
            raw_cost = result.get(
                "cost_usd", result.get("cost", result.get("usage_cost", 0.0)))
        elif isinstance(raw, str):
            advice_text = raw if raw.strip() else ""
            raw_cost = 0.0
        else:
            advice_text = ""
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
        if not str(advice_text or "").strip():
            self._record("consultation_failed", nonce=cv.nonce,
                         preview_id=preview.preview_id,
                         reason="empty_advice",
                         bytes_transferred=bytes_sent)
            return ScopedRescueOutcome(
                status="consultation_failed",
                provider=dest.provider,
                endpoint=dest.endpoint,
                bytes_transferred=bytes_sent,
                cost_usd=cost_usd,
                max_cost_usd=cv.max_cost_usd,
                advice=None,
                reason="empty_advice",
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
        with self._lock, self._state_lock():
            if self.state_path is not None:
                self._reload_state()
            self._advices[advice.consultation_id] = advice
            self._save_state()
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
        if self.state_path is not None:
            with self._state_lock():
                self._reload_state()
        stored = self._advices.get(advice.consultation_id)
        if stored is None or stored.nonce != advice.nonce or \
                stored.payload_hash != advice.payload_hash:
            raise RescueError(("unknown_advice",))
        if (not str(advice.text or "").strip()
                or not str(stored.text or "").strip()
                or stored.text != advice.text):
            self._record("apply_refused",
                         consultation_id=advice.consultation_id,
                         reasons=["empty_advice"])
            return LocalApplicationResult(
                status="refused", applied=False, verified=False,
                success=False, reason="empty_advice")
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
        if isinstance(apply_result, Mapping) and \
                apply_result.get("applied_path"):
            artifact_path = Path(str(apply_result.get("applied_path")))
            if (not artifact_path.is_absolute()
                    and self.workspace_root is not None):
                artifact_path = self.workspace_root / artifact_path
            artifact_ok = False
            try:
                if (not artifact_path.is_symlink()
                        and artifact_path.exists()
                        and artifact_path.is_file()
                        and artifact_path.stat().st_size > 0):
                    if self.workspace_root is not None:
                        base = _workspace_root(self.workspace_root)
                        resolved = artifact_path.resolve(strict=False)
                        artifact_ok = (
                            resolved != base and base in resolved.parents)
                    else:
                        artifact_ok = True
            except OSError:
                artifact_ok = False
            if not artifact_ok:
                self._record(
                    "apply_failed",
                    consultation_id=advice.consultation_id,
                    reason="empty_or_missing_applied_artifact")
                return LocalApplicationResult(
                    status="apply_failed", applied=False, verified=False,
                    success=False,
                    reason="empty_or_missing_applied_artifact",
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
            except RescueError:
                rows.append(ComparisonRow(
                    task_id=task_id, mode="hybrid", success=False,
                    cost_usd=0.0, corrections=local_corrections,
                    bytes_transferred=0))
        # Hosted-only baseline: sent the same task context directly; byte
        # count defaults to the canonical context size used by the hybrid
        # preview when not explicitly supplied by the scenario.
        if not hosted_only_bytes:
            envelope = captured.get("envelope")
            if envelope is not None:
                hosted_only_bytes = len(envelope.payload_bytes)
            else:
                try:
                    _op()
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


# ---------------------------------------------------------------------------
# Application integration: config/outbound/billing/CLI/campaign/roles
# ---------------------------------------------------------------------------

def rescue_policy_from_cfg(cfg: Any) -> RescuePolicy:
    name = str(getattr(cfg, "hybrid_rescue_policy", "local_preferred")
               or "local_preferred")
    providers = tuple(getattr(cfg, "hybrid_rescue_allowed_providers", ()) or ())
    max_cost = float(getattr(cfg, "hybrid_rescue_max_cost_usd", 2.0) or 0.0)
    return RescuePolicy(name=name, allowed_providers=providers,
                        max_cost_usd=max_cost)


def _is_valid_explicit_provider(value: str) -> bool:
    raw = str(value or "").strip()
    if not raw or _GLOB_META_RE.search(raw):
        return False
    return True


def _is_valid_explicit_endpoint(value: str) -> bool:
    import ipaddress
    from urllib.parse import urlsplit
    op = _op()
    raw = str(value or "").strip()
    if not raw or "://" not in raw:
        return False
    if "*" in raw or "?" in raw:
        return False
    if op.endpoint_validation_error(raw):
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    host = parts.hostname or ""
    if not host or host.startswith(".") or host.endswith("."):
        return False
    if _GLOB_META_RE.search(host) or _GLOB_META_RE.search(parts.path or ""):
        return False
    if "[" in parts.netloc or "]" in parts.netloc:
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            return False
        if addr.version != 6:
            return False
        expected = f"[{host}]" if not parts.port else f"[{host}]:{parts.port}"
        if parts.netloc.lower() != expected.lower():
            return False
    return True


def outbound_policy_from_cfg(cfg: Any):
    """Build the WP-9625 outbound policy from the explicit rescue config.

    Hosted rescue is never enabled by a default: ``hybrid_consent`` must be
    true (WP-9618 mirror) and the endpoint allow-list comes from configured
    profiles + explicit rescue endpoints, never from an open wildcard or glob.
    """
    op = _op()
    local_only = bool(getattr(cfg, "local_only", False)
                      or getattr(cfg, "offline", False)
                      or getattr(cfg, "hybrid_consent_revoked", False)
                      or not bool(getattr(cfg, "hybrid_consent", False)))
    raw_prov_attr = getattr(cfg, "hybrid_rescue_allowed_providers", ()) or ()
    if isinstance(raw_prov_attr, str):
        raw_prov_attr = (raw_prov_attr,)
    raw_providers = [str(p).strip() for p in raw_prov_attr if str(p).strip()]
    raw_ep_attr = getattr(cfg, "hybrid_rescue_allowed_endpoints", ()) or ()
    if isinstance(raw_ep_attr, str):
        raw_ep_attr = (raw_ep_attr,)
    raw_endpoints = [str(e).strip() for e in raw_ep_attr if str(e).strip()]
    consent_provider = str(
        getattr(cfg, "hybrid_consent_provider", "") or "").strip().lower()

    invalid_pattern = (
        any(not _is_valid_explicit_provider(p) for p in raw_providers)
        or any(not _is_valid_explicit_endpoint(e) for e in raw_endpoints)
        or (bool(consent_provider)
            and not _is_valid_explicit_provider(consent_provider))
    )
    configured_providers = {
        p.lower() for p in raw_providers if _is_valid_explicit_provider(p)}
    provider_constraint_conflict = invalid_pattern
    if consent_provider and not invalid_pattern:
        # WP-9618 consent provider is a hard constraint, never an addition.
        if configured_providers and consent_provider not in configured_providers:
            provider_constraint_conflict = True
            allowed_providers: set[str] = set()
        else:
            allowed_providers = {consent_provider}
    elif not invalid_pattern:
        allowed_providers = set(configured_providers)
    else:
        allowed_providers = set()
    explicit_provider_allowlist = bool(allowed_providers)
    endpoints = (
        {e.rstrip("/") for e in raw_endpoints if _is_valid_explicit_endpoint(e)}
        if not invalid_pattern else set())
    profiles = getattr(cfg, "profiles", None) or {}
    if isinstance(profiles, dict) and not provider_constraint_conflict:
        for body in profiles.values():
            if not isinstance(body, Mapping):
                continue
            prov = str(body.get("provider") or "").strip().lower()
            base = str(body.get("base_url") or "").strip()
            if not prov or not base:
                continue
            if (not _is_valid_explicit_provider(prov)
                    or not _is_valid_explicit_endpoint(base)):
                continue
            if consent_provider:
                if prov != consent_provider:
                    continue
            elif explicit_provider_allowlist and prov not in allowed_providers:
                continue
            endpoints.add(base.rstrip("/"))
            allowed_providers.add(prov)
    base = str(getattr(cfg, "base_url", "") or "").strip()
    prov = str(getattr(cfg, "provider", "") or "").strip().lower()
    provider_ok = (
        not provider_constraint_conflict
        and _is_valid_explicit_provider(prov)
        and _is_valid_explicit_endpoint(base)
        and (not consent_provider or prov == consent_provider)
        and (not explicit_provider_allowlist or prov in allowed_providers))
    if base and prov and provider_ok:
        endpoints.add(base.rstrip("/"))
        allowed_providers.add(prov)
    if provider_constraint_conflict or not allowed_providers or not endpoints:
        # Fail closed: never fall back to "*" or glob wildcards.
        allowed_providers = {"__no_allowed_provider__"}
        endpoints = {"__no_allowed_endpoint__"}
        local_only = True
    categories = tuple(getattr(
        cfg, "hybrid_rescue_allowed_categories",
        ("file_content", "history", "logs", "tool_output", "summary",
         "public")) or ())
    rule = op.OutboundRule(
        name="wp9613-scoped-rescue",
        categories=categories,
        providers=tuple(sorted(allowed_providers)),
        endpoints=tuple(sorted(endpoints)),
        upstreams=("*",),
        projects=("*",),
        paths=("*",),
        purposes=("inference",),
        channels=("hybrid",),
        max_sensitivity=str(getattr(
            cfg, "hybrid_rescue_max_sensitivity", "internal") or "internal"),
        allow_storage=False,
        retentions=("none",),
    )
    return op.OutboundPolicy(
        rules=(rule,), local_only=local_only, allow_narrowing=True,
        require_consent=True)


def check_cfg_rescue_consent(cfg: Any, provider: str = "") -> None:
    """Require the explicit WP-9618 hybrid consent mirror before any egress."""
    if cfg is None:
        raise RescueDenied(("wp9618_hybrid_consent_required",
                            "consent_missing"))
    if bool(getattr(cfg, "local_only", False)):
        raise RescueDenied(("local_only", "cfg_local_only"))
    if bool(getattr(cfg, "offline", False)):
        raise RescueDenied(("local_only", "offline"))
    from . import model_policy as mp
    consent = mp.consent_from_cfg(cfg)
    if consent is None or not consent.active():
        status = consent.status() if consent is not None else "missing"
        if consent is not None and consent.revoked:
            status = "revoked"
        raise RescueDenied(("wp9618_hybrid_consent_required",
                            "consent_" + status))
    want = str(provider or "").strip().lower()
    if consent.provider and want and consent.provider.lower() != want:
        raise RescueDenied(("consent_provider_mismatch",))
    cfg_provider = str(
        getattr(cfg, "hybrid_consent_provider", "") or "").strip().lower()
    if cfg_provider and want and cfg_provider != want:
        raise RescueDenied(("consent_provider_mismatch",))


def rescue_state_dir(cfg: Any, root: str | Path | None = None) -> Path:
    base = _workspace_root(root if root is not None else Path.cwd())
    return _validate_state_dir(base, base / ".pedacito" / "rescue")


def rescue_session_from_cfg(cfg: Any, root: str | Path | None = None, *,
                            transport: Callable[[ConsultationEnvelope], Any] | None = None,
                            offline: bool = False,
                            state_path: str | Path | None = None,
                            consent_store: Any = None,
                            audit: Any = None,
                            billing_ledger: Any = None,
                            clock: Callable[[], float] | None = None,
                            ) -> ScopedRescueSession:
    """Real application factory: cfg + project root -> durable rescue session.

    Binds WP-9625 outbound policy/audit + file-backed one-use consent store,
    WP-9618 hybrid consent mirror, and WP-9611 billing reservation/ledger.
    """
    from . import billing as billing_mod
    check_cfg_rescue_consent(cfg)
    op = _op()
    policy = outbound_policy_from_cfg(cfg)
    workspace_root = _workspace_root(
        root if root is not None else Path.cwd())
    state_dir = rescue_state_dir(cfg, workspace_root)
    if state_path is None:
        configured_state = str(
            getattr(cfg, "hybrid_rescue_state_path", "") or "").strip()
        pinned_state = state_dir / "state.json"
        if configured_state and "\x00" not in configured_state:
            configured_path = Path(configured_state)
            # A relative path inside .pedacito/rescue may relocate the state
            # file; absolute/traversal/symlink values stay ignored so this
            # config key can never escape the contained rescue directory.
            if not configured_path.is_absolute():
                try:
                    pinned_state = _validate_state_file(
                        workspace_root, state_dir,
                        state_dir / configured_path)
                except (RescueDenied, OSError, ValueError):
                    pinned_state = state_dir / "state.json"
    else:
        raw_state = str(state_path)
        if not raw_state.strip() or "\x00" in raw_state:
            raise RescueDenied(("invalid_state_path",))
        sp = Path(raw_state)
        if sp.is_absolute():
            raise RescueDenied(("state_path_outside_workspace",
                                "absolute_path_not_allowed"))
        pinned_state = state_dir / sp
    pinned_state = _validate_state_file(
        workspace_root, state_dir, pinned_state)
    pinned_lock = pinned_state.with_name(pinned_state.name + ".lock")
    durable_files = [
        state_dir / "state.json",
        state_dir / "state.json.lock",
        state_dir / "outbound_consent.json",
        state_dir / "outbound_consent.json.lock",
        state_dir / "audit.jsonl",
        state_dir / "billing_ledger.json",
        state_dir / "billing_ledger.json.lock",
        pinned_state,
        pinned_lock,
    ]
    seen_files: set[Path] = set()
    for durable_file in durable_files:
        if durable_file in seen_files:
            continue
        seen_files.add(durable_file)
        _validate_state_file(workspace_root, state_dir, durable_file)
    state_dir.mkdir(parents=True, exist_ok=True)
    _validate_state_dir(workspace_root, state_dir)
    try:
        for lock_name in ("state.json.lock", "outbound_consent.json.lock",
                          "billing_ledger.json.lock"):
            lpath = state_dir / lock_name
            lfd = os.open(
                str(lpath),
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600)
            os.close(lfd)
            try:
                os.chmod(lpath, 0o600)
            except OSError:
                pass
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RescueDenied((
                "state_path_symlink_not_allowed",)) from exc
    if consent_store is None:
        consent_store = op.ConsentStore(state_dir / "outbound_consent.json")
    if audit is None:
        audit = op.OutboundAudit(state_dir / "audit.jsonl")
    if billing_ledger is None:
        billing_ledger = billing_mod.current_ledger(cfg)
    if billing_ledger is None:
        billing_ledger = billing_mod.create_task_ledger(
            root_task_id=str(getattr(cfg, "_root_task_id", "") or "") or None,
            max_cost_usd=float(getattr(cfg, "max_cost", 0.0) or 0.0),
            strict=bool(getattr(cfg, "strict_cost_budget", False)
                        or (getattr(cfg, "max_cost", 0.0) or 0.0) > 0),
            workspace_root=workspace_root,
            ledger_path=(state_dir / "billing_ledger.json"))
    rescue_policy = rescue_policy_from_cfg(cfg)
    return ScopedRescueSession(
        rescue_policy, policy,
        allowed_providers=getattr(cfg, "hybrid_rescue_allowed_providers", ()) or (),
        max_cost_usd=rescue_policy.max_cost_usd,
        consent_store=consent_store, audit=audit, transport=transport,
        offline=offline or bool(getattr(cfg, "offline", False)), clock=clock,
        state_path=pinned_state, billing_cfg=cfg,
        billing_ledger=billing_ledger, workspace_root=workspace_root,
        consent_cfg=cfg)


def cfg_segments_from_params(cfg: Any, *,
                             segments: Any = None,
                             files: Any = None,
                             root: str | Path | None = None) -> tuple[tuple, dict]:
    """Build WP-9625 ContentSegments from preview spec params/files.

    When ``root`` is supplied every file path is resolved and contained under
    the workspace root; absolute paths, traversal and symlink escapes fail.
    """
    op = _op()
    project = str(getattr(cfg, "_rescue_project", "") or "")
    if not isinstance(files, (list, tuple)):
        if files is not None and segments is None:
            raise RescueDenied(("invalid_files",))
    if segments is None and files:
        segs = []
        sanitized_files = []
        for item in files:
            if isinstance(item, Mapping):
                path = str(item.get("path") or item.get("name") or "")
                if root is not None and path:
                    _contained_path(root, path)
                text = (item.get("text") if item.get("text") is not None
                        else item.get("content"))
                if text is None:
                    if root is not None:
                        resolved = _contained_path(
                            root, path, must_exist=True)
                    else:
                        resolved = Path(path)
                    try:
                        text = resolved.read_text(
                            encoding="utf-8", errors="replace")
                    except FileNotFoundError as exc:
                        raise RescueDenied(("file_not_found",)) from exc
                    except OSError as exc:
                        raise RescueDenied(("file_unreadable",)) from exc
                kind = str(item.get("kind") or "file_content")
                segs.append(op.make_segment(
                    str(item.get("id") or f"file:{path}"), kind,
                    str(text), path=path, project=project))
                clean_item: dict[str, Any] = {}
                for k in _SAFE_FILE_META_KEYS:
                    v = item.get(k)
                    if isinstance(v, str) and v:
                        clean_item[k] = v
                if "content" in item and "text" not in item:
                    clean_item["content"] = str(text)
                else:
                    clean_item["text"] = str(text)
                    if "content" in item:
                        clean_item["content"] = str(text)
                sanitized_files.append(clean_item)
            else:
                raw_path = str(item)
                if root is not None:
                    resolved = _contained_path(
                        root, raw_path, must_exist=True)
                    seg_path = resolved.relative_to(
                        _workspace_root(root)).as_posix()
                else:
                    resolved = Path(raw_path)
                    seg_path = raw_path
                try:
                    text = resolved.read_text(
                        encoding="utf-8", errors="replace")
                except FileNotFoundError as exc:
                    raise RescueDenied(("file_not_found",)) from exc
                except OSError as exc:
                    raise RescueDenied(("file_unreadable",)) from exc
                segs.append(op.make_segment(
                    f"file:{seg_path}", "file_content", text,
                    path=seg_path, project=project))
        return tuple(segs), {"files": sanitized_files} if all(
            isinstance(f, Mapping) for f in files) else {}
    segs = _coerce_segments(segments, project=project)
    return segs, {}


def rescue_local_verifier(root: Path, cfg: Any, command: str):
    """Run real local verification (loop.verify) for hosted advice.

    Never invokes hosted transport; returns evidence capped to a short tail.
    """
    from .loop import run_verify
    def _verify(advice: RescueAdvice) -> dict:
        if not str(command or "").strip():
            return {"passed": False, "evidence": "verify_command_required"}
        passed, output = run_verify(Path(root), str(command), cfg=cfg)
        text = str(output or "")
        return {"passed": bool(passed),
                "evidence": text[-2000:] if len(text) > 2000 else text}
    return _verify


def rescue_local_apply(root: Path, cfg: Any, apply_path: str = ""):
    """Write untrusted advice to an inert local artifact (never executes it)."""
    root_p = _workspace_root(root)
    if apply_path:
        # Validate now so caller-supplied escapes fail before any local write.
        _contained_path(root_p, apply_path)
    def _reject_symlinked_target(raw_target: Path) -> None:
        candidate = raw_target
        if not candidate.is_absolute():
            candidate = root_p / candidate
        try:
            rel = candidate.relative_to(root_p)
        except ValueError:
            return
        cur = root_p
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise RescueDenied((
                    "state_path_symlink_not_allowed",
                    "path_outside_workspace"))
    def _apply(advice: RescueAdvice) -> dict:
        if not str(advice.text or "").strip():
            raise RescueDenied(("empty_advice",))
        if apply_path:
            _reject_symlinked_target(Path(apply_path))
            target = _contained_path(root_p, apply_path)
        else:
            for rel_dir in (".pedacito", ".pedacito/rescue",
                            ".pedacito/rescue/applied"):
                dir_path = root_p / rel_dir
                if dir_path.is_symlink():
                    raise RescueDenied((
                        "state_path_symlink_not_allowed",
                        "state_path_outside_workspace"))
            raw_target = (root_p / ".pedacito" / "rescue" / "applied"
                          / f"{advice.consultation_id}.txt")
            _reject_symlinked_target(raw_target)
            target = _contained_path(
                root_p, raw_target.relative_to(root_p).as_posix())
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-check after mkdir in case a parent symlink changed.
            _reject_symlinked_target(target)
            if target.is_symlink():
                raise RescueDenied((
                    "state_path_symlink_not_allowed",
                    "path_outside_workspace"))
            resolved = target.resolve(strict=False)
            if resolved != root_p and root_p not in resolved.parents:
                raise RescueDenied(("path_outside_workspace",))
            target.write_text(str(advice.text), encoding="utf-8")
            if not target.is_file() or target.is_symlink():
                raise RescueDenied(("apply_write_failed",))
            size = target.stat().st_size
            if size <= 0:
                raise RescueDenied(("empty_applied_artifact",))
        except RescueError:
            raise
        except OSError as exc:
            raise RescueDenied(("apply_write_failed",)) from exc
        return {"applied_path": str(target), "consultation_id":
                advice.consultation_id, "bytes_written": size}
    return _apply


def rescue_local_model_runner(root: Path, cfg: Any, *, max_tokens: int = 512):
    """Real local retry runner over LLMClient on a local-only destination."""
    import copy as _copy
    def _runner(model: str, dest: Any) -> dict:
        from .llm import LLMClient
        if dest is None or not dest.is_local_endpoint():
            raise RescueDenied(("local_destination_required",))
        local_cfg = _copy.copy(cfg)
        endpoint = str(dest.endpoint or "").rstrip("/")
        if endpoint.endswith("/chat/completions"):
            endpoint = endpoint[:-len("/chat/completions")]
        local_cfg.base_url = endpoint
        local_cfg.model = str(model or dest.model or "")
        local_cfg.provider = "local"
        local_cfg.local_only = True
        local_cfg.hybrid_consent = False
        local_cfg.model_policy_mode = ""
        local_cfg.auto_route_allow_hosted = False
        for key in ("api_key", "api_key_env", "api_key_keyring", "api_key_ref"):
            try:
                setattr(local_cfg, key, "")
            except Exception:
                pass
        client = LLMClient(local_cfg)
        text = client.chat(
            [{"role": "user", "content": "Retry the blocked local task."}],
            max_tokens=int(max_tokens or 512), stream=False)
        return {"success": bool(text), "output": text}
    return _runner


def rescue_workflow_action(cfg: Any, root: str | Path, action: str,
                           params: Mapping[str, Any] | None = None, *,
                           transport: Callable[[ConsultationEnvelope], Any] | None = None,
                           clock: Callable[[], float] | None = None,
                           billing_ledger: Any = None) -> dict:
    """Shared application workflow used by CLI/TUI/GUI/campaign surfaces.

    Every action operates on the durable state under ``root/.pedacito/rescue``;
    a fresh process/session re-opens the same state so one-use consent cannot
    be replayed across restarts.
    """
    if params is not None and not isinstance(params, Mapping):
        raise RescueDenied(("invalid_params",))
    params = dict(params or {})
    root_path = _workspace_root(root)
    session = rescue_session_from_cfg(
        cfg, root_path, transport=transport,
        clock=clock, billing_ledger=billing_ledger)
    def _snapshot_paths() -> list[str]:
        raw_paths = params.get("snapshot_paths")
        if not isinstance(raw_paths, (list, tuple)):
            raise RescueDenied(("invalid_snapshot_paths",))
        return [_contained_relative(root_path, p) for p in raw_paths]
    op_name = str(action or "").strip().lower().replace("_", "-")
    if op_name == "preview":
        dest_raw = params.get("destination") or {}
        dest = _coerce_destination(dest_raw)
        check_cfg_rescue_consent(cfg, dest.provider)
        blocker_raw = params.get("blocker") or {
            "reason": params.get("reason") or "local_blocked",
            "local_model": params.get("local_model") or "",
            "evidence": params.get("evidence") or "",
            "attempts": params.get("attempts", 1)}
        if not isinstance(blocker_raw, Mapping):
            raise RescueDenied(("invalid_blocker",))
        blocker = RescueBlocker(
            reason=str(blocker_raw.get("reason") or ""),
            local_model=str(blocker_raw.get("local_model") or ""),
            evidence=str(blocker_raw.get("evidence") or ""),
            failed_models=tuple(blocker_raw.get("failed_models") or ()),
            attempts=int(blocker_raw.get("attempts", 1) or 1))
        segs, extra_files = cfg_segments_from_params(
            cfg, segments=params.get("segments"), files=params.get("files"),
            root=root_path)
        raw_extra = params.get("extra")
        if raw_extra is not None and not isinstance(raw_extra, Mapping):
            raise RescueDenied(("invalid_extra",))
        extra = (
            _canonicalize_json_value(raw_extra)
            if raw_extra is not None else {}
        )
        if extra_files:
            extra.update(extra_files)
        disk_paths: list[str] = []
        inline_files: dict[str, str] = {}
        raw_snapshots = params.get("snapshot_paths")
        if raw_snapshots is not None:
            if not isinstance(raw_snapshots, (list, tuple)):
                raise RescueDenied(("invalid_snapshot_paths",))
            for p in raw_snapshots:
                rel = _contained_relative(root_path, p)
                if rel not in disk_paths:
                    disk_paths.append(rel)
        raw_files = params.get("files")
        if raw_files is not None:
            if not isinstance(raw_files, (list, tuple)):
                raise RescueDenied(("invalid_files",))
            for f in raw_files:
                if isinstance(f, Mapping):
                    path_key = str(f.get("path") or f.get("name") or "")
                    inline_text = (
                        f.get("text") if f.get("text") is not None
                        else f.get("content"))
                    if inline_text is None:
                        rel = _contained_relative(root_path, path_key)
                        if rel not in disk_paths:
                            disk_paths.append(rel)
                    else:
                        if path_key:
                            rel = _contained_relative(root_path, path_key)
                        else:
                            rel = path_key
                        inline_files[rel] = str(inline_text)
                else:
                    rel = _contained_relative(root_path, f)
                    if rel not in disk_paths:
                        disk_paths.append(rel)
        merged_files = dict(inline_files)
        for rel in disk_paths:
            merged_files[rel] = None
        files_arg = merged_files or None
        pv = session.preview(
            blocker, destination=dest, segments=segs,
            extra=extra, files=files_arg,
            max_cost_usd=params.get("max_cost_usd"),
            project=str(params.get("project") or ""))
        return {"ok": True, "action": "preview",
                "preview": pv.to_dict(include_payload=True)}
    if op_name == "narrow":
        pv = session.narrow(
            str(params.get("preview_id") or ""),
            keep_segment_ids=params.get("keep_segment_ids"),
            allowed_categories=params.get("allowed_categories"))
        return {"ok": True, "action": "narrow",
                "preview": pv.to_dict(include_payload=True)}
    if op_name == "decline":
        out = session.decline(str(params.get("preview_id") or ""))
        return {"ok": True, "action": "decline", "outcome": out.to_dict()}
    if op_name in ("local-retry", "try-another-local"):
        runner = None
        dest_param = params.get("destination")
        if dest_param is None and params.get("run_local"):
            endpoint = str(getattr(cfg, "base_url", "") or "").strip()
            if endpoint:
                dest_param = {
                    "provider": "local",
                    "endpoint": endpoint,
                    "transport": "compatibility",
                    "model": str(params.get("model")
                                 or getattr(cfg, "model", "") or ""),
                    "local": True,
                }
        if params.get("run_local"):
            runner = rescue_local_model_runner(
                root_path, cfg, max_tokens=int(
                    params.get("max_tokens") or 512))
        result = session.try_another_local(
            str(params.get("model") or ""),
            destination=dest_param,
            runner=runner,
            preview=params.get("preview_id"))
        return {"ok": True, "action": "local-retry",
                "result": result.to_dict()}
    if op_name == "authorize":
        consent = session.authorize(
            str(params.get("preview_id") or ""),
            nonce=params.get("nonce"), ttl_s=params.get("ttl_s"))
        return {"ok": True, "action": "authorize",
                "consent": consent.to_dict()}
    if op_name == "dispatch":
        current_files = params.get("current_files")
        raw_snapshots = params.get("snapshot_paths")
        if raw_snapshots is not None and not isinstance(
                raw_snapshots, (list, tuple)):
            raise RescueDenied(("invalid_snapshot_paths",))
        if current_files is None and raw_snapshots:
            current_files = _snapshot_paths()
        elif isinstance(current_files, Mapping) and raw_snapshots:
            current_files = dict(current_files)
            for rel in _snapshot_paths():
                current_files[rel] = None
        outcome = session.dispatch(
            str(params.get("nonce") or params.get("consent") or ""),
            current_files=current_files,
            timeout=float(params.get("timeout") or 10.0))
        return {"ok": True, "action": "dispatch",
                "outcome": outcome.to_dict(),
                "preview_id": outcome.preview_id,
                "consultation_id": (outcome.advice.consultation_id
                                    if outcome.advice else "")}
    if op_name == "apply":
        if params.get("consultation_id"):
            # Rebuild a consulted outcome handle from durable state.
            stored = session._advices.get(str(params["consultation_id"]))
            if stored is None:
                raise RescueError(("unknown_advice",))
            target_advice = stored
        elif params.get("outcome"):
            raw = params["outcome"]
            adv_raw = raw.get("advice") if isinstance(raw, Mapping) else None
            if not isinstance(adv_raw, Mapping):
                return {"ok": True, "action": "apply",
                        "result": session.apply(raw).to_dict()}
            stored = session._advices.get(str(adv_raw.get("consultation_id") or ""))
            if stored is None:
                raise RescueError(("unknown_advice",))
            target_advice = stored
        else:
            raise RescueError(("consultation_id_required",))
        current_files = params.get("current_files")
        raw_snapshots = params.get("snapshot_paths")
        if raw_snapshots is not None and not isinstance(
                raw_snapshots, (list, tuple)):
            raise RescueDenied(("invalid_snapshot_paths",))
        if current_files is None and raw_snapshots:
            current_files = _snapshot_paths()
        elif isinstance(current_files, Mapping) and raw_snapshots:
            current_files = dict(current_files)
            for rel in _snapshot_paths():
                current_files[rel] = None
        apply_path = str(params.get("apply_path") or "")
        if apply_path:
            _contained_path(root_path, apply_path)
        result = session.apply(
            target_advice, current_files=current_files,
            local_apply=rescue_local_apply(root_path, cfg, apply_path),
            local_verifier=rescue_local_verifier(
                root_path, cfg, str(params.get("verify_command") or "")))
        return {"ok": bool(result.success), "action": "apply",
                "result": result.to_dict()}
    if op_name in ("state", "status"):
        return {
            "ok": True, "action": "status",
            "state_path": str(session.state_path or ""),
            "previews": {
                pid: {"status": pv.status,
                      "payload_hash": pv.payload_hash,
                      "route_hash": pv.route_hash,
                      "max_cost_usd": pv.max_cost_usd,
                      "estimated_upper_bound_usd":
                          pv.estimated_upper_bound_usd,
                      "narrowed_from": pv.narrowed_from,
                      "file_hashes": dict(pv.file_hashes)}
                for pid, pv in session._previews.items()},
            "consents": [c.to_dict() for c in session._consents.values()],
            "egress_calls": session.egress_calls,
            "egress_bytes": session.egress_bytes,
            "egress_cost_usd": session.egress_cost_usd,
        }
    raise RescueError(("unknown_rescue_action",))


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
    "rescue_policy_from_cfg",
    "outbound_policy_from_cfg",
    "check_cfg_rescue_consent",
    "rescue_state_dir",
    "rescue_session_from_cfg",
    "rescue_workflow_action",
    "rescue_local_verifier",
    "rescue_local_apply",
    "rescue_local_model_runner",
]
