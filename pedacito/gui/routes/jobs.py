"""Jobs routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

import importlib

from . import get, post
from ._context import *  # noqa: F403

def _busy_reply(job):
    return (202, {"ok": True, "job": job.id}) if job else (
        409, {"ok": False, "detail": "Another job is running. Wait for it "
              "or press Stop."})

# W100: server-side idempotency for the run/chat submit endpoints. A double
# click or a retry after a lost HTTP ack replays the same `idempotency_key`;
# instead of spawning a second billable job and echoing a second user message,
# we return the already-accepted response. Bounded per-session TTL cache.
_IDEMPOTENCY_LOCK = threading.Lock()
_IDEMPOTENCY: dict[tuple[str, str], tuple[float, tuple]] = {}
_IDEMPOTENCY_TTL = 300.0
_IDEMPOTENCY_MAX = 512


def _idempotency_lookup(sid: str, key: str):
    if not key:
        return None
    now = time.monotonic()
    with _IDEMPOTENCY_LOCK:
        entry = _IDEMPOTENCY.get((sid, key))
        if entry is None:
            return None
        at, response = entry
        if now - at <= _IDEMPOTENCY_TTL:
            return response
        _IDEMPOTENCY.pop((sid, key), None)
    return None


def _idempotency_store(sid: str, key: str, response) -> None:
    if not key:
        return
    now = time.monotonic()
    with _IDEMPOTENCY_LOCK:
        _IDEMPOTENCY[(sid, key)] = (now, response)
        if len(_IDEMPOTENCY) > _IDEMPOTENCY_MAX:
            oldest = sorted(
                _IDEMPOTENCY.items(), key=lambda kv: kv[1][0]
            )[:_IDEMPOTENCY_MAX // 2]
            for stale in oldest:
                _IDEMPOTENCY.pop(stale[0], None)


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
    body = body or {}
    title = str(body.get("title") or "").strip()[:120]
    # B14: honour an optional `profile` so a new tab is bound to the requested
    # profile's isolated session/LLMClient (validated here, never silently
    # falling back to the current/default tab's profile).
    profile = str(body.get("profile") or "").strip()
    # C2: `activate` (default true) switches the active tab to the new session
    # atomically and reports it, so the caller can route the next message here.
    activate = body.get("activate", True) is not False
    try:
        st = REGISTRY.create_session(title=title, profile=profile,
                                     activate=activate)
    except (ValueError, config_mod.ConfigError) as exc:
        return 400, {"ok": False, "detail": str(exc)}
    active_id = REGISTRY.active_id()
    resolved_profile = (
        str(getattr(st.cfg, "active_profile", "") or "") or st.profile_request
        or profile or (getattr(REGISTRY.default(), "profile_request", "") or ""))
    return 200, {"ok": True, "session_id": st.session_id,
                 "active_session_id": active_id, "profile": resolved_profile,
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

DESKTOP_ACTIVE = False

@get("/api/desktop/capabilities")
def _desktop_capabilities(q, body=None):
    """The native-desktop capabilities for the page (all-false in a browser)."""
    if DESKTOP_ACTIVE:
        from pedacito.gui import desktop as desktop_mod
        caps = desktop_mod.active_capabilities()
        if caps is not None:
            return 200, caps
        return 200, {"desktop": True, "native_pickers": True,
                     "drag_drop_paths": True, "popouts": True}
    return 200, {"desktop": False, "native_pickers": False,
                 "drag_drop_paths": False, "popouts": False}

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

@get("/api/deps")
def _deps(q, body=None):
    """Live status of every optional extra (no subprocess beyond local
    install-method detection; nothing is installed)."""
    from .. import deps as deps_mod
    return 200, {"ok": True,
                 "extras": [deps_mod.status_to_dict(s)
                            for s in deps_mod.all_extras_status()]}

_DEPS_LOCK = threading.Lock()
_DEPS_STATE: dict = {
    "running": False,
    "name": "",
    "argv": [],
    "lines": [],
    "ok": None,
    "returncode": None,
    "detail": "",
    "started_at": 0.0,
    "finished_at": 0.0,
    "cancel": None,
    "post_install_argv": [],
    "post_install_notice": "",
}


def _deps_status_snapshot() -> dict:
    with _DEPS_LOCK:
        running = bool(_DEPS_STATE["running"])
        started = float(_DEPS_STATE["started_at"] or 0.0)
        lines = list(_DEPS_STATE["lines"])
        return {
            "ok": True,
            "running": running,
            "name": _DEPS_STATE["name"],
            "argv": list(_DEPS_STATE["argv"]),
            "lines": lines,
            "output": "\n".join(lines),
            "done": (not running) and started > 0.0,
            "success": _DEPS_STATE["ok"],
            "returncode": _DEPS_STATE["returncode"],
            "detail": _DEPS_STATE["detail"],
            "started_at": started,
            "finished_at": float(_DEPS_STATE["finished_at"] or 0.0),
            "post_install_argv": list(_DEPS_STATE.get("post_install_argv") or []),
            "post_install_notice": str(_DEPS_STATE.get("post_install_notice") or ""),
        }


@get("/api/deps/status")
def _deps_status(q, body=None):
    return 200, _deps_status_snapshot()


@post("/api/deps/cancel")
def _deps_cancel(q, body=None):
    with _DEPS_LOCK:
        running = bool(_DEPS_STATE["running"])
        cancel = _DEPS_STATE.get("cancel")
        if running and cancel is not None:
            cancel.set()
            return 200, {"ok": True, "cancelled": True}
    return 200, {"ok": True, "cancelled": False}


def _chromium_post_install_info() -> tuple[list[str], str]:
    argv = [sys.executable, "-m", "playwright", "install", "chromium"]
    notice = (
        f"Run `{sys.executable} -m playwright install chromium` "
        "to download the Chromium browser binary."
    )
    return argv, notice


@post("/api/deps/install")
def _deps_install(q, body=None):
    """Install one extra (or consent-gated post-install step) asynchronously.
    Confirmation-gated in Settings: the page asks the user to confirm, then
    posts `{name, confirm: true}` or `{post_install: "browser", confirm: true}`.
    `dry_run` returns the argv list without running it. Never runs a shell."""
    from .. import deps as deps_mod
    body = body or {}
    post_install = str(body.get("post_install") or "").strip().lower()
    raw_name = str(body.get("name") or body.get("extra") or "").strip().lower()
    confirm = bool(body.get("confirm"))
    dry_run = bool(body.get("dry_run"))
    timeout_s = int(body.get("timeout_s") or 300) or 300

    is_chromium_post = False
    if post_install:
        if post_install not in ("browser", "full", "chromium", "playwright-chromium"):
            return 400, {"ok": False,
                         "detail": f"unknown post_install {post_install!r}"}
        is_chromium_post = True
    elif raw_name == "playwright-chromium":
        is_chromium_post = True
        post_install = "browser"

    if is_chromium_post:
        name = "playwright-chromium"
        argv, _ = _chromium_post_install_info()
        if dry_run:
            return 200, {"ok": True, "refused": False, "dry_run": True,
                         "name": name, "post_install": post_install,
                         "argv": argv}
        if not confirm:
            return 200, {"ok": False, "refused": True, "name": name,
                         "post_install": post_install, "argv": argv,
                         "detail": "Installation needs confirmation: pass "
                                   "confirm=True to install, or dry_run=True "
                                   "to preview."}
    else:
        name = raw_name
        if name not in deps_mod.EXTRAS:
            return 400, {"ok": False,
                         "detail": f"unknown extra {name!r} "
                                   f"(extras: {', '.join(deps_mod.EXTRAS)})"}
        if dry_run or not confirm:
            result = deps_mod.install_extra(name, confirm=confirm,
                                            dry_run=dry_run,
                                            timeout_s=timeout_s)
            return 200, {"ok": result["ok"], **result}
        status = deps_mod.extra_status(name)
        argv = list(status.install_argv)

    cancel = threading.Event()
    with _DEPS_LOCK:
        if _DEPS_STATE["running"]:
            return 409, {"ok": False,
                         "detail": "An extra installation is already running."}
        prev_post_argv = list(_DEPS_STATE.get("post_install_argv") or [])
        prev_post_notice = str(_DEPS_STATE.get("post_install_notice") or "")
        _DEPS_STATE.update({
            "running": True,
            "name": name,
            "argv": argv,
            "lines": [],
            "ok": None,
            "returncode": None,
            "detail": "",
            "started_at": time.time(),
            "finished_at": 0.0,
            "cancel": cancel,
            "post_install_argv": [],
            "post_install_notice": "",
        })

    def _on_line(line: str) -> None:
        with _DEPS_LOCK:
            _DEPS_STATE["lines"].append(str(line))
            if len(_DEPS_STATE["lines"]) > 2000:
                del _DEPS_STATE["lines"][:-2000]

    def _worker() -> None:
        code = 1
        detail = ""
        post_argv: list[str] = []
        post_notice = ""
        try:
            code = update_mod.run_upgrade(
                argv, on_line=_on_line,
                timeout=float(timeout_s), cancel=cancel)
            if code == 0 and not cancel.is_set():
                importlib.invalidate_caches()
                if not is_chromium_post and name in ("browser", "full"):
                    post_argv, post_notice = _chromium_post_install_info()
            else:
                detail = ("Installation cancelled." if cancel.is_set()
                          else f"Install failed (exit {code}).")
                if is_chromium_post:
                    post_argv = prev_post_argv
                    post_notice = prev_post_notice
        except Exception as exc:
            detail = str(exc)
            if is_chromium_post:
                post_argv = prev_post_argv
                post_notice = prev_post_notice
        finally:
            with _DEPS_LOCK:
                _DEPS_STATE["running"] = False
                _DEPS_STATE["ok"] = (code == 0 and not cancel.is_set())
                _DEPS_STATE["returncode"] = code
                _DEPS_STATE["detail"] = detail
                _DEPS_STATE["finished_at"] = time.time()
                _DEPS_STATE["cancel"] = None
                _DEPS_STATE["post_install_argv"] = post_argv
                _DEPS_STATE["post_install_notice"] = post_notice

    threading.Thread(target=_worker, daemon=True,
                     name=f"deps-install-{name}").start()
    reply = {"ok": True, "started": True, "name": name, "argv": argv}
    if is_chromium_post:
        reply["post_install"] = post_install
    return 200, reply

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
    """The same GUI on the same port, project, profile and browser."""
    args = _RUN_ARGS
    argv = [sys.executable, "-m", "pedacito", "gui", "--port", str(args.port)]
    if not getattr(args, "open_browser", True):
        argv.append("--no-open")
    if getattr(args, "browser", None):
        argv += ["--browser", str(args.browser)]
    if getattr(args, "profile", None):
        argv += ["--profile", str(args.profile)]
    if getattr(args, "project", None):
        argv.append(str(args.project))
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
        result.update(ok=True, detail="")
        if ready is not None:
            ready.set()
            time.sleep(0.2)      # let the route's answer flush first
        _close_for_restart()
        try:
            subprocess.Popen(argv)
        except OSError as exc:
            result.update(ok=False,
                          detail="Could not start the restarted Pedacito: "
                                 f"{type(exc).__name__}: {str(exc)[:200]}")
            return result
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
    # H1: honour the JSON body's `session_id` (the header/query, already bound
    # by the HTTP layer, still wins when both are present).
    sid, err = gui_core.resolve_post_session(body)
    if err is not None:
        return err
    with gui_core.use_session_scope(sid):
        return _run_impl(q, body)


def _run_impl(q, body):
    idem_key = str(body.get("idempotency_key") or "").strip()
    sid = str(getattr(STATE, "session_id", "") or "").strip()
    if idem_key:
        cached = _idempotency_lookup(sid, idem_key)
        if cached is not None:
            return cached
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
    result = _busy_reply(jobs.spawn(
        mode, title, lambda job: fn(job, opts),
        echo=lambda: jobs.echo_submission(mode, echo_body)))
    # Remember only ACCEPTED runs: a retry after the job was already spawned
    # gets the same 202, while a busy/refused request is not pinned in time.
    if idem_key and result[0] == 202:
        _idempotency_store(sid, idem_key, result)
    return result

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
    # H1: route the intent on the addressed session (body `session_id`), not
    # silently on the default tab.
    sid, err = gui_core.resolve_post_session(body)
    if err is not None:
        return err
    with gui_core.use_session_scope(sid):
        return _chat_impl(q, body)


def _chat_impl(q, body):
    from .. import intent_router
    prompt = str(body.get("prompt") or body.get("text") or "").strip()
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
    sid, err = gui_core.resolve_post_session(body)
    if err is not None:
        return err
    force = bool((body or {}).get("force"))
    with gui_core.use_session_scope(sid):
        return 200, {"ok": jobs.stop_job(force=force)}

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
    if decision not in ("allow_once", "allow_run", "allow_session",
                        "allow_always", "allow_project", "deny"):
        return 400, {"ok": False, "detail": f"unknown decision {decision!r}"}
    if session_id:
        target = REGISTRY.get(session_id, create=False)
        if target is None:
            return 409, {"ok": False, "detail": "session mismatch"}
        ok, detail = target.decide_permission(pid, decision, session_id=session_id)
    else:
        ok, detail = STATE.decide_permission(pid, decision)
    return (200 if ok else 409), {"ok": ok, "detail": detail}

@post("/api/restore")
def _restore(q, body):
    body = body or {}
    snap_id = str(body.get("snapshot") or body.get("id")
                  or body.get("checkpoint") or "").strip()
    root = _effective_root()
    ok, reason = workspace.check_maintenance_safe(
        root, action="restore", force=bool(body.get("force")))
    if not ok:
        return 409, {"ok": False, "detail": reason}
    if snap_id:
        is_cp = snap_id == "__external__" or snap_id.startswith("cp_")
        if not is_cp and root is not None:
            try:
                checkpoints_mod.resolve_id(root, snap_id)
                is_cp = True
            except checkpoints_mod.CheckpointError:
                is_cp = False
        if is_cp:
            cp_handler = POST_ROUTES.get("/api/checkpoints/restore")
            if cp_handler is not None:
                return cp_handler(q, {**body, "id": snap_id})
    ok, detail = jobs.restore_snapshot(snap_id)
    return (200 if ok else 400), {"ok": ok, "detail": detail}

post("/api/undo")(_restore)

def _plan_content_token(path) -> str:
    """A stable content-hash version token for a plan file ('' when absent).

    The token is the SHA-256 of the file's raw bytes, so a Save can detect a
    stale client edit against the exact bytes it loaded."""
    import hashlib
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _plan_atomic_write(path: Path, text: str) -> None:
    """Atomically replace `path` with `text` (temp file + ``os.replace``)."""
    data = str(text).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".pedacito-tmp",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@post("/api/plan")
def _plan_save(q, body):
    job = STATE.job
    if job is not None and job.active:
        return 409, {"ok": False, "detail": "Wait for the running job first."}
    info = plan_payload()
    if not info["exists"]:
        return 404, {"ok": False, "detail": "There is no plan file yet."}
    with STATE.lock:
        root = STATE.root
        cfg = STATE.cfg
        path = STATE.plan_path
        if path is None and root is not None and cfg is not None:
            path = root / getattr(cfg, "auto_plan_file", "PLAN.md")
    if root is None or cfg is None or path is None:
        return 409, {"ok": False, "detail": _plan_message("no_project")}
    # Ownership: the plan must resolve inside the project root.
    try:
        path = security.resolve_safe_path(root, path)
    except (security.SecurityError, OSError, ValueError) as exc:
        return 400, {"ok": False,
                     "detail": _plan_message("invalid_path", reason=exc)}
    text = str(body.get("text") or "")
    expected = body.get("version") or body.get("expected_version")
    # Check project, ownership and the expected version under the mutation
    # lock, then write atomically so a concurrent Save can never interleave a
    # half-written plan with a version check.
    with STATE.lock:
        current = _plan_content_token(path)
        if expected is not None and str(expected) != current:
            try:
                current_text = path.read_text(encoding="utf-8",
                                              errors="replace")
            except OSError:
                current_text = ""
            return 409, {
                "ok": False,
                "stale": True,
                "detail": ("The plan changed since you loaded it. Merge your "
                           "edits with the current version and try again."),
                "current_version": current,
                "expected_version": str(expected),
                "current_text": current_text,
                "submitted_text": text,
            }
        try:
            _plan_atomic_write(path, text)
        except OSError as exc:
            return 500, {"ok": False,
                         "detail": _plan_message("save_failed", reason=exc)}
        new_version = _plan_content_token(path)
    return 200, {"ok": True, "version": new_version}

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

@post("/api/plan/clear")
def _plan_clear(q, body):
    with STATE.lock:
        root = STATE.root
        busy = STATE.job is not None and STATE.job.active
        if root is not None and STATE.cfg is not None:
            path = STATE.plan_path or (root / STATE.cfg.auto_plan_file)
        else:
            path = None
    if root is None:
        return 409, {"ok": False, "detail": _plan_message("no_project")}
    if busy:
        return 409, {"ok": False, "detail": _plan_message("busy")}
    from .. import plan as plan_mod
    purge = bool(body.get("purge"))
    try:
        result = plan_mod.clear_plan(root, path, archive=not purge)
    except Exception as exc:
        return 500, {"ok": False, "detail": safety.redact(str(exc))}
    STATE.clear_plan_state()
    STATE.bus.publish("plan", path="", reason="cleared")
    return 200, {"ok": True, "cleared": bool(result.get("cleared")),
                 "archived": result.get("archived"),
                 "plan": plan_payload()}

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
        # B-04: the echo already happened in `jobs.echo_submission` below, so
        # `run_auto` must not double-echo a second user bubble.
        "_echoed": True,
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

@get("/api/external/roots")
def _external_roots_get(q, body=None):
    return 200, {"ok": True, **STATE.external_roots_and_grants()}

@post("/api/external/roots")
def _external_roots_post(q, body):
    action = str(body.get("action") or "").strip().lower()
    if action == "add":
        ok, detail = STATE.add_external_root(
            str(body.get("kind") or ""), str(body.get("value") or ""))
        if not ok:
            return 400, {"ok": False, "detail": detail}
        return 200, {"ok": True, **STATE.external_roots_and_grants()}
    if action == "revoke":
        ok, detail = STATE.revoke_external_grant(
            str(body.get("kind") or ""), str(body.get("value") or ""),
            category=str(body.get("category") or ""),
            key=str(body.get("key") or ""))
        if not ok:
            return 400, {"ok": False, "detail": detail}
        return 200, {"ok": True, **STATE.external_roots_and_grants()}
    return 400, {"ok": False, "detail": "action must be 'add' or 'revoke'"}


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

post("/api/refine")(_spec_refine)

@post("/api/clear")
def _clear(q, body):
    STATE.clear_messages()
    return 200, {"ok": True}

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


_RUNNER_LOCK = threading.Lock()
_RUNNER_JOBS: dict[str, dict] = {}
_RUNNER_HISTORY_CAP = 40


def _runner_prune_locked() -> None:
    if len(_RUNNER_JOBS) <= _RUNNER_HISTORY_CAP:
        return
    finished = [
        (k, v.get("started_at", 0.0))
        for k, v in _RUNNER_JOBS.items()
        if not v.get("running")
    ]
    finished.sort(key=lambda pair: pair[1])
    while len(_RUNNER_JOBS) > _RUNNER_HISTORY_CAP and finished:
        k, _ = finished.pop(0)
        _RUNNER_JOBS.pop(k, None)


def _runner_check_policy(root: Path, cfg, argv: list[str], cmd_text: str):
    """Enforce safe_mode, PolicyEngine, shell_deny and quarantine posture."""
    from pedacito import policy as policy_mod
    from pedacito.tools import execution as exec_mod

    if getattr(cfg, "safe_mode", False):
        return 403, {"ok": False, "detail": "Blocked by safe_mode."}
    mode = str(getattr(cfg, "permission_mode", "ask") or "ask").strip().lower()
    if mode == "plan":
        return 403, {"ok": False,
                     "detail": "permission_mode=plan forbids command execution."}
    deny_msg = exec_mod._deny_error(cfg, argv)
    if deny_msg:
        return 403, {"ok": False, "detail": deny_msg}
    try:
        decision = policy_mod.enforce(cfg, "run", cmd_text, root=root)
    except Exception as exc:
        return 403, {"ok": False,
                     "detail": f"Denied by policy: policy evaluation error: {exc}"}
    if decision is not None and getattr(decision, "decision", "") == "deny":
        return 403, {
            "ok": False,
            "detail": (f"Denied by policy ({getattr(decision, 'matched_rule', '')}): "
                       f"{getattr(decision, 'reason', '')}"),
        }
    if decision is not None and getattr(decision, "decision", "") == "ask":
        refusal = security.resolve_quarantine_ask(decision, "run", cmd_text)
        if refusal:
            return 403, {"ok": False, "detail": refusal}
    return None


@post("/api/runner/start")
def _runner_start(q, body):
    """Start a streaming command in the workspace via PolicyEngine + processes.py."""
    import uuid
    from pedacito import proc, processes

    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    command = body.get("command") or body.get("cmd")
    target_id = str(body.get("id") or body.get("target") or "").strip()
    if not command and target_id:
        try:
            targets = runner_mod.detect_runnable_targets(root)
        except OSError as exc:
            return 400, {"ok": False, "detail": str(exc)}
        for target in targets.get("commands") or []:
            if target.get("id") == target_id:
                command = target
                break
        if not command:
            return 404, {"ok": False,
                         "detail": f"No runnable target {target_id!r}."}
    if isinstance(command, dict):
        argv_raw = command.get("argv")
        if isinstance(argv_raw, (list, tuple)) and argv_raw:
            argv = [str(x) for x in argv_raw]
            cmd_text = proc.join_command(argv)
        else:
            cmd_text = str(command.get("command") or "").strip()
            try:
                argv = proc.split_command(cmd_text)
            except ValueError as exc:
                return 400, {"ok": False, "detail": f"Invalid command: {exc}"}
    elif isinstance(command, (list, tuple)):
        argv = [str(x) for x in command]
        cmd_text = proc.join_command(argv)
    else:
        cmd_text = str(command or "").strip()
        try:
            argv = proc.split_command(cmd_text)
        except ValueError as exc:
            return 400, {"ok": False, "detail": f"Invalid command: {exc}"}
    if not argv or not cmd_text:
        return 400, {"ok": False, "detail": "Command is required."}
    try:
        timeout_s = float(body.get("timeout") or 60.0)
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "timeout must be a number."}
    timeout_s = max(1.0, min(600.0, timeout_s))

    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None:
        cfg = _how_config()

    blocked = _runner_check_policy(root, cfg, argv, cmd_text)
    if blocked is not None:
        return blocked

    run_id = uuid.uuid4().hex[:12]
    # Spawn inside the long-lived watcher thread rather than the transient
    # ThreadingHTTPServer request thread: on Linux, `bwrap --die-with-parent`
    # binds PR_SET_PDEATHSIG to the spawning *thread* (tid), so spawning from
    # the HTTP handler thread would SIGKILL (-9) the child as soon as HTTP 202
    # returns.
    started_ev = threading.Event()
    start_outcome: dict = {}

    def _watch():
        try:
            rec = processes.start(
                root, argv, name=f"runner-{run_id}", cfg=cfg, wait=0.0)
        except ValueError as exc:
            start_outcome["err"] = (403, {"ok": False, "detail": safety.redact(str(exc))})
            started_ev.set()
            return
        except OSError as exc:
            start_outcome["err"] = (400, {"ok": False, "detail": safety.redact(str(exc))})
            started_ev.set()
            return
        if rec.get("status") == "error":
            start_outcome["err"] = (
                400,
                {"ok": False,
                 "detail": safety.redact(str(rec.get("error") or "Failed to start."))},
            )
            started_ev.set()
            return

        entry = {
            "id": run_id,
            "root": str(root),
            "proc_name": str(rec.get("name") or f"runner-{run_id}"),
            "pid": int(rec.get("pid") or 0),
            "log_path": str(rec.get("log") or ""),
            "command": safety.redact(cmd_text),
            "started_at": time.monotonic(),
            "timeout": timeout_s,
            "running": True,
            "exit_code": rec.get("returncode"),
            "timed_out": False,
            "cancelled": False,
            "duration_ms": 0,
        }
        with _RUNNER_LOCK:
            _RUNNER_JOBS[run_id] = entry
            _runner_prune_locked()
        start_outcome["entry"] = entry
        started_ev.set()

        pid = entry["pid"]
        pname = entry["proc_name"]
        deadline = entry["started_at"] + timeout_s
        while True:
            with _RUNNER_LOCK:
                if entry["cancelled"] or not entry["running"]:
                    break
            child = processes._get_child(pid) if pid else None
            rc = child.poll() if child is not None else None
            if rc is not None:
                with _RUNNER_LOCK:
                    entry["exit_code"] = rc
                    entry["running"] = False
                    entry["duration_ms"] = int(
                        (time.monotonic() - entry["started_at"]) * 1000)
                break
            if child is None and pid:
                found = processes._find(root, pname)
                if found is None or found.get("status") != "running":
                    with _RUNNER_LOCK:
                        entry["exit_code"] = (found or {}).get("returncode", 0)
                        entry["running"] = False
                        entry["duration_ms"] = int(
                            (time.monotonic() - entry["started_at"]) * 1000)
                    break
            if time.monotonic() >= deadline:
                processes.stop(root, pname)
                child = processes._get_child(pid) if pid else None
                rc = child.poll() if child is not None else -1
                with _RUNNER_LOCK:
                    entry["timed_out"] = True
                    entry["exit_code"] = rc if rc is not None else -1
                    entry["running"] = False
                    entry["duration_ms"] = int(
                        (time.monotonic() - entry["started_at"]) * 1000)
                break
            time.sleep(0.05)

    threading.Thread(
        target=_watch, name=f"pedacito-gui-runner-{run_id}", daemon=True
    ).start()
    if not started_ev.wait(timeout=15.0):
        return 500, {"ok": False, "detail": "Timed out starting command."}
    if "err" in start_outcome:
        return start_outcome["err"]
    entry = start_outcome["entry"]
    return 202, {
        "ok": True,
        "id": run_id,
        "proc_name": entry["proc_name"],
        "command": entry["command"],
        "pid": entry["pid"],
        "running": True,
        "timeout": timeout_s,
    }


@get("/api/runner/stream")
def _runner_stream(q, body=None):
    """Incremental stdout/stderr chunks + status + active processes."""
    from pedacito import processes

    run_id = str((q.get("id") or [""])[0] or "").strip()
    try:
        offset = max(0, int((q.get("offset") or ["0"])[0] or 0))
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "offset must be an integer."}

    with _RUNNER_LOCK:
        entry = _RUNNER_JOBS.get(run_id)
        if entry is None:
            return 404, {"ok": False, "detail": f"Unknown runner job {run_id!r}."}
        snap = dict(entry)

    root = Path(snap["root"])
    if snap["running"]:
        pid = snap["pid"]
        child = processes._get_child(pid) if pid else None
        rc = child.poll() if child is not None else None
        if rc is not None:
            with _RUNNER_LOCK:
                entry["exit_code"] = rc
                entry["running"] = False
                entry["duration_ms"] = int(
                    (time.monotonic() - entry["started_at"]) * 1000)
                snap = dict(entry)

    chunk = ""
    next_offset = offset
    raw_log = snap.get("log_path") or ""
    if raw_log:
        try:
            log_path = security.resolve_safe_path(
                processes._dir(root), Path(raw_log))
            if log_path.is_file():
                with log_path.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    if offset < size:
                        fh.seek(offset)
                        data = fh.read(262_144)
                        next_offset = offset + len(data)
                        chunk = safety.redact(
                            data.decode("utf-8", errors="replace"))
                    else:
                        next_offset = size
        except (security.SecurityError, OSError, ValueError):
            pass

    dur = snap["duration_ms"]
    if snap["running"]:
        dur = int((time.monotonic() - snap["started_at"]) * 1000)
    procs = processes.list_procs(root) if root.is_dir() else []
    return 200, {
        "ok": True,
        "id": snap["id"],
        "proc_name": snap["proc_name"],
        "command": snap["command"],
        "running": bool(snap["running"]),
        "exit_code": snap["exit_code"],
        "timed_out": bool(snap["timed_out"]),
        "cancelled": bool(snap["cancelled"]),
        "offset": offset,
        "next_offset": next_offset,
        "chunk": chunk,
        "duration_ms": dur,
        "processes": procs,
    }


@post("/api/runner/stop")
def _runner_stop(q, body):
    """Stop a running streaming command by `id` (or the newest active run)."""
    from pedacito import processes

    body = body or {}
    run_id = str(body.get("id") or "").strip()
    with _RUNNER_LOCK:
        entry = _RUNNER_JOBS.get(run_id) if run_id else None
        if entry is None and not run_id:
            running = [v for v in _RUNNER_JOBS.values() if v.get("running")]
            if running:
                running.sort(key=lambda v: v.get("started_at", 0.0))
                entry = running[-1]
        if entry is None:
            return 404, {"ok": False, "detail": "No matching runner job."}
        entry["cancelled"] = True
        root = Path(entry["root"])
        pname = entry["proc_name"]
        eid = entry["id"]

    detail = processes.stop(root, pname)
    with _RUNNER_LOCK:
        entry["running"] = False
        if entry["exit_code"] is None:
            entry["exit_code"] = -1
        entry["duration_ms"] = int(
            (time.monotonic() - entry["started_at"]) * 1000)
        procs = processes.list_procs(root) if root.is_dir() else []
    return 200, {
        "ok": True,
        "id": eid,
        "stopped": True,
        "detail": detail,
        "processes": procs,
    }
