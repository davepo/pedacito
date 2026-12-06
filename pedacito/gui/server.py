"""HTTP routes for the GUI: static files, JSON endpoints, and the SSE stream.

The server binds to 127.0.0.1 only and refuses foreign Host/Origin headers
(`review.request_allowed`), since it can write files. POSTs must be JSON, which
a cross-site page cannot send without a CORS preflight that this server never
grants. State-mutating POSTs additionally pass `security.post_origin_allowed`:
when a request carries an `Origin` or `Referer`, its hostname must be loopback
(or the bound host), so a website open in the same browser cannot drive this
server (CSRF).
"""

from __future__ import annotations

import contextlib
import base64
import dataclasses
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import wave
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlparse

from .. import __version__ as PED_VERSION
from .. import checkpoints as checkpoints_mod
from .. import gitops
from .. import i18n
from .. import prompt_inspect as prompt_inspect_mod
from .. import artifacts as artifacts_mod
from .. import review as review_mod
from .. import prompts as prompts_mod
from .. import runner as runner_mod
from .. import safety, security, session_ctx, themes as themes_mod, workspace
from .. import update as update_mod
from .. import config as config_mod
from ..config import ConfigError
from ..local_server import LocalHTTPServer
from ..select import Matcher, is_venv_dir, suggest_context
from . import jobs, settings_api
from . import core as gui_core
from .core import (REGISTRY, STATE, QueueFullError,
                   install_permission_broker, install_runner,
                   install_tee, uninstall_permission_broker,
                   uninstall_runner, uninstall_tee)

STATIC = Path(__file__).parent / "static"
MAX_BODY = 60 * 1024 * 1024
MAX_VIEW_BYTES = 600_000
MAX_PREVIEW_ASSET_BYTES = 25 * 1024 * 1024
MAX_SCAN_FILES = 4000          # workspace scan cap for the Files tab
MAX_BACKUPS = 20

# Explicit allowlist of served types (everything under STATIC/ is still
# directory-contained below). vendor.js is the vendored preact+htm bundle and
# must arrive as a JS MIME for `import` to accept it.
STATIC_TYPES = {".html": "text/html", ".css": "text/css",
                ".js": "application/javascript", ".mjs": "application/javascript",
                ".json": "application/json", ".svg": "image/svg+xml",
                ".woff2": "font/woff2", ".png": "image/png",
                ".ico": "image/x-icon",
                ".webmanifest": "application/manifest+json"}

CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
       "script-src 'self'; connect-src 'self'; img-src 'self' data:; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")

# The GUI frames project pages with `sandbox="allow-scripts"` (no
# `allow-same-origin`), and the response CSP itself enforces `sandbox
# allow-scripts allow-forms allow-modals;` (no `allow-same-origin`), so a
# previewed page runs in an opaque origin even when opened in a new tab. Its
# CSP is separate from the app's own: inline scripts still work (static pages
# keep them inline) but eval is refused. A POST from the sandbox arrives with
# `Origin: null`, which `security.post_origin_allowed` rejects.
PREVIEW_CSP = ("sandbox allow-scripts allow-forms allow-modals; "
               "default-src 'self' data: blob:; "
               "style-src 'self' 'unsafe-inline'; "
               "script-src 'self' 'unsafe-inline'; "
               "img-src 'self' data: blob:; "
               "media-src 'self' data: blob:; "
               "connect-src 'self' data: blob:; "
               "frame-ancestors 'self'")

# Reading window.localStorage in an opaque-origin (sandboxed) frame throws a
# SecurityError, and apps that keep settings there crash on load. This shim
# runs first in every previewed HTML document: when the native store is refused
# it installs an in-memory Storage for that frame only. The origin stays opaque
# and nothing is written to disk or shared with the GUI.
PREVIEW_STORAGE_SHIM = (
    "<script>(function(){function mem(){var items=Object.create(null);"
    "return{get length(){return Object.keys(items).length},"
    "key:function(i){var k=Object.keys(items);return i<k.length?k[i]:null},"
    "getItem:function(k){k=String(k);return k in items?items[k]:null},"
    "setItem:function(k,v){items[String(k)]=String(v)},"
    "removeItem:function(k){delete items[String(k)]},"
    "clear:function(){items=Object.create(null)}}}"
    "['localStorage','sessionStorage'].forEach(function(name){"
    "try{void window[name];return}catch(e){}"
    "var store=mem();try{Object.defineProperty(window,name,{configurable:true,"
    "get:function(){return store}})}catch(e){}});})();</script>"
)
_HTML_HEAD_RE = re.compile(rb"<head\b[^>]*>", re.IGNORECASE)
_HTML_DOCTYPE_RE = re.compile(rb"<!doctype[^>]*>", re.IGNORECASE)

# The cake emoji as an SVG favicon. The page declares it as a data: URI, but
# browsers still probe /favicon.ico on their own; answering with the same SVG
# keeps the console free of 404s.
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
    '<text y=".9em" font-size="90">🍰</text></svg>'
).encode("utf-8")

_SERVER: LocalHTTPServer | None = None
# The args `run()` was started with, so the post-upgrade Restart button can
# re-exec the same GUI (same port, project and profile) in place.
_RUN_ARGS = SimpleNamespace(port=0, open_browser=True, project=None,
                            profile=None)


# --- helpers ------------------------------------------------------------------

def _within(root: Path, rel: str) -> Path | None:
    """`rel` resolved under `root`, or None when it escapes the project.
    Symlinks are resolved on both sides first (`security.resolve_safe_path`),
    so a link inside the tree pointing at `/etc/passwd` is refused too, and a
    literal `..` never survives the gate."""
    try:
        return security.resolve_safe_path(root, rel)
    except (security.SecurityError, OSError, ValueError):
        return None


def _with_storage_shim(data: bytes) -> bytes:
    """`data` with PREVIEW_STORAGE_SHIM placed in <head> (or right after the
    doctype, so the page stays in standards mode)."""
    shim = PREVIEW_STORAGE_SHIM.encode("utf-8")
    for pattern in (_HTML_HEAD_RE, _HTML_DOCTYPE_RE):
        found = pattern.search(data)
        if found:
            return data[:found.end()] + shim + data[found.end():]
    return shim + data


def index_html(data: bytes) -> bytes:
    """The page HTML with the saved language and theme already on <html>,
    so a reload with no project open paints in the user's language and
    colorscheme instead of flashing defaults until /api/state answers.
    theme.js still lets a browser-local pick override them."""
    theme = STATE.user_theme()
    lang = i18n.normalize_lang(STATE.user_language())
    high_contrast = STATE.user_high_contrast()
    need_theme = bool(theme and theme != "slate")
    need_lang = bool(lang and lang != "en")
    if not need_theme and not need_lang and not high_contrast:
        return data
    text = data.decode("utf-8", errors="replace")
    marker = '<html lang="en">'
    if marker not in text:
        return data
    attrs = f'lang="{lang}"'
    if need_theme:
        # `theme` is a closed enum from config.py; still escape defensively.
        safe = (str(theme).replace("&", "&amp;").replace('"', "&quot;")
                .replace("<", "&lt;").replace(">", "&gt;"))
        attrs += f' data-theme="{safe}"'
    if high_contrast:
        attrs += ' data-high-contrast="true"'
    text = text.replace(marker, f'<html {attrs}>', 1)
    return text.encode("utf-8")


def list_dir(path: str, show_files: bool, hidden: bool) -> dict:
    """One directory for the folder browser."""
    home = Path.home()
    # A configured default_projects_dir wins over the open project's parent
    # (and home) as the browser's starting folder, so New / folder pickers
    # open where the user keeps projects.
    default_dir = ""
    cfg = STATE.cfg
    if cfg is not None:
        raw = str(getattr(cfg, "default_projects_dir", "") or "").strip()
        if raw:
            default_dir = str(Path(raw).expanduser())
    start = path or (default_dir or (str(STATE.root.parent)
                                     if STATE.root else str(home)))
    p = Path(start).expanduser()
    try:
        p = p.resolve()
    except OSError:
        p = home
    while not p.is_dir() and p != p.parent:
        p = p.parent
    entries, truncated = [], False
    try:
        with os.scandir(p) as it:
            raw = sorted(it, key=lambda e: (not e.is_dir(follow_symlinks=False),
                                            e.name.lower()))
    except OSError as e:
        return {"path": str(p), "parent": str(p.parent), "home": str(home),
                "entries": [], "error": str(e)}
    for e in raw:
        if not hidden and e.name.startswith("."):
            continue
        try:
            is_dir = e.is_dir()
        except OSError:
            continue
        if not is_dir and not show_files:
            continue
        item = {"name": e.name, "dir": is_dir}
        if is_dir and len(entries) < 400:
            d = Path(e.path)
            item["project"] = (d / ".git").exists() or (d / ".pedacito").exists()
        entries.append(item)
        if len(entries) >= 2000:
            truncated = True
            break
    return {"path": str(p),
            "parent": str(p.parent) if p.parent != p else "",
            "home": str(home), "entries": entries, "truncated": truncated}


def read_project_file(rel: str) -> dict:
    root = STATE.root
    if root is None:
        raise ConfigError("No project is open.")
    p = _within(root, rel)
    if p is None or not p.is_file():
        raise ConfigError(f"No such file in the project: {rel}")
    if security.is_sensitive_path(p):
        # Same gate as the model's `read` tool: secret/credential material
        # only reaches a viewer after an explicit human approval.
        if security.permission_broker_active():
            allowed, msg = security.request_permission(
                category=security.CAT_SENSITIVE_FILE,
                action_summary=f"Read sensitive file `{rel}`",
                detail=rel, risk_level="high", key=rel)
            if not allowed:
                raise ConfigError(msg)
        else:
            raise ConfigError(
                f"`{rel}` is a sensitive file (secret/credential material is "
                "never previewed without an explicit approval).")
    size = p.stat().st_size
    with p.open("rb") as fh:
        chunk = fh.read(MAX_VIEW_BYTES + 1)
    truncated = len(chunk) > MAX_VIEW_BYTES
    data = chunk[:MAX_VIEW_BYTES]
    if b"\x00" in data[:4096]:
        return {"path": rel, "binary": True, "size": size, "text": ""}
    return {"path": rel, "binary": False, "size": size,
            "text": data.decode("utf-8", errors="replace"),
            "truncated": truncated}


def project_files() -> dict:
    """The FILES tab list: the index's files when one is loaded, unioned with
    a bounded workspace scan (honouring `.pedacitoignore`/`.gitignore`) so
    files written since the last index still show up -- and the list works at
    all before the first index is built. `indexed` marks which entries the
    index knows."""
    with STATE.lock:
        root, idx, args = STATE.root, STATE.idx, STATE.args
        indexed = sorted(idx.files) if idx is not None else []
        sig = STATE.files_signature()
    out = {"sig": sig, "indexed": indexed, "files": indexed, "truncated": False}
    if root is None or not root.is_dir():
        return out
    matcher = Matcher.from_files(root)
    if args is not None:
        matcher.extend(args.exclude or [])
        matcher.extend("!" + p for p in (args.include or []))
    found, scanned, stop = set(indexed), 0, False
    for dirpath, dirnames, filenames in os.walk(root):
        if stop:
            break
        d = Path(dirpath)
        base = "" if d == root else d.relative_to(root).as_posix()
        dirnames[:] = [x for x in dirnames
                       if not is_venv_dir(d / x)
                       and not matcher.prunable_dir(f"{base}/{x}" if base else x)
                       and security.safe_tree_path(root, d / x)]
        for name in sorted(filenames):
            rel = f"{base}/{name}" if base else name
            if rel in found or matcher.excluded(rel):
                continue
            found.add(rel)
            scanned += 1
            if scanned >= MAX_SCAN_FILES:
                out["truncated"] = True
                stop = True
                break
    out["files"] = sorted(found)
    return out


def backup_snapshots() -> list:
    """The BACKUPS tab list: snapshot directories newest first, with a file
    count and timestamp for each."""
    with STATE.lock:
        root = STATE.root
    out = []
    if root is None:
        return out
    for d in STATE.list_backups_cached(root)[:MAX_BACKUPS]:
        try:
            n = sum(1 for p in d.rglob("*") if p.is_file())
            when = d.stat().st_mtime
        except OSError:
            n, when = 0, 0.0
        out.append({"name": d.name, "files": n, "time": when})
    return out


_plan_cache: dict[tuple, dict] = {}
_plan_cache_lock = threading.Lock()


def _plan_message(key: str, **values) -> str:
    try:
        lang = STATE.user_language()
    except Exception:
        lang = "en"
    return i18n.t(f"gui.plan.api.{key}", lang=lang, **values)


def plan_payload() -> dict:
    with STATE.lock:
        path, root = STATE.plan_path, STATE.root
    if path is None and root is not None and STATE.cfg is not None:
        cand = root / STATE.cfg.auto_plan_file
        path = cand if cand.exists() else None
    if path is None:
        return {"path": "", "exists": False, "text": "", "tasks": [],
                "mtime": 0}
    resolved = Path(path).resolve()
    try:
        st = resolved.stat()
        key = (str(resolved), st.st_mtime_ns, st.st_size)
        with _plan_cache_lock:
            hit = _plan_cache.get(key)
        if hit is not None:
            return dict(hit)          # shallow copy; callers never mutate it
        text = resolved.read_text(encoding="utf-8", errors="replace")
        mtime = st.st_mtime_ns
    except OSError:
        return {"path": str(path), "exists": False, "text": "", "tasks": [],
                "mtime": 0}
    shown = str(path)
    if root is not None:
        try:
            shown = resolved.relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    payload = {"path": shown, "exists": True, "text": text,
               "tasks": jobs.parse_plan(text), "mtime": mtime}
    with _plan_cache_lock:
        _plan_cache[key] = payload
        if len(_plan_cache) > 8:
            _plan_cache.clear()
    return dict(payload)


# --- routes ---------------------------------------------------------------------

GET_ROUTES: dict = {}
POST_ROUTES: dict = {}
# A malformed JSON body is refused (400) on these routes instead of being
# treated as an empty request that could still write or decide something.
_STRICT_JSON_ROUTES = {"/api/settings/set", "/api/review/decide",
                       "/api/voice/transcribe", "/api/rate-limit/auto-resume"}


def get(path):
    def deco(fn):
        GET_ROUTES[path] = fn
        return fn
    return deco


def post(path):
    def deco(fn):
        POST_ROUTES[path] = fn
        return fn
    return deco


def _busy_reply(job):
    return (202, {"ok": True, "job": job.id}) if job else (
        409, {"ok": False, "detail": "Another job is running. Wait for it "
              "or press Stop."})


# --- Agent View backend (WP-4202A): live daemon / background sessions --------

def _daemon_sessions() -> list:
    """Live daemon sessions, or [] when no daemon is running. Never raises and
    never blocks for long (2 s timeout): the GUI poll must stay responsive."""
    try:
        from .. import daemon as daemon_mod
        code, body = daemon_mod.daemon_request("GET", "/v1/sessions",
                                               timeout=2.0)
        if code != 200:
            return []
        return list(body.get("sessions") or [])
    except Exception:
        return []


def _agent_call(method: str, path: str, body=None):
    """Call the loopback daemon; (None, None) when no daemon is running."""
    from .. import daemon as daemon_mod
    code, res = daemon_mod.daemon_request(method, path, body, timeout=3.0)
    if code == 0:
        return None, {"ok": False, "detail": "daemon not running"}
    return code, res


_AGENT_SID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")
_AGENT_DIFF_CAP = 200_000


def _agent_sid_ok(sid: str) -> bool:
    """A session id is spliced into a daemon URL, so only plain id characters
    pass; `..` and separators never reach the loopback request."""
    return bool(_AGENT_SID_RE.match(sid or "")) and ".." not in sid


def _agent_text(value, limit: int) -> str:
    """Session text (task, errors, file names) as the page may show it."""
    text = security.redact_secrets_in_text(safety.redact(str(value or "")))
    return text[:limit]


def _agent_row(row: dict) -> dict:
    out = dict(row)
    if "task" in row:
        out["task"] = _agent_text(row.get("task"), 400)
    if "error" in row:
        out["error"] = _agent_text(row.get("error"), 1000)
    if "changed_files" in row:
        out["changed_files"] = [_agent_text(f, 300)
                                for f in (row.get("changed_files") or [])][:500]
    return out


def _agents_list(q, body=None):
    rows = [_agent_row(r) for r in _daemon_sessions() if isinstance(r, dict)]
    return 200, {"ok": True, "agents": rows}


def _agent_attach(sid, body=None):
    code, res = _agent_call(
        "POST", "/v1/sessions", {"session_id": sid, "client_id": "gui"})
    if code is None:
        return 503, res
    if code not in (200, 201):
        return code, {"ok": False,
                      "detail": res.get("error") or f"status {code}"}
    return 200, {"ok": True, "agent": _agent_row(res)}


def _agent_steer(sid, body=None):
    message = str((body or {}).get("message")
                  or (body or {}).get("text") or "").strip()
    if not message:
        return 400, {"ok": False, "detail": "message is required"}
    code, res = _agent_call("POST", f"/v1/sessions/{sid}/steer",
                            {"message": message})
    if code is None:
        return 503, res
    if code != 200:
        return code, {"ok": False,
                      "detail": res.get("error") or f"status {code}"}
    return 200, {"ok": True, "steered": True, **res}


def _agent_cancel(sid, body=None):
    code, res = _agent_call("POST", f"/v1/sessions/{sid}/cancel", {})
    if code is None:
        return 503, res
    if code != 200:
        return code, {"ok": False,
                      "detail": res.get("error") or f"status {code}"}
    return 200, {"ok": True, "cancelled": True, **res}


def _agent_diff(sid, body=None):
    code, res = _agent_call("GET", f"/v1/sessions/{sid}/diff")
    if code is None:
        return 503, res
    if code != 200:
        return code, {"ok": False,
                      "detail": res.get("error") or f"status {code}"}
    diff = security.redact_secrets_in_text(safety.redact(str(res.get("diff") or "")))
    return 200, {"ok": True, "session_id": sid,
                 "changed_files": [_agent_text(f, 300)
                                   for f in (res.get("changed_files") or [])][:500],
                 "diff": diff[:_AGENT_DIFF_CAP],
                 "truncated": len(diff) > _AGENT_DIFF_CAP}


def _agents_route(method: str, path: str, query, body):
    """Dispatch `/api/agents` (list) and `/api/agents/<id>/<action>` routes."""
    parts = [p for p in path.split("/") if p]
    if method == "GET":
        if len(parts) == 2:
            return _agents_list(query, body)
        if len(parts) == 4 and parts[3] == "diff":
            if not _agent_sid_ok(parts[2]):
                return 400, {"ok": False, "detail": "bad session id"}
            return _agent_diff(parts[2])
        return 404, {"ok": False, "detail": "not found"}
    if len(parts) != 4:
        return 404, {"ok": False, "detail": "not found"}
    sid, action = parts[2], parts[3]
    if not _agent_sid_ok(sid):
        return 400, {"ok": False, "detail": "bad session id"}
    if action == "attach":
        return _agent_attach(sid, body)
    if action == "steer":
        return _agent_steer(sid, body)
    if action == "cancel":
        return _agent_cancel(sid, body)
    return 404, {"ok": False, "detail": f"unknown agent action {action!r}"}


def _sessions_tree(q, body=None):
    """`GET /api/sessions`: the SessionStore session tree (or list)."""
    from .. import session_store
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            sid = str((q.get("id") or q.get("session") or [""])[0] or "")
            sessions = store.list_sessions(limit=100)
            tree = ""
            target = ""
            if sid:
                rec = store.get_session(sid)
                if rec is not None:
                    target = rec.session_id
                    tree = store.render_tree(target, ascii_only=True)
            elif sessions:
                latest = sessions[0]
                target = latest.session_id
                tree = store.render_tree(target, ascii_only=True)
            return 200, {
                "ok": True,
                "root": "" if root is None else str(root),
                "session_id": target,
                "tree": tree,
                "sessions": [_session_summary_dict(s) for s in sessions],
                "count": len(sessions),
            }
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _session_summary_dict(s) -> dict:
    """One SessionStore session as the GUI picker renders it (additive)."""
    return {
        "session_id": s.session_id,
        "title": s.title,
        "mode": s.mode,
        "active_branch": s.active_branch,
        "head_turn_id": s.head_turn_id,
        "updated_at": s.updated_at,
        "pinned": bool(s.pinned),
        "archived": bool(s.archived),
        "git_branch": s.git_branch,
        "pr_url": s.pr_url,
    }


def _sessions_handoff(sid: str, body: dict):
    """`POST /api/sessions/<id>/handoff`: build the Ask/Scratchpad handoff."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    target_mode = str(body.get("target_mode") or "task").strip().lower()
    if target_mode not in ("task", "auto"):
        return 400, {"ok": False,
                     "detail": "target_mode must be 'task' or 'auto'."}
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.get_session(sid)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
            payload = store.handoff_payload(rec.session_id,
                                            target_mode=target_mode)
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    payload["ok"] = True
    return 200, payload


def _q1(query, key: str, default: str = "") -> str:
    """First value of a `parse_qs` list parameter ('' when absent)."""
    vals = (query or {}).get(key) or []
    return str(vals[0]) if vals else default


def _sessions_search(query, body=None):
    """`GET /api/sessions/search`: FTS5 search over turn content + titles."""
    from .. import session_store
    q = _q1(query, "q").strip()
    if not q:
        return 400, {"ok": False, "detail": "A ?q= search query is required."}
    scope = _q1(query, "scope", "repo").strip() or "repo"
    branch = _q1(query, "branch").strip()
    pr = _q1(query, "pr").strip()
    archived = _q1(query, "archived", "0").lower() in ("1", "true", "yes")
    root = _project_root()
    try:
        roots = session_store.discover_stores(root, scope=scope)
        hits: list[dict] = []
        seen: set[tuple] = set()
        for r in roots:
            with session_store.SessionStore(r) as store:
                for h in store.search(q, limit=100, include_archived=archived,
                                      git_branch=branch, pr_url=pr):
                    key = (h.session_id, h.turn_id, h.role)
                    if key in seen:
                        continue
                    seen.add(key)
                    hits.append({
                        "session_id": h.session_id,
                        "title": h.title,
                        "mode": h.mode,
                        "project_root": h.project_root,
                        "git_branch": h.git_branch,
                        "pr_url": h.pr_url,
                        "pinned": h.pinned,
                        "archived": h.archived,
                        "updated_at": h.updated_at,
                        "turn_id": h.turn_id,
                        "role": h.role,
                        "snippet": h.snippet,
                        "rank": h.rank,
                    })
        return 200, {"ok": True, "query": q, "hits": hits}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_rename(sid: str, body: dict):
    """`POST /api/sessions/<id>/rename`: `{"title": "..."}`."""
    from .. import session_store
    title = str((body or {}).get("title") or "").strip()
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    if not title:
        return 400, {"ok": False, "detail": "A title is required."}
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.rename_session(sid, title)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
        return 200, {"ok": True, "session": _session_summary_dict(rec)}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_pin(sid: str, body: dict):
    """`POST /api/sessions/<id>/pin`: `{"pinned": true|false}`."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    pinned = bool((body or {}).get("pinned", False))
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.set_pinned(sid, pinned)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
        return 200, {"ok": True, "session": _session_summary_dict(rec)}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_archive(sid: str, body: dict):
    """`POST /api/sessions/<id>/archive`: `{"archived": true|false}`."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    archived = bool((body or {}).get("archived", False))
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.set_archived(sid, archived)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
        return 200, {"ok": True, "session": _session_summary_dict(rec)}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_profile(sid: str, body: dict):
    """`POST /api/sessions/<id>/profile`: per-session 1-click profile/model
    override, isolated to that tab (never sibling tabs or USER_CONFIG)."""
    target = REGISTRY.get(sid, create=False)
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    profile = str((body or {}).get("profile") or "").strip()
    model = str((body or {}).get("model") or "").strip()
    try:
        result = jobs.switch_session_profile(target, profile, model=model)
    except ConfigError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    return 200, result


def _sessions_queue_get(sid: str):
    """`GET /api/sessions/<id>/queue`: the tab's queued prompts (redacted)."""
    target = REGISTRY.get(sid, create=False)
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    return 200, {"ok": True, "session_id": sid,
                 "queue": target.list_prompt_queue()}


def _sessions_queue_post(sid: str, body: dict):
    """`POST /api/sessions/<id>/queue`: enqueue (default) / edit / cancel / clear."""
    target = REGISTRY.get(sid, create=False)
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    action = str((body or {}).get("action") or "enqueue").strip().lower() \
        or "enqueue"
    if action == "enqueue":
        text = str((body or {}).get("text") or "").strip()
        if not text:
            return 400, {"ok": False, "detail": "A non-empty text is required."}
        mode = str((body or {}).get("mode") or "task").strip().lower() or "task"
        pinned = (body or {}).get("pinned") or []
        try:
            item = target.enqueue_prompt(text, mode=mode, pinned=pinned)
        except QueueFullError as exc:
            return 429, {"ok": False, "detail": str(exc)}
        except ValueError as exc:
            return 400, {"ok": False, "detail": str(exc)}
        return 200, {"ok": True, "session_id": sid, "item": item,
                     "queue": target.list_prompt_queue()}
    if action == "edit":
        item_id = str((body or {}).get("item_id")
                      or (body or {}).get("id") or "").strip()
        text = str((body or {}).get("text") or "").strip()
        if not item_id:
            return 400, {"ok": False, "detail": "An item_id is required."}
        if not text:
            return 400, {"ok": False, "detail": "A non-empty text is required."}
        item = target.edit_queued_prompt(item_id, text)
        if item is None:
            return 404, {"ok": False,
                         "detail": f"no such queued prompt {item_id!r}"}
        return 200, {"ok": True, "session_id": sid, "item": item,
                     "queue": target.list_prompt_queue()}
    if action == "cancel":
        item_id = str((body or {}).get("item_id")
                      or (body or {}).get("id") or "").strip()
        if not item_id:
            return 400, {"ok": False, "detail": "An item_id is required."}
        if not target.cancel_queued_prompt(item_id):
            return 404, {"ok": False,
                         "detail": f"no such queued prompt {item_id!r}"}
        return 200, {"ok": True, "session_id": sid,
                     "queue": target.list_prompt_queue()}
    if action == "clear":
        n = target.clear_prompt_queue()
        return 200, {"ok": True, "session_id": sid, "cleared": n,
                     "queue": target.list_prompt_queue()}
    return 400, {"ok": False, "detail": f"unknown queue action {action!r}"}


def _sessions_import_summary(sid: str, body: dict):
    """`POST /api/sessions/<id>/import-summary`: the bounded, redacted summary
    a `@session:<id>` pin injects. Looks in the project store, then the global
    store; never returns raw turns."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    limit = (body or {}).get("max_chars", session_store.SUMMARY_DEFAULT_CHARS)
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            res = store.distill_summary(sid, max_chars=limit)
        if not res.get("ok"):
            with session_store.SessionStore(None) as store:
                res = store.distill_summary(sid, max_chars=limit)
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    if not res.get("ok"):
        return 404, {"ok": False, "detail": f"no such session {sid!r}"}
    return 200, {
        "ok": True,
        "session_id": res["session_id"],
        "title": res["title"],
        "mode": res["mode"],
        "git_branch": res["git_branch"],
        "summary": res["summary"],
        "char_count": res["char_count"],
        "truncated": res["truncated"],
    }


def _sessions_route(method: str, path: str, query, body):
    """Dispatch `/api/sessions` (tree) and `/api/sessions/<id>/{...}`."""
    parts = [p for p in path.split("/") if p]
    if method == "GET":
        if len(parts) == 2 or (len(parts) == 3 and parts[2] == "tree"):
            return _sessions_tree(query, body)
        if len(parts) == 3 and parts[2] == "search":
            return _sessions_search(query, body)
        if len(parts) == 4 and parts[3] == "queue":
            return _sessions_queue_get(parts[2])
        return 404, {"ok": False, "detail": "not found"}
    if method == "POST":
        if len(parts) == 3 and parts[2] == "handoff":
            return _sessions_handoff(str((body or {}).get("session_id") or ""),
                                     body or {})
        if len(parts) == 4:
            sid, sub = parts[2], parts[3]
            if sub == "handoff":
                return _sessions_handoff(sid, body or {})
            if sub == "rename":
                return _sessions_rename(sid, body or {})
            if sub == "pin":
                return _sessions_pin(sid, body or {})
            if sub == "archive":
                return _sessions_archive(sid, body or {})
            if sub == "profile":
                return _sessions_profile(sid, body or {})
            if sub == "queue":
                return _sessions_queue_post(sid, body or {})
            if sub == "import-summary":
                return _sessions_import_summary(sid, body or {})
        return 404, {"ok": False, "detail": "not found"}
    return 404, {"ok": False, "detail": "not found"}


# --- Worktree backend (WP-5404b): list, diff, merge, delete, prune ----------

_WT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")


def _wt_name_ok(name: str) -> bool:
    """A worktree name is spliced into a filesystem path and a git argv, so
    only plain name characters pass; `..` and separators never get through."""
    return bool(_WT_NAME_RE.match(name or "")) and ".." not in name


def _worktree_rows(root) -> list:
    """Pedacito-owned worktrees (direct children of .pedacito/worktrees)."""
    from .. import worktree as wt
    base = (Path(root) / ".pedacito" / "worktrees").resolve()
    rows = []
    for path, branch in wt.list_paths(root):
        p = Path(path)
        try:
            if p.resolve().parent != base:
                continue
        except OSError:
            continue
        if not _wt_name_ok(p.name):
            continue
        try:
            dirty = bool(wt.is_dirty(p))
        except (wt.WorktreeError, OSError):
            dirty = False
        rows.append({
            "name": p.name,
            "path": str(p),
            "branch": _agent_text(branch.replace("refs/heads/", "", 1), 200),
            "dirty": dirty,
        })
    return rows


def _worktrees_list(q, body=None):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    try:
        rows = _worktree_rows(root)
    except wt.WorktreeError as exc:
        return 400, {"ok": False, "detail": _agent_text(exc, 500)}
    return 200, {"ok": True, "worktrees": rows, "count": len(rows)}


def _worktrees_diff(name: str):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    res = wt.diff_worktree(root, name)
    if not res.get("ok"):
        detail = _agent_text(res.get("detail") or "", 500)
        code = 404 if "does not exist" in detail else 400
        return code, {"ok": False, "detail": detail}
    return 200, {
        "ok": True,
        "name": res["name"],
        "branch": _agent_text(res.get("branch"), 200),
        "base_branch": _agent_text(res.get("base_branch"), 200),
        "files_changed": [_agent_text(f, 300) for f in res.get("files_changed") or []][:500],
        "commits": [_agent_text(c, 300) for c in res.get("commits") or []][:200],
        "diff": res.get("diff") or "",
        "truncated": bool(res.get("truncated")),
        "dirty": bool(res.get("dirty")),
    }


def _worktrees_merge(name: str, body: dict):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    strategy = str(body.get("strategy") or "merge").strip().lower()
    if strategy not in ("merge", "cherry-pick"):
        return 400, {"ok": False,
                     "detail": "strategy must be 'merge' or 'cherry-pick'."}
    try:
        res = wt.merge_worktree(
            root, name, strategy=strategy,
            delete_after=body.get("delete_after") is True,
            allow_secrets=False, target_branch="")
    except wt.WorktreeError as exc:
        return 409, {"ok": False, "detail": _agent_text(exc, 500)}
    payload = dataclasses.asdict(res)
    payload["conflict_files"] = [_agent_text(f, 300) for f in res.conflict_files]
    payload["detail"] = _agent_text(res.detail, 1000)
    payload["ok"] = bool(res.ok)
    return (200 if res.ok else 409), payload


def _worktrees_delete(name: str, body: dict):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    ok, detail = wt.delete_worktree_safe(
        root, name, force=body.get("force") is True,
        delete_branch=body.get("delete_branch", True) is not False)
    detail = _agent_text(detail, 1000)
    return (200 if ok else 409), {"ok": bool(ok), "name": name, "detail": detail}


def _worktrees_prune(body: dict):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    try:
        res = wt.prune_orphaned_worktrees(
            root, dry_run=body.get("dry_run") is True,
            force=body.get("force") is True)
    except wt.WorktreeError as exc:
        return 400, {"ok": False, "detail": _agent_text(exc, 500)}
    payload = dataclasses.asdict(res)
    payload["ok"] = True
    return 200, payload


def _worktrees_route(method: str, path: str, query, body):
    """Dispatch `/api/worktrees` and `/api/worktrees/<name>/{diff,merge,delete}`
    plus `POST /api/worktrees/prune`."""
    parts = [p for p in path.split("/") if p]
    body = body or {}
    if method == "GET":
        if len(parts) == 2:
            return _worktrees_list(query, body)
        if len(parts) == 4 and parts[3] == "diff":
            if not _wt_name_ok(parts[2]):
                return 400, {"ok": False, "detail": "bad worktree name"}
            return _worktrees_diff(parts[2])
        return 404, {"ok": False, "detail": "not found"}
    if method == "POST":
        if len(parts) == 3 and parts[2] == "prune":
            return _worktrees_prune(body)
        if len(parts) == 4 and parts[3] in ("merge", "delete"):
            if not _wt_name_ok(parts[2]):
                return 400, {"ok": False, "detail": "bad worktree name"}
            if parts[3] == "merge":
                return _worktrees_merge(parts[2], body)
            return _worktrees_delete(parts[2], body)
        return 404, {"ok": False, "detail": "not found"}
    return 404, {"ok": False, "detail": "not found"}


@post("/api/reload")
def _reload_packages(q, body=None):
    """Refresh the current package inventory without executing package code."""
    from .. import packages as packages_mod
    from .. import safety
    root = _project_root()
    project_root = (packages_mod._packages_root("project", root)
                    if root is not None else None)
    try:
        user = packages_mod.reload_packages()
        project = (packages_mod.reload_packages(root=project_root)
                   if project_root is not None else [])
        return 200, {"ok": True, "packages": [
            {"name": item.name, "version": item.version, "kind": item.kind,
             "path": safety.redact(item.path.as_posix()),
             "trusted": item.trusted}
            for item in user + project]}
    except (OSError, ValueError) as exc:
        return 400, {"ok": False, "detail": safety.redact(str(exc))}


@get("/api/state")
def _state(q, body=None):
    # `status` carries the header/engine telemetry; the chat transcript rides
    # alongside it so a polling client can reconcile messages in one call.
    # (`messages` is the same field name /api/snapshot uses.) `plan` is the
    # live checklist: an Auto/Plan run ticks boxes on disk mid-job, and the
    # page must see those ticks immediately instead of waiting for the run's
    # final SSE transition. `?lite=1` (the page's routine poll during a run)
    # drops the transcript for a count and caps the live buffers instead.
    lite = str((q.get("lite") or [""])[0]).lower() in ("1", "true", "yes")
    if lite:
        return 200, {**STATE.status(lite=True),
                     "messages_count": STATE.messages_count(),
                     "plan": plan_payload()}
    return 200, {**STATE.status(),
                 "messages": STATE.messages_snapshot(),
                 "plan": plan_payload()}


@get("/api/voice/status")
def _voice_status(q, body=None):
    """Inspect local dictation availability without importing an optional model."""
    from ..voice import voice_status
    with STATE.lock:
        cfg = STATE.cfg
    return 200, {"ok": True, **dataclasses.asdict(voice_status(cfg))}


@post("/api/voice/transcribe")
def _voice_transcribe(q, body):
    """Transcribe browser-captured audio locally; the temporary file is always removed."""
    payload = str(body.get("audio") or body.get("data") or "")
    if payload.startswith("data:") and "," in payload:
        payload = payload.split(",", 1)[1]
    try:
        audio = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError):
        return 400, {"ok": False, "error": "audio must be valid base64"}
    if not audio or len(audio) > 25 * 1024 * 1024:
        return (413 if audio else 400), {
            "ok": False, "error": "audio must be non-empty and no larger than 25 MB"}
    path = None
    try:
        handle = tempfile.NamedTemporaryFile(
            mode="wb", suffix=".wav", prefix="pedacito-voice-",
            dir=tempfile.gettempdir(), delete=False)
        path = Path(handle.name)
        try:
            handle.write(audio)
        finally:
            handle.close()
        with path.open("rb") as fh:
            header = fh.read(12)
        if not (len(header) >= 12 and header[:4] == b"RIFF"
                and header[8:12] == b"WAVE"):
            pcm = path.read_bytes()
            try:
                sample_rate = int(body.get("sample_rate") or 16000)
                channels = int(body.get("channels") or 1)
            except (TypeError, ValueError):
                return 400, {"ok": False, "error": "invalid PCM format"}
            sample_rate = max(8000, min(96000, sample_rate))
            channels = max(1, min(2, channels))
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(channels)
                wav.setsampwidth(2)
                wav.setframerate(sample_rate)
                wav.writeframes(pcm)
        with STATE.lock:
            cfg = STATE.cfg
        from ..voice import transcribe_wav
        result = transcribe_wav(
            path, cfg, language=str(body.get("language") or "") or None)
        return (200 if result.ok else 400), {
            "ok": result.ok, "text": result.text, "backend": result.backend,
            "language": result.language, "duration_s": result.duration_s,
            "error": result.error}
    except (OSError, ValueError, wave.Error) as exc:
        return 400, {"ok": False, "error": safety.redact(str(exc))}
    finally:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass


@post("/api/rate-limit/auto-resume")
def _rate_limit_auto_resume(q, body):
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return 400, {"ok": False, "detail": "enabled must be a boolean"}
    target_state = STATE._resolve() if hasattr(STATE, "_resolve") else STATE
    with target_state.lock:
        cfg = target_state.cfg
        if cfg is None:
            return 409, {"ok": False, "detail": "no active session"}
        bus = target_state.bus
    jobs.set_auto_resume_rate_limits(target_state, enabled)
    try:
        bus.publish("rate_limit_auto_resume", enabled=enabled)
    except Exception:
        pass
    return 200, {"ok": True, "auto_resume_rate_limits": enabled}


@get("/api/gui/sessions")
def _gui_sessions(q, body=None):
    """The open GUI tabs (tab bar and sidebar), with the addressed one."""
    return 200, {"ok": True, "active_session_id": STATE.session_id,
                 "sessions": REGISTRY.list_summaries()}


@post("/api/gui/sessions/new")
def _gui_sessions_new(q, body=None):
    title = str((body or {}).get("title") or "").strip()[:120]
    st = REGISTRY.create_session(title=title)
    return 200, {"ok": True, "session_id": st.session_id,
                 "sessions": REGISTRY.list_summaries()}


@post("/api/gui/sessions/close")
def _gui_sessions_close(q, body=None):
    sid = str((body or {}).get("session_id") or "").strip()
    if not sid:
        return 400, {"ok": False, "detail": "A session_id is required."}
    if sid == REGISTRY.default_id:
        return 400, {"ok": False,
                     "detail": "The default session cannot be closed."}
    if REGISTRY.get(sid, create=False) is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    with session_ctx.use_session(session_ctx.SessionContext(session_id=sid)):
        jobs.stop_job()
    jobs.cancel_parked_rate_limit(sid)
    REGISTRY.remove(sid)
    return 200, {"ok": True, "sessions": REGISTRY.list_summaries()}


@get("/api/engine")
def _engine(q, body=None):
    """Engine V2 telemetry for the ACTIVITY & PLAN panel. `status.engine`
    carries the same payload; this route is the cheap standalone poll."""
    return 200, STATE.engine()


@get("/api/snapshot")
def _snapshot(q, body=None):
    return 200, STATE.snapshot()


# --- desktop shell capabilities (WP-5204) --------------------------------------
# `run(..., desktop)` sets this when the native pywebview shell is active; the
# page reads GET /api/desktop/capabilities to show native pickers and pop-outs
# only when they exist (a browser tab reports the all-false fallback).
DESKTOP_ACTIVE = False


@get("/api/desktop/capabilities")
def _desktop_capabilities(q, body=None):
    """The native-desktop capabilities for the page (all-false in a browser)."""
    if DESKTOP_ACTIVE:
        return 200, {"desktop": True, "native_pickers": True,
                     "drag_drop_paths": True, "popouts": True}
    return 200, {"desktop": False, "native_pickers": False,
                 "drag_drop_paths": False, "popouts": False}


# --- remote workspace routes (WP-5204) ----------------------------------------
# Statically registered so the POST route inventory and CSRF/Content-Type audit
# always cover `/api/remote/*`; `remote_server.install_routes(manager)` binds
# the live `RemoteManager` here without mutating `POST_ROUTES` keys at runtime.
REMOTE_MANAGER = None


@get("/api/remote/status")
def _remote_status(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    return REMOTE_MANAGER.handle_status()


@post("/api/remote/pair")
def _remote_pair(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    return REMOTE_MANAGER.handle_pair(body or {})


@post("/api/remote/revoke")
def _remote_revoke(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    return REMOTE_MANAGER.handle_revoke(body or {})


@post("/api/remote/permission")
def _remote_permission(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    return REMOTE_MANAGER.handle_permission(body or {})


# --- optional extras (pedacito.deps): status and confirmation-gated install ---

@get("/api/deps")
def _deps(q, body=None):
    """Live status of every optional extra (no subprocess beyond local
    install-method detection; nothing is installed)."""
    from .. import deps as deps_mod
    return 200, {"ok": True,
                 "extras": [deps_mod.status_to_dict(s)
                            for s in deps_mod.all_extras_status()]}


@post("/api/deps/install")
def _deps_install(q, body=None):
    """Install one extra. Confirmation-gated in the Settings dialog: the page
    asks the user to confirm, then posts `{name, confirm: true}`. `dry_run`
    returns the argv list without running it. Never runs a shell."""
    from .. import deps as deps_mod
    body = body or {}
    name = str(body.get("name") or "").strip().lower()
    if name not in deps_mod.EXTRAS:
        return 400, {"ok": False,
                     "detail": f"unknown extra {name!r} "
                               f"(extras: {', '.join(deps_mod.EXTRAS)})"}
    confirm = bool(body.get("confirm"))
    dry_run = bool(body.get("dry_run"))
    timeout_s = int(body.get("timeout_s") or 300) or 300
    result = deps_mod.install_extra(name, confirm=confirm, dry_run=dry_run,
                                    timeout_s=timeout_s)
    return 200, {"ok": result["ok"], **result}


# --- auto-update (pedacito.update): notice, manual check, upgrade, restart ----

# A pipx/pip upgrade that has not finished in ten minutes is stuck; the GUI
# kills it rather than leaving the drawer spinning forever.
UPDATE_RUN_TIMEOUT = 600.0


@get("/api/update")
def _update_get(q, body=None):
    with STATE.lock:
        info = dict(STATE.update) if STATE.update else None
        run = dict(STATE.update_run)
        cfg = STATE.cfg
    return 200, {"ok": True, "update": info, "update_run": run,
                 "check_for_updates": update_mod.updates_enabled(cfg),
                 "current": PED_VERSION}


@post("/api/update/check")
def _update_check(q, body=None):
    """Manual 'check now': bypasses the 24 h cache. Synchronous but bounded
    (2 s network timeout); with the opt-out set it makes no network call."""
    with STATE.lock:
        cfg = STATE.cfg
    info = update_mod.check_for_update(cfg, manual=True)
    STATE.note_update(info)
    return 200, {"ok": True, "update": info}


@post("/api/update/run")
def _update_run(q, body=None):
    """Run the detected upgrade command in the background, streaming its
    output into the drawer. Editable installs and the opt-out get the manual
    instructions instead (ok=False); a second click while running is a 409."""
    with STATE.lock:
        cfg = STATE.cfg
        if STATE.update_run["running"]:
            return 409, {"ok": False,
                         "detail": "An upgrade is already running."}
        STATE.update_run["running"] = True
        info = STATE.update
    root = _effective_root()
    ok, reason = workspace.check_maintenance_safe(
        root, action="update", force=bool((body or {}).get("force")))
    if not ok:
        with STATE.lock:
            STATE.update_run["running"] = False
        return 409, {"ok": False, "detail": reason}
    started_worker = False
    try:
        if not update_mod.updates_enabled(cfg):
            method = update_mod.detect_install_method(query_pipx=False)
            _cmd, instructions = update_mod.upgrade_command(method)
            return 200, {"ok": False, "detail": instructions}
        method = (info or {}).get("method") or update_mod.detect_install_method()
        command, instructions = update_mod.upgrade_command(method)
        if command is None:
            return 200, {"ok": False, "detail": instructions}
        cancel = STATE.update_run_start(command)

        def worker():
            started = time.monotonic()
            code = update_mod.run_upgrade(
                command, on_line=STATE.note_update_output,
                timeout=UPDATE_RUN_TIMEOUT, cancel=cancel)
            detail = ""
            if code != 0:
                if cancel.is_set():
                    why = "Upgrade cancelled"
                elif time.monotonic() - started >= UPDATE_RUN_TIMEOUT:
                    why = "Upgrade timed out"
                else:
                    why = f"Upgrade failed (exit {code})"
                detail = f"{why}. {instructions}"
            STATE.update_run_done(code, detail)

        threading.Thread(target=worker, name="pedacito-gui-update-run",
                         daemon=True).start()
        started_worker = True
        return 202, {"ok": True, "running": True, "command": command}
    finally:
        if not started_worker:
            with STATE.lock:
                STATE.update_run["running"] = False


@post("/api/update/cancel")
def _update_cancel(q, body=None):
    """Stop the running upgrade, including any children it spawned. A stale
    click after the upgrade finished is a 409, not a silent no-op."""
    if not STATE.cancel_update_run():
        return 409, {"ok": False, "detail": "No upgrade is running."}
    return 200, {"ok": True, "cancelling": True}


def _restart_argv() -> list[str]:
    """The same GUI on the same port, project and profile."""
    args = _RUN_ARGS
    argv = [sys.executable, "-m", "pedacito", "gui", "--port", str(args.port)]
    if not args.open_browser:
        argv.append("--no-open")
    if args.project:
        argv.append(str(args.project))
        if args.profile:
            argv += ["--profile", str(args.profile)]
    return argv


def _close_for_restart() -> None:
    """Tear down MCP/LSP subprocesses and close the listening HTTP socket
    before spawning or re-execing on the same port."""
    from .. import lsp, mcp
    for fn in (mcp.close_all, lsp.close_all):
        try:
            fn()
        except Exception:
            pass
    shutdown_server()
    if _SERVER is not None:
        try:
            _SERVER.server_close()
        except Exception:
            pass


def _restart_process(argv: list[str], ready=None, outcome=None) -> dict:
    """Replace this GUI with the freshly upgraded one. Windows has no execv
    semantics (the call returns and the old interpreter keeps running), so
    spawn the replacement and hard-exit; POSIX replaces the process in place.

    On Windows the spawn can fail (missing interpreter, blocked exec). In that
    case report it through `outcome` and return without shutting the current
    server down, so the old GUI keeps serving. `ready` is set once the spawn
    has succeeded or failed, letting the route answer with the real result."""
    result = outcome if outcome is not None else {}
    with STATE.lock:
        busy = STATE.job is not None and STATE.job.active
    if busy:
        result.update(ok=False,
                      detail="A job is running. Stop it before restarting.")
        if ready is not None:
            ready.set()
        return result
    time.sleep(0.5)          # let the HTTP answer reach the page first
    if os.name == "nt":
        try:
            subprocess.Popen(argv)
        except OSError as exc:
            result.update(ok=False,
                          detail="Could not start the restarted Pedacito: "
                                 f"{type(exc).__name__}: {str(exc)[:200]}")
            if ready is not None:
                ready.set()
            return result
        result.update(ok=True, detail="")
        if ready is not None:
            ready.set()
            time.sleep(0.2)      # let the route's answer flush first
        _close_for_restart()
        os._exit(0)
        return result
    if ready is not None:
        ready.set()
    _close_for_restart()
    try:
        os.execv(sys.executable, argv)
    except OSError as exc:
        result.update(ok=False,
                      detail="Could not restart Pedacito: "
                             f"{type(exc).__name__}: {str(exc)[:200]}")
        return result
    return result


@post("/api/update/restart")
def _update_restart(q, body=None):
    """After a successful upgrade, re-exec this GUI on the SAME port so the
    open page reconnects to the new version. Only offered when the run's
    exit code was 0. On Windows the replacement is spawned before this route
    answers, so a Popen failure returns its detail and leaves the old GUI
    running."""
    with STATE.lock:
        ok = bool(STATE.update_run.get("ok"))
        busy = STATE.job is not None and STATE.job.active
    if busy:
        return 409, {"ok": False,
                     "detail": "A job is running. Stop it before restarting."}
    if not ok:
        return 409, {"ok": False,
                     "detail": "No successful upgrade to restart into."}
    argv = _restart_argv()
    if os.name == "nt":
        ready = threading.Event()
        outcome: dict = {}
        threading.Thread(target=_restart_process, args=(argv,),
                         kwargs={"ready": ready, "outcome": outcome},
                         name="pedacito-gui-restart", daemon=True).start()
        if not ready.wait(5.0):
            return 500, {"ok": False,
                         "detail": "The restart did not start in time."}
        if not outcome.get("ok", True):
            return 500, {"ok": False,
                         "detail": outcome.get("detail")
                                   or "Could not restart Pedacito."}
        return 200, {"ok": True, "detail": "Restarting Pedacito…"}
    threading.Thread(target=_restart_process, args=(argv,),
                     name="pedacito-gui-restart", daemon=True).start()
    return 200, {"ok": True, "detail": "Restarting Pedacito…"}


@get("/api/files")
def _files(q, body=None):
    return 200, project_files()


def _active_context():
    """(root, index) for read-only context endpoints, lock-safe when present."""
    lock = getattr(STATE, "lock", None)
    if lock is not None:
        with lock:
            return getattr(STATE, "root", None), getattr(STATE, "idx", None)
    return getattr(STATE, "root", None), getattr(STATE, "idx", None)


@get("/api/context/suggest")
def _context_suggest(q, body=None):
    """Fast `@` autocomplete: workspace files, indexed AST symbols, and (for a
    `session:` query) matching SessionStore session ids with redacted titles.

    `?q=` is the partial token after `@`. The endpoint is synchronous and
    zero-LLM (the composer calls it on every keystroke), so it must answer
    from the warm index rather than rebuilding or probing anything.
    """
    query = (q.get("q") or q.get("query") or [""])[0]
    root, idx = _active_context()
    items = suggest_context(idx if idx is not None else root, query, limit=20)
    sessions: list[dict] = []
    raw = str(query or "").strip().lstrip("@")
    if raw.startswith("session:"):
        sessions = _suggest_sessions(raw[len("session:"):].lstrip(), root)
        if sessions:
            items = sessions + [x for x in items if x.get("kind") != "session"]
            items = items[:20]
    return 200, {
        "ok": True,
        "query": query,
        "items": items,
        "suggestions": items,
        "files": [x for x in items if x.get("kind") == "file"],
        "symbols": [x for x in items if x.get("kind") == "symbol"],
        "sessions": sessions,
    }


def _suggest_sessions(fragment, root, limit: int = 20) -> list[dict]:
    """SessionStore session ids + redacted titles for the `@session:` picker."""
    from .. import session_store
    frag = str(fragment or "").strip().lower()
    try:
        limit = max(1, min(50, int(limit or 20)))
    except (TypeError, ValueError):
        limit = 20
    out: list[dict] = []
    seen: set[str] = set()
    try:
        with session_store.SessionStore(root) as store:
            for rec in store.list_sessions(limit=100):
                if rec.session_id in seen:
                    continue
                if frag and frag not in rec.session_id.lower() \
                        and frag not in (rec.title or "").lower():
                    continue
                seen.add(rec.session_id)
                title = session_store.SessionStore._redact_always(
                    rec.title or "") or rec.mode or "session"
                out.append({
                    "kind": "session",
                    "label": rec.session_id,
                    "insert": "@session:" + rec.session_id,
                    "detail": "session \u00b7 " + title[:80],
                })
                if len(out) >= limit:
                    break
    except Exception:
        return out
    return out


@get("/api/rules")
def _rules_get(q, body=None):
    """Read the active project's persistent rules (`.pedacito/rules.md`)."""
    root, _idx = _active_context()
    if root is None:
        raise ConfigError("No project is open.")
    text = prompts_mod.load_project_rules(root)
    path = prompts_mod.project_rules_path(root)
    return 200, {
        "ok": True,
        "path": ".pedacito/rules.md",
        "exists": bool(path is not None and path.is_file()),
        "text": text,
    }


@post("/api/rules")
def _rules_post(q, body):
    """Save (or clear, with empty text) `.pedacito/rules.md`."""
    root, _idx = _active_context()
    if root is None:
        raise ConfigError("No project is open.")
    body = body or {}
    text = body.get("text")
    if text is None:
        text = body.get("content")
    try:
        path = prompts_mod.save_project_rules(root, str(text or ""))
    except (OSError, ValueError) as e:
        raise ConfigError(f"Could not save project rules: {e}") from e
    return 200, {
        "ok": True,
        "path": ".pedacito/rules.md",
        "exists": path.is_file(),
        "text": prompts_mod.load_project_rules(root),
    }


@get("/api/backups")
def _backups(q, body=None):
    """Backup snapshots for the WORKSPACE panel's BACKUPS tab."""
    return 200, {"backups": backup_snapshots()}


# --- guided git ----------------------------------------------------------------

def _git_status_payload(root: Path) -> dict:
    status = gitops.status_hunks(root)
    findings = gitops.scan_staged_secrets(root)
    return {
        **status,
        "findings": [finding.to_dict() for finding in findings],
        "has_secrets": bool(findings),
    }


def _git_draft_client():
    """(client, cfg) for drafting; (None, cfg) when no model is configured."""
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None or not str(getattr(cfg, "model", "") or ""):
        return None, cfg
    try:
        from ..llm import LLMClient
        return LLMClient(cfg), cfg
    except Exception:
        return None, cfg


@get("/api/git/status")
def _git_status(q, body=None):
    """Branch, dirty state, per-file diffs and the staged secret scan."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        return 200, _git_status_payload(root)
    except (gitops.GitOpsError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/git/stage")
def _git_stage(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    paths = body.get("paths", body.get("path"))
    try:
        result = gitops.stage_files(root, paths)
        return 200, {**_git_status_payload(root), **result}
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/git/unstage")
def _git_unstage(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    paths = body.get("paths", body.get("path"))
    try:
        result = gitops.unstage_files(root, paths)
        return 200, {**_git_status_payload(root), **result}
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/git/commit")
def _git_commit(q, body):
    """Draft a message (`draft_only`) or commit the staged change."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    if body.get("draft_only"):
        client, cfg = _git_draft_client()
        try:
            message = gitops.draft_commit_message(root, client=client, cfg=cfg)
            findings = gitops.scan_staged_secrets(root)
        except (gitops.GitOpsError, OSError) as e:
            return 400, {"ok": False, "detail": str(e)}
        return 200, {
            "ok": True,
            "message": message,
            "findings": [finding.to_dict() for finding in findings],
            "has_secrets": bool(findings),
        }
    message = str(body.get("message") or "").strip()
    try:
        if not message:
            client, cfg = _git_draft_client()
            message = gitops.draft_commit_message(root, client=client, cfg=cfg)
        result = gitops.create_commit(
            root, message,
            stage_all=bool(body.get("stage_all")),
            allow_secrets=bool(body.get("allow_secrets")))
        status = _git_status_payload(root)
        return 200, {**status, **result,
                     "findings": status["findings"],
                     "has_secrets": status["has_secrets"]}
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/git/branch")
def _git_branch(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        result = gitops.create_branch(
            root, str(body.get("name") or ""),
            checkout=bool(body.get("checkout", True)))
        return 200, {**_git_status_payload(root), **result}
    except (gitops.GitOpsError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}


# --- time-travel checkpoints --------------------------------------------------

def _reindex_after_restore(restored, deleted) -> None:
    """Keep an open index in step with files a checkpoint restore touched."""
    try:
        from .. import index as index_mod
        with STATE.lock:
            idx, cfg = STATE.idx, STATE.cfg
        if idx is None or cfg is None:
            return
        for rel in restored:
            idx = index_mod.reindex_file(idx, rel, cfg, save=False)
        for rel in deleted:
            idx.forget(rel)
        idx.save()
        with STATE.lock:
            STATE.idx = idx
            STATE.index_gen += 1
        STATE.apply_index(idx)
    except Exception:
        pass


@get("/api/checkpoints")
def _checkpoints_list(q, body=None):
    """The checkpoint tree for the active workspace."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        items = checkpoints_mod.list_checkpoints(root)
        head = checkpoints_mod.head_id(root)
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, {
        "ok": True,
        "root": str(root),
        "head_id": head,
        "checkpoints": [dict(cp) for cp in items],
        "count": len(items),
    }


@get("/api/checkpoints/diff")
def _checkpoints_diff(q, body=None):
    """Unified diff for one checkpoint, against its parent or the live tree."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    checkpoint_id = str(q.get("id", [""])[0] or "")
    against = str(q.get("against", ["workspace"])[0] or "workspace").lower()
    if not checkpoint_id:
        return 400, {"ok": False, "detail": "An id is required."}
    if against not in ("parent", "workspace"):
        return 400, {"ok": False,
                     "detail": "against must be 'parent' or 'workspace'."}
    try:
        out = checkpoints_mod.diff_checkpoint(root, checkpoint_id,
                                              against=against)
    except checkpoints_mod.CheckpointError as e:
        return 404, {"ok": False, "detail": str(e)}
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    out["ok"] = True
    return 200, out


@post("/api/checkpoints/create")
def _checkpoints_create(q, body):
    """Record a manual named checkpoint (the header's pin button)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    label = str(body.get("label") or body.get("name")
                or "manual checkpoint")
    try:
        cp = checkpoints_mod.create_checkpoint(root, label, mode="manual")
    except (checkpoints_mod.CheckpointError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}
    STATE.add_message("system", f"Checkpoint {cp['id']} recorded.",
                      kind="checkpoint")
    return 200, {"ok": True, "checkpoint": cp}


@post("/api/checkpoints/restore")
def _checkpoints_restore(q, body):
    """Restore the whole workspace, or named files, from one checkpoint."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    with STATE.lock:
        busy = STATE.job is not None and STATE.job.active
    if busy:
        return 409, {"ok": False,
                     "detail": "A job is running. Wait for it or press Stop."}
    checkpoint_id = str(body.get("id") or body.get("checkpoint") or "")
    if not checkpoint_id:
        return 400, {"ok": False, "detail": "A checkpoint id is required."}
    files = body.get("files")
    if files is None and body.get("file"):
        files = [body.get("file")]
    if isinstance(files, str):
        files = [files]
    ok, reason = workspace.check_maintenance_safe(
        root, action="restore", force=bool(body.get("force")))
    if not ok:
        return 409, {"ok": False, "detail": reason}
    try:
        workspace.acquire_lock(root)
    except workspace.ProjectBusy as e:
        return 409, {"ok": False, "detail": str(e)}
    try:
        try:
            out = checkpoints_mod.restore_checkpoint(root, checkpoint_id,
                                                     files=files)
        except checkpoints_mod.CheckpointError as e:
            return 404, {"ok": False, "detail": str(e)}
        except OSError as e:
            return 400, {"ok": False, "detail": str(e)}
        _reindex_after_restore(out.get("restored") or [],
                               out.get("deleted") or [])
    finally:
        workspace.release_lock(root)
    detail = (f"Restored {out['files']} file(s) from {out['checkpoint']}."
              + (f" Removed {len(out['deleted'])} created file(s)."
                 if out.get("deleted") else ""))
    STATE.add_message("system", detail, kind="restored")
    out["detail"] = detail
    return 200, out


# --- 2-model sandbox arena ------------------------------------------------------

@post("/api/arena/run")
def _arena_run(q, body):
    """Start an arena comparison: {"text", "model_a", "model_b"} (contestants
    are profile names, 'provider:model' strings or {provider, model} dicts).
    Both runs happen in isolated sandboxes; the workspace is not touched."""
    body = body or {}
    return _busy_reply(jobs.spawn(
        "arena", "arena comparison",
        lambda job: jobs.run_arena(job, {**body, "_echoed": True}),
        echo=lambda: jobs.echo_submission("arena", body)))


@get("/api/arena/last")
def _arena_last(q, body=None):
    """The stored comparison (scorecard + diffs) for the open project."""
    from .. import arena as arena_mod
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    return 200, {"ok": True, "arena": arena_mod.last_arena(root)}


@post("/api/arena/apply")
def _arena_apply(q, body):
    """Adopt a winner's sandbox into the workspace between two checkpoints.
    Synchronous (file copies only, no model calls); refuses while a job runs."""
    from .. import arena as arena_mod
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    with STATE.lock:
        job = STATE.job
    if job is not None and job.active:
        return 409, {"ok": False, "detail": "A job is running. Wait for it "
                     "or press Stop."}
    arena_id = str(body.get("arena_id") or "").strip()
    if not arena_id:
        state = arena_mod.last_arena(root)
        arena_id = str((state or {}).get("arena_id") or "")
    if not arena_id:
        return 400, {"ok": False, "detail": "No arena to apply -- run one first."}
    winner = str(body.get("winner") or "a").strip().lower()
    try:
        workspace.acquire_lock(root)
    except workspace.ProjectBusy as e:
        return 409, {"ok": False, "detail": str(e)}
    try:
        try:
            out = arena_mod.apply_arena_winner(root, arena_id, winner)
        except arena_mod.ArenaError as e:
            return 400, {"ok": False, "detail": str(e)}
        except (checkpoints_mod.CheckpointError, OSError) as e:
            return 400, {"ok": False, "detail": str(e)}
        deleted = out.get("deleted") or []
        _reindex_after_restore([f for f in out.get("files_changed") or []
                                if f not in deleted], deleted)
    finally:
        workspace.release_lock(root)
    detail = (f"Arena winner applied: {out['model']} "
              f"({len(out['files_changed'])} file(s) changed).")
    STATE.add_message("system", detail, kind="arena")
    out["detail"] = detail
    return 200, out


# --- live runner / preview ----------------------------------------------------

@get("/api/runner/targets")
def _runner_targets(q, body=None):
    """Detected web previews and runnable commands for the workspace."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        targets = runner_mod.detect_runnable_targets(root)
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, {"ok": True, **targets}


@post("/api/runner/exec")
def _runner_exec(q, body):
    """Run one detected target or a custom command; never uses a shell."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    command = body.get("command") or body.get("cmd")
    target_id = str(body.get("id") or body.get("target") or "")
    if not command and target_id:
        try:
            targets = runner_mod.detect_runnable_targets(root)
        except OSError as e:
            return 400, {"ok": False, "detail": str(e)}
        for target in targets["commands"]:
            if target.get("id") == target_id:
                command = target
                break
        if not command:
            return 404, {"ok": False,
                         "detail": f"No runnable target {target_id!r}."}
    timeout = body.get("timeout") or runner_mod.DEFAULT_TIMEOUT
    try:
        result = runner_mod.run_project_command(root, command,
                                                timeout=timeout)
    except (OSError, ValueError) as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, result


@get("/api/file")
def _file(q, body=None):
    return 200, read_project_file(q.get("path", [""])[0])


_IMAGE_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
}


def _opt_int(val):
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _opt_float(val):
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


@post("/api/image/generate")
def _image_generate(q, body):
    """Generate one image using a configured image profile and save it inside
    the active workspace (or scratchpad `.pedacito/images/` when no project is
    open)."""
    from .. import config as config_mod
    from .. import imagegen

    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        return 400, {"ok": False, "detail": "Prompt is required."}
    preset = str(body.get("preset") or "").strip()
    if preset:
        prompt = imagegen.apply_image_preset(prompt, preset)
    negative = str(body.get("negative_prompt") or "").strip()
    output_path = str(body.get("output_path") or "").strip() or None
    size = str(body.get("size") or "").strip()
    steps = _opt_int(body.get("steps")) or 0
    cfg_scale = _opt_float(body.get("cfg_scale"))
    seed = _opt_int(body.get("seed"))
    profile = str(body.get("profile") or "").strip() or None

    root = _effective_root()
    if STATE.root is None and output_path:
        # When no project is open, keep generated files inside scratchpad
        # `.pedacito/images/` so `/api/image/file` containment stays strict.
        cleaned = output_path.lstrip("/\\")
        if not cleaned.startswith(".pedacito/images/"):
            output_path = str(Path(".pedacito") / "images" / Path(cleaned).name)

    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None:
        cfg = config_mod.load(root=root, require_hardware=False,
                              warn_budgets=False)

    try:
        res = imagegen.generate_image(
            cfg, prompt,
            output_path=output_path,
            size=size,
            steps=steps,
            cfg_scale=cfg_scale,
            seed=seed,
            negative_prompt=negative,
            profile=profile,
            root=root,
        )
    except security.SecurityError as e:
        return 403, {"ok": False, "detail": str(e)}
    except imagegen.ImageGenError as e:
        return 400, {"ok": False, "detail": str(e)}

    rel_path = str(res.get("rel_path") or "")
    url = "/api/image/file?path=" + quote(rel_path, safe="/")
    return 200, {
        "ok": True,
        "path": str(res.get("path") or ""),
        "rel_path": rel_path,
        "url": url,
        "width": int(res.get("width") or 0),
        "height": int(res.get("height") or 0),
        "bytes": int(res.get("bytes") or 0),
        "elapsed_s": float(res.get("elapsed_s") or 0.0),
        "model": str(res.get("model") or ""),
        "profile": str(res.get("profile") or ""),
        "vram_handoff": str(res.get("vram_handoff") or ""),
        "retried": bool(res.get("retried")),
    }


@get("/api/image/file")
def _image_file(q, body=None):
    """Serve a generated image (PNG/JPEG/WebP only) strictly contained to
    `STATE.root` (or scratchpad `.pedacito/images/` when no project is open)."""
    from .. import imagegen

    rel = str((q.get("path") or [""])[0] or "").strip()
    if not rel:
        return 400, {"ok": False, "detail": "Missing path parameter."}
    with STATE.lock:
        proj_root = STATE.root
    try:
        if proj_root is not None:
            dest = security.resolve_safe_path(proj_root, rel)
        else:
            scratch = STATE.scratchpad_path()
            images_dir = (scratch / ".pedacito" / "images").resolve()
            dest = security.resolve_safe_path(scratch, rel)
            if not dest.is_relative_to(images_dir):
                raise security.SecurityError(
                    "Image path must be inside .pedacito/images/ when no project is open.")
    except security.SecurityError as e:
        return 403, {"ok": False, "detail": str(e)}

    if not dest.is_file():
        return 404, {"ok": False, "detail": "Image not found."}
    try:
        data = dest.read_bytes()
    except OSError as e:
        return 500, {"ok": False, "detail": str(e)}

    fmt, _w, _h = imagegen.sniff_image_format(data)
    ctype = _IMAGE_MIME.get(fmt)
    if not ctype:
        return 415, {"ok": False,
                     "detail": "Unsupported file type; only PNG, JPEG and WebP images are served."}
    return 200, data, ctype


@get("/api/preview")
def _preview_list(q, body=None):
    """The HTML pages the Live Preview tab can frame ([] when no project is
    open). Reuses the Files-tab listing so newly written pages show up too."""
    if STATE.root is None:
        return 200, {"files": []}
    try:
        listing = project_files()
    except Exception:
        listing = {"files": []}
    files = [f for f in listing.get("files", [])
             if str(f).lower().endswith((".html", ".htm"))]
    return 200, {"files": sorted(files)}


@get("/api/fs")
def _fs(q, body=None):
    return 200, list_dir(q.get("path", [""])[0],
                         q.get("files", ["0"])[0] == "1",
                         q.get("hidden", ["0"])[0] == "1")


@get("/api/review")
def _review(q, body=None):
    sid, rid = _review_params(q)
    if sid or rid:
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, rid)
        if staged is None:
            if rid:
                return 404, {"ok": False,
                             "detail": f"unknown review {rid!r}"}
            target = REGISTRY.get(sid, create=False) if sid else REGISTRY.resolve()
            return 200, {"review": target.review_meta() if target else None}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        return 200, {"review": gui_core.staged_review_meta(staged)}
    return 200, {"review": STATE.review_meta()}


def _review_params(q, body=None):
    """Optional `(session_id, review_id)` from a JSON body or query string."""
    body = body or {}
    sid = str(body.get("session_id")
              or (q.get("session_id") or [""])[0] or "").strip()
    rid = str(body.get("review_id")
              or (q.get("review_id") or [""])[0] or "").strip()
    if not rid:
        raw = body.get("id") if body else (q.get("id") or [""])[0]
        if isinstance(raw, str) and raw.startswith("rev_"):
            rid = raw.strip()
    return sid, rid


def _review_queue_for(session_id):
    if session_id:
        target = REGISTRY.get(session_id, create=False)
        return getattr(target, "review_queue", None) if target else None
    target = REGISTRY.resolve()
    return getattr(target, "review_queue", None)


def _staged_for(queue, review_id):
    if queue is None:
        return None
    if review_id:
        return queue.get(review_id)
    pending = queue.pending_reviews()
    return pending[-1] if pending else None


@get("/api/review/file")
def _review_file(q, body=None):
    sid, rid = _review_params(q)
    if sid or rid:
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, rid)
        if staged is None:
            return 404, {"ok": False, "detail": "no such review"}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        out = gui_core.staged_review_file(staged, q.get("rel", [""])[0])
        return (200, out) if out else (404, {"ok": False,
                                             "detail": "no such file"})
    try:
        rid_int = int(q.get("id", ["0"])[0])
    except ValueError:
        rid_int = 0
    out = STATE.review_file(rid_int, q.get("rel", [""])[0])
    return (200, out) if out else (404, {"ok": False, "detail": "no such file"})


@get("/api/artifacts")
def _artifacts_list(q, body=None):
    root = STATE.root
    if root is None:
        return 200, {"ok": True, "artifacts": []}
    items = artifacts_mod.list_artifacts(root)
    return 200, {"ok": True,
                 "artifacts": [artifacts_mod.summary(a) for a in items]}


@get("/api/plan")
def _plan(q, body=None):
    return 200, plan_payload()


@get("/api/plan/diff")
def _plan_diff(q, body=None):
    from .. import plan as plan_mod
    info = plan_payload()
    if not info.get("exists"):
        return 404, {"ok": False, "detail": _plan_message("missing")}
    old = (q.get("old") or [""])[0]
    new = (q.get("new") or [info.get("text", "")])[0]
    if len(str(old)) + len(str(new)) > 1_000_000:
        return 413, {"ok": False, "detail": _plan_message("diff_too_large")}
    return 200, {"ok": True, "diff": plan_mod.diff_plan_text(old, new)}


@post("/api/plan/toggle-mode")
def _plan_toggle_mode(q, body):
    with STATE.lock:
        cfg = STATE.cfg
        busy = STATE.job is not None and STATE.job.active
    if cfg is None:
        return 409, {"ok": False, "detail": _plan_message("no_project")}
    if busy:
        return 409, {"ok": False, "detail": _plan_message("busy")}
    requested = str(body.get("mode") or "").strip().lower()
    current = str(getattr(cfg, "permission_mode", "ask") or "ask").lower()
    if requested not in ("plan", "code", "toggle", ""):
        return 400, {"ok": False,
                     "detail": _plan_message("invalid_mode")}
    if requested == "toggle" or not requested:
        requested = "code" if current == "plan" else "plan"
    if requested == "plan":
        if current != "plan":
            cfg._permission_mode_before_plan = current
        cfg.permission_mode = "plan"
    else:
        cfg.permission_mode = (
            str(getattr(cfg, "_permission_mode_before_plan", "") or "ask")
            if current == "plan" else current)
    mode = str(getattr(cfg, "permission_mode", "ask") or "ask")
    STATE.bus.publish("plan_mode", permission_mode=mode)
    return 200, {"ok": True, "permission_mode": mode}


@get("/api/prompt/report")
def _prompt_report(q, body=None):
    """Read-only provenance for this session's latest prompt report.

    Reports are project-local and session-tagged: a report written by another
    session (or another project) is never returned here. Only hashes, counts,
    IDs and dispositions are exposed -- the inspector stores no prompt text.
    """
    with STATE.lock:
        root = STATE.root
        session_id = STATE.session_id
    if root is None:
        return 200, {"ok": True, "report": None, "reports": [],
                     "detail": "No project is open."}
    run_id = str((q.get("run_id") or [""])[0] or "").strip()
    compare_id = str((q.get("compare") or [""])[0] or "").strip()
    reports = prompt_inspect_mod.list_reports(root, session_id=session_id,
                                              limit=20)
    if run_id:
        if not prompt_inspect_mod.valid_run_id(run_id):
            return 400, {"ok": False, "detail": "Invalid run id."}
        report = prompt_inspect_mod.load_report(
            root, run_id, session_id=session_id)
        if report is None:
            return 404, {"ok": False,
                         "detail": f"No prompt report {run_id!r} in this session."}
    else:
        report = prompt_inspect_mod.latest_report(
            root, session_id=session_id)
    payload = {
        "ok": True,
        "session_id": session_id,
        "reports": reports,
        "report": (prompt_inspect_mod.report_to_dict(report)
                   if report is not None else None),
    }
    if report is None:
        payload["detail"] = ("No prompt report for this session yet; run a "
                             "task first.")
        return 200, payload
    if compare_id:
        other = (prompt_inspect_mod.load_report(root, compare_id,
                                                session_id=session_id)
                 if prompt_inspect_mod.valid_run_id(compare_id) else None)
        if other is None:
            payload["detail"] = (f"No prompt report {compare_id!r} in this "
                                 "session to compare with.")
        else:
            payload["compare"] = prompt_inspect_mod.report_to_dict(other)
            payload["diff"] = prompt_inspect_mod.compare_reports(report, other)
    return 200, payload


@get("/api/settings")
def _settings(q, body=None):
    return 200, settings_api.payload()


@get("/api/autopsy")
def _autopsy(q, body=None):
    """"Why did this fail?": the same pure autopsy `pdc autopsy --last` runs,
    over the open project's typed event logs. Read-only; no model call."""
    from .. import autopsy as autopsy_mod
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": i18n.t("gui.autopsy.no_project")}
    run_id = str((q.get("run") or ["last"])[0] or "last").strip()[:200]
    result = autopsy_mod.autopsy(Path(root), run_id or "last")
    out = autopsy_mod.payload(result)
    out["ok"] = True
    out["label"] = i18n.t(f"autopsy.category.{result.category}")
    out["next_labels"] = [i18n.t(f"autopsy.next.{code}")
                          for code in result.next_steps]
    out["evidence_lines"] = [autopsy_mod.render_evidence(item)
                             for item in result.evidence]
    return 200, out


@post("/api/debug-report")
def _debug_report(q, body=None):
    """The shareable Debug Report, the same redacted report `pdc debug-report`
    writes. Local only: the Markdown is returned to this page and nothing is
    uploaded; the user copies or saves it by hand."""
    from .. import autopsy as autopsy_mod
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": i18n.t("gui.debug_report.no_project")}
    run_id = str((body or {}).get("run") or "last").strip()[:200] or "last"
    use_model = bool((body or {}).get("use_model", True))
    client, cfg = _git_draft_client()
    if not use_model:
        client = None
    if cfg is None:
        cfg = _security_cfg()
    report = autopsy_mod.generate_debug_report(
        Path(root), cfg=cfg, run_id=run_id, client=client, use_model=use_model)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    return 200, {"ok": True, **autopsy_mod.debug_report_payload(report),
                 "filename": f"pedacito-debug-report-{stamp}.md"}


# --- execution trace inspector (WP-8001) ---------------------------------------
# `trace_store` is imported lazily inside each route so cold startup never pays
# for the trace assembly path; both routes are strictly read-only.

def _run_id_ok(run_id: str) -> bool:
    """A run id that may address the trace store: `last` or a plain session /
    file-stem token. `..` and path separators are refused so a run id can never
    double as a traversal attempt."""
    r = str(run_id or "")
    if not r or len(r) > 200:
        return False
    if r == "last":
        return True
    return (".." not in r and "/" not in r and "\\" not in r
            and not any(c in r for c in "\x00\r\n\t"))


@get("/api/trace/runs")
def _trace_runs(q, body=None):
    """The trace picker's run list, scoped to the open project and the active
    session unless `?all=1`."""
    from .. import trace_store
    with STATE.lock:
        root = STATE.root
        session_id = STATE.session_id
    if root is None:
        return 200, {"ok": True, "runs": []}
    all_runs = str((q.get("all") or ["0"])[0]).lower() in ("1", "true", "yes")
    try:
        limit = int((q.get("limit") or ["30"])[0])
    except (TypeError, ValueError):
        limit = 30
    runs = trace_store.list_trace_runs(
        Path(root), session_id="" if all_runs else session_id, limit=limit)
    return 200, {"ok": True, "runs": runs}


@get("/api/trace")
def _trace(q, body=None):
    """One unified, redacted execution trace for `?run=<id|last>` with optional
    `?q=` search and `?kind=` span-kind filter. Read-only, zero model calls."""
    from .. import trace_store
    with STATE.lock:
        root = STATE.root
        session_id = STATE.session_id
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    run_id = str((q.get("run") or ["last"])[0] or "last").strip()[:200] or "last"
    if not _run_id_ok(run_id):
        return 400, {"ok": False, "detail": "Invalid run id."}
    search = str((q.get("q") or [""])[0] or "").strip()
    kind = str((q.get("kind") or [""])[0] or "").strip()
    trace = trace_store.build_execution_trace(
        Path(root), session_id=session_id, run_id=run_id,
        search=search, kind_filter=kind)
    return 200, {"ok": True,
                 "trace": trace_store.trace_to_dict(trace),
                 "debug_report_ready": True}


# --- non-blocking secret & credential guard ------------------------------------

def _security_cfg():
    """The live config (global fallback when no project is open)."""
    return _how_config()


@get("/api/security/status")
def _security_status(q, body=None):
    """Unacknowledged secrets and unignored sensitive files, masked."""
    root = _project_root()
    return 200, security.security_status(root, _security_cfg(),
                                         use_cache=False)


@post("/api/security/scan")
def _security_scan(q, body):
    """Preflight for an outbound prompt.

    The page asks this before a run: `needs_confirmation` is True only when
    the endpoint is external, the workspace policy is "warn", and the text
    carries unacknowledged secrets. Localhost/LAN providers never trigger a
    pause even when the prompt contains a key.
    """
    from .. import llm as llm_mod
    root = _project_root()
    cfg = _security_cfg()
    parts = [str(body.get("text") or "")]
    # Attachments are composed into the same outbound prompt; scan them too so
    # a pasted `.env` cannot bypass the preflight.
    for attachment in body.get("attachments") or []:
        if isinstance(attachment, dict):
            attached = str(attachment.get("text") or "")
            if attached:
                parts.append(attached)
    text = "\n\n".join(part for part in parts if part)
    prompt = security.unacknowledged_findings(
        security.scan_text_for_secrets(text, "<prompt>"), root)
    status = security.security_status(root, cfg, use_cache=False)
    external = llm_mod.is_external_provider(cfg)
    mode = security.outbound_mode(cfg)
    out = {
        **status,
        "ok": True,
        "external_provider": external,
        "workspace_findings": status.get("findings", []),
        "findings": [finding.to_dict() for finding in prompt],
        "prompt_findings": [finding.to_dict() for finding in prompt],
        "needs_confirmation": bool(prompt) and external and mode == "warn",
    }
    return 200, out


@post("/api/security/ack")
def _security_ack(q, body):
    """Persist SHA-256 fingerprints only; the API never sees a raw secret."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    cfg = _security_cfg()
    values = body.get("fingerprints") or []
    if not isinstance(values, list):
        values = [values]
    if body.get("all"):
        status = security.security_status(root, cfg, use_cache=False)
        values = values + [f["fingerprint"] for f in status.get("findings", [])]
    acknowledged = security.acknowledge_findings(root, values)
    security.clear_security_cache(root)
    return 200, {
        "ok": True,
        "acknowledged": sorted(acknowledged),
        **security.security_status(root, cfg, use_cache=False),
    }


@post("/api/security/gitignore")
def _security_gitignore(q, body):
    """Append the missing `.env` patterns to the workspace `.gitignore`."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    patterns = body.get("patterns")
    if not isinstance(patterns, list) or not patterns:
        patterns = [".env", ".env.*"]
    added = security.ensure_gitignore_entries(root, patterns)
    security.clear_security_cache(root)
    cfg = _security_cfg()
    return 200, {
        "ok": True,
        "added": added,
        **security.security_status(root, cfg, use_cache=False),
    }


@get("/api/mcp/tools")
def _mcp_tools(q, body=None):
    """The named-MCP-server tool inventory for the GUI: every listed tool
    with its input schema and trust flag. A down server lists nothing (5s
    budget each); the `servers` key still names what is configured."""
    from .. import mcp
    cfg = _how_config()
    servers = mcp.named_servers(cfg)
    tools = mcp.list_mcp_tools(cfg)
    return 200, {"enabled": bool(getattr(cfg, "enable_mcp", True)),
                 "servers": sorted(servers),
                 "trusted": {n: bool(s.get("trusted"))
                             for n, s in servers.items()},
                 "tools": tools}


def _how_config():
    """The live config, or a harmless default when no project is open."""
    from .. import config as config_mod
    with STATE.lock:
        root, cfg = STATE.root, STATE.cfg
    if cfg is not None:
        return cfg
    if root is None:
        return STATE.global_config()
    try:
        return config_mod.load(root=root,
                               require_hardware=False, warn_budgets=False)
    except ConfigError:
        return config_mod.Config()


def _how_reply(query: str, use_model: bool):
    """Shared GET/POST implementation for the How / Help tab."""
    from .. import how as how_mod
    query = " ".join(str(query or "").split())
    if not query:
        return 400, {"ok": False, "detail": "Ask a question first."}
    try:
        return 200, how_mod.ask_how_ephemeral(
            query, cfg=_how_config(), use_model=use_model)
    except how_mod.HowError as e:
        return 400, {"ok": False, "detail": str(e)}


@get("/api/how")
def _how_get(q, body=None):
    raw = q.get("use_model", ["0"])[0].lower()
    return _how_reply(q.get("q", [""])[0],
                      raw in ("1", "true", "yes", "on"))


@post("/api/how")
def _how_post(q, body):
    raw = body.get("use_model", False)
    if isinstance(raw, str):
        use_model = raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        use_model = bool(raw)
    return _how_reply(str(body.get("query", "")), use_model)


@post("/api/btw")
def _btw_post(q, body):
    """`POST /api/btw` `{"question": ...}`: one ephemeral side question.

    The transcript is copied under STATE.lock and the lock is released before
    the model call. Nothing is appended to STATE.messages, the thread store or
    a job: the answer lives only in the page that asked."""
    from .. import btw as btw_mod
    question = str(body.get("question") or "").strip()
    if not question:
        return 400, {"ok": False, "detail": "Ask a side question first."}
    with STATE.lock:
        root = STATE.root
        cfg = STATE.cfg
        snapshot = [{"role": str(m.get("role") or ""),
                     "content": str(m.get("text") or "")}
                    for m in jobs.model_transcript_snapshot(STATE.messages)]
    if cfg is None:
        cfg = STATE.global_config()
    ans = btw_mod.ask_btw(root, cfg, question, transcript_snapshot=snapshot)
    return 200, {"ok": ans.ok, "question": ans.question, "answer": ans.answer,
                 "model": ans.model, "elapsed_s": ans.elapsed_s,
                 "error": ans.error}


# --- named MCP servers ---------------------------------------------------------

@get("/api/mcp/servers")
def _mcp_servers(q, body=None):
    """Every configured [mcp_servers.<name>] entry plus its live tools."""
    return 200, {"ok": True, **settings_api.mcp_servers_payload()}


@post("/api/mcp/servers")
def _mcp_server_save(q, body):
    try:
        return 200, {"ok": True, **settings_api.save_mcp_server(body)}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/mcp/servers/delete")
def _mcp_server_delete(q, body):
    try:
        return 200, {"ok": True, **settings_api.delete_mcp_server(body)}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/mcp/servers/test")
def _mcp_server_test(q, body):
    try:
        result = settings_api.test_mcp_server(body)
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, {"ok": True, **result}


@post("/api/peek")
def _peek(q, body):
    """Profile names for a folder, without opening it: reads the config files
    only (no model-server contact, no warnings printed)."""
    from .. import config as config_mod
    p = Path(str(body.get("path", ""))).expanduser()
    if not p.is_dir():
        return 200, {"ok": False, "detail": f"not a directory: {p}"}
    try:
        cfg = config_mod.load(root=p.resolve(), require_hardware=False,
                              warn_budgets=False, use_env=False)
    except ConfigError as e:
        return 200, {"ok": False, "detail": str(e)}
    return 200, {"ok": True, "profiles": sorted(cfg.profiles),
                 "default": cfg.default_profile}


@post("/api/project")
def _project(q, body):
    path, profile = str(body.get("path", "")), str(body.get("profile", ""))
    if not path.strip():
        return 400, {"ok": False, "detail": "Enter a project path."}
    return _busy_reply(jobs.spawn(
        "project", "opening project",
        lambda job: jobs.open_project(path, profile)))


# --- project reset, memory, background servers and on-demand checks ------------

def _project_root():
    with STATE.lock:
        return STATE.root


def _effective_root() -> Path:
    """The workspace a route should act on: the open project, or the
    persistent per-user scratchpad when no project is open.

    Session history, memory, background servers and cleanup all need a
    directory to write to. Refusing them with "Open a project first" left the
    GUI's own buttons dead before the user opened anything, even though Ask
    already runs there. The scratchpad is created on demand and shared across
    reloads, so a project-less chat keeps its memory, threads and state."""
    root = _project_root()
    return root if root is not None else STATE.scratchpad_path()


@post("/api/project/reset")
def _project_reset(q, body):
    """Wipe this workspace's `.pedacito/` state exactly like `pedacito reset`:
    running background servers are stopped first, code and `.pedacito.toml`
    are untouched, and `reindex` rebuilds the index afterwards as a job.
    The auto-plan file (PLAN.md) is removed too -- a fresh start must not
    inherit the old checklist. Source files are never touched.

    With no project open this resets the scratchpad instead of refusing."""
    from .. import processes
    with STATE.lock:
        project_open = STATE.root is not None
    root = _effective_root()
    with STATE.lock:
        busy = STATE.job is not None and STATE.job.active
    if busy:
        return 409, {"ok": False, "detail": "A job is running. Stop it before "
                                            "resetting the project state."}
    dry_run = bool(body.get("dry_run"))
    keep_memory = bool(body.get("keep_memory"))
    keep_config = bool(body.get("keep_config"))
    if not dry_run:
        ok, reason = workspace.check_maintenance_safe(
            root, action="reset", force=bool(body.get("force")))
        if not ok:
            return 409, {"ok": False, "detail": reason}
    running = [str(r.get("name")) for r in processes.list_procs(root)
               if r.get("status") == "running"]
    stopped: list[str] = []
    lock_held = False
    if not dry_run:
        try:
            workspace.acquire_lock(root)
            lock_held = True
        except workspace.ProjectBusy as e:
            return 409, {"ok": False, "detail": str(e)}
    try:
        if not dry_run:
            for name in running:
                try:
                    processes.stop(root, name)
                    stopped.append(name)
                except Exception:
                    pass
        try:
            plan = workspace.reset(root, keep_memory=keep_memory,
                                   keep_config=keep_config, dry_run=dry_run)
        except OSError as e:
            return 400, {"ok": False, "detail": str(e)}
        # The auto-plan checklist rides with the session state: a reset
        # that left PLAN.md behind would resume the old plan on the next
        # auto run. Only a regular file directly named by the setting is
        # removed -- never a symlink or an escaping path.
        plan_name = str(getattr(STATE.cfg, "auto_plan_file", "") or "PLAN.md")
        plan_name = plan_name.replace("\\", "/").strip()
        while plan_name.startswith("./"):
            plan_name = plan_name[2:]
        plan_path = root / plan_name
        plan_removed = False
        if (plan_name and not Path(plan_name).is_absolute()
                and ".." not in plan_name.split("/")
                and plan_path.is_file() and not plan_path.is_symlink()):
            if dry_run:
                plan_removed = True
            else:
                try:
                    plan_path.unlink()
                    plan_removed = True
                except OSError:
                    pass
    finally:
        if lock_held:
            workspace.release_lock(root)
    out = {"ok": True, "dry_run": dry_run, "path": str(plan.get("path", "")),
           "removed": list(plan.get("removed") or []),
           "kept": list(plan.get("kept") or []),
           "files": int(plan.get("files") or 0),
           "bytes": int(plan.get("bytes") or 0),
           "running": running, "stopped": stopped,
           "plan_file": plan_name, "plan_removed": plan_removed}
    cleared = ["session history"]
    if not keep_memory:
        cleared.append("memory")
    if plan_removed:
        cleared.append(plan_name)
    joined = (", ".join(cleared[:-1]) + ", and " + cleared[-1]
              if len(cleared) > 2 else " and ".join(cleared))
    out["summary"] = (("Would clear" if dry_run else "Cleared")
                      + f" {joined} — ready for a fresh start.")
    if dry_run:
        out["would_stop"] = running
        return 200, out
    with STATE.lock:
        STATE.idx = None
        STATE.agent = None
        STATE.plan_path = None
        STATE.last_backup_dir = None
    STATE.apply_index(None)
    STATE.reset_threads()
    out["reindex_started"] = False
    # A scratchpad has no project index to rebuild; `build_index` would refuse
    # the job anyway because STATE.root is still None.
    if body.get("reindex") and project_open:
        job = jobs.spawn("index", "rebuilding index after reset",
                         lambda j: jobs.build_index(j, True))
        out["reindex_started"] = job is not None
        if job is not None:
            out["job"] = job.id
    return 200, out


def _memory_payload(root) -> dict:
    from .. import memory
    entries = [{"scope": sc, "category": cat, "text": text}
               for sc, cat, text in memory.entries(root)]
    return {
        "ok": True,
        "entries": entries,
        "facts": memory.load_micro_facts(root),
        "lessons": memory.load_anti_patterns(root, prune=False),
        "promoted": memory.load_promoted_lessons(root),
        "retired": memory.load_retired_lessons(root),
        "project_file": str(memory.project_file(root)),
    }


@get("/api/memory")
def _memory_get(q, body=None):
    return 200, _memory_payload(_effective_root())


@post("/api/memory")
def _memory_post(q, body):
    from .. import memory
    root = _effective_root()
    action = str(body.get("action") or "add").strip().lower()
    out: dict = {"ok": True}
    if action == "add":
        stored, msg = memory.remember(
            root, str(body.get("text") or ""),
            category=str(body.get("category") or ""),
            scope=str(body.get("scope") or "project"))
        out.update(stored=stored, detail=msg)
        if not stored:
            out["ok"] = False
    elif action == "forget":
        needle = str(body.get("text") or body.get("needle") or "").strip()
        if not needle:
            return 400, {"ok": False, "detail": "Say which fact to forget."}
        out["forgot"] = memory.forget(root, needle,
                                      scope=str(body.get("scope")
                                                or "project"))
    elif action in ("forget_lesson", "delete_lesson"):
        lesson_id = str(body.get("id") or body.get("lesson_id") or "").strip()
        if not lesson_id:
            return 400, {"ok": False, "detail": "Name the lesson to delete."}
        out["forgot"] = memory.forget_lesson(root, lesson_id)
    else:
        return 400, {"ok": False, "detail": f"unknown memory action {action!r}"}
    ok = bool(out.get("ok", True))
    out.update(_memory_payload(root))
    out["ok"] = ok
    return 200, out


# --- skills library & creator -------------------------------------------------

def _skills_payload(root, task: str = "") -> dict:
    from .. import skills
    out: dict = {"ok": True, "skills": skills.list_skills(root)}
    if task.strip():
        out["matches"] = [
            {"name": r["name"], "score": r["score"]}
            for r in skills.select_skills(root, task)]
    return out


@get("/api/skills")
def _skills_get(q, body=None):
    """Every skill (bundled / user / project) with its scope badge; an
    optional `task` query previews which checklists select_skills injects.

    With no project open this reads the built-in library plus the user's
    global folder (and any skill saved into the scratchpad project)."""
    task = (q.get("task") or [""])[0]
    return 200, _skills_payload(_effective_root(), str(task or ""))


@post("/api/skills")
def _skills_save(q, body):
    """Save a custom skill: {name, description, triggers, body, scope}.

    `scope` is "project" or "user"/"global". With no project open the default
    is the user's global library; an explicit project scope saves into the
    scratchpad project instead of refusing."""
    from .. import skills
    root = _project_root()
    raw_scope = str(body.get("scope") or "").strip().lower()
    if not raw_scope:
        scope = "project" if root is not None else "user"
    elif raw_scope in ("user", "global"):
        scope = "user"
    elif raw_scope == "project":
        scope = "project"
    else:
        return 400, {"ok": False, "detail": f"unknown scope {raw_scope!r}"}
    target_root = _effective_root() if scope == "project" else root
    triggers = body.get("triggers") or []
    if isinstance(triggers, str):
        triggers = [t.strip() for t in triggers.split(",") if t.strip()]
    try:
        path = skills.save_skill(
            target_root, name=str(body.get("name") or ""),
            description=str(body.get("description") or ""),
            triggers=[str(t) for t in triggers],
            body=str(body.get("body") or ""), scope=scope)
    except ValueError as e:
        return 400, {"ok": False, "detail": str(e)}
    out = _skills_payload(_effective_root())
    out.update(saved=str(path), scope=scope)
    return 200, out


@post("/api/skills/draft")
def _skills_draft(q, body):
    """Auto-draft a skill from one sentence with the active model. Returns
    the draft for the form; saving stays an explicit second step."""
    from .. import skills
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        return 400, {"ok": False, "detail": "Describe what the skill should "
                                            "teach first."}
    with STATE.lock:
        cfg, client, profile = STATE.cfg, STATE.client, STATE.profile_request
    if client is None:
        # Project-less GUI: draft on the profile selected in the topbar.
        from .. import config as config_mod
        from ..llm import LLMClient
        try:
            cfg = config_mod.load(root=None, profile=profile or None,
                                  require_hardware=False, warn_budgets=False,
                                  upgrade_user_config=False)
            client = LLMClient(cfg)
        except (ConfigError, OSError, ValueError) as e:
            return 400, {"ok": False,
                         "detail": f"No model configured for drafting: {e}"}
    try:
        draft = skills.draft_skill_with_llm(client, prompt)
    except Exception as e:
        return 200, {"ok": False, "detail": f"draft failed: {e}"}
    return 200, {"ok": True, "draft": draft}


@post("/api/skills/delete")
def _skills_delete(q, body):
    """Delete a custom skill (built-ins are immutable). A project-scope
    delete falls back to the scratchpad when no project is open."""
    from .. import skills
    root = _project_root()
    name = str(body.get("name") or "")
    raw_scope = str(body.get("scope") or "").strip().lower()
    if not raw_scope:
        scope = "project" if root is not None else "user"
    elif raw_scope in ("user", "global"):
        scope = "user"
    elif raw_scope == "project":
        scope = "project"
    else:
        return 400, {"ok": False, "detail": f"unknown scope {raw_scope!r}"}
    target_root = _effective_root() if scope == "project" else root
    try:
        deleted = skills.delete_skill(target_root, name, scope=scope)
    except ValueError as e:
        return 400, {"ok": False, "detail": str(e)}
    if not deleted:
        detail = (f"'{name}' is a built-in skill and cannot be deleted."
                  if name.strip().lower() in skills.BUILTIN_SKILLS
                  else f"No {scope} skill named '{name}' to delete.")
        return 400, {"ok": False, "detail": detail}
    out = _skills_payload(_effective_root())
    out["deleted"] = name
    return 200, out


# --- session consolidation ------------------------------------------------------

@post("/api/session/consolidate")
def _session_consolidate(q, body):
    """Compact the live chat transcript into a structured handoff checkpoint
    (.pedacito/consolidated_session.md), then reset the transcript to that
    handoff alone so the next turn starts small. The Context Meter follows
    immediately via the client's last-call token numbers."""
    from .. import memory
    with STATE.lock:
        cfg, client = STATE.cfg, STATE.client
        job = STATE.job if STATE.job is not None and STATE.job.active else None
    root = _effective_root()
    if job is not None:
        return 409, {"ok": False,
                     "detail": "A job is running. Stop it before "
                               "consolidating the session."}
    msgs = [m for m in jobs.model_transcript_snapshot(
        STATE.messages_snapshot())
            if m.get("role") in ("user", "assistant", "receipt",
                                 "system", "diff", "activity", "error")
            and (m.get("text") or m.get("results") or m.get("files"))]
    try:
        res = memory.consolidate_session(root, cfg, msgs or None)
    except OSError as e:
        return 400, {"ok": False, "detail": f"consolidate failed: {e}"}
    # Reset the live buffer to the handoff: one visible system card replaces
    # the compacted transcript (the thread file keeps the full history until
    # this save, so nothing is lost that wasn't distilled).
    STATE.clear_messages()
    STATE.add_message("system", res["summary"], kind="handoff",
                      consolidated=True)
    if client is not None:
        try:
            client.last_prompt_tokens = int(res["after_tokens"])
        except (AttributeError, TypeError, ValueError):
            pass
    STATE.bus.publish("status")
    return 200, {"ok": True, **res, "status": STATE.status()}


@get("/api/procs")
def _procs_get(q, body=None):
    from .. import processes
    root = _effective_root()
    return 200, {"ok": True, "processes": processes.list_procs(root)}


@post("/api/procs")
def _procs_post(q, body):
    from .. import processes
    root = _effective_root()
    action = str(body.get("action") or "list").strip().lower()
    if action == "start":
        command = body.get("command") or ""
        with STATE.lock:
            cfg = STATE.cfg
        try:
            rec = processes.start(
                root, command, name=str(body.get("name") or ""), cfg=cfg,
                wait=float(getattr(cfg, "serve_wait", 3.0) or 3.0))
        except (OSError, ValueError) as e:
            return 400, {"ok": False, "detail": str(e)}
        return 200, {"ok": True, "process": rec,
                     "processes": processes.list_procs(root)}
    if action == "stop":
        name = str(body.get("name") or "").strip()
        if not name:
            return 400, {"ok": False, "detail": "Name the process to stop."}
        detail = processes.stop(root, name)
        return 200, {"ok": not detail.startswith("ERROR"), "detail": detail,
                     "processes": processes.list_procs(root)}
    if action == "logs":
        name = str(body.get("name") or "").strip()
        if not name:
            return 400, {"ok": False, "detail": "Name the process for logs."}
        try:
            tail = int(body.get("tail") or 4000)
        except (TypeError, ValueError):
            tail = 4000
        return 200, {"ok": True, "name": name,
                     "logs": processes.logs(root, name, tail=tail)}
    if action == "list":
        return 200, {"ok": True, "processes": processes.list_procs(root)}
    return 400, {"ok": False, "detail": f"unknown procs action {action!r}"}


# --- model-server lifecycle and hardware ------------------------------------

def _servers_config():
    """The config the server manager should inspect: the open project's live
    config, else the user's global selection (never a hardware probe)."""
    with STATE.lock:
        cfg = STATE.cfg
    return cfg if cfg is not None else STATE.global_config()


def _profile_availability(config, states) -> dict:
    """Profile name -> available|unavailable|offline|unknown.

    Pure bookkeeping over the server states the caller just fetched: this
    adds no probe and never contacts a hosted endpoint. A profile is matched
    to a state by its normalized effective base_url; a hosted (non-local)
    profile is always "unknown", as is a local profile whose URL is not a
    configured server or whose server returned no model list. Only a positive
    answer with a non-empty list that lacks the model becomes "unavailable" --
    the state the GUI disables and the switch guard refuses.
    """
    from .. import servers
    out: dict[str, str] = {}
    if config is None:
        return out
    by_url: dict[str, dict] = {}
    for state in states or []:
        if not isinstance(state, dict):
            continue
        url = servers.normalize_url(str(state.get("base_url") or ""))
        if not url:
            continue
        # Duplicate spellings are already deduped by configured_local_servers;
        # if a caller hands us both, an online row wins over an offline one.
        if url not in by_url or (state.get("online")
                                 and not by_url[url].get("online")):
            by_url[url] = state
    for name, body in (getattr(config, "profiles", None) or {}).items():
        body = body if isinstance(body, dict) else {}
        base = str(body.get("base_url")
                   or getattr(config, "base_url", "") or "")
        if not base or not servers.is_local_url(base):
            out[str(name)] = "unknown"
            continue
        model = str(body.get("model")
                    or getattr(config, "model", "") or "").strip()
        state = by_url.get(servers.normalize_url(base))
        if state is None:
            out[str(name)] = "unknown"
        elif not state.get("online"):
            out[str(name)] = "offline"
        else:
            models = state.get("models")
            if not isinstance(models, (list, tuple, set)):
                models = []
            if not model or not models:
                out[str(name)] = "unknown"
            elif model in [str(m) for m in models]:
                out[str(name)] = "available"
            else:
                out[str(name)] = "unavailable"
    return out


def _server_payload(config, memory=None, fresh_memory=False) -> dict:
    from .. import profiler
    from .. import servers
    # snapshot() is a superset of get_hardware_memory(): same RAM/VRAM shape,
    # plus nvidia-smi / vm_stat / winapi numbers and a source per number.
    # That is what fills the NVIDIA and macOS/Windows live telemetry bar.
    if fresh_memory:
        # Post-action telemetry (load/unload/pin): the burst memo may still
        # hold the pre-action reading, so drop it and measure again.
        profiler.clear_snapshot_cache()
    snap = (memory if memory is not None
            else profiler.snapshot(use_cache=not fresh_memory))
    out = servers.server_summary(config, memory=snap)
    out["memory"] = snap
    out["hardware"] = snap
    out["vram"] = snap["vram"]
    out["ram"] = snap["ram"]
    out["badge"] = out.get("hardware_label") or servers.memory_badge(snap)
    out["hardware_label"] = servers.hardware_label(
        snap, out.get("servers") or [])
    out["remote_hardware_unknown"] = (
        out["hardware_label"] != servers.memory_badge(snap))
    out["snapshot"] = snap
    # Availability rides this existing poll: no extra interval, no extra
    # network call, and hosted endpoints are classified before any matching.
    availability = _profile_availability(config, out.get("servers") or [])
    out["profile_availability"] = availability
    with STATE.lock:
        STATE.profile_availability = dict(availability)
    return out


@get("/api/servers")
def _servers_get(q, body=None):
    """Live VRAM/RAM plus every configured local server's online state and
    resident model(s). Never errors when a server is asleep."""
    try:
        return 200, _server_payload(_servers_config())
    except Exception as e:
        from .. import profiler
        return 200, {"ok": False, "detail": f"{type(e).__name__}: {e}",
                     "memory": profiler.snapshot(),
                     "servers": []}


@get("/api/hardware")
def _hardware_get(q, body=None):
    """Live RAM/VRAM only: a fresh profiler snapshot, no server probes.

    The topbar chip polls this every few seconds, so it must never contact a
    model server -- a sleeping or loading one would stall the numbers behind
    sequential HTTP probes. `use_cache=False` bypasses the snapshot TTL memo
    so each answer reflects the memory right now."""
    from .. import profiler, servers
    snap = profiler.snapshot(use_cache=False)
    return 200, {"ok": True, "memory": snap, "hardware": snap,
                 "vram": snap["vram"], "ram": snap["ram"],
                 "badge": servers.memory_badge(snap)}


def _server_target(body):
    return (body.get("server") or body.get("name")
            or body.get("profile") or body.get("base_url") or "")


@post("/api/servers/load")
def _servers_load(q, body):
    """Load a model on one configured local server and return fresh
    hardware + server telemetry."""
    from .. import servers
    config = _servers_config()
    target = _server_target(body)
    model = str(body.get("model") or "").strip()
    evict_others = bool(body.get("evict_others", True))
    kind = str(body.get("kind") or "").strip()
    result = servers.load_server_model(
        target, model, config, evict_others=evict_others, kind=kind)
    payload = _server_payload(config, fresh_memory=True)
    payload.update(result)
    return (200 if result.get("ok") else 502), payload


@post("/api/servers/unload")
def _servers_unload(q, body):
    """Unload a model (or every resident model) from one server, or from all
    local servers when no target is named. Returns updated telemetry."""
    from .. import servers
    config = _servers_config()
    target = _server_target(body)
    model = str(body.get("model") or "").strip()
    kind = str(body.get("kind") or "").strip()
    if target:
        result = servers.unload_server_model(target, model, config, kind=kind)
        results = [result]
    else:
        results = servers.unload_all_local_servers(config)
        result = {"ok": all(r.get("ok") for r in results),
                  "action": "unload", "server": "all",
                  "detail": f"{sum(1 for r in results if r.get('ok'))} of "
                            f"{len(results)} server(s) acknowledged"}
    payload = _server_payload(config, fresh_memory=True)
    payload.update(result)
    payload["results"] = results
    return (200 if result.get("ok") or not results else 502), payload


@post("/api/servers/pin")
def _servers_pin(q, body):
    """Pin or unpin a loaded Lemonade model and return fresh telemetry."""
    from .. import servers
    config = _servers_config()
    target = _server_target(body)
    model = str(body.get("model") or "").strip()
    pinned = bool(body.get("pinned", True))
    kind = str(body.get("kind") or "").strip()
    result = servers.pin_server_model(target, model, pinned, config, kind=kind)
    payload = _server_payload(config, fresh_memory=True)
    payload.update(result)
    return (200 if result.get("ok") else 502), payload


@post("/api/servers/auto-evict")
def _servers_auto_evict(q, body):
    """Toggle the auto-unload-other-servers handshake and apply it live."""
    enabled = bool(body.get("enabled", body.get("auto_evict_servers", True)))
    with STATE.lock:
        cfg = STATE.cfg
        if cfg is not None:
            cfg.auto_evict_servers = enabled
    try:
        settings_api.apply_changes("user", None,
                                   {"auto_evict_servers": enabled}, [])
    except ConfigError:
        pass
    return 200, {"ok": True, "auto_evict_servers": enabled}


@post("/api/effort")
def _effort(q, body):
    """Set reasoning_effort for the live run and persist it as a user setting.

    Local-MoE and reasoning-capable hosted models both read the key; the
    transport omits it for "default" and for models without the control."""
    from .. import config as config_mod
    level = str(body.get("level",
                         body.get("reasoning_effort", "default"))).strip().lower()
    if level not in ("default", "off", "minimal", "low", "medium", "high", "max"):
        return 400, {"ok": False,
                     "detail": "reasoning effort must be default, off, minimal, "
                               "low, medium, high or max"}
    with STATE.lock:
        cfg = STATE.cfg
        if cfg is not None:
            if level != "default":
                from ..llm.client import resolve_effective_effort
                level = resolve_effective_effort(cfg, cli_effort=level)
            cfg.reasoning_effort = level
            cfg.sources["reasoning_effort"] = "GUI Effort selector"
    try:
        settings_api.apply_changes("user", None,
                                   {"reasoning_effort": level}, [])
    except ConfigError:
        # A scratchpad/no-config session still gets the live switch; the
        # setting is persisted as soon as a config file exists.
        pass
    return 200, {"ok": True, "reasoning_effort": level,
                 "model_class": (config_mod.capability_profile(cfg)
                                 if cfg is not None else "")}


@post("/api/project/check")
def _project_check(q, body):
    """Run one on-demand project check: diagnose, webcheck or domcheck."""
    from .. import domcheck, diagnostics, webcheck
    root = _project_root()
    if root is None:
        return 409, {"ok": False, "detail": "Open a project first."}
    kind = str(body.get("kind") or "").strip().lower()
    with STATE.lock:
        cfg = STATE.cfg
    cfg = cfg if cfg is not None else _how_config()
    if kind == "diagnose":
        passed, report = diagnostics.run(root, cfg)
        return 200, {"ok": True, "kind": kind, "passed": bool(passed),
                     "report": report, "findings": []}
    if kind == "webcheck":
        files = body.get("files")
        found = webcheck.run(root, files=list(files)
                             if isinstance(files, list) and files else None)
        rows = [{"rel": f.rel, "line": f.line, "message": f.message,
                 "peer": f.peer} for f in found[:500]]
        report = "\n".join(str(f) for f in found[:500])
        if len(found) > 500:
            report += f"\n[... {len(found) - 500} more finding(s)]"
        if not report:
            report = ("no web contract problems found (looked at every "
                      ".html/.js outside node_modules and friends)")
        return 200, {"ok": True, "kind": kind, "passed": not found,
                     "report": report, "findings": rows,
                     "count": len(found)}
    if kind == "domcheck":
        entry = str(body.get("entry") or getattr(cfg, "dom_entry", "") or "")
        try:
            timeout = int(body.get("timeout")
                          or getattr(cfg, "dom_timeout", 45) or 45)
        except (TypeError, ValueError):
            timeout = 45
        res = domcheck.check(root, entry=entry, timeout=timeout)
        rows = [{"kind": f.kind, "severity": f.severity,
                 "message": f.message} for f in res.findings]
        report = (res.error
                  or "\n".join(str(f) for f in res.findings)
                  or "no DOM problems found (page loaded cleanly)")
        return 200, {"ok": True, "kind": kind, "passed": bool(res.ok),
                     "entry": res.entry, "error": res.error,
                     "report": report, "findings": rows}
    return 400, {"ok": False, "detail":
                 "kind must be diagnose, webcheck or domcheck"}


@post("/api/project/prune")
def _project_prune(q, body):
    """Retention for sessions, backups, events and log.txt.

    With no project open this prunes the scratchpad workspace."""
    root = _effective_root()
    with STATE.lock:
        cfg = STATE.cfg
    cfg = cfg if cfg is not None else _how_config()

    def _int(key, fallback):
        raw = body.get(key)
        if raw in (None, ""):
            return int(getattr(cfg, key, fallback) or 0)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ConfigError(f"{key} must be a whole number")
        if value < 0:
            raise ConfigError(f"{key} must be zero or greater")
        return value

    keep_sessions = _int("keep_sessions", 0)
    keep_backups = _int("keep_backups", 0)
    dry_run = bool(body.get("dry_run"))
    if not dry_run:
        ok, reason = workspace.check_maintenance_safe(
            root, action="prune", force=bool(body.get("force")))
        if not ok:
            return 409, {"ok": False, "detail": reason}
    removed = workspace.prune(
        root, keep_sessions, keep_backups,
        int(getattr(cfg, "keep_events", 20) or 0),
        int(getattr(cfg, "log_max_bytes", 2_000_000) or 0),
        dry_run=dry_run)
    verb = "would remove" if dry_run else "removed"
    return 200, {
        "ok": True, "dry_run": dry_run, "removed": removed,
        "keep_sessions": keep_sessions, "keep_backups": keep_backups,
        "summary": (f"{verb}: {removed['sessions']} session(s), "
                    f"{removed['backups']} backup snapshot(s), "
                    f"{removed['events']} event file(s), "
                    f"{removed['log_bytes']:,} byte(s) of log.txt"),
    }


def _profile_switch_refusal(cfg, name: str):
    """409 when the cached /api/servers map proved this profile's model gone.

    Only "unavailable" is refused. "unknown" (no cache, hosted profile, an
    unconfigured URL or an empty model list) and "offline" fail open, so a
    sleeping server or a not-yet-polled page can never lock the picker."""
    if not name or cfg is None:
        return None
    with STATE.lock:
        state = (STATE.profile_availability or {}).get(name)
    if state != "unavailable":
        return None
    from .. import servers
    body = (cfg.profiles or {}).get(name) or {}
    body = body if isinstance(body, dict) else {}
    model = str(body.get("model") or getattr(cfg, "model", "") or "")
    base = str(body.get("base_url") or getattr(cfg, "base_url", "") or "")
    server = base or "its server"
    if base:
        try:
            for candidate in servers.configured_local_servers(cfg):
                if servers.normalize_url(
                        candidate.get("base_url") or "") == \
                        servers.normalize_url(base):
                    server = str(candidate.get("name") or base)
                    break
        except Exception:
            pass
    return 409, {"ok": False, "detail": (
        f"model {model or '(none)'} is not available on {server} \u2014 "
        "it may have been deleted; update the profile in Settings")}


@post("/api/profile")
def _profile_switch(q, body):
    """Switch the active model profile.

    With a project open this re-opens it on the chosen profile. With no
    project it still switches the global selection (and accepts the two
    topbar toggles), so the user can pick a model before opening or creating
    anything."""
    name = str(body.get("profile", "")).strip()
    toggles = {k: body[k] for k in ("auto_route_specialties",
                                    "disable_thinking") if k in body}
    with STATE.lock:
        root = STATE.root
        cfg = STATE.cfg
    if root is None:
        try:
            cfg = STATE.global_config()
            known = sorted(cfg.profiles or {})
        except Exception:
            known = []
        if name and known and name not in known:
            return 400, {"ok": False, "detail": f"no profile named {name!r}"}
        refusal = _profile_switch_refusal(cfg, name)
        if refusal:
            return refusal
        if toggles:
            try:
                settings_api.apply_changes("user", None, toggles, [])
            except ConfigError as e:
                return 400, {"ok": False, "detail": str(e)}
        if "profile" in body:
            STATE.set_profile(name)
        cfg = STATE.global_config()
        return 200, {"ok": True, "profile": cfg.active_profile,
                     "model": cfg.model,
                     "profiles": sorted(cfg.profiles or {}),
                     "auto_route_specialties": bool(
                         cfg.auto_route_specialties),
                     "disable_thinking": bool(cfg.disable_thinking)}
    known = sorted(cfg.profiles) if cfg else []
    if name and known and name not in known:
        return 400, {"ok": False, "detail": f"no profile named {name!r}"}
    refusal = _profile_switch_refusal(cfg, name)
    if refusal:
        return refusal
    if toggles:
        try:
            settings_api.apply_changes("user", None, toggles, [])
        except ConfigError as e:
            return 400, {"ok": False, "detail": str(e)}
    # SYNCHRONOUS: swap config/client/index wiring in place. This route must
    # never claim the single job slot -- a profile switch is not a task run,
    # and a background "project" job made the Run button show Stop.
    return 200, jobs.switch_profile(name)


@post("/api/index")
def _index(q, body):
    summarise = bool(body.get("summarise", True))
    # A workspace with 0 indexable files is indexed synchronously: a valid
    # empty index is written and the project marked indexed, answered 200 with
    # a clear status. The old background job died silently on the empty case
    # (SystemExit is not an Exception) and left the page stuck on "no index".
    empty = jobs.empty_workspace_index()
    if empty is not None:
        return 200, empty
    return _busy_reply(jobs.spawn(
        "index", "building index" + ("" if summarise else " (no summaries)"),
        lambda job: jobs.build_index(job, summarise)))


@post("/api/check_model")
def _check_model(q, body):
    return _busy_reply(jobs.spawn("check", "checking model", jobs.check_model))


def _split_attachments(body: dict) -> tuple[list[dict], list[dict]]:
    """Separate text attachments from image attachments and validate all images.

    Accepts image items inside `attachments` (with `kind == "image"`,
    `mime` starting with `"image/"`, or `data_b64`/`data_url`) as well as a
    top-level `images` list. Raises ValueError/OSError on invalid/oversize/excess
    images so the route can return HTTP 400.
    """
    from .. import imagegen as imagegen_mod

    text_items: list[dict] = []
    raw_images: list[dict] = []
    for item in body.get("attachments") or []:
        if not isinstance(item, dict):
            continue
        is_img = (
            item.get("kind") == "image"
            or str(item.get("mime") or "").lower().startswith("image/")
            or (bool(item.get("data_b64") or item.get("data_url"))
                and "text" not in item)
        )
        if is_img:
            raw_images.append(item)
        else:
            text_items.append(item)
    extra_images = body.get("images") or []
    if extra_images:
        if not isinstance(extra_images, list):
            raise ValueError("`images` must be a list.")
        raw_images.extend(extra_images)
    normalized = imagegen_mod.normalize_image_attachments(raw_images)
    # Preserve optional lightweight UI thumbnail (capped at 40 KB) on each item
    # for echo_submission without ever saving full raw base64 into history.
    for norm, raw in zip(normalized, raw_images):
        if isinstance(raw, dict):
            thumb = raw.get("thumb")
            if isinstance(thumb, str) and thumb.startswith("data:image/") and len(thumb) <= 40_000:
                norm["thumb"] = thumb
    return text_items, normalized


_CHAT_JOB_MODES = {"ask": "explain", "plan": "auto",
                   "task": "task", "auto": "auto"}


def _chat_config_root():
    """Live `(root, cfg)` for intent routing; no lock across model work."""
    with STATE.lock:
        root, cfg = STATE.root, STATE.cfg
    if cfg is None:
        cfg = _how_config()
    return root, cfg


def _resolve_chat_decision(prompt: str, mode: str):
    """Route one unified-chat prompt and return `(decision, previous_route)`."""
    from .. import intent_router
    root, cfg = _chat_config_root()
    with STATE.lock:
        previous = str(getattr(STATE, "last_resolved_route", "") or "")
    decision = intent_router.route_intent(
        prompt, root, cfg, pinned_mode=mode, previous_route=previous)
    return decision, previous


def _routed_body(body: dict, decision, previous_route: str) -> dict:
    """Map a unified route onto the legacy job mode and carry its metadata."""
    prompt = str(body.get("text") or body.get("prompt") or "")
    out = dict(body)
    out["mode"] = _CHAT_JOB_MODES[decision.resolved_route]
    out["text"] = prompt
    out["resolved_route"] = decision.resolved_route
    out["route_badge"] = decision.badge_label
    out["pinned_mode"] = decision.pinned_mode
    out["previous_route"] = previous_route
    out["escalation_required"] = bool(decision.escalation_required)
    if decision.resolved_route == "plan":
        out["plan_only"] = True
    return out


def _chat_route_payload(decision) -> dict:
    payload = decision.to_dict()
    payload["route_confidence"] = payload.pop("confidence")
    payload["route_reason"] = payload.pop("reason")
    return payload


@post("/api/run")
def _run(q, body):
    mode = str(body.get("mode", "") or "").strip().lower()
    if mode in ("auto-route", "plan"):
        prompt = str(body.get("text") or body.get("prompt") or "")
        decision, previous = _resolve_chat_decision(prompt, mode)
        body = _routed_body(body, decision, previous)
        mode = body["mode"]
    fns = {"task": (jobs.run_task, "running task"),
           "explain": (jobs.run_explain, "answering"),
           "auto": (jobs.run_auto, "running auto"),
           "new": (jobs.run_new, "creating project")}
    if mode not in fns:
        return 400, {"ok": False, "detail": f"unknown mode {mode!r}"}
    try:
        text_attachments, images = _split_attachments(body)
    except (ValueError, OSError) as exc:
        return 400, {"ok": False, "detail": str(exc)}
    fn, title = fns[mode]
    opts = {**body, "attachments": text_attachments, "images": images,
            "_echoed": True}
    if mode == "auto":
        # Auto applies by default (like `pedacito auto --apply`); only an
        # explicit "Plan only" request keeps it read-only.
        opts["plan_only"] = jobs.auto_plan_only(opts)
        opts["apply"] = not opts["plan_only"]
    echo_body = {**body, "attachments": text_attachments, "images": images}
    return _busy_reply(jobs.spawn(
        mode, title, lambda job: fn(job, opts),
        echo=lambda: jobs.echo_submission(mode, echo_body)))


# Named aliases for the Ask, Auto and New modes, for API clients that address
# the mode directly. Each accepts the same body as POST /api/run.
@post("/api/ask")
def _run_ask(q, body):
    return _run(q, {**body, "mode": "explain"})


@post("/api/auto")
def _run_auto(q, body):
    return _run(q, {**body, "mode": "auto"})


@post("/api/new")
def _run_new(q, body):
    return _run(q, {**body, "mode": "new"})


@post("/api/chat")
def _chat(q, body):
    """Unified composer endpoint (WP-8007).

    `{"prompt": str, "mode": "auto-route"|"ask"|"task"|"auto"|"plan",
    "session_id": optional}` -> the same payload as `POST /api/run` plus the
    resolved route metadata. Legacy `/api/ask`, `/api/auto`, `/api/run`,
    `/api/new` and `/api/how` keep their exact behaviour.
    """
    from .. import intent_router
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        return 400, {"ok": False, "detail": "Type a message first."}
    raw_mode = str(body.get("mode") or "").strip().lower()
    if raw_mode and raw_mode not in intent_router.UNIFIED_MODES:
        return 400, {"ok": False, "detail": f"unknown mode {raw_mode!r}"}
    decision, previous = _resolve_chat_decision(
        prompt, raw_mode or intent_router.normalize_mode(""))
    routed = _routed_body({**body, "text": prompt}, decision, previous)
    status, payload = _run(q, routed)
    if isinstance(payload, dict):
        payload = {**payload, **_chat_route_payload(decision)}
    return status, payload


@post("/api/mode-check")
def _mode_check(q, body):
    """Deterministic Task-vs-Auto suitability check for the composer.

    `{"text": ..., "mode": "auto"}` -> the classifier verdict
    (`recommended_mode`, `mismatch`, `reason`). Synchronous and zero-LLM:
    the GUI polls it (debounced) while the user types an Auto prompt, so it
    must never claim the job slot."""
    from .. import loop as loop_mod
    text = str(body.get("text") or "")
    mode = str(body.get("mode") or "auto")
    requested = "ask" if mode in ("ask", "task") else "auto"
    verdict = loop_mod.evaluate_mode_suitability(text, STATE.root, requested)
    return 200, {"ok": True, **verdict}


@post("/api/refactor/rename")
def _refactor_rename(q, body):
    """Deterministic symbol rename: AST/tokenize, zero model tokens.

    `{"old": ..., "new": ..., "file": ..., "apply": true|false}`. Without
    `apply` this is a preview: per-file diffs, nothing written. Applying
    snapshots each original first, so the Changes tab's Restore undoes it.
    Refuses while an agent run owns the workspace."""
    from .. import refactor as refactor_mod
    old = str(body.get("old") or "").strip()
    new = str(body.get("new") or "").strip()
    if not old or not new:
        return 400, {"ok": False, "detail": "Both `old` and `new` are required."}
    with STATE.lock:
        root = STATE.root
        busy = STATE.job is not None and STATE.job.active
    if root is None:
        return 409, {"ok": False, "detail": "Open a workspace first."}
    if busy:
        return 409, {"ok": False, "detail": "An agent run is active; stop it "
                       "before renaming."}
    scope = str(body.get("file") or "").strip() or None
    if scope is not None and _within(root, scope) is None:
        return 400, {"ok": False, "detail": f"`{scope}` escapes the workspace."}
    apply_it = bool(body.get("apply"))
    state = {"dir": None}

    def _snapshot(rel: str, path: Path):
        from .. import fileio
        if state["dir"] is None:
            state["dir"] = workspace.new_backup_dir(root, unique=True)
        fileio.backup_copy(path, state["dir"] / rel)
        return None

    lock_held = False
    if apply_it:
        try:
            workspace.acquire_lock(root)
            lock_held = True
        except workspace.ProjectBusy as e:
            return 409, {"ok": False, "detail": str(e)}
    try:
        res = refactor_mod.rename_symbol_across_project(
            root, old, new, scope_file=scope, dry_run=not apply_it,
            before_write=_snapshot if apply_it else None)
        if not res.get("ok"):
            return 400, res
        if state["dir"] is not None:
            res["backup"] = str(state["dir"].relative_to(root))
        if apply_it and res["files_modified"]:
            with STATE.lock:
                idx, cfg = STATE.idx, STATE.cfg
            if idx is not None:
                from ..index import reindex_file
                for rel in res["files_modified"]:
                    idx = reindex_file(idx, rel, cfg, save=False)
                with STATE.lock:
                    STATE.idx = idx
                    STATE.index_gen += 1
                STATE.apply_index(idx)
    finally:
        if lock_held:
            workspace.release_lock(root)
    return 200, res


@post("/api/stop")
def _stop(q, body):
    return 200, {"ok": jobs.stop_job()}


@post("/api/steer")
def _steer(q, body):
    text = str(body.get("text", "")).strip()
    job = STATE.job
    if not text or job is None or not job.active:
        return 409, {"ok": False, "detail": "Nothing is running."}
    if STATE.cfg is None or not STATE.cfg.allow_steering:
        return 409, {"ok": False, "detail": "allow_steering is off."}
    STATE.steer(text)
    return 200, {"ok": True}


@post("/api/answer")
def _answer(q, body):
    try:
        qid = int(body.get("qid") or 0)
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "qid must be an integer."}
    ok = STATE.answer_question(qid, str(body.get("text", "")))
    return (200, {"ok": True}) if ok else (409, {"ok": False,
                                                  "detail": "No open question."})


@post("/api/permission/decide")
def _permission_decide(q, body):
    """Answer a live permission request: decision is one of allow_once,
    allow_run, allow_always, allow_project, deny. Unblocks the parked worker
    thread. Accepts optional `session_id` (defaulting to the active GUI
    session) and enforces `(session_id, request_id)` matching."""
    pid = str(body.get("id") or body.get("request_id") or "")
    decision = str(body.get("decision") or "")
    session_id = str(
        body.get("session_id") or (q.get("session_id") or [""])[0] or ""
    ).strip()
    if decision not in ("allow_once", "allow_run", "allow_always",
                        "allow_project", "deny"):
        return 400, {"ok": False, "detail": f"unknown decision {decision!r}"}
    if session_id:
        target = REGISTRY.get(session_id, create=False)
        if target is None:
            return 409, {"ok": False, "detail": "session mismatch"}
        ok, detail = target.decide_permission(pid, decision, session_id=session_id)
    else:
        ok, detail = STATE.decide_permission(pid, decision)
    return (200 if ok else 409), {"ok": ok, "detail": detail}


@post("/api/review/decide")
def _decide(q, body):
    sid, _review_id = _review_params(q, body)
    raw_id = body.get("review_id") or body.get("id")
    is_queue_review = bool(
        _review_id
        or (isinstance(raw_id, str) and raw_id.startswith("rev_"))
        or (sid and raw_id in (None, "", 0)))
    files = body.get("files")
    raw_hunks = body.get("accepted_hunks")
    hunks = None
    if isinstance(raw_hunks, dict):
        hunks = {}
        for rel, ids in raw_hunks.items():
            if not isinstance(ids, list) or any(
                    not isinstance(i, int) or isinstance(i, bool)
                    for i in ids):
                return 400, {"ok": False, "detail":
                             "accepted_hunks must map file paths to lists "
                             "of hunk indices."}
            hunks[str(rel)] = ids
    if is_queue_review:
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, _review_id or str(raw_id or ""))
        if staged is None:
            return 404, {"ok": False, "detail": "unknown review"}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        ok, detail = queue.decide(
            staged.review_id, str(body.get("action", "")),
            files=list(files) if isinstance(files, list) else None,
            accepted_hunks=hunks)
        return (200 if ok else 409), {"ok": ok, "detail": detail}
    try:
        rid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "id must be an integer."}
    target = REGISTRY.get(sid, create=False) if sid else STATE
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    ok, detail = target.decide_review(
        rid, str(body.get("action", "")),
        list(files) if isinstance(files, list) else None,
        accepted_hunks=hunks)
    return (200 if ok else 409), {"ok": ok, "detail": detail}


@post("/api/review/rediff")
def _rediff(q, body):
    sid, rid = _review_params(q, body)
    if sid or rid:
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, rid)
        if staged is None:
            return 404, {"ok": False, "detail": "unknown review"}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        out = gui_core.staged_review_rediff(
            staged, str(body.get("rel", "")), str(body.get("text", "")))
        return (200, out) if out else (
            409, {"ok": False, "detail": "This file can't be edited."})
    try:
        rid_int = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "id must be an integer."}
    out = STATE.review_rediff(rid_int, str(body.get("rel", "")),
                              str(body.get("text", "")))
    return (200, out) if out else (409, {"ok": False,
                                         "detail": "This file can't be edited."})


@post("/api/restore")
def _restore(q, body):
    root = _effective_root()
    ok, reason = workspace.check_maintenance_safe(
        root, action="restore", force=bool(body.get("force")))
    if not ok:
        return 409, {"ok": False, "detail": reason}
    ok, detail = jobs.restore_snapshot(str(body.get("snapshot", "")))
    return (200 if ok else 400), {"ok": ok, "detail": detail}


# The Changes tab and scripts call this "undo"; it restores a backup snapshot
# (the newest when none is named), exactly like /api/restore.
POST_ROUTES["/api/undo"] = _restore


@post("/api/plan")
def _plan_save(q, body):
    job = STATE.job
    if job is not None and job.active:
        return 409, {"ok": False, "detail": "Wait for the running job first."}
    info = plan_payload()
    if not info["exists"]:
        return 404, {"ok": False, "detail": "There is no plan file yet."}
    with STATE.lock:
        path = STATE.plan_path or (STATE.root / STATE.cfg.auto_plan_file)
    Path(path).write_text(str(body.get("text", "")), encoding="utf-8")
    return 200, {"ok": True}


@post("/api/plan/revise")
def _plan_revise(q, body):
    from .. import plan as plan_mod
    from .. import workspace as workspace_mod
    with STATE.lock:
        root = STATE.root
        busy = STATE.job is not None and STATE.job.active
        old_path = STATE.plan_path
    if root is None:
        return 409, {"ok": False, "detail": _plan_message("no_project")}
    if busy:
        return 409, {"ok": False, "detail": _plan_message("busy")}
    text = str(body.get("text") or "")
    if len(text) > 1_000_000:
        return 413, {"ok": False, "detail": _plan_message("too_large")}
    old_text = ""
    if old_path is not None:
        try:
            old_text = Path(old_path).read_text(encoding="utf-8")
        except OSError:
            pass
    stamp = workspace_mod.stamp()
    rel = Path(".pedacito") / "plans" / f"{stamp}.md"
    suffix = 1
    while (root / rel).exists():
        rel = Path(".pedacito") / "plans" / f"{stamp}-{suffix}.md"
        suffix += 1
    try:
        path = security.resolve_safe_path(root, rel)
    except (security.SecurityError, OSError, ValueError) as exc:
        return 400, {"ok": False,
                     "detail": _plan_message("invalid_path", reason=exc)}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        return 500, {"ok": False,
                     "detail": _plan_message("save_failed", reason=exc)}
    with STATE.lock:
        STATE.plan_path = path
    return 200, {
        "ok": True, "path": path.relative_to(root).as_posix(),
        "diff": plan_mod.diff_plan_text(old_text, text),
        "plan": plan_payload(),
    }


@post("/api/plan/execute")
def _plan_execute(q, body):
    with STATE.lock:
        root, cfg, path = STATE.root, STATE.cfg, STATE.plan_path
        busy = STATE.job is not None and STATE.job.active
    if root is None or cfg is None:
        return 409, {"ok": False, "detail": _plan_message("no_project")}
    if busy:
        return 409, {"ok": False, "detail": _plan_message("busy")}
    info = plan_payload()
    if not info.get("exists"):
        return 404, {"ok": False, "detail": _plan_message("missing")}
    target = Path(path or (root / info["path"]))
    try:
        target = security.resolve_safe_path(root, target)
    except (security.SecurityError, OSError, ValueError) as exc:
        return 400, {"ok": False,
                     "detail": _plan_message("invalid_path", reason=exc)}
    if security.is_sensitive_path(target):
        return 400, {"ok": False, "detail": _plan_message("sensitive")}
    current = str(getattr(cfg, "permission_mode", "ask") or "ask")
    if current == "plan":
        cfg.permission_mode = str(
            getattr(cfg, "_permission_mode_before_plan", "") or "ask")
    opts = {
        "text": "", "plan_file": str(target), "plan_only": False,
        "apply": True, "run": "apply", "write": "apply",
        "verify": "", "repair": "", "creative": bool(
            getattr(cfg, "creative_mode", False)),
    }
    job = jobs.spawn(
        "auto", "executing reviewed plan",
        lambda current_job: jobs.run_auto(current_job, opts),
        echo=lambda: jobs.echo_submission("auto", {
            "text": _plan_message("execute_user"),
            "plan_file": info["path"],
        }),
    )
    if job is None:
        return 409, {"ok": False, "detail": _plan_message("busy")}
    STATE.bus.publish("plan_mode", permission_mode=str(
        getattr(cfg, "permission_mode", "ask") or "ask"))
    return 200, {"ok": True, "job": job.id,
                 "permission_mode": str(getattr(cfg, "permission_mode", "ask")
                                        or "ask")}


@post("/api/spec/refine")
def _spec_refine(q, body):
    """Prompt/Spec Architect: expand a brief composer prompt into a concrete,
    repo-aware spec (objective / files / interface contracts / requirements /
    edge cases / verification). Synchronous -- the server is threaded and no
    run job is disturbed -- and `refine_prompt` always answers: if the model
    is unreachable the deterministic architect shapes the same sections, so
    the button never dead-ends."""
    text = str(body.get("prompt", ""))
    if not text.strip():
        return 400, {"ok": False, "detail": "Type what to build first."}
    mode = str(body.get("mode") or "auto")
    profile = str(body.get("profile") or "")
    with STATE.lock:
        root, cfg, client = STATE.root, STATE.cfg, STATE.client
    if root is None:
        # No project is open: refine against the empty scratchpad on the
        # selected global profile. There is no repo snapshot or detected test
        # runner to inject, so the architect turns the idea into a standalone
        # spec the user can send to New or Ask. `refine_prompt` always
        # answers, even when the model is unreachable.
        from ..llm import LLMClient
        root = STATE.scratchpad_path()
        try:
            if cfg is None or (profile
                               and profile != getattr(cfg, "active_profile",
                                                      "")):
                cfg = STATE.global_config(profile=profile or None)
            if client is None or (profile and cfg is not None
                                  and profile != getattr(
                                      getattr(client, "cfg", None),
                                      "active_profile", "")):
                client = LLMClient(cfg) if cfg is not None else None
        except Exception:
            cfg, client = None, None
    elif profile and profile != getattr(STATE, "profile_request", ""):
        # Refine with the chosen profile's model without re-opening the
        # session: build a throwaway cfg+client for this one call.
        try:
            from .. import cli as cli_mod
            from ..llm import LLMClient
            from .core import args_for
            cfg = cli_mod._config(args_for(str(root), profile))
            client = LLMClient(cfg)
        except Exception:
            pass                       # keep the session's cfg+client
    from .. import spec as spec_mod
    try:
        got = spec_mod.refine_prompt(text, root, cfg, client, mode=mode)
    except Exception as e:
        return 200, {"ok": False, "detail": f"refine failed: {e}"}
    return 200, {"ok": True, "refined": got["refined"],
                 "original": got["original"], "contracts": got["contracts"]}


# The shorter spelling used by scripts and older clients.
POST_ROUTES["/api/refine"] = _spec_refine


@post("/api/clear")
def _clear(q, body):
    STATE.clear_messages()
    return 200, {"ok": True}


# chat threads: the conversation history stored in the project itself ------

@post("/api/threads/new")
def _thread_new(q, body):
    """Start a fresh conversation in this project. The current thread stays
    saved under `.pedacito/gui/threads/`, so nothing is lost."""
    tid = STATE.new_thread(str(body.get("profile") or ""))
    return 200, {"ok": True, "id": tid}


@post("/api/threads/select")
def _thread_select(q, body):
    """Open one of this project's saved threads (switching chats)."""
    if not STATE.select_thread(str(body.get("id") or "")):
        return 400, {"ok": False, "detail": "No such saved thread."}
    return 200, {"ok": True, "id": STATE.thread_id}


@post("/api/threads/delete")
def _thread_delete(q, body):
    """Forget a thread and delete its file. If it was the active chat, the
    most recently updated survivor opens in its place."""
    if not STATE.delete_thread(str(body.get("id") or "")):
        return 400, {"ok": False, "detail": "No such saved thread."}
    return 200, {"ok": True, "id": STATE.thread_id}


@post("/api/threads/rename")
def _thread_rename(q, body):
    """Give a thread a hand-picked title (marked custom, so the automatic
    first-message title never overwrites it). Persisted to its thread file;
    the response carries the refreshed thread list and full status."""
    title = STATE.rename_thread(str(body.get("id") or ""),
                                str(body.get("title") or ""))
    if title is None:
        return 400, {"ok": False,
                     "detail": "No such thread (or the title was empty)."}
    return 200, {"ok": True, "id": str(body.get("id") or ""), "title": title,
                 "threads": STATE.threads_summary(), "status": STATE.status()}


@post("/api/term_clear")
def _term_clear(q, body):
    STATE.term_clear()
    return 200, {"ok": True}


@post("/api/shutdown")
def _shutdown(q, body):
    threading.Thread(target=shutdown_server, daemon=True,
                     name="pedacito-gui-shutdown").start()
    return 200, {"ok": True}


# settings ---------------------------------------------------------------------

def _reload_after_settings() -> dict:
    """Re-resolve the open project's config so a saved change applies now."""
    with STATE.lock:
        root, profile = STATE.root, STATE.profile_request
    if root is None:
        return {"reloaded": False}
    job = jobs.spawn("project", "applying settings",
                     lambda j: jobs.open_project(str(root), profile,
                                                 announce=False))
    return {"reloaded": bool(job),
            "reload_pending": job is None}


def _settings_write(fn):
    def route(q, body):
        try:
            data = fn(body)
        except ConfigError as e:
            return 400, {"ok": False, "detail": str(e)}
        return 200, {"ok": True, **data, **_reload_after_settings()}
    return route


POST_ROUTES["/api/settings/set"] = _settings_write(
    lambda b: settings_api.apply_changes(
        b.get("file", "user"), b.get("profile") or None,
        dict(b.get("changes") or {}), list(b.get("removes") or [])))
POST_ROUTES["/api/settings/profile"] = _settings_write(
    lambda b: settings_api.profile_action(
        b.get("file", "user"), b.get("action", ""), str(b.get("name", "")),
        dict(b.get("values") or {}), str(b.get("source", ""))))
POST_ROUTES["/api/settings/raw"] = _settings_write(
    lambda b: settings_api.save_raw(b.get("file", "user"),
                                    str(b.get("text", ""))))
POST_ROUTES["/api/settings/setup"] = _settings_write(
    lambda b: settings_api.create_user_config(
        str(b.get("base_url", "")).strip(), str(b.get("model", "")).strip(),
        b.get("vram_gb")))
POST_ROUTES["/api/settings/trust"] = _settings_write(
    lambda b: settings_api.trust_project_config())


@post("/api/profiles/rename")
def _profiles_rename(q, body):
    """Rename a profile; `rename_profile` already reloads STATE synchronously."""
    try:
        return 200, {"ok": True, **settings_api.rename_profile(
            body.get("file", "user"), str(body.get("old_name", "")),
            str(body.get("new_name", "")))}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/settings/scout")
def _settings_scout(q, body):
    """Save a Scout + Architect pairing; `configure_scout` already reloads STATE."""
    try:
        return 200, {"ok": True, **settings_api.configure_scout(dict(body or {}))}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/settings/theme")
def _theme(q, body):
    """Persist the GUI colorscheme in the user config. Cosmetic only: no
    project reload, no jobs touched."""
    try:
        return 200, {"ok": True, **settings_api.save_theme(
            str(body.get("gui_theme", "")))}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@get("/api/i18n")
def _i18n_get(q, body=None):
    """Active interface language, supported codes, and full flat catalogs."""
    return 200, {
        "ok": True,
        "lang": STATE.user_language(),
        "supported": list(i18n.SUPPORTED_LANGUAGES),
        "catalogs": i18n.all_catalogs(),
    }


@post("/api/settings/language")
def _settings_language(q, body):
    """Persist the interface language in the user config. UI-only: no
    project reload, no jobs touched."""
    try:
        res = settings_api.save_language(str((body or {}).get("language", "")))
        return 200, {"ok": True, **res, "catalogs": i18n.all_catalogs()}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


def _themes_payload() -> dict:
    data = themes_mod.list_themes(STATE.root)
    # The nine CSS-native gui_theme schemes: the Theme Manager offers them
    # alongside the engine presets, painted by their crafted app.css blocks.
    schemes = list(config_mod._ENUM_FIELDS["gui_theme"])
    data["css_schemes"] = schemes
    # The Theme Manager labels a CSS-native scheme with gui_theme (the saved
    # GUI choice); `active_theme` stays the shared themes.json selection.
    data["gui_theme"] = STATE.user_theme()
    data["high_contrast"] = STATE.user_high_contrast()
    # The WCAG AAA tokens for every palette the GUI may paint (each CSS-native
    # scheme, plus the active theme), keyed by name.
    data["high_contrast_tokens"] = None
    if data["high_contrast"]:
        data["high_contrast_tokens"] = {
            name: themes_mod.to_high_contrast(data["themes"][name])
            for name in dict.fromkeys(schemes + [data["active_theme"]])
            if name in data["themes"]}
    return {"ok": True, **data}


@get("/api/themes")
def _themes(q, body=None):
    """Every built-in and custom palette, plus the active theme's name."""
    return 200, _themes_payload()


@post("/api/themes/select")
def _themes_select(q, body):
    """Activate a theme. A project with an override updates that override."""
    name = str((body or {}).get("name") or "").strip()
    try:
        themes_mod.set_active_theme(name, STATE.root)
    except ValueError as e:
        raise ConfigError(str(e)) from e
    return 200, _themes_payload()


@post("/api/themes/high-contrast")
def _themes_high_contrast(q, body):
    """Turn the universal high-contrast mode on or off for the GUI and TUI."""
    body = body or {}
    # `on` is the JS contract; `enabled` is accepted for API clients that
    # name the flag that way.
    raw = body.get("on", body.get("enabled"))
    if not isinstance(raw, bool):
        raise ConfigError("on must be true or false")
    settings_api.save_high_contrast(raw)
    return 200, _themes_payload()


@post("/api/themes/save")
def _themes_save(q, body):
    """Validate, store and activate a user-created theme."""
    body = body or {}
    try:
        themes_mod.save_custom_theme(str(body.get("name") or ""),
                                     body.get("tokens"), STATE.root)
        themes_mod.set_active_theme(str(body.get("name") or ""), STATE.root)
    except ValueError as e:
        raise ConfigError(str(e)) from e
    return 200, _themes_payload()


@post("/api/themes/delete")
def _themes_delete(q, body):
    """Delete a custom theme; built-in presets are immutable."""
    name = str((body or {}).get("name") or "").strip()
    if not name:
        raise ConfigError("theme name is required")
    if not themes_mod.delete_custom_theme(name):
        if name in themes_mod.BUILTIN_THEMES:
            raise ConfigError(f"{name!r} is a built-in theme and cannot be deleted")
        raise ConfigError(f"no custom theme named {name!r}")
    return 200, _themes_payload()


@post("/api/settings/autotune")
def _autotune(q, body):
    """Auto-Tune Universal Settings: preview the recommendations for four
    questions (writes nothing), or apply them to the user config when
    `apply` is true (then the live config reloads in place)."""
    try:
        return 200, {"ok": True, **settings_api.autotune(
            dict(body or {}), bool(body.get("apply")))}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/settings/models")
def _models(q, body):
    return 200, settings_api.probe_server(
        str(body.get("base_url", "")), str(body.get("api_key", "")),
        str(body.get("file", "user")), str(body.get("profile", "")))


@post("/api/settings/discover")
def _discover(q, body):
    from ..discovery import discover_servers
    flat, profiles = settings_api._user_scan_config()
    auth = settings_api._endpoint_auth(flat, profiles)
    found = discover_servers(
        timeout=1.5,
        profile_urls=settings_api._scan_profile_urls(flat, profiles),
        auth=auth)
    return 200, {"servers": [{"label": a, "base_url": b, "models": c}
                             for a, b, c in found]}


@post("/api/settings/scan")
def _scan(q, body):
    return 200, settings_api.scan_servers()


@post("/api/settings/reset")
def _settings_reset(q, body):
    """Wipe all profiles/roles and restore the recommended baseline defaults,
    after backing the current user config up as config.toml.reset.<stamp>.bak."""
    try:
        return 200, {"ok": True, **settings_api.reset_to_baseline()}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/models/scan")
def _models_scan(q, body):
    """Discover local model servers (and any explicit URLs) and list every
    importable model WITHOUT writing anything to the config."""
    urls = body.get("urls") or body.get("url") or []
    if isinstance(urls, str):
        urls = [urls]
    try:
        out = settings_api.scan_models(
            urls, vram_gb=body.get("vram_gb") or 0)
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, {"ok": True, **out}


@post("/api/models/import")
def _models_import(q, body):
    """Write only the profiles the user selected in the discovery table."""
    try:
        return 200, {"ok": True,
                     **settings_api.import_models(body.get("models") or [])}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/models/calibrate")
def _models_calibrate(q, body):
    """Run `pedacito calibrate`'s suite against one profile as a background
    job (it takes about a minute; progress streams to the terminal pane).
    Hosted provider profiles are refused: calibration is local-only."""
    name = str(body.get("profile", "")).strip()
    mode = "full" if str(body.get("mode", "")) == "full" else "quick"
    if not name:
        return 400, {"ok": False, "detail": "Pick a profile to calibrate."}
    known = settings_api.known_profiles()
    if name not in known:
        hint = ", ".join(known) if known else "none configured yet"
        return 400, {"ok": False,
                     "detail": f"no profile named {name!r} (profiles: {hint})"}
    hosted_err = settings_api.hosted_profile_error(name)
    if hosted_err:
        return 400, {"ok": False, "detail": hosted_err}
    job = jobs.spawn("calibrate", f"calibrating profile {name}",
                     lambda j: jobs.run_calibrate(j, {"profile": name,
                                                      "mode": mode}))
    return _busy_reply(job)


# The settings modal posts the shorter spelling; same handler.
POST_ROUTES["/api/calibrate"] = _models_calibrate


@post("/api/calibrate/all")
def _calibrate_all(q, body):
    """Calibrate selected local profiles, or all when `profiles` is omitted.

    Hosted profiles are excluded; `recalibrate` re-measures fresh cards too
    and `stale_only` calibrates only profiles whose card is missing or stale.
    An explicit selection that leaves no eligible local profile is refused
    instead of spawning a job that silently does nothing.
    """
    recalibrate = bool(body.get("recalibrate"))
    stale_only = bool(body.get("stale_only"))
    mode = "full" if str(body.get("mode", "")) == "full" else "quick"
    requested = body.get("profiles")
    if isinstance(requested, list):
        from .. import roles
        selected = [name for name in requested if isinstance(name, str)]
        with STATE.lock:
            root = STATE.root
        try:
            base = config_mod.load(root=root, require_hardware=False,
                                   warn_budgets=False)
        except ConfigError:
            base = config_mod.Config()
        known = set((base.profiles or {}))
        unknown = [name for name in selected if name not in known]
        hosted_names = [name for name in selected
                        if name in known and roles.profile_is_hosted(base, name)]
        valid = [name for name in selected
                 if name in known and name not in hosted_names]
        if not valid:
            reasons = []
            if not selected:
                reasons.append("no profiles were selected")
            if unknown:
                reasons.append("unknown: " + ", ".join(unknown))
            if hosted_names:
                reasons.append("hosted, calibration is local-only: "
                               + ", ".join(hosted_names))
            return 400, {"ok": False,
                         "detail": "No valid local profile(s) matched: "
                                   + "; ".join(reasons)}
        profiles = valid
    else:
        profiles = None
    title = ("calibrating selected local profiles" if profiles is not None
             else "calibrating all local profiles")
    job = jobs.spawn("calibrate", title,
                     lambda j: jobs.run_calibrate_all(
                         j, {"recalibrate": recalibrate, "mode": mode,
                             "stale_only": stale_only,
                             "profiles": profiles}))
    return _busy_reply(job)


@get("/api/profiles")
def _profiles(q, body=None):
    return 200, settings_api.list_profiles()


@get("/api/providers/presets")
def _provider_presets(q, body=None):
    """The quick-add catalog: major hosted providers with their base URLs,
    env-var names and curated model ids (no secrets, no probing). Carries
    `ok` like the POST sibling: the UI treats a truthful `ok` as "the server
    knows this endpoint" and replaces its built-in fallback catalog."""
    return 200, {"ok": True, **settings_api.provider_presets()}


@post("/api/providers/add")
def _provider_add(q, body):
    """Create one hosted provider profile from a preset: only an API key (or
    the name of the env var holding it) is needed. Writes the profile, reloads
    the live config, and returns the fresh settings payload -- the topbar
    Profile dropdown can select it immediately."""
    try:
        return 200, {"ok": True, **settings_api.add_provider_preset(body)}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/providers/probe")
def _provider_probe(q, body):
    """Verify a hosted provider key live: one GET to `<base_url>/models` with
    the pasted key (or the env var that holds it), Anthropic headers included
    for Claude. Returns the provider's real model list -- each id paired with
    a profile name derived from the model -- or, when authentication/network
    access fails, `{"ok": False, "error": ...}` plus the curated fallback so
    the dialog stays usable. A probe reads nothing and writes nothing."""
    try:
        return 200, settings_api.probe_provider(body or {})
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/providers/import")
def _provider_import(q, body):
    """Import one or many models from the hosted-provider dialog: each becomes
    its own profile named after the MODEL (never the vendor), sharing the
    dialog's base URL and key/env var and the preset's hosted budgets."""
    try:
        return 200, {"ok": True, **settings_api.import_hosted_models(body or {})}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/providers/refresh")
def _provider_refresh(q, body):
    """Force-refresh the cached models.dev provider catalog (model_catalog.json)."""
    res = settings_api.refresh_provider_catalog(body or {})
    return (200 if res.get("ok") else 502), res


# --- built-in model benchmarks -------------------------------------------------

@get("/api/benchmarks")
def _benchmarks(q, body=None):
    """The five built-in diagnostic benchmarks, the profiles that may be
    tested, the default output root, recent on-disk runs, and the most recent
    result from this GUI session (for scorecard polling)."""
    from .. import benchmarks
    with STATE.lock:
        cfg, root, last = STATE.cfg, STATE.root, STATE.benchmark
        job = STATE.job if STATE.job is not None and STATE.job.active else None
        job_info = ({"id": job.id, "kind": job.kind, "title": job.title}
                    if job else None)
    base = benchmarks.default_benchmarks_root(cfg, current_root=root)
    recent = benchmarks.recent_runs(base)
    if last and last.get("project_dir"):
        recent = [r for r in recent
                  if str(r.get("project_dir")) != str(last["project_dir"])]
        recent.insert(0, last)
    catalog = benchmarks.list_benchmarks()
    return 200, {
        "ok": True,
        "benchmarks": catalog,
        "catalog": catalog,
        "profiles": settings_api.known_profiles(),
        "default_base_dir": str(base),
        "recent": recent[:12],
        "runs": recent[:12],
        "recent_runs": recent[:12],
        "last_run": last,
        "job": job_info,
    }


@post("/api/benchmarks/run")
def _benchmarks_run(q, body):
    """Spawn one benchmark job. Poll GET /api/benchmarks: its `last_run`
    carries the completed report and generated project path once the job
    ends (progress streams to Activity/Chat meanwhile)."""
    from .. import benchmarks
    benchmark_id = str(body.get("benchmark_id") or "").strip()
    profile = str(body.get("profile") or "").strip()
    base_dir = str(body.get("base_dir") or "").strip()
    try:
        benchmarks.get_benchmark(benchmark_id)
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}
    known = settings_api.known_profiles()
    if profile and profile not in known:
        return 400, {"ok": False,
                     "detail": f"no profile named {profile!r} "
                               f"(profiles: {', '.join(known) or 'none configured'})"}
    if base_dir:
        p = Path(base_dir).expanduser()
        if p.exists() and not p.is_dir():
            return 400, {"ok": False,
                         "detail": f"output parent is not a directory: {p}"}
        base_dir = str(p)
    opts = {"profile": profile, "benchmark_id": benchmark_id,
            "base_dir": base_dir}
    job = jobs.spawn(
        "benchmark", f"benchmark {benchmark_id} \u00b7 {profile or 'default'}",
        lambda j: jobs.run_benchmark(j, opts))
    if job is None:
        return 409, {"ok": False,
                     "detail": "Another job is running. Wait for it or stop it."}
    # The page polls GET /api/benchmarks (so it can render progress while the
    # job runs). API clients may send {"wait": true} to block until the report
    # is ready and receive it directly in this response.
    if body.get("wait"):
        try:
            timeout = float(body.get("timeout") or 1800)
        except (TypeError, ValueError):
            timeout = 1800.0
        if job.thread is not None:
            job.thread.join(max(1.0, timeout))
        with STATE.lock:
            result = STATE.benchmark
        if result and result.get("job_id") == job.id:
            return 200, {**result, "ok": True, "job": job.id}
        return 202, {"ok": True, "job": job.id, "pending": True,
                     "detail": "The benchmark is still running; poll "
                               "/api/benchmarks for its last_run."}
    return 202, {"ok": True, "job": job.id, "benchmark_id": benchmark_id,
                 "profile": profile, "base_dir": base_dir}


# --- the handler ------------------------------------------------------------------

_CLIENT_DISCONNECT = (
    BrokenPipeError,
    ConnectionAbortedError,
    ConnectionResetError,
)


class _Handler(BaseHTTPRequestHandler):
    server_version = "PedacitoGUI"

    def log_message(self, *a):
        pass

    def handle(self) -> None:
        try:
            super().handle()
        except _CLIENT_DISCONNECT:
            return

    def _headers(self, code: int, ctype: str, length: int | None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        try:
            self._headers(code, ctype, len(body))
            self.wfile.write(body)
        except _CLIENT_DISCONNECT:
            return

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, default=str).encode(),
                   "application/json")

    def _static(self, name: str) -> None:
        if name in ("", "/"):
            name = "index.html"
        name = name.lstrip("/")
        p = (STATIC / name).resolve()
        try:
            p.relative_to(STATIC.resolve())
        except ValueError:
            self._send(404, b"not found", "text/plain")
            return
        if not p.is_file():
            self._send(404, b"not found", "text/plain")
            return
        ctype = (STATIC_TYPES.get(p.suffix.lower())
                 or mimetypes.guess_type(p.name)[0]
                 or "application/octet-stream")
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        data = p.read_bytes()
        if name == "index.html":
            data = index_html(data)
        if name in ("sw.js", "manifest.webmanifest"):
            self._send_pwa_asset(data, ctype, name)
            return
        self._send(200, data, ctype)

    def _send_pwa_asset(self, data: bytes, ctype: str, name: str) -> None:
        """Serve the PWA service worker / manifest without `no-store`, so a
        browser can register the worker and cache the static shell (the worker
        itself only ever caches static assets, never API responses or tokens)."""
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            if name == "sw.js":
                self.send_header("Service-Worker-Allowed", "/")
            self.end_headers()
            self.wfile.write(data)
        except _CLIENT_DISCONNECT:
            return

    def _preview(self, rel: str) -> None:
        """Serve one project file for the Live Preview iframe: read-only and
        directory-contained (`_within`), with framing headers the app's own
        CSP forbids -- a previewed page must be embeddable by the same origin
        and may run its own inline scripts/styles. Sensitive files are never
        previewed. Relative asset links inside the page resolve back through
        /preview/ as well.

        The iframe's opaque origin sends `Origin: null` on its module-script
        fetches, so that one origin is answered with `ACAO: null` (never `*`,
        which would let any website read project files from this port)."""
        self._serve_project_asset(rel, opaque_cors=True)

    def _runner_preview(self, rel: str) -> None:
        """The Run tab's preview endpoint, with the same path-traversal gate
        as /preview/ but no HTML-page restriction: stylesheets, scripts,
        images, fonts, JSON, wasm and media all load from the project root.
        The sandboxed frame is an opaque origin, so ES-module imports need the
        same `Origin: null` CORS answer as /preview/ to load cleanly."""
        self._serve_project_asset(rel, opaque_cors=True)

    def _serve_project_asset(self, rel: str, opaque_cors: bool = False) -> None:
        root = STATE.root
        if root is None:
            self._send(404, b"no project open", "text/plain")
            return
        # unquote once, then resolve through the security gate: a literal
        # `..`, an encoded `%2e%2e`, a symlink out of the tree and an
        # absolute path all fail here before any byte is read.
        raw = unquote(str(rel or ""))
        if "\x00" in raw:
            self._send(404, b"not found", "text/plain")
            return
        p = _within(root, raw)
        if p is None or not p.is_file():
            self._send(404, b"not found", "text/plain")
            return
        if security.is_sensitive_path(p):
            self._send(403, b"sensitive file", "text/plain")
            return
        ctype = (STATIC_TYPES.get(p.suffix.lower())
                 or mimetypes.guess_type(p.name)[0]
                 or "application/octet-stream")
        if ctype.startswith("text/") or ctype.endswith("javascript") \
                or ctype in ("image/svg+xml", "application/json",
                             "application/wasm"):
            ctype += "; charset=utf-8"
        try:
            if p.stat().st_size > MAX_PREVIEW_ASSET_BYTES:
                self._send(413, b"file too large", "text/plain")
                return
            with p.open("rb") as fh:
                data = fh.read(MAX_PREVIEW_ASSET_BYTES + 1)
        except OSError:
            self._send(404, b"not found", "text/plain")
            return
        if len(data) > MAX_PREVIEW_ASSET_BYTES:
            self._send(413, b"file too large", "text/plain")
            return
        if opaque_cors and ctype.startswith("text/html"):
            data = _with_storage_shim(data)
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Content-Security-Policy", PREVIEW_CSP)
            if opaque_cors:
                self.send_header("Vary", "Origin")
                if (self.headers.get("Origin") or "") == "null":
                    self.send_header("Access-Control-Allow-Origin", "null")
            self.end_headers()
            self.wfile.write(data)
        except _CLIENT_DISCONNECT:
            return

    def _artifact_view(self, artifact_id: str) -> None:
        """One stored review artifact, under the opaque-origin preview CSP."""
        root = STATE.root
        art = None
        if root is not None:
            art = artifacts_mod.load_artifact(root, unquote(artifact_id))
        if art is None:
            self._send(404, b"not found", "text/plain")
            return
        data = art.body.encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", f"{art.content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Content-Security-Policy", PREVIEW_CSP)
            self.end_headers()
            self.wfile.write(data)
        except _CLIENT_DISCONNECT:
            return

    def _discard_request_body(self) -> None:
        """Consume a request body we refuse before parsing it.

        A handler that answers and closes while the client is still sending a
        body makes Windows abort the connection (WinError 10053) before the
        client reads the 403/404/413 response. Draining the body first keeps
        the refusal graceful on every platform; `review.discard_request_body`
        streams it away within an explicit byte cap and deadline, and never
        sends 100 Continue to a request we have already refused."""
        review_mod.discard_request_body(self)

    def _request_allowed(self, post: bool) -> bool:
        """Loopback Host/Origin guard. Overridden by the remote-workspace
        handler (which enforces bearer + CSRF instead of a loopback bind)."""
        return review_mod.request_allowed(self, post=post)

    def _post_origin_allowed(self) -> bool:
        """Loopback Origin/Referer CSRF guard for state-mutating POSTs."""
        bound = (getattr(self.server, "server_address", ("127.0.0.1", 0))
                 or ("127.0.0.1", 0))[0]
        return security.post_origin_allowed(self.headers, bound_host=bound)

    def _pre_dispatch_guard(self, method: str):
        """An optional per-request gate that runs BEFORE the loopback guard.

        Returns ``(status, body)`` to refuse, or ``None`` to continue. The
        loopback GUI leaves it a no-op; the remote-workspace handler uses it
        for bearer-token auth, rate limiting and the read-only default.
        """
        return None

    def do_GET(self):
        try:
            guard = self._pre_dispatch_guard("GET")
            if guard is not None:
                self._discard_request_body()
                self._json(*guard)
                return
            if not self._request_allowed(False):
                self._discard_request_body()
                self._json(403, {"ok": False})
                return
            # GET bodies are unusual but legal, and clients that send `{}` on
            # every request would otherwise leave unread bytes. Validate the
            # declared body first: a short/invalid body is refused, never
            # treated as a successful empty GET.
            try:
                review_mod.read_request_body(self, limit=MAX_BODY)
            except review_mod.RequestBodyError as e:
                self._json(e.status, {"ok": False, "detail": e.detail})
                return
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if url.path in ("/events", "/api/events"):
                self._events(query)
                return
            if url.path.startswith("/api/runner/preview/"):
                self._runner_preview(url.path[len("/api/runner/preview/"):])
                return
            if url.path.startswith("/preview/"):
                self._preview(url.path[len("/preview/"):])
                return
            if url.path.startswith("/api/artifacts/") and url.path.endswith("/view"):
                self._artifact_view(url.path[len("/api/artifacts/"):-len("/view")])
                return
            if url.path == "/api/agents" or url.path.startswith("/api/agents/"):
                code, obj = _agents_route("GET", url.path, query, None)
                self._json(code, obj)
                return
            if url.path == "/api/sessions" or url.path.startswith("/api/sessions/"):
                code, obj = _sessions_route("GET", url.path, query, None)
                self._json(code, obj)
                return
            if url.path == "/api/worktrees" or url.path.startswith("/api/worktrees/"):
                code, obj = _worktrees_route("GET", url.path, query, None)
                self._json(code, obj)
                return
            if url.path == "/favicon.ico":
                self._send(200, FAVICON_SVG, "image/svg+xml")
                return
            route = GET_ROUTES.get(url.path)
            if route is None:
                if url.path.startswith("/api/"):
                    self._json(404, {"ok": False})
                else:
                    self._static("index.html" if url.path == "/"
                                 else url.path.replace("/static/", "", 1))
                return
            self._call(route, query, None)
        except _CLIENT_DISCONNECT:
            return

    def do_POST(self):
        try:
            guard = self._pre_dispatch_guard("POST")
            if guard is not None:
                self._discard_request_body()
                self._json(*guard)
                return
            if not self._request_allowed(True):
                self._discard_request_body()
                self._json(403, {"ok": False})
                return
            # CSRF: a browser-driven POST carries Origin/Referer -- both must name
            # a loopback host (or this server's bound address). Foreign values
            # mean some website is trying to drive the local agent: refuse.
            if not self._post_origin_allowed():
                self._discard_request_body()
                self._json(403, {"ok": False,
                                 "detail": "Origin/Referer is not loopback"})
                return
            url = urlparse(self.path)
            if url.path == "/api/agents" or url.path.startswith("/api/agents/"):
                self._discard_request_body()
                body = {}
                if url.path != "/api/agents":
                    try:
                        raw = review_mod.read_request_body(self, limit=MAX_BODY)
                        body = json.loads(raw) if raw.strip() else {}
                        if not isinstance(body, dict):
                            body = {}
                    except review_mod.RequestBodyError as e:
                        self._json(e.status, {"ok": False, "detail": e.detail})
                        return
                    except ValueError:
                        body = {}
                code, obj = _agents_route("POST", url.path, parse_qs(url.query),
                                          body)
                self._json(code, obj)
                return
            if url.path == "/api/worktrees" or url.path.startswith("/api/worktrees/"):
                try:
                    raw = review_mod.read_request_body(self, limit=MAX_BODY)
                except review_mod.RequestBodyError as e:
                    self._json(e.status, {"ok": False, "detail": e.detail})
                    return
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    # These routes merge, delete and prune: a malformed body
                    # must never fall back to an empty (default) request.
                    self._json(400, {"ok": False, "error": "invalid JSON body"})
                    return
                if not isinstance(body, dict):
                    body = {}
                code, obj = _worktrees_route("POST", url.path, parse_qs(url.query),
                                             body)
                self._json(code, obj)
                return
            if url.path.startswith("/api/sessions/"):
                try:
                    raw = review_mod.read_request_body(self, limit=MAX_BODY)
                    body = json.loads(raw) if raw.strip() else {}
                    if not isinstance(body, dict):
                        body = {}
                except review_mod.RequestBodyError as e:
                    self._json(e.status, {"ok": False, "detail": e.detail})
                    return
                except ValueError:
                    body = {}
                code, obj = _sessions_route("POST", url.path,
                                            parse_qs(url.query), body)
                self._json(code, obj)
                return
            route = POST_ROUTES.get(url.path)
            if route is None:
                self._discard_request_body()
                self._json(404, {"ok": False})
                return
            try:
                raw = review_mod.read_request_body(self, limit=MAX_BODY)
            except review_mod.RequestBodyError as e:
                # A short, timed-out, invalid-length or oversized body is
                # refused before the route sees anything: partial JSON that
                # happens to parse must never reach a mutating handler.
                self._json(e.status, {"ok": False, "detail": e.detail})
                return
            try:
                body = json.loads(raw) if raw.strip() else {}
            except ValueError:
                if url.path in _STRICT_JSON_ROUTES:
                    self._json(400, {"ok": False, "error": "invalid JSON body"})
                    return
                body = {}
            if not isinstance(body, dict):
                body = {}
            self._call(route, parse_qs(url.query), body)
        except _CLIENT_DISCONNECT:
            return

    def _resolve_request_session(self, query) -> str:
        """The GUI tab a request addresses: `?session_id=`, else the
        `X-Pedacito-Session` header. Empty means the default tab."""
        sid = str((query.get("session_id") or [""])[0] or "").strip()
        if not sid:
            sid = str(self.headers.get("X-Pedacito-Session") or "").strip()
        return sid

    def _call(self, route, query, body) -> None:
        sid = self._resolve_request_session(query)
        if sid and REGISTRY.get(sid, create=False) is None:
            self._json(404, {"ok": False, "detail": f"unknown session {sid!r}"})
            return
        scope = (session_ctx.use_session(session_ctx.SessionContext(session_id=sid))
                 if sid else contextlib.nullcontext())
        try:
            with scope:
                res = route(query, body) if body is not None else route(query)
        except ConfigError as e:
            self._json(400, {"ok": False, "detail": str(e)})
            return
        except Exception as e:
            print(f"[gui] {self.path}: {type(e).__name__}: {e}", file=sys.stderr)
            self._json(500, {"ok": False, "detail": f"{type(e).__name__}: {e}"})
            return
        if isinstance(res, tuple) and len(res) == 3 and isinstance(res[1], (bytes, bytearray)):
            code, raw, ctype = res
            self._send(code, bytes(raw), str(ctype))
            return
        code, obj = res
        self._json(code, obj)

    def _events(self, query) -> None:
        """Server-Sent Events: everything after `since` (or Last-Event-ID).
        Accepts optional `?session_id=` (defaulting to the active GUI session)."""
        session_id = str((query.get("session_id") or [""])[0] or "").strip()
        if session_id:
            target = REGISTRY.get(session_id, create=False)
            if target is None:
                self._json(404, {"ok": False, "detail": f"unknown session {session_id!r}"})
                return
            bus = target.bus
        else:
            bus = STATE.bus
        try:
            last = int(self.headers.get("Last-Event-ID")
                       or query.get("since", ["0"])[0])
        except ValueError:
            last = 0
        self.close_connection = True
        try:
            self._headers(200, "text/event-stream", None)
            self.wfile.write(b"retry: 1500\n\n")
            self.wfile.flush()
            while not bus.closed:
                events, resync = bus.wait(last, 15.0)
                if resync:
                    self.wfile.write(b"event: resync\ndata: {}\n\n")
                    self.wfile.flush()
                    return
                if not events:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                chunk = []
                for e in events:
                    last = e["seq"]
                    chunk.append(f"id: {e['seq']}\nevent: {e['type']}\n"
                                 f"data: {json.dumps(e, default=str)}\n\n")
                self.wfile.write("".join(chunk).encode())
                self.wfile.flush()
        except (*_CLIENT_DISCONNECT, OSError, ValueError):
            return


def shutdown_server() -> None:
    """Stop serve_forever() from a thread other than the one running it.

    When the native pywebview desktop shell is active, also destroy its
    windows so pressing Exit closes the whole desktop app cleanly."""
    STATE.bus.close()
    if DESKTOP_ACTIVE:
        time.sleep(0.08)
        try:
            from . import desktop as desktop_mod
            desktop_mod.close_windows()
        except Exception:
            pass
    if _SERVER is not None:
        _SERVER.shutdown()


def create_server(port: int = 0) -> LocalHTTPServer:
    """A bound (not yet serving) GUI server; `run` and the tests build on it."""
    global _SERVER
    srv = LocalHTTPServer(("127.0.0.1", port), _Handler)
    _SERVER = srv
    return srv


def run(port: int = 0, open_browser: bool = True, project: str | None = None,
        profile: str | None = None, browser_only: bool = False) -> None:
    """Start the GUI server; block until Ctrl-C or the page's Exit button.
    `project` (and `profile`) open that folder as soon as the server is up.

    Unless `browser_only` is set, a native pywebview desktop shell is attempted
    (when `pedacito[desktop]` is installed); if it is unavailable or fails to
    initialise, the legacy browser GUI opens instead with a one-line notice.
    """
    global _RUN_ARGS, DESKTOP_ACTIVE
    srv = create_server(port)
    _RUN_ARGS = SimpleNamespace(port=srv.server_address[1],
                                open_browser=open_browser,
                                project=project, profile=profile)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"pedacito gui running at {url}  (Ctrl-C to stop)", file=sys.stderr)
    originals = install_tee()
    install_runner()
    install_permission_broker()
    # Quiet release check on a daemon thread: never delays startup by a
    # network round-trip, silent when offline or opted out (pedacito.update).
    update_mod.check_for_update_async(on_done=STATE.note_startup_update)
    if project:
        path = str(Path(project).expanduser().resolve())
        STATE.set_root(path)     # report any existing index before the open job
        jobs.spawn("project", "opening project",
                   lambda job: jobs.open_project(path, profile or ""))
    if not browser_only:
        desktop_mod = None
        try:
            from . import desktop as desktop_mod
            available, reason = desktop_mod.desktop_available()
        except Exception as exc:
            available, reason = False, str(exc)
        if available and desktop_mod is not None:
            DESKTOP_ACTIVE = True
            try:
                result = desktop_mod.launch(srv, url, project=project,
                                            profile=profile)
            except Exception as exc:
                result = "failed"
                reason = str(exc)
            finally:
                DESKTOP_ACTIVE = False
            if result == "started":
                uninstall_permission_broker()
                uninstall_runner()
                uninstall_tee(originals)
                STATE.bus.close()
                return
            if not reason:
                get_err = getattr(desktop_mod, "last_launch_error", None)
                reason = get_err() if callable(get_err) else ""
            print(_desktop_notice(reason), file=sys.stderr)
        else:
            print(_desktop_notice(reason), file=sys.stderr)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print(file=sys.stderr)
    finally:
        uninstall_permission_broker()
        uninstall_runner()
        uninstall_tee(originals)
        STATE.bus.close()
        # serve_forever() ran on this thread and has already exited (notably
        # after Ctrl-C). BaseServer.shutdown() waits for that loop to signal
        # its completion and deadlocks when called from the serving thread.
        srv.server_close()


def _desktop_notice(reason: str = "") -> str:
    """The one-line localized notice for a desktop -> browser fallback."""
    try:
        lang = STATE.user_language()
    except Exception:
        lang = "en"
    clean = " ".join(str(reason or "").splitlines()).strip()
    if clean:
        return i18n.t("gui.desktop.unavailable", lang=lang, reason=clean)
    return i18n.t("gui.desktop.fallback", lang=lang)
