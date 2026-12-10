"""Files routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403
from ... import select as select_mod  # noqa: F401  (WP-9013 index scope)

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

# --- Index Scope & .pedacitoignore picker (WP-9013) ----------------------------
# NOTE for routes/__init__.py: register '/api/index/scope' in _ROUTE_ORDER
# (GET and POST) so server.py binds these handlers.

@get("/api/index/scope")
def _index_scope_get(q, body=None):
    """Folder-tree preview of the index scope: per-folder file counts,
    ignored status/reason and estimated token weight, plus the current
    `.pedacitoignore` / `.gitignore` rules and the built-in defaults."""
    root, _idx = _active_context()
    if root is None:
        raise ConfigError("No project is open.")
    depth = _opt_int((q.get("depth") or [""])[0])
    try:
        payload = select_mod.index_scope_tree(
            root, max_depth=3 if depth is None else depth)
    except (OSError, ValueError) as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, {"ok": True, **payload}

@post("/api/index/scope")
def _index_scope_post(q, body):
    """Update `.pedacitoignore` (add/remove rules, include paths, presets)
    and, with `reindex: true`, kick off a structural (no-summary) reindex so
    the new scope applies immediately."""
    root, _idx = _active_context()
    if root is None:
        raise ConfigError("No project is open.")
    body = body or {}
    try:
        result = select_mod.update_pedacitoignore(
            root,
            add_ignores=body.get("add_ignores") or body.get("add") or (),
            remove_ignores=body.get("remove_ignores") or body.get("remove") or (),
            include_paths=body.get("include_paths") or body.get("include") or (),
            preset=str(body.get("preset") or ""))
    except (ValueError, security.SecurityError) as e:
        return 400, {"ok": False, "detail": str(e)}
    except OSError as e:
        return 500, {"ok": False, "detail": str(e)}
    out = {"ok": True, **result}
    if body.get("reindex"):
        # Same structural Quick-Index path as POST /api/index: no model
        # calls, cached summaries reused, runs in the single job slot.
        empty = jobs.empty_workspace_index()
        if empty is not None:
            out["reindex"] = {"started": True, "synchronous": True, **empty}
        else:
            job = jobs.spawn(
                "index", "reindexing after index-scope change",
                lambda job: jobs.build_index(job, False))
            out["reindex"] = (
                {"started": True, "job": job.id} if job is not None else
                {"started": False,
                 "detail": "Another job is running. Wait for it or press Stop."})
    return 200, out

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

