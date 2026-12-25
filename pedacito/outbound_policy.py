"""Centralized outbound data classification and final-serialized send gate.

WP-9625.  Every outbound route -- direct, native, compatibility, delegated,
scheduled, retry, batch, cache, hybrid and cutover -- is meant to pass through
:class:`SendGate` before bytes leave the process.  The gate:

* evaluates project, workspace path, data category, purpose, actual provider /
  upstream, endpoint and storage/retention permissions;
* treats local-only policy as an absolute boundary (rules and consent can
  never widen it);
* preserves sensitivity/provenance labels through retrieval, tool output,
  summaries, attachments, session handoff and compaction, never downgrading an
  unknown label;
* serializes the payload once, inspects the exact final bytes (secrets,
  credential values, registered sensitive markers and excluded segments),
  hashes the bytes and route, and binds consent, quote and send to those hashes;
* keeps credential values out of content and only emits a credential header
  for the exact provider/endpoint it is bound to;
* rechecks current policy, payload hash, destination, upstream identity and
  redirects at send time, stopping before disclosure when any control fails;
* records audit metadata (categories, decisions, hashes, providers) without
  ever storing secrets or raw private content.

The module is intentionally import-light and uses the existing scanners in
:mod:`pedacito.security` / :mod:`pedacito.safety` lazily at inspection time.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import unquote, urlsplit, urlunsplit


class _ScannerUnavailable(Exception):
    """A required secret scanner could not be executed (fail closed)."""

VERSION = 1

DATA_CATEGORIES = frozenset({
    "public",
    "file_content",
    "history",
    "tool_output",
    "logs",
    "attachment",
    "summary",
    "secret",
    "credential",
    "unknown",
})

_CATEGORY_ALIASES = {
    "project": "file_content",
    "project_source": "file_content",
    "source": "file_content",
    "file": "file_content",
    "files": "file_content",
    "file_content": "file_content",
    "conversation": "history",
    "session": "history",
    "history": "history",
    "tool": "tool_output",
    "tool_result": "tool_output",
    "tool_output": "tool_output",
    "log": "logs",
    "logs": "logs",
    "attachment": "attachment",
    "attachments": "attachment",
    "summary": "summary",
    "secret": "secret",
    "secrets": "secret",
    "credential": "credential",
    "credentials": "credential",
    "unknown": "unknown",
    "public": "public",
}

_SENSITIVITY_RANK = {
    "public": 0,
    "internal": 1,
    "private": 2,
    "confidential": 3,
    "secret": 4,
    "unknown": 100,
}

NON_NARROWABLE_CATEGORIES = frozenset({"secret", "credential", "unknown"})

OUTBOUND_CHANNELS = (
    "direct",
    "native",
    "compatibility",
    "delegated",
    "scheduled",
    "retry",
    "batch",
    "cache",
    "hybrid",
    "cutover",
)

PROVENANCE_OPERATIONS = (
    "retrieval",
    "tool_output",
    "summary",
    "attachment",
    "session_handoff",
    "compaction",
)

_OPERATION_ALIASES = {
    "retrieval": "retrieval",
    "retrieve": "retrieval",
    "tool_output": "tool_output",
    "tool": "tool_output",
    "summary": "summary",
    "summarize": "summary",
    "attachment": "attachment",
    "handoff": "session_handoff",
    "session_handoff": "session_handoff",
    "compaction": "compaction",
    "compact": "compaction",
}

_AUTH_HEADER_NAMES = frozenset({
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "x-auth-token",
})

_TRANSPORT_KINDS = frozenset({"direct", "native", "compatibility", "gateway"})


class OutboundPolicyError(Exception):
    """Base error for the outbound gate. Messages never contain raw content."""

    kind = "outbound_error"

    def __init__(self, reasons: Iterable[str] | str = (),
                 *, decision: "OutboundDecision | None" = None) -> None:
        if isinstance(reasons, str):
            reasons = (reasons,)
        self.reasons = tuple(str(r) for r in reasons if str(r))
        self.decision = decision
        detail = ", ".join(self.reasons) or self.kind
        super().__init__(f"outbound blocked: {detail}")


class OutboundBlocked(OutboundPolicyError):
    kind = "blocked"


class ContentChangedError(OutboundBlocked):
    kind = "content_changed"


class DestinationChangedError(OutboundBlocked):
    kind = "destination_changed"


class CredentialBoundaryError(OutboundBlocked):
    kind = "credential_boundary"


class ConsentRequiredError(OutboundBlocked):
    kind = "consent_required"


# ---------------------------------------------------------------------------
# Small canonicalization helpers
# ---------------------------------------------------------------------------

def normalize_category(value: Any) -> str:
    key = str(value or "").strip().lower().replace("-", "_")
    return _CATEGORY_ALIASES.get(key, "unknown")


def normalize_categories(values: Iterable[Any] | str | None) -> frozenset[str]:
    if isinstance(values, str):
        values = (values,)
    out = {normalize_category(v) for v in (values or ())}
    return frozenset(out)


def normalize_sensitivity(value: Any) -> str:
    key = str(value or "internal").strip().lower()
    return key if key in _SENSITIVITY_RANK else "unknown"


def sensitivity_rank(value: Any) -> int:
    return _SENSITIVITY_RANK[normalize_sensitivity(value)]


def _normalize_operation(value: Any) -> str:
    key = str(value or "").strip().lower().replace("-", "_")
    return _OPERATION_ALIASES.get(key, "")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(str(text or "").encode("utf-8", "replace"))


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _sha256_json(value: Any) -> str:
    return _sha256_bytes(_canonical_json(value))


def serialize_payload(payload: Any) -> bytes:
    """The one canonical serialization inspected and transmitted by the gate.

    Dict/list payloads are serialized as sorted compact UTF-8 JSON so the hash
    is stable across restarts.  Bytes are accepted as an exact pre-serialized
    body; text is UTF-8 encoded.
    """
    if isinstance(payload, bytes):
        return bytes(payload)
    if isinstance(payload, bytearray):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return _canonical_json(payload)


def normalize_endpoint(url: str) -> str:
    """Normalize an endpoint for identity comparisons (never for auth).

    Credentials in URL userinfo, query strings and fragments are discarded
    from the identity.  Callers that put credentials in a URL are rejected by
    evaluation.
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.rstrip("/")
    if not parts.scheme or not parts.hostname:
        return raw.rstrip("/")
    scheme = parts.scheme.lower()
    host = parts.hostname.lower().rstrip(".")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = ""
    try:
        if parts.port and not (
            (scheme == "http" and parts.port == 80)
            or (scheme == "https" and parts.port == 443)
        ):
            port = f":{parts.port}"
    except ValueError:
        port = ""
    path = (parts.path or "").rstrip("/")
    return urlunsplit((scheme, f"{host}{port}", path, "", ""))


def endpoint_host(url: str) -> str:
    try:
        return (urlsplit(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _has_traversal_segment(value: str) -> bool:
    raw = str(value or "").replace("\\", "/")
    decoded = raw
    for _ in range(3):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    for candidate in (raw, decoded):
        if any(part == ".." for part in candidate.split("/")):
            return True
    return False


def _safe_rel_path(value: str) -> str | None:
    raw = str(value or "").replace("\\", "/")
    if "\x00" in raw or _has_traversal_segment(raw):
        return None
    normalized = posixpath.normpath(raw)
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized == ".":
        normalized = ""
    if normalized == ".." or normalized.startswith("../"):
        return None
    return normalized


def endpoint_validation_error(url: str) -> str:
    """Return a safe reason when a URL may not be used as an endpoint."""
    raw = str(url or "").strip()
    if not raw:
        return "invalid_endpoint"
    if any(ord(ch) < 0x20 or ch == "\x7f" for ch in raw):
        return "invalid_endpoint"
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "invalid_endpoint"
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return "invalid_endpoint"
    if (parts.username is not None or parts.password is not None
            or "@" in parts.netloc):
        return "endpoint_userinfo"
    if parts.query or "?" in raw:
        return "endpoint_query"
    if parts.fragment or "#" in raw:
        return "endpoint_fragment"
    if _has_traversal_segment(parts.path):
        return "endpoint_path_traversal"
    try:
        _ = parts.port
    except ValueError:
        return "invalid_endpoint"
    return ""


def _endpoint_display(url: str) -> str:
    """Safe display form: never includes userinfo, query or fragment."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    if any(ord(ch) < 0x20 or ch == "\x7f" for ch in raw):
        return "<invalid-endpoint>"
    if "://" not in raw:
        if any(ch in raw for ch in "@?#"):
            return "<invalid-endpoint>"
        host_part = raw.split("/", 1)[0]
        return host_part[:200] or "<invalid-endpoint>"
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "<invalid-endpoint>"
    if not parts.scheme or not parts.hostname:
        return "<invalid-endpoint>"
    host = parts.hostname.lower().rstrip(".")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = ""
    try:
        if parts.port:
            port = f":{parts.port}"
    except ValueError:
        port = ""
    return urlunsplit((parts.scheme.lower(), f"{host}{port}",
                       (parts.path or "").rstrip("/"), "", ""))


def _endpoint_matches(endpoint: str, pattern: str) -> bool:
    """Match an endpoint against URL prefix, origin, host or wildcard forms."""
    pat = str(pattern or "").strip()
    ep = str(endpoint or "").strip()
    if not pat:
        return False
    if _has_traversal_segment(pat) or _has_traversal_segment(ep):
        return False
    if "://" in ep and endpoint_validation_error(ep):
        return False
    if "://" in pat and endpoint_validation_error(pat):
        return False
    if pat == "*":
        return True
    if pat.startswith(".") or pat.startswith("*."):
        try:
            from . import providers
            return providers.host_matches(endpoint_host(ep), pat)
        except Exception:
            host = endpoint_host(ep)
            if pat.startswith("*."):
                pat = pat[1:]
            return host.endswith(pat) and len(host) > len(pat)
    if "://" not in pat:
        host = endpoint_host(ep)
        try:
            from . import providers
            if providers.host_matches(host, pat):
                return True
        except Exception:
            if host == pat.lower().rstrip("."):
                return True
        return False
    norm_pat = normalize_endpoint(pat)
    norm_ep = normalize_endpoint(ep)
    if not norm_pat or not norm_ep:
        return False
    return norm_ep == norm_pat or norm_ep.startswith(norm_pat + "/")


def _match_patterns(value: str, patterns: Iterable[str], *,
                    casefold: bool = True) -> bool:
    val = str(value or "")
    if casefold:
        val = val.lower()
    for raw in patterns or ():
        pat = str(raw or "")
        if casefold:
            pat = pat.lower()
        if not pat:
            continue
        if pat == "*" or fnmatch.fnmatchcase(val, pat):
            return True
    return False


def _match_path(path: str, patterns: Iterable[str]) -> bool:
    raw_value = str(path or "").replace("\\", "/")
    if "\x00" in raw_value or _has_traversal_segment(raw_value):
        return False
    value = _safe_rel_path(raw_value)
    if value is None:
        return False
    for raw in patterns or ():
        raw_pat = str(raw or "").replace("\\", "/")
        if not raw_pat or _has_traversal_segment(raw_pat):
            continue
        if raw_pat.startswith("./"):
            raw_pat = raw_pat[2:]
        if raw_pat == "*" or raw_pat == "**":
            return True
        if raw_pat.endswith("/**"):
            prefix = _safe_rel_path(raw_pat[:-3].rstrip("/"))
            if prefix is None:
                continue
            if value == prefix or value.startswith(prefix + "/"):
                return True
        if fnmatch.fnmatchcase(value, raw_pat):
            return True
    return False


def _path_is_sensitive(path: str) -> bool:
    if not path:
        return False
    try:
        from . import security
        return bool(security.is_sensitive_path(Path(str(path))))
    except Exception:
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1].lower()
        return name.startswith(".env") or name.endswith((
            ".pem", ".key", ".p12", ".pfx", ".keystore"))


def _secret_kinds(text: str) -> list[str]:
    """Union of existing secret scanners; raises on scanner failure.

    Callers must translate :class:`_ScannerUnavailable` into a blocking
    ``secret_scanner_unavailable`` decision (fail closed).
    """
    kinds: set[str] = set()
    if not text:
        return []
    try:
        from . import security
        for finding in security.scan_text_for_secrets(
                text, "<outbound-final>"):
            kinds.add(str(getattr(finding, "kind", "secret") or "secret"))
    except Exception as exc:
        raise _ScannerUnavailable("security scanner failed") from exc
    try:
        from . import safety
        if safety.has_secret(text):
            kinds.add("redaction_rule")
    except Exception as exc:
        raise _ScannerUnavailable("safety scanner failed") from exc
    return sorted(kinds)


# ---------------------------------------------------------------------------
# Classification and provenance
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SensitivityLabel:
    """Content-free classification/provenance metadata.

    ``categories`` and ``provenance`` only ever grow.  Combining an unknown
    label with a known one stays unknown and at maximum sensitivity.
    """

    categories: frozenset[str] = frozenset({"unknown"})
    sensitivity: str = "unknown"
    provenance: tuple[str, ...] = ()
    project: str = ""
    paths: tuple[str, ...] = ()
    known: bool = False
    source_kind: str = ""
    scanner_unavailable: bool = False

    def __post_init__(self) -> None:
        cats = normalize_categories(self.categories)
        if not cats:
            cats = frozenset({"unknown"})
        object.__setattr__(self, "categories", frozenset(cats))
        sens = normalize_sensitivity(self.sensitivity)
        if "unknown" in cats or not self.known:
            sens = "unknown"
        object.__setattr__(self, "sensitivity", sens)
        if "unknown" in cats:
            object.__setattr__(self, "known", False)
        prov = tuple(sorted({
            str(p).strip()[:200] for p in (self.provenance or ())
            if str(p).strip()
        }))
        object.__setattr__(self, "provenance", prov)
        object.__setattr__(self, "paths",
                           tuple(sorted({str(p) for p in (self.paths or ())
                                         if str(p)})))
        object.__setattr__(self, "project", str(self.project or "")[:300])
        object.__setattr__(self, "source_kind", str(self.source_kind or "")[:80])

    def to_dict(self) -> dict:
        return {
            "categories": sorted(self.categories),
            "sensitivity": self.sensitivity,
            "provenance": list(self.provenance),
            "project": self.project,
            "paths": list(self.paths),
            "known": bool(self.known),
            "source_kind": self.source_kind,
            "scanner_unavailable": bool(self.scanner_unavailable),
        }


def _kind_category(kind: Any) -> str:
    key = str(kind or "").strip().lower().replace("-", "_")
    if key in ("retrieval", "retrieve"):
        return "file_content"
    return _CATEGORY_ALIASES.get(key, "unknown")


def classify_text(
    kind: str,
    text: str = "",
    *,
    path: str | None = None,
    project: str = "",
    source: str = "",
    extra_categories: Iterable[str] = (),
    sensitivity: str | None = None,
) -> SensitivityLabel:
    """Classify a piece of content without retaining the content itself."""
    cat = _kind_category(kind)
    cats = {cat} if cat else {"unknown"}
    cats.update(normalize_categories(extra_categories))
    known = "unknown" not in cats
    sens = normalize_sensitivity(sensitivity) if sensitivity else "internal"
    paths: list[str] = []
    if path:
        paths.append(str(path).replace("\\", "/"))
        if _path_is_sensitive(str(path)):
            cats.add("secret")
            sens = "secret"
    body = str(text or "")
    scanner_unavailable = False
    if body:
        try:
            if _secret_kinds(body):
                cats.add("secret")
                sens = "secret"
        except _ScannerUnavailable:
            cats.add("unknown")
            known = False
            sens = "unknown"
            scanner_unavailable = True
    if "unknown" in cats:
        known = False
        sens = "unknown"
    if "public" in cats and len(cats) == 1:
        sens = "public" if sensitivity is None else sens
    if "secret" in cats or "credential" in cats:
        sens = "secret"
    if not known:
        cats.add("unknown")
        sens = "unknown"
    prov_source = str(source or path or "").strip()
    provenance = (f"{kind}:{prov_source}" if prov_source else str(kind),)
    return SensitivityLabel(
        categories=frozenset(cats),
        sensitivity=sens,
        provenance=provenance,
        project=project,
        paths=tuple(paths),
        known=known,
        source_kind=str(kind or ""),
        scanner_unavailable=scanner_unavailable,
    )


def merge_labels(*labels: SensitivityLabel | None,
                 operation: str | None = None) -> SensitivityLabel:
    """Union labels for summaries, attachments, handoff and compaction."""
    present = [lab for lab in labels if isinstance(lab, SensitivityLabel)]
    if not present:
        return SensitivityLabel()
    cats: set[str] = set()
    prov: set[str] = set()
    paths: set[str] = set()
    projects: list[str] = []
    known = True
    sens = "public"
    source_kinds: list[str] = []
    scanner_unavailable = False
    for lab in present:
        cats.update(lab.categories)
        prov.update(lab.provenance)
        paths.update(lab.paths)
        if lab.project and lab.project not in projects:
            projects.append(lab.project)
        if not lab.known or "unknown" in lab.categories:
            known = False
        if lab.scanner_unavailable:
            scanner_unavailable = True
        if sensitivity_rank(lab.sensitivity) > sensitivity_rank(sens):
            sens = lab.sensitivity
        if lab.source_kind and lab.source_kind not in source_kinds:
            source_kinds.append(lab.source_kind)
    op = _normalize_operation(operation) if operation else ""
    if operation and not op:
        # Unknown provenance operation must not downgrade or vanish silently.
        prov.add("operation:unknown")
    if op:
        prov.add(f"operation:{op}")
    if not known or "unknown" in cats:
        known = False
        sens = "unknown"
    if "secret" in cats or "credential" in cats:
        sens = "secret" if sensitivity_rank(sens) < 4 else sens
    return SensitivityLabel(
        categories=frozenset(cats or {"unknown"}),
        sensitivity=sens,
        provenance=tuple(prov),
        project="|".join(sorted(projects)) if len(projects) > 1
        else (projects[0] if projects else ""),
        paths=tuple(paths),
        known=known,
        source_kind="|".join(source_kinds)[:80],
        scanner_unavailable=scanner_unavailable,
    )


def propagate_label(label: SensitivityLabel, operation: str,
                    *additional: SensitivityLabel | None) -> SensitivityLabel:
    """Carry a label through a context transformation without any downgrade."""
    return merge_labels(label, *additional, operation=operation)


def through_retrieval(label: SensitivityLabel,
                      *additional: SensitivityLabel | None) -> SensitivityLabel:
    return propagate_label(label, "retrieval", *additional)


def through_tool_output(label: SensitivityLabel,
                        *additional: SensitivityLabel | None) -> SensitivityLabel:
    return propagate_label(label, "tool_output", *additional)


def through_summary(label: SensitivityLabel,
                    *additional: SensitivityLabel | None) -> SensitivityLabel:
    return propagate_label(label, "summary", *additional)


def through_attachment(label: SensitivityLabel,
                       *additional: SensitivityLabel | None) -> SensitivityLabel:
    return propagate_label(label, "attachment", *additional)


def through_handoff(label: SensitivityLabel,
                    *additional: SensitivityLabel | None) -> SensitivityLabel:
    return propagate_label(label, "session_handoff", *additional)


def through_compaction(label: SensitivityLabel,
                       *additional: SensitivityLabel | None) -> SensitivityLabel:
    return propagate_label(label, "compaction", *additional)


@dataclass(frozen=True)
class ContentSegment:
    """A labelled content piece.  Raw text is excluded from repr/audit."""

    id: str
    kind: str
    text: str = field(default="", repr=False)
    label: SensitivityLabel = field(default_factory=SensitivityLabel)
    role: str = "user"
    name: str = ""

    @property
    def content_hash(self) -> str:
        return _sha256_text(self.text)

    def to_dict(self) -> dict:
        return {
            "id": str(self.id)[:200],
            "kind": str(self.kind)[:80],
            "categories": sorted(self.label.categories),
            "sensitivity": self.label.sensitivity,
            "provenance": list(self.label.provenance),
            "content_hash": self.content_hash,
            "chars": len(self.text),
        }


def make_segment(
    segment_id: str,
    kind: str,
    text: str,
    *,
    path: str | None = None,
    project: str = "",
    source: str = "",
    role: str = "user",
    name: str = "",
    label: SensitivityLabel | None = None,
    extra_categories: Iterable[str] = (),
) -> ContentSegment:
    lab = label or classify_text(
        kind, text, path=path, project=project, source=source,
        extra_categories=extra_categories)
    return ContentSegment(
        id=str(segment_id), kind=str(kind), text=str(text or ""), label=lab,
        role=str(role or "user"), name=str(name or ""))


def narrow_segments(
    segments: Iterable[ContentSegment],
    allowed_categories: Iterable[str],
    *,
    allowed_sensitivity: str = "internal",
) -> tuple[tuple[ContentSegment, ...], tuple[ContentSegment, ...]]:
    """Split segments into (kept, dropped) using conservative labels.

    A mixed segment is dropped whole when any of its categories is forbidden.
    Unknown labels are never kept unless explicitly allowed by the caller's
    category set (the policy engine itself refuses unknown broadening).
    """
    allowed = normalize_categories(allowed_categories)
    max_rank = sensitivity_rank(allowed_sensitivity)
    kept: list[ContentSegment] = []
    dropped: list[ContentSegment] = []
    for seg in segments or ():
        lab = seg.label
        ok = (
            lab.known
            and lab.categories
            and "unknown" not in lab.categories
            and lab.categories <= allowed
            and sensitivity_rank(lab.sensitivity) <= max_rank
        )
        (kept if ok else dropped).append(seg)
    return tuple(kept), tuple(dropped)


def messages_from_segments(
    segments: Iterable[ContentSegment],
    *,
    extra: Mapping[str, Any] | None = None,
) -> dict:
    """Build a plain OpenAI-style payload from kept segments."""
    messages = []
    for seg in segments or ():
        message: dict[str, Any] = {
            "role": seg.role or "user",
            "content": seg.text,
        }
        if seg.name:
            message["name"] = seg.name
        messages.append(message)
    payload: dict[str, Any] = {"messages": messages}
    if extra:
        payload.update(dict(extra))
    # Caller extra can never replace the narrowed/kept messages.
    payload["messages"] = messages
    return payload


# ---------------------------------------------------------------------------
# Destination, policy and evaluation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Destination:
    provider: str
    endpoint: str
    upstream: str = ""
    transport: str = "compatibility"
    model: str = ""
    local: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", str(self.provider or "").strip())
        object.__setattr__(self, "endpoint", str(self.endpoint or "").strip())
        object.__setattr__(self, "upstream", str(self.upstream or "").strip())
        object.__setattr__(self, "transport",
                           str(self.transport or "compatibility").strip().lower())
        object.__setattr__(self, "model", str(self.model or "").strip())

    def normalized_endpoint(self) -> str:
        return normalize_endpoint(self.endpoint)

    def is_local_endpoint(self) -> bool:
        """True only when the actual endpoint host is local AND provider is not
        hosted. ``local=True`` or a local provider label can never override a
        remote endpoint URL."""
        host = endpoint_host(self.endpoint)
        if not host:
            return False
        try:
            from . import security
            host_is_local = bool(security.is_private_host(host))
        except Exception:
            host_is_local = host in (
                "localhost", "127.0.0.1", "::1", "0.0.0.0")
        if not host_is_local:
            return False
        prov = self.provider.lower()
        try:
            from . import providers
            if prov in providers.hosted_provider_ids(include_gateway=True):
                return False
            if self.local is False:
                return False
            if self.local is True:
                return True
            if providers.is_local_runtime_label(prov):
                return True
        except Exception:
            if self.local is False:
                return False
            if self.local is True:
                return True
        return True

    def fingerprint(self) -> str:
        return _sha256_json({
            "provider": self.provider.lower(),
            "endpoint": self.normalized_endpoint(),
            "upstream": self.upstream.lower(),
            "transport": self.transport,
            "model": self.model,
            "local": self.is_local_endpoint(),
        })

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "endpoint": _endpoint_display(self.endpoint),
            "upstream": self.upstream,
            "transport": self.transport,
            "model": self.model,
            "local": self.is_local_endpoint(),
            "fingerprint": self.fingerprint(),
        }


@dataclass(frozen=True)
class CredentialBinding:
    """A transport credential bound to one provider and endpoint set."""

    id: str
    provider: str
    endpoints: tuple[str, ...]
    header_name: str = "Authorization"
    secret: str = field(default="", repr=False)
    header_template: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", str(self.id or "").strip())
        object.__setattr__(self, "provider",
                           str(self.provider or "").strip().lower())
        object.__setattr__(
            self, "endpoints",
            tuple(str(e).strip() for e in (self.endpoints or ()) if str(e).strip()))
        object.__setattr__(self, "header_name",
                           str(self.header_name or "Authorization").strip())
        object.__setattr__(self, "header_template",
                           str(self.header_template or "").strip())

    def header_value(self) -> str:
        template = self.header_template
        if not template:
            template = ("Bearer {secret}"
                        if self.header_name.lower() == "authorization"
                        else "{secret}")
        return template.replace("{secret}", self.secret)

    def matches_destination(self, dest: Destination) -> bool:
        if self.provider != dest.provider.lower():
            return False
        return any(_endpoint_matches(dest.endpoint, ep)
                   for ep in self.endpoints)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "provider": self.provider,
            "endpoints": [_endpoint_display(e) for e in self.endpoints],
            "header_name": self.header_name,
            "secret_sha256": _sha256_text(self.secret)[:16] if self.secret else "",
        }


@dataclass(frozen=True)
class OutboundRule:
    """Permissions for a matching destination/context tuple."""

    name: str
    categories: frozenset[str] = frozenset()
    providers: tuple[str, ...] = ("*",)
    endpoints: tuple[str, ...] = ("*",)
    upstreams: tuple[str, ...] = ("*",)
    projects: tuple[str, ...] = ("*",)
    paths: tuple[str, ...] = ("*",)
    purposes: tuple[str, ...] = ("*",)
    channels: tuple[str, ...] = ("*",)
    allow_storage: bool = False
    retentions: tuple[str, ...] = ("none",)
    max_sensitivity: str = "internal"
    allow_unknown: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", str(self.name or "rule"))
        object.__setattr__(self, "categories",
                           normalize_categories(self.categories))
        for field_name in ("providers", "endpoints", "upstreams", "projects",
                           "paths", "purposes", "channels", "retentions"):
            values = getattr(self, field_name)
            if isinstance(values, str):
                values = (values,)
            cleaned = tuple(str(v) for v in (values or ()) if str(v))
            if not cleaned and field_name != "retentions":
                cleaned = ("*",)
            object.__setattr__(self, field_name, cleaned)
        object.__setattr__(self, "max_sensitivity",
                           normalize_sensitivity(self.max_sensitivity))

    def matches_route(self, request: "OutboundRequest") -> bool:
        dest = request.destination
        if not _match_patterns(dest.provider, self.providers):
            return False
        if not _match_patterns(dest.upstream, self.upstreams):
            return False
        if not any(_endpoint_matches(dest.endpoint, pat)
                   for pat in self.endpoints):
            return False
        if not _match_patterns(request.purpose, self.purposes):
            return False
        if not _match_patterns(request.channel, self.channels):
            return False
        projects: set[str] = set()
        if request.project:
            projects.add(request.project)
        for lab in request.all_labels:
            if lab.project:
                for part in lab.project.split("|"):
                    part = part.strip()
                    if part:
                        projects.add(part)
        if projects:
            if not all(_match_patterns(proj, self.projects)
                       for proj in projects):
                return False
        elif not _match_patterns("", self.projects):
            return False
        paths = request.all_paths
        if self.paths != ("*",):
            if paths:
                if not all(_match_path(p, self.paths) for p in paths):
                    return False
            else:
                return False
        if request.storage and not self.allow_storage:
            return False
        if str(request.retention or "none").lower() not in {
                r.lower() for r in self.retentions}:
            return False
        return True

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "categories": sorted(self.categories),
            "providers": list(self.providers),
            "endpoints": [_endpoint_display(e) for e in self.endpoints],
            "upstreams": list(self.upstreams),
            "projects": list(self.projects),
            "paths": list(self.paths),
            "purposes": list(self.purposes),
            "channels": list(self.channels),
            "allow_storage": bool(self.allow_storage),
            "retentions": list(self.retentions),
            "max_sensitivity": self.max_sensitivity,
            "allow_unknown": bool(self.allow_unknown),
        }


@dataclass(frozen=True)
class OutboundPolicy:
    rules: tuple[OutboundRule, ...] = ()
    local_only: bool = False
    allow_narrowing: bool = True
    require_consent: bool = True
    quote_ttl_s: float = 300.0
    credentials: tuple[CredentialBinding, ...] = ()
    sensitive_markers: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        rules = tuple(r for r in (self.rules or ())
                      if isinstance(r, OutboundRule))
        object.__setattr__(self, "rules", rules)
        object.__setattr__(self, "local_only", bool(self.local_only))
        object.__setattr__(self, "allow_narrowing", bool(self.allow_narrowing))
        object.__setattr__(self, "require_consent", bool(self.require_consent))
        try:
            ttl = float(self.quote_ttl_s)
        except (TypeError, ValueError):
            ttl = 300.0
        object.__setattr__(self, "quote_ttl_s", max(1.0, ttl))
        creds = tuple(c for c in (self.credentials or ())
                      if isinstance(c, CredentialBinding))
        object.__setattr__(self, "credentials", creds)
        markers: dict[str, tuple[str, ...]] = {}
        raw_markers = self.sensitive_markers or {}
        if isinstance(raw_markers, Mapping):
            for cat, values in raw_markers.items():
                ncat = normalize_category(cat)
                if isinstance(values, str):
                    values = (values,)
                tokens = tuple(str(v) for v in (values or ()) if str(v))
                if tokens:
                    markers[ncat] = tuple(sorted(set(tokens)))
        object.__setattr__(self, "sensitive_markers", markers)

    def credential(self, credential_id: str) -> CredentialBinding | None:
        cid = str(credential_id or "")
        if not cid:
            return None
        for binding in self.credentials:
            if binding.id == cid:
                return binding
        return None

    def to_dict(self) -> dict:
        """Safe policy metadata (no credential secrets or marker values)."""
        return {
            "local_only": self.local_only,
            "allow_narrowing": self.allow_narrowing,
            "require_consent": self.require_consent,
            "quote_ttl_s": self.quote_ttl_s,
            "rules": [r.to_dict() for r in self.rules],
            "credentials": [c.to_dict() for c in self.credentials],
            "sensitive_markers": {
                cat: {"count": len(vals),
                      "sha256": _sha256_json(list(vals))[:16]}
                for cat, vals in sorted(self.sensitive_markers.items())
            },
        }


@dataclass(frozen=True)
class OutboundRequest:
    destination: Destination
    purpose: str = "inference"
    channel: str = "direct"
    project: str = ""
    paths: tuple[str, ...] = ()
    categories: frozenset[str] = frozenset()
    labels: tuple[SensitivityLabel, ...] = ()
    segments: tuple[ContentSegment, ...] = field(
        default=(), repr=False, compare=False)
    sensitivity: str = ""
    storage: bool = False
    retention: str = "none"
    credential_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "purpose",
                           str(self.purpose or "inference").strip().lower())
        object.__setattr__(self, "channel",
                           str(self.channel or "direct").strip().lower())
        object.__setattr__(self, "project", str(self.project or ""))
        if isinstance(self.paths, str):
            paths = (self.paths,)
        else:
            paths = tuple(str(p) for p in (self.paths or ()) if str(p))
        object.__setattr__(self, "paths", paths)
        object.__setattr__(self, "categories",
                           normalize_categories(self.categories))
        labels = tuple(l for l in (self.labels or ())
                       if isinstance(l, SensitivityLabel))
        object.__setattr__(self, "labels", labels)
        segments = tuple(s for s in (self.segments or ())
                         if isinstance(s, ContentSegment))
        object.__setattr__(self, "segments", segments)
        object.__setattr__(self, "sensitivity",
                           normalize_sensitivity(self.sensitivity)
                           if self.sensitivity else "")
        object.__setattr__(self, "storage", bool(self.storage))
        object.__setattr__(self, "retention",
                           str(self.retention or "none").strip().lower())
        object.__setattr__(self, "credential_id",
                           str(self.credential_id or "").strip())

    @property
    def all_labels(self) -> tuple[SensitivityLabel, ...]:
        out = list(self.labels)
        out.extend(seg.label for seg in self.segments)
        return tuple(out)

    @property
    def all_categories(self) -> frozenset[str]:
        cats = set(self.categories)
        for lab in self.all_labels:
            cats.update(lab.categories)
        return frozenset(cats)

    @property
    def all_paths(self) -> tuple[str, ...]:
        paths = set(self.paths)
        for lab in self.all_labels:
            paths.update(lab.paths)
        return tuple(sorted(paths))

    @property
    def all_projects(self) -> tuple[str, ...]:
        projects: set[str] = set()
        if self.project:
            projects.add(self.project)
        for lab in self.all_labels:
            if lab.project:
                for part in lab.project.split("|"):
                    part = part.strip()
                    if part:
                        projects.add(part)
        return tuple(sorted(projects))

    @property
    def effective_sensitivity(self) -> str:
        parts: list[str] = []
        if self.sensitivity:
            parts.append(normalize_sensitivity(self.sensitivity))
        parts.extend(lab.sensitivity for lab in self.all_labels)
        if not parts:
            return "unknown"
        sens = parts[0]
        for candidate in parts[1:]:
            if sensitivity_rank(candidate) > sensitivity_rank(sens):
                sens = candidate
        if any(sensitivity_rank(p) >= 100 for p in parts):
            return "unknown"
        return sens

    def route_hash(self) -> str:
        dest = self.destination
        return _sha256_json({
            "provider": dest.provider.lower(),
            "endpoint": dest.normalized_endpoint(),
            "upstream": dest.upstream.lower(),
            "transport": dest.transport,
            "model": dest.model,
            "local": dest.is_local_endpoint(),
            "purpose": self.purpose,
            "channel": self.channel,
            "storage": self.storage,
            "retention": self.retention,
            "credential_id": self.credential_id,
            "project": self.project,
            "all_projects": list(self.all_projects),
            "all_paths": list(self.all_paths),
            "all_categories": sorted(self.all_categories),
            "effective_sensitivity": self.effective_sensitivity,
        })

    def to_dict(self) -> dict:
        return {
            "destination": self.destination.to_dict(),
            "purpose": self.purpose,
            "channel": self.channel,
            "project": self.project,
            "paths": list(self.paths),
            "categories": sorted(self.all_categories),
            "sensitivity": self.effective_sensitivity,
            "storage": self.storage,
            "retention": self.retention,
            "credential_id": self.credential_id,
            "route_hash": self.route_hash(),
        }


@dataclass(frozen=True)
class OutboundDecision:
    action: str
    allowed: bool
    allowed_categories: frozenset[str]
    blocked_categories: frozenset[str]
    allowed_sensitivity: str
    reasons: tuple[str, ...]
    rules: tuple[str, ...]
    route_hash: str
    provider: str
    endpoint_host: str
    upstream: str
    transport: str
    channel: str
    purpose: str
    storage: bool
    retention: str
    local: bool

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "allowed": bool(self.allowed),
            "allowed_categories": sorted(self.allowed_categories),
            "blocked_categories": sorted(self.blocked_categories),
            "allowed_sensitivity": self.allowed_sensitivity,
            "reasons": list(self.reasons),
            "rules": list(self.rules),
            "route_hash": self.route_hash,
            "provider": self.provider,
            "endpoint_host": self.endpoint_host,
            "upstream": self.upstream,
            "transport": self.transport,
            "channel": self.channel,
            "purpose": self.purpose,
            "storage": bool(self.storage),
            "retention": self.retention,
            "local": bool(self.local),
        }


def _deny(request: OutboundRequest, reasons: Iterable[str], *,
          rules: Iterable[str] = (),
          allowed_categories: Iterable[str] = (),
          blocked_categories: Iterable[str] = (),
          allowed_sensitivity: str = "internal") -> OutboundDecision:
    dest = request.destination
    return OutboundDecision(
        action="deny", allowed=False,
        allowed_categories=frozenset(normalize_categories(allowed_categories)),
        blocked_categories=frozenset(normalize_categories(blocked_categories)),
        allowed_sensitivity=normalize_sensitivity(allowed_sensitivity),
        reasons=tuple(str(r) for r in reasons),
        rules=tuple(str(r) for r in rules),
        route_hash=request.route_hash(),
        provider=dest.provider,
        endpoint_host=endpoint_host(dest.endpoint),
        upstream=dest.upstream,
        transport=dest.transport,
        channel=request.channel,
        purpose=request.purpose,
        storage=request.storage,
        retention=request.retention,
        local=dest.is_local_endpoint(),
    )


def evaluate_policy(policy: OutboundPolicy,
                    request: OutboundRequest) -> OutboundDecision:
    """Pure policy evaluation (no I/O, no payload inspection)."""
    dest = request.destination
    if request.channel not in OUTBOUND_CHANNELS:
        return _deny(request, ("unknown_channel",))
    if dest.transport not in _TRANSPORT_KINDS:
        return _deny(request, ("unknown_transport",))
    endpoint_error = endpoint_validation_error(dest.endpoint)
    if endpoint_error:
        return _deny(request, (endpoint_error,))
    if any(lab.scanner_unavailable for lab in request.all_labels):
        return _deny(request, ("secret_scanner_unavailable",))

    # Local-only wins over every rule, credential or consent.
    if policy.local_only and not dest.is_local_endpoint():
        return _deny(request, ("local_only",))

    if request.credential_id:
        binding = policy.credential(request.credential_id)
        if binding is None:
            return _deny(request, ("unknown_credential",))
        if not binding.secret:
            return _deny(request, ("credential_secret_unavailable",))
        if not binding.matches_destination(dest):
            return _deny(request, ("credential_not_for_destination",))

    labels = request.all_labels
    categories = request.all_categories
    if not categories:
        categories = frozenset({"unknown"})
    unknown_present = "unknown" in categories or any(
        (not lab.known or "unknown" in lab.categories) for lab in labels)
    if request.sensitivity == "unknown" or (
            not request.sensitivity and not labels):
        unknown_present = True
    sensitivity = request.effective_sensitivity
    if sensitivity_rank(sensitivity) >= 100:
        unknown_present = True

    matched = [rule for rule in policy.rules
               if rule.matches_route(request)]
    if not matched:
        return _deny(request, ("no_matching_rule",),
                     blocked_categories=categories)
    rule_names = [r.name for r in matched]

    if unknown_present and not any(
            rule.allow_unknown and "unknown" in rule.categories
            for rule in matched):
        return _deny(
            request, ("unknown_classification",),
            rules=rule_names, blocked_categories=categories)

    # A single matching rule must satisfy the request: never union categories
    # from one rule with sensitivity (or unknown permission) from another.
    candidates: list[tuple[str, OutboundRule, frozenset[str], frozenset[str]]] = []
    sensitivity_permitted = False
    for rule in matched:
        if sensitivity_rank(sensitivity) > sensitivity_rank(
                rule.max_sensitivity):
            continue
        sensitivity_permitted = True
        allowed_for_rule = frozenset(
            c for c in categories
            if c in rule.categories and c != "credential"
            and (c != "unknown" or rule.allow_unknown)
        )
        blocked_for_rule = frozenset(categories - allowed_for_rule)
        candidates.append(
            (rule.name, rule, allowed_for_rule, blocked_for_rule))

    if not candidates:
        if not sensitivity_permitted:
            return _deny(
                request, ("sensitivity_exceeds_permission",),
                rules=rule_names, blocked_categories=categories)
        return _deny(request, ("no_allowed_categories",),
                     rules=rule_names, blocked_categories=categories)

    # Prefer a single rule that allows the entire request (most restrictive
    # max_sensitivity first for determinism), else a single narrowing rule.
    full = [c for c in candidates if not c[3]]
    if full:
        full.sort(key=lambda c: (
            sensitivity_rank(c[1].max_sensitivity), c[0]))
        name, rule, allowed_cats, blocked_cats = full[0]
        return OutboundDecision(
            action="allow", allowed=True,
            allowed_categories=allowed_cats,
            blocked_categories=frozenset(),
            allowed_sensitivity=rule.max_sensitivity,
            reasons=(),
            rules=(name,),
            route_hash=request.route_hash(),
            provider=dest.provider,
            endpoint_host=endpoint_host(dest.endpoint),
            upstream=dest.upstream,
            transport=dest.transport,
            channel=request.channel,
            purpose=request.purpose,
            storage=request.storage,
            retention=request.retention,
            local=dest.is_local_endpoint(),
        )

    narrowable = [
        c for c in candidates
        if policy.allow_narrowing and c[2]
        and not (c[3] & NON_NARROWABLE_CATEGORIES)
    ]
    if narrowable:
        narrowable.sort(key=lambda c: (
            -len(c[2]), sensitivity_rank(c[1].max_sensitivity), c[0]))
        name, rule, allowed_cats, blocked_cats = narrowable[0]
        reasons = tuple(f"narrowed:{c}" for c in sorted(blocked_cats))
        return OutboundDecision(
            action="narrow", allowed=True,
            allowed_categories=allowed_cats,
            blocked_categories=blocked_cats,
            allowed_sensitivity=rule.max_sensitivity,
            reasons=reasons,
            rules=(name,),
            route_hash=request.route_hash(),
            provider=dest.provider,
            endpoint_host=endpoint_host(dest.endpoint),
            upstream=dest.upstream,
            transport=dest.transport,
            channel=request.channel,
            purpose=request.purpose,
            storage=request.storage,
            retention=request.retention,
            local=dest.is_local_endpoint(),
        )

    # Deny using the single closest candidate's view (never a union).
    candidates.sort(key=lambda c: (
        len(c[3]), sensitivity_rank(c[1].max_sensitivity), c[0]))
    name, rule, allowed_cats, blocked_cats = candidates[0]
    if any(c in NON_NARROWABLE_CATEGORIES for c in blocked_cats) or \
            not policy.allow_narrowing or not allowed_cats:
        reasons = tuple(f"category_not_allowed:{c}"
                        for c in sorted(blocked_cats))
    else:
        reasons = tuple(f"category_not_allowed:{c}"
                        for c in sorted(blocked_cats))
    return _deny(
        request, reasons, rules=(name,),
        allowed_categories=allowed_cats,
        blocked_categories=blocked_cats,
        allowed_sensitivity=rule.max_sensitivity,
    )


# ---------------------------------------------------------------------------
# Audit, consent and quotes
# ---------------------------------------------------------------------------

def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


class OutboundAudit:
    """Append-only decision trace.  Stores metadata only, never content."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._records: list[dict] = []
        if self.path is not None and self.path.is_file():
            try:
                for line in self.path.read_text(
                        encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    item = json.loads(line)
                    if isinstance(item, dict):
                        self._records.append(item)
            except (OSError, ValueError):
                pass

    def record(self, event: str, **fields: Any) -> dict:
        entry = {"version": VERSION, "ts": time.time(),
                 "event": str(event)}
        entry.update(_jsonable(fields))
        with self._lock:
            self._records.append(entry)
            if self.path is not None:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(
                            entry, ensure_ascii=False, sort_keys=True) + "\n")
                    try:
                        os.chmod(self.path, 0o600)
                    except OSError:
                        pass
                except OSError:
                    pass
        return entry

    @property
    def records(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._records)

    def to_json(self) -> str:
        return json.dumps(
            {"version": VERSION, "events": self.records},
            ensure_ascii=False, sort_keys=True, indent=1)

    def export(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(self.to_json() + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, target)
        return target


@dataclass(frozen=True)
class ConsentGrant:
    token: str
    quote_token: str
    content_hash: str
    route_hash: str
    allowed_categories: tuple[str, ...]
    provider: str
    channel: str
    purpose: str
    issued_at: float
    expires_at: float
    max_uses: int = 1

    def to_dict(self) -> dict:
        return {
            "token": self.token,
            "quote_token": self.quote_token,
            "content_hash": self.content_hash,
            "route_hash": self.route_hash,
            "allowed_categories": list(self.allowed_categories),
            "provider": self.provider,
            "channel": self.channel,
            "purpose": self.purpose,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "max_uses": self.max_uses,
        }


class ConsentStore:
    """Durable consent grants bound to content/route hashes, never content.

    File-backed stores are protected by an advisory OS file lock, reload from
    disk before every mutation/redemption (cross-worker safety), and write via
    a unique temp file + fsync + atomic replace.  I/O failures propagate rather
    than failing open.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._grants: dict[str, dict] = {}
        if self.path is not None:
            with self._locked_file():
                self._reload_locked()

    @contextmanager
    def _locked_file(self):
        with self._lock:
            if self.path is None:
                yield
                return
            lock_path = self.path.with_name(self.path.name + ".lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = open(lock_path, "a+b")
            lock_kind = ""
            try:
                try:
                    import fcntl
                except ImportError:
                    fcntl = None
                if fcntl is not None:
                    fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
                    lock_kind = "fcntl"
                else:
                    # Windows: msvcrt.locking locks a byte range at the
                    # current file offset. Guarantee a 1-byte range exists,
                    # lock byte 0 non-blockingly with retries, and unlock the
                    # same byte before close.
                    import msvcrt
                    fd.seek(0, os.SEEK_END)
                    if fd.tell() < 1:
                        fd.write(b"\0")
                        fd.flush()
                    fd.seek(0)
                    deadline = time.monotonic() + 30.0
                    while True:
                        try:
                            msvcrt.locking(
                                fd.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.01)
                    lock_kind = "msvcrt"
                yield
            finally:
                if lock_kind == "fcntl":
                    try:
                        import fcntl
                        fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
                    except Exception:
                        pass
                elif lock_kind == "msvcrt":
                    try:
                        import msvcrt
                        fd.seek(0)
                        msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
                    except Exception:
                        pass
                try:
                    fd.close()
                except OSError:
                    pass

    def _reload_locked(self) -> None:
        if self.path is None:
            return
        if not self.path.exists():
            self._grants = {}
            return
        raw_text = self.path.read_text(encoding="utf-8")
        try:
            raw = json.loads(raw_text)
        except ValueError as exc:
            raise OutboundPolicyError(
                ("consent_store_corrupt",)) from exc
        grants = raw.get("grants") if isinstance(raw, dict) else None
        if not isinstance(grants, dict):
            raise OutboundPolicyError(("consent_store_corrupt",))
        self._grants = {
            str(k): dict(v) for k, v in grants.items()
            if isinstance(v, dict)
        }

    def _save(self) -> None:
        if self.path is None:
            return
        payload = json.dumps(
            {"version": VERSION, "grants": self._grants},
            ensure_ascii=False, sort_keys=True, indent=1) + "\n"
        tmp_name = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp",
                dir=str(self.path.parent))
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
            tmp_name = ""
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            try:
                dir_fd = os.open(str(self.path.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except OSError:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise

    def issue(self, quote: "OutboundQuote", *, ttl_s: float | None = None,
              max_uses: int = 1, approved_by: str = "user",
              now: float | None = None) -> ConsentGrant:
        now = float(time.time() if now is None else now)
        if ttl_s is None:
            expires_at = max(now + 1.0, float(quote.expires_at))
        else:
            expires_at = now + max(1.0, float(ttl_s))
        token = secrets.token_hex(16)
        record = {
            "token": token,
            "quote_token": quote.token,
            "content_hash": quote.content_hash,
            "route_hash": quote.route_hash,
            "allowed_categories": sorted(quote.allowed_categories),
            "provider": quote.destination.provider,
            "channel": quote.channel,
            "purpose": quote.purpose,
            "issued_at": now,
            "expires_at": expires_at,
            "max_uses": max(1, int(max_uses)),
            "uses": 0,
            "revoked": False,
            "approved_by": str(approved_by or "user")[:80],
        }
        with self._locked_file():
            self._reload_locked()
            self._grants[token] = record
            self._save()
        return ConsentGrant(
            token=token,
            quote_token=quote.token,
            content_hash=quote.content_hash,
            route_hash=quote.route_hash,
            allowed_categories=tuple(sorted(quote.allowed_categories)),
            provider=quote.destination.provider,
            channel=quote.channel,
            purpose=quote.purpose,
            issued_at=now,
            expires_at=expires_at,
            max_uses=record["max_uses"],
        )

    def revoke(self, token_or_grant: "ConsentGrant | str") -> bool:
        token = token_or_grant.token if isinstance(
            token_or_grant, ConsentGrant) else str(token_or_grant or "")
        with self._locked_file():
            self._reload_locked()
            record = self._grants.get(token)
            if record is None:
                return False
            updated = dict(record)
            updated["revoked"] = True
            self._grants[token] = updated
            self._save()
            return True

    def redeem(self, token_or_grant: "ConsentGrant | str",
               quote: "OutboundQuote", *,
               now: float | None = None) -> tuple[bool, str]:
        token = token_or_grant.token if isinstance(
            token_or_grant, ConsentGrant) else str(token_or_grant or "")
        if not token:
            return False, "consent_missing"
        now = float(time.time() if now is None else now)
        with self._locked_file():
            self._reload_locked()
            record = self._grants.get(token)
            if not isinstance(record, dict):
                return False, "consent_unknown"
            if record.get("revoked"):
                return False, "consent_revoked"
            try:
                expires_at = float(record.get("expires_at") or 0.0)
            except (TypeError, ValueError):
                expires_at = 0.0
            if expires_at <= now:
                return False, "consent_expired"
            if record.get("quote_token") != quote.token:
                return False, "consent_quote_mismatch"
            if record.get("content_hash") != quote.content_hash:
                return False, "consent_content_mismatch"
            if record.get("route_hash") != quote.route_hash:
                return False, "consent_route_mismatch"
            if sorted(record.get("allowed_categories") or []) != sorted(
                    quote.allowed_categories):
                return False, "consent_categories_mismatch"
            if record.get("provider") != quote.destination.provider:
                return False, "consent_provider_mismatch"
            if record.get("channel") != quote.channel:
                return False, "consent_channel_mismatch"
            if record.get("purpose") != quote.purpose:
                return False, "consent_purpose_mismatch"
            max_uses = max(1, int(record.get("max_uses") or 1))
            uses = int(record.get("uses") or 0)
            if uses >= max_uses:
                return False, "consent_replayed"
            updated = dict(record)
            updated["uses"] = uses + 1
            self._grants[token] = updated
            self._save()
            return True, "ok"


@dataclass(frozen=True)
class OutboundQuote:
    """Immutable quote binding approved categories, content hash and route."""

    token: str
    action: str
    allowed_categories: frozenset[str]
    blocked_categories: frozenset[str]
    allowed_sensitivity: str
    reasons: tuple[str, ...]
    route_hash: str
    content_hash: str
    destination: Destination
    channel: str
    purpose: str
    project: str
    storage: bool
    retention: str
    credential_id: str
    created_at: float
    expires_at: float
    bytes_len: int
    _request: OutboundRequest = field(repr=False, compare=False)
    _excluded_texts: tuple[str, ...] = field(
        default=(), repr=False, compare=False)

    def expired(self, now: float | None = None) -> bool:
        now = float(time.time() if now is None else now)
        return now >= float(self.expires_at)

    def to_dict(self) -> dict:
        return {
            "token": self.token,
            "action": self.action,
            "allowed_categories": sorted(self.allowed_categories),
            "blocked_categories": sorted(self.blocked_categories),
            "allowed_sensitivity": self.allowed_sensitivity,
            "reasons": list(self.reasons),
            "route_hash": self.route_hash,
            "content_hash": self.content_hash,
            "destination": self.destination.to_dict(),
            "channel": self.channel,
            "purpose": self.purpose,
            "project": self.project,
            "storage": bool(self.storage),
            "retention": self.retention,
            "credential_id": self.credential_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "bytes_len": self.bytes_len,
        }


# ---------------------------------------------------------------------------
# Final serialized payload inspection
# ---------------------------------------------------------------------------

def _contains_token(serialized_text: str, token: str) -> bool:
    if not token:
        return False
    if token in serialized_text:
        return True
    escaped = json.dumps(token, ensure_ascii=False)[1:-1]
    if escaped != token and escaped in serialized_text:
        return True
    escaped_ascii = json.dumps(token, ensure_ascii=True)[1:-1]
    return escaped_ascii != token and escaped_ascii in serialized_text


_JSON_ESCAPE_RE = re.compile(
    r"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r"|\\u[0-9a-fA-F]{4}"
    r"|\\[\"\\/bfnrt]"
)
_JSON_UNICODE_ESCAPE_RE = re.compile(
    r"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r"|\\u[0-9a-fA-F]{4}"
)


def _decode_json_escape_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        return json.loads(f'"{raw}"')
    except (TypeError, ValueError):
        return raw


def _unescape_json_escapes(text: str) -> str:
    """Decode JSON string escapes in a single bounded pass."""
    if "\\" not in text:
        return text
    return _JSON_ESCAPE_RE.sub(_decode_json_escape_match, text)


def _unescape_json_unicode_escapes(text: str) -> str:
    """Decode only ``\\uXXXX`` escapes, leaving other backslashes literal."""
    if "\\u" not in text and "\\U" not in text:
        return text
    return _JSON_UNICODE_ESCAPE_RE.sub(_decode_json_escape_match, text)


def _extract_decoded_strings(
    text: str, *, max_depth: int = 16, max_items: int = 65536,
    max_nodes: int | None = None, max_derived_chars: int | None = None,
) -> tuple[list[str], bool]:
    """Iteratively collect decoded JSON keys/values and escaped variants.

    Returns ``(strings, truncated)``.  ``truncated`` is ``True`` whenever a
    traversal budget or depth limit prevented complete inspection; callers
    must fail closed in that case (never silently truncate).
    """
    seen: set[str] = set()
    out: list[str] = []
    nodes_visited = 0
    derived_chars = 0
    node_limit = (
        max_nodes if max_nodes is not None else max(262144, max_items * 4))
    char_limit = (
        max_derived_chars if max_derived_chars is not None
        else max(4 * 1024 * 1024, 4 * len(text)))
    truncated = False
    queue: deque[tuple[Any, int]] = deque()
    try:
        parsed = json.loads(text)
    except RecursionError:
        truncated = True
        queue.append((text, 0))
    except (TypeError, ValueError):
        queue.append((text, 0))
    else:
        queue.append((parsed, 0))

    while queue:
        if nodes_visited >= node_limit:
            truncated = True
            break
        nodes_visited += 1
        value, depth = queue.popleft()
        if isinstance(value, str):
            if value in seen:
                continue
            if len(out) >= max_items:
                truncated = True
                break
            if depth > 0 and derived_chars + len(value) > char_limit:
                truncated = True
                break
            seen.add(value)
            out.append(value)
            if depth > 0:
                derived_chars += len(value)
            stripped = value.strip()
            if stripped.startswith(("\"", "{", "[")):
                try:
                    nested = json.loads(stripped)
                except RecursionError:
                    truncated = True
                except (TypeError, ValueError):
                    nested = None
                else:
                    if depth >= max_depth:
                        truncated = True
                    else:
                        queue.append((nested, depth + 1))
            if "\\" in value:
                for variant in (
                    _unescape_json_escapes(value),
                    _unescape_json_unicode_escapes(value),
                ):
                    if variant != value and variant not in seen:
                        if depth >= max_depth:
                            truncated = True
                        else:
                            queue.append((variant, depth + 1))
        elif isinstance(value, dict):
            for key, item in value.items():
                queue.append((key, depth))
                queue.append((item, depth))
        elif isinstance(value, (list, tuple)):
            for item in value:
                queue.append((item, depth))
    return out, truncated


def _scan_secret_kinds_batched(chunks: Iterable[str]) -> set[str]:
    """Scan many strings in bounded batches, preserving scanner failures."""
    kinds: set[str] = set()
    separator = "\n\x00\n"
    limit = 64 * 1024
    batch: list[str] = []
    size = 0

    def _flush() -> None:
        nonlocal size
        if not batch:
            return
        kinds.update(_secret_kinds(separator.join(batch)))
        batch.clear()
        size = 0

    for chunk in chunks:
        if not chunk:
            continue
        if len(chunk) >= limit:
            _flush()
            kinds.update(_secret_kinds(chunk))
            continue
        added = len(chunk) + (len(separator) if batch else 0)
        if batch and size + added > limit:
            _flush()
            added = len(chunk)
        batch.append(chunk)
        size += added
    _flush()
    return kinds


def final_inspection_reasons(
    data: bytes,
    *,
    request: OutboundRequest,
    decision: OutboundDecision,
    policy: OutboundPolicy,
    excluded_texts: Iterable[str] = (),
) -> list[str]:
    """Inspect the exact post-serialization bytes before disclosure."""
    reasons: list[str] = []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["payload_not_utf8"]

    # Inspect both raw serialized bytes and recursively decoded JSON strings
    # (keys + values) so \uXXXX escapes cannot hide canaries/secrets.
    decoded_json, truncated = _extract_decoded_strings(text)
    texts = [text, *(c for c in decoded_json if c != text)]
    try:
        secret_kinds = _scan_secret_kinds_batched(texts)
    except _ScannerUnavailable:
        return ["secret_scanner_unavailable"]
    if truncated:
        reasons.append("payload_inspection_incomplete")
    if secret_kinds:
        reasons.append("secret_in_payload:" + ",".join(
            sorted(secret_kinds)[:8]))

    for binding in policy.credentials:
        if binding.secret and any(
                _contains_token(chunk, binding.secret) for chunk in texts):
            reasons.append("credential_in_payload")
            break

    allowed = set(decision.allowed_categories)
    for category, tokens in sorted(policy.sensitive_markers.items()):
        if category in allowed and category not in ("secret", "credential"):
            continue
        if any(any(_contains_token(chunk, token) for token in tokens)
               for chunk in texts):
            reasons.append(f"forbidden_content:{category}")

    for token in excluded_texts or ():
        body = str(token or "")
        if len(body.strip()) < 4:
            continue
        candidates = [body]
        stripped = body.strip()
        if stripped != body:
            candidates.append(stripped)
        crlf_norm = body.replace("\r\n", "\n").replace("\r", "\n")
        if crlf_norm not in candidates:
            candidates.append(crlf_norm)
        crlf_stripped = crlf_norm.strip()
        if crlf_stripped not in candidates:
            candidates.append(crlf_stripped)
        if any(
            _contains_token(chunk, cand)
            for cand in candidates
            if len(cand) >= 4
            for chunk in texts
        ):
            reasons.append("excluded_segment_content_present")
            break

    # Never leave an explicitly credential-classified payload.
    if "credential" in request.all_categories:
        reasons.append("credential_category_blocked")
    return sorted(set(reasons))


# ---------------------------------------------------------------------------
# Send gate
# ---------------------------------------------------------------------------

@dataclass
class SendResult:
    status_code: int
    bytes_sent: int
    quote: OutboundQuote
    response: Any = field(default=None, repr=False)
    body: bytes = field(default=b"", repr=False)

    def to_dict(self) -> dict:
        return {
            "status_code": int(self.status_code),
            "bytes_sent": int(self.bytes_sent),
            "content_hash": self.quote.content_hash,
            "route_hash": self.quote.route_hash,
            "provider": self.quote.destination.provider,
            "channel": self.quote.channel,
            "purpose": self.quote.purpose,
        }


class SendGate:
    """The one final decision and serialized-payload gate for outbound data."""

    def __init__(
        self,
        policy: OutboundPolicy,
        *,
        audit: OutboundAudit | None = None,
        consent_store: ConsentStore | None = None,
        session: Any = None,
        upstream_resolver: Callable[[Destination], str] | None = None,
        clock: Callable[[], float] | None = None,
        cache: dict | None = None,
    ) -> None:
        self.policy = policy
        self.audit = audit if audit is not None else OutboundAudit()
        self.consent_store = (consent_store if consent_store is not None
                              else ConsentStore())
        self.session = session
        self.upstream_resolver = upstream_resolver
        self._clock = clock or time.time
        self._cache: dict[tuple[str, str], dict] = (
            cache if cache is not None else {})
        self._cache_lock = threading.RLock()

    def _now(self, now: float | None = None) -> float:
        return float(self._clock() if now is None else now)

    def _audit_decision(self, event: str, request: OutboundRequest,
                        decision: OutboundDecision, **extra: Any) -> None:
        entry = {
            "decision": decision.to_dict(),
            "request": request.to_dict(),
        }
        entry.update(extra)
        self.audit.record(event, **entry)

    def evaluate(self, request: OutboundRequest) -> OutboundDecision:
        decision = evaluate_policy(self.policy, request)
        self._audit_decision("evaluate", request, decision)
        return decision

    def _resolved_upstream(self, destination: Destination) -> str | None:
        if self.upstream_resolver is None:
            return None
        try:
            value = self.upstream_resolver(destination)
        except Exception:
            return "\0resolver_failed"
        return str(value if value is not None else "")

    def _compute_dropped_texts(
        self, request: OutboundRequest, decision: OutboundDecision,
        segments: Iterable[ContentSegment],
    ) -> tuple[str, ...]:
        dropped: list[str] = []
        for seg in segments or ():
            allowed = (
                seg.label.known
                and "unknown" not in seg.label.categories
                and seg.label.categories <= decision.allowed_categories
                and sensitivity_rank(seg.label.sensitivity)
                <= sensitivity_rank(decision.allowed_sensitivity)
            )
            if not allowed and seg.text:
                dropped.append(seg.text)
        return tuple(dropped)

    def quote(
        self,
        request: OutboundRequest,
        payload: Any,
        *,
        segments: Iterable[ContentSegment] | None = None,
        excluded_texts: Iterable[str] = (),
        now: float | None = None,
    ) -> OutboundQuote:
        now = self._now(now)
        decision = self.evaluate(request)
        if not decision.allowed:
            raise OutboundBlocked(decision.reasons, decision=decision)

        segs = tuple(segments) if segments is not None else request.segments
        # Caller-supplied segment labels may not smuggle unclassified data.
        if segs:
            seg_cats: set[str] = set()
            for seg in segs:
                if not isinstance(seg, ContentSegment):
                    decision = _deny(request, ("invalid_segment",))
                    self._audit_decision("blocked", request, decision)
                    raise OutboundBlocked(decision.reasons, decision=decision)
                seg_cats.update(seg.label.categories)
            if not seg_cats <= set(request.all_categories):
                decision = _deny(request, ("segment_classification_mismatch",),
                                 rules=decision.rules)
                self._audit_decision("blocked", request, decision)
                raise OutboundBlocked(decision.reasons, decision=decision)

        resolved = self._resolved_upstream(request.destination)
        if resolved == "\0resolver_failed":
            self._audit_decision(
                "blocked", request, decision,
                reasons=["upstream_resolver_failed"])
            raise DestinationChangedError(
                ("upstream_resolver_failed",), decision=decision)
        if resolved is not None and (
                resolved.strip().lower()
                != request.destination.upstream.strip().lower()):
            self._audit_decision(
                "blocked", request, decision, reasons=["upstream_changed"])
            raise DestinationChangedError(
                ("upstream_changed",), decision=decision)

        data = serialize_payload(payload)
        content_hash = _sha256_bytes(data)
        excluded = self._compute_dropped_texts(request, decision, segs)
        if excluded_texts:
            extra_excluded = tuple(str(t) for t in excluded_texts if str(t))
            if extra_excluded:
                excluded = tuple(dict.fromkeys((*excluded, *extra_excluded)))
        reasons = final_inspection_reasons(
            data, request=request, decision=decision,
            policy=self.policy, excluded_texts=excluded)
        if reasons:
            self._audit_decision(
                "blocked", request, decision, reasons=reasons,
                stage="final_inspection")
            raise OutboundBlocked(reasons, decision=decision)

        quote = OutboundQuote(
            token=secrets.token_hex(16),
            action=decision.action,
            allowed_categories=decision.allowed_categories,
            blocked_categories=decision.blocked_categories,
            allowed_sensitivity=decision.allowed_sensitivity,
            reasons=decision.reasons,
            route_hash=decision.route_hash,
            content_hash=content_hash,
            destination=request.destination,
            channel=request.channel,
            purpose=request.purpose,
            project=request.project,
            storage=request.storage,
            retention=request.retention,
            credential_id=request.credential_id,
            created_at=now,
            expires_at=now + float(self.policy.quote_ttl_s),
            bytes_len=len(data),
            _request=request,
            _excluded_texts=excluded,
        )
        self._audit_decision(
            "quote", request, decision, quote=quote.to_dict())
        return quote

    def consent(
        self,
        quote: OutboundQuote,
        *,
        ttl_s: float | None = None,
        max_uses: int = 1,
        approved_by: str = "user",
        now: float | None = None,
    ) -> ConsentGrant:
        now = self._now(now)
        grant = self.consent_store.issue(
            quote, ttl_s=ttl_s, max_uses=max_uses,
            approved_by=approved_by, now=now)
        self.audit.record(
            "consent_granted",
            token=grant.token,
            content_hash=grant.content_hash,
            route_hash=grant.route_hash,
            provider=grant.provider,
            channel=grant.channel,
            purpose=grant.purpose,
            allowed_categories=list(grant.allowed_categories),
            expires_at=grant.expires_at,
            max_uses=grant.max_uses,
        )
        return grant

    def _prepare_headers(
        self, request: OutboundRequest, headers: Mapping[str, Any] | None,
        *, decision: OutboundDecision,
        excluded_texts: Iterable[str] = (),
    ) -> dict[str, str]:
        dest = request.destination
        out = {str(k): str(v) for k, v in dict(headers or {}).items()}
        binding = self.policy.credential(request.credential_id)
        if request.credential_id:
            if binding is None or not binding.matches_destination(dest):
                raise CredentialBoundaryError(
                    ("credential_not_for_destination",))
            expected_value = binding.header_value()
            existing = next(
                (k for k in out if k.lower() == binding.header_name.lower()),
                None)
            if existing is not None and out[existing] != expected_value:
                raise CredentialBoundaryError(("credential_header_mismatch",))
            if existing is None:
                out[binding.header_name] = expected_value

        # Every credential value in headers must sit in its own bound header
        # for this exact destination; anything else is a forwarded credential.
        for header_name, value in list(out.items()):
            low = header_name.lower()
            for cred in self.policy.credentials:
                if cred.secret and cred.secret in value:
                    valid_own = (
                        low == cred.header_name.lower()
                        and value == cred.header_value()
                        and cred.matches_destination(dest)
                        and (not request.credential_id
                             or request.credential_id == cred.id)
                    )
                    if not valid_own:
                        raise CredentialBoundaryError(
                            ("credential_forwarded",))

        for header_name, value in out.items():
            low = header_name.lower()
            if low not in _AUTH_HEADER_NAMES:
                continue
            matched = any(
                cred.header_name.lower() == low
                and value == cred.header_value()
                and cred.matches_destination(dest)
                and (not request.credential_id
                     or request.credential_id == cred.id)
                for cred in self.policy.credentials
            )
            if not matched:
                raise CredentialBoundaryError(("unbound_auth_header",))

        lower_names = {k.lower() for k in out}
        if "content-type" not in lower_names:
            out["Content-Type"] = "application/json"
        if "accept" not in lower_names:
            out["Accept"] = "application/json"

        # Scan every header value for secrets/markers/excluded content.  The
        # exact authorized credential header is exempt only from the generic
        # secret-shape scan (it is validated by the credential-binding rules).
        reasons: list[str] = []
        excluded = [str(x) for x in (excluded_texts or ()) if str(x)]
        for header_name, value in out.items():
            low = header_name.lower()
            decoded_val, val_truncated = _extract_decoded_strings(value)
            variants = [value, *(c for c in decoded_val if c != value)]
            if val_truncated:
                reasons.append("header_inspection_incomplete")
            own_credential_header = any(
                low == cred.header_name.lower()
                and value == cred.header_value()
                and cred.matches_destination(dest)
                and (not request.credential_id
                     or request.credential_id == cred.id)
                for cred in self.policy.credentials
            )
            if not own_credential_header:
                try:
                    if any(_secret_kinds(chunk) for chunk in variants):
                        reasons.append(f"secret_in_header:{low}")
                except _ScannerUnavailable:
                    reasons.append("secret_scanner_unavailable")
            for category, tokens in sorted(
                    self.policy.sensitive_markers.items()):
                if any(_contains_token(chunk, token)
                       for chunk in variants for token in tokens):
                    reasons.append(f"forbidden_content_in_header:{category}")
            for token in excluded:
                if len(token.strip()) >= 4 and any(
                        _contains_token(chunk, token)
                        for chunk in variants):
                    reasons.append("excluded_segment_content_in_header")
                    break
        if reasons:
            raise OutboundBlocked(reasons, decision=decision)
        return out

    def _check_upstream_identity(
        self, request: OutboundRequest, decision: OutboundDecision,
        resolved: str | None, actual_upstream: str | None,
    ) -> None:
        expected = request.destination.upstream.strip().lower()
        if resolved == "\0resolver_failed":
            self._audit_decision(
                "blocked", request, decision,
                reasons=["upstream_resolver_failed"])
            raise DestinationChangedError(
                ("upstream_resolver_failed",), decision=decision)
        seen: list[str] = []
        if resolved is not None:
            value = str(resolved).strip().lower()
            if value != expected:
                self._audit_decision(
                    "blocked", request, decision,
                    reasons=["upstream_changed"])
                raise DestinationChangedError(
                    ("upstream_changed",), decision=decision)
            seen.append(value)
        if actual_upstream is not None:
            value = str(actual_upstream).strip().lower()
            if value != expected:
                self._audit_decision(
                    "blocked", request, decision,
                    reasons=["upstream_changed"])
                raise DestinationChangedError(
                    ("upstream_changed",), decision=decision)
            seen.append(value)
        if len(set(seen)) > 1:
            self._audit_decision(
                "blocked", request, decision,
                reasons=["upstream_identity_mismatch"])
            raise DestinationChangedError(
                ("upstream_identity_mismatch",), decision=decision)

    def _sanitize_session(
        self, session: Any, request: OutboundRequest,
        decision: OutboundDecision, excluded_texts: Iterable[str] = (),
    ) -> None:
        try:
            session.trust_env = False
        except Exception:
            pass
        # WP-9625 follow-up: a pooled requests.Session carrying .auth would
        # inject or override credentials on another destination's request.
        try:
            session.auth = None
        except Exception:
            pass
        sess_headers = getattr(session, "headers", None)
        if sess_headers is not None:
            try:
                keys = list(sess_headers.keys())
            except Exception:
                keys = []
            excluded = [str(x) for x in (excluded_texts or ()) if str(x)]
            marker_tokens = []
            for _category, tokens in self.policy.sensitive_markers.items():
                marker_tokens.extend(tokens)
            for key in keys:
                low = str(key).lower()
                try:
                    value = str(sess_headers.get(key) or "")
                except Exception:
                    value = ""
                decoded_val, val_truncated = _extract_decoded_strings(value)
                variants = [value, *(c for c in decoded_val if c != value)]
                drop = (low in _AUTH_HEADER_NAMES or low == "cookie"
                        or val_truncated)
                if not drop and any(
                        cred.secret and any(
                            _contains_token(chunk, cred.secret)
                            for chunk in variants)
                        for cred in self.policy.credentials):
                    drop = True
                if not drop and any(
                        _contains_token(chunk, tok)
                        for chunk in variants for tok in marker_tokens):
                    drop = True
                if not drop and any(
                        len(tok.strip()) >= 4
                        and any(_contains_token(chunk, tok)
                                for chunk in variants)
                        for tok in excluded):
                    drop = True
                if not drop:
                    try:
                        if any(_secret_kinds(chunk) for chunk in variants):
                            drop = True
                    except _ScannerUnavailable:
                        drop = True     # fail closed: never send ambient value
                if drop:
                    try:
                        del sess_headers[key]
                    except Exception:
                        pass
        try:
            proxies = getattr(session, "proxies", None)
            if isinstance(proxies, dict):
                proxies.clear()
        except Exception:
            pass
        try:
            cookies = getattr(session, "cookies", None)
            if cookies is not None and hasattr(cookies, "clear"):
                cookies.clear()
        except Exception:
            pass

    def _redeem_consent(
        self, quote: OutboundQuote, consent: ConsentGrant | str | None,
        now: float,
    ) -> tuple[bool, str]:
        if not self.policy.require_consent:
            if consent is None:
                return True, "not_required"
            return self.consent_store.redeem(consent, quote, now=now)
        if consent is None:
            return False, "consent_missing"
        return self.consent_store.redeem(consent, quote, now=now)

    def _decision_binding_reasons(
        self, quote: OutboundQuote, decision: OutboundDecision,
    ) -> list[str]:
        reasons: list[str] = []
        if not quote.allowed_categories <= decision.allowed_categories:
            reasons.append("quote_categories_no_longer_allowed")
        if sensitivity_rank(quote.allowed_sensitivity) > sensitivity_rank(
                decision.allowed_sensitivity):
            reasons.append("quote_sensitivity_no_longer_allowed")
        return reasons

    def _prepare_outbound(
        self,
        quote: OutboundQuote,
        payload: Any,
        *,
        request: OutboundRequest | None = None,
        url: str | None = None,
        headers: Mapping[str, Any] | None = None,
        method: str = "POST",
        consent: ConsentGrant | str | None = None,
        actual_upstream: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Shared final authorization + preparation boundary (stream-safe).

        Performs every policy/quote/route/content/upstream/header/consent check
        and returns the exact prepared request without sending or buffering.
        Both buffered ``send`` and streaming ``send_stream`` use this single
        boundary so they cannot bypass or double-send.
        """
        now = self._now(now)
        req = request if request is not None else quote._request
        if not isinstance(req, OutboundRequest):
            raise DestinationChangedError(("invalid_request",))
        if quote.expired(now):
            self.audit.record(
                "blocked", reasons=["quote_expired"],
                route_hash=quote.route_hash, content_hash=quote.content_hash,
                provider=quote.destination.provider, channel=quote.channel)
            raise OutboundBlocked(("quote_expired",), decision=None)

        # Always re-evaluate the original quoted request AND the caller's
        # request against current policy. A different/changed route fails
        # before any network operation.
        base_req = quote._request
        if not isinstance(base_req, OutboundRequest) or \
                base_req.route_hash() != quote.route_hash:
            self.audit.record(
                "blocked", reasons=["route_changed"],
                route_hash=quote.route_hash,
                content_hash=quote.content_hash,
                provider=quote.destination.provider, channel=quote.channel)
            raise DestinationChangedError(("route_changed",))
        base_decision = evaluate_policy(self.policy, base_req)
        if not base_decision.allowed:
            self._audit_decision("blocked", base_req, base_decision,
                                 reasons=base_decision.reasons)
            raise OutboundBlocked(base_decision.reasons,
                                  decision=base_decision)
        base_bind = self._decision_binding_reasons(quote, base_decision)
        if base_bind:
            self._audit_decision("blocked", base_req, base_decision,
                                 reasons=base_bind)
            raise OutboundBlocked(base_bind, decision=base_decision)
        if req is not base_req:
            if req.route_hash() != quote.route_hash:
                self.audit.record(
                    "blocked", reasons=["route_changed"],
                    route_hash=quote.route_hash,
                    attempted_route_hash=req.route_hash(),
                    content_hash=quote.content_hash,
                    provider=quote.destination.provider,
                    channel=quote.channel)
                raise DestinationChangedError(("route_changed",))
            decision = evaluate_policy(self.policy, req)
            if not decision.allowed:
                self._audit_decision("blocked", req, decision,
                                     reasons=decision.reasons)
                raise OutboundBlocked(decision.reasons, decision=decision)
            binding_reasons = self._decision_binding_reasons(quote, decision)
            if binding_reasons:
                self._audit_decision("blocked", req, decision,
                                     reasons=binding_reasons)
                raise OutboundBlocked(binding_reasons, decision=decision)
        else:
            decision = base_decision

        target_url = req.destination.endpoint if url is None else str(url)
        target_error = endpoint_validation_error(target_url)
        if target_error:
            self._audit_decision(
                "blocked", req, decision, reasons=[target_error])
            raise DestinationChangedError((target_error,),
                                          decision=decision)
        canonical_target = normalize_endpoint(target_url)
        if canonical_target != req.destination.normalized_endpoint():
            self._audit_decision(
                "blocked", req, decision, reasons=["destination_mismatch"])
            raise DestinationChangedError(("destination_mismatch",),
                                          decision=decision)

        data = serialize_payload(payload)
        if _sha256_bytes(data) != quote.content_hash:
            self._audit_decision(
                "blocked", req, decision, reasons=["content_changed"])
            raise ContentChangedError(("content_changed",), decision=decision)

        excluded = list(quote._excluded_texts)
        for seg in list(req.segments) + list(base_req.segments):
            allowed = (
                seg.label.known
                and "unknown" not in seg.label.categories
                and seg.label.categories <= decision.allowed_categories
                and sensitivity_rank(seg.label.sensitivity)
                <= sensitivity_rank(decision.allowed_sensitivity)
            )
            if not allowed and seg.text and seg.text not in excluded:
                excluded.append(seg.text)
        reasons = final_inspection_reasons(
            data, request=req, decision=decision, policy=self.policy,
            excluded_texts=excluded)
        if reasons:
            self._audit_decision(
                "blocked", req, decision, reasons=reasons,
                stage="final_inspection")
            raise OutboundBlocked(reasons, decision=decision)

        # Recheck upstream identity at send time (after quote, before bytes).
        resolved = self._resolved_upstream(req.destination)
        self._check_upstream_identity(req, decision, resolved, actual_upstream)

        try:
            prepared_headers = self._prepare_headers(
                req, headers, decision=decision, excluded_texts=excluded)
        except OutboundBlocked as exc:
            self._audit_decision(
                "blocked", req, decision, reasons=list(exc.reasons))
            raise
        except Exception as exc:
            self._audit_decision(
                "blocked", req, decision,
                reasons=["header_preparation_failed"])
            raise CredentialBoundaryError(
                ("header_preparation_failed",), decision=decision) from exc

        method_clean = str(method or "").strip().upper()
        if not method_clean or any(
                ch.isspace() or ord(ch) < 0x21 for ch in method_clean):
            self._audit_decision(
                "blocked", req, decision, reasons=["invalid_method"])
            raise OutboundBlocked(("invalid_method",), decision=decision)

        session = self.session
        if session is None:
            import requests
            session = requests.Session()
            self.session = session
        self._sanitize_session(session, req, decision, excluded)

        ok, consent_reason = self._redeem_consent(quote, consent, now)
        if not ok:
            self._audit_decision(
                "blocked", req, decision, reasons=[consent_reason])
            raise ConsentRequiredError((consent_reason,), decision=decision)

        return {
            "req": req, "decision": decision, "quote": quote,
            "canonical_target": canonical_target, "data": data,
            "prepared_headers": prepared_headers, "method": method_clean,
            "session": session, "quote_obj": quote,
        }

    def send(
        self,
        quote: OutboundQuote,
        payload: Any,
        *,
        request: OutboundRequest | None = None,
        url: str | None = None,
        headers: Mapping[str, Any] | None = None,
        method: str = "POST",
        timeout: float = 10.0,
        consent: ConsentGrant | str | None = None,
        actual_upstream: str | None = None,
        now: float | None = None,
    ) -> SendResult:
        prep = self._prepare_outbound(
            quote, payload, request=request, url=url, headers=headers,
            method=method, consent=consent, actual_upstream=actual_upstream,
            now=now)
        req = prep["req"]
        decision = prep["decision"]
        canonical_target = prep["canonical_target"]
        data = prep["data"]
        prepared_headers = prep["prepared_headers"]
        method_clean = prep["method"]
        session = prep["session"]
        try:
            response = session.request(
                method_clean, canonical_target, data=data,
                headers=prepared_headers, timeout=timeout,
                allow_redirects=False)
        except Exception as exc:
            self._audit_decision(
                "send_error", req, decision, error_type=type(exc).__name__,
                bytes_attempted=len(data))
            raise OutboundPolicyError(
                ("send_failed:" + type(exc).__name__,), decision=decision
            ) from None
        status = int(getattr(response, "status_code", 0) or 0)
        if 300 <= status < 400:
            location = ""
            try:
                location = str(response.headers.get("Location") or "")
            except Exception:
                location = ""
            self._audit_decision(
                "redirect_blocked", req, decision, status_code=status,
                location_host=endpoint_host(location),
                location_auth_stripped=True)
            raise DestinationChangedError(
                ("redirect_destination_changed",), decision=decision)
        body = b""
        try:
            content = getattr(response, "content", b"")
            if isinstance(content, (bytes, bytearray)):
                body = bytes(content)
            elif isinstance(content, str):
                body = content.encode("utf-8", "replace")
        except Exception:
            body = b""
        self._audit_decision(
            "sent", req, decision, status_code=status,
            bytes_sent=len(data), content_hash=quote.content_hash,
            route_hash=quote.route_hash,
            endpoint=_endpoint_display(canonical_target),
            credential_id=req.credential_id)
        return SendResult(
            status_code=status, bytes_sent=len(data), quote=quote,
            response=response, body=body)

    def send_stream(
        self,
        quote: OutboundQuote,
        payload: Any,
        *,
        request: OutboundRequest | None = None,
        url: str | None = None,
        headers: Mapping[str, Any] | None = None,
        method: str = "POST",
        timeout: float = 10.0,
        consent: ConsentGrant | str | None = None,
        actual_upstream: str | None = None,
        now: float | None = None,
    ) -> SendResult:
        """Streaming-compatible send: one authorization boundary, no buffering.

        The caller owns iterating/parsing ``result.response`` and closing it;
        redirects are still blocked before returning any bytes.
        """
        prep = self._prepare_outbound(
            quote, payload, request=request, url=url, headers=headers,
            method=method, consent=consent, actual_upstream=actual_upstream,
            now=now)
        req = prep["req"]
        decision = prep["decision"]
        canonical_target = prep["canonical_target"]
        data = prep["data"]
        prepared_headers = prep["prepared_headers"]
        method_clean = prep["method"]
        session = prep["session"]
        try:
            response = session.request(
                method_clean, canonical_target, data=data,
                headers=prepared_headers, timeout=timeout,
                allow_redirects=False, stream=True)
        except Exception as exc:
            self._audit_decision(
                "send_error", req, decision, error_type=type(exc).__name__,
                bytes_attempted=len(data))
            raise OutboundPolicyError(
                ("send_failed:" + type(exc).__name__,), decision=decision
            ) from None
        status = int(getattr(response, "status_code", 0) or 0)
        if 300 <= status < 400:
            location = ""
            try:
                location = str(response.headers.get("Location") or "")
            except Exception:
                location = ""
            try:
                response.close()
            except Exception:
                pass
            self._audit_decision(
                "redirect_blocked", req, decision, status_code=status,
                location_host=endpoint_host(location),
                location_auth_stripped=True)
            raise DestinationChangedError(
                ("redirect_destination_changed",), decision=decision)
        self._audit_decision(
            "sent", req, decision, status_code=status,
            bytes_sent=len(data), content_hash=quote.content_hash,
            route_hash=quote.route_hash,
            endpoint=_endpoint_display(canonical_target),
            credential_id=req.credential_id)
        return SendResult(
            status_code=status, bytes_sent=len(data), quote=quote,
            response=response, body=b"")

    # -- policy-aware cache operations -------------------------------------

    def cache_write(
        self,
        request: OutboundRequest,
        payload: Any,
        *,
        quote: OutboundQuote | None = None,
        consent: ConsentGrant | str | None = None,
        now: float | None = None,
    ) -> dict:
        now = self._now(now)
        if request.channel != "cache":
            decision = _deny(request, ("cache_channel_required",))
            self._audit_decision("blocked", request, decision,
                                 reasons=decision.reasons)
            raise OutboundBlocked(decision.reasons, decision=decision)
        if request.storage is not True:
            decision = _deny(request, ("cache_storage_required",))
            self._audit_decision("blocked", request, decision,
                                 reasons=decision.reasons)
            raise OutboundBlocked(decision.reasons, decision=decision)
        if quote is not None:
            decision = evaluate_policy(self.policy, request)
            if not decision.allowed:
                self._audit_decision("blocked", request, decision,
                                     reasons=decision.reasons)
                raise OutboundBlocked(decision.reasons, decision=decision)
            base_req = quote._request
            if not isinstance(base_req, OutboundRequest) or \
                    base_req.route_hash() != quote.route_hash:
                self._audit_decision(
                    "blocked", request, decision, reasons=["route_changed"],
                    stage="cache_write")
                raise OutboundBlocked(("route_changed",), decision=decision)
            base_decision = evaluate_policy(self.policy, base_req)
            if not base_decision.allowed:
                self._audit_decision(
                    "blocked", base_req, base_decision,
                    reasons=base_decision.reasons, stage="cache_write")
                raise OutboundBlocked(base_decision.reasons,
                                      decision=base_decision)
            data_check = serialize_payload(payload)
            reasons: list[str] = []
            if quote.expired(now):
                reasons.append("quote_expired")
            if quote.route_hash != request.route_hash():
                reasons.append("route_changed")
            if quote.content_hash != _sha256_bytes(data_check):
                reasons.append("content_changed")
            reasons.extend(self._decision_binding_reasons(
                quote, decision))
            reasons.extend(self._decision_binding_reasons(
                quote, base_decision))
            resolved = self._resolved_upstream(request.destination)
            if resolved == "\0resolver_failed":
                reasons.append("upstream_resolver_failed")
            elif resolved is not None and (
                    str(resolved).strip().lower()
                    != request.destination.upstream.strip().lower()):
                reasons.append("upstream_changed")
            excluded_cache = list(quote._excluded_texts)
            for seg in request.segments:
                allowed_seg = (
                    seg.label.known
                    and "unknown" not in seg.label.categories
                    and seg.label.categories <= decision.allowed_categories
                    and sensitivity_rank(seg.label.sensitivity)
                    <= sensitivity_rank(decision.allowed_sensitivity))
                if not allowed_seg and seg.text:
                    excluded_cache.append(seg.text)
            reasons.extend(final_inspection_reasons(
                data_check, request=request, decision=decision,
                policy=self.policy, excluded_texts=excluded_cache))
            if reasons:
                self._audit_decision("blocked", request, decision,
                                     reasons=reasons, stage="cache_write")
                if any(r in ("upstream_changed", "upstream_resolver_failed")
                       for r in reasons):
                    raise DestinationChangedError(
                        tuple(reasons), decision=decision)
                raise OutboundBlocked(reasons, decision=decision)
        else:
            quote = self.quote(request, payload, now=now)
            decision = evaluate_policy(self.policy, request)
            resolved = self._resolved_upstream(request.destination)
            if resolved == "\0resolver_failed" or (
                    resolved is not None
                    and str(resolved).strip().lower()
                    != request.destination.upstream.strip().lower()):
                self._audit_decision(
                    "blocked", request, decision,
                    reasons=["upstream_changed"], stage="cache_write")
                raise DestinationChangedError(
                    ("upstream_changed",), decision=decision)
        if self.policy.require_consent:
            ok, reason = self._redeem_consent(quote, consent, now)
            if not ok:
                self.audit.record(
                    "blocked", reasons=[reason],
                    route_hash=request.route_hash(),
                    provider=request.destination.provider, channel="cache")
                raise ConsentRequiredError((reason,))
        data = serialize_payload(payload)
        key = (quote.route_hash, quote.content_hash,
               request.project, request.all_paths)
        entry = {
            "route_hash": quote.route_hash,
            "content_hash": quote.content_hash,
            "allowed_categories": sorted(quote.allowed_categories),
            "allowed_sensitivity": quote.allowed_sensitivity,
            "effective_sensitivity": request.effective_sensitivity,
            "project": request.project,
            "all_paths": request.all_paths,
            "storage": bool(request.storage),
            "bytes": data,
            "created_at": now,
            "provider": request.destination.provider,
        }
        with self._cache_lock:
            self._cache[key] = entry
        self.audit.record(
            "cache_write",
            route_hash=quote.route_hash,
            content_hash=quote.content_hash,
            allowed_categories=sorted(quote.allowed_categories),
            allowed_sensitivity=quote.allowed_sensitivity,
            provider=request.destination.provider,
            channel="cache",
            storage=bool(request.storage),
            retention=request.retention,
            project=request.project,
            bytes_len=len(data),
        )
        return {
            "route_hash": quote.route_hash,
            "content_hash": quote.content_hash,
            "allowed_categories": sorted(quote.allowed_categories),
            "bytes_len": len(data),
        }

    def cache_read(
        self,
        request: OutboundRequest,
        *,
        content_hash: str | None = None,
        now: float | None = None,
    ) -> bytes | None:
        del now
        decision = self.evaluate(request)
        if not decision.allowed:
            self.audit.record(
                "cache_blocked", reasons=list(decision.reasons),
                decision=decision.to_dict())
            raise OutboundBlocked(decision.reasons, decision=decision)
        resolved = self._resolved_upstream(request.destination)
        if resolved == "\0resolver_failed" or (
                resolved is not None
                and str(resolved).strip().lower()
                != request.destination.upstream.strip().lower()):
            self.audit.record(
                "cache_blocked", reasons=["upstream_changed"],
                route_hash=request.route_hash(),
                provider=request.destination.provider, channel="cache")
            raise DestinationChangedError(
                ("upstream_changed",), decision=decision)
        route_hash = request.route_hash()
        with self._cache_lock:
            candidates = [
                (key, entry) for key, entry in self._cache.items()
                if key[0] == route_hash
                and (content_hash is None or key[1] == content_hash)
                and len(key) >= 4
                and key[2] == request.project
                and key[3] == request.all_paths
            ]
            if not candidates:
                self.audit.record(
                    "cache_miss", route_hash=route_hash,
                    provider=request.destination.provider, channel="cache")
                return None
            key, entry = sorted(
                candidates, key=lambda kv: kv[1]["created_at"])[-1]
            reasons: list[str] = []
            if _sha256_bytes(entry["bytes"]) != entry["content_hash"]:
                reasons.append("cache_content_corrupt")
            if not set(entry["allowed_categories"]) <= set(
                    decision.allowed_categories):
                reasons.append("cache_categories_not_allowed")
            if sensitivity_rank(entry.get("allowed_sensitivity", "unknown")
                                ) > sensitivity_rank(
                                    decision.allowed_sensitivity):
                reasons.append("cache_sensitivity_not_allowed")
            if sensitivity_rank(entry.get("effective_sensitivity", "unknown")
                                ) > sensitivity_rank(
                                    decision.allowed_sensitivity):
                reasons.append("cache_sensitivity_not_allowed")
            excluded: list[str] = []
            for seg in request.segments:
                allowed_seg = (
                    seg.label.known
                    and "unknown" not in seg.label.categories
                    and seg.label.categories <= decision.allowed_categories
                    and sensitivity_rank(seg.label.sensitivity)
                    <= sensitivity_rank(decision.allowed_sensitivity))
                if not allowed_seg and seg.text:
                    excluded.append(seg.text)
            reasons.extend(final_inspection_reasons(
                entry["bytes"], request=request, decision=decision,
                policy=self.policy, excluded_texts=excluded))
            if reasons:
                self.audit.record(
                    "cache_blocked", reasons=sorted(set(reasons)),
                    route_hash=route_hash,
                    provider=request.destination.provider, channel="cache")
                raise OutboundBlocked(tuple(sorted(set(reasons))),
                                      decision=decision)
            self.audit.record(
                "cache_read",
                route_hash=route_hash,
                content_hash=entry["content_hash"],
                provider=request.destination.provider,
                channel="cache",
                bytes_len=len(entry["bytes"]))
            return bytes(entry["bytes"])

    @property
    def cache_keys(self) -> tuple[tuple, ...]:
        with self._cache_lock:
            return tuple(sorted(self._cache))

    def export_audit(self, path: str | Path) -> Path:
        return self.audit.export(path)


__all__ = [
    "ConsentGrant",
    "ConsentRequiredError",
    "ConsentStore",
    "ContentChangedError",
    "ContentSegment",
    "CredentialBinding",
    "CredentialBoundaryError",
    "DATA_CATEGORIES",
    "Destination",
    "DestinationChangedError",
    "OUTBOUND_CHANNELS",
    "OutboundAudit",
    "OutboundBlocked",
    "OutboundDecision",
    "OutboundPolicy",
    "OutboundPolicyError",
    "OutboundQuote",
    "OutboundRequest",
    "OutboundRule",
    "PROVENANCE_OPERATIONS",
    "SendGate",
    "SendResult",
    "SensitivityLabel",
    "classify_text",
    "evaluate_policy",
    "final_inspection_reasons",
    "make_segment",
    "merge_labels",
    "messages_from_segments",
    "narrow_segments",
    "normalize_endpoint",
    "propagate_label",
    "serialize_payload",
    "through_attachment",
    "through_compaction",
    "through_handoff",
    "through_retrieval",
    "through_summary",
    "through_tool_output",
]
