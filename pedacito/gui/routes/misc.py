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

