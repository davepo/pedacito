"""Files routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403
from ... import select as select_mod  # noqa: F401  (WP-9013 index scope)

@get("/api/files")
def _files(q, body=None):
    refresh = str((q or {}).get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
    if refresh:
        try:
            _PROJECT_FILES_CACHE.clear()
        except Exception:
            pass
        with STATE.lock:
            STATE.index_gen += 1
    return 200, project_files()


@get("/api/workspace/packages")
def _workspace_packages(q, body=None):
    """Static monorepo package discovery (pnpm, nx, turbo) for the open project."""
    root, _idx = _active_context()
    if root is None or not Path(root).is_dir():
        return 200, {
            "ok": True,
            "root": "",
            "tools": [],
            "packages": [],
            "workspaces": [],
        }
    info = workspace.discover_monorepo_packages(root)
    return 200, {
        "ok": True,
        "root": str(root),
        **info,
    }

def _active_context():
    """(root, index) for read-only context endpoints, lock-safe when present.

    Only snapshot `root` under STATE.lock; resolving `.idx` may trigger the
    lazy index loader (which takes `_lazy_index_lock`), so it must run
    outside STATE.lock to avoid a lock-order inversion."""
    lock = getattr(STATE, "lock", None)
    if lock is not None:
        with lock:
            root = getattr(STATE, "root", None)
    else:
        root = getattr(STATE, "root", None)
    return root, getattr(STATE, "idx", None)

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
        with session_store.SessionStore(root, read_only=True) as store:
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

# Active `/api/image/generate` requests keyed by their client-supplied
# `cancel_id`; `/api/image/cancel` sets the matching event and client
# disconnects are detected from the request socket while the model loads.
_IMAGE_GENERATE_CANCELS: dict = {}
_IMAGE_GENERATE_LOCK = threading.Lock()


def _find_request_socket():
    """The socket of the HTTP handler currently calling this route, if any."""
    try:
        frame = sys._getframe(1)
    except Exception:
        return None
    while frame is not None:
        handler = frame.f_locals.get("self")
        if isinstance(handler, BaseHTTPRequestHandler):
            return getattr(handler, "connection", None)
        frame = frame.f_back
    return None


class _ImageCancelWatcher:
    """Cancel-event adapter that also notices a disconnected HTTP client."""

    def __init__(self, event, sock=None):
        self._event = event
        self._sock = sock

    def set(self) -> None:
        self._event.set()

    def clear(self) -> None:
        self._event.clear()

    def is_set(self) -> bool:
        if self._event.is_set():
            return True
        sock = self._sock
        if sock is None:
            return False
        try:
            import select as _select
            import socket as _socket
            if sock.fileno() < 0:
                return True
            readable, _w, _x = _select.select([sock], [], [], 0)
            if readable:
                try:
                    peek = sock.recv(1, _socket.MSG_PEEK)
                except (BlockingIOError, InterruptedError):
                    return False
                except OSError:
                    return True
                if not peek:
                    return True
        except (OSError, ValueError, AttributeError):
            return True
        return False


def _normalize_gui_image_output_path(raw: str, *, scratchpad: bool):
    """Validate and normalize the GUI ImageGen Save path BEFORE generation.

    Scratchpad saves stay under `.pedacito/images/` (a bare name is placed
    there, while an explicit safe `.pedacito/images/...` path is kept as-is).
    Traversal, absolute paths, and VCS/Pedacito state paths are refused here
    so no image request is ever sent for a doomed path.
    """
    cleaned = str(raw or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return None
    if cleaned.startswith(("/", "~")) or (
            len(cleaned) > 1 and cleaned[1] == ":") or any(
                part == ".." for part in cleaned.split("/")):
        raise ValueError(
            "refused: output path must stay inside the workspace")
    low = cleaned.lower()
    in_pedacito_images = (low.startswith(".pedacito/images/")
                          and len(cleaned.split("/")) >= 3
                          and bool(cleaned.rsplit("/", 1)[-1]))
    in_vcs_state = (low.startswith((".git/", ".pedacito/"))
                    or "/.git/" in "/" + low
                    or "/.pedacito/" in "/" + low)
    if scratchpad:
        if in_pedacito_images:
            return cleaned
        if in_vcs_state:
            raise ValueError(
                f"refused: `{cleaned}` is VCS/Pedacito state "
                "(.git/ and .pedacito/ are never written by the model)")
        name = Path(cleaned).name
        if not name:
            raise ValueError("refused: output path must name a file")
        return str(Path(".pedacito") / "images" / name)
    # Workspace: `.pedacito/images/...` is the generated-image area; other
    # `.git/`/`.pedacito/` paths stay refused before any server call.
    if in_vcs_state and not in_pedacito_images:
        raise ValueError(
            f"refused: `{cleaned}` is VCS/Pedacito state "
            "(.git/ and .pedacito/ are never written by the model)")
    return cleaned


@post("/api/image/generate")
def _image_generate(q, body):
    """Generate one image using a configured image profile and save it inside
    the active workspace (or scratchpad `.pedacito/images/` when no project is
    open)."""
    from .. import config as config_mod
    from .. import imagegen

    body = body or {}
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
    cancel_id = str(body.get("cancel_id") or "").strip()

    scratchpad = STATE.root is None
    if output_path:
        try:
            output_path = _normalize_gui_image_output_path(
                output_path, scratchpad=scratchpad)
        except ValueError as e:
            return 400, {"ok": False, "detail": str(e)}

    root = _effective_root()
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None:
        cfg = config_mod.load(root=root, require_hardware=False,
                              warn_budgets=False)

    if output_path:
        try:
            early_dest = security.resolve_safe_path(root, output_path)
            try:
                early_rel = early_dest.relative_to(root.resolve()).as_posix()
            except (ValueError, OSError):
                early_rel = str(early_dest)
            imagegen._validate_image_destination(
                cfg, root.resolve(), early_dest, early_rel,
                output_path_supplied=True)
        except security.SecurityError as e:
            return 403, {"ok": False, "detail": str(e)}
        except imagegen.ImageGenError as e:
            return 400, {"ok": False, "detail": str(e)}

    cancel_event = threading.Event()
    cancel_key = cancel_id or f"__anon_{id(cancel_event)}"
    with _IMAGE_GENERATE_LOCK:
        _IMAGE_GENERATE_CANCELS[cancel_key] = cancel_event
    watcher = _ImageCancelWatcher(cancel_event, _find_request_socket())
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
            cancel_event=watcher,
        )
    except security.SecurityError as e:
        return 403, {"ok": False, "detail": str(e)}
    except imagegen.ImageGenError as e:
        return 400, {"ok": False, "detail": str(e)}
    finally:
        with _IMAGE_GENERATE_LOCK:
            _IMAGE_GENERATE_CANCELS.pop(cancel_key, None)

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

@post("/api/image/cancel")
def _image_cancel(q, body=None):
    """Signal cancellation of an in-flight `/api/image/generate` request."""
    body = body or {}
    cancel_id = str(body.get("cancel_id") or "").strip()
    with _IMAGE_GENERATE_LOCK:
        if cancel_id:
            events = [_IMAGE_GENERATE_CANCELS.get(cancel_id)]
        else:
            events = list(_IMAGE_GENERATE_CANCELS.values())
    hit = False
    for ev in events:
        if ev is not None:
            ev.set()
            hit = True
    return 200, {"ok": True, "cancelled": hit}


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


def _parse_command_template(raw: str, fallback_name: str) -> tuple[str, str]:
    """Extract (description, body) from a `.pedacito/commands/*.md` template."""
    text = str(raw or "").replace("\r\n", "\n")
    desc = ""
    body = text
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        end_idx = -1
        for i in range(1, min(len(lines), 40)):
            if lines[i].strip() == "---":
                end_idx = i
                break
        if end_idx > 0:
            for fm_line in lines[1:end_idx]:
                if ":" in fm_line:
                    k, v = fm_line.split(":", 1)
                    if k.strip().lower() == "description":
                        desc = v.strip().strip("\"'")[:140]
            body = "\n".join(lines[end_idx + 1:]).lstrip("\n")
    if not desc:
        for ln in body.split("\n"):
            s = ln.strip()
            if not s:
                continue
            if s.startswith("#"):
                s = s.lstrip("#").strip()
            desc = s[:140]
            break
    if not desc:
        desc = f"Custom command /{fallback_name}"
    return desc, body.strip()


def _scan_commands_dir(base_dir: Path, scope: str, seen: dict[str, dict]) -> None:
    """Scan one bounded commands directory (`*.md`) into `seen`."""
    if not base_dir.is_dir():
        return
    try:
        resolved_base = base_dir.resolve()
    except OSError:
        return
    try:
        candidates = sorted(resolved_base.rglob("*.md"))
    except OSError:
        return
    for path in candidates:
        if len(seen) >= 100:
            break
        try:
            resolved = security.resolve_safe_path(resolved_base, path)
        except (security.SecurityError, OSError, ValueError):
            continue
        if not resolved.is_file() or security.is_sensitive_path(resolved):
            continue
        try:
            rel = resolved.relative_to(resolved_base).with_suffix("")
        except ValueError:
            continue
        name = rel.as_posix().strip("/")
        if not name or name.startswith("."):
            continue
        try:
            with resolved.open("rb") as fh:
                raw_bytes = fh.read(65_536)
        except OSError:
            continue
        if b"\x00" in raw_bytes:
            continue
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        desc, body = _parse_command_template(raw_text, name)
        seen[name] = {
            "name": name,
            "slash": "/" + name,
            "scope": scope,
            "description": safety.redact(desc),
            "body": safety.redact(body),
        }


def _scan_package_commands(packages_root: Path, scope: str,
                           seen: dict[str, dict]) -> None:
    """Scan `<packages_root>/*/commands/*.md` safely into `seen`."""
    if not packages_root.is_dir():
        return
    try:
        resolved_pkg_root = packages_root.resolve()
        children = sorted(resolved_pkg_root.iterdir())
    except OSError:
        return
    for pkg_dir in children:
        if len(seen) >= 100:
            break
        if pkg_dir.name.startswith("."):
            continue
        try:
            safe_pkg = security.resolve_safe_path(resolved_pkg_root, pkg_dir)
        except (security.SecurityError, OSError, ValueError):
            continue
        if not safe_pkg.is_dir() or security.is_sensitive_path(safe_pkg):
            continue
        _scan_commands_dir(safe_pkg / "commands", scope, seen)


@get("/api/commands")
def _commands_list(q, body=None):
    """Custom slash command templates from `~/.config/pedacito/commands/*.md`,
    `<USER_STATE_DIR>/packages/*/commands/*.md`, `<root>/.pedacito/commands/*.md`,
    and `<root>/.pedacito/packages/*/commands/*.md` (project overrides user)."""
    root, _idx = _active_context()
    seen: dict[str, dict] = {}
    _scan_package_commands(config_mod.USER_STATE_DIR / "packages", "user", seen)
    user_dir = config_mod.USER_CONFIG.parent / "commands"
    _scan_commands_dir(user_dir, "user", seen)
    if root is not None:
        _scan_package_commands(
            Path(root) / ".pedacito" / "packages", "project", seen)
        _scan_commands_dir(
            Path(root) / ".pedacito" / "commands", "project", seen)
    items = sorted(seen.values(), key=lambda c: c["name"].lower())[:100]
    return 200, {"ok": True, "commands": items}


