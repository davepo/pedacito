"""Preview routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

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

_PREVIEW_INSPECT_MAX_BYTES = 512 * 1024
_PREVIEW_INSPECT_MAX_FILES = 100
_PREVIEW_STORAGE_RE = re.compile(
    r"\b(?:localStorage|sessionStorage|indexedDB|document\.cookie)\b|<form\b",
    re.IGNORECASE,
)
_HTML_BODY_OPEN_RE = re.compile(rb"<body\b[^>]*>", re.IGNORECASE)
_HTML_BODY_CLOSE_RE = re.compile(rb"</body>", re.IGNORECASE)


def _sandbox_storage_notice(lang: str = "en") -> str:
    norm = i18n.normalize_lang(lang or "en")
    if norm == "es":
        return (
            "Almacenamiento temporal del entorno aislado: los datos del "
            "navegador (localStorage, sessionStorage, cookies) en esta vista "
            "previa son efímeros y solo en memoria; recargar o cerrar la vista "
            "no conserva almacenamiento duradero de producción."
        )
    return (
        "Temporary sandbox storage: browser storage (localStorage, "
        "sessionStorage, cookies) in this preview is ephemeral and in-memory "
        "only — refreshing or closing does not persist durable production "
        "storage."
    )


def _cdn_blocked_notice(urls: list[str], lang: str = "en") -> str:
    norm = i18n.normalize_lang(lang or "en")
    shown = ", ".join(urls[:4])
    if len(urls) > 4:
        shown += f" (+{len(urls) - 4})"
    if norm == "es":
        return (
            f"El entorno aislado de vista previa sin conexión bloqueó "
            f"dependencias externas de CDN ({shown}). Usa archivos locales del "
            f"proyecto."
        )
    return (
        f"Offline preview sandbox blocked external CDN dependency ({shown}). "
        f"Bundle or serve local project assets instead."
    )


def _is_external_cdn_url(raw_url: str) -> bool:
    url = str(raw_url or "").strip()
    if not url:
        return False
    low = url.lower()
    if low.startswith(("http://", "https://")):
        parsed = urlparse(url)
    elif url.startswith("//") and not url.startswith("///"):
        parsed = urlparse("https:" + url)
    else:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    return host not in ("127.0.0.1", "localhost", "::1")


def inspect_preview_html(source: bytes | str, lang: str = "en") -> dict:
    """Inspect a previewed HTML page for blocked external CDN dependencies
    (W070) and browser-storage/form usage requiring temporary sandbox
    disclosure (W099)."""
    from html.parser import HTMLParser

    text = (
        source.decode("utf-8", errors="replace")
        if isinstance(source, (bytes, bytearray))
        else str(source or "")
    )
    blocked_cdns: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    class _TagScanner(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)

        def handle_starttag(self, tag, attrs):
            t = str(tag or "").lower()
            if t not in ("script", "link"):
                return
            attr_map = {str(k or "").lower(): (str(v or "").strip() if v is not None else "")
                        for k, v in attrs}
            attr_name = "src" if t == "script" else "href"
            url = attr_map.get(attr_name, "")
            if not _is_external_cdn_url(url):
                return
            key = (t, url)
            if key in seen:
                return
            seen.add(key)
            entry = {"tag": t, "attr": attr_name, "url": url}
            if t == "link" and attr_map.get("rel"):
                entry["rel"] = attr_map["rel"]
            blocked_cdns.append(entry)

    try:
        _TagScanner().feed(text)
        _TagScanner().close()
    except Exception:
        pass

    uses_storage = bool(_PREVIEW_STORAGE_RE.search(text))
    storage_notice = _sandbox_storage_notice(lang)
    notices: list[dict] = []
    if blocked_cdns:
        urls = [item["url"] for item in blocked_cdns]
        notices.append({
            "code": "W070",
            "kind": "blocked_cdn",
            "urls": urls,
            "message": _cdn_blocked_notice(urls, lang),
        })
    if uses_storage:
        notices.append({
            "code": "W099",
            "kind": "temporary_storage",
            "message": storage_notice,
        })
    return {
        "blocked_cdns": blocked_cdns,
        "uses_storage": uses_storage,
        "storage_notice": storage_notice,
        "notices": notices,
    }


def with_preview_notices(data: bytes, lang: str = "en") -> bytes:
    """Inject a non-intrusive offline sandbox notice banner into previewed HTML
    when external CDN dependencies are blocked (W070) or browser storage/forms
    are present (W099). Pages with neither are returned untouched."""
    import html as html_mod

    info = inspect_preview_html(data, lang=lang)
    notices = info.get("notices") or []
    if not notices:
        return data
    codes = ",".join(str(n["code"]) for n in notices)
    parts = [html_mod.escape(str(n["message"])) for n in notices]
    norm = i18n.normalize_lang(lang or "en")
    dismiss_label = "Cerrar aviso" if norm == "es" else "Dismiss"
    banner = (
        f'<div id="pedacito-preview-notice" data-pedacito-preview-notice="true" '
        f'data-notice-codes="{html_mod.escape(codes, quote=True)}" role="status" '
        f'style="position:sticky;top:0;z-index:2147483647;'
        f'font-family:system-ui,-apple-system,sans-serif;font-size:12px;'
        f'line-height:1.4;padding:6px 10px;background:#fef3c7;color:#78350f;'
        f'border-bottom:1px solid #f59e0b;display:flex;gap:8px;'
        f'align-items:center;justify-content:space-between;">'
        f'<span>{" ".join(parts)}</span>'
        f'<button type="button" aria-label="{html_mod.escape(dismiss_label, quote=True)}" '
        f'onclick="var p=this.parentNode;if(p&&p.parentNode)p.parentNode.removeChild(p);" '
        f'style="background:transparent;border:1px solid #d97706;color:#78350f;'
        f'border-radius:4px;padding:1px 6px;cursor:pointer;font-size:11px;">'
        f'{html_mod.escape(dismiss_label)}</button></div>'
    ).encode("utf-8")
    body_open = _HTML_BODY_OPEN_RE.search(data)
    if body_open:
        return data[:body_open.end()] + banner + data[body_open.end():]
    body_close = _HTML_BODY_CLOSE_RE.search(data)
    if body_close:
        return data[:body_close.start()] + banner + data[body_close.start():]
    return data + banner


@get("/api/preview")
def _preview_list(q, body=None):
    """The HTML pages the Live Preview tab can frame ([] when no project is
    open). Reuses the Files-tab listing so newly written pages show up too."""
    try:
        lang = STATE.user_language()
    except Exception:
        lang = "en"
    storage_notice = _sandbox_storage_notice(lang)
    root = STATE.root
    if root is None:
        return 200, {
            "files": [],
            "blocked_cdns": {},
            "storage_pages": [],
            "notices": {},
            "sandbox_storage_notice": storage_notice,
        }
    refresh = str((q or {}).get("refresh", ["0"])[0] or "0").lower() in (
        "1", "true", "yes")
    # Preview always re-reads the files cache so a newly created index.html /
    # web entry page (possibly inside a subdirectory) appears immediately.
    try:
        _PROJECT_FILES_CACHE.clear()
    except Exception:
        pass
    if refresh:
        with STATE.lock:
            STATE.index_gen += 1
    try:
        listing = project_files()
    except Exception:
        listing = {"files": []}
    files = sorted(
        f for f in listing.get("files", [])
        if str(f).lower().endswith((".html", ".htm"))
    )
    blocked_cdns: dict[str, list[dict[str, str]]] = {}
    storage_pages: list[str] = []
    notices: dict[str, list[dict]] = {}
    for rel in files[:_PREVIEW_INSPECT_MAX_FILES]:
        p = _within(root, rel)
        if p is None or not p.is_file() or security.is_sensitive_path(p):
            continue
        try:
            with p.open("rb") as fh:
                raw = fh.read(_PREVIEW_INSPECT_MAX_BYTES)
        except OSError:
            continue
        info = inspect_preview_html(raw, lang=lang)
        if info["blocked_cdns"]:
            blocked_cdns[rel] = info["blocked_cdns"]
        if info["uses_storage"]:
            storage_pages.append(rel)
        if info["notices"]:
            notices[rel] = info["notices"]
    return 200, {
        "files": files,
        "blocked_cdns": blocked_cdns,
        "storage_pages": storage_pages,
        "notices": notices,
        "sandbox_storage_notice": storage_notice,
    }

@get("/api/fs")
def _fs(q, body=None):
    return 200, list_dir(q.get("path", [""])[0],
                         q.get("files", ["0"])[0] == "1",
                         q.get("hidden", ["0"])[0] == "1")

