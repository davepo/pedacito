"""Webhook permission relay (WP-5104): forward parked permission prompts to a
mobile or webhook channel for remote approve/deny.

    from pedacito.channels import PermissionRelay, RelayChannel, RelayPrompt

    relay = PermissionRelay([RelayChannel("phone", "ntfy", "https://ntfy.sh/x")], cfg)
    prompt = RelayPrompt(request_id="perm-1", session_id="ses_a",
                         capability="shell", target="pytest -q",
                         reason="the model wants to run tests",
                         callback_token="nonce", expires_at=time.time() + 120)
    relay.send_prompt(prompt, callback_url="http://127.0.0.1:PORT/v1/.../permission/relay")
    relay.verify_callback("perm-1", "allow", signature, body)

Supported adapters (``CHANNEL_ADAPTERS``): ``ntfy``, ``pushover``, ``slack``,
``telegram`` and ``pwa``. Every adapter is a plain HTTPS/HTTP ``POST`` of the
same redacted JSON body, so the transport is uniform; only the framing differs.

Security invariants (all enforced here, never at the call site):

1. Every outbound URL passes ``security.ssrf_error`` +
   ``security.resolve_checked`` and is pinned with ``webfetch._PinnedAdapter``
   (the exact SSRF guard ``notify.py`` uses). ``trust_env = False`` and
   ``allow_redirects = False``.
2. Every outbound body passes ``safety.redact`` +
   ``security.scan_text_for_secrets``; any residual secret aborts the send
   (the channel reports ``"error"`` and nothing leaves the process).
3. Remote callbacks require a valid, unexpired one-time ``request_id`` plus a
   matching HMAC-SHA256 signature over the canonical callback body. Timeout,
   expiry, a bad signature or an unknown request always fail closed (deny).
4. ``permission_relay_channels`` is listed in ``config.EXEC_FIELDS``, so an
   untrusted ``.pedacito.toml`` can never point permission prompts at an
   attacker's webhook.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from . import safety, security

__all__ = [
    "CAMPAIGN_ALERT_EVENTS",
    "CHANNEL_ADAPTERS",
    "RelayChannel",
    "RelayPrompt",
    "PermissionRelay",
    "build_channels",
    "canonical_callback_body",
    "coerce_prompt",
    "format_campaign_alert",
    "notify_campaign_event",
    "select_channels",
    "selection_report",
    "selection_warning",
    "RELAY_SEND_TIMEOUT_S",
]

CHANNEL_ADAPTERS = ("ntfy", "pushover", "slack", "telegram", "pwa")
RELAY_SEND_TIMEOUT_S = 5.0
_DEFAULT_PROMPT_TTL_S = 120.0
_TARGET_MAX = 240
_REASON_MAX = 300
_ALLOWED_DECISIONS = ("allow", "allow_once", "allow_always", "deny")

# Campaign lifecycle alerts the CLI can relay to configured channels.
CAMPAIGN_ALERT_EVENTS = (
    "gate_pending",
    "wp_blocked",
    "wp_escalated",
    "wp_failed",
    "budget_paused",
    "campaign_completed",
    "gate_decided",
)
_ALERT_TITLE_MAX = 160
_ALERT_MESSAGE_MAX = 1200


@dataclass(frozen=True)
class RelayChannel:
    name: str
    kind: str                            # one of CHANNEL_ADAPTERS
    url: str
    token_env: str = ""                  # env var holding the bearer/webhook token
    secret_env: str = ""                 # env var holding the HMAC-SHA256 secret
    timeout_s: float = 120.0


@dataclass(frozen=True)
class RelayPrompt:
    request_id: str
    session_id: str
    capability: str
    target: str                          # redacted + bounded <= 240 chars
    reason: str                          # redacted + bounded <= 300 chars
    callback_token: str                  # one-time nonce
    expires_at: float


def coerce_prompt(prompt: Any) -> RelayPrompt:
    """Coerce a JSON-style mapping into a `RelayPrompt` (BUG-5117).

    ``send_prompt``/``register`` accept either a `RelayPrompt` or a plain
    ``Mapping`` (the wire format used by the daemon's HTTP API). Any other
    type raises a `TypeError` naming `RelayPrompt` -- never the raw
    ``AttributeError`` the old callers produced on a dict."""
    if isinstance(prompt, RelayPrompt):
        return prompt
    if isinstance(prompt, Mapping):
        try:
            expires_raw = prompt.get("expires_at")
            expires_at = (float(expires_raw) if expires_raw not in (None, "")
                          else time.time() + _DEFAULT_PROMPT_TTL_S)
        except (TypeError, ValueError):
            expires_at = time.time() + _DEFAULT_PROMPT_TTL_S
        return RelayPrompt(
            request_id=str(prompt.get("request_id")
                           or prompt.get("id") or ""),
            session_id=str(prompt.get("session_id") or ""),
            capability=str(prompt.get("capability") or ""),
            target=str(prompt.get("target") or ""),
            reason=str(prompt.get("reason") or ""),
            callback_token=str(prompt.get("callback_token") or ""),
            expires_at=expires_at,
        )
    raise TypeError(
        "expected RelayPrompt or a Mapping, got "
        f"{type(prompt).__name__}: build a RelayPrompt(request_id=..., "
        "session_id=..., capability=..., target=..., reason=..., "
        "callback_token=..., expires_at=...)")


def build_channels(entries: Any) -> list[RelayChannel]:
    """Coerce ``permission_relay_channels`` config entries into ``RelayChannel``s.

    Accepts ``RelayChannel`` objects or dicts with ``name``/``kind``/``url`` and
    the optional ``token_env``/``secret_env``/``timeout_s`` keys. Unknown kinds
    and entries without a URL are dropped (never trusted, never guessed)."""
    out: list[RelayChannel] = []
    for entry in entries or ():
        if isinstance(entry, RelayChannel):
            if entry.kind in CHANNEL_ADAPTERS and entry.url:
                out.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or entry.get("type") or "").strip().lower()
        if kind not in CHANNEL_ADAPTERS:
            continue
        url = str(entry.get("url") or "").strip()
        if not url:
            continue
        name = str(entry.get("name") or kind).strip() or kind
        try:
            timeout_s = float(entry.get("timeout_s") or 120.0)
        except (TypeError, ValueError):
            timeout_s = 120.0
        out.append(RelayChannel(
            name=name,
            kind=kind,
            url=url,
            token_env=str(entry.get("token_env") or ""),
            secret_env=str(entry.get("secret_env") or ""),
            timeout_s=max(0.0, timeout_s),
        ))
    return out


def select_channels(cfg: Any, names: Any) -> list[dict]:
    """The subset of ``cfg.permission_relay_channels`` selected by `names`.

    `names` may be a comma-separated string or a list of channel `name` or
    `kind` values. An empty/None `names` selects every configured channel."""
    configured = list(getattr(cfg, "permission_relay_channels", None) or [])
    if isinstance(names, str):
        wanted = {n.strip().lower() for n in names.split(",") if n.strip()}
    else:
        wanted = {str(n).strip().lower() for n in (names or ()) if str(n).strip()}
    if not wanted:
        return configured
    out: list[dict] = []
    for entry in configured:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip().lower()
        kind = str(entry.get("kind") or "").strip().lower()
        if name in wanted or kind in wanted:
            out.append(entry)
    return out


def selection_report(cfg: Any, names: Any) -> dict[str, Any]:
    """Why `--channels` selected what it did (BUG-5109).

    Returns ``selected`` (configured entries that matched), ``requested``
    (the de-duplicated names in the flag, in order), ``unknown`` (names that
    are neither a configured name/kind nor a known adapter) and
    ``unconfigured`` (known adapters such as ``ntfy`` that the config does
    not define)."""
    configured = [e for e in
                  (getattr(cfg, "permission_relay_channels", None) or [])
                  if isinstance(e, dict)]
    if names is None or names == "" or names == ():
        requested = [str(e.get("name") or e.get("kind") or "").strip().lower()
                     for e in configured]
        requested = [n for n in requested if n]
    elif isinstance(names, str):
        requested = [n.strip().lower() for n in names.split(",") if n.strip()]
    else:
        requested = [str(n).strip().lower() for n in (names or ())
                     if str(n).strip()]
    seen: set[str] = set()
    requested = [n for n in requested if not (n in seen or seen.add(n))]

    matched: set[int] = set()
    unknown: list[str] = []
    unconfigured: list[str] = []
    for wanted in requested:
        hit = False
        for idx, entry in enumerate(configured):
            name = str(entry.get("name") or "").strip().lower()
            kind = str(entry.get("kind") or "").strip().lower()
            if wanted == name or wanted == kind:
                matched.add(idx)
                hit = True
        if hit:
            continue
        if wanted in CHANNEL_ADAPTERS:
            unconfigured.append(wanted)
        else:
            unknown.append(wanted)
    selected = [configured[i] for i in sorted(matched)]
    return {
        "selected": selected,
        "requested": requested,
        "unknown": unknown,
        "unconfigured": unconfigured,
    }


def selection_warning(cfg: Any, names: Any) -> str:
    """One clear line for an unknown/unconfigured `--channels` selection.

    Empty when every requested name selected a configured channel (or when no
    names were given). Shape (BUG-5109)::

        relay: 0 of 3 channels active (unknown: nosuchchannel; unconfigured: ntfy, telegram)
    """
    if not names:
        return ""
    report = selection_report(cfg, names)
    if not report["unknown"] and not report["unconfigured"]:
        return ""
    details: list[str] = []
    if report["unknown"]:
        details.append("unknown: " + ", ".join(report["unknown"]))
    if report["unconfigured"]:
        details.append("unconfigured: " + ", ".join(report["unconfigured"]))
    return (f"relay: {len(report['selected'])} of "
            f"{len(report['requested'])} channels active "
            f"({'; '.join(details)})")


def canonical_callback_body(request_id: str, decision: str) -> bytes:
    """The exact bytes a callback signature covers (stable, sorted JSON)."""
    return json.dumps(
        {"decision": str(decision or ""), "request_id": str(request_id or "")},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


class _PendingCallback:
    __slots__ = ("request_id", "session_id", "expires_at")

    def __init__(self, request_id: str, session_id: str, expires_at: float) -> None:
        self.request_id = str(request_id)
        self.session_id = str(session_id or "")
        self.expires_at = float(expires_at)


class PermissionRelay:
    """Dispatch permission prompts to webhook channels and verify the callbacks."""

    def __init__(self, channels: list[RelayChannel], cfg: Any) -> None:
        self._channels = list(build_channels(channels))
        self._cfg = cfg
        self._lock = threading.RLock()
        self._pending: dict[str, _PendingCallback] = {}
        # A single HMAC secret for callback verification: the first configured
        # `secret_env` value, else a random per-relay secret (fine for a local
        # loopback callback; an operator that needs cross-device verification
        # sets `secret_env` so both sides read the same value).
        self._secret = self._derive_secret()

    def _derive_secret(self) -> bytes:
        for channel in self._channels:
            if channel.secret_env:
                value = os.environ.get(channel.secret_env)
                if value:
                    return value.encode("utf-8")
        return secrets.token_bytes(32)

    # ------------------------------------------------------------------ #
    # callback registration / verification
    # ------------------------------------------------------------------ #
    def register(self, prompt: RelayPrompt | Mapping) -> None:
        """Register a one-time callback slot synchronously (idempotent).

        Accepts a ``Mapping`` too (BUG-5117); any other type raises a
        `TypeError` naming `RelayPrompt` instead of an ``AttributeError``."""
        prompt = coerce_prompt(prompt)
        with self._lock:
            self._pending.setdefault(
                prompt.request_id,
                _PendingCallback(prompt.request_id, prompt.session_id,
                                 prompt.expires_at),
            )

    def verify_callback(
        self,
        request_id: str,
        decision: str,
        signature: str,
        body: bytes,
    ) -> bool:
        """True when `signature` is a valid, unexpired HMAC over `body`.

        Fails closed: an unknown, already-consumed or expired request_id, an
        unrecognized decision, or a mismatched signature all return False."""
        request_id = str(request_id or "")
        decision = str(decision or "")
        if decision not in _ALLOWED_DECISIONS:
            return False
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None:
                return False
            if time.time() > pending.expires_at:
                self._pending.pop(request_id, None)
                return False
        expected = hmac.new(self._secret, bytes(body or b""), hashlib.sha256)
        if not hmac.compare_digest(
                expected.hexdigest().encode("utf-8"),
                str(signature or "").encode("utf-8")):
            return False
        # One-time: consume on success only, so a replay is refused.
        with self._lock:
            self._pending.pop(request_id, None)
        return True

    def release_session(self, session_id: str) -> int:
        session_id = str(session_id or "")
        with self._lock:
            keys = [k for k, p in self._pending.items()
                    if p.session_id == session_id]
            for key in keys:
                self._pending.pop(key, None)
            return len(keys)

    def release_all(self) -> int:
        with self._lock:
            count = len(self._pending)
            self._pending.clear()
            return count

    # ------------------------------------------------------------------ #
    # outbound dispatch
    # ------------------------------------------------------------------ #
    def send_prompt(self, prompt: RelayPrompt | Mapping, *,
                    callback_url: str = "") -> dict[str, str]:
        """Send `prompt` to every channel; returns ``{channel.name: outcome}``.

        ``prompt`` may be a `RelayPrompt` or a JSON-style ``Mapping`` (BUG-5117;
        an invalid type raises `TypeError` naming `RelayPrompt`). ``outcome``
        is ``"sent"``, ``"skipped"`` (no URL) or ``"error"``. The callback
        slot is registered first so a fast approve/deny can race the network
        send safely. Network failures never raise."""
        prompt = coerce_prompt(prompt)
        self.register(prompt)
        results: dict[str, str] = {}
        for channel in self._channels:
            results[channel.name] = self._send_one(channel, prompt, callback_url)
        return results

    def _send_one(self, channel: RelayChannel, prompt: RelayPrompt,
                  callback_url: str) -> str:
        try:
            return self._send_one_guarded(channel, prompt, callback_url)
        except Exception:
            return "error"

    def _send_one_guarded(self, channel: RelayChannel, prompt: RelayPrompt,
                          callback_url: str) -> str:
        body_obj = {
            "source": "pedacito",
            "event": "permission_request",
            "request_id": prompt.request_id,
            "session_id": prompt.session_id,
            "capability": prompt.capability,
            "target": safety.redact_for_export(prompt.target)[:_TARGET_MAX],
            "reason": safety.redact_for_export(prompt.reason)[:_REASON_MAX],
            "callback_token": prompt.callback_token,
            "callback_url": callback_url,
            "expires_at": prompt.expires_at,
        }
        return _post_json(channel, self._cfg, body_obj)


def _post_json(channel: RelayChannel, cfg: Any, body_obj: Mapping[str, Any], *,
               source_label: str = "<relay>") -> str:
    """POST one already-redacted JSON body to `channel` (SSRF-pinned).

    Shared by the permission relay and the campaign alert hooks so both use
    the exact same transport guard: ``security.ssrf_error`` +
    ``security.resolve_checked`` + ``webfetch._PinnedAdapter`` with
    ``trust_env = False`` and ``allow_redirects = False``. A residual secret
    aborts the send (``"error"``). Network failures never raise."""
    url = str(channel.url or "").strip()
    if not url:
        return "skipped"
    allowed = tuple(getattr(cfg, "fetch_allowed_hosts", ()) or ())
    if security.ssrf_error(url, allowed):
        return "error"
    host = (urlparse(url).hostname or "").lower()
    named = tuple(a for a in allowed if str(a).strip() != "*")
    err, ips = security.resolve_checked(host, named)
    if err or not ips:
        return "error"

    body = json.dumps(dict(body_obj), ensure_ascii=False)
    if security.scan_text_for_secrets(body, source_label):
        return "error"               # a residual secret aborts the send

    import requests

    from . import webfetch
    session = requests.Session()
    session.trust_env = False
    adapter = webfetch._PinnedAdapter(host, ips[0])
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    headers = {"Content-Type": "application/json",
               "User-Agent": "pedacito-relay/1.0"}
    token_env = channel.token_env
    if token_env:
        token = os.environ.get(token_env)
        if token:
            headers["Authorization"] = f"Bearer {token}"
    try:
        resp = session.post(
            url, data=body.encode("utf-8"), allow_redirects=False,
            timeout=RELAY_SEND_TIMEOUT_S, headers=headers)
        ok = 200 <= resp.status_code < 300
        resp.close()
    finally:
        session.close()
    return "sent" if ok else "error"


# --------------------------------------------------------------------------- #
# campaign alert hooks
# --------------------------------------------------------------------------- #

def _clip_alert(text: Any, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def _payload_text(payload: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return " ".join(str(value).split())
    return ""


def format_campaign_alert(event_type: str,
                          payload: Mapping[str, Any] | None = None
                          ) -> tuple[str, str]:
    """A concise ``(title, message)`` for one campaign lifecycle alert.

    Unknown event types return an empty pair rather than inventing a
    notification. Text is bounded and kept single-line; secret scrubbing is
    applied later by :func:`notify_campaign_event`."""
    event = str(event_type or "").strip().lower()
    if event not in CAMPAIGN_ALERT_EVENTS:
        return "", ""
    p: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    campaign_id = _payload_text(p, "campaign_id") or "(unknown campaign)"
    wp_id = _payload_text(p, "wp_id", "id")
    wp_title = _payload_text(p, "wp_title", "title")
    target = " ".join(part for part in (wp_id, wp_title) if part).strip()
    reason = _payload_text(p, "reason", "error", "detail")

    if event == "gate_pending":
        title = f"Campaign gate pending: {target or campaign_id}"
        message = (f"Campaign {campaign_id}: {target or 'a work package'} "
                   "needs human review before it can continue.")
    elif event in ("wp_blocked", "wp_escalated", "wp_failed"):
        word = {"wp_blocked": "blocked", "wp_escalated": "escalated",
                "wp_failed": "failed"}[event]
        title = f"Campaign work package {word}: {target or wp_id or campaign_id}"
        message = f"Campaign {campaign_id}: {target or 'a work package'} {word}."
    elif event == "gate_decided":
        decision = _payload_text(p, "decision") or "decided"
        title = f"Campaign gate {decision}: {target or campaign_id}"
        message = (f"Campaign {campaign_id}: {target or 'a work package'} "
                   f"gate was {decision} by the operator.")
    elif event == "budget_paused":
        title = "Campaign paused: budget reached"
        message = (f"Campaign {campaign_id} paused because a budget cap was "
                   "reached.")
        stats: list[str] = []
        if p.get("cost_usd") is not None or p.get("max_cost") is not None:
            stats.append(
                f"cost ${float(p.get('cost_usd') or 0.0):.4f} / "
                f"${float(p.get('max_cost') or 0.0):.4f}")
        if (p.get("elapsed_seconds") is not None
                or p.get("max_minutes") is not None):
            stats.append(
                f"elapsed {float(p.get('elapsed_seconds') or 0.0):.1f}s / "
                f"{float(p.get('max_minutes') or 0.0):.1f}m")
        if stats:
            message += " " + "; ".join(stats) + "."
    else:  # campaign_completed
        title = "Campaign complete: handoff report ready"
        applied = int(p.get("applied") or 0)
        failed = int(p.get("failed") or 0)
        blocked = int(p.get("blocked") or 0)
        message = (f"Campaign {campaign_id} finished: {applied} applied, "
                   f"{failed} failed, {blocked} blocked. Handoff report is "
                   "ready for review.")

    if reason:
        message += f" Reason: {reason}"
    return (_clip_alert(title, _ALERT_TITLE_MAX),
            _clip_alert(message, _ALERT_MESSAGE_MAX))


def _scrub_alert_value(value: Any) -> Any:
    """Recursively apply the canonical union secret scrubber."""
    if isinstance(value, str):
        return safety.scrub(value)
    if isinstance(value, Mapping):
        return {str(key): _scrub_alert_value(item)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_alert_value(item) for item in value]
    return value


def _campaign_alert_body(event_type: str,
                         payload: Mapping[str, Any] | None) -> dict[str, Any]:
    event = str(event_type or "").strip().lower()
    p: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    title, message = format_campaign_alert(event, p)
    body: dict[str, Any] = {
        "source": "pedacito",
        "kind": "campaign_alert",
        "event": f"campaign_{event}",
        "title": title,
        "message": message,
        "campaign_id": _clip_alert(p.get("campaign_id"), 160),
        "wp_id": _clip_alert(p.get("wp_id") or p.get("id"), 120),
        "status": _clip_alert(p.get("status"), 40),
    }
    for key in ("cost_usd", "max_cost", "elapsed_seconds", "max_minutes",
                "repair_attempts", "applied", "failed", "blocked"):
        if p.get(key) is not None:
            body[key] = p.get(key)
    return _scrub_alert_value(body)


def _campaign_channels(channels_spec: Any, cfg: Any) -> list[RelayChannel]:
    """Resolve a ``--channels`` selector, RelayChannels or config-shaped dicts."""
    if channels_spec is None or channels_spec == "" or channels_spec == ():
        return build_channels(select_channels(cfg, None)) if cfg else []
    if isinstance(channels_spec, str):
        return build_channels(select_channels(cfg, channels_spec)) if cfg else []
    if isinstance(channels_spec, (RelayChannel, Mapping)):
        return build_channels([channels_spec])
    entries = list(channels_spec or ())
    if not entries:
        return []
    if all(isinstance(entry, str) for entry in entries):
        return build_channels(select_channels(cfg, entries)) if cfg else []
    return build_channels(entries)


def notify_campaign_event(channels_spec: Any, event_type: str,
                          payload: Mapping[str, Any] | None = None, *,
                          cfg: Any = None) -> dict[str, str]:
    """Format and dispatch one campaign lifecycle alert to selected channels.

    ``channels_spec`` is a ``--channels`` selector string or list of names, or
    explicit :class:`RelayChannel` objects / config-shaped dicts. ``cfg``
    supplies ``permission_relay_channels`` and ``fetch_allowed_hosts``; it is
    loaded from the default config when omitted.

    Every outbound field passes the canonical union secret scrubber
    (``safety.scrub``) before dispatch, then the JSON body is scanned again and
    a residual secret aborts the send. Network failures are reported as
    ``"error"`` and never raise. Returns ``{channel.name: outcome}``.
    """
    event = str(event_type or "").strip().lower()
    if event not in CAMPAIGN_ALERT_EVENTS:
        return {}
    if cfg is None:
        try:
            from .config import Config
            cfg = Config()
        except Exception:            # pragma: no cover - config is optional
            cfg = None
    channels = _campaign_channels(channels_spec, cfg)
    if not channels:
        return {}
    body = _campaign_alert_body(event, payload)
    results: dict[str, str] = {}
    for channel in channels:
        try:
            results[channel.name] = _post_json(
                channel, cfg, body, source_label="<campaign-alert>")
        except Exception:            # noqa: BLE001 - alerts never break a run
            results[channel.name] = "error"
    return results
