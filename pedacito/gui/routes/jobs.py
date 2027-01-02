"""Jobs routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

import importlib

from . import get, post
from ._context import *  # noqa: F403

_LOOP_MODES = ("auto", "two_phase", "interleaved", "direct",
               "micro_step", "deep_refactor")


def _normalize_loop_override(body):
    """Resolve `execution_mode` / `loop` on the GUI run/chat/plan APIs.

    Returns ``(normalized_body, error)``. Precedence matches every other
    surface: canonical ``execution_mode`` wins when explicitly provided
    (non-empty); otherwise the ``loop`` alias applies. Legacy invalid
    ``execution_mode`` values stay passthrough (the per-run applier ignores
    them, preserving the existing `/api/run` contract); an invalid explicit
    ``loop`` alias is rejected with the shared valid-modes error.
    """
    from pedacito.loop.modes import resolve_loop_override
    if not isinstance(body, dict):
        return body, ""
    canonical = body.get("execution_mode")
    if canonical is not None and str(canonical).strip():
        return body, ""
    raw_loop = body.get("loop")
    if raw_loop is None:
        return body, ""
    if isinstance(raw_loop, str) and not raw_loop.strip():
        return body, ""
    mode, error = resolve_loop_override(
        execution_mode=None, loop=raw_loop)
    if error:
        return body, error
    out = dict(body)
    out["execution_mode"] = mode
    return out, ""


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
        payload = {**STATE.status(lite=True),
                   "messages_count": STATE.messages_count(),
                   "plan": plan_payload()}
    else:
        payload = {**STATE.status(),
                   "messages": STATE.messages_snapshot(),
                   "plan": plan_payload()}
    # WP-9701 Slice 1B: read-only policy indicator fields. An explicit user
    # profile selection (GUI topbar switch, TUI /profile, CLI --profile) is
    # AUTHORITATIVE over model_policy_mode, so the topbar shows "Explicit
    # profile: <name>" whenever the marker is set -- even with a mode
    # configured -- and "Dynamic routing: <mode>" only when no explicit
    # profile controls. `model_policy_mode` stays the raw configured mode for
    # settings/debug. Mirrors the cfg fallback STATE.status() uses (session
    # cfg, then the scratchpad/global config while no project is open).
    try:
        with STATE.lock:
            pol_cfg = STATE.cfg or STATE.global_config()
        payload["model_policy_mode"] = str(
            getattr(pol_cfg, "model_policy_mode", "") or "").strip().lower()
        explicit = ""
        try:
            # Absolute import: bind_routes() rebinds this function with the
            # server namespace, so a relative import would not resolve here.
            from pedacito import model_policy as model_policy_mod
            explicit = str(
                model_policy_mod.explicit_profile_selection(pol_cfg) or "")
        except Exception:  # classification must never break /api/state
            explicit = ""
        payload["explicit_profile"] = explicit
    except Exception:  # read-only convenience: never break /api/state
        payload.setdefault("model_policy_mode", "")
        payload.setdefault("explicit_profile", "")
    return 200, payload

@get("/api/voice/status")
def _voice_status(q, body=None):
    """Inspect local dictation availability without importing an optional model."""
    from ..voice import voice_status
    cfg = STATE.global_config()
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
        cfg = STATE.global_config()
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
                 "tab_order": REGISTRY.tab_order(),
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
                 "tab_order": REGISTRY.tab_order(),
                 "sessions": REGISTRY.list_summaries()}


@post("/api/gui/sessions/reorder")
def _gui_sessions_reorder(q, body=None):
    """Persist the user's manual tab order (WP-91103A).

    Unknown ids are ignored and known ids missing from `order` keep their
    previous relative order after the ones that were named, so a stale client
    can never drop a live tab.
    """
    body = body or {}
    order = body.get("order")
    if not isinstance(order, list):
        return 400, {"ok": False, "detail": "`order` must be a list of session ids."}
    REGISTRY.reorder(order)
    return 200, {"ok": True, "tab_order": REGISTRY.tab_order(),
                 "sessions": REGISTRY.list_summaries()}


@post("/api/gui/sessions/close")
def _gui_sessions_close(q, body=None):
    body = body or {}
    sid = str(body.get("session_id") or "").strip()
    if not sid:
        return 400, {"ok": False, "detail": "A session_id is required."}
    # WP-91103A: `replace: true` makes EVERY tab closable (including the
    # default/first one); closing the last remaining tab answers a fresh empty
    # replacement tab instead of leaving the shell without one. Without it the
    # historical refusal of the default tab stands.
    replace = body.get("replace", False) is True
    outcome = REGISTRY.close_tab(sid, replace=replace)
    if not outcome.get("ok"):
        status, detail = outcome.get("error") or (400, "Could not close the tab.")
        return status, {"ok": False, "detail": detail}
    return 200, {"ok": True, "sessions": REGISTRY.list_summaries(),
                 "tab_order": outcome.get("tab_order")
                 or REGISTRY.tab_order(),
                 "active_session_id": outcome.get("active_session_id")
                 or REGISTRY.active_id(),
                 "fresh": bool(outcome.get("fresh")),
                 "fresh_session_id": str(outcome.get("fresh_session_id") or "")}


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

@get("/api/remote/probe")
def _remote_probe(q, body=None):
    """Public mode probe for the PWA shell (always 200, no secrets)."""
    if REMOTE_MANAGER is None:
        return 200, {"ok": True, "active": False, "read_only": True}
    return 200, {"ok": True, "active": True,
                 "read_only": bool(getattr(REMOTE_MANAGER, "read_only", True))}

@get("/api/remote/status")
def _remote_status(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    return REMOTE_MANAGER.handle_status()

@get("/api/remote/devices")
def _remote_devices(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    return REMOTE_MANAGER.handle_devices()

@post("/api/remote/pair-code")
def _remote_pair_code(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    lang = ""
    try:
        raw_lang = (q or {}).get("lang") or []
        if isinstance(raw_lang, (list, tuple)):
            lang = str(raw_lang[0] if raw_lang else "")
        else:
            lang = str(raw_lang or "")
    except Exception:
        lang = ""
    if lang:
        return REMOTE_MANAGER.handle_pair_code(body or {}, lang=lang)
    return REMOTE_MANAGER.handle_pair_code(body or {})

@post("/api/remote/revoke-device")
def _remote_revoke_device(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    return REMOTE_MANAGER.handle_revoke_device(body or {})

@post("/api/remote/grant-device")
def _remote_grant_device(q, body=None):
    if REMOTE_MANAGER is None:
        return 404, {"ok": False, "detail": "remote workspace mode is not active"}
    return REMOTE_MANAGER.handle_grant(body or {})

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
    """The same GUI on the same port, project, profile and launch surface."""
    args = _RUN_ARGS
    argv = [sys.executable, "-m", "pedacito", "gui", "--port", str(args.port)]
    if not getattr(args, "open_browser", True):
        argv.append("--no-open")
    if getattr(args, "browser_only", False):
        argv.append("--browser")
    if getattr(args, "profile", None):
        argv += ["--profile", str(args.profile)]
    if getattr(args, "project", None):
        argv.append(str(args.project))
    return argv

def _restart_preflight(argv: list[str]) -> str:
    """Check that `argv[0]` is a real executable and the argv is well-formed
    before tearing down the running GUI. Returns an error detail or ""."""
    import shutil
    if not argv:
        return "empty restart command"
    exe = str(argv[0] or "")
    if not exe:
        return "empty restart executable"
    for part in argv:
        if "\x00" in str(part):
            return "restart arguments contain a NUL byte"
    candidate = exe if (os.path.isabs(exe) or os.path.sep in exe) else shutil.which(exe)
    if not candidate:
        return f"executable not found: {exe}"
    if not os.path.exists(candidate):
        return f"executable not found: {candidate}"
    if os.path.isdir(candidate):
        return f"executable is a directory: {candidate}"
    if not os.access(candidate, os.X_OK):
        return f"executable is not executable: {candidate}"
    return ""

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

def _restart_process(argv: list[str], ready=None, outcome=None, *,
                     close_before_exec: bool = True) -> dict:
    """Replace this GUI with the freshly upgraded one. Windows has no execv
    semantics (the call returns and the old interpreter keeps running), so
    spawn the replacement and hard-exit; POSIX replaces the process in place.

    On Windows the replacement is spawned BEFORE closing the old socket; a
    preflight or Popen failure reports through `outcome` and leaves the old
    GUI serving. On POSIX the executable/argv are validated before exec; the
    HTTP restart route passes ``close_before_exec=False`` so a failing
    ``os.execv`` leaves the old listener and process serving intact (the
    kernel closes CLOSEXEC descriptors on a successful exec anyway)."""
    result = outcome if outcome is not None else {}
    with STATE.lock:
        busy = STATE.job is not None and STATE.job.active
    if busy:
        result.update(ok=False,
                      detail="A job is running. Stop it before restarting.")
        if ready is not None:
            ready.set()
        return result
    if os.name == "nt":
        problem = _restart_preflight(argv)
        if problem:
            result.update(ok=False,
                          detail="Could not start the restarted Pedacito: "
                                 + problem)
            if ready is not None:
                ready.set()
            return result
        try:
            from pedacito import instance_paths
            subprocess.Popen(
                argv,
                env=instance_paths.apply_identity_env(os.environ))
        except OSError as exc:
            result.update(ok=False,
                          detail="Could not start the restarted Pedacito: "
                                 f"{type(exc).__name__}: {str(exc)[:200]}")
            if ready is not None:
                ready.set()
            return result
        result.update(ok=True, detail="")
        _close_for_restart()
        if ready is not None:
            ready.set()
            time.sleep(0.2)      # let the route's answer flush first
        os._exit(0)
        return result
    problem = _restart_preflight(argv)
    if problem:
        result.update(ok=False,
                      detail="Could not restart Pedacito: " + problem)
        if ready is not None:
            ready.set()
        return result
    if ready is not None:
        ready.set()
    if close_before_exec:
        _close_for_restart()
    try:
        os.execv(sys.executable, argv)
    except OSError as exc:
        result.update(ok=False,
                      detail="Could not restart Pedacito: "
                             f"{type(exc).__name__}: {str(exc)[:200]}")
        return result
    result.update(ok=True, detail="")
    return result

@post("/api/update/restart")
def _update_restart(q, body=None):
    """After a successful upgrade, re-exec this GUI on the SAME port so the
    open page reconnects to the new version. Only offered when the run's
    exit code was 0. Executable/argv preflight failures and Windows Popen
    failures return the detail while the old GUI keeps serving."""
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
    problem = _restart_preflight(argv)
    if problem:
        return 500, {"ok": False, "detail": "Could not restart Pedacito: " + problem}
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
    # The HTTP dispatcher serializes the response *after* this route returns.
    # Echoing the nonce proves the browser received the complete 200 before
    # we exec. Keep the original one-shot API for older clients; both it and
    # the confirmation can still report a real exec failure as HTTP 500.
    if body and (body.get("prepare") or "confirm" in body):
        import secrets
        with STATE.lock:
            run = STATE.update_run
            if not run.get("ok") or run.get("running"):
                return 409, {"ok": False, "detail": "Upgrade no longer ready."}
            if body.get("prepare"):
                nonce = secrets.token_hex(16)
                run["restart_nonce"] = nonce
                return 200, {"ok": True, "confirm": nonce}
            if not run.get("restart_nonce") or body["confirm"] != run["restart_nonce"]:
                return 409, {"ok": False, "detail": "Stale restart confirmation."}
            del run["restart_nonce"]
    outcome = _restart_process(argv, close_before_exec=False)
    if isinstance(outcome, dict) and outcome.get("ok") is False:
        return 500, {"ok": False,
                     "detail": outcome.get("detail")
                               or "Could not restart Pedacito."}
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
    body, loop_error = _normalize_loop_override(body or {})
    if loop_error:
        return 400, {"ok": False, "detail": loop_error,
                     "valid_modes": list(_LOOP_MODES)}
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
    prep_err, extra_opts = _prepare_delegation_run_opts(body, mode)
    if prep_err is not None:
        return prep_err
    fn, title = fns[mode]
    opts = {**body, **extra_opts, "attachments": text_attachments, "images": images,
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
    if result[0] == 202:
        STATE.retry_request = (jobs.queue_context_fingerprint(STATE), dict(body))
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
    body, loop_error = _normalize_loop_override(body or {})
    if loop_error:
        return 400, {"ok": False, "detail": loop_error,
                     "valid_modes": list(_LOOP_MODES)}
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
        if apply_it:
            from .. import checkpoints as checkpoints_mod
            with STATE.lock:
                cfg_now = STATE.cfg
            # Validate ambiguity/collision/syntax before creating a recovery
            # checkpoint: a refused rename must write nothing at all.
            preflight = refactor_mod.rename_symbol_across_project(
                root, old, new, scope_file=scope, dry_run=True)
            if not preflight.get("ok"):
                return 400, preflight
            if preflight.get("files_modified"):
                try:
                    checkpoints_mod.acquire_pre_run_checkpoint(
                        root, f"baseline before rename {old} -> {new}",
                        mode="manual",
                        enabled=bool(getattr(cfg_now, "checkpoints", True)),
                        require=True)
                except checkpoints_mod.CheckpointRequiredError as exc:
                    msg = str(exc)
                    return 500, {"ok": False, "error": msg, "detail": msg}
        res = refactor_mod.rename_symbol_across_project(
            root, old, new, scope_file=scope, dry_run=not apply_it,
            before_write=_snapshot if apply_it else None)
        if not res.get("ok"):
            return 400, res
        if state["dir"] is not None:
            res["backup"] = str(state["dir"].relative_to(root))
        if apply_it and res["files_modified"]:
            with STATE.lock:
                cfg = STATE.cfg
            idx = STATE.idx  # resolve lazy index outside STATE.lock
            checkpoints_mod.record_checkpoint(
                root, f"rename {old} -> {new}", mode="manual",
                enabled=bool(getattr(cfg, "checkpoints", True)),
                prefix="rename: post-run checkpoint")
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


@post("/api/run/resume")
def _run_resume(q, body):
    """Explicit user Resume click for an interrupted run.

    Reopening the GUI never calls this route automatically. The request must
    carry ``explicit: true`` (set only by the Resume button) and there must be
    a stored accepted request for the current session/context.
    """
    body = body if isinstance(body, dict) else {}
    if body.get("explicit") is not True:
        return 400, {
            "ok": False,
            "resumed": False,
            "requires_explicit_action": True,
            "detail": "explicit user Resume action required",
        }
    sid, err = gui_core.resolve_post_session(body)
    if err is not None:
        return err
    with gui_core.use_session_scope(sid):
        job = jobs.resume_pending_run(STATE, explicit=True)
        if job is None:
            return 409, {
                "ok": False,
                "resumed": False,
                "requires_explicit_action": True,
                "detail": "no interrupted run is resumable for this session",
            }
        return 202, {"ok": True, "resumed": True, "job": job.id}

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

@post("/api/control")
def _control(q, body):
    from pedacito import control_ui
    sid, err = gui_core.resolve_post_session(body)
    if err is not None:
        return err
    body = body or {}

    def enqueue(payload):
        code, reply = _sessions_routes._sessions_queue_post(
            sid, {**payload, "action": "enqueue"})
        if code != 200:
            raise ValueError(reply["detail"])
        return reply["item"]

    def retry(strategy):
        if not STATE.retry_request:
            return "No task to retry"
        context, request = STATE.retry_request
        if context != jobs.queue_context_fingerprint(STATE):
            return "Project, thread or profile changed; submit a new task"
        request = dict(request)
        request.pop("idempotency_key", None)
        if strategy:
            text = request.get("text") or request.get("prompt") or ""
            request["text"] = f"{text}\nRetry strategy: {strategy}"
        code, reply = _run_impl(q, request)
        return "" if code == 202 else reply.get("detail") or "Retry unavailable"

    def branch(data):
        store_id, _ = jobs._active_session_store_ref()
        if not store_id:
            return "This conversation has no saved turns to branch from"
        code, reply = _sessions_routes._sessions_fork(store_id, data)
        return "" if code == 200 else reply["detail"]

    with gui_core.use_session_scope(sid), STATE.lock:
        return control_ui.submit(
            STATE.ensure_control(), sid, body, cfg=STATE.cfg or STATE.global_config(),
            enqueue=enqueue, branch=branch,
            cancel=lambda: jobs.stop_job(force=bool(body.get("force"))), retry=retry)

@get("/api/control/snapshot")
@post("/api/control/snapshot")
def _control_snapshot(q, body=None):
    """WP-9316: the session's control-plane snapshot (commands + drafts)."""
    sid, err = gui_core.resolve_post_session(body)
    if err is not None:
        return err
    from pedacito import control_ui
    with gui_core.use_session_scope(sid), STATE.lock:
        job = STATE.job
        _, branch = jobs._active_session_store_ref()
        review = STATE.review
        state = control_ui.snapshot(
            STATE.ensure_control(), cfg=STATE.cfg or STATE.global_config(), branch=branch,
            progress={"phase": job.stream_phase or job.terminal_status or job.kind,
                      "steps": len(job.tool_timeline)} if job else {},
            tokens=getattr(job, "live_tokens", 0), queued=len(STATE.prompt_queue),
            checkpoint=getattr(job, "checkpoint_id", ""),
            blockers=[getattr(job, "stop_reason", ""), getattr(STATE, "error", "")],
            approvals=[STATE.pending_permission,
                       f"Review {review.id}" if review and not review.outcome else None])
        return 200, {"ok": True, "session_id": sid, "control": state}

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
                        "allow_always", "allow_project", "deny",
                        "redact", "acknowledge", "auto_redact", "cancel"):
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
    if body.get("selective") is True:
        if not _project_root() or str(root) != body.get("root"):
            return 409, {"ok": False, "detail": i18n.t("gui.tools.changed")}
        ok, reason = workspace.check_maintenance_safe(root, action="undo", force=False)
        if not ok:
            return 409, {"ok": False, "detail": reason}
        rid = str(body.get("root_task_id") or "").strip()
        if rid:
            result = checkpoints_mod.undo_root_task(
                root, rid, selective=True, dry_run=body.get("apply") is not True)
        elif body.get("apply") is True and body.get("head") == checkpoints_mod.head_id(root):
            result = checkpoints_mod.undo_last_run(root, selective=True)
        else:
            return 409, {"ok": False, "detail": i18n.t("gui.tools.changed")}
        return (200 if result.get("ok") else 409), result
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
        from .. import fileio
        fileio._os_replace(tmp, path)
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
        if path is not None and not Path(path).exists():
            # WP-9905A: a stale pointer (a planner revision archived/removed
            # after the run) must never make Save 404 or write to a ghost;
            # fall back to the project's configured plan file.
            path = None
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
            # WP-9905A: Clear Plan used to archive/unlink a stale pointer
            # (archived planner revision) and leave the active PLAN.md in
            # place, so the pane never refreshed to "no plan". Only trust the
            # pointer while its file is still on disk.
            if not Path(path).exists():
                path = root / STATE.cfg.auto_plan_file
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
    _exec_body, loop_error = _normalize_loop_override(body or {})
    if loop_error:
        return 400, {"ok": False, "detail": loop_error,
                     "valid_modes": list(_LOOP_MODES)}
    if _exec_body.get("execution_mode") not in (None, ""):
        opts["execution_mode"] = _exec_body["execution_mode"]
    elif _exec_body.get("loop") not in (None, ""):
        opts["loop"] = _exec_body["loop"]
    for budget_key in ("max_cost_usd", "max_cost",
                       "strict_cost_budget", "strict_cost"):
        if _exec_body.get(budget_key) not in (None, ""):
            opts[budget_key] = _exec_body[budget_key]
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
    from pedacito.gui import server as _server_mod

    def _begin_shutdown():
        threading.Thread(target=_server_mod.shutdown_server, daemon=True,
                         name="pedacito-gui-shutdown").start()

    _server_mod.defer_after_response(_begin_shutdown)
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
                        rc2 = (found or {}).get("returncode")
                        if rc2 is None:
                            rc2 = processes._cached_exit_code(pid)
                        entry["exit_code"] = rc2 if rc2 is not None else -1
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


# --------------------------------------------------------------------------- #
# WP-9109 / Task 9H: Upfront Run Preflight Confirmation & Child Control APIs
# --------------------------------------------------------------------------- #

import copy as _copy
from . import sessions as _sessions_routes

_DELEGATION_PLANS_LOCK = threading.Lock()
_DELEGATION_PLANS: dict[str, tuple[float, Any, str, dict]] = {}
_DELEGATION_PLANS_MAX = 128

_CHILD_LOCK = threading.RLock()
_CHILD_RECORDS: dict[str, dict] = {}
_CHILD_CANCEL_EVENTS: dict[str, threading.Event] = {}
_CHILD_CANCELLED_IDS: set[str] = set()
_CHILD_RECORDS_MAX = 256

_CANONICAL_CHILD_STATUSES = frozenset({
    "queued", "loading", "running", "waiting", "review",
    "done", "failed", "cancelled", "interrupted",
})
_ACTIVE_CHILD_STATUSES = frozenset({"queued", "loading", "running", "waiting"})
_TERMINAL_CHILD_STATUSES = frozenset({
    "review", "done", "failed", "cancelled", "interrupted",
})


def _normalize_child_status(raw: Any, *, default: str = "running") -> str:
    val = str(raw or "").strip().lower()
    if val in _CANONICAL_CHILD_STATUSES:
        return val
    if val in ("waiting_permission", "pending_permission", "paused", "rate_limited"):
        return "waiting"
    if val in ("completed", "success", "ok", "finished"):
        return "done"
    if val in ("error", "timeout", "budget"):
        return "failed"
    if val in ("canceled", "stopped", "aborted"):
        return "cancelled"
    # WP-91103A: an interrupted child reports that honestly instead of looking
    # cancelled or, worse, still running.
    if val in ("interrupt", "superseded", "replaced", "retried"):
        return "interrupted"
    return default


def _norm_root_key(root: Any) -> str:
    if root is None or str(root).strip() == "":
        return ""
    try:
        return security.normalize_project_root(root)
    except Exception:
        return str(root).strip()


def _redact_child_text(value: Any, limit: int = 400) -> str:
    text = security.redact_secrets_in_text(safety.redact(str(value or "")))
    return text[:limit]


# WP-91103B Defect 6: bare harness/tool vocabulary that must never surface as
# a subagent card title -- the card would read like the worker did nothing
# meaningful ("tool_call", "finish", a raw `task(...)` label, ...).
_CHILD_GENERIC_TITLES = frozenset({
    "", "task", "tasks", "subtask", "subagent", "worker", "agent", "child",
    "run", "job", "build", "tool", "tool_call", "toolcall", "tool_call()",
    "finish", "finished", "done", "ok", "true", "false", "null", "none",
    "n/a", "na", "-", "--", "step", "steps", "start", "started", "spawn",
    "spawned", "delegated", "delegation", "the task", "the subtask",
})


def _child_brief_title(value: Any, limit: int = 200) -> str:
    """Clean, redacted one-line summary of a child's task brief.

    WP-91103B Defect 6: subagent card titles must summarize the worker's
    actual brief -- never raw tool_call/finish/task metadata, JSON blobs or
    generic harness labels. Returns "" when nothing human remains, so the
    caller (frontend) falls back to a localized neutral label instead of
    echoing unrelated tool vocabulary.
    """
    text = _redact_child_text(value, limit * 6)
    text = text.replace("```", " ")
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text[:1] in ("{", "["):
        # A brief that is just a JSON payload: keep only a human field if
        # one exists, never the raw serialized metadata.
        human = ""
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                human = str(parsed.get("brief") or parsed.get("task")
                            or parsed.get("content")
                            or parsed.get("description") or "")
        except Exception:
            human = ""
        text = human
    text = text.strip().strip("\"'`").strip()
    if text.lower().rstrip(".").strip() in _CHILD_GENERIC_TITLES:
        return ""
    return text[:limit].strip()


def _child_activity_label(action: Any, summary: Any, limit: int = 120) -> str:
    """Sanitized live activity label for a subagent card (Defect 6).

    Generic harness step actions (`tool_call`, `finish`, `task`, ...) carry
    no useful information on their own; only surface them when a summary
    says what actually happened. Never emits raw tool-call metadata.
    """
    act = str(action or "").strip()
    summ = _redact_child_text(summary, limit)
    summ = re.sub(r"\s+", " ", summ).strip()
    generic = act.lower().replace("_", " ").strip() in _CHILD_GENERIC_TITLES \
        or act.lower() in ("finish", "tool_call", "task", "step")
    if generic and not summ:
        return ""
    label = (act + " " + summ).strip() if act and not generic else \
        (summ or act)
    return label[:limit].strip()


def _sanitize_child_record(rec: dict) -> dict:
    out = dict(rec)
    cid = str(out.get("child_id") or out.get("session_id") or "")
    out["kind"] = "subagent"
    out["child_id"] = cid
    out["session_id"] = cid
    out["brief"] = _child_brief_title(out.get("brief") or out.get("task") or "")
    out["task"] = out["brief"]
    out["role"] = str(out.get("role") or "explore")
    out["profile"] = str(out.get("profile") or "")
    out["model"] = str(out.get("model") or "")
    out["thinking_level"] = str(out.get("thinking_level") or "")
    out["thinking_effective"] = str(out.get("thinking_effective") or "")
    out["status"] = _normalize_child_status(out.get("status"), default="running")
    out["state"] = out["status"]
    out["error"] = _redact_child_text(out.get("error") or "", 1000)
    out["digest_preview"] = _redact_child_text(out.get("digest_preview") or "", 1000)
    files = list(out.get("files_touched") or out.get("changed_files") or [])
    safe_files = [_redact_child_text(f, 300) for f in files[:200]]
    out["files_touched"] = safe_files
    out["changed_files"] = safe_files
    checks_out = []
    for chk in (out.get("checks") or [])[:50]:
        if isinstance(chk, dict):
            checks_out.append({
                "command": _redact_child_text(chk.get("command") or "", 300),
                "ok": bool(chk.get("ok")),
            })
    out["checks"] = checks_out
    steps_out = []
    for st in (out.get("steps") or [])[-40:]:
        if isinstance(st, dict):
            steps_out.append({
                "step_index": int(st.get("step_index") or 0),
                "action": str(st.get("action") or ""),
                "summary": _redact_child_text(st.get("summary") or "", 300),
                "status": _normalize_child_status(st.get("status"), default="running"),
                "ts": float(st.get("ts") or 0.0),
                "tokens_in": int(st.get("tokens_in") or 0),
                "tokens_out": int(st.get("tokens_out") or 0),
                "cost_usd": float(st.get("cost_usd") or 0.0),
            })
    out["steps"] = steps_out
    if isinstance(out.get("conflict"), dict):
        cf = dict(out["conflict"])
        cf["resolution_hint"] = _redact_child_text(cf.get("resolution_hint") or "", 400)
        cf["paths"] = [_redact_child_text(p, 300) for p in (cf.get("paths") or [])[:100]]
        cf["recoverable_patch_path"] = _redact_child_text(cf.get("recoverable_patch_path") or "", 300)
        out["conflict"] = cf
    if isinstance(out.get("swap"), dict):
        sw = dict(out["swap"])
        sw["error"] = _redact_child_text(sw.get("error") or "", 400)
        out["swap"] = sw
    out["tokens_in"] = int(out.get("tokens_in") or 0)
    out["tokens_out"] = int(out.get("tokens_out") or 0)
    out["tokens"] = {"total": out["tokens_in"] + out["tokens_out"],
                     "in": out["tokens_in"], "out": out["tokens_out"]}
    out["cost_usd"] = round(float(out.get("cost_usd") or 0.0), 6)
    out["duration_s"] = round(float(out.get("duration_s") or 0.0), 3)
    return out


def _job_subagent_view(rec: dict) -> dict:
    clean = _sanitize_child_record(rec)
    steps = clean["steps"]
    last_step = steps[-1] if steps else {}
    # WP-91103B Defect 6: the activity label is a cleaned action+summary,
    # never a bare harness/tool label like `tool_call` or `finish`.
    activity = _child_activity_label(last_step.get("action"),
                                     last_step.get("summary")) \
        if last_step else ""
    return {
        "child_id": clean["child_id"],
        "session_id": clean["child_id"],
        "run_id": str(clean.get("run_id") or ""),
        "parent_session_id": str(clean.get("parent_session_id") or ""),
        "role": clean["role"],
        "brief": clean["brief"],
        "task": clean["brief"],
        "profile": clean["profile"],
        "model": clean["model"],
        "thinking_level": clean["thinking_level"],
        "thinking_effective": clean["thinking_effective"],
        "is_hosted": bool(clean.get("is_hosted")),
        "status": clean["status"],
        "ok": clean.get("ok"),
        "files_touched": clean["files_touched"],
        "checks": clean["checks"],
        "cost_usd": clean["cost_usd"],
        "tokens_in": clean["tokens_in"],
        "tokens_out": clean["tokens_out"],
        # WP-91103A nested-card fields: the live activity label, the turn
        # count, the worktree branch and the token/cost totals the compact
        # in-parent card renders while the child is still working.
        "tokens": clean["tokens"]["total"],
        "turns": len(steps),
        "activity": activity,
        "branch": str(clean.get("worktree_branch") or ""),
        "updated_at": float(clean.get("updated_at") or 0.0),
        "duration_s": clean["duration_s"],
        "worktree_branch": str(clean.get("worktree_branch") or ""),
        "cross_family": bool(clean.get("cross_family")),
        "independent_verification": bool(clean.get("independent_verification")),
        "error": clean["error"],
        "digest_preview": clean["digest_preview"],
        "swap": clean.get("swap"),
        "conflict": clean.get("conflict"),
        "steps": clean["steps"][-8:],
        "started_at": float(clean.get("started_at") or 0.0),
    }


def _prune_child_records_locked() -> None:
    if len(_CHILD_RECORDS) <= _CHILD_RECORDS_MAX:
        return
    ordered = sorted(
        _CHILD_RECORDS.items(),
        key=lambda kv: (kv[1].get("status") in _ACTIVE_CHILD_STATUSES,
                        float(kv[1].get("updated_at") or kv[1].get("started_at") or 0.0)),
    )
    while len(_CHILD_RECORDS) > _CHILD_RECORDS_MAX and ordered:
        cid, rec = ordered.pop(0)
        if rec.get("status") in _ACTIVE_CHILD_STATUSES:
            continue
        _CHILD_RECORDS.pop(cid, None)


def _ingest_subagent_event(state_obj, kind: str, f: dict) -> None:
    """Fold frozen M9 subagent events into child roster, Job.subagents & SSE."""
    if not isinstance(f, dict):
        return
    now = float(f.get("ts") or time.time())
    with state_obj.lock:
        root_key = _norm_root_key(getattr(state_obj, "root", None))
        active_job = (state_obj.job if state_obj.job is not None and state_obj.job.active
                      else None)
        job_id = active_job.id if active_job is not None else 0
        default_parent_sid = str(getattr(state_obj, "session_id", "") or "")

    run_id = str(f.get("run_id") or "")
    parent_sid = str(f.get("parent_session_id") or default_parent_sid)

    if kind == "subagent_swap":
        swap_payload = {
            "run_id": run_id,
            "parent_session_id": parent_sid,
            "from_state": str(f.get("from_state") or ""),
            "to_state": str(f.get("to_state") or ""),
            "unloaded_model": str(f.get("unloaded_model") or ""),
            "loaded_model": str(f.get("loaded_model") or ""),
            "server_url": str(f.get("server_url") or ""),
            "same_server": bool(f.get("same_server")),
            "kv_saved": bool(f.get("kv_saved")),
            "kv_restored": bool(f.get("kv_restored")),
            "duration_s": float(f.get("duration_s") or 0.0),
            "error": _redact_child_text(f.get("error") or "", 400),
            "ts": now,
        }
        cid = str(f.get("child_id") or f.get("session_id") or "").strip()
        with _CHILD_LOCK:
            targets = []
            if cid and cid in _CHILD_RECORDS:
                targets = [_CHILD_RECORDS[cid]]
            else:
                for rec in _CHILD_RECORDS.values():
                    if run_id and rec.get("run_id") == run_id:
                        targets.append(rec)
                    elif not run_id and rec.get("project_root") == root_key and rec.get("status") in _ACTIVE_CHILD_STATUSES:
                        targets.append(rec)
            for rec in targets:
                rec["swap"] = dict(swap_payload)
                rec["updated_at"] = now
                if swap_payload["to_state"] in ("PARENT_UNLOADED", "SUSPENDING_PARENT") and rec.get("status") == "queued":
                    rec["status"] = "loading"
            job_subs = [_job_subagent_view(r) for r in targets] if targets else []
        if active_job is not None and job_subs:
            with state_obj.lock:
                for item in job_subs:
                    idx_m = next((i for i, x in enumerate(active_job.subagents)
                                  if (x.get("child_id") or x.get("session_id")) == item["child_id"]), -1)
                    if idx_m >= 0:
                        active_job.subagents[idx_m] = item
                snapshot = [dict(x) for x in active_job.subagents]
            state_obj.bus.publish("subagent", job=job_id, subagents=snapshot)
        state_obj.bus.publish("subagent_swap", job=job_id, **swap_payload)
        return

    cid = str(f.get("child_id") or f.get("session_id") or f.get("id") or "").strip()
    if not cid:
        return

    with _CHILD_LOCK:
        rec = _CHILD_RECORDS.get(cid)
        if rec is None:
            rec = {
                "kind": "subagent",
                "child_id": cid,
                "session_id": cid,
                "run_id": run_id,
                "parent_session_id": parent_sid,
                "project_root": root_key,
                "gui_session_id": default_parent_sid,
                "role": str(f.get("role") or "explore"),
                "brief": str(f.get("brief") or f.get("task") or ""),
                "profile": str(f.get("profile") or ""),
                "model": str(f.get("model") or ""),
                "thinking_level": str(f.get("thinking_level") or ""),
                "thinking_effective": str(f.get("thinking_effective") or ""),
                "is_hosted": bool(f.get("is_hosted")),
                "evidence_scope": list(f.get("evidence_scope") or []),
                "status": "queued",
                "ok": None,
                "files_touched": [],
                "checks": [],
                "cost_usd": 0.0,
                "tokens_in": 0,
                "tokens_out": 0,
                "duration_s": 0.0,
                "worktree_branch": "",
                "cross_family": False,
                "independent_verification": False,
                "error": "",
                "digest_preview": "",
                "steps": [],
                "swap": None,
                "conflict": None,
                "started_at": now,
                "updated_at": now,
            }
            _CHILD_RECORDS[cid] = rec
            _prune_child_records_locked()

        # WP-91103B Defect 4: capture the record's PREVIOUS run identity and
        # status before the incoming run_id overwrites it, so a reused child
        # id from a new run is detected below.
        prev_run = str(rec.get("run_id") or "")
        prev_terminal = rec.get("status") in _TERMINAL_CHILD_STATUSES

        # WP-91103B Defect 4 (continued): a step/finish/conflict from a
        # PREVIOUS run must never mutate the fresh card a new run just
        # opened. Only an event with an explicit, differing run_id is
        # dropped (run-less retries/cancels still land). This guard runs
        # BEFORE any record mutation: a dropped straggler must not roll the
        # record's run_id back to the old run either, or every later
        # legitimate event of the new run would look stale as well.
        if (run_id and prev_run and run_id != prev_run
                and kind in ("subagent_step", "subagent_finished",
                             "subagent_failed", "subagent_conflict",
                             "subagent_evidence")):
            return

        if run_id:
            rec["run_id"] = run_id
        if parent_sid:
            rec["parent_session_id"] = parent_sid
        if root_key and not rec.get("project_root"):
            rec["project_root"] = root_key
        if f.get("role"):
            rec["role"] = str(f.get("role"))
        if f.get("brief") or f.get("task"):
            rec["brief"] = str(f.get("brief") or f.get("task"))
        if f.get("profile"):
            rec["profile"] = str(f.get("profile"))
        if f.get("model"):
            rec["model"] = str(f.get("model"))
        if f.get("thinking_level"):
            rec["thinking_level"] = str(f.get("thinking_level"))
        if f.get("thinking_effective"):
            rec["thinking_effective"] = str(f.get("thinking_effective"))
        if "is_hosted" in f:
            rec["is_hosted"] = bool(f.get("is_hosted"))
        if f.get("evidence_scope") is not None:
            rec["evidence_scope"] = list(f.get("evidence_scope") or [])

        explicitly_cancelled = cid in _CHILD_CANCELLED_IDS
        # WP-91103B Defect 4: a cancel recorded for Run 1 must never poison
        # Run 2's fresh `subagent_start` when the allocator hands out the
        # same child id ('1'/'2'/'3') again. A start that carries a NEW
        # run_id (or revives a terminal record) drops the stale cancellation
        # mark and opens a clean card.
        fresh_run_start = bool(
            kind in ("subagent_start", "subagent_started")
            and ((run_id and prev_run and run_id != prev_run)
                 or (run_id and not prev_run)
                 or (not run_id and prev_terminal)
                 or prev_terminal))
        if explicitly_cancelled and fresh_run_start:
            _CHILD_CANCELLED_IDS.discard(cid)
            explicitly_cancelled = False

        if kind in ("subagent_start", "subagent_started"):
            if not explicitly_cancelled:
                rec["status"] = _normalize_child_status(f.get("status"), default="running")
                rec["ok"] = None
                # WP-91103B Defect 4: a fresh start must never inherit the
                # previous run's terminal residue -- stale `[cancelled]`
                # text, an old digest, old steps or conflict/swap debris all
                # read like the NEW child already failed. Fresh metadata
                # (role/brief/profile/model/worktree) set below survives.
                rec["error"] = ""
                rec["digest_preview"] = ""
                rec["steps"] = []
                rec["conflict"] = None
                rec["swap"] = None
                rec["files_touched"] = []
                rec["checks"] = []
                rec["tokens_in"] = 0
                rec["tokens_out"] = 0
                rec["cost_usd"] = 0.0
                rec["duration_s"] = 0.0
                if fresh_run_start:
                    rec["worktree_branch"] = ""
            rec["started_at"] = now
        elif kind == "subagent_step":
            if not explicitly_cancelled and rec.get("status") not in _TERMINAL_CHILD_STATUSES:
                rec["status"] = _normalize_child_status(f.get("status"), default="running")
            step_entry = {
                "step_index": int(f.get("step_index") or (len(rec["steps"]) + 1)),
                "action": str(f.get("action") or "step"),
                "summary": str(f.get("summary") or ""),
                "status": _normalize_child_status(f.get("status"), default="running"),
                "ts": now,
                "tokens_in": int(f.get("tokens_in") or 0),
                "tokens_out": int(f.get("tokens_out") or 0),
                "cost_usd": float(f.get("cost_usd") or 0.0),
            }
            rec["steps"].append(step_entry)
            if len(rec["steps"]) > 40:
                del rec["steps"][:-40]
            if step_entry["tokens_in"] or step_entry["tokens_out"]:
                rec["tokens_in"] = max(int(rec.get("tokens_in") or 0), step_entry["tokens_in"])
                rec["tokens_out"] = max(int(rec.get("tokens_out") or 0), step_entry["tokens_out"])
            if step_entry["cost_usd"]:
                rec["cost_usd"] = max(float(rec.get("cost_usd") or 0.0), step_entry["cost_usd"])
        elif kind == "subagent_conflict":
            paths = list(f.get("paths") or [])
            conflict_obj = {
                "conflict_kind": str(f.get("conflict_kind") or "hash_drift"),
                "paths": paths,
                "recoverable_patch_path": str(f.get("recoverable_patch_path") or ""),
                "worktree_branch": str(f.get("worktree_branch") or rec.get("worktree_branch") or ""),
                "resolution_hint": str(f.get("resolution_hint") or ""),
                "ts": now,
            }
            rec["conflict"] = conflict_obj
            if conflict_obj["worktree_branch"]:
                rec["worktree_branch"] = conflict_obj["worktree_branch"]
            existing_files = list(rec.get("files_touched") or [])
            for p in paths:
                if p not in existing_files:
                    existing_files.append(p)
            rec["files_touched"] = existing_files
            if rec.get("status") not in ("failed", "cancelled"):
                rec["status"] = "review"
                rec["ok"] = False
        elif kind in ("subagent_finished", "subagent_failed"):
            if kind == "subagent_failed":
                st = "cancelled" if explicitly_cancelled else "failed"
                ok_val = False
            else:
                ok_val = bool(f.get("ok", True))
                raw_st = f.get("status")
                if explicitly_cancelled:
                    st = "cancelled"
                    ok_val = False
                elif raw_st:
                    st = _normalize_child_status(raw_st, default=("done" if ok_val else "failed"))
                else:
                    st = "done" if ok_val else "failed"
            rec["status"] = st
            rec["ok"] = ok_val
            if "files_touched" in f:
                rec["files_touched"] = list(f.get("files_touched") or [])
            if "checks" in f:
                rec["checks"] = list(f.get("checks") or [])
            if "cost_usd" in f:
                rec["cost_usd"] = float(f.get("cost_usd") or 0.0)
            if "duration_s" in f:
                rec["duration_s"] = float(f.get("duration_s") or 0.0)
            if "worktree_branch" in f and f.get("worktree_branch"):
                rec["worktree_branch"] = str(f.get("worktree_branch") or "")
            if "cross_family" in f:
                rec["cross_family"] = bool(f.get("cross_family"))
            if "independent_verification" in f:
                rec["independent_verification"] = bool(f.get("independent_verification"))
            if "error" in f:
                rec["error"] = str(f.get("error") or "")
            if "digest_preview" in f:
                rec["digest_preview"] = str(f.get("digest_preview") or "")
        elif kind == "subagent_evidence":
            if f.get("files_touched"):
                rec["files_touched"] = list(f.get("files_touched") or [])

        rec["updated_at"] = now
        job_entry = _job_subagent_view(rec)

    if active_job is not None:
        with state_obj.lock:
            matched_idx = next(
                (i for i, x in enumerate(active_job.subagents)
                 if (x.get("child_id") or x.get("session_id")) == cid),
                -1,
            )
            if matched_idx >= 0:
                active_job.subagents[matched_idx] = job_entry
            else:
                active_job.subagents.append(job_entry)
                if len(active_job.subagents) > 32:
                    del active_job.subagents[:-32]
            snapshot = [dict(x) for x in active_job.subagents]
        state_obj.bus.publish("subagent", job=job_id, subagents=snapshot)

    pub_fields = dict(job_entry)
    pub_fields["event"] = kind
    pub_fields["ts"] = now
    if kind == "subagent_conflict" and isinstance(job_entry.get("conflict"), dict):
        pub_fields.update(job_entry["conflict"])
    if kind == "subagent_step" and job_entry.get("steps"):
        pub_fields.update(job_entry["steps"][-1])
    state_obj.bus.publish(kind, job=job_id, **pub_fields)


def _install_delegation_hooks() -> None:
    if not getattr(gui_core.State.note_event, "_wp9109_wrapped", False):
        orig_note = gui_core.State.note_event

        def _wrapped_note_event(self, kind: str, f: dict) -> None:
            if kind in ("subagent_start", "subagent_started", "subagent_step",
                        "subagent_finished", "subagent_failed",
                        "subagent_swap", "subagent_conflict", "subagent_evidence"):
                _ingest_subagent_event(self, kind, f or {})
                return
            orig_note(self, kind, f)

        _wrapped_note_event._wp9109_wrapped = True
        gui_core.State.note_event = _wrapped_note_event

    if not getattr(jobs._apply_security_choices, "_wp9109_wrapped", False):
        orig_apply = jobs._apply_security_choices

        def _wrapped_apply_security(cfg, opts: dict) -> None:
            from pedacito import delegation_plan, roles
            orig_apply(cfg, opts)
            if not isinstance(opts, dict) or cfg is None:
                return
            grants = opts.get("_delegation_grants")
            if grants is None:
                grants = opts.get("approved_grants")
            if grants is None:
                grants = opts.get("delegation_grants")
            if isinstance(grants, dict) and grants and cfg is not STATE.cfg:
                isolated = delegation_plan.apply_approved_grants(cfg, grants)
                for key in ("allow_subagents", "auto_route_allow_hosted",
                            "allow_write", "allow_shell",
                            "auto_resume_rate_limits", "max_cost"):
                    if hasattr(isolated, key):
                        setattr(cfg, key, getattr(isolated, key))
            plan_obj = opts.get("_delegation_plan")
            if plan_obj is not None and cfg is not STATE.cfg:
                try:
                    cfg._delegation_plan = plan_obj
                    cfg._local_schedule_mode = opts.get("_local_schedule_mode", "")
                except Exception:
                    pass
                parent_prof = getattr(getattr(plan_obj, "parent", None), "profile_name", "")
                if parent_prof and parent_prof in (getattr(cfg, "profiles", None) or {}):
                    if str(getattr(cfg, "active_profile", "") or "") != parent_prof:
                        try:
                            derived = roles.derive_config(cfg, parent_prof)
                            if derived is not None:
                                for attr in ("active_profile", "model", "base_url",
                                             "provider", "api_key", "api_key_env",
                                             "api_key_keyring"):
                                    if hasattr(derived, attr):
                                        setattr(cfg, attr, getattr(derived, attr))
                        except Exception:
                            pass

        _wrapped_apply_security._wp9109_wrapped = True
        jobs._apply_security_choices = _wrapped_apply_security


_install_delegation_hooks()


def _normalize_available_profiles(raw: Any):
    if raw is None:
        return None
    if isinstance(raw, dict):
        out: dict[str, bool] = {}
        for k, v in raw.items():
            name = str(k or "").strip()
            if not name:
                continue
            if isinstance(v, bool):
                out[name] = v
            else:
                sv = str(v or "").strip().lower()
                if sv in ("unavailable", "false", "0"):
                    out[name] = False
                elif sv in ("available", "online", "true", "1", "ok"):
                    out[name] = True
        return out or None
    if isinstance(raw, (list, tuple, set)):
        return {str(x).strip() for x in raw if str(x).strip()}
    return None


def _delegation_cfg_for_request(body: dict):
    with STATE.lock:
        cfg = STATE.cfg
        root = STATE.root
    if cfg is None:
        cfg = STATE.global_config(profile=str(body.get("profile") or "").strip() or None)
    else:
        req_profile = str(body.get("profile") or "").strip()
        if req_profile and req_profile in (getattr(cfg, "profiles", None) or {}):
            cfg = _copy.copy(cfg)
            cfg.active_profile = req_profile
    return cfg, root


def _build_preflight_payload(cfg, root, body: dict, *, lang: str = "en") -> tuple[Any, dict]:
    from pedacito import delegation_plan

    prompt = str(body.get("prompt") or body.get("text") or "").strip()
    parent_ref = str(body.get("parent_ref") or "").strip()
    workers = body.get("workers")
    verify = str(body.get("verification_command") or body.get("verify") or "").strip()
    local_only_raw = body.get("local_only")
    local_only = None if local_only_raw is None else bool(local_only_raw)
    max_cost_raw = body.get("max_cost_usd")
    if max_cost_raw is None:
        max_cost_raw = body.get("max_cost")
    max_cost_usd = None
    if max_cost_raw not in (None, ""):
        try:
            max_cost_usd = float(max_cost_raw)
        except (TypeError, ValueError):
            max_cost_usd = None
    try:
        max_tokens = int(body.get("max_tokens") or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    avail = _normalize_available_profiles(body.get("available_profiles"))

    parsed = delegation_plan.parse_delegation_prompt(prompt) if prompt else None
    plan = delegation_plan.build_delegation_plan(
        cfg,
        prompt,
        parent_ref=parent_ref,
        workers=workers,
        available_profiles=avail,
        verification_command=verify,
        local_only=local_only,
        max_cost_usd=max_cost_usd,
        max_tokens=max_tokens,
    )
    is_delegation = bool(
        plan.workers
        or (parsed is not None and (parsed.worker_requests or parsed.parent_ref))
        or workers
    )
    es = i18n.normalize_lang(lang) == "es"
    plan_only = bool(body.get("plan_only"))
    auto_apply_enabled = (plan.execution_mode == "auto") and not plan_only
    checkpoint_enabled = bool(getattr(cfg, "backup", True))
    eff_verify = plan.verification_command or str(getattr(cfg, "auto_verify", "") or "")
    has_hosted = bool(plan.hosted_profiles)
    hosted_list = list(plan.hosted_profiles)
    hosted_requires_opt_in = (
        has_hosted
        and not plan.authority.auto_route_allow_hosted
        and not plan.authority.local_only
    )
    hosted_summary = (
        (
            f"Compartir contexto del repositorio con perfiles alojados: {', '.join(hosted_list)}"
            if es else
            f"Share repo context with hosted profile(s): {', '.join(hosted_list)}"
        )
        if has_hosted else
        ("Solo ejecucion local (sin trafico externo)." if es else "Local-only execution (zero external traffic).")
    )
    auto_apply_summary = (
        (
            f"Auto-aplicacion {'activa' if auto_apply_enabled else 'desactivada (solo plan)'} "
            f"· Checkpoints {'activos' if checkpoint_enabled else 'desactivados'} "
            f"· Preservar cambios del usuario: {'si' if plan.preserve_user_edits else 'no'}"
        )
        if es else
        (
            f"Auto-apply {'enabled' if auto_apply_enabled else 'off (plan-only)'} "
            f"· Pre-edit checkpoints {'enabled' if checkpoint_enabled else 'off'} "
            f"· Preserve user edits: {'yes' if plan.preserve_user_edits else 'no'}"
        )
    )
    budgets = {
        "max_cost_usd": plan.cost_contract.max_cost_usd,
        "max_tokens": plan.cost_contract.max_tokens,
        "strict_dollar_cap": plan.cost_contract.strict_dollar_cap,
        "unpriced_hosted_profiles": list(plan.cost_contract.unpriced_hosted_profiles),
        "max_task_seconds": int(getattr(cfg, "max_task_seconds", 5400) or 5400),
        "max_wait_seconds": int(
            getattr(cfg, "max_rate_limit_wait_s", 0)
            or getattr(cfg, "rate_limit_max_wait_s", 0)
            or 1800
        ),
        "max_minutes": int(body.get("max_minutes") or getattr(cfg, "auto_max_minutes", 0) or 0),
        "max_steps": int(getattr(cfg, "subagent_max_steps", 8) or 8),
    }

    grant_meta = {
        "allow_subagents": (
            "Allow coding subagents (`general`) for this run",
            "Permitir subagentes de codigo (`general`) en esta ejecucion",
        ),
        "auto_route_allow_hosted": (
            f"Allow hosted repo-context sharing ({', '.join(hosted_list) or 'hosted'}) for this run",
            f"Permitir compartir contexto con modelos alojados ({', '.join(hosted_list) or 'hosted'}) en esta ejecucion",
        ),
        "allow_write": (
            "Allow isolated worktree edits & patch-back for this run",
            "Permitir ediciones en worktree aislado y parcheo en esta ejecucion",
        ),
        "allow_shell": (
            f"Allow verification command ({eff_verify or 'checks'}) for this run",
            f"Permitir comando de verificacion ({eff_verify or 'pruebas'}) en esta ejecucion",
        ),
        "auto_resume_rate_limits": (
            "Auto-resume hosted rate-limit cooldowns within finite wait budget",
            "Reanudar automaticamente pausas por limite de tasa dentro del presupuesto finito",
        ),
    }
    grant_options = []
    for key in plan.authority.missing_authorities:
        en_lbl, es_lbl = grant_meta.get(key, (key, key))
        blocked = (
            (plan.authority.safe_mode and key in ("allow_subagents", "allow_write", "allow_shell"))
            or (plan.authority.local_only and key == "auto_route_allow_hosted")
        )
        grant_options.append({
            "key": key,
            "label": es_lbl if es else en_lbl,
            "label_en": en_lbl,
            "label_es": es_lbl,
            "default_checked": not blocked,
            "blocked": blocked,
            "required": key != "auto_resume_rate_limits",
        })

    workers_dicts = [w.to_dict() for w in plan.workers]
    local_workers = [w for w in workers_dicts if not w["profile"]["is_hosted"]]
    hosted_workers = [w for w in workers_dicts if w["profile"]["is_hosted"]]

    # Separate hard pre-launch blockers (missing/ambiguous/unavailable profile,
    # invalid effort, missing credentials, overlapping scopes, unpriced budget,
    # local_only hosted denial, safe_mode/plan general denial) from authorities
    # that the consolidated run-only confirmation can grant.
    grantable_codes: set[str] = set()
    if not plan.authority.local_only:
        grantable_codes.add("hosted_denied")
    if not plan.authority.safe_mode and plan.authority.permission_mode not in ("plan", "read_only", "readonly"):
        grantable_codes.add("general_role_denied")

    hard_blockers = [
        i.to_dict() for i in plan.blocking_issues
        if i.code not in grantable_codes
    ]
    can_launch = len(hard_blockers) == 0
    blockers = hard_blockers
    issues = [i.to_dict() for i in plan.issues]

    payload = {
        "ok": True,
        "plan_id": plan.plan_id,
        "schedule": plan.hardware_schedule.to_dict() if plan.hardware_schedule else None,
        "default_policy": delegation_plan.default_delegation_policy().to_dict(),
        "is_delegation": is_delegation,
        "valid": can_launch,
        "plan_valid_without_grants": plan.valid,
        "can_launch": can_launch,
        "execution_mode": plan.execution_mode,
        "parent": plan.parent.to_dict(),
        "workers": workers_dicts,
        "local_workers": local_workers,
        "hosted_workers": hosted_workers,
        "roster": {
            "parent": plan.parent.to_dict(),
            "local_profiles": list(plan.local_profiles),
            "hosted_profiles": hosted_list,
            "workers": workers_dicts,
        },
        "blockers": blockers,
        "issues": issues,
        "hosted_context_sharing": {
            "has_hosted": has_hosted,
            "hosted_profiles": hosted_list,
            "allowed": bool(plan.authority.auto_route_allow_hosted),
            "local_only": bool(plan.authority.local_only),
            "requires_opt_in": hosted_requires_opt_in,
            "opt_in_key": "auto_route_allow_hosted",
            "summary": hosted_summary,
        },
        "auto_apply": {
            "enabled": auto_apply_enabled,
            "plan_only": plan_only,
            "checkpoint_enabled": checkpoint_enabled,
            "preserve_user_edits": bool(plan.preserve_user_edits),
            "summary": auto_apply_summary,
        },
        "verification_command": eff_verify,
        "budgets": budgets,
        "authority": plan.authority.to_dict(),
        "requires_confirmation": bool(plan.authority.needs_preflight_confirmation),
        "prior_authority_sufficient": bool(can_launch and not plan.authority.needs_preflight_confirmation),
        "missing_authorities": list(plan.authority.missing_authorities),
        "grant_options": grant_options,
        "plan": plan.to_dict(),
    }
    return plan, payload


@post("/api/delegation/preflight")
def _delegation_preflight(q, body=None):
    """Build an immutable DelegationRunPlan and return upfront preflight summary."""
    body = body or {}
    sid, err = gui_core.resolve_post_session(body)
    if err is not None:
        return err
    with gui_core.use_session_scope(sid):
        cfg, root = _delegation_cfg_for_request(body)
        lang = STATE.user_language()
        plan, payload = _build_preflight_payload(cfg, root, body, lang=lang)
        sess_key = str(getattr(STATE, "session_id", "") or "")
        with _DELEGATION_PLANS_LOCK:
            _DELEGATION_PLANS[plan.plan_id] = (time.monotonic(), plan, sess_key, dict(body))
            if len(_DELEGATION_PLANS) > _DELEGATION_PLANS_MAX:
                oldest = sorted(_DELEGATION_PLANS.items(), key=lambda kv: kv[1][0])[:_DELEGATION_PLANS_MAX // 2]
                for stale_id, _ in oldest:
                    _DELEGATION_PLANS.pop(stale_id, None)
        return 200, payload


def _prepare_delegation_run_opts(body: dict, mode: str) -> tuple[tuple[int, dict] | None, dict]:
    """Validate optional delegation preflight plan & run-only approved grants."""
    from pedacito import delegation_plan

    raw_grants = body.get("approved_grants")
    if raw_grants is None:
        raw_grants = body.get("delegation_grants")
    plan_id = str(body.get("delegation_plan_id") or "").strip()
    if raw_grants is None and not plan_id:
        return None, {}
    if raw_grants is not None and not isinstance(raw_grants, dict):
        return (400, {"ok": False, "detail": "approved_grants must be an object."}), {}

    grants = dict(raw_grants or {})
    cached_entry = None
    if plan_id:
        with _DELEGATION_PLANS_LOCK:
            cached_entry = _DELEGATION_PLANS.get(plan_id)

    cfg, _root = _delegation_cfg_for_request(body)
    isolated_cfg = delegation_plan.apply_approved_grants(cfg, grants)
    req_body = dict((cached_entry[3] if cached_entry is not None else None) or body)
    prompt = str(body.get("text") or body.get("prompt") or req_body.get("prompt") or req_body.get("text") or "")
    verify = str(body.get("verify") or body.get("verification_command") or req_body.get("verification_command") or "")
    post_plan = delegation_plan.build_delegation_plan(
        isolated_cfg,
        prompt,
        parent_ref=str(req_body.get("parent_ref") or ""),
        workers=req_body.get("workers"),
        available_profiles=_normalize_available_profiles(req_body.get("available_profiles")),
        verification_command=verify,
        local_only=req_body.get("local_only"),
    )
    if not post_plan.valid:
        blockers = [i.to_dict() for i in post_plan.blocking_issues]
        detail = "; ".join(i.message for i in post_plan.blocking_issues) or "Delegation preflight blocked."
        return (403, {"ok": False, "detail": detail, "blockers": blockers}), {}

    mode = str(body.get("local_schedule_mode") or "")
    if mode:
        option = post_plan.hardware_schedule.option(mode) if post_plan.hardware_schedule else None
        if not option or not option.allowed:
            return (409, {"ok": False, "detail": i18n.t("gui.tools.changed")}), {}
    extra = {
        "_local_schedule_mode": mode,
        "_delegation_grants": grants,
        "_delegation_plan": post_plan,
    }
    if post_plan.verification_command and not body.get("verify"):
        extra["verify"] = post_plan.verification_command
    return None, extra


def _load_persisted_children(root: Path | None) -> list[dict]:
    if root is None:
        return []
    try:
        from pedacito import session_store
        cur_root = _norm_root_key(root)
        rows: list[dict] = []
        with session_store.SessionStore(root, read_only=True) as store:
            for rec in store.list_sessions(limit=100, include_archived=True):
                meta = dict(getattr(rec, "metadata", None) or {})
                if not meta.get("subagent"):
                    continue
                rec_root = _norm_root_key(getattr(rec, "project_root", ""))
                if rec_root and cur_root and rec_root != cur_root:
                    continue
                cid = str(rec.session_id)
                rows.append({
                    "kind": "subagent",
                    "child_id": cid,
                    "session_id": cid,
                    "run_id": str(meta.get("run_id") or ""),
                    "parent_session_id": str(meta.get("parent_session_id") or ""),
                    "project_root": rec_root or cur_root,
                    "role": str(meta.get("role") or "explore"),
                    "brief": str(getattr(rec, "title", "") or ""),
                    "profile": str(meta.get("profile") or ""),
                    "model": str(meta.get("model") or getattr(rec, "model", "") or ""),
                    "is_hosted": bool(meta.get("is_hosted", False)),
                    "status": _normalize_child_status(getattr(rec, "status", "done"), default="done"),
                    "files_touched": list(meta.get("files_touched") or []),
                    "checks": list(meta.get("checks") or []),
                    "cost_usd": float(meta.get("cost_usd") or 0.0),
                    "tokens_in": int(meta.get("tokens_in") or 0),
                    "tokens_out": int(meta.get("tokens_out") or 0),
                    "duration_s": float(meta.get("duration_s") or 0.0),
                    "worktree_branch": str(meta.get("worktree_branch") or ""),
                    "digest_preview": str(meta.get("digest_preview") or ""),
                    "error": str(meta.get("error") or ""),
                    "started_at": float(getattr(rec, "created_at", 0.0) or 0.0),
                    "updated_at": float(getattr(rec, "updated_at", 0.0) or 0.0),
                })
        return rows
    except Exception:
        return []


def _check_child_project_access(cid: str, current_root: Path | None) -> tuple[bool, str]:
    """Reject cross-project child inspect/cancel/retry/followup (W085)."""
    cur_key = _norm_root_key(current_root)
    with _CHILD_LOCK:
        rec = _CHILD_RECORDS.get(cid)
        if rec is not None:
            rec_root = str(rec.get("project_root") or "")
            if rec_root and cur_key and rec_root != cur_key:
                return False, (
                    f"Refused cross-project child '{cid}' control "
                    f"(child root {rec_root!r} != current project {cur_key!r})."
                )
            if rec_root and not cur_key:
                return False, f"Refused cross-project child '{cid}' control without an open matching project."
    try:
        from pedacito import session_store
        if current_root is not None:
            with session_store.SessionStore(current_root, read_only=True) as store:
                srec = store.get_session(cid)
                if srec is not None:
                    s_root = _norm_root_key(srec.project_root)
                    if s_root and cur_key and s_root != cur_key:
                        return False, (
                            f"Refused cross-project child '{cid}' continuation "
                            f"(session root {srec.project_root!r} != current project {str(current_root)!r})."
                        )
                    return True, ""
        with session_store.SessionStore(None, read_only=True) as gstore:
            grec = gstore.get_session(cid)
            if grec is not None:
                g_root = _norm_root_key(grec.project_root)
                if g_root and g_root != cur_key:
                    return False, (
                        f"Refused cross-project child '{cid}' continuation "
                        f"(session root {grec.project_root!r} != current project {str(current_root or '')!r})."
                    )
    except Exception:
        pass
    return True, ""


def _get_child_for_current_project(cid: str, current_root: Path | None) -> tuple[dict | None, list[dict], tuple[int, dict] | None]:
    ok_proj, err_msg = _check_child_project_access(cid, current_root)
    if not ok_proj:
        return None, [], (403, {"ok": False, "detail": err_msg})

    cur_key = _norm_root_key(current_root)
    found = None
    with _CHILD_LOCK:
        rec = _CHILD_RECORDS.get(cid)
        if rec is not None:
            rec_root = str(rec.get("project_root") or "")
            if not rec_root or not cur_key or rec_root == cur_key:
                found = dict(rec)

    if found is None:
        with STATE.lock:
            job = STATE.job
            if job is not None:
                for item in (job.subagents or []):
                    if (item.get("child_id") or item.get("session_id")) == cid:
                        found = dict(item, project_root=cur_key)
                        break

    turns: list[dict] = []
    if current_root is not None:
        try:
            from pedacito import session_store
            with session_store.SessionStore(current_root, read_only=True) as store:
                srec = store.get_session(cid)
                if srec is not None:
                    s_root = _norm_root_key(srec.project_root)
                    if not s_root or not cur_key or s_root == cur_key:
                        if found is None:
                            meta = dict(getattr(srec, "metadata", None) or {})
                            found = {
                                "kind": "subagent",
                                "child_id": cid,
                                "session_id": cid,
                                "project_root": s_root or cur_key,
                                "role": str(meta.get("role") or "explore"),
                                "brief": str(getattr(srec, "title", "") or ""),
                                "profile": str(meta.get("profile") or ""),
                                "model": str(meta.get("model") or getattr(srec, "model", "") or ""),
                                "status": _normalize_child_status(getattr(srec, "status", "done"), default="done"),
                            }
                        for t in store.lineage(cid)[-20:]:
                            turns.append({
                                "role": str(getattr(t, "role", "user") or "user"),
                                "content": _redact_child_text(getattr(t, "content", "") or "", 1200),
                                "model": str(getattr(t, "model", "") or ""),
                                "profile": str(getattr(t, "profile", "") or ""),
                            })
        except Exception:
            pass
    return found, turns, None


def _list_project_children(current_root: Path | None) -> list[dict]:
    cur_key = _norm_root_key(current_root)
    by_id: dict[str, dict] = {}
    for persisted in _load_persisted_children(current_root):
        by_id[persisted["child_id"]] = persisted
    with STATE.lock:
        job = STATE.job
        if job is not None:
            for item in (job.subagents or []):
                cid = str(item.get("child_id") or item.get("session_id") or "")
                if cid:
                    by_id[cid] = dict(item, project_root=cur_key)
    with _CHILD_LOCK:
        for cid, rec in _CHILD_RECORDS.items():
            rec_root = str(rec.get("project_root") or "")
            if rec_root and cur_key and rec_root != cur_key:
                continue
            if rec_root and not cur_key:
                continue
            by_id[cid] = dict(rec)
    rows = [_sanitize_child_record(v) for v in by_id.values()]
    rows.sort(key=lambda r: float(r.get("updated_at") or r.get("started_at") or 0.0), reverse=True)
    return rows


def _spawn_child_task_async(
    state_obj,
    *,
    cid: str,
    role: str,
    brief: str,
    profile: str,
    evidence_scope: list[str],
    is_followup: bool,
) -> None:
    """Run a child retry or follow-up on a background thread with isolated config."""
    with state_obj.lock:
        root = state_obj.root
        base_cfg = state_obj.cfg
        client = state_obj.client
        parent_sid = str(getattr(state_obj, "session_id", "") or "")
    idx = state_obj.idx  # resolve lazy index outside state_obj.lock
    if base_cfg is None:
        base_cfg = state_obj.global_config()
    run_cfg = session_ctx.clone_config(base_cfg)
    cancel_ev = threading.Event()
    with _CHILD_LOCK:
        _CHILD_CANCELLED_IDS.discard(cid)
        _CHILD_CANCEL_EVENTS[cid] = cancel_ev
    try:
        run_cfg._cancel_event = cancel_ev
    except Exception:
        pass

    _ingest_subagent_event(state_obj, "subagent_start", {
        "child_id": cid,
        "parent_session_id": parent_sid,
        "role": role,
        "brief": brief,
        "profile": profile,
        "model": str(getattr(run_cfg, "model", "") or ""),
        "evidence_scope": evidence_scope,
        "status": "running",
        "ts": time.time(),
    })

    def _worker() -> None:
        from pedacito.tools import execution as exec_mod
        t0 = time.monotonic()
        ok = False
        err_text = ""
        digest = ""
        try:
            args = {
                "role": role,
                "content": brief,
                "evidence_scope": evidence_scope,
            }
            if profile:
                args["profile"] = profile
            if is_followup:
                args["session_id"] = cid
            out = exec_mod.tool_task_dispatch(idx, run_cfg, client, args)
            text = str(out or "")
            if cancel_ev.is_set():
                ok = False
                err_text = "cancelled"
            elif text.startswith("ERROR:"):
                ok = False
                err_text = text
            else:
                ok = True
                digest = text
        except Exception as exc:
            ok = False
            err_text = f"{type(exc).__name__}: {exc}"
        finally:
            with _CHILD_LOCK:
                _CHILD_CANCEL_EVENTS.pop(cid, None)
            status_val = "cancelled" if cancel_ev.is_set() else ("done" if ok else "failed")
            _ingest_subagent_event(state_obj, "subagent_finished", {
                "child_id": cid,
                "parent_session_id": parent_sid,
                "role": role,
                "profile": profile,
                "ok": ok,
                "status": status_val,
                "duration_s": round(time.monotonic() - t0, 3),
                "error": err_text,
                "digest_preview": (digest or err_text)[:240],
                "ts": time.time(),
            })

    run_ctx = session_ctx.SessionContext(
        session_id=parent_sid or "gui-default",
        root=root,
        cfg=run_cfg,
        idx=idx,
        client=client,
        cancel_event=cancel_ev,
    )
    with session_ctx.use_session(run_ctx):
        session_ctx.spawn_thread_with_context(
            _worker, daemon=True, name=f"pedacito-child-{cid[:16]}"
        )


def _agents_list(q, body=None):
    daemon_rows = [_sessions_routes._agent_row(r)
                   for r in _daemon_sessions() if isinstance(r, dict)]
    with STATE.lock:
        root = STATE.root
    child_rows = _list_project_children(root)
    return 200, {"ok": True, "agents": daemon_rows + child_rows}


def _cancel_live_scheduler_child(cid: str) -> bool:
    """Invoke live SubagentScheduler child cancellation hook when available."""
    try:
        from pedacito import subagent as _subagent_mod
        return bool(_subagent_mod.cancel_active_child(cid))
    except Exception:
        pass
    return False


def _cancel_all_live_scheduler_children(fallback_ids=(), root=None) -> list[str]:
    """Invoke live SubagentScheduler cancel-all hook when available."""
    try:
        from pedacito import subagent as _subagent_mod
        hook = _subagent_mod.cancel_all_active_children
        try:
            res = hook(root=root)
        except TypeError:
            # 0-arg hooks (and test doubles) predate the `root` parameter.
            res = hook()
        if isinstance(res, (list, tuple, set)):
            return [str(x) for x in res if str(x or "").strip()]
        return []
    except Exception:
        pass
    return []


def _agents_cancel_all(body=None):
    with STATE.lock:
        root = STATE.root
        active_job = STATE.job if STATE.job is not None and STATE.job.active else None
    cur_key = _norm_root_key(root)
    cancelled_ids: list[str] = []
    preserved_ids: list[str] = []
    to_finish: list[dict] = []

    with _CHILD_LOCK:
        for cid, rec in _CHILD_RECORDS.items():
            rec_root = str(rec.get("project_root") or "")
            if rec_root and cur_key and rec_root != cur_key:
                continue
            st = _normalize_child_status(rec.get("status"), default="running")
            if st in _ACTIVE_CHILD_STATUSES:
                _CHILD_CANCELLED_IDS.add(cid)
                ev = _CHILD_CANCEL_EVENTS.get(cid)
                if ev is not None:
                    ev.set()
                cancelled_ids.append(cid)
                to_finish.append(dict(rec))
            else:
                preserved_ids.append(cid)

    if active_job is not None:
        with STATE.lock:
            for item in (active_job.subagents or []):
                cid = str(item.get("child_id") or item.get("session_id") or "")
                if not cid:
                    continue
                st = _normalize_child_status(item.get("status"), default="running")
                if st in _ACTIVE_CHILD_STATUSES and cid not in cancelled_ids:
                    with _CHILD_LOCK:
                        _CHILD_CANCELLED_IDS.add(cid)
                    cancelled_ids.append(cid)
                    to_finish.append(dict(item))
                elif st not in _ACTIVE_CHILD_STATUSES and cid not in preserved_ids:
                    preserved_ids.append(cid)

    live_cancelled = _cancel_all_live_scheduler_children(cancelled_ids, root=root)
    for live_cid in live_cancelled:
        if live_cid not in cancelled_ids and live_cid not in preserved_ids:
            with _CHILD_LOCK:
                _CHILD_CANCELLED_IDS.add(live_cid)
            cancelled_ids.append(live_cid)
            to_finish.append({"child_id": live_cid, "role": "explore"})

    for rec in to_finish:
        _ingest_subagent_event(STATE, "subagent_finished", {
            "child_id": rec.get("child_id") or rec.get("session_id"),
            "role": rec.get("role") or "explore",
            "profile": rec.get("profile") or "",
            "model": rec.get("model") or "",
            "ok": False,
            "status": "cancelled",
            "error": "cancelled by user",
            "ts": time.time(),
        })
    return 200, {
        "ok": True,
        "cancelled_ids": cancelled_ids,
        "preserved_ids": preserved_ids,
    }


def _agents_route(method: str, path: str, query, body):
    """Dispatch `/api/agents` + child inspect/cancel-one/cancel-all/retry/followup."""
    query = query or {}
    sid_scope = str(
        ((body or {}).get("session_id") if isinstance(body, dict) else "")
        or (query.get("session_id") or [""])[0]
        or ""
    ).strip()
    scope_ctx = (
        gui_core.use_session_scope(sid_scope)
        if sid_scope and REGISTRY.get(sid_scope, create=False) is not None
        else contextlib.nullcontext()
    )
    with scope_ctx:
        parts = [p for p in path.split("/") if p]
        if method == "GET":
            if len(parts) == 2:
                return _agents_list(query, body)
            if len(parts) == 3:
                cid = parts[2]
                if not _agent_sid_ok(cid):
                    return 400, {"ok": False, "detail": "bad session id"}
                with STATE.lock:
                    root = STATE.root
                child, turns, err = _get_child_for_current_project(cid, root)
                if err is not None:
                    return err
                if child is not None:
                    return 200, {
                        "ok": True,
                        "agent": _sanitize_child_record(child),
                        "turns": turns,
                    }
                for row in _daemon_sessions():
                    if isinstance(row, dict) and row.get("session_id") == cid:
                        return 200, {"ok": True, "agent": _sessions_routes._agent_row(row), "turns": []}
                return 404, {"ok": False, "detail": f"unknown agent {cid!r}"}
            return _sessions_routes._agents_route(method, path, query, body)

        if method == "POST" and len(parts) == 3 and parts[2] == "cancel-all":
            return _agents_cancel_all(body)

        if len(parts) != 4:
            return _sessions_routes._agents_route(method, path, query, body)

        cid, action = parts[2], parts[3]
        if not _agent_sid_ok(cid):
            return 400, {"ok": False, "detail": "bad session id"}

        with STATE.lock:
            root = STATE.root

        if action == "cancel":
            child, _turns, err = _get_child_for_current_project(cid, root)
            if err is not None:
                return err
            if child is not None:
                st = _normalize_child_status(child.get("status"), default="running")
                if st in _TERMINAL_CHILD_STATUSES:
                    return 200, {
                        "ok": True,
                        "cancelled": False,
                        "already_terminal": True,
                        "child_id": cid,
                        "agent": _sanitize_child_record(child),
                    }
                with _CHILD_LOCK:
                    _CHILD_CANCELLED_IDS.add(cid)
                    ev = _CHILD_CANCEL_EVENTS.get(cid)
                    if ev is not None:
                        ev.set()
                _cancel_live_scheduler_child(cid)
                _ingest_subagent_event(STATE, "subagent_finished", {
                    "child_id": cid,
                    "role": child.get("role") or "explore",
                    "profile": child.get("profile") or "",
                    "model": child.get("model") or "",
                    "ok": False,
                    "status": "cancelled",
                    "error": "cancelled by user",
                    "ts": time.time(),
                })
                updated, _t, _e = _get_child_for_current_project(cid, root)
                return 200, {
                    "ok": True,
                    "cancelled": True,
                    "child_id": cid,
                    "agent": _sanitize_child_record(updated or child),
                }
            if _cancel_live_scheduler_child(cid):
                with _CHILD_LOCK:
                    _CHILD_CANCELLED_IDS.add(cid)
                _ingest_subagent_event(STATE, "subagent_finished", {
                    "child_id": cid,
                    "role": "explore",
                    "ok": False,
                    "status": "cancelled",
                    "error": "cancelled by user",
                    "ts": time.time(),
                })
                updated, _t, _e = _get_child_for_current_project(cid, root)
                return 200, {
                    "ok": True,
                    "cancelled": True,
                    "child_id": cid,
                    "agent": _sanitize_child_record(updated or {"child_id": cid, "status": "cancelled"}),
                }
            return _sessions_routes._agents_route(method, path, query, body)

        if action == "retry":
            child, _turns, err = _get_child_for_current_project(cid, root)
            if err is not None:
                return err
            if child is None:
                return 404, {"ok": False, "detail": f"unknown child {cid!r}"}
            st = _normalize_child_status(child.get("status"), default="running")
            if st not in ("failed", "cancelled"):
                return 409, {
                    "ok": False,
                    "detail": f"Child '{cid}' is {st}; only failed or cancelled children can be retried.",
                }
            brief = str((body or {}).get("brief") or child.get("brief") or child.get("task") or "").strip()
            if not brief:
                return 400, {"ok": False, "detail": "Child has no brief to retry."}
            _spawn_child_task_async(
                STATE,
                cid=cid,
                role=str(child.get("role") or "explore"),
                brief=brief,
                profile=str(child.get("profile") or ""),
                evidence_scope=list(child.get("evidence_scope") or []),
                is_followup=False,
            )
            updated, _t, _e = _get_child_for_current_project(cid, root)
            return 202, {
                "ok": True,
                "retrying": True,
                "child_id": cid,
                "agent": _sanitize_child_record(updated or child),
            }

        if action == "followup":
            msg = str(
                (body or {}).get("message")
                or (body or {}).get("prompt")
                or (body or {}).get("text")
                or (body or {}).get("brief")
                or ""
            ).strip()
            if not msg:
                return 400, {"ok": False, "detail": "message is required"}
            child, _turns, err = _get_child_for_current_project(cid, root)
            if err is not None:
                return err
            if child is None:
                return 404, {"ok": False, "detail": f"unknown child {cid!r}"}
            st = _normalize_child_status(child.get("status"), default="running")
            if st in _ACTIVE_CHILD_STATUSES:
                return 409, {
                    "ok": False,
                    "detail": f"Child '{cid}' is currently {st}; wait or cancel before follow-up.",
                }
            _spawn_child_task_async(
                STATE,
                cid=cid,
                role=str(child.get("role") or "explore"),
                brief=msg,
                profile=str(child.get("profile") or ""),
                evidence_scope=list(child.get("evidence_scope") or []),
                is_followup=True,
            )
            updated, _t, _e = _get_child_for_current_project(cid, root)
            return 202, {
                "ok": True,
                "followup": True,
                "child_id": cid,
                "agent": _sanitize_child_record(updated or child),
            }

        return _sessions_routes._agents_route(method, path, query, body)
