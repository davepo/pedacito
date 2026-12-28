"""Misc routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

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


# --------------------------------------------------------------------------- #
# WP-9803: Intelligence, Speed & Cost benchmark API
# --------------------------------------------------------------------------- #


def _intelligence_last_locked():
    """The last intelligence run for the current State instance, or None.

    ``STATE.__init__`` does not know about this dynamic field, so pair it with
    the current ``STATE.lock`` identity: a re-initialised State gets a fresh
    lock and therefore never inherits a previous run's stale result.
    """
    sentinel = getattr(STATE, "_benchmark_intelligence_lock", None)
    if sentinel is STATE.lock:
        return getattr(STATE, "benchmark_intelligence", None)
    if sentinel is None:
        return getattr(STATE, "benchmark_intelligence", None)
    return None


def _intelligence_set_last(data):
    with STATE.lock:
        STATE.benchmark_intelligence = data
        STATE._benchmark_intelligence_lock = STATE.lock


def _intelligence_profiles(cfg):
    try:
        known = list(settings_api.known_profiles())
    except Exception:
        known = []
    if not known and cfg is not None:
        profiles = getattr(cfg, "profiles", None)
        if isinstance(profiles, dict) and profiles:
            known = sorted(profiles)
    return known


def _intelligence_cfg():
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is not None:
        return cfg
    try:
        return STATE.global_config()
    except Exception:
        return None


def _coerce_allow_hosted(raw):
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def _run_intelligence_job(job, opts):
    """Background worker for POST /api/benchmarks/intelligence/run."""
    from .. import bench_intelligence
    from .. import config as config_mod
    from ..llm import CancelledError, LLMClient

    profile = str(opts.get("profile") or "").strip()
    tasks = opts.get("tasks")
    allow_hosted = bool(opts.get("allow_hosted", False))
    max_cost = opts.get("max_cost")
    out_dir = opts.get("out_dir") or None
    with STATE.lock:
        current_root = STATE.root
        STATE.benchmark_intelligence = None
        STATE._benchmark_intelligence_lock = STATE.lock
    cfg = config_mod.load(
        root=Path(current_root).expanduser() if current_root else None,
        profile=profile or None, require_hardware=False, warn_budgets=False)
    cfg._cancel_event = job.cancel_event
    activity = STATE.add_message(
        "activity",
        f"Intelligence benchmark on profile '{profile or 'default'}' "
        "starting\u2026", job=job.id)
    mid = int((activity or {}).get("id") or 0)

    def log(line: str) -> None:
        if mid:
            STATE.append_message(mid, "\n" + str(line).rstrip())

    allowed, _reason = bench_intelligence.hosted_guard(
        profile, cfg, allow_hosted, max_cost)
    client = None
    if allowed:
        client = LLMClient(cfg)
        client.cancel_event = job.cancel_event
        with STATE.lock:
            job.client = client
    result = bench_intelligence.run_intelligence_benchmark(
        profile=profile, tasks=tasks, cfg=cfg, root=current_root,
        client=client, allow_hosted=allow_hosted, max_cost=max_cost,
        log=log, out_dir=out_dir, job_id=job.id)
    if job.cancelled:
        raise CancelledError(job.stop_reason or "Stopped by user")
    data = (result.to_dict() if hasattr(result, "to_dict")
            else bench_intelligence.sanitize_report(result))
    _intelligence_set_last(data)
    ok = bool(data.get("ok"))
    level = "ok" if ok else ("warn" if not data.get("refused") else "error")
    ability = data.get("ability") or {}
    timing = data.get("timing") or {}
    cost = data.get("cost") or {}
    lines = [
        f"Intelligence benchmark finished for profile "
        f"`{data.get('profile', profile or 'default')}` "
        f"\u00b7 `{data.get('model', '')}`.",
        "",
        f"- **Ability:** {ability.get('final_solved', 0)}/"
        f"{ability.get('total', 0)} verified "
        f"(first-pass {ability.get('first_pass_solved', 0)}/"
        f"{ability.get('total', 0)})",
        f"- **Speed:** median {float(timing.get('median_solve_s') or 0.0):.2f}s "
        f"\u00b7 cold load {float(timing.get('cold_load_s') or 0.0):.2f}s "
        f"\u00b7 {float(timing.get('solves_per_hour') or 0.0):.1f} solves/hour",
        f"- **Cost:** {cost.get('display', '$0 local')} "
        f"(total ${float(cost.get('cost_usd') or 0.0):.6f})",
    ]
    if data.get("refused"):
        lines.insert(1, f"- **Refused:** {data.get('detail', '')}")
    STATE.add_message(
        "assistant", "\n".join(lines), kind="benchmark", level=level,
        benchmark={
            "benchmark_id": "intelligence",
            "profile": data.get("profile", profile or "default"),
            "score": f"{ability.get('final_solved', 0)}/"
                     f"{ability.get('total', 0)} verified",
        })


@get("/api/benchmarks/intelligence")
def _benchmarks_intelligence(q, body=None):
    """List the WP-9803 intelligence tasks, profiles, guard state and last run.

    Read-only: this route never constructs a model client and never triggers a
    model call or network probe.
    """
    from .. import bench_intelligence
    with STATE.lock:
        last = _intelligence_last_locked()
        job = STATE.job if STATE.job is not None and STATE.job.active else None
        job_info = ({"id": job.id, "kind": job.kind, "title": job.title}
                    if job else None)
    cfg = _intelligence_cfg()
    profiles = _intelligence_profiles(cfg)
    hosted = [name for name in profiles
              if bench_intelligence.profile_is_hosted(name, cfg)]
    local = [name for name in profiles if name not in hosted]
    tasks = bench_intelligence.list_intelligence_tasks()
    guard = bench_intelligence.guard_info(cfg)
    guard["profiles"] = profiles
    guard["hosted_profiles"] = hosted
    guard["local_profiles"] = local
    return 200, {
        "ok": True,
        "tasks": tasks,
        "catalog": tasks,
        "profiles": profiles,
        "hosted_profiles": hosted,
        "local_profiles": local,
        "default_max_cost": bench_intelligence.DEFAULT_MAX_COST_USD,
        "default_max_cost_usd": bench_intelligence.DEFAULT_MAX_COST_USD,
        "last_run": (bench_intelligence.sanitize_report(last)
                     if last is not None else None),
        "guard": guard,
        "job": job_info,
        "supported_formats": ["json", "md"],
    }


@post("/api/benchmarks/intelligence/run")
def _benchmarks_intelligence_run(q, body):
    """Validate consent/cap guard first, then spawn the intelligence job.

    A hosted profile refused by the guard returns 403 with zero model calls
    (no client is constructed and no job is spawned).
    """
    import math

    from .. import bench_intelligence
    body = body if isinstance(body, dict) else {}
    profile = str(body.get("profile") or "").strip()
    try:
        task_ids = bench_intelligence.normalize_task_ids(body.get("tasks"))
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    allow_hosted = _coerce_allow_hosted(body.get("allow_hosted"))
    raw_max = body.get("max_cost")
    max_cost = None
    if raw_max is not None and str(raw_max).strip() != "":
        if isinstance(raw_max, bool):
            return 400, {"ok": False,
                         "detail": "max_cost must be a finite number > 0"}
        try:
            max_cost = float(raw_max)
        except (TypeError, ValueError):
            return 400, {"ok": False,
                         "detail": "max_cost must be a finite number > 0"}
        if not math.isfinite(max_cost):
            return 400, {"ok": False,
                         "detail": "max_cost must be a finite number > 0"}
    out_dir = str(body.get("out_dir") or body.get("base_dir") or "").strip()
    if out_dir:
        p = Path(out_dir).expanduser()
        if p.exists() and not p.is_dir():
            return 400, {"ok": False,
                         "detail": f"output parent is not a directory: {p}"}
        out_dir = str(p)
    cfg = _intelligence_cfg()
    known = _intelligence_profiles(cfg)
    if profile and known and profile not in known:
        return 400, {"ok": False,
                     "detail": f"no profile named {profile!r} "
                               f"(profiles: {', '.join(known) or 'none configured'})"}
    allowed, reason = bench_intelligence.hosted_guard(
        profile, cfg, allow_hosted, max_cost)
    if not allowed:
        return 403, {
            "ok": False,
            "refused": True,
            "detail": reason,
            "profile": profile,
            "hosted": bench_intelligence.profile_is_hosted(profile, cfg),
            "guard": {"allowed": False, "reason": reason},
            "live_calls": 0,
        }
    opts = {
        "profile": profile,
        "tasks": task_ids,
        "allow_hosted": allow_hosted,
        "max_cost": max_cost,
        "out_dir": out_dir,
    }
    job = jobs.spawn(
        "intelligence_benchmark",
        f"intelligence benchmark \u00b7 {profile or 'default'}",
        lambda j: _run_intelligence_job(j, opts))
    if job is None:
        return 409, {"ok": False,
                     "detail": "Another job is running. Wait for it or stop it."}
    if body.get("wait"):
        try:
            timeout = float(body.get("timeout") or 1800)
        except (TypeError, ValueError):
            timeout = 1800.0
        if job.thread is not None:
            job.thread.join(max(1.0, timeout))
        with STATE.lock:
            result = _intelligence_last_locked()
        if result and result.get("job_id") == job.id:
            return 200, {**result, "ok": bool(result.get("ok")),
                         "job": job.id}
        return 202, {"ok": True, "job": job.id, "pending": True,
                     "detail": "The intelligence benchmark is still running; "
                               "poll /api/benchmarks/intelligence for its "
                               "last_run."}
    return 202, {
        "ok": True,
        "job": job.id,
        "kind": "intelligence",
        "profile": profile or "default",
        "tasks": task_ids,
        "allow_hosted": allow_hosted,
        "max_cost": max_cost,
    }


@post("/api/benchmarks/intelligence/export")
def _benchmarks_intelligence_export(q, body):
    """Return a sanitized JSON/Markdown export of the last (or supplied) run."""
    from .. import bench_intelligence
    body = body if isinstance(body, dict) else {}
    fmt = str(body.get("format") or "json").strip().lower()
    if fmt == "markdown":
        fmt = "md"
    if fmt not in ("json", "md"):
        return 400, {"ok": False,
                     "detail": "format must be 'json' or 'md'"}
    run = body.get("run")
    if run is None:
        with STATE.lock:
            run = _intelligence_last_locked()
    if run is None:
        return 400, {"ok": False,
                     "detail": "No intelligence benchmark run available to "
                               "export yet."}
    if not isinstance(run, dict):
        return 400, {"ok": False, "detail": "run must be a JSON object"}
    try:
        content = bench_intelligence.sanitize_intelligence_report(run, fmt)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    ext = "json" if fmt == "json" else "md"
    return 200, {
        "ok": True,
        "format": fmt,
        "filename": f"intelligence-benchmark.{ext}",
        "content": content,
    }


# --------------------------------------------------------------------------- #
# WP-9804: Real-world vs advertised cost benchmark API
# --------------------------------------------------------------------------- #


def _cost_last_locked():
    sentinel = getattr(STATE, "_benchmark_cost_lock", None)
    if sentinel is STATE.lock:
        return getattr(STATE, "benchmark_cost", None)
    if sentinel is None:
        return getattr(STATE, "benchmark_cost", None)
    return None


def _cost_set_last(data):
    with STATE.lock:
        STATE.benchmark_cost = data
        STATE._benchmark_cost_lock = STATE.lock


def _cost_cfg():
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is not None:
        return cfg
    try:
        return STATE.global_config()
    except Exception:
        return None


def _cost_profiles(cfg):
    try:
        known = list(settings_api.known_profiles())
    except Exception:
        known = []
    if not known and cfg is not None:
        profiles = getattr(cfg, "profiles", None)
        if isinstance(profiles, dict) and profiles:
            known = sorted(profiles)
    return known


def _query_first(q, key, default=""):
    if not isinstance(q, dict):
        return default
    val = q.get(key)
    if isinstance(val, (list, tuple)):
        return val[0] if val else default
    if val is None:
        return default
    return val


def _cost_evidence_bundle(cfg, profiles):
    from .. import economy_benchmark
    evidence = economy_benchmark.load_benchmark_evidence(
        cfg, profiles=profiles)
    latest = None
    if evidence:
        latest = max(evidence.values(),
                     key=lambda e: str(e.get("measured_at") or ""))
    bundle = {
        "label": economy_benchmark.COST_BENCHMARK_LABEL,
        "profiles": evidence,
        "latest": latest,
    }
    if isinstance(latest, dict):
        for key in ("effective_multiplier", "measured_at", "workload_suite",
                    "simulated"):
            if key in latest:
                bundle[key] = latest[key]
    for name, ev in evidence.items():
        bundle.setdefault(name, ev)
    return bundle


@get("/api/benchmarks/cost")
def _benchmarks_cost(q, body=None):
    """List cost benchmark fixtures, profiles, guard state and latest report.

    Deterministic recorded/loopback replays only; this route never constructs
    a model client and never makes a provider network call.
    """
    from .. import economy_benchmark
    with STATE.lock:
        last = _cost_last_locked()
        job = STATE.job if STATE.job is not None and STATE.job.active else None
        job_info = ({"id": job.id, "kind": job.kind, "title": job.title}
                    if job else None)
    cfg = _cost_cfg()
    profiles = _cost_profiles(cfg)
    hosted = [name for name in profiles
              if economy_benchmark.profile_is_hosted(name, cfg)]
    local = [name for name in profiles if name not in hosted]
    guard = economy_benchmark.cost_guard_info(cfg)
    guard["profiles"] = profiles
    guard["hosted_profiles"] = hosted
    guard["local_profiles"] = local
    fixtures = list(economy_benchmark.COST_FIXTURE_NAMES)
    catalog = economy_benchmark.list_cost_fixtures()
    if isinstance(last, dict):
        report = dict(last)
    else:
        report = economy_benchmark.run_cost_benchmark(
            fixture="all", cfg=cfg, persist=False)
        _cost_set_last(dict(report))
    return 200, {
        "ok": True,
        "schema": economy_benchmark.COST_BENCHMARK_SCHEMA,
        "label": economy_benchmark.COST_BENCHMARK_LABEL,
        "report": report,
        "last_run": report,
        "fixtures": fixtures,
        "catalog": catalog,
        "fixture_catalog": catalog,
        "profiles": profiles,
        "hosted_profiles": hosted,
        "local_profiles": local,
        "guard": guard,
        "model_card_evidence": _cost_evidence_bundle(cfg, profiles),
        "default_max_cost": 1.0,
        "default_max_cost_usd": 1.0,
        "job": job_info,
        "supported_formats": ["json", "csv"],
    }


@post("/api/benchmarks/cost/run")
def _benchmarks_cost_run(q, body):
    """Run the WP-9804 cost benchmark with strict hosted consent/cap guard."""
    from decimal import Decimal, InvalidOperation

    from .. import economy_benchmark
    body = body if isinstance(body, dict) else {}
    profile = str(body.get("profile") or "").strip()
    allow_hosted = _coerce_allow_hosted(body.get("allow_hosted"))
    raw_max = body.get("max_cost")
    max_cost = None
    if raw_max is not None and str(raw_max).strip() != "":
        if isinstance(raw_max, bool):
            return 400, {"ok": False,
                         "detail": "max_cost must be a finite number > 0"}
        try:
            dec = Decimal(str(raw_max))
        except (InvalidOperation, ValueError, TypeError):
            return 400, {"ok": False,
                         "detail": "max_cost must be a finite number > 0"}
        if not dec.is_finite():
            return 400, {"ok": False,
                         "detail": "max_cost must be a finite number > 0"}
        max_cost = raw_max
    try:
        fixtures = economy_benchmark.normalize_cost_fixtures(
            body.get("fixture", "all"))
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    cfg = _cost_cfg()
    known = _cost_profiles(cfg)
    if profile and known and profile not in known:
        return 400, {"ok": False,
                     "detail": f"no profile named {profile!r} "
                               f"(profiles: {', '.join(known) or 'none configured'})"}
    try:
        result = economy_benchmark.run_cost_benchmark(
            profile=profile, fixture=fixtures, cfg=cfg,
            allow_hosted=allow_hosted, max_cost=max_cost, persist=True)
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    if result.get("refused"):
        out = dict(result)
        out.update({
            "ok": False,
            "refused": True,
            "detail": str(result.get("detail") or ""),
            "sends": 0,
            "live_calls": 0,
            "report": dict(result),
        })
        return 403, out
    _cost_set_last(dict(result))
    out = dict(result)
    out["ok"] = True
    out["report"] = dict(result)
    return 200, out


@get("/api/benchmarks/cost/export")
def _benchmarks_cost_export(q, body=None):
    """Return a deterministic JSON/CSV export of the latest cost benchmark."""
    from .. import economy_benchmark
    body = body if isinstance(body, dict) else {}
    fmt = str(_query_first(q, "format", "")
              or body.get("format") or "json").strip().lower()
    if fmt not in ("json", "csv"):
        return 400, {"ok": False,
                     "detail": "format must be 'json' or 'csv'"}
    run = body.get("run")
    if run is None:
        with STATE.lock:
            run = _cost_last_locked()
    if run is None:
        return 400, {"ok": False,
                     "detail": "No cost benchmark run available to export yet."}
    if not isinstance(run, dict):
        return 400, {"ok": False, "detail": "run must be a JSON object"}
    try:
        content = economy_benchmark.cost_export_content(run, fmt)
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    return 200, {
        "ok": True,
        "format": fmt,
        "filename": f"cost-benchmark.{fmt}",
        "content": content,
    }


# --------------------------------------------------------------------------- #
# WP-9904: Project recipes (rationale memory), deterministic sensors and the
# safe importer API. The backend modules are owned by a parallel slice, so
# every call below is defensive: a missing module or function answers with a
# clear "unavailable" payload instead of a 500, and nothing here trusts a
# caller-supplied path (the backend's own safe-path checks stay in charge).
# --------------------------------------------------------------------------- #


def _wp9904_module(name):
    """`pedacito.<name>` or None when the backend slice has not landed yet."""
    import importlib
    try:
        return importlib.import_module("pedacito." + name)
    except Exception:
        return None


def _wp9904_fn(mod, name):
    return getattr(mod, name, None) if mod is not None else None


def _wp9904_root():
    with STATE.lock:
        root = STATE.root
    return Path(root).expanduser() if root else None


def _wp9904_cfg():
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is not None:
        return cfg
    try:
        return STATE.global_config()
    except Exception:
        return None


def _wp9904_unavailable(what):
    return 200, {
        "ok": False,
        "available": False,
        "detail": f"{what} is not available in this build yet "
                  "(the backend module is missing).",
    }


def _wp9904_json_safe(value, depth=0):
    """Best-effort JSON-safe copy: Paths to strings, tuples/sets to lists,
    dataclass-ish objects to dicts. Anything exotic degrades to `str()`."""
    if depth > 6:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    try:
        import dataclasses
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            value = dataclasses.asdict(value)
        else:
            asdict = getattr(value, "as_dict", None)
            if callable(asdict):
                value = asdict()
            elif isinstance(value, (list, tuple, set, frozenset)):
                return [_wp9904_json_safe(v, depth + 1) for v in value]
            elif isinstance(value, dict):
                return {str(k): _wp9904_json_safe(v, depth + 1)
                        for k, v in value.items()}
    except Exception:
        return str(value)
    if isinstance(value, dict):
        return {str(k): _wp9904_json_safe(v, depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_wp9904_json_safe(v, depth + 1) for v in value]
    return str(value)


def _wp9904_call(fn, *args, **kwargs):
    """Call a backend function, dropping keyword arguments its signature does
    not accept (the parallel backend slice may lag this API surface)."""
    if fn is None:
        return None
    import inspect
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    kwargs = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **kwargs)


def _wp9904_str_list(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        return [p.strip() for p in raw.split(",") if p.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [str(p).strip() for p in raw if str(p).strip()]
    return []


def _wp9904_recipe_error_status(exc):
    """404 for unknown ids, 400 for everything else the backend refused."""
    name = type(exc).__name__.lower()
    text = str(exc or "").lower()
    if "not found" in text or "unknown" in text or "notfound" in name:
        return 404
    return 400


@get("/api/recipes")
def _recipes_get(q, body=None):
    """Project recipes (rationale memory): every stored problem->fix recipe,
    a status summary and, with `?task=`, the quiet suggestions for that task."""
    task = ""
    if isinstance(q, dict):
        task = (q.get("task") or [""])[0] or ""
    task = str(task or "").strip()
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: project recipes live "
                               "inside the project's .pedacito state."}
    mod = _wp9904_module("evidence_recipes")
    list_fn = _wp9904_fn(mod, "list_project_recipes")
    if list_fn is None:
        return _wp9904_unavailable("Project recipes")
    cfg = _wp9904_cfg()
    try:
        try:
            rows = list_fn(root, cfg=cfg)
        except TypeError:
            rows = list_fn(root)
    except Exception as exc:
        return _wp9904_recipe_error_status(exc), {
            "ok": False, "detail": str(exc)}
    recipes = _wp9904_json_safe(rows)
    summary = {"total": len(recipes)}
    for row in recipes:
        status = str((row or {}).get("status") or "active").lower()
        summary[status] = summary.get(status, 0) + 1
    out = {"ok": True, "recipes": recipes, "summary": summary}
    if task:
        skills_mod = _wp9904_module("skills")
        suggest_fn = _wp9904_fn(skills_mod, "project_recipe_suggestions")
        if suggest_fn is not None:
            try:
                try:
                    sugg = suggest_fn(root, task, cfg=cfg)
                except TypeError:
                    sugg = suggest_fn(root, task)
                if sugg:
                    out["suggestions"] = _wp9904_json_safe(sugg)
            except Exception:
                pass  # suggestions are a quiet extra; never fail the list
    return 200, out


@post("/api/recipes")
def _recipes_post(q, body):
    """Mutate project recipes: {action: promote|verify|retire|contradict|use}.

    promote needs problem/fix/verification_rationale; verify/retire/contradict
    need recipe_id (retire takes a reason); use resolves one recipe, or, with
    `task`, the recipes selected for that task."""
    body = body if isinstance(body, dict) else {}
    action = str(body.get("action") or "").strip().lower()
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: project recipes live "
                               "inside the project's .pedacito state."}
    mod = _wp9904_module("evidence_recipes")
    if mod is None:
        return _wp9904_unavailable("Project recipes")
    recipe_id = str(body.get("recipe_id") or body.get("id") or "").strip()
    cfg = _wp9904_cfg()

    if action == "promote":
        problem = str(body.get("problem") or "").strip()
        fix = str(body.get("fix") or "").strip()
        rationale = str(body.get("verification_rationale")
                        or body.get("rationale") or "").strip()
        missing = [label for label, val in
                   (("problem", problem), ("fix", fix),
                    ("verification_rationale", rationale)) if not val]
        if missing:
            return 400, {"ok": False,
                         "detail": "Missing required field(s): "
                                   + ", ".join(missing)}
        fn = _wp9904_fn(mod, "promote_project_recipe")
        if fn is None:
            return _wp9904_unavailable("Recipe promotion")
        kwargs = {
            "problem": problem,
            "fix": fix,
            "verification_rationale": rationale,
            "model_tier": str(body.get("model_tier") or "").strip(),
            "model_version": str(body.get("model_version") or "").strip(),
            "prerequisites": _wp9904_str_list(body.get("prerequisites")),
            "scope": _wp9904_str_list(body.get("scope")),
            "source_sha": str(body.get("source_sha") or "").strip(),
            "rollback_ref": str(body.get("rollback_ref") or "").strip(),
            "target_files": _wp9904_str_list(body.get("target_files")),
        }
        if recipe_id:
            kwargs["recipe_id"] = recipe_id
        try:
            result = _wp9904_call(fn, root, **kwargs)
        except Exception as exc:
            return _wp9904_recipe_error_status(exc), {
                "ok": False, "detail": str(exc)}
        return 200, {"ok": True, "action": "promote",
                     "recipe": _wp9904_json_safe(result)}

    if action == "verify":
        if not recipe_id:
            return 400, {"ok": False, "detail": "recipe_id is required."}
        fn = _wp9904_fn(mod, "verify_project_recipe")
        if fn is None:
            return _wp9904_unavailable("Recipe verification")
        try:
            try:
                result = fn(root, recipe_id, cfg=cfg)
            except TypeError:
                result = fn(root, recipe_id)
        except Exception as exc:
            return _wp9904_recipe_error_status(exc), {
                "ok": False, "detail": str(exc)}
        return 200, {"ok": True, "action": "verify", "recipe_id": recipe_id,
                     "recipe": _wp9904_json_safe(result)}

    if action in ("retire", "contradict"):
        if not recipe_id:
            return 400, {"ok": False, "detail": "recipe_id is required."}
        reason = str(body.get("reason") or "").strip()
        if not reason:
            return 400, {"ok": False,
                         "detail": "A reason is required to retire a recipe."}
        fn = _wp9904_fn(mod, "contradict_project_recipe")
        if fn is None:
            return _wp9904_unavailable("Recipe retirement")
        try:
            try:
                result = fn(root, recipe_id, reason=reason, cfg=cfg)
            except TypeError:
                result = fn(root, recipe_id, reason=reason)
        except Exception as exc:
            return _wp9904_recipe_error_status(exc), {
                "ok": False, "detail": str(exc)}
        return 200, {"ok": True, "action": action, "recipe_id": recipe_id,
                     "recipe": _wp9904_json_safe(result)}

    if action == "use":
        fn = _wp9904_fn(mod, "get_project_recipe")
        select_fn = _wp9904_fn(mod, "select_project_recipes")
        task = str(body.get("task") or "").strip()
        if task and select_fn is not None:
            try:
                try:
                    result = select_fn(root, task, cfg=cfg)
                except TypeError:
                    result = select_fn(root, task)
                return 200, {"ok": True, "action": "use", "task": task,
                             "recipes": _wp9904_json_safe(result)}
            except Exception as exc:
                return _wp9904_recipe_error_status(exc), {
                    "ok": False, "detail": str(exc)}
        if not recipe_id:
            return 400, {"ok": False,
                         "detail": "Provide recipe_id or task to use a "
                                   "recipe."}
        if fn is None:
            return _wp9904_unavailable("Project recipes")
        try:
            try:
                result = fn(root, recipe_id, cfg=cfg)
            except TypeError:
                result = fn(root, recipe_id)
        except Exception as exc:
            return _wp9904_recipe_error_status(exc), {
                "ok": False, "detail": str(exc)}
        if result is None:
            return 404, {"ok": False,
                         "detail": f"unknown project recipe: {recipe_id}"}
        return 200, {"ok": True, "action": "use", "recipe_id": recipe_id,
                     "recipe": _wp9904_json_safe(result)}

    return 400, {"ok": False,
                 "detail": "action must be one of promote, verify, retire, "
                           "contradict or use."}


@get("/api/rules/sensor-candidates")
def _sensor_candidates_get(q, body=None):
    """Rules that look mechanically checkable, as sensor-promotion candidates."""
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: sensor candidates are "
                               "read from the project's rules."}
    mod = _wp9904_module("sensor_promotion")
    fn = _wp9904_fn(mod, "list_rule_candidates")
    if fn is None:
        return _wp9904_unavailable("Sensor candidates")
    try:
        candidates = fn(root)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    candidates = _wp9904_json_safe(candidates)
    out = {"ok": True, "candidates": candidates}
    brevity_fn = _wp9904_fn(mod, "agents_brevity")
    if brevity_fn is not None:
        try:
            info = _wp9904_json_safe(brevity_fn(root))
        except Exception:
            info = None
        if isinstance(info, dict):
            out["agents_md"] = info
            out["agents_brevity"] = int(info.get("chars") or 0)
    if "agents_brevity" not in out:
        for row in candidates:
            if isinstance(row, dict) and "agents_brevity" in row:
                out["agents_brevity"] = row.get("agents_brevity")
                break
    return 200, out


@post("/api/rules/promote-sensor")
def _promote_sensor_post(q, body):
    """Promote one rule to a deterministic sensor: {rule|rule_id, kind, ...}."""
    body = body if isinstance(body, dict) else {}
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: sensors live inside "
                               "the project's .pedacito state."}
    kind = str(body.get("kind") or "pytest").strip().lower()
    if kind not in ("pytest", "ruff", "typecheck"):
        return 400, {"ok": False,
                     "detail": "kind must be one of pytest, ruff, typecheck."}
    rule = body.get("rule")
    rule_id = str(body.get("rule_id") or "").strip()
    if not rule and not rule_id:
        return 400, {"ok": False,
                     "detail": "Provide the rule text or a rule_id."}
    mod = _wp9904_module("sensor_promotion")
    fn = _wp9904_fn(mod, "promote_rule_to_sensor")
    if fn is None:
        return _wp9904_unavailable("Sensor promotion")
    kwargs = {
        "rule": rule,
        "kind": kind,
        "rule_id": rule_id or None,
        "command": str(body.get("command") or "").strip() or None,
        "scope": _wp9904_str_list(body.get("scope")) or None,
        "dry_run": bool(body.get("dry_run")),
        "remove_from_source": bool(body.get("remove_from_source")),
    }
    try:
        result = _wp9904_call(fn, root, **kwargs)
    except Exception as exc:
        return _wp9904_recipe_error_status(exc), {
            "ok": False, "detail": str(exc)}
    return 200, {"ok": True, "kind": kind,
                 "sensor": _wp9904_json_safe(result)}


@get("/api/sensors")
def _sensors_get(q, body=None):
    """The project's deterministic sensor registry."""
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: sensors live inside "
                               "the project's .pedacito state."}
    mod = _wp9904_module("sensor_promotion")
    fn = _wp9904_fn(mod, "list_sensors")
    if fn is None:
        return _wp9904_unavailable("Sensors")
    try:
        sensors = fn(root)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    return 200, {"ok": True, "sensors": _wp9904_json_safe(sensors)}


@post("/api/sensors/run")
def _sensors_run_post(q, body):
    """Run one sensor ({id}) or every sensor; the report is fail-closed."""
    body = body if isinstance(body, dict) else {}
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: sensors live inside "
                               "the project's .pedacito state."}
    mod = _wp9904_module("sensor_promotion")
    sensor_id = str(body.get("id") or body.get("sensor_id") or "").strip()
    if sensor_id:
        fn = _wp9904_fn(mod, "run_sensor")
        if fn is None:
            return _wp9904_unavailable("Sensor runs")
        try:
            result = fn(root, sensor_id)
        except Exception as exc:
            return _wp9904_recipe_error_status(exc), {
                "ok": False, "detail": str(exc)}
        return 200, {"ok": True, "report": _wp9904_json_safe(result)}
    fn = _wp9904_fn(mod, "run_sensors")
    if fn is None:
        return _wp9904_unavailable("Sensor runs")
    only = _wp9904_str_list(body.get("only")) or None
    try:
        try:
            result = fn(root, only=only)
        except TypeError:
            result = fn(root)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    return 200, {"ok": True, "report": _wp9904_json_safe(result)}


@get("/api/import/preview")
def _import_preview_get(q, body=None):
    """Dry-run import preview for `?path=`; reads only, never writes."""
    path = ""
    if isinstance(q, dict):
        path = (q.get("path") or [""])[0] or ""
    return _import_preview_impl(str(path or "").strip(), None, "auto")


@post("/api/import/preview")
def _import_preview_post(q, body):
    """Dry-run import preview for {path, kind?, text?}; never writes."""
    body = body if isinstance(body, dict) else {}
    kind = str(body.get("kind") or "auto").strip().lower() or "auto"
    path = str(body.get("path") or "").strip()
    text = body.get("text")
    if text is not None and not isinstance(text, str):
        text = None
    return _import_preview_impl(path, text, kind)


def _import_preview_impl(path, text, kind):
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: imports land inside "
                               "the open project."}
    if not path and not text:
        return 400, {"ok": False,
                     "detail": "Provide a path (or raw text) to preview."}
    mod = _wp9904_module("importers")
    fn = _wp9904_fn(mod, "preview_import")
    if fn is None:
        return _wp9904_unavailable("Import preview")
    try:
        try:
            preview = fn(root, text if text else path, kind=kind)
        except TypeError:
            preview = fn(root, text if text else path)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    out = _wp9904_json_safe(preview)
    if isinstance(out, dict):
        out["ok"] = bool(out.get("ok", True))
        out.setdefault("dry_run", True)
    return 200, out


@post("/api/import/apply")
def _import_apply_post(q, body):
    """Apply a previewed import: {path, kind?, on_conflict?, preview?}.

    The backend's own preview (passed back as `preview` when the client has
    one) or a fresh dry-run gates every write; refused secrets and execution
    grants are never imported."""
    body = body if isinstance(body, dict) else {}
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: imports land inside "
                               "the open project."}
    kind = str(body.get("kind") or "auto").strip().lower() or "auto"
    on_conflict = str(body.get("on_conflict") or "skip").strip().lower()
    if on_conflict not in ("skip", "overwrite"):
        return 400, {"ok": False,
                     "detail": "on_conflict must be skip or overwrite."}
    mod = _wp9904_module("importers")
    fn = _wp9904_fn(mod, "apply_import")
    if fn is None:
        return _wp9904_unavailable("Import apply")
    target = body.get("preview")
    if not isinstance(target, (dict, str)) or not target:
        target = str(body.get("path") or "").strip()
    if not target:
        return 400, {"ok": False,
                     "detail": "Provide the previewed path (or preview "
                               "object) to apply."}
    try:
        try:
            result = fn(root, target, kind=kind, on_conflict=on_conflict)
        except TypeError:
            result = fn(root, target)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    out = _wp9904_json_safe(result)
    if isinstance(out, dict):
        out["ok"] = bool(out.get("ok", True))
    return 200, out


@post("/api/import/rollback")
def _import_rollback_post(q, body):
    """Undo a previous apply: {rollback_id?} (latest snapshot when omitted)."""
    body = body if isinstance(body, dict) else {}
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: import snapshots live "
                               "inside the project."}
    mod = _wp9904_module("importers")
    fn = _wp9904_fn(mod, "rollback_import")
    if fn is None:
        return _wp9904_unavailable("Import rollback")
    rollback_id = str(body.get("rollback_id") or "").strip() or None
    try:
        result = fn(root, rollback_id)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    out = _wp9904_json_safe(result)
    if isinstance(out, dict):
        out["ok"] = bool(out.get("ok", True))
    return 200, out


@get("/api/import/rollbacks")
def _import_rollbacks_get(q, body=None):
    """Import snapshots kept by the backend, newest first (best effort)."""
    root = _wp9904_root()
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first: import snapshots live "
                               "inside the project."}
    mod = _wp9904_module("importers")
    fn = None
    for name in ("list_rollbacks", "list_snapshots", "rollback_list"):
        fn = _wp9904_fn(mod, name)
        if fn is not None:
            break
    if fn is None:
        return 200, {"ok": True, "rollbacks": [],
                     "detail": "Snapshot listing is not available in this "
                               "build yet."}
    try:
        rollbacks = fn(root)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    return 200, {"ok": True, "rollbacks": _wp9904_json_safe(rollbacks)}

