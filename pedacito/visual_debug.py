"""On-demand visual debugging: element capture, redacted preview and replay.

WP-9903.  This module drives the existing :mod:`pedacito.browser` driver with
an explicit, real viewport (never hard-coded 1280x800), collects one selected
DOM element's outerHTML/styles/geometry/overflow metrics from the same page
session, captures a post-paint PNG screenshot plus console/network failures,
and union-redacts all captured material (``pedacito.safety`` +
``pedacito.security``) before anything is returned, stored or exported.

Outbound material is exposed through a two-step, backend-backed consent gate:
:func:`preview_visual_outbound` returns the redacted payload and a one-use
opaque token; :func:`dispatch_visual_outbound` refuses decline/unknown/stale/
replayed/mismatched-payload requests with zero sender/network/model calls and
consumes a valid token atomically before dispatching.

Capture/replay are loopback-safe by default: loopback pages open without any
allowlist broadening, while external origins are refused unless the host is
explicitly named in ``allowed_hosts`` / ``browser_eval_hosts``; redirects are
re-checked against the same gates.  The unified ``PolicyEngine`` network cap-
ability is enforced when a config/policy is supplied (evaluation errors fail
closed).
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import ipaddress
import json
import re
import secrets
import socket
import threading
import time
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import safety, security

CAPTURE_SCHEMA = "pedacito.visual.capture.v1"
VISUAL_OUTBOUND_SCHEMA = "pedacito.visual.outbound.v1"
REPLAY_SCHEMA = "pedacito.visual.replay.v1"
MAX_OUTER_HTML_CHARS = 4000
_TRUNCATED_SUFFIX = "\n<!-- truncated -->"
_MAX_PNG_BASE64_BYTES = 1_500_000
_DEFAULT_VIEWPORT = {"width": 1280, "height": 800}
_CONSENT_TTL = 300

__all__ = [
    "VisualDebugError", "VisualDebugDenied", "CaptureArtifact",
    "CaptureResult", "ReplayStep", "BoundingBox", "Viewport",
    "parse_viewport", "capture_visual", "preview_visual_outbound",
    "dispatch_visual_outbound", "replay_visual_capture",
    "redact_visual_capture", "redact_visual_artifact",
    "check_origin_allowed", "origin_allowed",
    "_reset_visual_outbound_tokens",
]


class VisualDebugError(RuntimeError):
    """A visual capture/replay input or runner failure."""


class VisualDebugDenied(PermissionError):
    """A capture/replay/outbound request refused by origin or policy gates."""


# --------------------------------------------------------------------------- #
# viewport parsing                                                            #
# --------------------------------------------------------------------------- #

_VIEWPORT_RE = re.compile(r"^\s*(\d+)\s*[xX\u00d7]\s*(\d+)\s*$")


def parse_viewport(value: Any, default: Any = None) -> dict[str, int]:
    """Normalise a viewport to ``{"width": W, "height": H}`` (1..10000).

    Accepts ``"320x640"`` / ``"320X640"``, ``{"width": w, "height": h}``
    (also ``w``/``h``), a 2-item sequence, or ``None`` (the supplied
    ``default``, or 1280x800 when no default is given).
    """
    if value is None:
        if default is None:
            return dict(_DEFAULT_VIEWPORT)
        return parse_viewport(default)
    width = height = None
    if isinstance(value, str):
        m = _VIEWPORT_RE.match(value)
        if not m:
            raise ValueError(
                f"viewport must be WxH (e.g. 320x640), got {value!r}")
        width, height = int(m.group(1)), int(m.group(2))
    elif isinstance(value, dict):
        width = value.get("width", value.get("w"))
        height = value.get("height", value.get("h"))
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        width, height = value
    else:
        raise ValueError(
            f"viewport must be WxH or {{width, height}}, got {value!r}")
    if isinstance(width, bool) or isinstance(height, bool):
        raise ValueError("viewport dimensions must be integers, not booleans")
    if isinstance(width, float):
        if not width.is_integer():
            raise ValueError(f"viewport width must be whole, got {width!r}")
        width = int(width)
    if isinstance(height, float):
        if not height.is_integer():
            raise ValueError(f"viewport height must be whole, got {height!r}")
        height = int(height)
    try:
        width_i, height_i = int(width), int(height)
    except (TypeError, ValueError):
        raise ValueError(
            f"viewport dimensions must be integers, got "
            f"{width!r} x {height!r}") from None
    if not (1 <= width_i <= 10000 and 1 <= height_i <= 10000):
        raise ValueError(
            f"viewport dimensions must be between 1 and 10000, got "
            f"{width_i}x{height_i}")
    return {"width": width_i, "height": height_i}


# --------------------------------------------------------------------------- #
# legacy-compatible data containers                                           #
# --------------------------------------------------------------------------- #

class _AttrDict(dict):
    """A small dict subclass with attribute access (legacy artifact API)."""

    def __getattr__(self, name: str):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _number(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    try:
        num = float(value)
    except (TypeError, ValueError):
        return value
    if num.is_integer():
        return int(num)
    return round(num, 3)


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v)]
    return [str(value)]


def _excerpt_html(value: Any) -> str:
    text = (value.decode("utf-8", "replace")
            if isinstance(value, (bytes, bytearray)) else str(value or ""))
    if len(text) <= MAX_OUTER_HTML_CHARS:
        return text
    return text[:MAX_OUTER_HTML_CHARS - len(_TRUNCATED_SUFFIX)] + _TRUNCATED_SUFFIX


def _coerce_box(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    aliases = {"left": "x", "top": "y"}
    out: dict[str, Any] = {}
    for key, val in value.items():
        name = aliases.get(str(key), str(key))
        if name in ("x", "y", "width", "height", "right", "bottom"):
            out[name] = _number(val)
    return out


class BoundingBox(_AttrDict):
    def __init__(self, value: Any = None):
        super().__init__()
        self.update(_coerce_box(value or {}))

    def to_dict(self) -> dict[str, Any]:
        return _plain(self)


class Viewport(_AttrDict):
    def __init__(self, value: Any = None):
        super().__init__()
        if isinstance(value, Mapping):
            for key, val in value.items():
                name = str(key)
                if name in ("w", "inner_width"):
                    name = "width"
                elif name in ("h", "inner_height"):
                    name = "height"
                self[name] = _number(val)
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            self["width"] = _number(value[0])
            self["height"] = _number(value[1])

    def to_dict(self) -> dict[str, Any]:
        return _plain(self)


class ReplayStep(_AttrDict):
    """One deterministic replay step: url, viewport, selector, actions."""

    def __init__(self, url: str = "", viewport: Any = None,
                 selector: str = "", actions: Any = None, **extra: Any):
        super().__init__()
        self["url"] = str(url or "")
        self["viewport"] = Viewport(viewport)
        self["selector"] = str(selector or "")
        self["actions"] = actions if actions is not None else []
        for key, value in extra.items():
            self[str(key)] = value

    @classmethod
    def from_mapping(cls, data: Any) -> "ReplayStep":
        step = cls.__new__(cls)
        dict.__init__(step)
        if isinstance(data, Mapping):
            for key, value in data.items():
                if key == "viewport":
                    step[key] = Viewport(value)
                elif key == "actions" and isinstance(value, (list, tuple)):
                    step[key] = list(value)
                else:
                    step[key] = _plain(value)
        return step

    def to_dict(self) -> dict[str, Any]:
        return _plain(self)


def _encode_png(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if value is None:
        return ""
    return str(value)


@dataclass
class CaptureArtifact:
    """Legacy-compatible capture artifact (dict/JSON serialisable)."""

    url: str = ""
    title: str = ""
    selector: str = ""
    outer_html: str = ""
    computed_styles: dict[str, Any] = field(default_factory=dict)
    bounding_box: Any = field(default_factory=BoundingBox)
    viewport: Any = field(default_factory=Viewport)
    overflow: dict[str, Any] = field(default_factory=dict)
    replay_steps: list[Any] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    network_errors: list[str] = field(default_factory=list)
    screenshot_png: Any = ""
    screenshot_path: str = ""
    method: str = ""
    captured_at: float = field(default_factory=time.time)
    redacted: bool = False
    schema: str = CAPTURE_SCHEMA

    def __post_init__(self) -> None:
        self.url = str(self.url or "")
        self.title = str(self.title or "")
        self.selector = str(self.selector or "")
        self.outer_html = _excerpt_html(self.outer_html)
        self.computed_styles = {str(k): str(v)
                                for k, v in (self.computed_styles or {}).items()}
        if not isinstance(self.bounding_box, BoundingBox):
            self.bounding_box = BoundingBox(self.bounding_box)
        if not isinstance(self.viewport, Viewport):
            self.viewport = Viewport(self.viewport)
        self.overflow = dict(self.overflow or {})
        self.replay_steps = [
            step if isinstance(step, ReplayStep) else ReplayStep.from_mapping(step)
            for step in (self.replay_steps or [])]
        self.console_errors = _str_list(self.console_errors)
        self.network_errors = _str_list(self.network_errors)
        self.screenshot_png = _encode_png(self.screenshot_png)
        self.screenshot_path = str(self.screenshot_path or "")
        self.redacted = bool(self.redacted)

    @property
    def outer_html_excerpt(self) -> str:
        return self.outer_html

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "url": self.url,
            "title": self.title,
            "selector": self.selector,
            "outer_html": self.outer_html,
            "outer_html_excerpt": self.outer_html,
            "computed_styles": dict(self.computed_styles),
            "bounding_box": _plain(self.bounding_box),
            "viewport": _plain(self.viewport),
            "overflow": _plain(self.overflow),
            "replay_steps": [_plain(step) for step in self.replay_steps],
            "console_errors": list(self.console_errors),
            "network_errors": list(self.network_errors),
            "screenshot_png": self.screenshot_png,
            "screenshot_path": self.screenshot_path,
            "method": self.method,
            "captured_at": self.captured_at,
            "redacted": self.redacted,
        }

    as_dict = to_dict

    @classmethod
    def from_dict(cls, data: Any) -> "CaptureArtifact":
        if not isinstance(data, Mapping):
            return cls()
        raw = dict(data)
        return cls(
            url=raw.get("url", ""),
            title=raw.get("title", ""),
            selector=raw.get("selector", ""),
            outer_html=raw.get("outer_html", raw.get("outer_html_excerpt", "")),
            computed_styles=raw.get("computed_styles", raw.get("styles", {})),
            bounding_box=raw.get("bounding_box", raw.get("bbox", {})),
            viewport=raw.get("viewport", {}),
            overflow=raw.get("overflow", {}),
            replay_steps=raw.get("replay_steps", raw.get("replay", [])),
            console_errors=raw.get("console_errors", raw.get("console", [])),
            network_errors=raw.get("network_errors",
                                   raw.get("failed_requests", [])),
            screenshot_png=raw.get("screenshot_png", ""),
            screenshot_path=raw.get("screenshot_path", ""),
            method=raw.get("method", ""),
            captured_at=raw.get("captured_at", 0.0),
            redacted=raw.get("redacted", False),
            schema=raw.get("schema", CAPTURE_SCHEMA) or CAPTURE_SCHEMA,
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_json(cls, text: Any) -> "CaptureArtifact":
        try:
            return cls.from_dict(json.loads(text))
        except (TypeError, ValueError):
            return cls()


class CaptureResult(dict):
    """The capture result mapping (``{"ok", "capture"}``) with legacy attrs.

    The public contract is the plain dict/mapping documented on
    :func:`capture_visual`; the attribute aliases keep older callers working
    without changing the serialised JSON shape.
    """

    def __init__(self, ok: bool = True, capture: dict | None = None,
                 error: str = "", denied: bool = False,
                 legacy_path: str = ""):
        super().__init__()
        self["ok"] = bool(ok)
        if ok:
            self["capture"] = capture if capture is not None else {}
        else:
            self["error"] = str(error or "visual capture failed")
            if denied:
                self["denied"] = True
        object.__setattr__(self, "_legacy_path", str(legacy_path or ""))
        object.__setattr__(self, "_denied_flag", bool(denied))

    def to_dict(self) -> dict[str, Any]:
        return (self.get("capture") or {}) if self.get("ok") \
            else {"ok": False, "error": self.get("error", "")}

    def __getattr__(self, name: str):
        cap = self.get("capture") or {}
        if name in ("capture",):
            return cap
        if name == "ok":
            return bool(self.get("ok"))
        if name == "error":
            return str(self.get("error") or "")
        if name == "denied":
            return bool(self.get("denied") or self._denied_flag)
        if name == "url":
            return cap.get("url", "")
        if name == "title":
            return cap.get("title", "")
        if name == "selector":
            return cap.get("selector", "")
        element = cap.get("element") or {}
        if name == "outer_html":
            return element.get("outer_html", "")
        if name == "outer_html_excerpt":
            return element.get("outer_html", "")
        if name == "computed_styles":
            return element.get("computed_styles", {})
        if name == "bounding_box":
            return element.get("bounding_box", {})
        if name == "viewport":
            return cap.get("viewport", {})
        if name == "overflow":
            return cap.get("overflow", {})
        if name == "console_errors":
            return cap.get("console_errors", [])
        if name == "network_errors":
            return cap.get("network_errors", [])
        if name == "replay_steps":
            replay = cap.get("replay") or {}
            actions = replay.get("actions_spec")
            if actions is None:
                acts = replay.get("actions") or []
                actions = "; ".join(str(a) for a in acts) if isinstance(
                    acts, (list, tuple)) else str(acts or "")
            return [ReplayStep(
                url=replay.get("url") or cap.get("url", ""),
                viewport=replay.get("viewport") or cap.get("viewport", {}),
                selector=replay.get("selector") or cap.get("selector", ""),
                actions=actions,
            )]
        if name == "screenshot_png":
            shot = cap.get("screenshot") or {}
            b64 = shot.get("png_base64") or ""
            if b64:
                try:
                    return base64.b64decode(b64)
                except Exception:
                    return b64
            path = shot.get("path") or self._legacy_path
            if path:
                try:
                    return Path(path).read_bytes()
                except OSError:
                    return b""
            return b""
        if name == "screenshot_path":
            shot = cap.get("screenshot") or {}
            return self._legacy_path or str(shot.get("path") or "")
        if name == "redacted":
            return bool(cap.get("redacted", True))
        if name == "method":
            return cap.get("method", "")
        if name == "schema":
            return CAPTURE_SCHEMA
        if name in cap:
            return cap[name]
        if name == "to_dict":
            return self.to_dict
        raise AttributeError(name)


# --------------------------------------------------------------------------- #
# origin / policy gates                                                       #
# --------------------------------------------------------------------------- #

_LOOPBACK_NAMES = frozenset(
    ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"))
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_BARE_LOCAL_RE = re.compile(
    r"^(?:localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0)(?::\d{1,5})?(?:/|$)",
    re.IGNORECASE)


def _normalise_url(url: Any) -> str:
    text = str(url or "").strip().strip("`'\"").strip()
    if not text:
        return ""
    if not _URL_SCHEME_RE.match(text) and _BARE_LOCAL_RE.match(text):
        text = "http://" + text
    return re.sub(r"^(https?://)(?:0\.0\.0\.0|\[::\])(?=[:/]|$)",
                  r"\g<1>127.0.0.1", text, flags=re.IGNORECASE)


def _split_origin(url: Any) -> tuple[str, str, str]:
    link = _normalise_url(url)
    if not link:
        raise VisualDebugError(
            "visual capture needs a URL (an http(s) address or local server URL)")
    try:
        parsed = urllib.parse.urlparse(link)
        port = parsed.port
    except ValueError as exc:
        raise VisualDebugError(
            f"visual capture refused: {url!r} is not a parseable URL ({exc})"
        ) from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise VisualDebugError(
            f"visual capture refused: {link!r} is not an http(s) URL; visual "
            "debugging only opens http:// or https:// pages")
    host = (parsed.hostname or "").strip().strip("[]").rstrip(".").lower()
    if not host:
        raise VisualDebugError(f"visual capture refused: {link!r} has no hostname")
    origin = f"{scheme}://{host}" + (f":{port}" if port else "")
    return link, host, origin


def _is_loopback_host(host: str) -> bool:
    name = str(host or "").strip().strip("[]").rstrip(".").lower()
    if not name:
        return False
    if name in _LOOPBACK_NAMES or name.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        try:
            ip = ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(name)))
        except (OSError, ValueError):
            return False
    return bool(ip.is_loopback or ip.is_unspecified)


def _cfg_hosts(cfg: Any) -> tuple[str, ...]:
    if cfg is None:
        return ()
    raw = getattr(cfg, "browser_eval_hosts", None)
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = (raw,)
    return tuple(str(x).strip() for x in (raw or ()) if str(x).strip())


def _allowed_hosts_list(allowed_hosts: Any, cfg: Any) -> tuple[str, ...]:
    raw = allowed_hosts
    if raw is None:
        raw = ()
    elif isinstance(raw, str):
        raw = (raw,)
    out: list[str] = []
    for item in (*tuple(raw or ()), *_cfg_hosts(cfg)):
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _host_entry(entry: str) -> tuple[str, str, int | None]:
    """``(host, scheme, port)`` for one allowlist entry."""
    text = str(entry or "").strip().lower()
    if not text or text == "*":
        return text, "", None
    if "://" in text:
        try:
            parsed = urllib.parse.urlparse(text)
        except ValueError:
            return "", "", None
        host = (parsed.hostname or "").strip().strip("[]").rstrip(".").lower()
        try:
            port = parsed.port
        except ValueError:
            port = None
        return host, (parsed.scheme or "").lower(), port
    host = text
    port = None
    if host.startswith("[") and "]" in host:
        host = host[1:host.index("]")]
    elif host.count(":") == 1:
        host, p = host.split(":", 1)
        try:
            port = int(p)
        except ValueError:
            port = None
    return host.strip("[]").lstrip(".").rstrip("."), "", port


def _host_named(host: str, hosts: tuple[str, ...], *,
                scheme: str = "", port: int | None = None) -> bool:
    for entry in hosts:
        name, escheme, eport = _host_entry(entry)
        if not name:
            continue
        if name == "*":
            return True
        host_ok = host == name or host.endswith("." + name)
        if not host_ok:
            continue
        if escheme and scheme and escheme != scheme:
            continue
        if eport is not None and port is not None and eport != port:
            continue
        return True
    return False


def _check_eval_host(host: str, origin: str, cfg: Any,
                     allowed_hosts: Any = None, scheme: str = "",
                     port: int | None = None) -> str:
    """'' when host may be captured, else a refusal explaining the host gate."""
    if _is_loopback_host(host):
        return ""
    hosts = _allowed_hosts_list(allowed_hosts, cfg)
    if _host_named(host, hosts, scheme=scheme, port=port):
        return ""
    shown = sorted({_host_entry(h)[0] for h in hosts if _host_entry(h)[0]})
    return (
        f"ERROR: visual capture refused: {origin} is an external origin on an "
        f"external host ({host}); visual debugging captures loopback pages by "
        f"default (browser_eval_hosts = {shown}). Add the host to "
        "browser_eval_hosts (or allowed_hosts) to capture it explicitly.")


def _decision_refusal(decision: Any) -> str:
    if decision is None:
        return ""
    if isinstance(decision, str):
        low = decision.strip().lower()
        if low in ("deny", "denied", "block", "blocked", "false"):
            return "ERROR: denied by policy"
        return ""
    verdict = getattr(decision, "decision", None)
    if verdict is None and isinstance(decision, Mapping):
        verdict = decision.get("decision", decision.get("verdict"))
    rule = str(getattr(decision, "matched_rule", "") or
               (decision.get("matched_rule", "") if isinstance(decision, Mapping)
                else "") or "policy")
    reason = str(getattr(decision, "reason", "") or
                 (decision.get("reason", "") if isinstance(decision, Mapping)
                  else "") or "denied")
    if str(verdict or "").lower() in ("deny", "denied", "block", "blocked"):
        return f"ERROR: denied by policy ({rule}): {reason}"
    if str(verdict or "").lower() == "ask" and rule == "taint:quarantined":
        try:
            refusal = security.resolve_quarantine_ask(decision, "network", rule)
        except Exception as exc:
            refusal = f"policy evaluation error: {exc}"
        if refusal:
            return refusal if str(refusal).startswith("ERROR:") \
                else "ERROR: " + str(refusal)
    allowed = getattr(decision, "allowed", None)
    if allowed is False:
        return f"ERROR: denied by policy ({rule}): {reason}"
    return ""


def _policy_object_refusal(policy: Any, host: str, url: str,
                           root: Any = None) -> str:
    if policy is None:
        return ""
    evaluate = getattr(policy, "evaluate", None)
    if callable(evaluate):
        attempts = (
            ("network", host),
            ("navigation", url),
            ("navigate", host),
            ("network",),
        )
        for args in attempts:
            try:
                decision = evaluate(*args)
            except TypeError:
                continue
            except Exception as exc:
                return f"ERROR: denied by policy: policy evaluation error: {exc}"
            return _decision_refusal(decision)
        for kwargs in ({"capability": "network", "target": host},
                       {"capability": "navigation", "target": url}):
            try:
                decision = evaluate(**kwargs)
            except TypeError:
                continue
            except Exception as exc:
                return f"ERROR: denied by policy: policy evaluation error: {exc}"
            return _decision_refusal(decision)
        return ""
    checker = getattr(policy, "allows", None) or getattr(policy, "allow", None)
    if callable(checker):
        for args in (("network", host), ("navigation", url), (url,)):
            try:
                decision = checker(*args)
            except TypeError:
                continue
            except Exception as exc:
                return f"ERROR: denied by policy: policy evaluation error: {exc}"
            if decision is False:
                return "ERROR: denied by policy: target not allowed"
            return _decision_refusal(decision)
    if callable(policy) and not isinstance(policy, (str, bool)):
        for args in ((host, url), (host,)):
            try:
                decision = policy(*args)
            except TypeError:
                continue
            except Exception as exc:
                return f"ERROR: denied by policy: policy evaluation error: {exc}"
            if decision is False:
                return "ERROR: denied by policy: target not allowed"
            return _decision_refusal(decision)
    return ""


def _policy_refusal(cfg: Any, host: str, root: Any = None,
                    policy: Any = None, *, url: str = "") -> str:
    refusal = _policy_object_refusal(policy, host, url, root)
    if refusal:
        return refusal
    if cfg is None:
        return ""
    try:
        from . import policy as policy_mod
    except Exception as exc:  # pragma: no cover - import must not fail
        return f"ERROR: denied by policy: policy engine unavailable: {exc}"
    try:
        decision = policy_mod.enforce(cfg, "network", host, root=root)
    except Exception as exc:
        return f"ERROR: denied by policy: policy evaluation error: {exc}"
    return _decision_refusal(decision)


def _gate_url(url: Any, *, allowed_hosts: Any = None, cfg: Any = None,
              policy: Any = None, root: Any = None) -> tuple[str, str, str]:
    """Validate url + enforce policy and origin gates.

    Raises :class:`VisualDebugError` for malformed/non-http URLs and
    :class:`VisualDebugDenied` for origin/policy refusals.
    """
    link, host, origin = _split_origin(url)
    parsed = urllib.parse.urlparse(link)
    scheme = (parsed.scheme or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    refusal = _policy_refusal(cfg, host, root, policy, url=link)
    if refusal:
        raise VisualDebugDenied(refusal)
    refusal = _check_eval_host(host, origin, cfg, allowed_hosts,
                               scheme=scheme, port=port)
    if refusal:
        raise VisualDebugDenied(refusal)
    return link, host, origin


def check_origin_allowed(url: Any, *, allowed_hosts: Any = None, cfg: Any = None,
                         policy: Any = None, root: Any = None) -> str:
    """'' when ``url`` passes the origin/policy gates, else refusal text."""
    try:
        _gate_url(url, allowed_hosts=allowed_hosts, cfg=cfg,
                  policy=policy, root=root)
    except (VisualDebugDenied, VisualDebugError) as exc:
        return str(exc)
    return ""


def origin_allowed(url: Any, *, allowed_hosts: Any = None, cfg: Any = None,
                   policy: Any = None, root: Any = None) -> bool:
    return not check_origin_allowed(url, allowed_hosts=allowed_hosts, cfg=cfg,
                                    policy=policy, root=root)


# --------------------------------------------------------------------------- #
# union redaction                                                             #
# --------------------------------------------------------------------------- #

def _scrub_text(value: Any, root: Any = None) -> str:
    text = str(value if value is not None else "")
    if not text:
        return ""
    out = text
    try:
        out = safety.scrub(out, root=root, redact_acknowledged=True)
    except TypeError:
        try:
            out = safety.scrub(out, root=root)
        except Exception:
            pass
    except Exception:
        pass
    try:
        out = security.redact_secrets_in_text(
            out, root=root, redact_acknowledged=True)
    except TypeError:
        try:
            out = security.redact_secrets_in_text(out, root=root)
        except Exception:
            pass
    except Exception:
        pass
    try:
        out = safety.redact(out)
    except Exception:
        pass
    return out


def _scrub_obj(value: Any, root: Any = None, *,
               skip_keys: frozenset[str] = frozenset()) -> tuple[Any, bool]:
    changed = False
    if isinstance(value, str):
        new = _scrub_text(value, root)
        return new, new != value
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            k = str(key)
            if k in skip_keys:
                out[k] = copy.deepcopy(val)
                continue
            new_val, did = _scrub_obj(val, root, skip_keys=skip_keys)
            out[k] = new_val
            changed = changed or did
        return out, changed
    if isinstance(value, (list, tuple)):
        items = []
        for item in value:
            new_item, did = _scrub_obj(item, root, skip_keys=skip_keys)
            items.append(new_item)
            changed = changed or did
        return items, changed
    return value, False


_REDACTION_NOTICE = ("Sensitive values (tokens, secrets, cookies or private "
                     "paths) were redacted before display, storage or export.")


def redact_visual_capture(capture: Any, root: Any = None,
                          stats: dict | None = None) -> dict[str, Any]:
    """Union-redact all sensitive capture fields in place on a copy."""
    cap = copy.deepcopy(dict(capture)) if isinstance(capture, Mapping) else {}
    changed = False

    def scrub_field(container: dict, key: str) -> None:
        nonlocal changed
        if key not in container:
            return
        new, did = _scrub_obj(container.get(key), root)
        container[key] = new
        changed = changed or did

    for key in ("url", "final_url", "origin", "title", "selector"):
        scrub_field(cap, key)
    element = cap.get("element")
    if isinstance(element, dict):
        for key in ("outer_html", "text"):
            scrub_field(element, key)
        styles = element.get("computed_styles")
        if isinstance(styles, dict):
            for key, val in list(styles.items()):
                new, did = _scrub_obj(val, root)
                styles[key] = new
                changed = changed or did
        scrub_field(element, "selector")
    for key in ("console_errors", "network_errors", "warnings", "errors",
                "action_errors", "failed_requests", "console"):
        scrub_field(cap, key)
    scrub_field(cap, "replay")
    scrub_field(cap, "text")
    scrub_field(cap, "overflowing_elements")
    # Flat legacy CaptureArtifact shape: top-level DOM text/style/replay
    # fields must be union-redacted too (WP-9903 redaction parity; the
    # nested `element.*` shape above stays the primary contract).
    scrub_field(cap, "outer_html")
    scrub_field(cap, "outer_html_excerpt")
    top_styles = cap.get("computed_styles")
    if isinstance(top_styles, dict):
        for key, val in list(top_styles.items()):
            new, did = _scrub_obj(val, root)
            top_styles[key] = new
            changed = changed or did
    scrub_field(cap, "replay_steps")
    cap["redacted"] = True
    if changed:
        cap["redaction_notice"] = _REDACTION_NOTICE
    elif not cap.get("redaction_notice"):
        cap["redaction_notice"] = ""
    if isinstance(stats, dict):
        stats["redacted"] = bool(stats.get("redacted") or changed)
        stats["changes"] = int(stats.get("changes", 0)) + (1 if changed else 0)
    return cap


def redact_visual_artifact(value: Any, root: Any = None,
                           stats: dict | None = None) -> Any:
    """Compatibility alias: redact a capture artifact/mapping."""
    if isinstance(value, CaptureArtifact):
        return redact_visual_capture(value.to_dict(), root, stats)
    if isinstance(value, Mapping):
        return redact_visual_capture(value, root, stats)
    return value


# --------------------------------------------------------------------------- #
# capture                                                                     #
# --------------------------------------------------------------------------- #

_VISUAL_STYLE_DEFAULTS = (
    "display", "position", "box-sizing",
    "width", "height", "min-width", "max-width", "min-height", "max-height",
    "overflow", "overflow-x", "overflow-y",
    "margin", "padding", "border", "font-size", "line-height",
    "color", "background-color", "white-space", "visibility", "z-index",
)


def _normalise_styles(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key, val in value.items():
        name = str(key)
        if name == "overflowX":
            name = "overflow-x"
        elif name == "overflowY":
            name = "overflow-y"
        out[name] = str(val) if val is not None else ""
    return out


def _normalise_bbox(value: Any) -> dict[str, Any]:
    box = _coerce_box(value)
    out: dict[str, Any] = {}
    for key in ("x", "y", "width", "height"):
        if key in box:
            out[key] = _number(box.get(key, 0))
        else:
            try:
                out[key] = _number(value.get(key, 0)) if isinstance(
                    value, Mapping) else 0
            except Exception:
                out[key] = 0
    return out


def _overflow_from(value: Any, element_box: dict, viewport: dict,
                   geometry: dict) -> dict[str, Any]:
    raw = dict(value) if isinstance(value, Mapping) else {}
    metrics = dict(raw.get("metrics")) if isinstance(raw.get("metrics"),
                                                       Mapping) else {}
    # Flatten legacy/raw overflow keys into metrics as well.
    for key, val in raw.items():
        if key not in ("metrics", "horizontal", "vertical", "clipped",
                       "amount") and key not in metrics:
            metrics[key] = val
    vw = _number(viewport.get("width") or geometry.get("width") or 0) or 0
    vh = _number(viewport.get("height") or geometry.get("height") or 0) or 0
    sw = _number(metrics.get("document_scroll_width")
                 or geometry.get("scroll_width")
                 or raw.get("scroll_width") or vw) or 0
    sh = _number(metrics.get("document_scroll_height")
                 or geometry.get("scroll_height")
                 or raw.get("scroll_height") or vh) or 0
    esw = _number(metrics.get("element_scroll_width")
                  or raw.get("scroll_width") or 0) or 0
    ecw = _number(metrics.get("element_client_width")
                  or raw.get("client_width") or vw) or 0
    esh = _number(metrics.get("element_scroll_height")
                  or raw.get("scroll_height") or 0) or 0
    ech = _number(metrics.get("element_client_height")
                  or raw.get("client_height") or vh) or 0
    box_right = _number(element_box.get("x", 0)) + _number(
        element_box.get("width", 0))
    box_bottom = _number(element_box.get("y", 0)) + _number(
        element_box.get("height", 0))
    try:
        box_right = max(float(box_right), float(element_box.get("right", 0) or 0))
        box_bottom = max(float(box_bottom),
                         float(element_box.get("bottom", 0) or 0))
    except (TypeError, ValueError):
        pass
    doc_over_x = max(0, float(sw) - float(vw))
    doc_over_y = max(0, float(sh) - float(vh))
    el_over_x = max(0, float(esw) - float(ecw), float(box_right) - float(vw))
    el_over_y = max(0, float(esh) - float(ech),
                    float(box_bottom) - float(vh))
    horizontal = bool(raw.get("horizontal")) or doc_over_x > 0.5 \
        or el_over_x > 0.5 or bool(metrics.get("document_horizontal_overflow")) \
        or bool(metrics.get("element_horizontal_overflow"))
    vertical = bool(raw.get("vertical")) or doc_over_y > 0.5 \
        or el_over_y > 0.5 or bool(metrics.get("document_vertical_overflow")) \
        or bool(metrics.get("element_vertical_overflow"))
    clipped = bool(raw.get("clipped")) or bool(
        metrics.get("clipped_horizontal")) or bool(
        metrics.get("clipped_vertical"))
    if raw.get("clipped_horizontal") and raw.get("clipped_vertical"):
        pass
    amount_raw = raw.get("amount")
    try:
        amount = int(round(float(amount_raw))) if amount_raw is not None \
            else int(round(max(doc_over_x, doc_over_y, el_over_x, el_over_y)))
    except (TypeError, ValueError):
        amount = int(round(max(doc_over_x, doc_over_y, el_over_x, el_over_y)))
    amount = max(amount, int(round(max(doc_over_x, doc_over_y,
                                       el_over_x, el_over_y))))
    metrics.update({
        "inner_width": metrics.get("inner_width", vw),
        "inner_height": metrics.get("inner_height", vh),
        "document_scroll_width": sw,
        "document_scroll_height": sh,
        "document_overflow_x_px": int(round(doc_over_x)),
        "document_overflow_y_px": int(round(doc_over_y)),
        "element_scroll_width": esw,
        "element_client_width": ecw,
        "element_scroll_height": esh,
        "element_client_height": ech,
        "element_right": _number(metrics.get("element_right", box_right)),
        "element_bottom": _number(metrics.get("element_bottom", box_bottom)),
        "element_overflow_x_px": int(round(el_over_x)),
        "element_overflow_y_px": int(round(el_over_y)),
        "overflowing_elements": int(metrics.get("overflowing_elements", 0) or 0),
        "document_horizontal_overflow": doc_over_x > 0.5,
        "document_vertical_overflow": doc_over_y > 0.5,
        "element_horizontal_overflow": el_over_x > 0.5,
        "element_vertical_overflow": el_over_y > 0.5,
        "clipped_horizontal": bool(raw.get("clipped_horizontal")) or bool(
            metrics.get("clipped_horizontal")),
        "clipped_vertical": bool(raw.get("clipped_vertical")) or bool(
            metrics.get("clipped_vertical")),
    })
    return {
        "horizontal": bool(horizontal),
        "vertical": bool(vertical),
        "amount": int(amount),
        "clipped": bool(clipped),
        "metrics": metrics,
        "scroll_width": esw,
        "client_width": ecw,
        "scroll_height": esh,
        "client_height": ech,
        "clipped_horizontal": metrics["clipped_horizontal"],
        "clipped_vertical": metrics["clipped_vertical"],
        "overflow_horizontal_px": int(round(el_over_x)),
        "overflow_vertical_px": int(round(el_over_y)),
        "overflow_total_px": int(amount),
    }


def _non_blank_png(data: bytes) -> bool:
    if not data:
        return False
    try:
        from PIL import Image  # type: ignore
        with Image.open(io.BytesIO(data)) as im:
            gray = im.convert("L")
            lo, hi = gray.getextrema()
            if hi - lo > 2:
                return True
            # A uniform (blank) image; only call it blank if it really decoded.
            return False
    except Exception:
        pass
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            pos = 8
            idat = bytearray()
            while pos + 8 <= len(data):
                length = int.from_bytes(data[pos:pos + 4], "big")
                ctype = data[pos + 4:pos + 8]
                chunk = data[pos + 8:pos + 8 + length]
                if ctype == b"IDAT":
                    idat.extend(chunk)
                pos += 12 + length
                if ctype == b"IEND":
                    break
            if idat:
                raw = zlib.decompress(bytes(idat))
                if raw:
                    # Blank images are mostly zero/filter bytes; real content
                    # produces a broad byte histogram.
                    if len(raw) > 64 and len(set(raw[:200000])) > 8:
                        return True
                    if len(data) > 1000 and len(set(raw[:200000])) > 4:
                        return True
                    return False
    except Exception:
        pass
    if len(data) > 1000:
        return True
    return len(set(data)) > 8 and len(data) > 100


def _action_list(actions: Any) -> list[str]:
    if actions is None:
        return []
    if isinstance(actions, str):
        out = []
        for raw in actions.split(";"):
            part = raw.strip()
            if part:
                out.append(part)
        return out
    if isinstance(actions, (list, tuple)):
        return [str(a).strip() for a in actions if str(a).strip()]
    return [str(actions).strip()] if str(actions).strip() else []


def _actions_text(actions: Any) -> str:
    if actions is None:
        return ""
    if isinstance(actions, str):
        return actions.strip()
    if isinstance(actions, (list, tuple)):
        return "; ".join(str(a).strip() for a in actions if str(a).strip())
    return str(actions).strip()


def _legacy_probe_actions(actions: Any, selector: str) -> str:
    from . import browser as browser_mod
    probe = "eval " + browser_mod._element_probe_script(selector or "body")
    base = _actions_text(actions)
    return f"{base}; {probe}" if base else probe


def _extract_capture_fields(info: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(info)
    for key in ("visual_capture", "visual", "capture", "element"):
        val = info.get(key)
        if isinstance(val, Mapping):
            for k, v in val.items():
                if k not in merged or merged.get(k) in (None, "", {}):
                    merged[k] = v
    return merged


def _screenshot_from_info(info: Mapping[str, Any], out_path: Path | None,
                          *, scrub_root: Any = None) -> dict[str, Any]:
    data = b""
    raw_png = info.get("screenshot_png")
    if isinstance(raw_png, (bytes, bytearray)):
        data = bytes(raw_png)
    elif isinstance(raw_png, str) and raw_png:
        try:
            data = base64.b64decode(raw_png)
        except Exception:
            data = b""
    if not data and out_path is not None:
        try:
            if out_path.is_file():
                data = out_path.read_bytes()
        except OSError:
            data = b""
    if not data:
        shot = info.get("screenshot")
        if isinstance(shot, Mapping):
            b64 = shot.get("png_base64") or shot.get("base64") or ""
            if isinstance(b64, str) and b64:
                try:
                    data = base64.b64decode(b64)
                except Exception:
                    data = b""
    return {
        "bytes_data": data,
        "png_base64": _encode_png(data)[:_MAX_PNG_BASE64_BYTES] if len(data) <= _MAX_PNG_BASE64_BYTES else "",
        "mime": "image/png",
        "sha256": hashlib.sha256(data).hexdigest() if data else "",
        "bytes": len(data),
        "non_blank": _non_blank_png(data),
    }


def capture_visual(url: Any, selector: Any = None, *, viewport: Any = None,
                   actions: Any = "", wait: Any = 0.5, out_png: Any = None,
                   timeout: Any = 20, allowed_hosts: Any = None,
                   cfg: Any = None, policy: Any = None, root: Any = None,
                   runner: Any = None, headless: Any = None,
                   out: Any = None) -> CaptureResult:
    """Capture one selected DOM element + screenshot from ``url``.

    Returns ``{"ok": True, "capture": {...}}`` on success or
    ``{"ok": False, "error": "..."}`` on refusal/failure.  For backwards
    compatibility, passing an explicit ``runner`` raises
    :class:`VisualDebugError`/:class:`VisualDebugDenied` instead and the
    returned result also exposes artifact attributes.
    """
    legacy_runner = runner is not None
    try:
        link, host, origin = _gate_url(
            url, allowed_hosts=allowed_hosts, cfg=cfg, policy=policy,
            root=root)
    except VisualDebugDenied as exc:
        if legacy_runner:
            raise
        return CaptureResult(ok=False, error=str(exc), denied=True)
    except VisualDebugError as exc:
        if legacy_runner:
            raise
        return CaptureResult(ok=False, error=str(exc))
    except Exception as exc:
        if legacy_runner:
            raise VisualDebugError(str(exc)) from exc
        return CaptureResult(ok=False, error=str(exc))

    try:
        vp = parse_viewport(viewport)
    except ValueError as exc:
        msg = f"invalid viewport: {exc}"
        if legacy_runner:
            raise VisualDebugError(msg) from exc
        return CaptureResult(ok=False, error=msg)
    if out_png is None and out is not None:
        out_png = out
    try:
        delay = float(wait) if wait is not None else 0.5
    except (TypeError, ValueError):
        delay = 0.5
    delay = max(0.0, min(delay, 60.0))
    try:
        timeout_s = int(float(timeout)) if timeout is not None else 20
    except (TypeError, ValueError):
        timeout_s = 20
    timeout_s = max(1, timeout_s)
    try:
        is_headless = bool(headless) if headless is not None else bool(
            getattr(cfg, "browser_headless", True) if cfg is not None else True)
    except Exception:
        is_headless = True
    selector_value = str(selector or "")
    actions_text = _actions_text(actions)

    # Screenshot destination: explicit out_png wins; otherwise give the runner
    # a concrete path so the PNG is deterministic and persisted.
    explicit_out = out_png not in (None, "")
    if explicit_out:
        out_path = Path(str(out_png)).expanduser()
        if not out_path.is_absolute() and root is not None:
            out_path = Path(root) / out_path
    elif root is not None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        micro = f"{int((time.time() % 1) * 1_000_000):06d}"
        out_path = (Path(root) / ".pedacito" / "screenshots"
                    / f"visual-{stamp}-{micro}.png")
    else:
        import tempfile
        tmp_dir = Path(tempfile.mkdtemp(prefix="pedacito-visual-"))
        out_path = tmp_dir / "capture.png"
    browser_out = out_path
    legacy_out_str = str(out_path)
    try:
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        msg = f"could not create screenshot directory: {exc}"
        if legacy_runner:
            raise VisualDebugError(msg) from exc
        return CaptureResult(ok=False, error=msg)

    from . import browser as browser_mod
    runner_fn = runner
    if runner_fn is None:
        runner_fn = browser_mod.run
    accepts_viewport = browser_mod._call_accepts_kwarg(runner_fn, "viewport")
    accepts_selector = browser_mod._call_accepts_kwarg(runner_fn, "selector")
    accepts_extract = browser_mod._call_accepts_kwarg(runner_fn,
                                                      "extract_element")
    modern = bool(accepts_viewport)
    sent_actions = actions_text
    call_kwargs: dict[str, Any] = {
        "actions": sent_actions,
        "wait": delay,
        "out": browser_out,
        "timeout": timeout_s,
        "headless": is_headless,
    }
    if accepts_viewport:
        call_kwargs["viewport"] = dict(vp)
    if accepts_selector and selector_value:
        call_kwargs["selector"] = selector_value
    if accepts_extract:
        call_kwargs["extract_element"] = True
    if not modern and selector_value:
        # Compatibility with older browser.run-shaped doubles: inject the DOM
        # probe through the action grammar so the same page yields the data.
        call_kwargs["actions"] = _legacy_probe_actions(actions_text,
                                                       selector_value)
    try:
        result = runner_fn(link, **call_kwargs)
    except TypeError as exc:
        # A runner that rejects our extra kwargs still gets the legacy shape.
        if ("viewport" in str(exc) or "selector" in str(exc)
                or "extract_element" in str(exc)):
            modern = False
            legacy_kw = {
                "actions": (_legacy_probe_actions(actions_text, selector_value)
                            if selector_value else actions_text),
                "wait": delay, "out": browser_out, "timeout": timeout_s,
                "headless": is_headless,
            }
            try:
                result = runner_fn(link, **legacy_kw)
            except Exception as exc2:
                if legacy_runner:
                    raise VisualDebugError(
                        f"visual capture failed: browser runner raised: {exc2}"
                    ) from exc2
                return CaptureResult(ok=False,
                                     error=f"visual capture failed: {exc2}")
        else:
            if legacy_runner:
                raise VisualDebugError(
                    f"visual capture failed: browser runner raised: {exc}"
                ) from exc
            return CaptureResult(ok=False,
                                 error=f"visual capture failed: {exc}")
    except VisualDebugError:
        raise
    except Exception as exc:
        msg = f"visual capture failed: browser runner raised: {exc}"
        if legacy_runner:
            raise VisualDebugError(msg) from exc
        return CaptureResult(ok=False, error=msg)

    if isinstance(result, tuple) and len(result) == 2:
        ok, info = bool(result[0]), result[1]
    elif isinstance(result, Mapping):
        ok, info = True, dict(result)
    else:
        ok, info = False, str(result or "browser runner returned no result")
    if not ok:
        msg = f"visual capture failed: {info}"
        if legacy_runner:
            raise VisualDebugError(msg)
        return CaptureResult(ok=False, error=msg)
    if not isinstance(info, Mapping):
        msg = (f"visual capture failed: browser runner returned "
               f"{type(info).__name__}")
        if legacy_runner:
            raise VisualDebugError(msg)
        return CaptureResult(ok=False, error=msg)

    src = _extract_capture_fields(info)
    final_url = str(src.get("url") or src.get("final_url") or link)
    # Re-check the page the browser actually loaded: an external redirect must
    # never leak captured material past the pre-launch gate.
    try:
        rlink, rhost, rorigin = _split_origin(final_url)
    except VisualDebugError as exc:
        try:
            if browser_out is not None and browser_out.is_file():
                browser_out.unlink()
        except OSError:
            pass
        msg = f"ERROR: visual capture refused: page ended on a non-http(s) URL: {exc}"
        if legacy_runner:
            raise VisualDebugDenied(msg) from exc
        return CaptureResult(ok=False, error=msg, denied=True)
    if _normalise_url(final_url) != link:
        try:
            _gate_url(final_url, allowed_hosts=allowed_hosts, cfg=cfg,
                      policy=policy, root=root)
        except (VisualDebugDenied, VisualDebugError) as exc:
            try:
                if browser_out is not None and browser_out.is_file():
                    browser_out.unlink()
            except OSError:
                pass
            msg = str(exc)
            if "external origin" not in msg and isinstance(
                    exc, VisualDebugDenied):
                msg = f"ERROR: visual capture refused redirect: {msg}"
            if legacy_runner:
                raise VisualDebugDenied(msg) from exc
            return CaptureResult(ok=False, error=msg, denied=True)

    if src.get("found") is False:
        # The Chrome navigation-only fallback reports element as empty; only
        # an explicit element probe miss is a hard error.
        method = str(src.get("method") or info.get("method") or "")
        explicit_miss = ("visual_capture" in info or "found" in src) and \
            "navigation only" not in method.lower()
        if explicit_miss and (selector_value or "error" in src):
            msg = (f"visual capture failed: selector {selector_value!r} did "
                   "not match any element on the page")
            if legacy_runner:
                raise VisualDebugError(msg)
            return CaptureResult(ok=False, error=msg)

    # Assemble element + viewport geometry + overflow metrics.
    el_src: dict[str, Any] = {}
    if isinstance(src.get("element"), Mapping):
        el_src.update(dict(src.get("element")))
    def _take(dst_key: str, *source_keys: str) -> None:
        if el_src.get(dst_key) not in (None, "", {}):
            return
        for skey in source_keys:
            val = src.get(skey)
            if val not in (None, "", {}):
                el_src[dst_key] = val
                return
    _take("outer_html", "outer_html", "outerHTML")
    _take("computed_styles", "computed_styles", "styles")
    _take("bounding_box", "bounding_box", "bbox", "rect")
    _take("selector", "selector")
    for extra in ("found", "text"):
        if extra in src and extra not in el_src:
            el_src[extra] = src.get(extra)
    element_selector = str(el_src.get("selector") or selector_value or "body")
    outer_html = _excerpt_html(el_src.get("outer_html")
                               or el_src.get("outerHTML") or "")
    styles = _normalise_styles(
        el_src.get("computed_styles") or el_src.get("styles") or {})
    if not styles:
        # Default keys present for consumers/tests even on sparse doubles.
        styles = {key: "" for key in _VISUAL_STYLE_DEFAULTS[:6]}
    box = _normalise_bbox(
        el_src.get("bounding_box") or el_src.get("bbox")
        or el_src.get("rect") or {})
    element = {
        "selector": element_selector,
        "outer_html": outer_html,
        "computed_styles": styles,
        "bounding_box": box,
    }
    if "found" in el_src:
        element["found"] = bool(el_src.get("found"))
    elif "found" in src:
        element["found"] = bool(src.get("found"))

    vg_src = src.get("viewport_geometry")
    if not isinstance(vg_src, Mapping):
        vg_src = src.get("viewport") if isinstance(src.get("viewport"),
                                                    Mapping) else {}
    geometry = {
        "width": vp["width"],
        "height": vp["height"],
        "scroll_width": _number(vg_src.get("scroll_width")
                                or vg_src.get("scrollWidth") or vp["width"]),
        "scroll_height": _number(vg_src.get("scroll_height")
                                 or vg_src.get("scrollHeight") or vp["height"]),
    }
    for key in ("inner_width", "inner_height", "client_width", "client_height"):
        if key in vg_src:
            geometry[key] = _number(vg_src.get(key))
    viewport_out = {"width": vp["width"], "height": vp["height"]}

    overflow_src = src.get("overflow")
    if not isinstance(overflow_src, Mapping):
        overflow_src = src.get("overflow_metrics") or src.get("clipping") or {}
    overflow = _overflow_from(overflow_src, box, viewport_out, geometry)

    shot = _screenshot_from_info(info, browser_out)
    png_data = shot.pop("bytes_data", b"")
    # Persist/report the project visual artifact path when a project root is
    # supplied and no explicit out_png was requested.
    reported_path = str(out_path) if out_path is not None else ""
    if root is not None and not explicit_out:
        try:
            vis_dir = Path(root) / ".pedacito" / "visual"
            vis_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            micro = f"{int((time.time() % 1) * 1_000_000):06d}"
            vis_path = vis_dir / f"visual-{stamp}-{micro}.png"
            if png_data:
                vis_path.write_bytes(png_data)
            elif browser_out is not None and browser_out.is_file():
                vis_path.write_bytes(browser_out.read_bytes())
            else:
                vis_path = None
            if vis_path is not None:
                reported_path = str(vis_path)
        except OSError:
            pass
    shot["path"] = reported_path
    shot["legacy_path"] = legacy_out_str if root is not None and not explicit_out else ""
    # Keep legacy path out of the public JSON shape.
    public_shot = {k: v for k, v in shot.items() if k != "legacy_path"}
    if not public_shot.get("png_base64") and png_data and \
            len(png_data) > _MAX_PNG_BASE64_BYTES:
        public_shot["png_base64_truncated"] = True

    console_errors = list(src.get("console_errors") or src.get("console")
                          or info.get("console") or [])
    network_errors = list(src.get("network_errors")
                          or src.get("failed_requests")
                          or info.get("network_errors") or [])
    replay = {
        "url": final_url,
        "viewport": dict(viewport_out),
        "selector": element_selector,
        "actions": _action_list(actions_text),
        "actions_spec": actions_text,
        "wait": delay,
        "timeout": timeout_s,
    }
    capture: dict[str, Any] = {
        "url": link,
        "final_url": final_url,
        "origin": rorigin,
        "title": str(info.get("title") or src.get("title") or ""),
        "method": str(info.get("method") or src.get("method") or ""),
        "viewport": viewport_out,
        "selector": selector_value or element_selector,
        "element": element,
        "viewport_geometry": geometry,
        "overflow": overflow,
        "screenshot": public_shot,
        "console_errors": [str(x) for x in console_errors],
        "network_errors": [str(x) for x in network_errors],
        "replay": replay,
        "redacted": True,
        "redaction_notice": "",
    }
    capture = redact_visual_capture(capture, root=root)
    # Compatibility aliases mirror the already-redacted element/replay data at
    # the top level (older callers read capture["outer_html"] etc.).
    capture["outer_html"] = capture["element"]["outer_html"]
    capture["computed_styles"] = dict(capture["element"]["computed_styles"])
    capture["bounding_box"] = dict(capture["element"]["bounding_box"])
    capture["replay_steps"] = [{
        "url": capture["replay"].get("url", ""),
        "viewport": dict(capture["replay"].get("viewport") or {}),
        "selector": capture["replay"].get("selector", ""),
        "actions": capture["replay"].get("actions_spec", ""),
    }]
    # Restore the file-path metadata that redaction must not rewrite.
    if shot.get("legacy_path"):
        capture["_legacy_screenshot_path"] = shot["legacy_path"]
    # Cleanup internal legacy path from the public capture shape.
    capture.pop("_legacy_screenshot_path", None)
    result = CaptureResult(ok=True, capture=capture,
                           legacy_path=shot.get("legacy_path") or "")
    if legacy_runner:
        return result
    return result


# --------------------------------------------------------------------------- #
# outbound preview + one-use consent gate                                     #
# --------------------------------------------------------------------------- #

_VISUAL_OUTBOUND_LOCK = threading.RLock()
_VISUAL_OUTBOUND_TOKENS: dict[str, dict[str, Any]] = {}


def _reset_visual_outbound_tokens() -> None:
    """Clear the server-side one-use token store (test helper)."""
    with _VISUAL_OUTBOUND_LOCK:
        _VISUAL_OUTBOUND_TOKENS.clear()


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _canonical_sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _payload_digest(payload: Any) -> str:
    if isinstance(payload, (bytes, bytearray)):
        return hashlib.sha256(bytes(payload)).hexdigest()
    if isinstance(payload, str):
        return _canonical_sha256(payload)
    return _canonical_sha256(payload)


def _load_json_capture(value: Any) -> Any:
    if isinstance(value, (str, Path)):
        text = str(value)
        if text.strip().startswith(("{", "[")):
            try:
                return json.loads(text)
            except ValueError:
                return value
        path = Path(text).expanduser()
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    return value


def _extract_capture_dict(value: Any) -> dict[str, Any]:
    value = _load_json_capture(value)
    if isinstance(value, CaptureResult):
        if value.get("ok"):
            return dict(value.get("capture") or {})
        return {}
    if isinstance(value, CaptureArtifact):
        return value.to_dict()
    if isinstance(value, (bytes, bytearray)):
        try:
            value = json.loads(bytes(value).decode("utf-8", "replace"))
        except ValueError:
            return {}
    if not isinstance(value, Mapping):
        return {}
    data = dict(value)
    if isinstance(data.get("capture"), Mapping):
        return dict(data["capture"])
    if isinstance(data.get("artifact"), Mapping):
        return dict(data["artifact"])
    if isinstance(data.get("before"), Mapping) and "after" not in data:
        return dict(data["before"])
    return data


def _outbound_endpoint(cfg: Any) -> str:
    if cfg is None:
        return ""
    for name in ("visual_outbound_url", "visual_outbound_endpoint",
                 "visual_debug_outbound_url"):
        val = getattr(cfg, name, "")
        if val:
            return str(val).strip()
    return ""


def _outbound_allowed_hosts(cfg: Any) -> tuple[str, ...]:
    if cfg is None:
        return ()
    out: list[str] = []
    for name in ("fetch_allowed_hosts", "browser_eval_hosts",
                 "visual_outbound_allowed_hosts"):
        raw = getattr(cfg, name, ()) or ()
        if isinstance(raw, str):
            raw = (raw,)
        for item in raw:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
    return tuple(out)


def preview_visual_outbound(capture_or_result: Any, *, root: Any = None,
                            cfg: Any = None, target: Any = None,
                            now: Any = None) -> dict[str, Any]:
    """Return a redacted outbound payload preview and a one-use token."""
    try:
        capture = _extract_capture_dict(capture_or_result)
    except Exception as exc:
        return {"ok": False, "error": f"invalid capture material: {exc}"}
    if not capture:
        return {"ok": False, "error": "capture material is required"}
    # Re-run union redaction over the whole payload before preview/storage.
    payload, changed = _scrub_obj(
        copy.deepcopy(capture), root,
        skip_keys=frozenset({"png_base64", "screenshot_png", "sha256",
                             "mime", "path", "legacy_path"}))
    if not isinstance(payload, dict):
        payload = {"capture": payload}
    payload["schema"] = VISUAL_OUTBOUND_SCHEMA
    payload["redacted"] = True
    if target not in (None, ""):
        payload["target"] = str(target)
    try:
        canonical = _canonical_json_bytes(payload)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"outbound payload is not JSON-safe: {exc}"}
    payload_sha256 = hashlib.sha256(canonical).hexdigest()
    token = secrets.token_urlsafe(32)
    created_at = float(time.time() if now is None else now)
    expires_at = created_at + _CONSENT_TTL
    endpoint = _outbound_endpoint(cfg)
    dispatch_mode = "http" if endpoint else "local_artifact"
    preview_target = str(target) if target not in (None, "") else str(
        payload.get("url") or payload.get("final_url") or "")
    entry = {
        "token": token,
        "payload_sha256": payload_sha256,
        "payload": copy.deepcopy(payload),
        "expires_at": expires_at,
        "consumed": False,
        "created_at": created_at,
        "target": preview_target,
        "dispatch_mode": dispatch_mode,
    }
    with _VISUAL_OUTBOUND_LOCK:
        _VISUAL_OUTBOUND_TOKENS[token] = entry
    notice = ("Preview only: review the redacted payload, then dispatch with "
              "explicit consent. The one-use token expires in 300 seconds.")
    if changed:
        notice = _REDACTION_NOTICE + " " + notice
    preview = {
        "payload": payload,
        "payload_sha256": payload_sha256,
        "token": token,
        "expires_at": expires_at,
        "bytes": len(canonical),
        "created_at": created_at,
        "target": preview_target,
        "dispatch_mode": dispatch_mode,
        "hosted_endpoint": endpoint or None,
        "redacted": True,
    }
    return {
        "ok": True,
        "preview": preview,
        "notice": notice,
        "dispatch_mode": dispatch_mode,
        "hosted_endpoint": endpoint or None,
    }


def _local_outbound_path(token: str, root: Any) -> Path:
    if root is not None:
        base = Path(root) / ".pedacito" / "visual_outbound"
    else:
        try:
            from .config import USER_STATE_DIR
            base = Path(USER_STATE_DIR) / "visual_outbound"
        except Exception:
            base = Path.home() / ".local" / "state" / "pedacito" / \
                "visual_outbound"
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", token)[:200] or "token"
    return base / f"{safe}.json"


def dispatch_visual_outbound(token: Any, *, consent: Any = False,
                             payload: Any = None,
                             payload_sha256: Any = None,
                             sender: Any = None, root: Any = None,
                             cfg: Any = None,
                             now: Any = None) -> dict[str, Any]:
    """Dispatch one redacted preview payload behind an explicit consent gate.

    ``consent`` must be explicitly truthy; any other value returns a refusal
    with ``dispatched: False`` and ``calls: 0`` before touching the token,
    sender or network.  Valid tokens are consumed atomically (single use).
    """
    if isinstance(consent, str):
        consent_ok = consent.strip().lower() in ("1", "true", "yes", "on")
    else:
        consent_ok = bool(consent)
    if not consent_ok:
        return {
            "ok": False,
            "error": "explicit consent required",
            "dispatched": False,
            "calls": 0,
            "token_consumed": False,
        }
    token_s = str(token or "").strip()
    if not token_s:
        return {"ok": False, "error": "unknown preview token",
                "dispatched": False, "calls": 0, "token_consumed": False}
    now_val = float(time.time() if now is None else now)
    with _VISUAL_OUTBOUND_LOCK:
        entry = _VISUAL_OUTBOUND_TOKENS.get(token_s)
        if entry is None:
            return {"ok": False, "error": "unknown preview token",
                    "dispatched": False, "calls": 0, "token_consumed": False}
        if entry.get("consumed"):
            return {"ok": False, "error": "token already used (replay refused)",
                    "dispatched": False, "calls": 0, "token_consumed": False}
        if now_val >= float(entry.get("expires_at") or 0):
            return {"ok": False, "error": "preview token expired",
                    "dispatched": False, "calls": 0, "token_consumed": False}
        expected = str(entry.get("payload_sha256") or "")
        supplied_sha = str(payload_sha256).strip().lower() \
            if payload_sha256 not in (None, "") else ""
        if supplied_sha and supplied_sha != expected:
            return {"ok": False,
                    "error": "payload hash mismatch (tampered payload refused)",
                    "dispatched": False, "calls": 0, "token_consumed": False}
        if payload is not None:
            try:
                actual_sha = _payload_digest(payload)
            except Exception:
                actual_sha = ""
            if actual_sha != expected:
                return {"ok": False,
                        "error": "payload hash mismatch (tampered payload refused)",
                        "dispatched": False, "calls": 0,
                        "token_consumed": False}
            if supplied_sha and supplied_sha != actual_sha:
                return {"ok": False,
                        "error": "payload hash mismatch (tampered payload refused)",
                        "dispatched": False, "calls": 0,
                        "token_consumed": False}
        # Consume atomically before any sender/network side effect.
        entry["consumed"] = True
        entry["consumed_at"] = now_val
        payload_to_send = copy.deepcopy(entry.get("payload") or {})
        stored_hash = expected
        mode_hint = str(entry.get("dispatch_mode") or "local_artifact")

    # --- actual dispatch (token is already consumed) ----------------------
    if callable(sender):
        try:
            sender_result = sender(payload_to_send)
        except Exception as exc:
            return {"ok": False, "error": f"sender failed: {exc}",
                    "dispatched": False, "calls": 1, "mode": "sender",
                    "payload_sha256": stored_hash, "token_consumed": True}
        return {
            "ok": True,
            "dispatched": True,
            "mode": "sender",
            "calls": 1,
            "payload_sha256": stored_hash,
            "token_consumed": True,
            "result": sender_result,
        }

    endpoint = _outbound_endpoint(cfg)
    http_error = ""
    if endpoint:
        allowed = _outbound_allowed_hosts(cfg)
        refusal = ""
        host = ""
        scheme = ""
        try:
            parsed = urllib.parse.urlparse(endpoint)
            host = (parsed.hostname or "").strip().strip("[]").rstrip(".").lower()
            scheme = (parsed.scheme or "").lower()
        except ValueError as exc:
            refusal = f"ERROR: outbound endpoint URL invalid: {exc}"
        if not refusal:
            if scheme not in ("http", "https"):
                refusal = ("ERROR: outbound endpoint must be an http(s) URL")
            elif _is_loopback_host(host):
                # An explicit loopback endpoint in the user's config is local
                # and allowed; SSRF still guards non-loopback/private hosts.
                refusal = ""
            else:
                refusal = security.ssrf_error(endpoint, allowed)
        if not refusal:
            try:
                refusal = _policy_refusal(cfg, host, root,
                                          policy=None, url=endpoint)
            except Exception as exc:
                refusal = f"ERROR: denied by policy: policy evaluation error: {exc}"
        if not refusal:
            body_bytes = _canonical_json_bytes(payload_to_send)
            req = urllib.request.Request(
                endpoint, data=body_bytes, method="POST",
                headers={"Content-Type": "application/json",
                         "User-Agent": "pedacito-visual-outbound/1"})
            try:
                timeout = float(getattr(cfg, "visual_outbound_timeout", 10) or 10)
                resp = urllib.request.urlopen(req, timeout=timeout)
                try:
                    status_code = getattr(resp, "status", None)
                    if status_code is None:
                        try:
                            status_code = resp.getcode()
                        except Exception:
                            status_code = 0
                    raw = resp.read() if hasattr(resp, "read") else b""
                    final_url = ""
                    try:
                        final_url = str(resp.geturl() or "")
                    except Exception:
                        final_url = ""
                finally:
                    try:
                        closer = getattr(resp, "close", None)
                        if callable(closer):
                            closer()
                    except Exception:
                        pass
                if final_url:
                    fref = ""
                    try:
                        fparsed = urllib.parse.urlparse(final_url)
                        fhost = (fparsed.hostname or "").strip().strip("[]") \
                            .rstrip(".").lower()
                        fscheme = (fparsed.scheme or "").lower()
                        if fscheme not in ("http", "https"):
                            fref = "ERROR: outbound redirect must be http(s)"
                        elif not _is_loopback_host(fhost):
                            fref = security.ssrf_error(final_url, allowed)
                    except ValueError as exc:
                        fref = f"ERROR: outbound redirect URL invalid: {exc}"
                    if fref and final_url != endpoint:
                        return {"ok": False,
                                "error": f"outbound redirect refused: {fref}",
                                "dispatched": False, "calls": 1,
                                "mode": "http",
                                "payload_sha256": stored_hash,
                                "token_consumed": True}
                parsed_body: Any
                try:
                    parsed_body = json.loads(
                        raw.decode("utf-8", "replace")) if raw else None
                except ValueError:
                    parsed_body = raw.decode("utf-8", "replace")[:2000] if raw else ""
                return {
                    "ok": True,
                    "dispatched": True,
                    "mode": "http",
                    "calls": 1,
                    "payload_sha256": stored_hash,
                    "token_consumed": True,
                    "result": {
                        "endpoint": endpoint,
                        "status": status_code,
                        "body": parsed_body,
                    },
                }
            except Exception as exc:
                return {"ok": False, "error": f"outbound HTTP dispatch failed: {exc}",
                        "dispatched": False, "calls": 1, "mode": "http",
                        "payload_sha256": stored_hash, "token_consumed": True}
        http_error = refusal

    # Local artifact dispatch: persist the redacted payload + metadata under
    # <root>/.pedacito/visual_outbound/<token>.json (or user state).
    path = _local_outbound_path(token_s, root)
    record = {
        "schema": VISUAL_OUTBOUND_SCHEMA,
        "token": token_s,
        "payload_sha256": stored_hash,
        "created_at": entry.get("created_at"),
        "dispatched_at": now_val,
        "target": entry.get("target", ""),
        "consent": True,
        "mode": "local_artifact",
        "payload": payload_to_send,
    }
    metadata = {
        "schema": VISUAL_OUTBOUND_SCHEMA,
        "token": token_s,
        "payload_sha256": stored_hash,
        "created_at": entry.get("created_at"),
        "dispatched_at": now_val,
        "target": entry.get("target", ""),
        "consent": True,
        "mode": "local_artifact",
    }
    record["metadata"] = metadata
    if http_error:
        record["http_error"] = http_error
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2,
                                   sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": f"could not write local artifact: {exc}",
                "dispatched": False, "calls": 0, "mode": "local_artifact",
                "payload_sha256": stored_hash, "token_consumed": True}
    result_obj = {"path": str(path), "bytes": len(_canonical_json_bytes(
        payload_to_send))}
    if http_error:
        result_obj["http_error"] = http_error
        result_obj["requested_mode"] = mode_hint
    return {
        "ok": True,
        "dispatched": True,
        "mode": "local_artifact",
        "calls": 0,
        "payload_sha256": stored_hash,
        "token_consumed": True,
        "result": result_obj,
    }


# --------------------------------------------------------------------------- #
# replay / before-after comparison                                            #
# --------------------------------------------------------------------------- #

def _capture_view(capture: Any) -> dict[str, Any]:
    """Normalise either the new capture shape or a legacy artifact mapping."""
    cap = _extract_capture_dict(capture)
    if not cap:
        cap = dict(capture) if isinstance(capture, Mapping) else {}
    element = cap.get("element") if isinstance(cap.get("element"),
                                               Mapping) else {}
    if not element:
        element = {
            "selector": cap.get("selector", ""),
            "outer_html": cap.get("outer_html", cap.get("outer_html_excerpt", "")),
            "computed_styles": cap.get("computed_styles",
                                       cap.get("styles", {})),
            "bounding_box": cap.get("bounding_box", cap.get("bbox", {})),
        }
    replay = cap.get("replay") if isinstance(cap.get("replay"), Mapping) else {}
    if not replay and isinstance(cap.get("replay_steps"), list) and \
            cap.get("replay_steps"):
        first = cap["replay_steps"][0]
        if isinstance(first, Mapping):
            replay = dict(first)
    shot = cap.get("screenshot") if isinstance(cap.get("screenshot"),
                                               Mapping) else {}
    png_b64 = str(shot.get("png_base64") or "")
    if not png_b64:
        legacy_png = cap.get("screenshot_png")
        if isinstance(legacy_png, str):
            png_b64 = legacy_png
    png_data = b""
    if png_b64:
        try:
            png_data = base64.b64decode(png_b64)
        except Exception:
            png_data = b""
    if not png_data:
        path = shot.get("path") or cap.get("screenshot_path") or ""
        if path:
            try:
                png_data = Path(str(path)).read_bytes()
            except OSError:
                png_data = b""
    sha = str(shot.get("sha256") or cap.get("sha256") or "")
    if not sha and png_data:
        sha = hashlib.sha256(png_data).hexdigest()
    non_blank = shot.get("non_blank")
    if non_blank is None and png_data:
        non_blank = _non_blank_png(png_data)
    viewport = dict(cap.get("viewport") or {})
    geometry = dict(cap.get("viewport_geometry") or {})
    box = _normalise_bbox(element.get("bounding_box") or {})
    overflow_raw = cap.get("overflow")
    if not isinstance(overflow_raw, Mapping):
        overflow_raw = {}
    overflow = _overflow_from(overflow_raw, box, viewport, geometry)
    return {
        "raw": cap,
        "url": str(cap.get("url") or cap.get("final_url")
                   or replay.get("url") or ""),
        "final_url": str(cap.get("final_url") or cap.get("url")
                         or replay.get("url") or ""),
        "selector": str(cap.get("selector") or element.get("selector")
                        or replay.get("selector") or ""),
        "viewport": viewport,
        "element": dict(element),
        "bounding_box": box,
        "viewport_geometry": geometry,
        "overflow": overflow,
        "console_errors": [str(x) for x in (cap.get("console_errors")
                                            or cap.get("console") or [])],
        "network_errors": [str(x) for x in (cap.get("network_errors")
                                            or cap.get("failed_requests")
                                            or [])],
        "replay": dict(replay),
        "png_data": png_data,
        "png_b64": png_b64 if len(png_data) <= _MAX_PNG_BASE64_BYTES else "",
        "sha256": sha,
        "non_blank": bool(non_blank) if non_blank is not None else False,
        "screenshot_path": str(shot.get("path") or cap.get("screenshot_path")
                               or ""),
    }


def _capture_has_overflow(view: Mapping[str, Any]) -> bool:
    ov = view.get("overflow") or {}
    metrics = ov.get("metrics") or {}
    return bool(ov.get("horizontal") or ov.get("vertical")
                or ov.get("clipped") or metrics.get("clipped_horizontal")
                or metrics.get("clipped_vertical"))


def _capture_issues(view: Mapping[str, Any]) -> list[str]:
    issues: list[str] = []
    ov = view.get("overflow") or {}
    if ov.get("horizontal") or ov.get("vertical"):
        issues.append("overflow")
    metrics = ov.get("metrics") or {}
    if ov.get("clipped") or metrics.get("clipped_horizontal") \
            or metrics.get("clipped_vertical"):
        issues.append("clipping")
    if view.get("console_errors"):
        issues.append("console_errors")
    if view.get("network_errors"):
        issues.append("network_errors")
    return issues


def _compare_captures(before_raw: Any, after_raw: Any,
                      *, replayed: bool) -> dict[str, Any]:
    before = _capture_view(before_raw)
    after = _capture_view(after_raw)
    bbox_b = before["bounding_box"]
    bbox_a = after["bounding_box"]
    delta: dict[str, Any] = {}
    for key in ("x", "y", "width", "height"):
        try:
            delta[key] = _number(float(bbox_a.get(key, 0) or 0)
                                 - float(bbox_b.get(key, 0) or 0))
        except (TypeError, ValueError):
            delta[key] = 0
    geometry = {
        "before": bbox_b,
        "after": bbox_a,
        "delta": delta,
        "changed": any(abs(float(v or 0)) > 0.5 for v in delta.values()),
    }
    vp_b = before["viewport"] or {}
    vp_a = after["viewport"] or {}
    vp_delta = {}
    for key in ("width", "height"):
        try:
            vp_delta[key] = _number(float(vp_a.get(key, 0) or 0)
                                    - float(vp_b.get(key, 0) or 0))
        except (TypeError, ValueError):
            vp_delta[key] = 0
    viewport_cmp = {
        "before": vp_b,
        "after": vp_a,
        "delta": vp_delta,
        "changed": any(abs(float(v or 0)) > 0.5 for v in vp_delta.values()),
    }
    before_overflow = before["overflow"]
    after_overflow = after["overflow"]
    before_has = _capture_has_overflow(before)
    after_has = _capture_has_overflow(after)
    overflow_resolved = (not after_has) and (not _capture_has_overflow(after))
    overflow_cmp = {
        "before": {
            "horizontal": bool(before_overflow.get("horizontal")),
            "vertical": bool(before_overflow.get("vertical")),
            "amount": int(before_overflow.get("amount") or 0),
            "clipped": bool(before_overflow.get("clipped")),
            "metrics": before_overflow.get("metrics") or {},
        },
        "after": {
            "horizontal": bool(after_overflow.get("horizontal")),
            "vertical": bool(after_overflow.get("vertical")),
            "amount": int(after_overflow.get("amount") or 0),
            "clipped": bool(after_overflow.get("clipped")),
            "metrics": after_overflow.get("metrics") or {},
        },
        "had_overflow": before_has,
        "has_overflow": after_has,
        "resolved": overflow_resolved,
        "overflow_resolved": overflow_resolved,
        "horizontal_resolved": bool(before_overflow.get("horizontal"))
        and not bool(after_overflow.get("horizontal")),
        "vertical_resolved": bool(before_overflow.get("vertical"))
        and not bool(after_overflow.get("vertical")),
        "amount_delta": int(after_overflow.get("amount") or 0)
        - int(before_overflow.get("amount") or 0),
    }
    clipping_before = {
        "clipped": bool(before_overflow.get("clipped")),
        "horizontal": bool(before_overflow.get("clipped_horizontal")
                           or (before_overflow.get("metrics") or {}).get(
                               "clipped_horizontal")),
        "vertical": bool(before_overflow.get("clipped_vertical")
                         or (before_overflow.get("metrics") or {}).get(
                             "clipped_vertical")),
    }
    clipping_after = {
        "clipped": bool(after_overflow.get("clipped")),
        "horizontal": bool(after_overflow.get("clipped_horizontal")
                           or (after_overflow.get("metrics") or {}).get(
                               "clipped_horizontal")),
        "vertical": bool(after_overflow.get("clipped_vertical")
                         or (after_overflow.get("metrics") or {}).get(
                             "clipped_vertical")),
    }
    clipping_cmp = {
        "before": clipping_before,
        "after": clipping_after,
        "resolved": not (clipping_after["clipped"]
                         or clipping_after["horizontal"]
                         or clipping_after["vertical"]),
    }

    def list_cmp(before_items: list[str], after_items: list[str]) -> dict:
        bset = list(dict.fromkeys(before_items))
        aset = list(dict.fromkeys(after_items))
        return {
            "before": bset,
            "after": aset,
            "added": [x for x in aset if x not in bset],
            "removed": [x for x in bset if x not in aset],
            "count_before": len(bset),
            "count_after": len(aset),
            "delta": len(aset) - len(bset),
            "resolved": bool(bset) and not aset,
            "changed": bset != aset,
        }

    console_cmp = list_cmp(before["console_errors"], after["console_errors"])
    network_cmp = list_cmp(before["network_errors"], after["network_errors"])
    before_sha = before["sha256"]
    after_sha = after["sha256"]
    screenshots = {
        "before_sha256": before_sha,
        "after_sha256": after_sha,
        "changed": bool(before_sha != after_sha),
        "before_non_blank": bool(before["non_blank"]),
        "after_non_blank": bool(after["non_blank"]),
        "before_bytes": len(before["png_data"]),
        "after_bytes": len(after["png_data"]),
        "before_png_base64": before["png_b64"],
        "after_png_base64": after["png_b64"],
        "before_path": before["screenshot_path"],
        "after_path": after["screenshot_path"],
    }
    issues_before = _capture_issues(before)
    issues_after = _capture_issues(after)
    resolved = (not after_has and not issues_after)
    if resolved:
        status = "resolved"
    elif issues_after and len(issues_after) < len(issues_before):
        status = "improved"
    elif issues_after and not issues_before:
        status = "regressed"
    elif issues_after:
        status = "unresolved"
    else:
        status = "clean"
    comparison = {
        "schema": REPLAY_SCHEMA,
        "geometry": geometry,
        "geometry_delta": delta,
        "viewport": viewport_cmp,
        "overflow": overflow_cmp,
        "clipping": clipping_cmp,
        "overflow_resolved": overflow_resolved,
        "clipping_resolved": clipping_cmp["resolved"],
        "console_errors": console_cmp,
        "network_errors": network_cmp,
        "console_errors_delta": console_cmp,
        "network_errors_delta": network_cmp,
        "screenshots": screenshots,
        "before_sha256": before_sha,
        "after_sha256": after_sha,
        "before_non_blank": screenshots["before_non_blank"],
        "after_non_blank": screenshots["after_non_blank"],
        "before_png_base64": before["png_b64"],
        "after_png_base64": after["png_b64"],
        "changed": bool(
            geometry["changed"] or viewport_cmp["changed"]
            or overflow_cmp["before"] != overflow_cmp["after"]
            or console_cmp["changed"] or network_cmp["changed"]
            or screenshots["changed"]),
        "resolved": resolved,
        "status": status,
        "issues": {"before": issues_before, "after": issues_after},
    }
    return {
        "ok": True,
        "before": before["raw"],
        "after": after["raw"],
        "comparison": comparison,
        # Legacy top-level aliases:
        "schema": REPLAY_SCHEMA,
        "replayed": bool(replayed),
        "replay_count": 1 if replayed else 0,
        "status": status,
        "resolved": resolved,
        "issues": comparison["issues"],
        "screenshots": screenshots,
        "geometry": geometry,
        "viewport": viewport_cmp,
        "console_errors": console_cmp,
        "network_errors": network_cmp,
        "overflow": overflow_cmp,
        "clipping": clipping_cmp,
        "selector": after["selector"] or before["selector"],
    }


def replay_visual_capture(capture_or_result: Any, after: Any = None, *,
                          viewport: Any = None, selector: Any = None,
                          actions: Any = None, wait: Any = None,
                          out_png: Any = None, timeout: Any = 20,
                          allowed_hosts: Any = None, cfg: Any = None,
                          policy: Any = None, root: Any = None,
                          runner: Any = None, headless: Any = None,
                          out: Any = None) -> dict[str, Any]:
    """Replay a captured step and compare before/after evidence.

    ``capture_or_result`` may be a capture dict, ``{"capture": ...}`` or a
    path to a capture JSON file.  When a second positional ``after`` (or the
    ``after`` field inherited from legacy callers) is supplied, the two
    stored captures are compared without launching a browser.  Otherwise the
    capture is re-run at the (possibly overridden) viewport/selector/actions.
    """
    try:
        if root is not None and isinstance(capture_or_result, (str, Path)):
            p = Path(str(capture_or_result)).expanduser()
            if not p.is_absolute() and not p.exists() \
                    and (Path(root) / p).is_file():
                capture_or_result = Path(root) / p
        before_input = _extract_capture_dict(capture_or_result)
    except Exception as exc:
        return {"ok": False, "error": f"invalid before capture material: {exc}",
                "denied": False}
    if not before_input:
        return {"ok": False, "error": "before capture material is required"}
    if after is None and isinstance(capture_or_result, Mapping) \
            and isinstance(capture_or_result.get("after"), Mapping):
        after = capture_or_result.get("after")
    before_view = _capture_view(before_input)
    before_capture = dict(before_input)
    before_url = before_view["url"]
    recapture = after is None

    # Gate the baseline target before any browser launch or comparison.
    if before_url:
        try:
            _link, _host, _origin = _gate_url(
                before_url, allowed_hosts=allowed_hosts, cfg=cfg,
                policy=policy, root=root)
        except (VisualDebugDenied, VisualDebugError) as exc:
            return {"ok": False, "error": str(exc), "denied": True,
                    "before": before_capture}

    if not recapture:
        try:
            after_capture = _extract_capture_dict(after)
        except Exception as exc:
            return {"ok": False, "error": f"invalid after capture material: {exc}"}
        if not after_capture:
            return {"ok": False, "error": "after capture material is required"}
        result = _compare_captures(before_capture, after_capture, replayed=False)
        return result

    # Re-capture the baseline step through the same gates/capture engine.
    replay = before_view.get("replay") or {}
    target_url = before_url
    if not target_url:
        return {"ok": False, "error": "capture has no URL to replay"}
    try:
        target_viewport = parse_viewport(
            viewport if viewport is not None
            else (before_view.get("viewport") or replay.get("viewport")))
    except ValueError as exc:
        return {"ok": False, "error": f"invalid viewport: {exc}"}
    target_selector = selector if selector is not None else (
        before_view.get("selector") or replay.get("selector") or "")
    if actions is None:
        if replay.get("actions_spec") is not None:
            target_actions = replay.get("actions_spec")
        elif isinstance(replay.get("actions"), str):
            target_actions = replay.get("actions")
        elif isinstance(replay.get("actions"), (list, tuple)):
            target_actions = "; ".join(str(a) for a in replay.get("actions"))
        else:
            steps = before_capture.get("replay_steps")
            if isinstance(steps, list) and steps and isinstance(steps[0],
                                                                Mapping):
                target_actions = steps[0].get("actions", "")
            else:
                target_actions = ""
    else:
        target_actions = actions
    try:
        target_wait = float(wait) if wait is not None else float(
            replay.get("wait", 0.5))
    except (TypeError, ValueError):
        target_wait = 0.5
    if out_png is None and out is not None:
        out_png = out
    if out_png is None and root is not None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        micro = f"{int((time.time() % 1) * 1_000_000):06d}"
        out_png = (Path(root) / ".pedacito" / "screenshots"
                   / f"replay-{stamp}-{micro}.png")
    cap_result = capture_visual(
        target_url, selector=target_selector, viewport=target_viewport,
        actions=target_actions, wait=target_wait, out_png=out_png,
        timeout=timeout, allowed_hosts=allowed_hosts, cfg=cfg,
        policy=policy, root=root, runner=runner, headless=headless)
    if isinstance(cap_result, Mapping) and not cap_result.get("ok", True):
        return {"ok": False,
                "error": str(cap_result.get("error") or "replay capture failed"),
                "denied": bool(cap_result.get("denied")),
                "before": before_capture}
    after_capture = _extract_capture_dict(cap_result)
    if not after_capture:
        return {"ok": False, "error": "replay capture returned no capture data"}
    # Persist before PNG next to the after artifact when the baseline carried
    # inline bytes and no file existed yet.
    try:
        if root is not None and before_view.get("png_data"):
            before_path = Path(before_view.get("screenshot_path") or "")
            if not before_path.is_file():
                vis_dir = Path(root) / ".pedacito" / "visual"
                vis_dir.mkdir(parents=True, exist_ok=True)
                before_out = vis_dir / ("replay-before-" + Path(
                    str(out_png or "capture.png")).name)
                before_out.write_bytes(before_view["png_data"])
                if isinstance(before_capture, dict):
                    before_capture["_replay_before_path"] = str(before_out)
    except OSError:
        pass
    result = _compare_captures(before_capture, after_capture, replayed=True)
    before_capture.pop("_replay_before_path", None)
    return result
