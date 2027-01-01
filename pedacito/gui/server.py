"""HTTP routes for the GUI: static files, JSON endpoints, and the SSE stream.

The server binds to 127.0.0.1 only and refuses foreign Host/Origin headers
(`review.request_allowed`), since it can write files. POSTs must be JSON, which
a cross-site page cannot send without a CORS preflight that this server never
grants. State-mutating POSTs additionally pass `security.post_origin_allowed`:
when a request carries an `Origin` or `Referer`, its hostname must be loopback
(or the bound host), so a website open in the same browser cannot drive this
server (CSRF).
"""

# ruff: noqa: F401

from __future__ import annotations

import atexit
import contextlib
import base64
import dataclasses
import hashlib
import json
import logging
import mimetypes
import os
import re
import select as _select
import socket as _socket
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

_LOG = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
MAX_BODY = 60 * 1024 * 1024
MAX_VIEW_BYTES = 600_000
MAX_PREVIEW_ASSET_BYTES = 25 * 1024 * 1024
MAX_LARGE_PREVIEW_ASSET_BYTES = 256 * 1024 * 1024
PREVIEW_STREAM_CHUNK_BYTES = 256 * 1024
MAX_SCAN_FILES = 25000         # workspace scan cap for the Files tab (10k+ ready)
MAX_BACKUPS = 20

# Approved preview build asset extensions (e.g. WebAssembly modules & game/web
# engine asset packs) allowed to stream past MAX_PREVIEW_ASSET_BYTES up to
# MAX_LARGE_PREVIEW_ASSET_BYTES in bounded chunks without buffering whole files.
LARGE_PREVIEW_ASSET_EXTS = frozenset({
    ".wasm", ".pck", ".data", ".unityweb", ".pak", ".mem", ".bundle", ".assets",
})

# Explicit allowlist of served types (everything under STATIC/ is still
# directory-contained below). vendor.js is the vendored preact+htm bundle and
# must arrive as a JS MIME for `import` to accept it.
STATIC_TYPES = {".html": "text/html", ".css": "text/css",
                ".js": "application/javascript", ".mjs": "application/javascript",
                ".json": "application/json", ".svg": "image/svg+xml",
                ".woff2": "font/woff2", ".png": "image/png",
                ".ico": "image/x-icon", ".wasm": "application/wasm",
                ".webmanifest": "application/manifest+json"}

# Read-only project assets served under /preview/* that receive safe CORS/CORP
# headers so sandboxed preview canvases (`img.crossOrigin = 'anonymous'`) can
# inspect pixels without adding `allow-same-origin` to the iframe.
PREVIEW_ASSET_CORS_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg",
    ".js", ".mjs", ".css", ".json", ".wav", ".mp3", ".ogg",
    ".wasm", ".pck", ".data",
})

CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
       "script-src 'self'; connect-src 'self'; img-src 'self' data:; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")

# The GUI frames project pages with `sandbox="allow-scripts"` (no
# `allow-same-origin`), and the response CSP itself enforces `sandbox
# allow-scripts allow-forms allow-modals;` (no `allow-same-origin`), so a
# previewed page runs in an opaque origin even when opened in a new tab. Its
# CSP is separate from the app's own: inline scripts still work (static pages
# keep them inline) and `'wasm-unsafe-eval'` enables WebAssembly execution
# without allowing JS `eval()`. A POST from the sandbox arrives with
# `Origin: null`, which `security.post_origin_allowed` rejects.
PREVIEW_CSP = ("sandbox allow-scripts allow-forms allow-modals; "
               "default-src 'self' data: blob:; "
               "style-src 'self' 'unsafe-inline'; "
               "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; "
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
    "get:function(){return store}})}catch(e){}});"
    "var OrigImage=window.Image;if(typeof OrigImage==='function'){"
    "window.Image=function(w,h){"
    "var img=arguments.length?new OrigImage(w,h):new OrigImage();"
    "if(!img.crossOrigin)img.crossOrigin='anonymous';return img};"
    "window.Image.prototype=OrigImage.prototype}})();</script>"
)
_HTML_HEAD_RE = re.compile(rb"<head\b[^>]*>", re.IGNORECASE)
_HTML_DOCTYPE_RE = re.compile(rb"<!doctype[^>]*>", re.IGNORECASE)

# Pedacito's canonical vector icon served for `/favicon.ico` so browser tabs,
# the PWA manifest, and the desktop window all share one consistent mark.
_FAVICON_PATH = STATIC / "icons" / "pedacito.svg"
FAVICON_SVG = (
    _FAVICON_PATH.read_bytes()
    if _FAVICON_PATH.is_file()
    else (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">'
        '<path d="M8 20C8 14.477 12.477 10 18 10H31V33H54V46C54 51.523 49.523 56 '
        '44 56H18C12.477 56 8 51.523 8 46V20Z" fill="#0284c7"/>'
        '<rect x="37" y="6" width="21" height="21" rx="6" fill="#34d399"/>'
        '<path d="M44.5 12.5L50.5 16.5L44.5 20.5" stroke="#0f172a" '
        'stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    ).encode("utf-8")
)

_SERVER: LocalHTTPServer | None = None
# The args `run()` was started with, so the post-upgrade Restart button can
# re-exec the same GUI (same port, project and profile) in place.
_RUN_ARGS = SimpleNamespace(port=0, open_browser=True, project=None,
                            profile=None, browser_only=False)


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
    from html import escape

    from ..instance_ui import label

    badge = escape(label()).encode("utf-8")
    data = data.replace(b"<title>pedacito</title>",
                        "<title>pedacito — ".encode() + badge + b"</title>", 1)
    data = data.replace(b'<body data-view="chat">',
                        b'<body data-view="chat" data-instance="' + badge + b'">', 1)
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


_PROJECT_FILES_CACHE: dict[str, tuple[str, dict]] = {}


def project_files() -> dict:
    """The FILES tab list: the index's files when one is loaded, unioned with
    a bounded workspace scan (honouring `.pedacitoignore`/`.gitignore`) so
    files written since the last index still show up -- and the list works at
    all before the first index is built. `indexed` marks which entries the
    index knows."""
    with STATE.lock:
        root = STATE.root
        args = STATE.args
    idx = STATE.idx  # resolve lazy index outside STATE.lock
    indexed = sorted(idx.files) if idx is not None else []
    with STATE.lock:
        sig = STATE.files_signature()
    out = {
        "sig": sig,
        "indexed": indexed,
        "files": indexed,
        "truncated": False,
        "monorepo": {"tools": [], "packages": [], "workspaces": []},
        "monorepo_packages": [],
    }
    if root is None or not root.is_dir():
        return out
    cache_key = str(root)
    cached = _PROJECT_FILES_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig and len(cached[1].get("indexed", [])) == len(indexed):
        return dict(cached[1])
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
    monorepo = workspace.discover_monorepo_packages(root)
    out["monorepo"] = monorepo
    out["monorepo_packages"] = list(monorepo.get("packages") or [])
    _PROJECT_FILES_CACHE[cache_key] = (sig, out)
    return dict(out)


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
    cfg = STATE.cfg
    fallback = ((root / cfg.auto_plan_file)
                if (root is not None and cfg is not None
                    and str(getattr(cfg, "auto_plan_file", "") or ""))
                else None)
    # WP-9905A: `STATE.plan_path` can still point at a planner revision file
    # that was archived or removed after a run (self-hosting launch bug). A
    # stale pointer must never hide the project's active plan file or make
    # Save/Clear operate on a ghost, so fall back to the configured plan file
    # whenever the pointer is missing on disk.
    if path is not None and not Path(path).exists():
        path = fallback if (fallback is not None and fallback.exists()) else path
    elif path is None and fallback is not None and fallback.exists():
        path = fallback
    if path is None:
        return {"path": "", "exists": False, "text": "", "tasks": [],
                "mtime": 0, "version": ""}
    try:
        resolved = Path(path).resolve()
        st = resolved.stat()
        key = (str(resolved), st.st_mtime_ns, st.st_size)
        with _plan_cache_lock:
            hit = _plan_cache.get(key)
        if hit is not None:
            return dict(hit)          # shallow copy; callers never mutate it
        text = resolved.read_text(encoding="utf-8", errors="replace")
        mtime = st.st_mtime_ns
        # W022: the exact SHA-256 content-hash version token the plan editor
        # sends back on Save, so a stale edit is detected against the bytes the
        # editor actually loaded (matches `routes/jobs._plan_content_token`).
        version = hashlib.sha256(resolved.read_bytes()).hexdigest()
    except OSError:
        if (fallback is not None and fallback.exists()
                and Path(fallback) != Path(path)):
            path = fallback
            try:
                resolved = Path(path).resolve()
                st = resolved.stat()
                key = (str(resolved), st.st_mtime_ns, st.st_size)
                with _plan_cache_lock:
                    hit = _plan_cache.get(key)
                if hit is not None:
                    return dict(hit)
                text = resolved.read_text(encoding="utf-8", errors="replace")
                mtime = st.st_mtime_ns
                version = hashlib.sha256(resolved.read_bytes()).hexdigest()
            except OSError:
                return {"path": str(path), "exists": False, "text": "",
                        "tasks": [], "mtime": 0, "version": ""}
        else:
            return {"path": str(path), "exists": False, "text": "", "tasks": [],
                    "mtime": 0, "version": ""}
    shown = str(path)
    if root is not None:
        try:
            shown = resolved.relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    payload = {"path": shown, "exists": True, "text": text,
               "tasks": jobs.parse_plan(text), "mtime": mtime,
               "version": version}
    with _plan_cache_lock:
        _plan_cache[key] = payload
        if len(_plan_cache) > 8:
            _plan_cache.clear()
    return dict(payload)


# --- route registry ---------------------------------------------------------------

from .routes import ROUTE_DEFS, _ROUTE_ORDER, bind_routes

GET_ROUTES: dict = {}
POST_ROUTES: dict = {}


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

# A malformed JSON body is refused (400) on these routes instead of being
# treated as an empty request that could still write or decide something.
_STRICT_JSON_ROUTES = {"/api/settings/set", "/api/review/decide",
                       "/api/voice/transcribe", "/api/rate-limit/auto-resume"}

bind_routes(sys.modules[__name__])
_route_handlers = {(method, path): handler
                   for method, path, handler in ROUTE_DEFS}
for _path in _ROUTE_ORDER["GET"]:
    get(_path)(_route_handlers[("GET", _path)])
for _path in _ROUTE_ORDER["POST"]:
    post(_path)(_route_handlers[("POST", _path)])
for (_method, _path), _handler in _route_handlers.items():
    if _method == "GET" and _path not in GET_ROUTES:
        get(_path)(_handler)
    elif _method == "POST" and _path not in POST_ROUTES:
        post(_path)(_handler)

from .routes import jobs as _jobs_routes  # noqa: E402
if "/api/deps/status" not in GET_ROUTES:
    get("/api/deps/status")(_jobs_routes._deps_status)
if "/api/deps/cancel" not in POST_ROUTES:
    post("/api/deps/cancel")(_jobs_routes._deps_cancel)


# --- auto-backgrounded foreground command endpoints (WP-9906A) -------------
# `/api/runner/exec` returns the normal legacy result for short commands; a
# command still running past the threshold (default 5s) returns
# `{backgrounded: true, job_id, pid, status: "running", log_tail, ...}`.
# The GUI/TUI polls the live tail here and cancels the managed async job.
def _runner_job_root():
    root = getattr(STATE, "root", None)
    return Path(str(root)).resolve() if root else None


def _runner_job_snapshot(q, body=None):
    from .. import runner as _runner_mod
    root = _runner_job_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    raw = (q.get("id") or q.get("job_id") or [""])
    job_id = str((raw[0] if isinstance(raw, (list, tuple)) else raw) or "").strip()
    if not job_id:
        return 400, {"ok": False, "detail": "id is required."}
    try:
        tail_raw = (q.get("tail") or q.get("tail_lines") or ["40"])
        tail = int((tail_raw[0] if isinstance(tail_raw, (list, tuple))
                    else tail_raw) or 40)
    except (TypeError, ValueError):
        tail = 40
    tail = max(1, min(400, tail))
    info = _runner_mod.poll_background_command(root, job_id, tail_lines=tail)
    if info.get("status") == "unknown":
        return 404, {"ok": False, "detail": info.get("log_tail") or "No such job."}
    return 200, {"ok": True, "backgrounded": True, **info}


def _runner_job_cancel(q, body):
    from .. import runner as _runner_mod
    root = _runner_job_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    job_id = str(body.get("id") or body.get("job_id") or "").strip()
    if not job_id:
        return 400, {"ok": False, "detail": "id is required."}
    info = _runner_mod.cancel_background_command(root, job_id)
    if info.get("status") == "unknown":
        return 404, {"ok": False, "detail": info.get("log_tail") or "No such job."}
    return 200, {"ok": True, "backgrounded": True, "stopped": True, **info}


if "/api/runner/job" not in GET_ROUTES:
    get("/api/runner/job")(_runner_job_snapshot)
if "/api/runner/background" not in GET_ROUTES:
    get("/api/runner/background")(_runner_job_snapshot)
if "/api/runner/job/cancel" not in POST_ROUTES:
    post("/api/runner/job/cancel")(_runner_job_cancel)
if "/api/runner/background/cancel" not in POST_ROUTES:
    post("/api/runner/background/cancel")(_runner_job_cancel)


# --- the handler ------------------------------------------------------------------

_CLIENT_DISCONNECT = (
    BrokenPipeError,
    ConnectionAbortedError,
    ConnectionResetError,
)

# Per-request callbacks registered by a route handler to run only after the
# response has been fully written and flushed to the client.  Keeping this
# thread-local avoids cross-request bleed on the threaded HTTP server.
_AFTER_RESPONSE = threading.local()


def defer_after_response(callback) -> bool:
    """Run ``callback`` after the current route response is flushed.

    Returns True when queued for the active HTTP request, False when there is
    no active request (direct/embedded invocation) and the callback was run
    immediately to preserve the route's synchronous behavior.
    """
    queue = getattr(_AFTER_RESPONSE, "callbacks", None)
    if queue is None:
        callback()
        return False
    queue.append(callback)
    return True


class _Handler(BaseHTTPRequestHandler):
    server_version = "PedacitoGUI"

    def log_message(self, *a):
        pass

    def handle(self) -> None:
        try:
            super().handle()
        except _CLIENT_DISCONNECT:
            return

    def _static_cors_origin(self) -> str | None:
        """Return the safe `Access-Control-Allow-Origin` value for loopback
        static ES-module loads (`null` for PySide6 opaque origins or matching
        loopback origin), or None. Never called for `/api/*`."""
        origin = str(self.headers.get("Origin") or "").strip()
        if not origin:
            return None
        if origin == "null":
            return "null"
        parsed = urlparse(origin)
        addr = getattr(getattr(self, "server", None), "server_address", None)
        port = addr[1] if isinstance(addr, (tuple, list)) and len(addr) >= 2 else None
        if (parsed.scheme == "http"
                and parsed.hostname in ("127.0.0.1", "localhost", "::1")
                and (not port or parsed.port == port)):
            return origin
        return None

    def _headers(self, code: int, ctype: str, length: int | None,
                 cors_origin: str | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP)
        if cors_origin is not None:
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Origin", cors_origin)
        self.end_headers()

    def _send(self, code: int, body: bytes, ctype: str,
              cors_origin: str | None = None) -> bool:
        try:
            self._headers(code, ctype, len(body), cors_origin=cors_origin)
            self.wfile.write(body)
            self.wfile.flush()
            return True
        except _CLIENT_DISCONNECT:
            return False

    def _json(self, code: int, obj) -> bool:
        return self._send(code, json.dumps(obj, default=str).encode(),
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
        cors_origin = self._static_cors_origin() if name != "index.html" else None
        self._send(200, data, ctype, cors_origin=cors_origin)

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

        Read-only preview assets (images, scripts, styles, JSON, audio) also
        get `ACAO: *` + `CORP: cross-origin` so sandboxed canvases using
        `crossOrigin = 'anonymous'` can draw and inspect pixels safely without
        weakening same-origin API isolation."""
        self._serve_project_asset(rel, opaque_cors=True,
                                  preview_asset_cors=True)

    def _runner_preview(self, rel: str) -> None:
        """The Run tab's preview endpoint, with the same path-traversal gate
        as /preview/ but no HTML-page restriction: stylesheets, scripts,
        images, fonts, JSON, wasm and media all load from the project root.
        The sandboxed frame is an opaque origin, so ES-module imports need the
        same `Origin: null` CORS answer as /preview/ to load cleanly."""
        self._serve_project_asset(rel, opaque_cors=True)

    def _send_preview_headers(self, ctype: str, length: int, ext: str, *,
                              opaque_cors: bool = False,
                              preview_asset_cors: bool = False) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Content-Security-Policy", PREVIEW_CSP)
        if opaque_cors:
            self.send_header("Vary", "Origin")
            if (self.headers.get("Origin") or "") == "null":
                self.send_header("Access-Control-Allow-Origin", "null")
                if preview_asset_cors and ext in PREVIEW_ASSET_CORS_EXTS:
                    self.send_header("Cross-Origin-Resource-Policy", "cross-origin")
        self.end_headers()

    def _serve_project_asset(self, rel: str, opaque_cors: bool = False,
                             preview_asset_cors: bool = False) -> None:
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
        if opaque_cors and p.resolve() == (STATIC / "index.html").resolve():
            notice = (
                b"<!doctype html><html><head><meta charset='utf-8'>"
                b"<title>Preview unavailable</title></head>"
                b"<body style='font-family:sans-serif;padding:1.5rem;color:#ccc;background:#111'>"
                b"<p>Pedacito GUI cannot be previewed inside itself.</p></body></html>"
            )
            self._send_preview_headers(
                "text/html; charset=utf-8", len(notice), ".html",
                opaque_cors=opaque_cors,
                preview_asset_cors=preview_asset_cors)
            try:
                self.wfile.write(notice)
            except _CLIENT_DISCONNECT:
                return
            return
        ext = p.suffix.lower()
        ctype = (STATIC_TYPES.get(ext)
                 or mimetypes.guess_type(p.name)[0]
                 or "application/octet-stream")
        if ext == ".wasm" or ctype == "application/wasm":
            # Exact application/wasm MIME without a charset parameter.
            ctype = "application/wasm"
        elif ctype.startswith("text/") or ctype.endswith("javascript") \
                or ctype in ("image/svg+xml", "application/json"):
            ctype += "; charset=utf-8"
        limit = (MAX_LARGE_PREVIEW_ASSET_BYTES
                 if (opaque_cors and ext in LARGE_PREVIEW_ASSET_EXTS)
                 else MAX_PREVIEW_ASSET_BYTES)
        try:
            fh = p.open("rb")
        except OSError:
            self._send(404, b"not found", "text/plain")
            return
        try:
            with fh:
                try:
                    st_size = os.fstat(fh.fileno()).st_size
                except OSError:
                    self._send(404, b"not found", "text/plain")
                    return
                if st_size > limit:
                    self._send(413, b"file too large", "text/plain")
                    return
                if opaque_cors and ctype.startswith("text/html"):
                    try:
                        data = fh.read(MAX_PREVIEW_ASSET_BYTES + 1)
                    except OSError:
                        self._send(404, b"not found", "text/plain")
                        return
                    if len(data) > MAX_PREVIEW_ASSET_BYTES:
                        self._send(413, b"file too large", "text/plain")
                        return
                    from .routes.preview import with_preview_notices as _with_preview_notices
                    data = _with_preview_notices(data, lang=STATE.user_language())
                    data = _with_storage_shim(data)
                    self._send_preview_headers(
                        ctype, len(data), ext,
                        opaque_cors=opaque_cors,
                        preview_asset_cors=preview_asset_cors)
                    self.wfile.write(data)
                    return
                self._send_preview_headers(
                    ctype, st_size, ext,
                    opaque_cors=opaque_cors,
                    preview_asset_cors=preview_asset_cors)
                remaining = st_size
                while remaining > 0:
                    try:
                        chunk = fh.read(min(PREVIEW_STREAM_CHUNK_BYTES, remaining))
                    except OSError:
                        return
                    if not chunk:
                        return
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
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
                code, obj = _agents_route("GET", url.path, query, None)  # noqa: F821
                self._json(code, obj)
                return
            if url.path == "/api/sessions" or url.path.startswith("/api/sessions/"):
                code, obj = self._scoped_route(
                    query, _sessions_route, "GET", url.path, query, None)  # noqa: F821
                self._json(code, obj)
                return
            if url.path == "/api/worktrees" or url.path.startswith("/api/worktrees/"):
                code, obj = self._scoped_route(
                    query, _worktrees_route, "GET", url.path, query, None)  # noqa: F821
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
            query = parse_qs(url.query)
            if url.path == "/api/agents" or url.path.startswith("/api/agents/"):
                body = {}
                if url.path == "/api/agents":
                    self._discard_request_body()
                else:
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
                code, obj = _agents_route(  # noqa: F821
                    "POST", url.path, parse_qs(url.query), body)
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
                code, obj = self._scoped_route(
                    query, _worktrees_route, "POST", url.path, query, body)  # noqa: F821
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
                code, obj = self._scoped_route(
                    query, _sessions_route, "POST", url.path, query, body)  # noqa: F821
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

    def _scoped_route(self, query, fn, *args):
        """Run `fn(*args)` under the `X-Pedacito-Session` scope the request
        names, so a non-default tab acts on ITS project root (SEC-06)."""
        sid = self._resolve_request_session(query)
        if sid and REGISTRY.get(sid, create=False) is None:
            return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
        scope = gui_core.use_session_scope(sid)
        with scope:
            return fn(*args)

    def _call(self, route, query, body) -> None:
        sid = self._resolve_request_session(query)
        if sid and REGISTRY.get(sid, create=False) is None:
            self._json(404, {"ok": False, "detail": f"unknown session {sid!r}"})
            return
        scope = (session_ctx.use_session(session_ctx.SessionContext(session_id=sid))
                 if sid else contextlib.nullcontext())
        after: list = []
        _AFTER_RESPONSE.callbacks = after
        delivered = False
        try:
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
                delivered = self._send(code, bytes(raw), str(ctype))
                return
            code, obj = res
            delivered = self._json(code, obj)
        finally:
            if getattr(_AFTER_RESPONSE, "callbacks", None) is after:
                _AFTER_RESPONSE.callbacks = None
            if delivered:
                for callback in after:
                    try:
                        callback()
                    except Exception:
                        _LOG.exception("after-response callback failed")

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
            next_keepalive = time.monotonic() + 15.0
            while not bus.closed:
                # Poll the bus in short slices so a client that closed its
                # EventSource (tab switch/close/reload) is noticed promptly.
                # Writing to a half-closed TCP peer only fails after a second
                # keepalive (~30s), which stranded rapid-switch sockets/threads.
                events, resync = bus.wait(last, 0.25)
                if self._sse_client_gone():
                    return
                if resync:
                    self.wfile.write(b"event: resync\ndata: {}\n\n")
                    self.wfile.flush()
                    return
                if not events:
                    now = time.monotonic()
                    if now >= next_keepalive:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        next_keepalive = now + 15.0
                    continue
                next_keepalive = time.monotonic() + 15.0
                chunk = []
                for e in events:
                    last = e["seq"]
                    chunk.append(f"id: {e['seq']}\nevent: {e['type']}\n"
                                 f"data: {json.dumps(e, default=str)}\n\n")
                self.wfile.write("".join(chunk).encode())
                self.wfile.flush()
        except (*_CLIENT_DISCONNECT, OSError, ValueError):
            return

    def _sse_client_gone(self) -> bool:
        """True when the SSE client closed its end of the connection.

        The event loop only writes on keepalives/events, so a peer FIN would
        otherwise sit unnoticed (and half-closed writes can succeed once,
        leaving the handler/socket alive for ~30s). A non-consuming peek sees
        EOF immediately without stealing any pipelined request bytes."""
        try:
            if self.connection.fileno() < 0:
                return True
            readable, _w, _x = _select.select([self.connection], [], [], 0)
            if not readable:
                return False
            peek = self.connection.recv(1, _socket.MSG_PEEK)
            return peek == b""
        except (BlockingIOError, InterruptedError):
            return False
        except (OSError, ValueError, AttributeError):
            return True


def shutdown_server() -> None:
    """Stop serve_forever() from a thread other than the one running it.

    When the native PySide6 desktop shell is active, also close its windows so
    pressing Exit closes the whole desktop app cleanly. A failure in the event
    bus or desktop bridge is logged and never prevents the remaining teardown
    steps (desktop window close and ``serve_forever`` shutdown) from running."""
    try:
        STATE.bus.close()
    except Exception:
        _LOG.exception("shutdown_server: closing the GUI event bus failed")
    if DESKTOP_ACTIVE:
        time.sleep(0.08)
        try:
            from . import desktop as desktop_mod
            desktop_mod.close_windows()
        except Exception:
            _LOG.exception("shutdown_server: closing desktop windows failed")
    if _SERVER is not None:
        _SERVER.shutdown()


_PREBOUND_SERVER: LocalHTTPServer | None = None


def prebind_server(port: int = 0) -> LocalHTTPServer:
    """Bind the GUI server before an OS network-bind restriction activates."""
    global _PREBOUND_SERVER
    if _PREBOUND_SERVER is not None:
        return _PREBOUND_SERVER
    srv = create_server(port)
    _PREBOUND_SERVER = srv
    return srv


def close_prebound_server() -> None:
    """Close any pre-bound server if startup aborts before `run()`."""
    global _SERVER, _PREBOUND_SERVER
    srv = _PREBOUND_SERVER
    _PREBOUND_SERVER = None
    if srv is not None:
        try:
            srv.server_close()
        except Exception:
            pass
        if _SERVER is srv:
            _SERVER = None


def create_server(port: int = 0) -> LocalHTTPServer:
    """A bound (not yet serving) GUI server; `run` and the tests build on it."""
    global _SERVER
    srv = LocalHTTPServer(("127.0.0.1", port), _Handler)
    _SERVER = srv
    return srv


_SPLIT_BACKEND_URL_RE = re.compile(r"http://127\.0\.0\.1:\d+/?")
_SPLIT_READY_TIMEOUT = 25.0
_SPLIT_HEALTH_TIMEOUT = 10.0


def _is_gui_backend_process() -> bool:
    try:
        from .. import isolation
        return bool(isolation.is_gui_backend_process())
    except Exception:
        return False


def _split_backend_argv(port: int, open_browser: bool,
                        project: str | None, profile: str | None,
                        browser_only: bool) -> list[str]:
    argv = [sys.executable, "-m", "pedacito", "gui"]
    if project:
        argv.append(str(project))
    if profile:
        argv += ["--profile", str(profile)]
    argv += ["--port", str(int(port or 0))]
    # The confined backend never opens a browser or desktop shell.
    argv.append("--no-open")
    if browser_only:
        argv.append("--browser")
    return argv


def _split_backend_env() -> dict[str, str]:
    from .. import instances, isolation
    env = dict(os.environ)
    env[isolation.ENV_PROTECT_CONFIG] = "1"
    env[isolation.ENV_GUI_BACKEND] = "1"
    env.pop(isolation.ENV_PROTECT_CONFIG_WRAPPED, None)
    try:
        ident = instances.frozen_identity() or instances.get_instance_identity()
        if getattr(ident, "kind", "") == "named":
            env[instances.ENV_INSTANCE] = ident.name
    except Exception:
        pass
    return env


class _BackendProcessHandle:
    """Lightweight server-like handle for a split confined backend child.

    ``already_serving`` tells ``desktop._run_native_shell`` not to start a local
    serving thread; ``shutdown``/``server_close`` terminate the child's process
    group if a caller explicitly stops it.
    """

    already_serving = True

    def __init__(self, proc: subprocess.Popen, url: str) -> None:
        self.process = proc
        self.url = url
        parsed = urlparse(url)
        self.server_address = (
            parsed.hostname or "127.0.0.1",
            int(parsed.port or 0),
        )

    def serve_forever(self) -> None:
        try:
            self.process.wait()
        except Exception:
            pass

    def shutdown(self) -> None:
        try:
            from .. import isolation
            isolation.terminate_process_group(self.process)
        except Exception:
            pass

    def server_close(self) -> None:
        self.shutdown()


def _split_url_ready(url: str) -> bool:
    """True when the backend HTTP server answers a simple loopback request."""
    try:
        import urllib.request
        target = url.rstrip("/") + "/favicon.ico"
        with urllib.request.urlopen(target, timeout=2.0) as resp:
            return int(getattr(resp, "status", 200)) < 500
    except Exception:
        return False


def _run_split_backend(port: int = 0, open_browser: bool = True,
                       project: str | None = None,
                       profile: str | None = None,
                       browser_only: bool = False) -> int:
    """Parent shell: spawn the confined backend, wait for its URL, run shell."""
    from .. import isolation
    global DESKTOP_ACTIVE
    argv = _split_backend_argv(
        port, open_browser, project, profile, browser_only)
    env = _split_backend_env()
    spawn_argv = list(argv)
    try:
        backend_name = isolation.select_backend(
            isolation.MODE_PROTECT_CONFIG).backend
        if backend_name in ("seatbelt", "bwrap"):
            protected, write_roots = isolation.split_gui_protect_config_plan(
                project)
            wrapped_argv, _detail = isolation.wrap_protect_config_argv(
                argv, write_roots=write_roots,
                protected_paths=protected, backend=backend_name,
                network=True, cwd=os.getcwd())
            if wrapped_argv != argv:
                spawn_argv = wrapped_argv
                env[isolation.ENV_PROTECT_CONFIG_WRAPPED] = "1"
    except Exception as exc:
        print(f"ERROR: cannot prepare confined Pedacito backend: {exc}",
              file=sys.stderr)
        return 1
    try:
        proc = subprocess.Popen(
            spawn_argv, env=env, cwd=os.getcwd(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            **isolation.process_group_spawn_kwargs(),
        )
    except OSError as exc:
        print(f"ERROR: failed to start confined Pedacito backend: {exc}",
              file=sys.stderr)
        return 1

    url_box = {"url": ""}
    tail: list[str] = []
    state_lock = threading.Lock()
    ready = threading.Event()

    def _pump(stream) -> None:
        try:
            for line in iter(stream.readline, ""):
                if not line:
                    break
                text = line if line.endswith("\n") else line + "\n"
                with state_lock:
                    tail.append(text.rstrip("\n"))
                    if len(tail) > 30:
                        del tail[:-30]
                try:
                    sys.stderr.write(text)
                    sys.stderr.flush()
                except Exception:
                    pass
                if not url_box["url"]:
                    match = _SPLIT_BACKEND_URL_RE.search(line)
                    if match:
                        with state_lock:
                            url_box["url"] = match.group(0)
                        ready.set()
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    readers = [
        threading.Thread(target=_pump, args=(proc.stdout,),
                         name="pedacito-backend-stdout", daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr,),
                         name="pedacito-backend-stderr", daemon=True),
    ]
    for thread in readers:
        thread.start()

    def _tail_text() -> str:
        with state_lock:
            return " | ".join(tail[-4:])

    # Wait for the backend child to print its bound loopback URL.
    deadline = time.monotonic() + _SPLIT_READY_TIMEOUT
    url = ""
    while time.monotonic() < deadline:
        if ready.wait(0.1):
            with state_lock:
                url = url_box["url"]
            break
        if proc.poll() is not None:
            for thread in readers:
                thread.join(timeout=1.0)
            detail = _tail_text()
            print(
                "ERROR: confined Pedacito backend exited before it was ready "
                f"(exit {proc.returncode})"
                + (f": {detail}" if detail else ""),
                file=sys.stderr)
            return 1
    if not url:
        print(
            "ERROR: timed out waiting for the confined Pedacito backend URL",
            file=sys.stderr)
        isolation.terminate_process_group(proc)
        return 1

    # Verify the backend is actually accepting HTTP requests.
    health_deadline = time.monotonic() + _SPLIT_HEALTH_TIMEOUT
    healthy = False
    while time.monotonic() < health_deadline:
        if proc.poll() is not None:
            break
        if _split_url_ready(url):
            healthy = True
            break
        time.sleep(0.1)
    if not healthy:
        for thread in readers:
            thread.join(timeout=1.0)
        detail = _tail_text()
        print(
            "ERROR: confined Pedacito backend did not become HTTP-ready"
            + (f": {detail}" if detail else ""),
            file=sys.stderr)
        isolation.terminate_process_group(proc)
        return 1

    parent_terminating = threading.Event()
    desktop_mod = None
    desktop_result = None

    def _monitor() -> None:
        try:
            proc.wait()
        except Exception:
            return
        if parent_terminating.is_set():
            return
        # #exitBtn or a backend crash must close the native desktop shell.
        if desktop_mod is not None:
            try:
                desktop_mod.close_windows()
            except Exception:
                pass

    monitor = threading.Thread(target=_monitor,
                               name="pedacito-backend-monitor", daemon=True)
    monitor.start()

    prev_handlers: dict[int, object] = {}
    cleanup_registered = False

    def _cleanup_child() -> None:
        try:
            isolation.terminate_process_group(proc)
        except Exception:
            pass

    def _signal_handler(signum, frame):
        parent_terminating.set()
        _cleanup_child()
        if desktop_mod is not None:
            try:
                desktop_mod.close_windows()
            except Exception:
                pass
        sigint = getattr(__import__("signal"), "SIGINT", 2)
        sigterm = getattr(__import__("signal"), "SIGTERM", 15)
        if signum == sigint:
            if DESKTOP_ACTIVE:
                return
            raise KeyboardInterrupt
        if signum == sigterm:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(128 + int(signum))
        if not DESKTOP_ACTIVE:
            raise SystemExit(128 + int(signum))

    atexit.register(_cleanup_child)
    cleanup_registered = True
    try:
        import signal as _signal_mod
        if threading.current_thread() is threading.main_thread():
            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(_signal_mod, sig_name, None)
                if sig is None:
                    continue
                try:
                    prev_handlers[sig] = _signal_mod.signal(sig, _signal_handler)
                except (OSError, ValueError):
                    pass
    except Exception:
        pass

    try:
        if proc.poll() is not None:
            print(
                "ERROR: confined Pedacito backend exited before the desktop "
                f"shell launched (exit {proc.returncode})",
                file=sys.stderr)
            return 1
        if not browser_only:
            try:
                from . import desktop as desktop_mod
                DESKTOP_ACTIVE = True
                try:
                    handle = _BackendProcessHandle(proc, url)
                    desktop_result = desktop_mod.launch_desktop(
                        handle, url, project=project, profile=profile)
                finally:
                    DESKTOP_ACTIVE = False
            except Exception as exc:
                desktop_result = {"tier": 2, "native": False, "opened": False,
                                  "blocking": False, "reason": str(exc)}
        if desktop_result is not None and desktop_result.get("blocking") \
                and desktop_result.get("opened"):
            rc = proc.poll()
            if rc is not None and rc != 0 and not parent_terminating.is_set():
                print(
                    f"ERROR: confined Pedacito backend exited with code {rc}",
                    file=sys.stderr)
                return 1
            return 0
        if desktop_result is not None and desktop_result.get("reason") \
                and not browser_only:
            print(_desktop_notice(desktop_result["reason"]),
                  file=sys.stderr, flush=True)
        if open_browser and desktop_result is None and browser_only:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        elif open_browser and desktop_result is not None \
                and not (desktop_result.get("blocking")
                         and desktop_result.get("opened")):
            # Tier-2 fallback: the parent is unconfined, so the system
            # browser can be opened normally by the parent process.
            try:
                webbrowser.open(url)
            except Exception:
                pass
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                time.sleep(0.15)
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return 0
        if rc != 0 and not parent_terminating.is_set():
            print(
                f"ERROR: confined Pedacito backend exited with code {rc}",
                file=sys.stderr)
            return 1
        return 0
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 0
    finally:
        parent_terminating.set()
        _cleanup_child()
        try:
            monitor.join(timeout=2.0)
        except Exception:
            pass
        for thread in readers:
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass
        if cleanup_registered:
            try:
                atexit.unregister(_cleanup_child)
            except Exception:
                pass
        try:
            import signal as _signal_mod
            for sig, prev in prev_handlers.items():
                try:
                    _signal_mod.signal(sig, prev)
                except (OSError, ValueError):
                    pass
        except Exception:
            pass


def run(port: int = 0, open_browser: bool = True, project: str | None = None,
        profile: str | None = None, browser_only: bool = False,
        split_protect_config: bool = False) -> int:
    """Start the GUI server; block until Ctrl-C or the page's Exit button.
    `project` (and `profile`) open that folder as soon as the server is up.

    Unless `browser_only` is set, the 2-tier desktop launch ladder is attempted
    (`pedacito.gui.desktop.launch_desktop`): Tier 1 opens the native PySide6
    shell when `pedacito[desktop]` is installed; Tier 2 falls back to the
    default system browser (`webbrowser.open`).

    When ``split_protect_config`` is set (and we are not already the spawned
    ``PEDACITO_GUI_BACKEND=1`` child) the unconfined parent spawns a confined
    backend child, waits for its loopback URL, and launches the native desktop
    or browser against it.
    """
    global _RUN_ARGS, DESKTOP_ACTIVE, _PREBOUND_SERVER
    backend_child = _is_gui_backend_process()
    if backend_child:
        try:
            from .. import isolation
            isolation.arm_parent_death_signal()
        except Exception:
            pass
    if split_protect_config and not backend_child:
        return _run_split_backend(
            port=port, open_browser=open_browser, project=project,
            profile=profile, browser_only=browser_only)
    if _PREBOUND_SERVER is not None:
        srv = _PREBOUND_SERVER
        _PREBOUND_SERVER = None
    else:
        srv = create_server(port)
    _RUN_ARGS = SimpleNamespace(port=srv.server_address[1],
                                open_browser=open_browser,
                                project=project, profile=profile,
                                browser_only=browser_only)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"pedacito gui running at {url}  (Ctrl-C to stop)",
          file=sys.stderr, flush=True)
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
                   lambda job: jobs.open_project(path, profile or "", job=job))
    desktop_result = None
    if not browser_only and not backend_child:
        try:
            from . import desktop as desktop_mod
            DESKTOP_ACTIVE = True
            try:
                desktop_result = desktop_mod.launch_desktop(
                    srv, url, project=project, profile=profile)
            finally:
                DESKTOP_ACTIVE = False
        except Exception as exc:
            desktop_result = {"tier": 2, "native": False, "opened": False,
                              "blocking": False, "reason": str(exc)}
    if desktop_result is not None and desktop_result.get("blocking") \
            and desktop_result.get("opened"):
        # Tier 1: the native window opened and closed cleanly; the server has
        # already been shut down by launch().
        uninstall_permission_broker()
        uninstall_runner()
        uninstall_tee(originals)
        STATE.bus.close()
        return 0
    if not backend_child:
        _reason_text = str((desktop_result or {}).get("reason") or "").lower()
        confined = (_protect_config_confined() or bool(
            desktop_result and (desktop_result.get("skip_auto_open")
                                or desktop_result.get("no_open")))
            or "protect-config" in _reason_text or "protecting configuration"
            in _reason_text)
        if desktop_result is not None and desktop_result.get("reason"):
            if confined:
                fallback = (
                    "Desktop shell unavailable under --protect-config "
                    "({reason}); auto-open skipped because this process is "
                    "confined.").format(reason=desktop_result["reason"])
                print(" ".join(str(fallback).splitlines()).strip(),
                      file=sys.stderr)
            else:
                print(_desktop_notice(desktop_result["reason"]), file=sys.stderr)
        if open_browser and confined:
            # Under --protect-config (PR_SET_NO_NEW_PRIVS + read-only ~/.config)
            # spawning a browser from this confined process crashes Chromium /
            # Brave (SingletonLock + Wayland socket access). Behave like
            # --no-open and print a clear clickable URL instead.
            try:
                lang = STATE.user_language()
            except Exception:
                lang = "en"
            note = i18n.t("gui.protect_config.open_in_browser", lang=lang,
                          url=url)
            if note == "gui.protect_config.open_in_browser":
                note = ("Auto-open skipped because --protect-config confines "
                        "this process; open this URL in your browser: " + url)
            note = " ".join(str(note).splitlines()).strip()
            print(note, file=sys.stderr)
            print(f"Open in browser: {url}", file=sys.stdout)
        elif open_browser:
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
    return 0


def _protect_config_confined() -> bool:
    """True when this process has --protect-config active (configured paths)."""
    try:
        from .. import isolation
        return bool(isolation.protected_config_paths())
    except Exception:
        return False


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
