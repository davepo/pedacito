"""Projects routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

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
    sid = str(body.get("session_id") or "").strip()
    target_state = None
    if sid:
        target_state = REGISTRY.get(sid, create=False)
        if target_state is None:
            return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    reply = _busy_reply(jobs.spawn(
        "project", "opening project",
        lambda job: jobs.open_project(path, profile),
        _target_state=target_state))
    # Additive payload field: once an open completes, `/api/project/environment`
    # (and the job record) expose the structured zero-config detection. The
    # existing POST response shape stays unchanged for older clients.
    return reply


def _project_detection_payload():
    """Structured zero-config detection for the currently open project."""
    import pedacito.workspace as _workspace
    root = _project_root()
    if root is None:
        return {"ok": True, "project": "", "detection": None}
    with STATE.lock:
        detection = getattr(STATE, "project_detection", None)
    if not isinstance(detection, dict) or not detection.get("root"):
        try:
            detection = _workspace.detect_project_environment(root)
        except Exception:
            detection = {}
        with STATE.lock:
            try:
                STATE.project_detection = detection
            except Exception:
                pass
    return {"ok": True, "project": str(root), "detection": detection,
            "environment": detection}


@get("/api/project/environment")
def _project_environment(q, body=None):
    """Detected test runner, local checks, git state and inference servers
    (zero-config, offline: loopback probes only, no downloads)."""
    return 200, _project_detection_payload()


@get("/api/project/detection")
def _project_detection(q, body=None):
    """Alias of `/api/project/environment` for the detection payload."""
    return 200, _project_detection_payload()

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

_PLANNER_GENERATED_MARKER = "> planner-generated: one title = one intended change"


def _plan_git_state(root: Path, plan_name: str) -> tuple[bool, bool]:
    """`(tracked, dirty)` for the auto-plan file, best-effort (never raises).

    `tracked` means git has the file committed; `dirty` means the working-tree
    copy differs from the index. Either means the user owns the file, so a
    reset must preserve it. A non-git folder (or a missing ``git``) reports
    ``(False, False)`` and falls back to the content heuristic.
    """
    try:
        tracked = gitops._git(root, "ls-files", "--", plan_name)
        status = gitops._git(root, "status", "--porcelain=v1", "--", plan_name)
    except Exception:
        return False, False
    is_tracked = bool((tracked.stdout or "").strip())
    is_dirty = bool((status.stdout or "").strip())
    return is_tracked, is_dirty


def _is_plan_checklist(text: str) -> bool:
    """True when `text` is Pedacito's auto-plan checklist shape.

    A generated plan carries the planner marker, or the ``# Plan`` header plus a
    ``Goal:`` line. A bare ``- [ ]`` / ``- [x]`` checklist (no prose) is the
    auto-plan's mid-run form. Anything with free prose is a handwritten plan.
    """
    if _PLANNER_GENERATED_MARKER in text:
        return True
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith("# Plan") and re.search(r"(?m)^Goal: ", text):
        return True
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    return bool(lines) and all(
        re.match(r"^(?:[-*]|\d+[.)])\s*\[[ xX!\-]\]\s", ln) for ln in lines)


def _should_remove_plan(root: Path, plan_path: Path, plan_name: str,
                        explicit=None) -> bool:
    """Whether a Reset may remove the auto-plan file (W021).

    An explicit opt-in/out wins. Otherwise the plan is removed only when
    Pedacito demonstrably owns an *unmodified generated* plan: it is the
    auto-plan checklist shape AND it is neither git-tracked nor dirty (a
    committed or hand-edited PLAN.md is preserved).
    """
    if explicit is True:
        return True
    if explicit is False:
        return False
    if not plan_path.is_file() or plan_path.is_symlink():
        return False
    tracked, dirty = _plan_git_state(root, plan_name)
    if tracked or dirty:
        return False
    try:
        text = plan_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _is_plan_checklist(text)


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
                and not plan_path.is_symlink()):
            # W021: remove the auto-plan only when Pedacito demonstrably owns
            # an unmodified generated plan (or the user explicitly opts in via
            # `remove_plan`). A handwritten, git-tracked, unowned or externally
            # modified PLAN.md is preserved by default. The decision is computed
            # once so the dry-run preview matches the actual reset byte-for-byte.
            if _should_remove_plan(root, plan_path, plan_name,
                                   explicit=body.get("remove_plan")):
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
        # WP-9004 (E-04): a reset rebuilds the STRUCTURAL index by default
        # (seconds, no model calls); AI summaries stay an explicit opt-in.
        job = jobs.spawn("index", "rebuilding index after reset",
                         lambda j: jobs.build_index(j, False))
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
        "records": memory.inspect_records(root),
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
    elif action == "export":
        return 200, {"ok": True, "markdown": memory.export_redacted(
            root, include_global=body.get("include_global") is True)}
    elif action in ("edit", "forget_record"):
        rid = str(body.get("id") or "").strip()
        # The service also accepts substring searches. A UI selection must
        # identify exactly one record, including when the dialog is stale.
        matches = [r for r in memory.inspect_records(root)
                   if memory._row_matches(r, rid)]
        if (len(matches) != 1 or matches[0]["id"] != rid
                or matches[0]["scope"] != body.get("scope")
                or matches[0]["text"] != body.get("original")):
            return 409, {"ok": False, "detail": i18n.t("gui.tools.changed")}
        if action == "edit":
            ok, detail = memory.edit_record(root, rid, text=str(body.get("text") or ""))
            if not ok:
                return 400, {"ok": False, "detail": detail}
        else:
            out["forgot"] = memory.forget_record(root, rid, scope=body["scope"])
    elif action == "forget":
        needle = str(body.get("text") or body.get("needle") or "").strip()
        if not needle:
            return 400, {"ok": False, "detail": "Say which fact to forget."}
        if "original" in body:
            # A legacy markdown line has no record id. Never let a UI
            # selection delete other lines containing the same words.
            matches = [text for sc, _, text in memory.entries(root)
                       if sc == body.get("scope") and needle.lower() in text.lower()]
            if matches != [needle]:
                return 409, {"ok": False, "detail": i18n.t("gui.tools.changed")}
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

def _skills_profile_name(profile: str, cfg) -> str:
    name = str(profile or "").strip()
    if not name and cfg is not None:
        name = str(getattr(cfg, "active_profile", "") or "").strip()
    if not name:
        with STATE.lock:
            name = str(getattr(STATE, "profile_request", "") or "").strip()
    return name


def _skills_gui_session_overrides(profile_name: str) -> dict:
    """Session-only GUI overrides for one profile view (never persisted)."""
    from pedacito import skills
    with STATE.lock:
        buckets = getattr(STATE, "skill_overrides_by_profile", None)
        if not isinstance(buckets, dict):
            buckets = {}
            STATE.skill_overrides_by_profile = buckets
        bucket = buckets.get(profile_name or "")
        return skills.get_session_skill_overrides(bucket) if bucket else {}


def _skills_set_cfg_session_overrides(cfg, overrides: dict) -> None:
    """Attach/clear the in-memory `_session_skill_overrides` cfg attr."""
    if cfg is None:
        return
    try:
        if overrides:
            setattr(cfg, "_session_skill_overrides", dict(overrides))
        elif hasattr(cfg, "_session_skill_overrides"):
            try:
                delattr(cfg, "_session_skill_overrides")
            except Exception:
                setattr(cfg, "_session_skill_overrides", {})
    except Exception:
        pass


def _skills_attach_cfg_session_overrides(cfg, profile_name: str):
    """Attach this profile's GUI session bucket to cfg, never another's."""
    if cfg is None:
        return cfg
    _skills_set_cfg_session_overrides(
        cfg, _skills_gui_session_overrides(profile_name or ""))
    return cfg


def _skills_override_config_path(cfg=None) -> Path:
    """The config file a profile skill override will actually be written to.

    Explicit --config wins, then the loaded cfg's `_config_path`, then the
    user config.  Always resolves to the user config when STATE.cfg is None.
    """
    from pedacito import config as config_mod
    with STATE.lock:
        state_cfg = STATE.cfg if cfg is None else cfg
        args = STATE.args
        explicit = getattr(args, "config", None) if args is not None else None
    if explicit:
        return Path(str(explicit)).expanduser()
    if state_cfg is not None:
        raw = str(getattr(state_cfg, "_config_path", "") or "")
        if raw:
            return Path(raw).expanduser()
    return Path(config_mod.USER_CONFIG).expanduser()


def _skills_known_profiles_in_file(path) -> set[str]:
    """Parse `[profiles.*]` table names directly from the target config."""
    import tomllib
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
        data = tomllib.loads(text) if text.strip() else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return set()
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, dict):
        return set()
    return {str(name) for name, body in profiles.items()
            if isinstance(body, dict)}


def _skills_config_for(profile: str = ""):
    """Resolve the config a skills view/override targets for `profile`.

    The returned cfg carries this profile's in-memory GUI session overrides
    on `_session_skill_overrides` so downstream catalog/select/load/agent
    paths honour them without any persistence.
    """
    from pedacito import config as config_mod
    with STATE.lock:
        cfg = STATE.cfg
        root = STATE.root
        args = STATE.args
        profile_request = str(getattr(STATE, "profile_request", "") or "")
        explicit = getattr(args, "config", None) if args is not None else None
    requested = str(profile or "").strip()
    if not requested and cfg is not None:
        active = str(getattr(cfg, "active_profile", "") or
                     profile_request or "").strip()
        return _skills_attach_cfg_session_overrides(cfg, active)
    load_profile = requested or (profile_request or None)
    explicit_path = Path(str(explicit)) if explicit else None
    if explicit_path is None and cfg is not None:
        cfg_path = str(getattr(cfg, "_config_path", "") or "")
        if cfg_path:
            try:
                candidate = Path(cfg_path)
                user_cfg = Path(config_mod.USER_CONFIG)
                if candidate.exists() and candidate.resolve() != user_cfg.resolve():
                    explicit_path = candidate
            except OSError:
                pass
    try:
        loaded = config_mod.load(
            root=(root if requested else (root if cfg is None else None)),
            explicit=explicit_path,
            profile=load_profile,
            require_hardware=False, warn_budgets=False,
            upgrade_user_config=False)
        if loaded is not None:
            active = str(requested
                         or getattr(loaded, "active_profile", "")
                         or profile_request or "").strip()
            return _skills_attach_cfg_session_overrides(loaded, active)
    except Exception:
        pass
    if requested and cfg is not None:
        import copy as _copy
        c2 = _copy.copy(cfg)
        body = (getattr(cfg, "profiles", None) or {}).get(requested)
        if isinstance(body, dict):
            try:
                valid = set(config_mod._FIELDS or {})
            except Exception:
                try:
                    from dataclasses import fields as _dc_fields
                    valid = {f.name for f in _dc_fields(config_mod.Config)}
                except Exception:
                    valid = set()
            for key, value in body.items():
                if key in valid:
                    setattr(c2, key, value)
            tier = str(body.get("tier") or "")
            if tier:
                c2.active_tier = tier
        c2.active_profile = requested
        return _skills_attach_cfg_session_overrides(c2, requested)
    active = str(requested
                 or (getattr(cfg, "active_profile", "") if cfg is not None else "")
                 or profile_request or "").strip()
    return _skills_attach_cfg_session_overrides(cfg, active)


def _skills_payload(root, task: str = "", *, profile: str = "", cfg=None,
                    session_overrides=None) -> dict:
    from pedacito import evidence_recipes, skills
    if cfg is None:
        cfg = _skills_config_for(profile)
    profile_name = _skills_profile_name(profile, cfg)
    if session_overrides is None:
        session_overrides = _skills_gui_session_overrides(profile_name)
    out: dict = {
        "ok": True,
        "skills": skills.list_skills(
            root, cfg, session_overrides=session_overrides),
        "evidence_recipes": [r.as_dict() for r in evidence_recipes.list_recipes(root)],
    }
    if task.strip():
        out["matches"] = [
            {"name": r["name"], "score": r["score"],
             "state": r.get("state"), "variant": r.get("variant")}
            for r in skills.select_skills(
                root, task, cfg, session_overrides=session_overrides)]
        out["evidence_matches"] = [
            {"name": r["name"], "score": r["score"], "variant": r["variant"]}
            for r in evidence_recipes.select_recipes(root, task)]
    return out


@get("/api/evidence/recipes")
def _evidence_recipes_get(q, body=None):
    """List WP-9504 evidence recipes and optional trigger matches for `task`."""
    from pedacito import evidence_recipes
    root = _effective_root()
    task = str((q.get("task") or [""])[0] or "")
    variant = str((q.get("variant") or ["auto"])[0] or "auto")
    with STATE.lock:
        cfg = STATE.cfg
    try:
        items = evidence_recipes.list_recipes(root)
        chosen = evidence_recipes.resolve_variant(cfg, variant)
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    payload: dict = {
        "ok": True,
        "schema": evidence_recipes.EVIDENCE_SCHEMA,
        "variant": chosen,
        "recipes": [r.as_dict() for r in items],
    }
    if task.strip():
        payload["matches"] = evidence_recipes.select_recipes(
            root, task, cfg, variant=variant)
        payload["rendered"] = evidence_recipes.render_selected(root, task, cfg)
    return 200, payload


@post("/api/evidence/impact")
def _evidence_impact_post(q, body):
    """Run bounded WP-9504 change_impact over the open project."""
    from pedacito import evidence, evidence_recipes
    root = _effective_root()
    target = str(body.get("target") or "").strip()
    symbol = str(body.get("symbol") or "").strip()
    variant = str(body.get("variant") or "auto").strip()
    if not target and not symbol:
        return 400, {"ok": False, "detail": "Pass `symbol` or `target`."}
    with STATE.lock:
        cfg, idx = STATE.cfg, STATE.index
    try:
        chosen = evidence_recipes.resolve_variant(cfg, variant)
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    lim = (evidence_recipes.SMALL_LIMITS if chosen == "small"
           else evidence.DEFAULT_LIMITS)
    res = evidence.change_impact(
        root, target=target or None, symbol=symbol, index=idx, cfg=cfg,
        max_definitions=lim["max_definitions"],
        max_callers=lim["max_callers"],
        max_sites_per_caller=lim["max_sites_per_caller"],
        max_affected_files=lim["max_affected_files"],
        max_tests=lim["max_tests"],
    )
    return 200, res


@post("/api/evidence/failure")
def _evidence_failure_post(q, body):
    """Run bounded WP-9504 failure_extraction on a saved log or text."""
    from pedacito import evidence, evidence_recipes
    root = _effective_root()
    log_path = str(body.get("log_path") or "").strip()
    log_text = str(body.get("log_text") or "")
    repro_key = str(body.get("repro_key") or "").strip()
    variant = str(body.get("variant") or "auto").strip()
    if not log_path and not log_text.strip():
        return 400, {"ok": False, "detail": "Pass `log_path` or `log_text`."}
    with STATE.lock:
        cfg, idx = STATE.cfg, STATE.index
    try:
        chosen = evidence_recipes.resolve_variant(cfg, variant)
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    lim = (evidence_recipes.SMALL_LIMITS if chosen == "small"
           else evidence.DEFAULT_LIMITS)
    res = evidence.failure_extraction(
        log_text=log_text if log_text else None,
        log_path=log_path if log_path else None,
        root=root, index=idx, cfg=cfg, repro_key=repro_key,
        max_failures=lim["max_failures"],
        max_frames=lim["max_frames"],
        max_source_lines=lim["max_source_lines"],
    )
    return 200, res


@post("/api/evidence/completion")
def _evidence_completion_post(q, body):
    """Run bounded WP-9504 completion_evidence for a task/checks."""
    from pedacito import evidence, evidence_recipes
    root = _effective_root()
    task_text = str(body.get("task") or "").strip()
    checks = body.get("checks")
    requirements = body.get("requirements")
    variant = str(body.get("variant") or "auto").strip()
    with STATE.lock:
        cfg, idx = STATE.cfg, STATE.index
    try:
        chosen = evidence_recipes.resolve_variant(cfg, variant)
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    lim = (evidence_recipes.SMALL_LIMITS if chosen == "small"
           else evidence.DEFAULT_LIMITS)
    res = evidence.completion_evidence(
        root, task=task_text, requirements=requirements, checks=checks,
        index=idx,
        max_requirements=lim["max_requirements"],
        max_diff_files=lim["max_diff_files"],
        max_checks=lim["max_checks"],
        max_obligations=lim["max_obligations"],
    )
    return 200, res

@get("/api/skills")
def _skills_get(q, body=None):
    """Every skill (bundled / user / project) with its scope badge and
    WP-9802 tier status; an optional `task` query previews which checklists
    select_skills injects and an optional `profile` selects a profile view.

    With no project open this reads the built-in library plus the user's
    global folder (and any skill saved into the scratchpad project)."""
    task = (q.get("task") or [""])[0]
    profile = (q.get("profile") or [""])[0]
    return 200, _skills_payload(_effective_root(), str(task or ""),
                                profile=str(profile or ""))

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

@post("/api/skills/override")
def _skills_override(q, body):
    """Enable/clear a skill gate override (WP-9802).

    Body: {name, enable, profile?, session?}. `session` defaults true and
    writes only the in-memory per-session/per-profile override map; session
    false persists `skill_overrides = [...]` strictly inside the chosen
    `[profiles.<profile>]` table without touching sibling profiles.
    Returns {ok, skills: [...updated rows...]}.
    """
    from pedacito import skills
    root = _effective_root()
    name = str(body.get("name") or "").strip().lower()
    if not name:
        return 400, {"ok": False, "detail": "A skill name is required."}
    enable = bool(body.get("enable"))
    raw_session = body.get("session", True)
    if isinstance(raw_session, str):
        session_only = raw_session.strip().lower() not in (
            "0", "false", "no", "off")
    else:
        session_only = bool(raw_session)
    requested_profile = str(body.get("profile") or "").strip()
    cfg = _skills_config_for(requested_profile)
    profile_name = _skills_profile_name(requested_profile, cfg)
    if name not in skills._scan(root, cfg):
        return 400, {"ok": False, "detail": f"unknown skill '{name}'"}
    if session_only:
        with STATE.lock:
            buckets = getattr(STATE, "skill_overrides_by_profile", None)
            if not isinstance(buckets, dict):
                buckets = {}
                STATE.skill_overrides_by_profile = buckets
            bucket = buckets.setdefault(profile_name, {})
            skills.set_session_skill_override(bucket, name, enable)
            if not bucket:
                buckets.pop(profile_name, None)
            active_cfg = STATE.cfg
        overrides = _skills_gui_session_overrides(profile_name)
        # Attach to the active per-session cfg only when this bucket belongs
        # to its active profile; otherwise leave sibling profiles untouched.
        for target_cfg in (cfg, active_cfg):
            if target_cfg is None:
                continue
            target_profile = str(
                getattr(target_cfg, "active_profile", "") or "").strip()
            if target_profile == profile_name:
                _skills_set_cfg_session_overrides(target_cfg, overrides)
    else:
        if not profile_name:
            return 400, {"ok": False,
                         "detail": "A profile is required for a profile "
                                   "skill override."}
        target = _skills_override_config_path(cfg)
        known_profiles: set[str] = set()
        loaded_profiles = getattr(cfg, "profiles", None)
        if isinstance(loaded_profiles, dict):
            known_profiles |= {
                str(key) for key, body in loaded_profiles.items()
                if isinstance(body, dict)}
        known_profiles |= _skills_known_profiles_in_file(target)
        if profile_name not in known_profiles:
            return 400, {"ok": False,
                         "detail": f"unknown profile '{profile_name}'"}
        try:
            skills.set_profile_skill_override(
                target, profile_name, name, enable)
        except (ValueError, OSError) as exc:
            return 400, {"ok": False, "detail": str(exc)}
        fresh = _skills_config_for(profile_name)
        if fresh is not None:
            cfg = fresh
        overrides = _skills_gui_session_overrides(profile_name)
        # Keep the session attr honest after a profile-only write: this
        # profile's live bucket is reflected (or cleared) and siblings never
        # inherit it.
        with STATE.lock:
            active_cfg = STATE.cfg
        if active_cfg is not None:
            active_profile = str(
                getattr(active_cfg, "active_profile", "") or "").strip()
            if active_profile == profile_name:
                _skills_set_cfg_session_overrides(active_cfg, overrides)
    out = _skills_payload(root, profile=profile_name, cfg=cfg,
                          session_overrides=overrides)
    out.update(overridden=bool(enable), session=bool(session_only),
               profile=profile_name)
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
    if kind in ("sensors", "checks"):
        from .. import checks as checks_mod
        rows = checks_mod.detect_project_checks(root)
        sensor_rows = [r for r in rows if r.get("kind") == "sensor"]
        report_lines = []
        for row in rows:
            report_lines.append(
                f"{row.get('name') or row.get('kind')}: {row.get('kind')} "
                f"({row.get('command') or row.get('path') or ''})"
                f"{'' if row.get('available', True) else ' [unavailable]'}")
        return 200, {"ok": True, "kind": kind,
                     "passed": all(bool(r.get("available", True))
                                   for r in sensor_rows),
                     "count": len(rows), "checks": rows,
                     "sensors": sensor_rows,
                     "report": "\n".join(report_lines)}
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


def _pending_ext_backups(root: Path) -> list[dict]:
    try:
        from pedacito import external_backups
        return [e for e in external_backups.list_external_backups(root)
                if not e.get("restored")]
    except Exception:
        return []


@get("/api/checkpoints/diff")
def _checkpoints_diff_paginated(q, body=None):
    """Paginated / lazy unified diff for one checkpoint (R4-NEW-02)."""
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
    ext_pending = _pending_ext_backups(root)
    if checkpoint_id == "__external__":
        return 200, {
            "ok": True,
            "checkpoint": "__external__",
            "against": against,
            "files": [],
            "changed_files": [],
            "diff": "",
            "external_pending": ext_pending,
        }

    file_rel = str(q.get("file", [""])[0] or "").strip().replace("\\", "/")
    summary_req = str(q.get("summary", ["0"])[0] or "0").lower() in ("1", "true", "yes")
    try:
        offset = max(0, int(q.get("offset", ["0"])[0] or 0))
    except (TypeError, ValueError):
        offset = 0
    raw_limit = q.get("limit", [None])[0]
    try:
        limit = max(1, min(500, int(raw_limit))) if raw_limit not in (None, "") else 200
    except (TypeError, ValueError):
        limit = 200

    root_path = Path(root).resolve()
    try:
        _data, entry = checkpoints_mod._checkpoint_entry(root_path, checkpoint_id)
        cp_id = str(entry["id"])
        snap = checkpoints_mod._checkpoint_snapshot_map(root_path, cp_id)
        parent_id = str(entry.get("parent_id") or "")
        if against == "parent":
            before = (checkpoints_mod._checkpoint_snapshot_map(root_path, parent_id)
                      if parent_id else {})
            after = snap
        else:
            before = snap
            after = dict(checkpoints_mod.iter_workspace_files(root_path))
    except checkpoints_mod.CheckpointError as e:
        return 404, {"ok": False, "detail": str(e)}
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}

    if file_rel:
        if file_rel not in before and file_rel not in after:
            return 404, {"ok": False, "detail": f"File not in checkpoint diff: {file_rel}"}
        rec = checkpoints_mod._diff_pair(file_rel, before.get(file_rel), after.get(file_rel))
        return 200, {
            "ok": True,
            "id": cp_id,
            "against": against,
            "file": rec,
            "path": file_rel,
            "diff": rec.get("diff") or "",
            "added": int(rec.get("added") or 0),
            "removed": int(rec.get("removed") or 0),
            "external_pending": ext_pending,
        }

    changed = checkpoints_mod._changed_paths(before, after)
    is_large_root = (against == "parent" and not parent_id and len(changed) > 25)
    if summary_req or is_large_root or len(changed) > 50 or raw_limit not in (None, ""):
        page_paths = changed[offset:offset + limit]
        files_out = []
        for rel in page_paths:
            b_ent = before.get(rel)
            a_ent = after.get(rel)
            if b_ent is None and a_ent is not None:
                status = "added"
            elif b_ent is not None and a_ent is None:
                status = "deleted"
            else:
                status = "modified"
            files_out.append({
                "path": rel,
                "status": status,
                "added": 0,
                "removed": 0,
                "diff": "",
                "lazy": True,
            })
        return 200, {
            "ok": True,
            "id": cp_id,
            "label": entry.get("label", ""),
            "against": against,
            "base_id": parent_id if against == "parent" else cp_id,
            "files": files_out,
            "changed_files": page_paths,
            "changed": page_paths,
            "paths": page_paths,
            "diff": "",
            "added": 0,
            "removed": 0,
            "count": len(changed),
            "total_files": len(changed),
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(files_out)) < len(changed),
            "summary_only": True,
            "truncated": True,
            "external_pending": ext_pending,
        }

    try:
        out = checkpoints_mod.diff_checkpoint(root_path, checkpoint_id, against=against)
    except checkpoints_mod.CheckpointError as e:
        return 404, {"ok": False, "detail": str(e)}
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    out["ok"] = True
    out["summary_only"] = False
    out["total_files"] = len(out.get("files") or [])
    out["external_pending"] = ext_pending
    return 200, out

