"""Notifications: a run finished, failed, needs permission, or hit a budget.

    dispatch(cfg, note, gui_sink=...)        -> {channel: "sent"|"skipped"|"error"}
    dispatch_async(cfg, note, gui_sink=...)  -> the same, on a daemon thread

Four channels, each opt-in through `Config`:

* desktop  -- notify-send (Linux), osascript (macOS), PowerShell (Windows);
              silently "skipped" on a headless machine or when the tool is absent.
* bell     -- a BEL character, only when the terminal is a TTY.
* gui      -- `gui_sink(payload)`, the browser GUI's toast.
* webhook  -- a JSON POST to `notify_webhook_url`, judged by the SSRF guard
              (private hosts need `fetch_allowed_hosts`), pinned to the checked
              IP, bounded by a 5 s timeout and limited to `notify_webhook_events`.

Every channel sees the same redacted payload: `safety.redact` and
`security.redact_secrets_in_text` run before any text leaves this module, and
a webhook body is re-scanned before it is sent. By default (W020) the payload
is privacy-safe: private filesystem paths, project names, session IDs, raw
error/detail text and secrets never leave the process; only generic status
text is sent. Set `notify_detailed = true` (or `PEDACITO_NOTIFY_DETAILED=1`)
to opt in to redacted detail text. `dispatch` never raises.
Argv only: no shell, and no untrusted text is interpolated into a command line.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

from . import i18n, safety, security
from .config import NOTIFY_EVENTS

__all__ = [
    "CHANNELS", "NOTIFY_EVENTS", "Notification", "dispatch", "dispatch_async",
    "make_notification", "notification_category", "classify_notification",
    "should_notify",
]

CHANNELS = ("desktop", "bell", "gui", "webhook")
WEBHOOK_TIMEOUT_S = 5.0
_SUBPROCESS_TIMEOUT_S = 5.0
_MAX_TITLE = 120
_MAX_BODY = 400
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_PRIVATE_PATH_RE = re.compile(
    r"(?<![\w:/])/(?:[A-Za-z0-9._-]+/)+[^\s\"'<>]*"
    r"|\b[A-Za-z]:\\(?:[^\\\s\"'<>]+\\)+[^\s\"'<>]*"
    r"|\\\\[A-Za-z0-9._$-]+\\")
_SECRETISH_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|or-v1-|svcacct-)?[A-Za-z0-9_-]{6,}"
    r"|gh[pousr]_[A-Za-z0-9_]{6,}|github_pat_[A-Za-z0-9_]{6,}"
    r"|AIza[0-9A-Za-z_-]{6,}|xox[baprs]-[A-Za-z0-9-]{6,}"
    r"|AKIA[0-9A-Z]{8,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
    r"|-----BEGIN[^-]*PRIVATE KEY-----"
    r"|\b[A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL)"
    r"[A-Z0-9_]*\s*[:=]\s*\S+"
    r"|\b(?:token|secret|password|passwd|api[_-]?key|credential)"
    r"\s*[:=]\s*\S+", re.IGNORECASE)
_ERRORISH_RE = re.compile(
    r"\b(?:error|errors|failed|failure|exception|traceback|stack\s+trace"
    r"|denied|unauthorized|forbidden|refused|timed?\s*out|timeout|fatal"
    r"|panic|cannot|could\s+not|couldn't|token|secret|password|passwd"
    r"|api[_ -]?key|credential|authentication|authorization|auth)\b",
    re.IGNORECASE)

# Windows: the balloon text travels in environment variables, never in the
# command line, so no notification text is ever parsed as PowerShell code.
_PS_SCRIPT = (
    "Add-Type -AssemblyName System.Windows.Forms; "
    "Add-Type -AssemblyName System.Drawing; "
    "$n = New-Object System.Windows.Forms.NotifyIcon; "
    "$n.Icon = [System.Drawing.SystemIcons]::Information; "
    "$n.Visible = $true; "
    "$n.ShowBalloonTip(5000, $env:PEDACITO_NOTIFY_TITLE, "
    "$env:PEDACITO_NOTIFY_BODY, [System.Windows.Forms.ToolTipIcon]::Info); "
    "Start-Sleep -Seconds 6; $n.Dispose()"
)


# WP-9902 Part B: Silence by default.  A notification is emitted only for an
# actionable result, a blocking judgment call or a hard stop; routine progress
# pings are classified as suppressed.  The classification lives in supervision
# so scheduler/watcher/GUI callers share the same policy.
from . import supervision as _supervision


def notification_category(event, payload=None) -> str:
    return _supervision.notification_category(event, payload)


def classify_notification(event, payload=None) -> dict:
    return _supervision.classify_notification(event, payload)


def should_notify(event, payload=None) -> bool:
    return _supervision.should_notify(event, payload)


@dataclass(frozen=True)
class Notification:
    event: str
    title: str
    body: str
    session_id: str = ""
    project: str = ""
    cost_usd: float = 0.0
    timestamp: float = 0.0


def make_notification(event: str, detail: str = "", *, session_id: str = "",
                      project: str = "", cost_usd: float = 0.0) -> Notification:
    """A `Notification` whose title is the localized heading for `event`."""
    key = f"notify.{event}"
    return Notification(event=str(event), title=i18n.t(key), body=str(detail or ""),
                        session_id=str(session_id or ""),
                        project=str(project or ""),
                        cost_usd=float(cost_usd or 0.0))


def _clean(text: Any, limit: int) -> str:
    """Redact, then flatten and bound. Redaction runs first so a cut or a
    collapsed line never splits a secret into something unrecognisable."""
    out = _CONTROL.sub(" ", str(text or ""))
    out = safety.redact(out)
    out = security.redact_secrets_in_text(out)
    # Safety net for short canary-shaped tokens and private filesystem paths
    # that the general secret scrubbers intentionally do not match.
    out = _SECRETISH_RE.sub("[REDACTED]", out)
    out = safety.redact_private_paths(out)
    return " ".join(out.split())[:limit]


def _strip_project(text: str, project: str) -> str:
    """Remove the private project name from notification text."""
    name = str(project or "").strip()
    if not name:
        return text
    return re.sub(re.escape(name), "[project]", text, flags=re.IGNORECASE)


def notifications_detailed(cfg: Any) -> bool:
    """True only when the user explicitly opted in to detailed notifications."""
    if cfg is not None:
        for name in ("notify_detailed", "notify_include_details",
                     "notify_show_details", "notify_private_details",
                     "notify_include_private", "notify_desktop_detailed"):
            try:
                if bool(getattr(cfg, name, False)):
                    return True
            except Exception:
                continue
    env = str(os.environ.get("PEDACITO_NOTIFY_DETAILED", "") or "").strip().lower()
    return env in ("1", "true", "yes", "on")


def _generic_title(event: str) -> str:
    key = f"notify.{event}"
    text = i18n.t(key) if str(event) in NOTIFY_EVENTS else "Pedacito"
    return _clean(text or "Pedacito", _MAX_TITLE)


def _generic_body() -> str:
    lang = i18n.get_current_lang()
    if lang == "es":
        return "Abre Pedacito para ver los detalles."
    return "Open Pedacito for details."


def _looks_private(raw: str, cleaned: str, project: str = "") -> bool:
    combined = f"{raw}\n{cleaned}"
    if _PRIVATE_PATH_RE.search(combined):
        return True
    if _SECRETISH_RE.search(raw) or "[REDACTED]" in cleaned:
        return True
    if _ERRORISH_RE.search(cleaned):
        return True
    name = str(project or "").strip()
    if len(name) >= 2 and name.lower() in combined.lower():
        return True
    return False


def _safe_title(note: Notification, detailed: bool) -> str:
    cleaned = _strip_project(_clean(note.title, _MAX_TITLE), note.project)
    if detailed:
        return cleaned
    fallback = _generic_title(note.event)
    if not cleaned:
        return fallback
    if _looks_private(str(note.title or ""), cleaned, note.project):
        return fallback
    return cleaned


def _safe_body(note: Notification, detailed: bool) -> str:
    cleaned = _strip_project(_clean(note.body, _MAX_BODY), note.project)
    if detailed:
        return cleaned
    if not cleaned:
        return _generic_body()
    if _looks_private(str(note.body or ""), cleaned, note.project):
        return _generic_body()
    return cleaned


def _payload(note: Notification, *, detailed: bool = False) -> dict[str, Any]:
    return {
        "event": str(note.event),
        "title": _safe_title(note, detailed),
        "body": _safe_body(note, detailed),
        "session_id": _clean(note.session_id, 80) if detailed else "",
        # The project name is private even in detailed mode.
        "project": "",
        "cost_usd": round(float(note.cost_usd or 0.0), 6),
        "timestamp": float(note.timestamp or 0.0),
    }


def _headless() -> bool:
    if sys.platform.startswith("linux"):
        return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return False


def _run_argv(argv: list[str], env: dict[str, str] | None = None) -> bool:
    try:
        res = subprocess.run(
            argv, shell=False, check=False, capture_output=True,
            stdin=subprocess.DEVNULL, timeout=_SUBPROCESS_TIMEOUT_S, env=env)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return res.returncode == 0


def _desktop(payload: dict[str, Any]) -> str:
    if _headless():
        return "skipped"
    title, body = payload["title"], payload["body"]
    env = None
    if sys.platform.startswith("linux"):
        exe = shutil.which("notify-send")
        if not exe:
            return "skipped"
        argv = [exe, "--app-name=pedacito", "--", title, body]
    elif sys.platform == "darwin":
        exe = shutil.which("osascript")
        if not exe:
            return "skipped"
        argv = [exe, "-e", "on run argv",
                "-e", "display notification (item 2 of argv) "
                      "with title (item 1 of argv)",
                "-e", "end run", title, body]
    elif sys.platform == "win32":
        exe = shutil.which("powershell") or shutil.which("pwsh")
        if not exe:
            return "skipped"
        env = {**os.environ, "PEDACITO_NOTIFY_TITLE": title,
               "PEDACITO_NOTIFY_BODY": body}
        argv = [exe, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                "-Command", _PS_SCRIPT]
        try:                                   # the balloon outlives the call
            subprocess.Popen(argv, shell=False, env=env,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except (OSError, ValueError):
            return "error"
        return "sent"
    else:
        return "skipped"
    return "sent" if _run_argv(argv, env) else "error"


def _bell() -> str:
    for stream in (sys.stderr, sys.stdout):
        try:
            if stream is not None and stream.isatty():
                stream.write("\a")
                stream.flush()
                return "sent"
        except (OSError, ValueError, AttributeError):
            continue
    return "skipped"


def _gui(payload: dict[str, Any], sink: Callable[[dict], Any] | None) -> str:
    if sink is None:
        return "skipped"
    try:
        sink(dict(payload))
    except Exception:
        return "error"
    return "sent"


def _webhook(cfg: Any, payload: dict[str, Any]) -> str:
    url = str(getattr(cfg, "notify_webhook_url", "") or "").strip()
    if not url:
        return "skipped"
    events = tuple(getattr(cfg, "notify_webhook_events", ()) or ())
    if payload["event"] not in events:
        return "skipped"
    allowed = tuple(getattr(cfg, "fetch_allowed_hosts", ()) or ())
    if security.ssrf_error(url, allowed):
        return "error"
    host = (urlparse(url).hostname or "").lower()
    named = tuple(a for a in allowed if str(a).strip() != "*")
    err, ips = security.resolve_checked(host, named)
    if err or not ips:
        return "error"
    body = json.dumps({"source": "pedacito", **payload}, ensure_ascii=False)
    if security.scan_text_for_secrets(body, "<webhook>"):
        body = json.dumps({"source": "pedacito", **payload, "body": ""},
                          ensure_ascii=False)
        if security.scan_text_for_secrets(body, "<webhook>"):
            return "error"
    try:
        import requests

        from . import webfetch
        session = requests.Session()
        session.trust_env = False
        adapter = webfetch._PinnedAdapter(host, ips[0])
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        try:
            resp = session.post(
                url, data=body.encode("utf-8"), allow_redirects=False,
                timeout=WEBHOOK_TIMEOUT_S,
                headers={"Content-Type": "application/json",
                         "User-Agent": "pedacito-notify/1.0"})
            ok = 200 <= resp.status_code < 300
            resp.close()
        finally:
            session.close()
    except Exception:
        return "error"
    return "sent" if ok else "error"


def _guard(fn: Callable[..., str], *args: Any) -> str:
    try:
        return fn(*args)
    except Exception:
        return "error"


def dispatch(cfg: Any, note: Notification, *, gui_sink: Callable[[dict], Any] | None = None) -> dict[str, str]:
    """Send `note` on every enabled channel; returns channel -> outcome."""
    result = {channel: "skipped" for channel in CHANNELS}
    try:
        if note.event not in NOTIFY_EVENTS:
            return result
        # Silence by default: routine progress is suppressed; only actionable
        # results, blocking judgment calls and hard stops reach a channel.
        if not should_notify(note.event):
            return result
        if not note.timestamp:
            note = dataclasses.replace(note, timestamp=time.time())
        payload = _payload(note, detailed=notifications_detailed(cfg))
        if getattr(cfg, "notify_desktop", False):
            result["desktop"] = _guard(_desktop, payload)
        if getattr(cfg, "notify_bell", False):
            result["bell"] = _guard(_bell)
        if getattr(cfg, "notify_gui", True):
            result["gui"] = _guard(_gui, payload, gui_sink)
        result["webhook"] = _guard(_webhook, cfg, payload)
    except Exception:
        pass
    return result


def dispatch_async(cfg: Any, note: Notification, *, gui_sink: Callable[[dict], Any] | None = None) -> threading.Thread:
    """`dispatch` on a daemon thread, so a slow webhook never holds up a run."""
    thread = threading.Thread(
        target=dispatch, args=(cfg, note), kwargs={"gui_sink": gui_sink},
        name="pedacito-notify", daemon=True)
    thread.start()
    return thread
