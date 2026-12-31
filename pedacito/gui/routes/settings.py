"""Settings routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403
from ... import isolation as _isolation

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
    writes. Local only by default: the Markdown is returned to this page and
    nothing is uploaded; the user copies or saves it by hand. Optional model
    synthesis requires an explicit hosted consent preview token + cost cap, and
    the returned Markdown/JSON always passes the post-edit redaction gate."""
    from .. import autopsy as autopsy_mod
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": i18n.t("gui.debug_report.no_project")}
    body = body if isinstance(body, dict) else {}
    run_id = str(body.get("run") or "last").strip()[:200] or "last"
    use_model = bool(body.get("use_model", False))
    preview_token = str(body.get("preview_token")
                        or body.get("consent_token") or "").strip() or None
    hosted_consent = (body.get("hosted_consent") is True
                      or body.get("consent") is True)
    has_max_cost = body.get("max_cost") is not None
    try:
        cfg = _security_cfg()
    except Exception:
        cfg = None
    root_path = Path(root)
    if (use_model and hosted_consent and preview_token and has_max_cost):
        report = autopsy_mod.generate_debug_report(
            root_path, cfg=cfg, run_id=run_id, client=None, use_model=True,
            hosted_consent=True, preview_token=preview_token,
            max_cost=body.get("max_cost"))
    else:
        report = autopsy_mod.generate_debug_report(
            root_path, cfg=cfg, run_id=run_id, use_model=False)
    payload = autopsy_mod.debug_report_payload(report)
    markdown = str(payload.get("markdown") or "")
    json_text = json.dumps(payload, ensure_ascii=False, indent=2,
                           default=str)
    recheck_md = autopsy_mod.recheck_redaction(markdown, root=root_path)
    recheck_json = autopsy_mod.recheck_redaction(json_text, root=root_path)
    clean_md = str(recheck_md.get("text") or "")
    clean_json = str(recheck_json.get("text") or "")
    try:
        clean_obj = json.loads(clean_json)
        if not isinstance(clean_obj, dict):
            clean_obj = dict(payload)
    except ValueError:
        clean_obj = dict(payload)
    clean_obj["markdown"] = clean_md
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    return 200, {
        "ok": True,
        **clean_obj,
        "filename": f"pedacito-debug-report-{stamp}.md",
        "redaction_recheck": {"markdown": recheck_md, "json": recheck_json},
        "changed": bool(recheck_md.get("changed")
                        or recheck_json.get("changed")),
    }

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
    """The trace picker's run list for the open project. Includes every GUI
    session's runs by default (H3); `?session_id=` scopes to one tab."""
    from .. import trace_store
    with STATE.lock:
        root = STATE.root
    if root is None:
        return 200, {"ok": True, "runs": []}
    scoped = str((q.get("session_id") or [""])[0] or "").strip()
    all_runs = str((q.get("all") or ["0"])[0]).lower() in ("1", "true", "yes")
    if not scoped and not all_runs:
        # Default to every session so non-default GUI tabs show up too (H3).
        all_runs = True
    try:
        limit = int((q.get("limit") or ["30"])[0])
    except (TypeError, ValueError):
        limit = 30
    runs = trace_store.list_trace_runs(
        Path(root), session_id="" if all_runs else scoped, limit=limit)
    diag = trace_store.scan_event_log_diagnostics(Path(root))
    return 200, {"ok": True, "runs": runs, **diag}

_LATEST_RUN_ALIASES = ("", "last", "latest")

def _resolve_latest_run(root, session_id: str) -> str:
    """The newest non-empty run the trace picker lists, scoped to `session_id`
    first: a GUI tab's runs are keyed `<tab-id>-<8hex>` (one per turn), so an
    exact match is not enough -- a run *belongs* to the tab when its id equals
    the tab id or starts with `<tab-id>-`. Falls back to the global latest only
    when the session has no runs yet, so a hosted GUI tab no longer shows a CLI
    `generate_image` run."""
    from .. import trace_store
    sid = str(session_id or "").strip()
    if sid:
        runs = trace_store.list_trace_runs(Path(root), session_id="", limit=200)
        for row in runs:
            rid = str(row.get("run_id") or "")
            if rid == sid or rid.startswith(sid + "-"):
                return rid
    runs = trace_store.list_trace_runs(Path(root), session_id="", limit=1)
    if runs and runs[0].get("run_id"):
        return str(runs[0]["run_id"])
    return "last"


def _run_started_at(root, run_id: str) -> float:
    """The wall-clock `started_at` the GUI recorded for a run via its `run_start`
    event (the JSONL file stamp is shared by every turn of the long-lived GUI
    process, so it cannot distinguish runs). 0.0 when there is no marker."""
    try:
        from .. import events as events_mod
        for rec in events_mod.load(root, limit_files=8):
            if str(rec.get("kind") or "") != "run_start":
                continue
            if str(rec.get("session_id") or "") != run_id:
                continue
            val = rec.get("started_at")
            try:
                return float(val)
            except (TypeError, ValueError):
                return 0.0
    except (OSError, ValueError, RuntimeError, ImportError):
        pass
    return 0.0

@get("/api/trace")
def _trace(q, body=None):
    """One unified, redacted execution trace for `?run=<id|latest>` with optional
    `?q=` search and `?kind=` span-kind filter. `latest` (or `last`, or no run)
    resolves to the newest real run. Read-only, zero model calls."""
    from .. import trace_store
    with STATE.lock:
        root = STATE.root
        session_id = STATE.session_id
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    run_id = str((q.get("run") or ["latest"])[0] or "latest").strip()[:200]
    if run_id.lower() in _LATEST_RUN_ALIASES:
        run_id = _resolve_latest_run(root, session_id)
    if not _run_id_ok(run_id):
        return 400, {"ok": False, "detail": "Invalid run id."}
    search = str((q.get("q") or [""])[0] or "").strip()
    kind = str((q.get("kind") or [""])[0] or "").strip()
    trace = trace_store.build_execution_trace(
        Path(root), session_id=session_id, run_id=run_id,
        search=search, kind_filter=kind)
    payload = trace_store.trace_to_dict(trace)
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    routing = payload.get("routing") if isinstance(payload.get("routing"), dict) else {}
    spans = payload.get("spans") if isinstance(payload.get("spans"), list) else []
    first_span = spans[0] if spans and isinstance(spans[0], dict) else {}
    run_val = payload.get("run_id") or summary.get("run_id") or run_id or ""
    model_val = (payload.get("model") or summary.get("model")
                 or routing.get("model") or first_span.get("model") or "")
    provider_val = (payload.get("provider") or summary.get("provider")
                    or routing.get("provider") or first_span.get("provider") or "")
    started_val = (payload.get("started_at") or summary.get("started_at")
                   or first_span.get("started_at") or 0.0)
    # H3: prefer the per-run `run_start` timestamp over the shared file stamp,
    # so `started_at` reflects this turn rather than the GUI process's start.
    run_started = _run_started_at(root, run_val)
    if run_started:
        started_val = run_started
    # Top-level aliases of the run's identity, so a consumer reading the
    # envelope does not see an empty trace. `trace` stays nested and unchanged.
    malformed = int(payload.get("malformed_count",
                                payload.get("malformed_records", 0)) or 0)
    truncated = int(payload.get("truncated_count",
                                payload.get("truncated_records", 0)) or 0)
    incomplete = bool(payload.get("incomplete") or malformed or truncated)
    diagnostic = payload.get("diagnostic") \
        or payload.get("diagnostic_record") or {}
    return 200, {"ok": True,
                 "run": run_val,
                 "model": model_val,
                 "provider": provider_val,
                 "started_at": started_val,
                 "trace": payload,
                 "diagnostic": diagnostic,
                 "diagnostic_record": diagnostic,
                 "debug_report_ready": True,
                 "malformed_records": malformed,
                 "malformed_count": malformed,
                 "truncated_records": truncated,
                 "truncated_count": truncated,
                 "total_lines": int(payload.get("total_lines", 0) or 0),
                 "incomplete": incomplete}

def _security_cfg():
    """The live config (global fallback when no project is open)."""
    return _how_config()


def _profile_is_confirmed_local(cfg, name: str) -> bool:
    """True only when `name` resolves to a known local-only profile on `cfg`."""
    from .. import roles as roles_mod
    profiles = getattr(cfg, "profiles", None) or {}
    if not name or name not in profiles:
        return False
    pbody = profiles.get(name)
    if not isinstance(pbody, dict):
        return False
    p_base = str(pbody.get("base_url") or "").strip()
    p_prov = str(pbody.get("provider") or pbody.get("server_type") or "").strip()
    if p_base:
        if not config_mod._endpoint_is_local(
                p_base, p_prov or str(getattr(cfg, "provider", "") or "")):
            return False
    elif p_prov:
        if not config_mod._endpoint_is_local("", p_prov):
            return False
    else:
        from .. import llm as llm_mod
        if llm_mod.is_external_provider(cfg):
            return False
    try:
        if roles_mod.profile_is_hosted(cfg, name):
            return False
    except Exception:
        return False
    return True


def _is_confirmed_local_only(cfg, body: dict | None = None) -> bool:
    """True ONLY when every execution leg (active config, pending profile
    override, routes/roles, architect/hybrid, and children/subagents) is
    confirmed local-only. Any ambiguity or hosted route returns False."""
    from .. import llm as llm_mod
    if cfg is None or llm_mod.is_external_provider(cfg):
        return False
    body = body if isinstance(body, dict) else {}

    req_base = str(body.get("base_url") or "").strip()
    req_prov = str(body.get("provider") or "").strip()
    if req_base or req_prov:
        if not config_mod._endpoint_is_local(
                req_base or str(getattr(cfg, "base_url", "") or ""),
                req_prov or str(getattr(cfg, "provider", "") or "")):
            return False

    if "profile" in body:
        req_profile = str(body.get("profile") or "").strip()
    else:
        with STATE.lock:
            req_profile = str(getattr(STATE, "profile_request", "") or "").strip()
    if req_profile:
        if not _profile_is_confirmed_local(cfg, req_profile):
            return False
    elif "profile" in body and body.get("profile") == "":
        def_prof = str(getattr(cfg, "default_profile", "") or "").strip()
        active_prof = str(getattr(cfg, "active_profile", "") or "").strip()
        if def_prof and def_prof != active_prof:
            if not _profile_is_confirmed_local(cfg, def_prof):
                return False

    hybrid = (bool(body.get("hybrid")) if "hybrid" in body
              else bool(getattr(cfg, "hybrid_routing", False)))
    arch_prof = str(
        body.get("architect_provider") if "architect_provider" in body
        else (getattr(cfg, "architect_provider", "") or "")
    ).strip()
    arch_model = str(
        body.get("architect_model") if "architect_model" in body
        else (getattr(cfg, "architect_model", "") or "")
    ).strip()
    if arch_prof:
        if not _profile_is_confirmed_local(cfg, arch_prof):
            return False
    elif hybrid and arch_model and arch_model != str(getattr(cfg, "model", "") or "").strip():
        return False

    scout = str(getattr(cfg, "scout_profile", "") or "").strip()
    if scout and not _profile_is_confirmed_local(cfg, scout):
        return False

    roles_map = getattr(cfg, "roles", None) or {}
    if isinstance(roles_map, dict):
        for role_prof in roles_map.values():
            rp = str(role_prof or "").strip()
            if rp and not _profile_is_confirmed_local(cfg, rp):
                return False

    auto_route = (bool(body.get("auto_route_specialties"))
                  if "auto_route_specialties" in body
                  else bool(getattr(cfg, "auto_route_specialties", False)))
    if auto_route and bool(getattr(cfg, "auto_route_allow_hosted", False)):
        for pname in (getattr(cfg, "profiles", None) or {}):
            if not _profile_is_confirmed_local(cfg, str(pname)):
                return False

    sub_prof = str(body.get("subagent_profile") or "").strip()
    if sub_prof and not _profile_is_confirmed_local(cfg, sub_prof):
        return False
    for child in (body.get("children") or body.get("subagents") or ()):
        if isinstance(child, dict):
            c_prof = str(child.get("profile") or "").strip()
            if c_prof and not _profile_is_confirmed_local(cfg, c_prof):
                return False
            c_base = str(child.get("base_url") or "").strip()
            c_prov = str(child.get("provider") or "").strip()
            if (c_base or c_prov) and not config_mod._endpoint_is_local(c_base, c_prov):
                return False
        elif isinstance(child, str) and child.strip():
            if not _profile_is_confirmed_local(cfg, child.strip()):
                return False

    return True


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
    carries unacknowledged secrets. Confirmed local-only execution skips the
    expensive workspace scan, while hosted profiles use the cached advisory
    workspace status (`use_cache=True`) and keep send-time payload checks
    authoritative.
    """
    body = body or {}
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
    confirmed_local = _is_confirmed_local_only(cfg, body)
    external = not confirmed_local
    mode = security.outbound_mode(cfg)
    if confirmed_local:
        status = {
            "root": str(root) if root is not None else "",
            "mode": mode,
            "findings": [],
            "unignored_sensitive_files": [],
            "unignored_env": [],
            "secrets_found": False,
            "env_unignored": False,
            "count": 0,
            "workspace_scan_skipped": True,
        }
    else:
        status = security.security_status(root, cfg, use_cache=True)
        status = {**status, "workspace_scan_skipped": False}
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
    wanted = security._normalise_fingerprints(values)
    acknowledged = security.acknowledge_findings(root, values)
    security.clear_security_cache(root)
    if wanted:
        disk = security._read_ack_file(root)
        missing = sorted(wanted - disk)
        if missing:
            ack_path = Path(str(root)) / ".pedacito" / "security_ack.json"
            detail = (
                f"Could not persist security acknowledgements to {ack_path}; "
                f"{len(missing)} fingerprint(s) were not written.")
            return 500, {"ok": False, "detail": detail,
                         "acknowledged": sorted(acknowledged),
                         "missing": missing}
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

@post("/api/security/mode-scan")
def _security_mode_scan(q, body):
    """Defensive-only local Security Mode scan (on demand; zero network).

    Body: ``{local: bool, targets: list[str]|str, cidr: list[str]|str,
    confirm_scope: bool, offline: bool}``. Scope refusals return 403 with
    ``{ok: False, refused: True, detail: error}``; successful scans return the
    full report under ``report``.
    """
    from pedacito import security_mode

    body = body if isinstance(body, dict) else {}
    # Validate supplied targets regardless of `local`: a public target must be
    # refused even when a local scan is also requested. `local` alone (with no
    # targets) naturally runs a pure local scan below.
    raw_targets: list[str] = []
    for key in ("targets", "cidr", "cidrs"):
        value = body.get(key)
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            if isinstance(item, str):
                raw_targets.extend(
                    part.strip() for part in item.split(",")
                    if part.strip())
            elif item is not None:
                raw_targets.append(str(item))
    deduped: list[str] = []
    for target in raw_targets:
        if target not in deduped:
            deduped.append(target)
    confirm_scope = bool(body.get("confirm_scope", False))
    raw_offline = body.get("offline", True)
    if isinstance(raw_offline, str):
        offline = raw_offline.strip().lower() not in (
            "0", "false", "no", "off")
    else:
        offline = bool(raw_offline)
    report = security_mode.run_local_security_scan(
        targets=deduped or None,
        confirm_scope=confirm_scope,
        offline=offline,
    )
    if report.get("refused"):
        return 403, {
            "ok": False,
            "refused": True,
            "detail": report.get("error") or "scope refused",
            "error": report.get("error") or "scope refused",
        }
    if not report.get("ok"):
        return 400, {
            "ok": False,
            "refused": bool(report.get("refused", False)),
            "detail": report.get("error") or "security scan failed",
        }
    return 200, {"ok": True, "report": report}


def _security_lan_bool(value, *, default: bool = False) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if value is None:
        return default
    return bool(value)


def _security_lan_targets(body: dict) -> list[str]:
    raw_targets: list[str] = []
    for key in ("targets", "cidr", "cidrs"):
        value = body.get(key)
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            if isinstance(item, str):
                raw_targets.extend(
                    part.strip() for part in item.split(",") if part.strip())
            elif item is not None:
                raw_targets.append(str(item))
    deduped: list[str] = []
    for target in raw_targets:
        if target not in deduped:
            deduped.append(target)
    return deduped


def _security_lan_resolve_report(body: dict | None):
    """Return a LAN report from the body, the latest scan, or saved baseline."""
    from pedacito import security_lan

    if isinstance(body, dict):
        candidate = body.get("report")
        if isinstance(candidate, dict):
            return candidate
    latest = security_lan.latest_report()
    if isinstance(latest, dict):
        return latest
    saved = security_lan.load_baseline()
    return saved if isinstance(saved, dict) else None


@post("/api/security/lan-scan")
def _security_lan_scan(q, body):
    """Authorized LAN scan; scope refusal returns 403 with ok=False."""
    from pedacito import security_lan

    body = body if isinstance(body, dict) else {}
    targets = _security_lan_targets(body)
    confirm_scope = _security_lan_bool(body.get("confirm_scope", False))
    offline = _security_lan_bool(body.get("offline", True), default=True)
    save_baseline = _security_lan_bool(body.get("save_baseline", False))
    try:
        timeout = float(body.get("timeout", 1.0))
    except (TypeError, ValueError):
        timeout = 1.0
    raw_ports = body.get("ports")
    ports = raw_ports if isinstance(raw_ports, (list, tuple)) else None
    report = security_lan.scan_lan(
        targets,
        confirm_scope=confirm_scope,
        offline=offline,
        timeout=timeout,
        ports=ports,
    )
    if report.get("refused"):
        detail = report.get("error") or "scope refused"
        return 403, {
            "ok": False,
            "refused": True,
            "detail": detail,
            "error": detail,
        }
    if not report.get("ok"):
        return 400, {
            "ok": False,
            "refused": bool(report.get("refused", False)),
            "detail": report.get("error") or "LAN security scan failed",
        }
    payload = {"ok": True, "report": report}
    if save_baseline:
        baseline_arg = body.get("baseline_path")
        if not isinstance(baseline_arg, str) or not baseline_arg.strip():
            baseline_arg = body.get("baseline")
        baseline_path = (
            baseline_arg.strip()
            if isinstance(baseline_arg, str) and baseline_arg.strip()
            else None
        )
        try:
            saved_path = security_lan.save_baseline(report, baseline_path)
        except Exception as exc:
            detail = f"could not save baseline: {type(exc).__name__}: {exc}"
            return 500, {
                "ok": False,
                "refused": False,
                "saved_baseline": False,
                "detail": detail,
                "error": detail,
                "report": report,
            }
        payload.update({
            "saved_baseline": True,
            "baseline_path": saved_path,
        })
    return 200, payload


@post("/api/security/lan-diff")
def _security_lan_diff(q, body):
    """Diff the latest/body LAN scan against a saved or supplied baseline."""
    from pedacito import security_lan

    body = body if isinstance(body, dict) else {}
    baseline_arg = body.get("baseline")
    if isinstance(baseline_arg, dict):
        old = baseline_arg
    elif isinstance(baseline_arg, str) and baseline_arg.strip():
        old = security_lan.load_baseline(baseline_arg.strip())
        if old is None:
            return 400, {
                "ok": False,
                "refused": False,
                "detail": f"baseline not found or invalid: {baseline_arg}",
                "diff": {},
            }
    else:
        old = security_lan.load_baseline()
    new_report = body.get("report")
    if not isinstance(new_report, dict):
        new_report = security_lan.latest_report()
    if not isinstance(new_report, dict):
        return 400, {
            "ok": False,
            "refused": False,
            "detail": "no scan report available for diff; run a LAN scan first",
            "diff": {},
        }
    diff = security_lan.diff_baselines(old or {}, new_report)
    return 200, {"ok": True, "diff": diff, **diff}


@post("/api/security/remediation-preview")
def _security_remediation_preview(q, body):
    """Preview safe remediation actions; never applies anything."""
    from pedacito import security_lan

    body = body if isinstance(body, dict) else {}
    report = _security_lan_resolve_report(body)
    if report is None:
        return 400, {
            "ok": False,
            "refused": False,
            "actions": [],
            "detail": "no scan report available for remediation preview",
        }
    actions = security_lan.build_remediation_plan(report)
    return 200, {"ok": True, "actions": actions}


@post("/api/security/remediate")
def _security_remediate(q, body):
    """Consent-gated remediation; refuses without consent and never auto-applies."""
    from pedacito import security_lan

    body = body if isinstance(body, dict) else {}
    consent = _security_lan_bool(body.get("consent", False))
    action_ids = body.get("action_ids")
    raw_actions = body.get("actions")
    report = _security_lan_resolve_report(body)
    if isinstance(raw_actions, list):
        actions = [item for item in raw_actions if isinstance(item, dict)]
    elif isinstance(report, dict):
        actions = security_lan.build_remediation_plan(report)
    else:
        actions = []
    if not consent:
        detail = "explicit consent=True is required before remediation"
        return 403, {
            "ok": False,
            "refused": True,
            "applied": [],
            "mutated": False,
            "detail": detail,
            "actions": actions,
        }
    result = security_lan.apply_remediation(
        actions, consent=True, executor=None, action_ids=action_ids)
    if result.get("refused"):
        return 403, {
            **result,
            "detail": "explicit consent=True is required before remediation",
            "actions": actions,
        }
    result = {**result, "actions": actions}
    raw_results = result.get("results")
    if isinstance(raw_results, list):
        result["results"] = [
            {**entry, "applied": bool(entry.get("ok"))}
            if isinstance(entry, dict) else entry
            for entry in raw_results
        ]
    elif result.get("preview_only"):
        preview_items = result.get("preview")
        if not isinstance(preview_items, list):
            preview_items = actions
        result["results"] = [
            {
                "id": str(item.get("id") or ""),
                "applied": False,
                "preview_only": True,
            }
            for item in preview_items
            if isinstance(item, dict)
        ]
    result["applied_ids"] = list(result.get("applied") or [])
    return 200, result


@post("/api/security/export-preview")
def _security_export_preview(q, body):
    """Always redacted export preview."""
    from pedacito import security_lan

    body = body if isinstance(body, dict) else {}
    report = _security_lan_resolve_report(body)
    if report is None:
        return 400, {
            "ok": False,
            "refused": False,
            "preview": {},
            "redacted": True,
            "detail": "no scan report available for export preview",
        }
    preview = security_lan.prepare_hosted_review_preview(
        report, extra_secrets=body.get("extra_secrets"))
    return 200, {"ok": True, "preview": preview, "redacted": True}


@post("/api/security/export")
def _security_export(q, body):
    """Consent-gated redacted export; refuses without consent, writes nothing."""
    from pedacito import security_lan

    body = body if isinstance(body, dict) else {}
    consent = _security_lan_bool(body.get("consent", False))
    report = _security_lan_resolve_report(body)
    if report is None and consent:
        return 400, {
            "ok": False,
            "refused": False,
            "written": False,
            "error": "no scan report available for export",
            "network_calls": 0,
        }
    redacted = _security_lan_bool(body.get("redacted", True), default=True)
    result = security_lan.export_report(
        report if isinstance(report, dict) else {},
        redacted=redacted,
        allow_raw=_security_lan_bool(body.get("allow_raw", False)),
        consent=consent,
        out_path=body.get("out_path") or body.get("out"),
        format=str(body.get("format") or "json"),
    )
    status = 403 if result.get("refused") else (200 if result.get("ok") else 400)
    return status, result


@post("/api/security/hosted-review-preview")
def _security_hosted_review_preview(q, body):
    """Redacted hosted-review payload preview (no outbound call)."""
    from pedacito import security_lan

    body = body if isinstance(body, dict) else {}
    report = _security_lan_resolve_report(body)
    if report is None:
        return 400, {
            "ok": False,
            "refused": False,
            "preview": {},
            "payload": {},
            "redacted": True,
            "detail": "no scan report available for hosted review preview",
        }
    preview = security_lan.prepare_hosted_review_preview(
        report, extra_secrets=body.get("extra_secrets"))
    return 200, {
        "ok": True,
        "preview": preview,
        "payload": preview,
        "redacted": True,
        "network_calls": 0,
    }


@post("/api/security/hosted-review")
def _security_hosted_review(q, body):
    """Hosted review endpoint: 0 outbound on decline; no sender by default."""
    from pedacito import security_lan

    body = body if isinstance(body, dict) else {}
    consent = _security_lan_bool(body.get("consent", False))
    report = _security_lan_resolve_report(body)
    preview = security_lan.prepare_hosted_review_preview(
        report if isinstance(report, dict) else {},
        extra_secrets=body.get("extra_secrets"),
    )
    if not consent:
        result = security_lan.request_hosted_review({}, consent=False)
        return 403, {
            **result,
            "detail": ("explicit consent=True is required before any hosted "
                       "review send"),
            "preview": preview,
            "redacted": True,
        }
    if not isinstance(report, dict):
        return 400, {
            "ok": False,
            "refused": False,
            "sent": False,
            "network_calls": 0,
            "preview": preview,
            "redacted": True,
            "error": "no scan report available for hosted review",
        }
    result = security_lan.request_hosted_review(
        report,
        consent=True,
        sender=None,
        extra_secrets=body.get("extra_secrets"),
    )
    result = {
        **result,
        "preview": result.get("preview", preview),
        "payload": result.get("preview", preview),
        "redacted": True,
    }
    return 200, result


@get("/api/integrations")
def _integrations_get(q, body=None):
    """Read-only auto-detection of supported editors, local MCP servers and
    optional Node/TypeScript runtimes. No downloads, installs or network."""
    from .. import ide_detect
    try:
        cfg = _how_config()
    except Exception:
        cfg = None
    return 200, ide_detect.detect_integrations(cfg=cfg)


@post("/api/integrations/enable")
def _integrations_enable(q, body):
    """Sticky one-click opt-in for one editor, existing MCP server or
    optional runtime. Never downloads/installs anything and never broadens
    permissions; unknown/unsafe input is refused."""
    from .. import ide_detect
    body = body if isinstance(body, dict) else {}
    kind = str(body.get("kind") or "").strip().lower()
    ident = str(body.get("id") or body.get("name") or "").strip()
    try:
        cfg = _how_config()
    except Exception:
        cfg = None
    result = ide_detect.enable_integration(kind, ident, cfg=cfg)
    if not result.get("ok"):
        status = 403 if result.get("refused") else 400
        return status, result
    try:
        result = {**result, "detection": ide_detect.detect_integrations(cfg=cfg)}
    except Exception:
        pass
    return 200, result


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


@get("/api/mcp/recipes")
def _mcp_recipes(q, body=None):
    """Curated offline MCP recipes (no network, no plaintext tokens)."""
    return 200, {"ok": True, **settings_api.mcp_recipes_payload()}


@post("/api/mcp/recipes/add")
def _mcp_recipe_add(q, body):
    try:
        return 200, {"ok": True, **settings_api.add_mcp_recipe(body)}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/thinking")
def _thinking(q, body):
    """Set the active session tab's thinking_level (without persisting by default).

    Validates and clamps against the active session's ThinkingSpec and
    max_thinking_level. Rejects invalid levels, non-thinking models
    (mode == 'none'), and 'off' on always_on_levels models (gpt-oss / Inkling).
    When ``persist`` is false/omitted (default for the topbar dropdown),
    applies ONLY to the active session tab and never mutates config.toml.
    """
    from pedacito import thinking as thinking_mod

    body = body if isinstance(body, dict) else {}
    sid = str(
        body.get("session_id")
        or body.get("tab_id")
        or (q.get("session_id") or [""])[0]
        or (q.get("tab_id") or [""])[0]
        or ""
    ).strip()
    if sid:
        target = REGISTRY.get(sid, create=False)
        if target is None:
            return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    else:
        target = STATE._resolve() if hasattr(STATE, "_resolve") else STATE

    lang = target.user_language()
    raw_level = body.get("level", body.get("thinking_level"))
    if raw_level is None or str(raw_level).strip() == "":
        return 400, {
            "ok": False,
            "detail": i18n.t(
                "gui.thinking.err_invalid", lang=lang,
                fallback="Thinking level must be default, off, on, low, medium, high or xhigh.",
            ),
        }
    raw_str = str(raw_level).strip().lower()
    norm = "default" if raw_str == "auto" else thinking_mod.normalize_level(raw_level)
    if norm not in thinking_mod.CANONICAL_THINKING_LEVELS:
        return 400, {
            "ok": False,
            "detail": i18n.t(
                "gui.thinking.err_invalid", lang=lang,
                fallback="Thinking level must be default, off, on, low, medium, high or xhigh.",
            ),
        }

    with target.lock:
        cfg = target.cfg
    if cfg is None:
        cfg = target.global_config()

    raw_model = str(getattr(cfg, "model", "") or "")
    clean_model, _ = thinking_mod.parse_inline_thinking(raw_model)
    model_id = clean_model or raw_model
    card = getattr(cfg, "_card", None)
    spec = thinking_mod.resolve_thinking_spec(
        model_id,
        base_url=str(getattr(cfg, "base_url", "") or ""),
        provider=str(getattr(cfg, "provider", "") or ""),
        server_kind=str(getattr(cfg, "server_kind", "") or ""),
        model_card=card if isinstance(card, dict) else None,
        cfg=cfg,
    )
    ceiling = thinking_mod.max_thinking_ceiling(cfg) or "high"

    if spec.mode == "none" or not spec.supports_thinking:
        return 400, {
            "ok": False,
            "detail": i18n.t(
                "gui.thinking.err_unsupported", lang=lang,
                model=model_id or "(none)",
                fallback=f"Model '{model_id or '(none)'}' does not support thinking controls (mode: none).",
            ),
        }

    if spec.mode == "always_on_levels" and norm == "off":
        levels_txt = ", ".join(spec.levels)
        return 400, {
            "ok": False,
            "detail": i18n.t(
                "gui.thinking.err_always_on_off", lang=lang,
                model=model_id or "(none)",
                levels=levels_txt,
                fallback=f"Model '{model_id or '(none)'}' always thinks and cannot be turned off. Valid levels: {levels_txt}.",
            ),
        }

    if norm == "default":
        effective = "default"
    else:
        effective = spec.clamp_level(norm, max_level=ceiling)
    clamped = (norm != "default" and effective != norm)

    target.set_thinking_level(effective)
    persist = bool(body.get("persist", False))
    if persist:
        try:
            settings_api.apply_changes(
                "user",
                None,
                {"thinking_level": effective,
                 "disable_thinking": (effective == "off")},
                [],
            )
        except ConfigError as exc:
            return 400, {"ok": False, "detail": str(exc)}

    with target.lock:
        live_cfg = target.cfg
    if live_cfg is None:
        live_cfg = target.global_config()
    fields = gui_core.thinking_status_fields(live_cfg)
    try:
        target.bus.publish(
            "status",
            thinking_level=fields["thinking_level"],
            thinking_effective=fields["thinking_effective"],
        )
    except Exception:
        pass
    return 200, {
        "ok": True,
        "session_id": target.session_id,
        "requested_level": norm,
        "clamped": clamped,
        "persisted": persist,
        "ui_hint": fields["thinking_spec"]["ui_hint"],
        **fields,
    }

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
                                    "allow_subagents",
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
        used_prof = name or str(getattr(cfg, "active_profile", "") or "")
        if used_prof:
            settings_api.record_profile_used(used_prof)
        return 200, {"ok": True, "profile": cfg.active_profile,
                     "model": cfg.model,
                     "profiles": sorted(cfg.profiles or {}),
                     "auto_route_specialties": bool(
                         cfg.auto_route_specialties),
                     "allow_subagents": bool(
                         getattr(cfg, "allow_subagents", False)),
                     "critic_pass": bool(getattr(cfg, "critic_pass", False)),
                     "critic_profile": str(
                         getattr(cfg, "critic_profile", "") or ""),
                     **gui_core.thinking_status_fields(cfg)}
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
    # WP-9701: a switch denied by a hard invariant (local_only vs hosted,
    # spend cap, fixed-model pin, bad endpoint) is a blocked-before-dispatch
    # refusal: clean 400 with predispatch metadata, never a 500 traceback,
    # and never a silent success (the invariant still refuses).
    # Absolute imports: bind_routes() rebinds this function with the server
    # namespace, so a relative import would not resolve here.
    from pedacito import model_policy as _model_policy
    from pedacito import predispatch as _predispatch
    try:
        switched = jobs.switch_profile(name)
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}
    except _model_policy.ModelPolicyError as e:
        detail = str(e).strip() or "model policy denied this profile switch"
        return 400, {"ok": False, "detail": detail,
                     **_predispatch.banner_fields()}
    used_prof = name or str((switched or {}).get("profile") or "")
    if used_prof:
        settings_api.record_profile_used(used_prof)
    return 200, switched

@post("/api/index")
def _index(q, body):
    # WP-9004 (E-04): Quick Index (structural, no model calls) is the DEFAULT.
    # AI summaries cost one model call per eligible unit + per file, so they
    # are an explicit opt-in (`summarise: true`), never the silent default.
    summarise = bool(body.get("summarise", False))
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

def _reload_after_settings() -> dict:
    """Re-resolve the live config in place so saved settings apply immediately
    without spawning a `"project"` job, refreshing the index, or wiping
    ``STATE.review`` or ``STATE.plan_path``."""
    return jobs.reload_config_in_place(preserve_profile_request=True)


def _expected_rev(b: dict | None):
    if not isinstance(b, dict):
        return None
    if "expected_revision" in b:
        return str(b.get("expected_revision") or "")
    if "revision" in b:
        return str(b.get("revision") or "")
    return None


def _conflict_reply(e: settings_api.RawConfigConflictError) -> tuple[int, dict]:
    return 409, {
        "ok": False,
        "stale": True,
        "detail": str(e),
        "expected_revision": e.expected_revision,
        "current_revision": e.current_revision,
        "current_text": e.current_text,
        "submitted_text": e.submitted_text,
    }


def _settings_write(fn):
    def route(q, body):
        try:
            with _isolation.owner_config_change():
                data = fn(body)
        except settings_api.RawConfigConflictError as e:
            return _conflict_reply(e)
        except ConfigError as e:
            return 400, {"ok": False, "detail": str(e)}
        return 200, {"ok": True, **data, **_reload_after_settings()}
    return route

post("/api/settings/set")(_settings_write(
    lambda b: settings_api.apply_changes(
        b.get("file", "user"), b.get("profile") or None,
        dict(b.get("changes") or {}), list(b.get("removes") or []),
        expected_revision=_expected_rev(b))))

post("/api/settings/preset")(_settings_write(
    lambda b: settings_api.apply_capability_preset(
        b.get("file", "user"),
        str(b.get("preset", b.get("id", b.get("capability_preset", ""))) or ""),
        profile=b.get("profile") or None,
        expected_revision=_expected_rev(b))))

post("/api/settings/profile")(_settings_write(
    lambda b: settings_api.profile_action(
        b.get("file", "user"), b.get("action", ""), str(b.get("name", "")),
        dict(b.get("values") or {}), str(b.get("source", "")),
        expected_revision=_expected_rev(b))))

post("/api/settings/profiles/order")(_settings_write(
    lambda b: settings_api.save_profile_order(
        b.get("file", "user"),
        group=str(b.get("group", "")),
        sort_mode=(str(b["sort_mode"]) if b.get("sort_mode") is not None else None),
        order=(list(b["order"]) if "order" in b and b["order"] is not None else None),
        expected_revision=_expected_rev(b))))

post("/api/settings/raw")(_settings_write(
    lambda b: settings_api.save_raw(
        b.get("file", "user"),
        str(b.get("text", "")),
        expected_revision=(
            str(b.get("revision") if "revision" in b else b.get("expected_revision") or "")
            if ("revision" in b or "expected_revision" in b)
            else None
        ),
        force=bool(b.get("force", False)),
    )))

post("/api/settings/setup")(_settings_write(
    lambda b: settings_api.create_user_config(
        str(b.get("base_url", "")).strip(), str(b.get("model", "")).strip(),
        b.get("vram_gb"))))

post("/api/settings/setup-hosted")(_settings_write(
    lambda b: settings_api.create_hosted_config(
        str(b.get("base_url", "")).strip(),
        str(b.get("model", "")).strip(),
        str(b.get("provider", "")).strip(),
        str(b.get("api_key_env", "")).strip(),
        str(b.get("api_key_ref", "")).strip(),
        api_key=str(b.get("api_key", "")).strip(),
        preset_id=str(b.get("preset_id", "")).strip(),
        credential_id=str(b.get("credential_id", "")).strip(),
        verify=bool(b.get("verify", False)),
    )))

post("/api/settings/trust")(_settings_write(
    lambda b: settings_api.trust_project_config()))

@post("/api/profiles/rename")
def _profiles_rename(q, body):
    """Rename a profile; `rename_profile` already reloads STATE synchronously."""
    try:
        with _isolation.owner_config_change():
            data = settings_api.rename_profile(
                body.get("file", "user"), str(body.get("old_name", "")),
                str(body.get("new_name", "")),
                expected_revision=_expected_rev(body))
        return 200, {"ok": True, **data}
    except settings_api.RawConfigConflictError as e:
        return _conflict_reply(e)
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/settings/scout")
def _settings_scout(q, body):
    """Save a Scout + Architect pairing; `configure_scout` already reloads STATE."""
    try:
        with _isolation.owner_config_change():
            data = settings_api.configure_scout(dict(body or {}))
        return 200, {"ok": True, **data}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/settings/theme")
def _theme(q, body):
    """Persist the GUI colorscheme in the user config. Cosmetic only: no
    project reload, no jobs touched."""
    try:
        with _isolation.owner_config_change():
            res = settings_api.save_theme(
                str(body.get("gui_theme", "")),
                expected_revision=_expected_rev(body))
        return 200, {"ok": True, **res,
                     "revision": res.get("revision", "")}
    except settings_api.RawConfigConflictError as e:
        return _conflict_reply(e)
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
        with _isolation.owner_config_change():
            res = settings_api.save_language(
                str((body or {}).get("language", "")))
        return 200, {"ok": True, **res,
                     "revision": res.get("revision", ""),
                     "catalogs": i18n.all_catalogs()}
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
            name: themes_mod.to_high_contrast(tokens)
            for name, tokens in data["themes"].items()}
    return {"ok": True, **data}

@get("/api/themes")
def _themes(q, body=None):
    """Every built-in and custom palette, plus the active theme's name."""
    return 200, _themes_payload()

@post("/api/themes/select")
def _themes_select(q, body):
    """Activate a theme. A project with an override updates that override."""
    name = str((body or {}).get("name") or "").strip()
    with _isolation.owner_config_change():
        try:
            themes_mod.set_active_theme(name, STATE.root)
        except ValueError as e:
            raise ConfigError(str(e)) from e
        active = themes_mod.get_active_theme_name(STATE.root)
        low = active.lower()
        if low in config_mod._ENUM_FIELDS["gui_theme"]:
            if not themes_mod._project_theme_name(STATE.root):
                settings_api.save_theme(low)
            else:
                with STATE.lock:
                    if STATE.cfg is not None:
                        STATE.cfg.gui_theme = low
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
    with _isolation.owner_config_change():
        res = settings_api.save_high_contrast(raw)
    out = _themes_payload()
    out["revision"] = res.get("revision", "")
    return 200, out

@post("/api/themes/save")
def _themes_save(q, body):
    """Validate, store and activate a user-created theme."""
    body = body or {}
    with _isolation.owner_config_change():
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
    with _isolation.owner_config_change():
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
    out = settings_api.scan_servers()
    from pedacito import discovery
    mem = discovery.detected_hardware_memory()
    for srv in out.get("servers") or ():
        if isinstance(srv, dict):
            for row in srv.get("models") or ():
                if isinstance(row, dict):
                    discovery.annotate_model_record(
                        row, installed=True, vram_gb=mem.get("vram_gb") or 0,
                        ram_gb=mem.get("ram_gb") or 0)
    return 200, out

@post("/api/settings/reset")
def _settings_reset(q, body):
    """Wipe all profiles/roles and restore the recommended baseline defaults,
    after backing the current user config up as config.toml.reset.<stamp>.bak."""
    try:
        return 200, {"ok": True, **settings_api.reset_to_baseline()}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/models/diagnostics")
def _models_diagnostics(q, body):
    from pedacito import autopsy as autopsy_mod
    from pedacito import calibration, discovery, doctor, profiles
    from urllib.parse import urlsplit

    body = body if isinstance(body, dict) else {}
    action = body.get("action", "report")
    try:
        if action == "import":
            result = settings_api.portable_profiles(
                body.get("payload"), apply=body.get("apply") is True)
            return 200, {"ok": True, "preview": result}
        # WP-9805A: structured diagnostic record / redacted bug report /
        # post-edit redaction recheck / gated hosted-assist preview + consent.
        if action in ("autopsy", "diagnostic", "diagnostic_record",
                      "diagnostic-record", "diagnostics",
                      "get_diagnostic", "structured_diagnostic"):
            root = _project_root()
            root_path = Path(root) if root else None
            run_id = str(body.get("run") or "last").strip()[:200] or "last"
            try:
                cfg_diag = _security_cfg()
            except Exception:
                cfg_diag = None
            record = autopsy_mod.build_diagnostic_record(
                root_path, run_id, cfg_diag,
                include_doctor=cfg_diag is not None)
            out = {"ok": True, "diagnostic": record, "record": record,
                   **record}
            out["ok"] = True
            return 200, out
        if action in ("debug_report", "debug-report", "bug_report",
                      "generate_report", "report_redacted",
                      "report_bug", "bug_report_markdown"):
            root = _project_root()
            root_path = Path(root) if root else None
            run_id = str(body.get("run") or "last").strip()[:200] or "last"
            try:
                cfg_diag = _security_cfg()
            except Exception:
                cfg_diag = None
            report = autopsy_mod.generate_debug_report(
                root_path, cfg_diag, run_id=run_id, use_model=False)
            payload = autopsy_mod.debug_report_payload(report)
            markdown = str(payload.get("markdown") or "")
            json_text = json.dumps(payload, ensure_ascii=False, indent=2,
                                   default=str)
            recheck_md = autopsy_mod.recheck_redaction(
                markdown, root=root_path)
            recheck_json = autopsy_mod.recheck_redaction(
                json_text, root=root_path)
            clean_md = str(recheck_md.get("text") or "")
            clean_json = str(recheck_json.get("text") or "")
            try:
                json_obj = json.loads(clean_json)
            except ValueError:
                json_obj = payload
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            diag_record = payload.get("diagnostic_record") or {}
            return 200, {
                "ok": True,
                "schema": payload.get("schema"),
                "markdown": clean_md,
                "markdown_text": clean_md,
                "json": json_obj,
                "json_text": clean_json,
                "report": json_obj,
                "packet": payload.get("packet"),
                "findings": payload.get("findings") or [],
                "diagnostic_record": diag_record,
                "diagnostic": diag_record,
                "redaction_stats": payload.get("redaction_stats") or {},
                "model_used": payload.get("model_used", ""),
                "model_status": payload.get("model_status", "skipped"),
                "model_fallback_reason": payload.get(
                    "model_fallback_reason", ""),
                "local_only": True,
                "model_calls": 0,
                "network_calls": 0,
                "redaction_recheck": {
                    "markdown": recheck_md,
                    "json": recheck_json,
                },
                "changed": bool(recheck_md.get("changed")
                                or recheck_json.get("changed")),
                "filename": f"pedacito-bug-report-{stamp}.md",
                "filename_md": f"pedacito-bug-report-{stamp}.md",
                "filename_json": f"pedacito-bug-report-{stamp}.json",
            }
        if action in ("recheck_redaction", "recheck", "redaction_recheck"):
            text = body.get("text")
            if not isinstance(text, str):
                text = body.get("edited_text")
            if not isinstance(text, str):
                text = body.get("markdown")
            if not isinstance(text, str):
                return 400, {"ok": False,
                             "detail": "text must be a string"}
            root = _project_root()
            root_path = Path(root) if root else None
            result = autopsy_mod.recheck_redaction(text, root=root_path)
            return 200, {
                "ok": True,
                "safe": True,
                "clean": bool(result.get("ok")),
                "changed": bool(result.get("changed")),
                "blocked": False,
                "text": result.get("text", ""),
                "clean_text": result.get("clean_text", ""),
                "redacted_text": result.get("text", ""),
                "redacted": result.get("text", ""),
                "scrubbed": int(result.get("count", 0) or 0),
                "count": int(result.get("count", 0) or 0),
                "findings": result.get("findings") or [],
                "violations": result.get("violations") or [],
                "recheck": result,
            }
        if action in ("hosted_preview", "hosted_assist_preview",
                      "preview_hosted_assist", "hosted_preview_payload"):
            root = _project_root()
            root_path = Path(root) if root else None
            run_id = str(body.get("run") or "last").strip()[:200] or "last"
            try:
                cfg_diag = _security_cfg()
            except Exception:
                cfg_diag = None
            record = autopsy_mod.build_diagnostic_record(
                root_path, run_id, cfg_diag,
                include_doctor=cfg_diag is not None)
            preview = autopsy_mod.preview_hosted_assist(
                record, root=root_path, max_cost=body.get("max_cost"))
            return 200, {"ok": True, **preview, "preview": preview}
        if action in ("hosted_assist", "hosted_consent",
                      "run_hosted_assist", "hosted_consent_run"):
            root = _project_root()
            root_path = Path(root) if root else None
            run_id = str(body.get("run") or "last").strip()[:200] or "last"
            try:
                cfg_diag = _security_cfg()
            except Exception:
                cfg_diag = None
            record = autopsy_mod.build_diagnostic_record(
                root_path, run_id, cfg_diag,
                include_doctor=cfg_diag is not None)
            token = body.get("preview_token") or body.get("consent_token")
            result = autopsy_mod.run_hosted_assist(
                record, consent=body.get("consent") is True,
                preview_token=token, max_cost=body.get("max_cost"),
                root=root_path, cfg=cfg_diag)
            status = 200 if result.get("ok") else 403
            return status, {**result, "live_calls": 0 if not result.get("ok")
                            else int(result.get("live_calls", 1) or 0)}
        name = str(body.get("profile") or "") if action == "trial" else ""
        cfg = config_mod.load(root=_project_root(), profile=name or None,
                              require_hardware=False, warn_budgets=False,
                              upgrade_user_config=False)
        if action == "export":
            return 200, {"ok": True, "portable": profiles.export_profiles(cfg)}
        rows = profiles.list_profiles(cfg)
        local = [r for r in rows if not r["is_image"] and _profile_is_confirmed_local(cfg, r["name"])
                 and urlsplit(r["server"]).hostname in ("localhost", "127.0.0.1", "::1")]
        if action == "trial":
            if (body.get("consent") is not True or not name
                    or cfg.active_profile != name
                    or not any(r["name"] == name and r["server"] == cfg.base_url
                               and r["model"] == cfg.model for r in local)):
                return 400, {"ok": False, "detail": i18n.t("gui.tools.trial")}
            client = jobs.LLMClient(cfg)
            try:
                return 200, {"ok": True, "trial": calibration.mini_coding_trial(client)}
            finally:
                jobs._close_client(client)
        if action not in ("report", "scan"):
            return 400, {"ok": False, "detail": i18n.t("errors.invalid_value")}
        scan = None
        if action == "scan":
            urls = [urlsplit(r["server"])._replace(query="", fragment="").geturl()
                    for r in local if not urlsplit(r["server"]).username]
            scan = discovery.scan_servers(urls=urls, ports=[] if urls else None, budget=5)
        report = calibration.calibration_report(cfg, rows=rows)
        by_name = {r["name"]: r for r in rows}
        for entry in report["profiles"]:
            row = by_name[entry["name"]]
            # Diagnostics are downloadable. Keep the digest and provenance,
            # but omit raw template bodies and credentials from the report.
            fields = row["compat"].get("fingerprint", {}).get("fields", {})
            if "template" in fields:
                fields["template"].pop("value", None)
            runtime = fields.get("endpoint_runtime", {}).get("value", {})
            if "endpoint" in runtime:
                parsed = urlsplit(runtime["endpoint"])
                runtime["endpoint"] = parsed._replace(
                    netloc=parsed.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()
            entry.update(tier=row["tier"], fit=row.get("fit"), trial=row in local,
                         tok_per_s=row.get("tok_per_s"), compatibility=row["compat"])
        return 200, {"ok": True, "report": report, "scan": scan,
                     "doctor": doctor.run_checks(cfg, rows=rows, scan=scan)}
    except (ConfigError, OSError, ValueError, TypeError) as exc:
        return 400, {"ok": False, "detail": str(exc)}


def _annotate_local_scan_payload(out: dict) -> dict:
    """Add honest installed-model labels and VRAM/RAM fit badges to local scan
    rows. Local-server models are already on disk (never a download); oversized
    models are badged and ranked after fitting recommendations."""
    from pedacito import discovery
    mem = discovery.detected_hardware_memory()
    vram = 0.0
    for row in out.get("models") or ():
        try:
            vram = max(vram, float(row.get("vram_gb") or 0.0))
        except (TypeError, ValueError):
            pass
    if vram <= 0:
        vram = float(mem.get("vram_gb") or 0.0)
    ram = float(mem.get("ram_gb") or 0.0)
    fit_rank = {"fits": 0, "tight": 1, "unknown": 2, "too_large": 3}
    models = list(out.get("models") or ())
    for row in models:
        if isinstance(row, dict):
            try:
                row_vram = float(row.get("vram_gb") or 0.0) or vram
            except (TypeError, ValueError):
                row_vram = vram
            discovery.annotate_model_record(
                row, installed=True, vram_gb=row_vram, ram_gb=ram)
    models.sort(key=lambda r: fit_rank.get(
        (r or {}).get("fit_class"), 2))
    out["models"] = models
    for srv in out.get("servers") or ():
        if not isinstance(srv, dict):
            continue
        rows = []
        for row in srv.get("models") or ():
            if isinstance(row, dict):
                try:
                    row_vram = float(row.get("vram_gb") or 0.0) or vram
                except (TypeError, ValueError):
                    row_vram = vram
                discovery.annotate_model_record(
                    row, installed=True, vram_gb=row_vram, ram_gb=ram)
                rows.append(row)
        rows.sort(key=lambda r: fit_rank.get(
            (r or {}).get("fit_class"), 2))
        srv["models"] = rows
    return out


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
    return 200, {"ok": True, **_annotate_local_scan_payload(out)}

@post("/api/models/import")
def _models_import(q, body):
    """Write only the profiles the user selected in the discovery table."""
    try:
        return 200, {"ok": True,
                     **settings_api.import_models(body.get("models") or [])}
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}

@get("/api/models/catalog")
def _models_catalog(q, body=None):
    """Signed model catalog status (active revision, source, dates, pin,
    cache/LKG paths, last validation error). Local-only, zero network I/O."""
    try:
        res = settings_api.catalog_status(body or {})
    except Exception as e:
        return 400, {"ok": False, "error": str(e), "detail": str(e)}
    return 200, res


@post("/api/models/catalog")
def _models_catalog_action(q, body):
    """Signed model catalog lifecycle actions: status/check/preview/apply/
    pin/import/rollback. ``body`` accepts ``{action, revision?, bundle_text?,
    apply?, preview?, url?}``; offline mode blocks all check/apply egress."""
    try:
        res = settings_api.catalog_action(body or {})
    except Exception as e:
        return 400, {"ok": False, "error": str(e), "detail": str(e)}
    return (200 if res.get("ok") else 400), res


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

post("/api/calibrate")(_models_calibrate)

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

@post("/api/providers/rescan")
def _provider_rescan(q, body):
    """Rescan an already-configured hosted provider by reusing its saved
    base_url and credential (never re-entering or echoing the key)."""
    try:
        return 200, settings_api.rescan_provider(body or {})
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/providers/refresh")
def _provider_refresh(q, body):
    """Force-refresh the cached models.dev provider catalog (model_catalog.json)."""
    res = settings_api.refresh_provider_catalog(body or {})
    return (200 if res.get("ok") else 502), res


@get("/api/settings/credentials")
def _credentials_get(q, body=None):
    """List named credential slots (Keyring / Env / Missing); no secrets."""
    return 200, settings_api.credentials_payload()


@post("/api/settings/credentials")
def _credentials_save(q, body):
    """Store or rotate a named credential in the OS keyring (or as api_key_env).
    A plaintext api_key is never written, and the project target is refused."""
    try:
        return 200, settings_api.save_credential(body or {})
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/settings/credentials/delete")
def _credentials_delete(q, body):
    """Delete a named credential's keyring secret and [credentials.<id>] table."""
    try:
        return 200, settings_api.delete_credential(body or {})
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


@post("/api/settings/credentials/test")
def _credentials_test(q, body):
    """Resolve a credential and, with a base_url, verify it live. No secret."""
    try:
        return 200, settings_api.test_credential(body or {})
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}


def _model_policy_payload(cfg, *, task_type: str = "implementation") -> dict:
    from pedacito import model_policy as mp
    out = {
        "mode": str(getattr(cfg, "model_policy_mode", "") or ""),
        "pin": str(getattr(cfg, "model_policy_pin", "") or ""),
        "override": str(getattr(cfg, "model_policy_override", "") or ""),
        "rules": list(getattr(cfg, "model_policy_rules", []) or []),
        "hybrid_consent": bool(getattr(cfg, "hybrid_consent", False)),
        "hybrid_consent_revoked": bool(
            getattr(cfg, "hybrid_consent_revoked", False)),
        "hybrid_consent_provider": str(
            getattr(cfg, "hybrid_consent_provider", "") or ""),
        "modes": mp.mode_matrix(),
        "policy_modes": list(mp.POLICY_MODES),
        "resolved": None,
        "recommendation": None,
    }
    consent = mp.consent_from_cfg(cfg)
    out["hybrid_consent_status"] = (
        consent.status() if consent is not None else "missing")
    res_route = None
    try:
        if out["mode"]:
            res = mp.resolve_cfg_route(cfg)
            decision = res.decision
            res_route = res.route
            resolved = {
                "allowed": bool(decision and decision.allowed),
                "decision": decision.to_dict() if decision else None,
                "profile": res.selected_profile,
                "stale_cards": list(res.stale_cards),
            }
            if res_route is not None:
                resolved["route"] = {
                    "key": res_route.key,
                    "model": res_route.model,
                    "endpoint": res_route.endpoint,
                    "provider": res_route.provider,
                    "local": bool(res_route.local),
                    "price_known": bool(res_route.price_known),
                    "capability_stale": list(res_route.capability_stale),
                }
            out["resolved"] = resolved
    except Exception as exc:
        out["resolved"] = {"allowed": False, "error": str(exc)}
    try:
        if out["mode"] and res_route is not None:
            store = mp._cfg_store(cfg, None)
            card = (store.card_for(res_route.endpoint, res_route.model)
                    if store is not None else None)
            rec = mp.recommend_settings(
                card, task_type or "implementation", mode=out["mode"],
                price_version=res_route.price_version,
                model_version=res_route.model_version)
            out["recommendation"] = rec.to_dict()
    except Exception as exc:
        out["recommendation"] = {"error": str(exc)}
    try:
        from pedacito import economy_benchmark as _econ_bench
        _bench_ev = _econ_bench.load_benchmark_evidence(cfg)
        _latest = None
        if _bench_ev:
            _latest = max(
                _bench_ev.values(),
                key=lambda e: str(e.get("measured_at") or ""))
        _bench_bundle = {
            "label": _econ_bench.COST_BENCHMARK_LABEL,
            "profiles": _bench_ev,
            "latest": _latest,
        }
        if isinstance(_latest, dict):
            for _key in ("effective_multiplier", "measured_at",
                         "workload_suite", "simulated"):
                if _key in _latest:
                    _bench_bundle[_key] = _latest[_key]
        for _pname, _ev in _bench_ev.items():
            _bench_bundle.setdefault(_pname, _ev)
    except Exception:
        _bench_bundle = {
            "label": "Measured benchmark evidence (not a settled invoice)",
            "profiles": {},
            "latest": None,
        }
    out["benchmark_evidence"] = _bench_bundle
    out["measured_benchmark_evidence"] = _bench_bundle
    return out


@get("/api/settings/policy")
def _settings_policy_get(q, body=None):
    """Active WP-9618 model policy, six-mode matrix and resolved route.

    Read-only: never runs inference/calibration or network probes."""
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None:
        try:
            cfg = STATE.global_config()
        except Exception:
            cfg = None
    if cfg is None:
        from pedacito.config import Config
        cfg = Config()
    task_type = str(((q or {}).get("task") or ["implementation"])[0]
                    or "implementation")
    return 200, {"ok": True, **_model_policy_payload(cfg,
                                                      task_type=task_type)}


def _strict_policy_bool(value, key: str) -> bool:
    """Parse a strict boolean for policy flags (WP-9618 Repair 1).

    ``bool("false")`` is ``True`` -- the old coercion persisted
    ``hybrid_consent=True`` from the string ``"false"``/``"0"``, which allowed
    hosted hybrid dispatch against an explicit refusal. Accept only real
    booleans, 0/1 and their string spellings; anything else is a ConfigError.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    raise ConfigError(
        f"{key} must be a boolean (true/false or 1/0), got {value!r}")


_POLICY_KEYS = frozenset({
    "model_policy_mode", "model_policy_pin", "model_policy_override",
    "model_policy_rules", "hybrid_consent", "hybrid_consent_revoked",
    "hybrid_consent_provider",
})
_POLICY_DEFAULTS = {
    "model_policy_mode": "", "model_policy_pin": "",
    "model_policy_override": "", "model_policy_rules": [],
    "hybrid_consent": False, "hybrid_consent_revoked": False,
    "hybrid_consent_provider": "",
}


def _parse_policy_changes(body: dict | None,
                          ) -> tuple[dict, list[str]]:
    body = dict(body or {})
    removes = [k for k in (body.pop("remove", None) or [])
               if k in _POLICY_KEYS]
    changes = {}
    from pedacito import model_policy as mp
    for key, value in body.items():
        if key not in _POLICY_KEYS:
            continue
        if key == "model_policy_mode":
            mode = str(value or "").strip().lower()
            if mode:
                mp.explain_mode(mode)
            changes[key] = mode
        elif key == "model_policy_rules":
            if value is None:
                value = []
            if not isinstance(value, list):
                raise ConfigError("model_policy_rules must be a list")
            for rule in value:
                if not isinstance(rule, dict) or not isinstance(
                        rule.get("when"), dict):
                    raise ConfigError(
                        "each model policy rule needs a 'when' mapping")
            changes[key] = value
        elif key in ("hybrid_consent", "hybrid_consent_revoked"):
            changes[key] = _strict_policy_bool(value, key)
        else:
            changes[key] = str(value or "")
    return changes, removes


def _policy_base_cfg():
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None:
        try:
            cfg = STATE.global_config()
        except Exception:
            cfg = None
    if cfg is None:
        from pedacito.config import Config
        cfg = Config()
    return cfg


@post("/api/settings/policy/preview")
def _settings_policy_preview(q, body):
    """Dry-run a draft policy: validate and resolve without persisting.

    Read-only like GET: no config write, no inference, no calibration and no
    network probes. Invalid drafts return 400 and never touch the file."""
    body = dict(body or {})
    try:
        changes, removes = _parse_policy_changes(body)
        import copy
        draft = copy.copy(_policy_base_cfg())
        for key, value in changes.items():
            setattr(draft, key, value)
        for key in removes:
            setattr(draft, key, _POLICY_DEFAULTS.get(key))
        task_type = str(body.get("task_type") or "implementation")
        payload = _model_policy_payload(draft, task_type=task_type)
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}
    except Exception as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, {"ok": True, "preview": True, **payload}


@post("/api/settings/policy")
def _settings_policy_post(q, body):
    """Persist the user's model policy selection (mode/pin/override/rules/
    hybrid consent). Validation only; no model calls or probes."""
    body = dict(body or {})
    exp_rev = _expected_rev(body)
    saved_data = None
    try:
        changes, removes = _parse_policy_changes(body)
        if not changes and not removes:
            with STATE.lock:
                cfg = STATE.cfg or STATE.global_config()
            return 200, {"ok": True, **_model_policy_payload(cfg)}
        if exp_rev is not None:
            saved_data = settings_api.apply_changes(
                "user", None, changes, removes, expected_revision=exp_rev)
        else:
            saved_data = settings_api.apply_changes(
                "user", None, changes, removes)
    except settings_api.RawConfigConflictError as e:
        return _conflict_reply(e)
    except ConfigError as e:
        return 400, {"ok": False, "detail": str(e)}
    except Exception as e:
        return 400, {"ok": False, "detail": str(e)}
    # apply_changes persists to the user config; mirror the policy fields onto
    # the open session's config so the very next dispatch sees the new choice.
    # WP-9618 Repair 1 & 2: bump the policy revision, invalidate ALL cached
    # client snapshots (_role_clients, _scout_clients, _specialist_clients,
    # _architect_clients) and refresh the session client, so policy/consent/pin
    # changes never reuse stale cached clients.
    with STATE.lock:
        if STATE.cfg is not None:
            defaults = {"model_policy_mode": "", "model_policy_pin": "",
                        "model_policy_override": "", "model_policy_rules": [],
                        "hybrid_consent": False,
                        "hybrid_consent_revoked": False,
                        "hybrid_consent_provider": ""}
            for key, value in changes.items():
                setattr(STATE.cfg, key, value)
            for key in removes:
                setattr(STATE.cfg, key, defaults.get(key))
            STATE.cfg._policy_revision = (
                int(getattr(STATE.cfg, "_policy_revision", 0) or 0) + 1)
            for cache_name in ("_role_clients", "_scout_clients",
                               "_specialist_clients", "_architect_clients"):
                try:
                    stale_cache = STATE.cfg.__dict__.get(cache_name)
                    if isinstance(stale_cache, dict):
                        stale_cache.clear()
                    STATE.cfg.__dict__.pop(f"{cache_name}_policy_token", None)
                except Exception:
                    pass
        cfg = STATE.cfg
        session_client = getattr(STATE, "client", None)
    if session_client is not None:
        try:
            session_client.refresh_policy()
        except Exception:
            # WP-9618 Repair 4: never swallow a failed refresh and leave the
            # session client bound to the old hosted endpoint/credential.
            # Scrub the binding fail-closed; the next dispatch still retries
            # policy resolution and blocks while the policy denies.
            invalidate = getattr(session_client,
                                 "invalidate_policy_binding", None)
            if callable(invalidate):
                invalidate()
            else:
                try:
                    session_client.headers = {"Content-Type": "application/json"}
                    session_client.cfg = None
                except Exception:
                    pass
    if cfg is None:
        try:
            cfg = STATE.global_config()
        except Exception:
            cfg = None
    if cfg is None:
        from pedacito.config import Config
        cfg = Config()
    out = _model_policy_payload(cfg)
    if isinstance(saved_data, dict):
        user_rev = ((saved_data.get("user") or {}).get("revision") or "")
        if user_rev:
            out["user_revision"] = user_rev
    return 200, {"ok": True, **out}


@post("/api/trajectories/export")
def _trajectories_export(q, body):
    """Export `.pedacito/trajectories/*.json` as sanitized JSONL.

    Body: `{"format": "jsonl", "out_path"?: "<project-relative path>"}`.
    Returns `{ok, count, path, redacted, skipped}` (plus format/schema and
    bounded skipped_files). Always redacted: secrets and private host paths
    are masked and each line is re-scanned/validated before writing."""
    from .. import trajectories
    body = body if isinstance(body, dict) else {}
    fmt = str(body.get("format") or "jsonl").strip().lower()
    if fmt not in ("jsonl",):
        return 400, {"ok": False,
                     "detail": "format must be 'jsonl'"}
    with STATE.lock:
        root = STATE.root
    if root is None:
        return 400, {"ok": False,
                     "detail": "Open a project first to export trajectories."}
    out_path = body.get("out_path")
    if out_path is None:
        out_path = body.get("out")
    out_path = str(out_path).strip() if out_path is not None else None
    if out_path == "":
        out_path = None
    if out_path == "-":
        return 400, {"ok": False,
                     "detail": "out_path must be a project-relative file path"}
    try:
        with _isolation.owner_config_change():
            summary = trajectories.export_jsonl(
                root, out_path=out_path, fmt=fmt)
    except Exception as exc:
        return 400, {"ok": False, "detail": str(exc)}
    return 200, {
        "ok": True,
        "count": int(summary.get("count", 0) or 0),
        "path": str(summary.get("path") or ""),
        "redacted": int(summary.get("redacted", 0) or 0),
        "skipped": int(summary.get("skipped", 0) or 0),
        "format": str(summary.get("format") or "jsonl"),
        "schema": str(summary.get("schema") or trajectories.EXPORT_SCHEMA),
        "skipped_files": list(summary.get("skipped_files") or []),
    }
