# ruff: noqa: F405, F821
"""Cmd Models CLI implementation."""

from __future__ import annotations

from . import common as _common  # noqa: F401
from .common import *  # noqa: F401, F403
globals().update({key: value for key, value in vars(_common).items()
                  if not (key.startswith("__") and key.endswith("__"))})

def _cmd_profile(args) -> int:
    """`pedacito profile [--show | --run | --reset]`.

    --show  print the hardware snapshot, the last cached speed probe and the
            active tuning (default when no action flag is given)
    --run   force one speed/prefill probe of the active model, then show it
    --reset drop cached measurements and turn off an explicit auto_tune
            opt-in in the selected config file
    """
    from .. import profiler
    if getattr(args, "advise", False):
        return _cmd_profile_advise(args)
    # `--lora-adapter NAME` / `--clear-lora-adapter`: edit the selected
    # profile's lora_adapter in the config file, preserving comments/raw TOML.
    _lora_arg = getattr(args, "lora_adapter", None)
    _clear_lora = bool(getattr(args, "clear_lora_adapter", False))
    if _lora_arg is not None or _clear_lora:
        cfg_for_write = None
        try:
            cfg_for_write = _light_config(args)
        except ConfigError as exc:
            if not getattr(args, "profile", None):
                print(f"Config error: {exc}", file=sys.stderr)
                return 2
        _target_profile = str(
            getattr(args, "profile", None)
            or (getattr(cfg_for_write, "active_profile", "")
                if cfg_for_write is not None else "") or "").strip()
        if not _target_profile:
            print("profile: select a profile with --profile NAME (or set "
                  "default_profile) before setting lora_adapter",
                  file=sys.stderr)
            return 2
        _path = (Path(args.config) if getattr(args, "config", None)
                 else USER_CONFIG)
        _value = str(_lora_arg or "").strip() if _lora_arg is not None else ""
        _remove = _clear_lora or not _value
        try:
            _changed = config_editor.set_profile_key(
                _path, _target_profile, "lora_adapter",
                value=_value, remove=_remove)
        except ConfigError as exc:
            print(f"Config error: {exc}", file=sys.stderr)
            return 2
        if getattr(args, "json", False):
            print(json.dumps({
                "ok": True,
                "profile": _target_profile,
                "lora_adapter": "" if _remove else _value,
                "path": _changed or str(_path),
                "changed": bool(_changed),
            }, indent=1, ensure_ascii=False))
        elif _remove:
            print(f"Cleared lora_adapter for profile '{_target_profile}'"
                  + (f" ({_changed})" if _changed
                     else " (nothing to clear)"))
        else:
            print(f"Set lora_adapter = {_value!r} for profile "
                  f"'{_target_profile}'"
                  + (f" ({_changed})" if _changed
                     else " (already set)"))
        return 0
    action = ("run" if getattr(args, "run", False)
              else "reset" if getattr(args, "reset", False) else "show")
    cfg = None
    try:
        cfg = _light_config(args)
    except ConfigError as exc:
        if action != "reset":
            print(f"Config error: {exc}", file=sys.stderr)
            return 2
    if action == "reset":
        path = profiler.reset()
        changed = _disable_auto_tune_opt_in(args, cfg)
        print(f"Dropped cached profiling measurements ({path}).")
        if changed:
            print(f"Set auto_tune = false in {changed}.")
        else:
            print("No explicit auto_tune = true was found in the selected "
                  "config file.")
        return 0
    if cfg is None:
        print("Config error: no usable configuration.", file=sys.stderr)
        return 2
    probe = None
    if action == "run":
        from .. import servers
        if not servers.is_local_url(cfg.base_url):
            print(f"{profiler.HOSTED_PROBE_REFUSAL}: {cfg.model} on "
                  f"{cfg.base_url} (speed probes are local-only).",
                  file=sys.stderr)
            return 1
        print(f"Probing {cfg.model} on {cfg.base_url} "
              "(one prefill, one tiny completion)...", file=sys.stderr)
        probe = profiler.probe_model_speed(cfg.base_url, cfg.model, cfg,
                                           force=True)
        if not probe.get("ok"):
            print("Probe failed: " + str(probe.get("detail")
                                         or "the server did not answer"),
                  file=sys.stderr)
            return 1
    report = profiler.build_report(cfg, probe=probe, fetch_metadata=True)
    # LoRA adapter state + auto-discovered options for the active/profile
    # (bounded, non-raising; offline file scan + short local GET probes).
    _profile_name = str(getattr(args, "profile", None)
                        or getattr(cfg, "active_profile", "") or "")
    _lora_current = str(getattr(cfg, "lora_adapter", "") or "")
    _lora_available: list = []
    try:
        from .. import discovery as discovery_mod
        _lora_available = discovery_mod.discover_lora_adapters_for_profile(
            cfg, _profile_name, root=_root(args), timeout=0.5)
    except Exception:
        _lora_available = []
    report["lora_adapter"] = _lora_current
    report["lora_adapters"] = _lora_available
    if getattr(args, "json", False):
        print(json.dumps(report, indent=1, default=str))
    else:
        print(profiler.format_profile_report(report))
        if is_placeholder_model(getattr(cfg, "model", "")):
            print("WARNING: this profile still carries the starter placeholder "
                  f"model {str(cfg.model).strip()!r} and cannot run. Replace it "
                  "with the model id your server reports, or run "
                  "`pedacito setup` (or `pedacito config --setup`) to detect "
                  "and write one for you.")
        print()
        print(f"LoRA adapter: {_lora_current or '(none)'}")
        if _lora_available:
            print("Discovered LoRA adapters:")
            for _item in _lora_available:
                _name = str(_item.get("name") or _item.get("id") or "")
                _source = str(_item.get("source") or "")
                _path = str(_item.get("path") or "")
                _flags = []
                if _item.get("advertised"):
                    _flags.append("advertised")
                if not _item.get("compatible", True):
                    _flags.append("incompatible")
                _extra = f" [{', '.join(_flags)}]" if _flags else ""
                _detail = f" ({_path})" if _path and _path != _name else ""
                print(f"  - {_name} <{_source}>{_extra}{_detail}")
        else:
            print("Discovered LoRA adapters: (none)")
    return 0


def _cmd_profile_advise(args) -> int:
    """`pedacito profile --advise`: hardware-aware server flag recommendation.

    Prints the llama.cpp flags (``-ngl``, ``-fa``, ``-ctk``/``-ctv`` KV
    quantization, and ``--n-cpu-moe`` for a tiered MoE) the active model should
    run with, derived from the measured VRAM/RAM and the model size. Fully
    offline and best-effort: when VRAM is unknown it says so instead of
    guessing.
    """
    from .. import inference_opt, profiler

    try:
        cfg = _light_config(args)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    if cfg is None:
        print("Config error: no usable configuration.", file=sys.stderr)
        return 2
    snap = profiler.snapshot()
    advice = inference_opt.advise_server_flags(cfg, runtime="llamacpp",
                                               snapshot=snap)
    if getattr(args, "json", False):
        print(json.dumps({
            "runtime": advice.runtime,
            "flags": list(advice.flags),
            "notes": list(advice.notes),
            "estimated_vram_gb": advice.estimated_vram_gb,
            "available_vram_gb": advice.available_vram_gb,
        }, indent=1, default=str))
        return 0
    print(f"Hardware-aware server flags for {cfg.model} "
          f"({advice.runtime}):")
    if advice.flags:
        print("  " + " ".join(advice.flags))
    else:
        print("  (no flags recommended)")
    for note in advice.notes:
        print(f"  note: {note}")
    return 0


def _disable_auto_tune_opt_in(args, cfg=None) -> str:
    """Turn an explicit auto_tune = true off in the selected config file.

    The selected profile (--profile, else the active profile) is tried first;
    when it does not carry the key, the global/universal scope is tried. Only
    a value already true is touched. Returns the path that changed, or "".
    """
    path = Path(args.config) if getattr(args, "config", None) else USER_CONFIG
    profile = str(getattr(args, "profile", "") or
                  (getattr(cfg, "active_profile", "") if cfg else "") or "")
    return config_editor.disable_auto_tune_opt_in(path, profile)


def _cmd_models_refresh(args) -> int:
    """`pedacito models refresh`: refresh the cached models.dev provider catalog."""
    from .. import model_catalog
    try:
        cfg = _light_config(args)
    except ConfigError:
        cfg = None
    res = model_catalog.refresh_catalog(force=True, cfg=cfg)
    if getattr(args, "json", False):
        print(json.dumps(res, indent=1, default=str))
        return 0 if res.get("ok") else 1
    if res.get("ok"):
        print(f"Refreshed model catalog ({res.get('count', 0)} models) -> {res.get('path', '')}")
        return 0
    print(
        f"Failed to refresh model catalog: "
        f"{res.get('error') or res.get('detail') or 'unknown error'}",
        file=sys.stderr,
    )
    return 1


def _recommend_vram_gb(args) -> float:
    """The VRAM budget for `models recommend`: --vram-gb > config > probe."""
    vram = getattr(args, "vram_gb", None)
    if vram:
        try:
            return float(vram)
        except (TypeError, ValueError):
            pass
    try:
        cfg = _light_config(args)
        v = getattr(cfg, "vram_gb", 0)
        if v:
            return float(v)
    except ConfigError:
        pass
    try:
        from .. import profiler
        snap = profiler.snapshot()
        vram_block = snap.get("vram") if isinstance(snap, dict) else {}
        v = (vram_block or {}).get("total_gb")
        if v:
            return float(v)
    except Exception:
        pass
    return 0.0


def _cmd_models_recommend(args) -> int:
    """`pedacito models recommend`: offline local-model recommendations for a
    VRAM budget (ARCH-25), each with its family KV geometry, plus a suggested
    local team from the already-configured profiles. Pure: no network, no
    server probes."""
    from .. import arch_defaults, roles

    vram = _recommend_vram_gb(args)
    as_json = bool(getattr(args, "json", False))
    if vram <= 0:
        if as_json:
            print(json.dumps({"ok": False, "vram_gb": 0.0,
                              "detail": "no VRAM budget (pass --vram-gb)"},
                             indent=1))
        else:
            print("No VRAM budget: pass --vram-gb GB (or configure vram_gb).",
                  file=sys.stderr)
        return 2
    recs = arch_defaults.recommend_local_models(vram)
    # Enrich each family recommendation with its representative KV geometry /
    # native tool format (representative numbers; a calibrated card outranks).
    for rec in recs:
        rec["geometry"] = arch_defaults.arch_kv_geometry(
            rec["family"], info={"model": rec["family"]})

    team: dict = {}
    try:
        cfg = _light_config(args)
        profiles = getattr(cfg, "profiles", None) or {}
        if profiles:
            team = roles.suggest_local_team(profiles)
    except ConfigError:
        team = {}

    if as_json:
        print(json.dumps({
            "ok": True, "vram_gb": vram,
            "recommendations": recs,
            "suggested_team": team,
        }, indent=1, default=str))
        return 0

    print(f"Local model recommendations for {vram:g} GB VRAM "
          f"({len([r for r in recs if r['fits']])} fit):")
    for rec in recs:
        mark = "fits" if rec["fits"] else "needs more"
        geom = rec.get("geometry") or {}
        bits = [f"{mark:<9} {rec['family']}"]
        if geom.get("native_tool_format"):
            bits.append(f"tool={geom['native_tool_format']}")
        print("  " + "  ".join(bits))
        print(f"    {rec['reason']}")
    if team:
        print("\nSuggested local team (from your configured profiles):")
        for role in sorted(team):
            print(f"  {role:<12} {team[role]}")
        print("  Apply with `pdc profiles --apply-roles`, or edit roles in "
              "your config.")
    return 0


def _cmd_models_update_catalog(args) -> int:
    """`pedacito models update-catalog`: signed schema-v2 catalog lifecycle
    (status/check/preview/apply/pin/import/rollback) plus the legacy
    offline-safe models.dev refresh/fallback path."""
    from .. import model_catalog
    try:
        cfg = _light_config(args)
    except ConfigError:
        cfg = None
    if getattr(args, "offline", False):
        # B-02: `--offline` skips live refresh/check/apply network access.
        if cfg is None:
            cfg = Config()
        cfg.auto_refresh_model_catalog = False
        cfg._catalog_offline = True
    as_json = bool(getattr(args, "json", False))

    status_flag = bool(getattr(args, "catalog_status", False))
    check_flag = bool(getattr(args, "catalog_check", False))
    preview_flag = bool(getattr(args, "catalog_preview", False))
    apply_flag = bool(getattr(args, "apply", False))
    pin_rev = getattr(args, "pin", None)
    import_file = getattr(args, "catalog_import", None)
    rollback_flag = bool(getattr(args, "catalog_rollback", False))
    raw_urls = getattr(args, "url", None) or []
    if isinstance(raw_urls, str):
        raw_urls = [raw_urls]
    catalog_url = next(
        (str(u).strip() for u in raw_urls if str(u or "").strip()), None)

    def emit(res: dict, human_fn) -> int:
        if as_json:
            print(json.dumps(res, indent=1, default=str))
        else:
            human_fn(res)
        return 0 if res.get("ok") else 1

    def _print_diff(res: dict) -> None:
        print(f"Catalog revision {res.get('from_revision')} -> "
              f"{res.get('to_revision')} "
              f"(entries={res.get('entry_count', 0)}, "
              f"source={res.get('source', '-')})")
        for label, key in (("added", "added"), ("changed", "changed"),
                           ("removed", "removed"),
                           ("aliases retired", "aliases_retired")):
            items = res.get(key) or []
            if items:
                print(f"  {label}: {', '.join(str(x) for x in items)}")
        for change in res.get("pricing_changes") or []:
            print(f"  pricing: {change.get('key')}: "
                  f"{change.get('old')} -> {change.get('new')}")

    if status_flag:
        res = model_catalog.catalog_status(cfg)

        def _human_status(r: dict) -> None:
            if not r.get("ok"):
                print("Signed model catalog unavailable: "
                      f"{r.get('last_error') or 'no verified snapshot'}",
                      file=sys.stderr)
            active = r.get("active") or {}
            print(f"Signed model catalog: revision {active.get('revision')} "
                  f"(schema v{active.get('schema_version')}, "
                  f"{active.get('entry_count', 0)} models)")
            print(f"  source: {active.get('source') or '-'}")
            print(f"  effective: {active.get('effective_date') or '-'}  "
                  f"verified: {active.get('verified_at') or '-'}  "
                  f"expires: {active.get('expires_at') or '-'}")
            print(f"  active: {active.get('active_kind')}  "
                  f"pinned: {r.get('pinned') if r.get('pinned') is not None else '-'}")
            print(f"  cache: {r.get('cache_path')}")
            print(f"  lkg:   {r.get('lkg_path')}")
            print(f"  offline: {'yes' if r.get('offline') else 'no'}")
            if r.get("last_error"):
                print(f"  last error: {r.get('last_error')}")
        return emit(res, _human_status)

    if check_flag:
        res = model_catalog.check_catalog_update(cfg, url=catalog_url)

        def _human_check(r: dict) -> None:
            if r.get("offline"):
                print(f"Catalog check skipped: offline ({r.get('detail')}).")
            elif not r.get("ok"):
                print("Catalog check failed: "
                      f"{r.get('error') or r.get('detail') or 'unknown error'}",
                      file=sys.stderr)
            elif r.get("update_available"):
                print("Signed catalog update available:")
                _print_diff(r)
            else:
                print(f"Catalog is up to date "
                      f"(revision {r.get('active_revision')}).")
        return emit(res, _human_check)

    if pin_rev is not None:
        res = model_catalog.pin_catalog_revision(pin_rev, cfg=cfg)

        def _human_pin(r: dict) -> None:
            if r.get("ok"):
                if r.get("pinned") is None:
                    print("Cleared the catalog revision pin.")
                else:
                    act = (" and activated" if r.get("activated") else "")
                    print(f"Pinned model catalog revision {r.get('pinned')}"
                          f"{act}.")
            else:
                known = r.get("known_revisions")
                extra = f" (known: {known})" if known else ""
                print(f"Failed to pin catalog revision: "
                      f"{r.get('error') or 'unknown error'}{extra}",
                      file=sys.stderr)
        return emit(res, _human_pin)

    if rollback_flag:
        res = model_catalog.rollback_catalog(cfg)

        def _human_rollback(r: dict) -> None:
            if r.get("ok"):
                print(f"Rolled back signed model catalog to revision "
                      f"{r.get('active_revision')} "
                      f"(from {r.get('from_revision')}).")
            else:
                print(f"Catalog rollback failed: "
                      f"{r.get('error') or 'unknown error'}", file=sys.stderr)
        return emit(res, _human_rollback)

    if import_file:
        res = model_catalog.import_catalog_bundle(
            import_file, cfg=cfg,
            apply=(not preview_flag), preview=preview_flag)

        def _human_import(r: dict) -> None:
            if not r.get("ok"):
                print(f"Catalog bundle refused: "
                      f"{r.get('error') or 'unknown error'}", file=sys.stderr)
                return
            if r.get("applied"):
                print(f"Activated signed model catalog revision "
                      f"{r.get('active_revision')} "
                      f"(from {r.get('from_revision')}) -> {r.get('path')}")
                _print_diff(r)
            elif r.get("unchanged"):
                print(f"Signed catalog revision {r.get('active_revision')} "
                      "is already active.")
            else:
                print("Valid signed catalog bundle (preview; not applied):")
                _print_diff(r)
        return emit(res, _human_import)

    if preview_flag:
        res = model_catalog.check_catalog_update(cfg, url=catalog_url)

        def _human_preview(r: dict) -> None:
            if r.get("offline"):
                print(f"Catalog preview skipped: offline ({r.get('detail')}).")
            elif not r.get("ok"):
                print(f"Catalog preview failed: "
                      f"{r.get('error') or 'unknown error'}", file=sys.stderr)
            else:
                _print_diff(r)
        return emit(res, _human_preview)

    if apply_flag:
        res = model_catalog.apply_catalog_update(cfg, url=catalog_url)

        def _human_apply(r: dict) -> None:
            if not r.get("ok"):
                print(f"Catalog apply failed: "
                      f"{r.get('error') or r.get('detail') or 'unknown error'}",
                      file=sys.stderr)
            elif r.get("applied"):
                print(f"Activated signed model catalog revision "
                      f"{r.get('active_revision')} "
                      f"(from {r.get('from_revision')}) -> {r.get('path')}")
            elif r.get("unchanged"):
                print(f"Signed catalog revision {r.get('active_revision')} "
                      "is already active.")
            else:
                print("Catalog already up to date.")
        return emit(res, _human_apply)

    # Legacy behavior (no lifecycle flag): live refresh when allowed, then
    # cached snapshot, then bundled signed/fallback snapshot.
    if catalog_url:
        res = model_catalog.update_catalog(cfg, url=catalog_url)
    else:
        res = model_catalog.update_catalog(cfg)
    if as_json:
        print(json.dumps(res, indent=1, default=str))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        print("Failed to update the model catalog: "
              f"{res.get('error') or res.get('detail') or 'unknown error'}",
              file=sys.stderr)
        return 1
    source = res.get("source") or "models.dev"
    if res.get("fallback") and (source == "signed_catalog"
                                or res.get("signed_catalog")):
        print(f"Using the bundled signed model catalog "
              f"({res.get('count', 0)} models, revision="
              f"{res.get('revision', '-')}, source={source}) -> "
              f"{res.get('path', '')}")
    elif res.get("fallback"):
        print(f"Wrote the bundled offline catalog fallback "
              f"({res.get('count', 0)} models, source={source}) -> "
              f"{res.get('path', '')}")
    elif res.get("cached"):
        print(f"Using the existing catalog cache "
              f"({res.get('count', 0)} models, offline, source={source}) -> "
              f"{res.get('path', '')}")
    else:
        print(f"Refreshed model catalog ({res.get('count', 0)} models, "
              f"source={source}) -> {res.get('path', '')}")
    return 0

def _economy_settings_presence(cfg) -> tuple[bool, str]:
    """``(present, validation-error)`` for the WP-9306 economy settings.

    WP-9306 Repair 1 (F10): resolves BOTH the programmatic
    ``cfg.economy_settings`` table and the documented profile-level
    ``[profiles.NAME.economy]`` table through the frozen
    ``model_policy.economy_settings_from_cfg`` validation. Never raises:
    an invalid table is reported safely as absent together with its error
    text."""
    try:
        from .. import model_policy as mp
        settings = mp.economy_settings_from_cfg(cfg)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return settings is not None, ""


def _economy_offline_view(cfg) -> dict:
    """The WP-9306 economy explanation from local config only (no network,
    no model calls, no metadata fetch). Counters are objective observations,
    never savings claims."""
    settings_present, settings_error = _economy_settings_presence(cfg)
    view = {
        "policy_mode": str(getattr(cfg, "model_policy_mode", "") or ""),
        "cost_optimization": str(getattr(cfg, "cost_optimization", "") or ""),
        "economy_settings_present": settings_present,
        "evidence_present": bool(getattr(cfg, "_economy_evidence", None)),
        "counters_are_observations": True,
        "savings_claimed": False,
        "notes": [],
    }
    if settings_error:
        view["notes"].append(
            "economy settings failed validation and are treated as absent "
            f"until fixed ({settings_error}); the legacy WP-9618 price "
            "ranking stays untouched")
    if view["policy_mode"] == "economy":
        view["notes"].append(
            "economy mode ranks eligible hosted routes by expected completion "
            "cost; any other mode keeps the legacy WP-9618 price ranking")
    if view["cost_optimization"].lower() == "off":
        view["notes"].append(
            "cost_optimization=off explicitly disables WP-9306 optimization "
            "behavior")
    if view["policy_mode"] == "economy" and not view["evidence_present"]:
        view["notes"].append(
            "no observed completion evidence yet: the ranking conservatively "
            "retains the eligible configured route and exposes uncertainty")
    if view["policy_mode"] != "economy":
        view["notes"].append(
            "WP-9306 economy routing is opt-in: set model_policy_mode="
            "'economy' (and validated economy settings) to activate it")
    return view


def _cmd_models_show(args) -> int:
    """`pedacito models list` / `show`: tuned numbers for the active profile.
    `list` is an accepted alias (BUG-001): the command surface uses the
    `models list` noun for the same view."""
    from .. import profiler
    try:
        cfg = _light_config(args)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "model", None):
        cfg.model = str(args.model)
    # WP-9306 §6: `models show --offline` is the genuinely offline
    # explanation path -- no metadata fetch, no network; the WP-9306 economy
    # posture comes from the local config only.
    offline = bool(getattr(args, "offline", False))
    report = profiler.build_report(cfg, fetch_metadata=not offline)
    economy_view = _economy_offline_view(cfg)
    if offline or economy_view.get("policy_mode") == "economy":
        report["economy"] = economy_view
    policy_view = None
    try:
        from .. import model_policy as mp
        if mp.cfg_policy_mode(cfg):
            res = mp.resolve_cfg_route(
                cfg, expected_input_tokens=0,
                expected_output_tokens=getattr(cfg, "max_tokens_answer", None))
            decision = res.decision
            policy_view = {
                "mode": decision.mode if decision else "",
                "allowed": bool(decision and decision.allowed),
                "route": decision.route.key if decision and decision.route else None,
                "profile": res.selected_profile,
                "reasons": list(decision.reasons) if decision else [],
                "explanation": decision.explanation if decision else "",
                "optimization_hints": (list(decision.optimization_hints)
                                       if decision else []),
                "stale_cards": list(res.stale_cards),
                "modes": list(mp.POLICY_MODES),
            }
            store = mp._cfg_store(cfg, None)
            card = (store.card_for(res.route.endpoint, res.route.model)
                    if store is not None and res.route is not None else None)
            # WP-9618 Repair 1: pass the route's bound price/model versions so
            # a stale card mismatch reports stale instead of a populated
            # recommendation built on superseded evidence.
            rec = mp.recommend_settings(
                card, "implementation",
                mode=decision.mode if decision else "balanced",
                price_version=(res.route.price_version
                               if res.route is not None else ""),
                model_version=(res.route.model_version
                               if res.route is not None else ""))
            policy_view["recommendation"] = rec.to_dict()
    except Exception as exc:
        policy_view = {"error": str(exc)}
    if policy_view is not None:
        report["model_policy"] = policy_view
    if getattr(args, "json", False):
        print(json.dumps(report, indent=1, default=str))
        return 0
    print(profiler.format_profile_report(report))
    if policy_view is not None:
        print("\nModel policy")
        if "error" in policy_view:
            print(f"  error: {policy_view['error']}")
        else:
            print(f"  mode: {policy_view['mode']}  allowed: "
                  f"{policy_view['allowed']}  route: "
                  f"{policy_view['route'] or '-'}")
            if policy_view.get("explanation"):
                print(f"  {policy_view['explanation']}")
            if policy_view.get("optimization_hints"):
                print("  optimizations: "
                      + ", ".join(policy_view["optimization_hints"]))
            if policy_view.get("stale_cards"):
                print("  stale cards: " + "; ".join(policy_view["stale_cards"]))
            rec = policy_view.get("recommendation") or {}
            if rec:
                print(f"  recommendation confidence: {rec.get('confidence')} "
                      f"(stale={rec.get('stale')})")
    economy_view = report.get("economy")
    if economy_view is not None:
        print("\nEconomy (offline explanation)")
        print(f"  policy mode: {economy_view.get('policy_mode') or '-'}  "
              f"cost optimization: "
              f"{economy_view.get('cost_optimization') or '-'}")
        for note in economy_view.get("notes") or []:
            print(f"  - {note}")
        print("  counters are objective observations, never savings claims")
    if cfg.profiles:
        print("\nProfiles")
        from .. import billing
        for name in sorted(cfg.profiles):
            body = cfg.profiles.get(name) or {}
            model = str(body.get("model") or cfg.model or "")
            marker = "* " if name == cfg.active_profile else "  "
            print(f"  {marker}{name:<20} {model}")
            try:
                rates = billing.resolve_profile_rate_summary(cfg, name)
                print(f"      {billing.format_rate_label()} "
                      f"{billing.format_rate_summary(rates)}")
            except Exception:
                print(f"      {billing.format_rate_label()} "
                      f"{billing.format_rate_summary(None)}")
    return 0


def _cmd_models_pull(args) -> int:
    """`pedacito models pull MODEL`: consent-gated, argv-only model download."""
    from .. import servers
    model_id = str(getattr(args, "target", "") or getattr(args, "model", "") or "").strip()
    if not model_id:
        msg = i18n.t("cli.models.pull.need_model")
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "action": "pull", "error": msg}, indent=1))
        else:
            print(msg, file=sys.stderr)
        return 2
    res = servers.pull_model(
        model_id,
        runtime=str(getattr(args, "runtime", "") or ""),
        yes=bool(getattr(args, "yes", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=1, default=str))
    elif res.get("dry_run"):
        print(f"Dry run (models pull {res.get('runtime')}):")
        print(f"  argv    : {' '.join(res.get('argv') or ())}")
        print(f"  endpoint: {res.get('endpoint', '')}")
    elif res.get("ok"):
        print(f"Pulled {res.get('model')} via {res.get('runtime')}.")
    else:
        print(res.get("error") or "models pull failed", file=sys.stderr)
    return 0 if res.get("ok") else (2 if res.get("refused") else 1)


def _cmd_models_serve(args) -> int:
    """`pedacito models serve MODEL`: consent-gated, argv-only model server launch."""
    from .. import servers
    model_id = str(getattr(args, "target", "") or getattr(args, "model", "") or "").strip()
    if not model_id:
        msg = i18n.t("cli.models.serve.need_model")
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "action": "serve", "error": msg}, indent=1))
        else:
            print(msg, file=sys.stderr)
        return 2
    root = (Path(args.root).expanduser().resolve()
            if getattr(args, "root", None) else Path.cwd())
    try:
        cfg = _light_config(args)
    except ConfigError:
        cfg = None
    res = servers.serve_model(
        model_id,
        runtime=str(getattr(args, "runtime", "") or ""),
        port=getattr(args, "port", None),
        yes=bool(getattr(args, "yes", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        root=root,
        config=cfg,
    )
    if getattr(args, "json", False):
        print(json.dumps(res, indent=1, default=str))
    elif res.get("dry_run"):
        print(f"Dry run (models serve {res.get('runtime')}):")
        print(f"  argv    : {' '.join(res.get('argv') or ())}")
        print(f"  endpoint: {res.get('endpoint', '')}")
    elif res.get("ok"):
        print(
            f"Serving {res.get('model')} via {res.get('runtime')} at "
            f"{res.get('endpoint')} ({res.get('method', 'started')})."
        )
    else:
        print(res.get("error") or "models serve failed", file=sys.stderr)
    return 0 if res.get("ok") else (2 if res.get("refused") else 1)


def _cmd_models_pack(args) -> int:
    """`pedacito models pack export|import|list`."""
    from .. import model_packs

    action = str(getattr(args, "target", "") or "").strip().lower()
    pack_target = str(getattr(args, "pack_target", "") or "").strip()
    json_output = bool(getattr(args, "json", False))
    try:
        if action == "list":
            packs = model_packs.list_model_packs()
            if json_output:
                print(json.dumps({"packs": packs}, ensure_ascii=False, indent=2))
            elif not packs:
                print(i18n.t("cli.models.pack.empty"))
            else:
                for pack in packs:
                    print(f"{pack['name']}\t{pack['path']}")
            return 0

        if action == "export":
            cfg = _light_config(args)
            name = pack_target or str(getattr(cfg, "active_profile", "") or "")
            if not name:
                name = "models"
            output = (Path(args.out).expanduser() if getattr(args, "out", None)
                      else model_packs.model_pack_directory())
            profile_names = list(getattr(args, "pack_profile", []) or [])
            if not profile_names and getattr(args, "profile", None):
                profile_names = [str(args.profile)]
            path = model_packs.export_model_pack(
                cfg, name, profile_names, output)
            result = {"ok": True, "action": action, "path": str(path)}
            if json_output:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(i18n.t("cli.models.pack.exported", path=str(path)))
            return 0

        if action == "import":
            if not pack_target:
                print(i18n.t("cli.models.pack.import_usage"), file=sys.stderr)
                return 2
            pack = model_packs.import_model_pack(
                Path(pack_target), apply=bool(getattr(args, "apply", False)))
            result = {
                "ok": True, "action": action, "name": pack.name,
                "profiles": sorted(pack.profiles),
                "cards": len(pack.cards),
                "applied": bool(getattr(args, "apply", False)),
            }
            if json_output:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(i18n.t(
                    "cli.models.pack.imported", name=pack.name,
                    profiles=len(pack.profiles),
                    applied=i18n.t("cli.models.pack.yes")
                    if getattr(args, "apply", False)
                    else i18n.t("cli.models.pack.no")))
            return 0

        print(i18n.t("cli.models.pack.usage"), file=sys.stderr)
        return 2
    except (OSError, ValueError, ConfigError) as exc:
        if json_output:
            print(json.dumps({"ok": False, "action": action,
                              "error": str(exc)}, ensure_ascii=False))
        else:
            print(i18n.t("cli.models.pack.error", message=str(exc)),
                  file=sys.stderr)
        return 2


def _cmd_image(args) -> int:
    """`pedacito image PROMPT ...`: generate one image and save it."""
    import json as _json
    from .. import imagegen, security

    cfg = _light_config(args)
    root = _root(args)
    prompt = str(getattr(args, "prompt", "") or "").strip()
    if not prompt:
        print(i18n.t("cli.image.empty_prompt"), file=sys.stderr)
        return 2
    try:
        res = imagegen.generate_image(
            cfg, prompt,
            output_path=getattr(args, "out", None),
            size=getattr(args, "size", "") or "",
            steps=getattr(args, "steps", 0) or 0,
            cfg_scale=getattr(args, "cfg_scale", None),
            seed=getattr(args, "seed", None),
            negative_prompt=getattr(args, "negative", "") or "",
            profile=getattr(args, "profile", None),
            root=root,
            user_out=True,
        )
    except (imagegen.ImageGenError, security.SecurityError) as exc:
        if getattr(args, "json", False):
            print(_json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(i18n.t("cli.error", message=str(exc)), file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        print(_json.dumps(res, default=str))
        return 0

    dims = (f"{res['width']}x{res['height']}"
            if res.get("width") and res.get("height")
            else str(res.get("format") or ""))
    model_str = str(res.get("model") or "")
    if res.get("profile"):
        model_str = f"{res['profile']} ({model_str})" if model_str else res["profile"]
    print(i18n.t(
        "cli.image.saved",
        path=res.get("rel_path") or res.get("path", ""),
        dims=dims,
        elapsed=f"{float(res.get('elapsed_s') or 0.0):.2f}s",
        model=model_str,
    ))
    return 0


def _call_calibration(fn, *args, progress=None, **kwargs):
    """Call a modelcard calibration entry point with the optional progress
    callback, remaining compatible with older/mocked callables without it."""
    if progress is None:
        return fn(*args, **kwargs)
    try:
        return fn(*args, progress=progress, **kwargs)
    except TypeError as exc:
        if "progress" in str(exc):
            return fn(*args, **kwargs)
        raise


def _cli_calibration_progress(prefix: str = ""):
    """Human-readable live progress lines for CLI calibration (flushed)."""
    tag = f"[{prefix}] " if prefix else ""

    def _cb(event) -> None:
        try:
            if not isinstance(event, dict):
                return
            phase = str(event.get("phase") or "")
            message = str(event.get("message") or "")
            step = int(event.get("step") or 0)
            total = int(event.get("total") or 0)
            pct = float(event.get("percent") or 0.0)
            print(f"{tag}[calibrate {step}/{total} {pct:.0f}%] "
                  f"{phase}: {message}", flush=True)
        except Exception:
            pass

    return _cb


def _cmd_calibrate(args, cfg) -> int:
    """`pedacito calibrate`: run the scripted mini-suite against the configured
    model and save its model card."""
    from .. import imagegen
    if getattr(args, "all", False):
        return _calibrate_all(args)
    if not llm_mod._is_local_server(cfg):
        print(modelcard.hosted_calibration_error(
            cfg.active_profile or "(default)", cfg.model), file=sys.stderr)
        return 2
    existing = modelcard.load(cfg)
    if existing and not args.recalibrate:
        print(modelcard.render(existing))
        print("\nA fresh card exists; pass --recalibrate to measure again.")
        return 0
    if imagegen.profile_is_image_model(cfg, probe_server=True):
        from .. import isolation as _isolation
        card = _call_calibration(
            modelcard.calibrate_image_model, cfg, verbose=True,
            progress=_cli_calibration_progress())
        with _isolation.owner_config_change():
            path = modelcard.save_card(card)
        print()
        print(modelcard.render(card))
        print(f"\nSaved to {path}.")
        return 0
    from .. import isolation as _isolation, leases
    lease = leases.default_lease_manager().acquire(
        "cli", cfg.base_url, cfg.model, cfg=cfg, exclusive=True,
        priority=leases.LeasePriority.EXCLUSIVE, timeout_s=0.0)
    try:
        client = LLMClient(cfg)
        client.check()
        _evict_other_local_servers(cfg)
        client.warmup()
        card = _call_calibration(
            modelcard.calibrate, client, cfg, verbose=True,
            quick=args.quick, repeats=getattr(args, "repeats", None),
            progress=_cli_calibration_progress())
        with _isolation.owner_config_change():
            path = modelcard.save_card(card)
    finally:
        lease.release()
    print()
    print(modelcard.render(card))
    print(f"\nSaved to {path}. Settings you left at their defaults now follow "
          "the card (prompt pack, answer mode, verifier, best-of-N); explicit "
          "config values still win.")
    return 0


def _calibrate_all(args) -> int:
    """`pedacito calibrate --all`: every LOCAL profile in turn. Hosted
    profiles are skipped (provider-table defaults), fresh cards are skipped
    unless --recalibrate, each card is saved as soon as it finishes, and the
    model is unloaded between profiles so one card's VRAM fits the next."""
    from .. import imagegen
    base = _light_config(args)
    all_names = list(base.profiles or {})
    names = [n for n in all_names
             if not roles_mod.profile_is_hosted(base, n)]
    skipped_hosted = len(all_names) - len(names)
    if skipped_hosted:
        print(f"Skipping {skipped_hosted} hosted profile(s): hosted provider "
              "models use provider-table defaults automatically.",
              file=sys.stderr)
    todo: list[tuple[str, Config]] = []
    for n in names:
        cfg = load_config(root=_root(args),
                          explicit=getattr(args, "config", None),
                          profile=n, require_hardware=False,
                          warn_budgets=False)
        if modelcard.load(cfg) and not getattr(args, "recalibrate", False):
            continue
        todo.append((n, cfg))
    if not todo:
        print("No local model profiles need calibration"
              + (" (all fresh cards exist; pass --recalibrate to measure "
                 "again)" if names else "") + ".")
        return 0
    if not getattr(args, "yes", False) and sys.stdin.isatty():
        prompt = (f"Calibrate {len(todo)} local model profile(s) "
                  f"({', '.join(n for n, _ in todo)})? This loads each model "
                  "in turn and may take several minutes. [y/N]")
        ans = input(prompt + " ")
        if ans.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 0
    done = 0
    failed: list[str] = []
    try:
        for n, cfg in todo:
            if imagegen.profile_is_image_model(cfg, probe_server=True):
                print(f"\n=== probing image profile '{n}' ({cfg.model}) [image] ===",
                      file=sys.stderr)
                try:
                    from .. import isolation as _isolation
                    card = _call_calibration(
                        modelcard.calibrate_image_model, cfg, verbose=True,
                        progress=_cli_calibration_progress(n))
                    with _isolation.owner_config_change():
                        path = modelcard.save_card(card)
                    done += 1
                    m = card.get("measured") or {}
                    if m.get("image_ok"):
                        status = f"verified ({m.get('latency_s', '?')}s)"
                    else:
                        detail = ""
                        try:
                            detail = str(
                                modelcard.card_meta(card).get("image_error")
                                or "")
                        except Exception:
                            detail = ""
                        if not detail:
                            notes = card.get("notes") or []
                            if notes:
                                detail = str(notes[-1] or "")
                        detail = detail.strip() or "no error detail recorded"
                        status = f"probe failed: {detail}"
                    print(f"Saved image card for '{n}' ({status}) to {path}")
                except Exception as e:
                    failed.append(n)
                    print(f"Image probe of '{n}' failed ({e}); skipping.",
                          file=sys.stderr)
                continue
            print(f"\n=== calibrating profile '{n}' ({cfg.model}) ===",
                  file=sys.stderr)
            from .. import isolation as _isolation, leases
            lease = leases.default_lease_manager().acquire(
                "cli", cfg.base_url, cfg.model, cfg=cfg, exclusive=True,
                priority=leases.LeasePriority.EXCLUSIVE, timeout_s=0.0)
            client = LLMClient(cfg)
            try:
                client.check()
                client.warmup()
                card = _call_calibration(
                    modelcard.calibrate, client, cfg, verbose=True,
                    quick=args.quick, repeats=getattr(args, "repeats", None),
                    progress=_cli_calibration_progress(n))
                with _isolation.owner_config_change():
                    path = modelcard.save_card(card)
                done += 1
                score = (card.get("measured") or {}).get("overall")
                print(f"Saved card for '{n}'"
                      + (f" (score {score:.2f})" if score is not None else "")
                      + f" to {path}")
            except LLMError as e:
                failed.append(n)
                print(f"Calibration of '{n}' failed: {e}\n"
                      "  Skipping and continuing with remaining profiles.",
                      file=sys.stderr)
            finally:
                lease.release()
                llm_mod.unload_model(client)
    except KeyboardInterrupt:
        print(f"\nInterrupted: kept the {done} card(s) finished so far.")
    fail_note = (f" ({len(failed)} failed: {', '.join(failed)})"
                 if failed else "")
    print(f"\nCalibrated {done} of {len(todo)} local profile(s){fail_note}.")
    return 0 if done > 0 or not failed else 1


def _profile_base_urls() -> list[str]:
    """base_urls already recorded in the user config, so a re-scan re-finds a
    server on a custom port without the user repeating `--url`."""
    try:
        text = USER_CONFIG.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    try:
        flat, profiles = config_editor.validate_text(text)
    except ConfigError:
        return []
    urls: list[str] = []
    if flat.get("base_url"):
        urls.append(flat["base_url"])
    for body in profiles.values():
        if body.get("base_url"):
            urls.append(body["base_url"])
    return list(dict.fromkeys(urls))


def _scan_auth() -> dict:
    """Per-server Authorization headers for `models scan`, from the user
    config's profiles plus STRATA_API_KEY/AVALON_API_KEY for Strata/Avalon
    runtimes. Mirrors `settings_api._endpoint_auth` so the CLI and GUI scans
    agree, and a key never crosses origins."""
    from urllib.parse import urlparse

    try:
        text = USER_CONFIG.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    try:
        flat, profiles = config_editor.validate_text(text)
    except ConfigError:
        return {}

    def origin(url):
        try:
            p = urlparse(str(url or "").strip())
        except ValueError:
            return None
        scheme = (p.scheme or "").lower()
        if scheme not in ("http", "https") or not p.hostname:
            return None
        try:
            port = p.port or (443 if scheme == "https" else 80)
        except ValueError:
            return None
        return (scheme, p.hostname.lower(), port)

    flat_url = str(flat.get("base_url") or "")
    flat_origin = origin(flat_url)

    def key_for(body, fallback):
        key = str(body.get("api_key") or "")
        env = str(body.get("api_key_env") or "")
        if env:
            key = os.environ.get(env, "") or key
        if not key and str(body.get("provider") or "").lower() in (
                "strata", "avalon", "local-moe", "local_moe", "localmoe"):
            for name in ("STRATA_API_KEY", "AVALON_API_KEY"):
                key = os.environ.get(name, "") or key
        if not key and fallback:
            key = str(flat.get("api_key") or "")
            env = str(flat.get("api_key_env") or "")
            if env:
                key = os.environ.get(env, "") or key
        return key

    auth: dict[str, dict] = {}
    for body in (profiles or {}).values():
        if not isinstance(body, dict):
            continue
        base = str(body.get("base_url") or flat_url or "")
        if not base:
            continue
        same = bool(flat_origin) and origin(base) == flat_origin
        key = key_for(body, same)
        if key:
            auth[discovery.normalize_url(base)] = {
                "Authorization": f"Bearer {key}"}
    if flat_url:
        key = key_for(flat, False)
        if key:
            auth.setdefault(discovery.normalize_url(flat_url),
                            {"Authorization": f"Bearer {key}"})
    return auth


def _ask_vram(label: str, base_url: str, args) -> int:
    """The VRAM of the machine running this server, asked once per server.

    An explicit --vram-gb (including 0) always wins. Otherwise the local
    hardware snapshot supplies the default and non-interactive answer, so a
    scan does not fall back to unbounded system RAM for fit classification on
    a machine whose GPU is detectable. With --yes the detected VRAM is used
    when available (0 keeps the legacy unknown-VRAM behavior)."""
    explicit = getattr(args, "vram_gb", None)
    if explicit is not None:
        try:
            return int(explicit)
        except (TypeError, ValueError):
            pass
    detected = 0
    try:
        mem = discovery.detected_hardware_memory()
        v = float(mem.get("vram_gb") or 0)
        if v > 0:
            detected = int(round(v))
    except Exception:
        detected = 0
    default = str(detected) if detected > 0 else "0"
    if getattr(args, "yes", False):
        return detected
    raw = _ask(f"GPU VRAM on the '{label}' server machine ({base_url}), in GB",
               default)
    try:
        return int(raw)
    except ValueError:
        try:
            return int(default)
        except ValueError:
            return 0


def _scan_filter(models: list[dict], args) -> list[dict]:
    """Apply `--match`, `--all`, `--loaded` to one server's model list,
    keeping loaded models first."""
    pat = (getattr(args, "match", "") or "").lower()
    out = []
    for m in models:
        if pat and not fnmatch.fnmatch(m["id"].lower(), pat):
            continue
        if getattr(args, "loaded", False) and m.get("loaded") is not True:
            continue
        if not getattr(args, "all", False) and m.get("loaded") is False:
            continue
        out.append(m)
    out.sort(key=lambda m: (0 if m.get("loaded") else 1))
    return out


def _scan_model_image(m: dict) -> bool:
    from .. import imagegen
    try:
        return bool(imagegen.is_image_model(
            str(m.get("id") or ""), labels=m.get("labels"),
            recipe=m.get("recipe"), modality=m.get("modality")))
    except Exception:
        return False


def _scan_model_params_b(m: dict) -> float:
    try:
        from .. import setup_wizard
        info = setup_wizard.model_fit_info(str(m.get("id") or ""))
        return float(info.get("total_params_b") or 0.0)
    except Exception:
        return 0.0


def _scan_model_too_large(m: dict) -> bool:
    """True when a scanned model must never be a safe default: the fit
    classifier marked it too large or explicitly not recommended, or its
    recorded fits=false."""
    if str(m.get("fit_class") or m.get("fit") or "").lower() == "too_large":
        return True
    info = m.get("fit_info") if isinstance(m.get("fit_info"), dict) else {}
    if str(info.get("classification") or info.get("fit_class") or "").lower() \
            == "too_large":
        return True
    if m.get("fit_recommended") is False or info.get("recommended") is False:
        return True
    if m.get("fits") is False or info.get("fits") is False:
        return True
    return False


def _scan_model_sort_key(m: dict, index: int = 0) -> tuple:
    """Safety-first ordering for scan defaults: non-image, fitting, small
    (4B/<=9B class), loaded, then smallest. `too_large` sorts last."""
    fit_class = str(m.get("fit_class") or m.get("fit") or "").lower()
    info = m.get("fit_info") if isinstance(m.get("fit_info"), dict) else {}
    if not fit_class:
        fit_class = str(info.get("classification")
                        or info.get("fit_class") or "").lower()
    fit_rank = {"fits": 0, "tight": 1, "unknown": 2,
                "too_large": 3}.get(fit_class, 2)
    if _scan_model_too_large(m):
        fit_rank = max(fit_rank, 3)
    params = _scan_model_params_b(m)
    size_b = 0
    try:
        size_b = int(m.get("size_bytes") or 0)
    except (TypeError, ValueError):
        size_b = 0
    if params > 0:
        small_rank = 0 if params <= 9.0 else 1
        param_key = params
    else:
        small_rank = 0 if 0 < size_b <= 9 * (1024 ** 3) else (
            1 if size_b else 2)
        param_key = float("inf")
    loaded_rank = 0 if m.get("loaded") is True else 1
    image_rank = 1 if _scan_model_image(m) else 0
    return (image_rank, fit_rank, small_rank, loaded_rank, param_key,
            size_b if size_b > 0 else float("inf"), index)


def _recommended_scan_models(models: list[dict]) -> list[dict]:
    """The safe recommended default selection for the interactive picker.

    One model: never too_large, preferring a non-image fitting small/4B-class
    model (loaded first among equals). Pressing Enter selects only this; the
    explicit `all` answer remains available."""
    fresh = [m for m in models if not m.get("already_imported")] or list(models)
    safe = [(i, m) for i, m in enumerate(fresh)
            if not _scan_model_too_large(m)]
    if not safe:
        return []
    safe.sort(key=lambda pair: _scan_model_sort_key(pair[1], pair[0]))
    non_image = [m for _i, m in safe if not _scan_model_image(m)]
    if non_image:
        return [non_image[0]]
    return [safe[0][1]]


def _honest_fit_label(m: dict) -> str:
    """The fit badge, never claiming VRAM fit or VRAM overflow for a
    RAM-fallback verdict."""
    label = str(m.get("fit_label") or "")
    info = m.get("fit_info") if isinstance(m.get("fit_info"), dict) else {}
    basis = str(info.get("fit_basis") or m.get("fit_basis") or "")
    cls = str(m.get("fit_class") or info.get("classification") or "").lower()
    if basis == "ram":
        if cls == "fits":
            return "Fits RAM"
        if cls == "tight":
            return "Tight in RAM"
        if cls == "too_large":
            return "Too large for RAM"
    return label


def _filter_too_large(models: list[dict], *, context: str = "") -> tuple[list[dict], list[dict]]:
    """Split scanned models into safe selections and too_large skips.

    A `too_large` model must never be selected by `--yes`, written as the
    default, loaded, or calibrated onto VRAM/RAM that cannot hold it.
    """
    safe: list[dict] = []
    skipped: list[dict] = []
    for m in models or []:
        if _scan_model_too_large(m):
            skipped.append(m)
        else:
            safe.append(m)
    for m in skipped:
        label = f"{context}: " if context else ""
        fit = _honest_fit_label(m) or "too large for available memory"
        print(f"{label}Skipping '{m.get('id', '?')}' ({fit}): too large "
              "for available VRAM/RAM; not selecting, loading or calibrating "
              "it. Choose a smaller model or free memory.", file=sys.stderr)
    return safe, skipped


def _interactive_pick(label: str, base_url: str, models: list[dict]) -> list[dict]:
    """Let the user pick models from one server's list.

    The default (pressing Enter) is the safe recommended model, never `all`:
    too-large models are excluded and a small fitting (4B-class) model wins
    over server order. Typing `all` still selects every fresh model."""
    recommended = _recommended_scan_models(models)
    recommended_ids = {id(m) for m in recommended}
    print(f"\n{label}  {base_url}  ({len(models)} model(s))")
    for i, m in enumerate(models, 1):
        mark = "*" if m.get("loaded") else " "
        bits = [f"{i:>2}) {mark} {m['id']}"]
        if id(m) in recommended_ids:
            bits.append("[recommended]")
        if _scan_model_image(m):
            bits.append("[image]")
        if m.get("size_bytes"):
            bits.append(f"{m['size_bytes'] / (1024 ** 3):.1f} GB")
        if m.get("installed_locally") or m.get("installed"):
            bits.append(f"[{m.get('installed_label') or 'Already installed locally'}]")
        fit_label = _honest_fit_label(m)
        if fit_label and m.get("fit_class") in ("fits", "tight", "too_large"):
            bits.append(f"[{fit_label}]")
        if m.get("already_imported"):
            bits.append("[already imported]")
        print("  " + "  ".join(bits))
    rec_nums = [str(i) for i, m in enumerate(models, 1)
                if id(m) in recommended_ids]
    if rec_nums:
        default = ",".join(rec_nums)
        rec_names = ", ".join(m["id"] for m in recommended)
        prompt = ("Choose models (numbers, comma-separated, 'all', or Enter "
                  f"for recommended: {rec_names})")
    else:
        default = ""
        prompt = ("Choose models (numbers, comma-separated, or 'all'; no safe "
                  "recommended default)")
    raw = _ask(prompt, default)
    low = str(raw or "").strip().lower()
    if low == "all":
        fresh = [m for m in models if not m.get("already_imported")]
        return fresh or models
    if low in ("", "recommended", "rec"):
        return recommended if rec_nums or not low else []
    if low == default.lower() and rec_nums:
        return recommended
    picks: set[int] = set()
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                picks.update(range(int(a), int(b) + 1))
            except ValueError:
                pass
        else:
            try:
                picks.add(int(part))
            except ValueError:
                pass
    return [m for i, m in enumerate(models, 1) if i in picks]


def _read_config_text(target: Path) -> str:
    """The text to add profiles to: the target file if it has content, else
    the starter template (so a first scan produces a valid config)."""
    try:
        text = target.read_text(encoding="utf-8-sig")
        if text.strip():
            return text
    except OSError:
        pass
    return TEMPLATE


def _write_config_backup(target: Path, text: str) -> None:
    """Validate, back up the old file as `.bak`, and write atomically."""
    config_editor.validate_text(text, str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            Path(str(target) + ".bak").write_bytes(target.read_bytes())
        except OSError:
            pass
    fileio.write_bytes(target, text.encode("utf-8"))


def _scan_cfg(model: dict) -> Config:
    """A Config for one scanned model, with identity only (no card applied)."""
    from .. import imagegen
    cfg = Config()
    cfg.base_url = model["base_url"]
    cfg.model = model["id"]
    effective = imagegen.profile_modality(
        model["id"], labels=model.get("labels"),
        recipe=model.get("recipe"), modality=model.get("modality"))
    if effective == "image":
        cfg.modality = "image"
    elif effective == "text":
        cfg.modality = "text"
    if model.get("vram_gb"):
        cfg.vram_gb = int(model["vram_gb"])
    if model.get("tier"):
        cfg.tier = model["tier"]
    cfg.sources = {}
    return cfg


def _scan_calibrate(models: list[dict], quick: bool) -> None:
    """Calibrate the selected models, loaded first, skipping fresh cards. Each
    card is saved as soon as it finishes, so Ctrl-C keeps the cards done so
    far."""
    from .. import imagegen
    order = sorted(models, key=lambda m: (0 if m.get("loaded") else 1))
    todo: list[Config] = []
    skipped_large = 0
    for m in order:
        if _scan_model_too_large(m):
            skipped_large += 1
            fit = _honest_fit_label(m) or "too large for available memory"
            print(f"Skipping calibration/load of '{m.get('id', '?')}' "
                  f"({fit}): too large for available VRAM/RAM. Choose a "
                  "smaller model or free memory.", file=sys.stderr)
            continue
        cfg = _scan_cfg(m)
        if modelcard.load(cfg):
            continue
        todo.append(cfg)
    if not todo:
        if skipped_large:
            print(f"\nSkipped {skipped_large} too-large model(s); nothing "
                  "safe to calibrate.")
        else:
            print("\nAll selected models already have a fresh card.")
        return
    print(f"\nCalibrating {len(todo)} model(s) "
          f"({'quick' if quick else 'full'}); this can take a few minutes each.")
    done = 0
    from .. import isolation as _isolation, leases
    try:
        for cfg in todo:
            if imagegen.profile_is_image_model(cfg, probe_server=True):
                card = _call_calibration(
                    modelcard.calibrate_image_model, cfg, verbose=True,
                    progress=_cli_calibration_progress(cfg.model))
                with _isolation.owner_config_change():
                    modelcard.save_card(card)
                done += 1
                m = card.get("measured") or {}
                if m.get("image_ok"):
                    print(f"Saved image card for '{cfg.model}' "
                          f"(verified {m.get('latency_s', '?')}s).")
                else:
                    detail = ""
                    try:
                        detail = str(
                            modelcard.card_meta(card).get("image_error")
                            or "")
                    except Exception:
                        detail = ""
                    if not detail:
                        notes = card.get("notes") or []
                        if notes:
                            detail = str(notes[-1] or "")
                    detail = detail.strip() or "no error detail recorded"
                    print(f"Image probe of '{cfg.model}' failed: {detail}",
                          file=sys.stderr)
                continue
            lease = leases.default_lease_manager().acquire(
                "cli", cfg.base_url, cfg.model, cfg=cfg, exclusive=True,
                priority=leases.LeasePriority.EXCLUSIVE, timeout_s=0.0)
            try:
                client = LLMClient(cfg)
                client.check()
                client.warmup()
                card = _call_calibration(
                    modelcard.calibrate, client, cfg, verbose=True,
                    quick=quick, progress=_cli_calibration_progress(cfg.model))
                with _isolation.owner_config_change():
                    modelcard.save_card(card)
                done += 1
            finally:
                lease.release()
    except KeyboardInterrupt:
        print(f"\nInterrupted: kept the {done} card(s) finished so far.")
    except LLMError as e:
        print(f"\nCalibration stopped: {e}", file=sys.stderr)


def _catalog_import_prices(base_url: str, model: str) -> dict:
    """WP-91104: verified signed-catalog price_* fields for a hosted import.

    Thin pass-through over `model_catalog.verified_profile_prices` so both
    hosted scan flows persist verified catalog pricing on the imported profile
    (strict_cost_budget works out of the box, no unknown_pricing stop). Empty
    for local endpoints and models without a verified catalog entry."""
    try:
        from .. import model_catalog
        return model_catalog.verified_profile_prices(base_url, model)
    except Exception:
        return {}


def _is_hosted_url(url: str) -> bool:
    from ..config import _endpoint_is_local
    return not _endpoint_is_local(url or "")


def _host_label(url: str) -> str:
    from urllib.parse import urlparse
    return urlparse(url or "").hostname or "hosted"


def _scan_hosted(args, urls: list[str]) -> list[dict]:
    """Hosted APIs are never auto-probed: the user passes --url + --api-key-env.
    The key is read from the environment, never written to disk, and `--match`
    is required because hosted catalogues can hold hundreds of models."""
    from .. import providers
    if not urls:
        return []
    api_key_env = getattr(args, "api_key_env", None)
    if not api_key_env:
        print("A hosted --url needs --api-key-env VAR (the secret is never "
              "written to the config).", file=sys.stderr)
        return []
    key = os.environ.get(api_key_env, "")
    if not key:
        print(f"--api-key-env {api_key_env}: not set in the environment.",
              file=sys.stderr)
        return []
    pat = (getattr(args, "match", "") or "").lower()
    if not pat:
        print("Hosted catalogues can hold hundreds of models; pass "
              "--match PATTERN to choose which to add.", file=sys.stderr)
        return []
    out: list[dict] = []
    for url in urls:
        headers = {"Authorization": f"Bearer {key}"}
        for mid in discovery.list_models(url, headers=headers):
            if pat and not fnmatch.fnmatch(mid.lower(), pat):
                continue
            rec = {"id": mid, "base_url": url, "server_label": _host_label(url),
                   "tier": "hosted", "api_key_env": api_key_env}
            rec.update(providers.profile_overrides(url, mid))
            # WP-91104: verified signed-catalog pricing so an imported hosted
            # profile is strict_cost_budget-ready without manual TOML edits.
            rec.update(_catalog_import_prices(url, mid))
            out.append(rec)
    return out


def _to_scan_entry(m: dict) -> dict:
    """The keys `upsert_profiles` writes for one scanned model."""
    from .. import imagegen
    labels = m.get("labels")
    recipe = m.get("recipe")
    effective = imagegen.profile_modality(
        m["id"], labels=labels, recipe=recipe,
        modality=m.get("modality"))
    if effective is None:
        raw_mod = str(m.get("modality") or "").strip().lower()
        effective = raw_mod or None
    api_key_env = m.get("api_key_env")
    if not api_key_env and m.get("requires_api_key"):
        prov_low = str(m.get("provider") or m.get("server_label") or "").lower()
        if prov_low == "strata":
            api_key_env = "STRATA_API_KEY"
        elif prov_low == "avalon":
            api_key_env = "AVALON_API_KEY"
    entry: dict = {"model": m["id"], "base_url": m["base_url"],
                   "modality": effective,
                   "labels": labels,
                   "recipe": recipe,
                   "server_label": m.get("server_label", ""),
                   "provider": m.get("provider"),
                   "tier": m.get("tier") or "",
                   "vram_gb": m.get("vram_gb"),
                   "quant": m.get("quant"),
                   "size_gb": (f"{m['size_bytes'] / (1024 ** 3):.1f}"
                               if m.get("size_bytes") else None),
                   # CFG-04: exact bytes so the persisted profile size feeds
                   # the tier and VRAM estimate without a 1-decimal rounding.
                   "size_bytes": m.get("size_bytes"),
                   "api_key": m.get("api_key"),
                   "api_key_env": api_key_env,
                   "api_key_ref": m.get("api_key_ref"),
                   "api_key_keyring": m.get("api_key_keyring"),
                   "prompt_cache": m.get("prompt_cache"),
                   "json_mode": m.get("json_mode"),
                   "tool_mode": m.get("tool_mode")}
    # WP-91104: verified signed-catalog pricing rides with the scan entry so
    # `upsert_profiles` persists it on the imported profile.
    for _price_key in ("price_input_per_mtok", "price_output_per_mtok",
                       "price_cached_per_mtok", "price_cache_write_per_mtok",
                       "price_reasoning_per_mtok",
                       "price_cache_storage_per_mtok_hour"):
        if _price_key in m:
            entry[_price_key] = m[_price_key]
    return entry


def _configured_provider_rows(args, query: str) -> dict | None:
    """Resolve an already-configured hosted provider (by profile name or
    provider id) and list its live models, flagging already-imported ones.
    Reuses the saved base_url and credential without re-entering keys."""
    from .. import providers

    target = Path(args.config) if getattr(args, "config", None) else USER_CONFIG
    try:
        text = target.read_text(encoding="utf-8-sig")
    except OSError:
        print(f"No config file found at {target}; configure the provider first.",
              file=sys.stderr)
        return None
    try:
        flat, profiles = config_editor.validate_text(text, str(target))
    except ConfigError as exc:
        print(f"Cannot read {target}: {exc}", file=sys.stderr)
        return None
    found = providers.find_configured_profile(flat, profiles, query)
    if found is None:
        configured = [n for n, b in profiles.items()
                      if isinstance(b, dict)
                      and providers.find_configured_profile(flat, {n: b}, "")]
        hint = ", ".join(configured) if configured else "none"
        print(f"No configured hosted provider matches {query!r} "
              f"(configured hosted profiles: {hint}).", file=sys.stderr)
        return None
    profile_name, body, pid = found
    base_url = str(body.get("base_url") or flat.get("base_url") or "").strip()
    if not base_url:
        print(f"Profile {profile_name!r} has no base_url to probe.",
              file=sys.stderr)
        return None
    key = providers.resolve_profile_api_key(body, flat)
    if not key:
        key = providers.resolve_profile_api_key(flat, flat)
    preset = None
    for p in providers.provider_presets():
        if p["id"] == pid or p["base_url"].rstrip("/") == base_url.rstrip("/"):
            preset = p
            break
    if not key and preset and not any(
            body.get(k) for k in
            ("api_key", "api_key_env", "api_key_ref", "api_key_keyring")):
        key = os.environ.get(str(preset.get("api_key_env") or ""), "")
    headers = providers.probe_headers(pid, base_url, key)
    ids = discovery.list_models(base_url, headers=headers)
    if not ids:
        print(f"No live models returned by {base_url} "
              f"(check the saved credential for profile {profile_name!r}).",
              file=sys.stderr)
        return None
    imported = {
        (discovery.normalize_url(str(b.get("base_url")
                                     or flat.get("base_url") or "")),
         str(b.get("model") or ""))
        for b in profiles.values() if isinstance(b, dict)
    }
    skey = discovery.normalize_url(base_url)
    rows: list[dict] = []
    for mid in ids:
        if not mid:
            continue
        rec = {
            "id": mid,
            "base_url": base_url,
            "server_label": _host_label(base_url),
            "provider": pid,
            "tier": "hosted",
            "api_key_env": str(body.get("api_key_env") or ""),
            "api_key_ref": str(body.get("api_key_ref") or ""),
            "api_key_keyring": str(body.get("api_key_keyring") or ""),
            "api_key": str(body.get("api_key") or ""),
            "already_imported": (skey, mid) in imported,
        }
        if not rec["api_key"]:
            rec.pop("api_key", None)
        rec.update(providers.profile_overrides(base_url, mid))
        # WP-91104: verified signed-catalog pricing for the re-probe/import
        # flow (same strict_cost_budget readiness as `models scan`).
        rec.update(_catalog_import_prices(base_url, mid))
        rows.append(rec)
    return {"profile": profile_name, "provider": pid, "base_url": base_url,
            "rows": rows}


def _choose_default_profile(args, valid_default: str,
                            candidates: list[str]) -> str:
    """Choose the default pointer for an import. Existing valid default is
    kept by default; `--keep-default` always keeps it; `--yes` never steals it
    when one exists. With no existing default the first candidate wins, and
    callers order candidates safety-first (small fitting model, not server
    order)."""
    if getattr(args, "keep_default", False):
        return valid_default
    if getattr(args, "provider", None):
        return valid_default or (candidates[0] if candidates else "")
    if getattr(args, "yes", False):
        return valid_default or (candidates[0] if candidates else "")
    choices = list(candidates)
    if valid_default:
        lines = ["  0) Keep current default (do not change)"
                 f" [{valid_default}]"]
        lines += [f"  {i}) {name}" for i, name in enumerate(choices, 1)]
    else:
        lines = [f"  {i}) {name}" for i, name in enumerate(choices, 1)]
    for line in lines:
        print(line)
    default_choice = "0" if valid_default else "1"
    try:
        raw = str(_ask("Default profile", default_choice) or "").strip()
    except (EOFError, KeyboardInterrupt):
        raw = default_choice
    if raw.lower() in ("keep", "none", "0") or raw == "":
        return valid_default if valid_default else (choices[0] if choices else "")
    if raw in choices:
        return raw
    if raw.isdigit():
        idx = int(raw) - (0 if valid_default else 1)
        if valid_default and idx == 0:
            return valid_default
        j = idx if not valid_default else idx - 1
        if 0 <= j < len(choices):
            return choices[j]
    return valid_default if valid_default else (choices[0] if choices else "")


def _cmd_models_scan(args) -> int:
    """`pedacito models scan`: discover local servers and/or probe a hosted API,
    pick models, write identity profiles (with a backup), then optionally
    calibrate the chosen models."""
    urls = list(getattr(args, "url", None) or [])
    provider_query = str(getattr(args, "provider", "") or "").strip()
    rescan_info = None
    selected: list[dict] = []
    skipped_too_large: list[dict] = []
    if provider_query:
        rescan_info = _configured_provider_rows(args, provider_query)
        if not rescan_info:
            return 1
        print(f"Rescanning {rescan_info['profile']} "
              f"({rescan_info['base_url']}) — reusing saved credential.")
        picked = _scan_filter(rescan_info["rows"], args)
        if getattr(args, "yes", False):
            chosen, skipped_large = _filter_too_large(
                picked, context=rescan_info["profile"])
            skipped_too_large.extend(skipped_large)
        else:
            chosen = _interactive_pick(rescan_info["profile"],
                                       rescan_info["base_url"], picked)
        selected = list(chosen)
    else:
        local_urls = [u for u in urls if not _is_hosted_url(u)]
        hosted_urls = [u for u in urls if _is_hosted_url(u)]

        auth = _scan_auth()
        servers = discovery.discover_servers(timeout=2.0, urls=local_urls,
                                             profile_urls=_profile_base_urls(),
                                             auth=auth)
        if servers:
            for label, base_url, _ids in servers:
                vram = _ask_vram(label, base_url, args)
                mem = discovery.detected_hardware_memory()
                models = discovery.describe_models(
                    base_url, vram_gb=vram, auth=auth,
                    ram_gb=mem.get("ram_gb") or 0,
                    include_install_status=True)
                picked = _scan_filter(models, args)
                if getattr(args, "yes", False):
                    chosen, skipped_large = _filter_too_large(
                        picked, context=label)
                    skipped_too_large.extend(skipped_large)
                else:
                    chosen = _interactive_pick(label, base_url, picked)
                    skipped_too_large.extend(
                        [m for m in picked if _scan_model_too_large(m)])
                for m in chosen:
                    m["server_label"] = label
                    m["vram_gb"] = vram
                    # The local-MoE/Lemonade runtimes are written as `provider` so
                    # the profile classifies (and routes) as its real daemon, not
                    # as a generic "custom" server.
                    if label in ("Strata", "Avalon", "Lemonade"):
                        m["provider"] = label.lower()
                    if not m.get("tier"):
                        m["tier"] = _guess_tier(
                            m["id"], {"model": m["id"], "base_url": base_url,
                                      "provider": m.get("provider", "")}) or ""
                selected.extend(chosen)
        elif not hosted_urls:
            print("No local model servers answered.", file=sys.stderr)
            print("  Start one (LM Studio, Ollama, Lemonade, llama.cpp) and re-run,"
                  " or pass --url to probe a specific address.", file=sys.stderr)
            return 1

        hosted = _scan_hosted(args, hosted_urls)
        if hosted_urls and not hosted:
            return 1
        selected += hosted

    if not selected:
        if skipped_too_large:
            print("No selectable models: all matched models are too large "
                  "for the detected VRAM/RAM; nothing was written or "
                  "calibrated. Choose a smaller model or free memory.",
                  file=sys.stderr)
        else:
            print("No models matched the selection.", file=sys.stderr)
        return 1

    target = Path(args.config) if getattr(args, "config", None) else USER_CONFIG
    raw_existing = ""
    if target.is_file():
        try:
            raw_existing = target.read_text(encoding="utf-8-sig")
        except OSError:
            raw_existing = ""
    flat_before: dict = {}
    profiles_before: dict = {}
    if raw_existing.strip():
        try:
            flat_before, profiles_before = config_editor.validate_text(
                raw_existing, str(target))
        except ConfigError:
            flat_before, profiles_before = {}, {}
    explicit_default = str(flat_before.get("default_profile") or "").strip()
    valid_default = explicit_default if explicit_default in profiles_before \
        else ("default" if ("default" in profiles_before
                            and not explicit_default) else "")
    text = _read_config_text(target)
    for m in selected:
        labels = m.get("labels")
        recipe = m.get("recipe")
        if labels is not None or recipe:
            from .. import isolation as _isolation
            with _isolation.owner_config_change():
                modelcard.save_server_metadata(
                    str(m.get("base_url") or ""), str(m.get("id") or ""),
                    labels=labels, recipe=recipe,
                    vision=(m.get("vision")
                            if isinstance(m.get("vision"), bool)
                            else modelcard.vision_from_labels(labels)))
    entries = [_to_scan_entry(m) for m in selected]
    new = config_editor.upsert_profiles(text, entries)
    # Resolve the selected model's profile names so keep-current-default only
    # changes default_profile when the user actually picks a new model, and
    # rescan never clobbers an existing default.
    try:
        flat_new, profiles_new = config_editor.validate_text(new, str(target))
    except ConfigError:
        flat_new, profiles_new = {}, {}
    candidates: list[str] = []
    candidate_meta: dict[str, dict] = {}
    for m in selected:
        skey = discovery.normalize_url(str(m.get("base_url") or ""))
        mid = str(m.get("id") or "")
        for pname, body in profiles_new.items():
            if not isinstance(body, dict):
                continue
            pkey = discovery.normalize_url(str(body.get("base_url")
                                               or flat_new.get("base_url") or ""))
            if pkey == skey and str(body.get("model") or "") == mid \
                    and pname not in candidates:
                candidates.append(pname)
                candidate_meta.setdefault(pname, m)
    # With no existing valid default, rank the candidates safety-first so the
    # default_profile is the small fitting/4B model instead of whichever large
    # model happened to be first in server order.
    ranked = list(enumerate(candidates))
    ranked.sort(key=lambda pair: _scan_model_sort_key(
        candidate_meta.get(pair[1], {}), pair[0]))
    candidates = [name for _i, name in ranked]
    chosen_default = _choose_default_profile(args, valid_default, candidates)
    current_explicit = str(flat_new.get("default_profile") or "").strip()
    default_changed = False
    if chosen_default and chosen_default != current_explicit:
        if not (chosen_default == valid_default == "default"
                and current_explicit == ""):
            new = config_editor.set_values(
                new, {"default_profile": chosen_default})
            default_changed = True
    if new == text:
        print("All selected models already have profiles.")
    else:
        before_names = set(config_editor.profile_names(text))
        after_names = set(config_editor.profile_names(new))
        added_names = after_names - before_names
        _write_config_backup(target, new)
        skipped_existing = max(0, len(entries) - len(added_names))
        extra = (f" ({skipped_existing} already present)"
                 if skipped_existing else "")
        print(f"Wrote {len(added_names)} profile(s) to {target}{extra}")
        if chosen_default and default_changed:
            print(f"Default profile: {chosen_default}")

    # Calibration: local only. Hosted provider models are never calibrated
    # -- they use the provider-table defaults automatically.
    calibrate = getattr(args, "calibrate", None)
    if calibrate != "none":
        local = [m for m in selected
                 if llm_mod._is_local_server(
                     SimpleNamespace(base_url=m.get("base_url", "")))]
        hosted_models = [m for m in selected if m not in local]
        if local:
            _scan_calibrate(local, quick=(calibrate or "quick") != "full")
        if hosted_models:
            print(f"\nSkipped calibration for {len(hosted_models)} hosted "
                  "model(s): calibration is only for local models; hosted "
                  "provider models use provider-table defaults "
                  "automatically.", file=sys.stderr)
    return 0


def _profiles_empty_note() -> str:
    """Why the profile table is empty, when the reason is a config file
    pedacito never opened: `XDG_CONFIG_HOME` replaces ~/.config, so the
    profiles the user wrote can sit in a shadowed file. Nothing is shadowed
    (or the file simply has no profiles): the plain where-to-write line."""
    note = config.xdg_shadow_note()
    if note:
        return note + "\n"
    return (f"  No profiles defined. Add [profiles.NAME] blocks to "
            f"{USER_CONFIG} (or pass --config), then re-run.\n")


def _cmd_profiles(args, cfg) -> int:
    """`pedacito profiles`: the shared table, optional recommendations, --json,
    and --apply-roles."""
    rows = profiles_mod.list_profiles(cfg)
    recs = profiles_mod.recommend(rows)
    if getattr(args, "json", False):
        import json as _json
        payload: dict = {"profiles": rows}
        if getattr(args, "recommend", False):
            payload["recommendations"] = recs
        print(_json.dumps(payload, default=str))
        return 0
    print(profiles_mod.render(
        rows, recs if getattr(args, "recommend", False) else None))
    if not rows:
        print(_profiles_empty_note(), end="", file=sys.stderr)
    if getattr(args, "apply_roles", False):
        return _cmd_profiles_apply(args, recs)
    return 0


def _cmd_profiles_apply(args, recs) -> int:
    """Write the recommended `roles = {...}` after confirmation."""
    target = Path(args.config) if getattr(args, "config", None) else USER_CONFIG
    text = _read_config_text(target)
    new = profiles_mod.apply_roles(text, recs)
    if new == text:
        print("No role recommendations to apply.")
        return 0
    roles = {role: rec["name"] for role, rec in recs.items()
             if role in profiles_mod._SPECIALIST_ROLES and rec.get("name")}
    if not getattr(args, "yes", False):
        ans = _ask(f"Write roles = {roles} to {target}? [y/N]", "n")
        if ans.lower() not in ("y", "yes"):
            print("Not written.")
            return 0
    _write_config_backup(target, new)
    print(f"Wrote roles = {roles} to {target}")
    return 0



def _tune_payload(insights, candidate, result=None, applied=False, path=None):
    """The --json shape of `pedacito tune` (insights, candidate, gate, write)."""
    data = {
        "insights": [
            {"category": i.category, "count": i.count,
             "sample_files": list(i.sample_files),
             "suggested_rule": i.suggested_rule} for i in insights],
        "candidate": {
            "candidate_id": candidate.candidate_id,
            "target_path": candidate.target_path,
            "unified_diff": candidate.unified_diff,
            "rationale": candidate.rationale},
        "applied": bool(applied),
    }
    if result is not None:
        data["evaluation"] = {
            "accepted": result.accepted,
            "baseline_pass_rate": result.baseline_pass_rate,
            "candidate_pass_rate": result.candidate_pass_rate,
            "holdout_pass_rate": result.holdout_pass_rate,
            "p_value_or_margin": result.p_value_or_margin,
            "reason": result.reason}
    if path is not None:
        data["written_path"] = Path(path).as_posix()
    return data


def _cmd_tune(args) -> int:
    """`pedacito tune [project] --from-traces [--optimize] [--apply]
    [--tier TIER] [--min-delta FLOAT] [--json]`.

    Offline trace insights plus a dry-run skill diff by default; --optimize
    adds the dev/holdout eval gate (needs the configured model); --apply is
    the explicit consent to write the proposed .md/.txt file. Never mutates
    runtime code. Exit 0 ok, 1 the gate rejected the candidate, 2 usage or
    config error."""
    import json as _json

    from .. import adaptation, skills, trajectories

    if not getattr(args, "from_traces", False):
        print(i18n.t("cli.tune.needs_from_traces"), file=sys.stderr)
        return 2
    root = _root(args)
    tier = str(getattr(args, "tier", "") or "").strip().lower()
    if tier and tier not in skills.SKILL_TIERS:
        print(i18n.t("cli.tune.bad_tier", tier=tier,
                     allowed=", ".join(skills.SKILL_TIERS)), file=sys.stderr)
        return 2
    insights = adaptation.analyze_traces(root)
    target = (f".pedacito/skills/tier_{tier}.md" if tier
              else ".pedacito/skills/tune_rules.md")
    existing = ""
    try:
        existing_path = security.resolve_safe_path(root, target)
        if existing_path.is_file():
            existing = existing_path.read_text(encoding="utf-8")
    except (security.SecurityError, OSError, ValueError):
        existing = ""
    try:
        candidate = adaptation.propose_skill_diff(
            insights, target, existing, root=root, tier=tier)
    except (ValueError, security.SecurityError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    result = None
    if getattr(args, "optimize", False):
        cfg = _config(args)                     # ConfigError -> dispatch (2)
        try:
            from .. import llm as llm_mod
            client = llm_mod.LLMClient(cfg)
            dev_fn, holdout_fn = adaptation.make_eval_functions(
                cfg, client, candidate, root=root)
            result = adaptation.evaluate_candidate(
                candidate, dev_fn, holdout_fn,
                min_delta=float(getattr(args, "min_delta", 0.05)))
        except LLMError as exc:
            print(i18n.t("cli.tune.eval_error", message=str(exc)),
                  file=sys.stderr)
            return 1
        if not result.accepted:
            if getattr(args, "json", False):
                print(_json.dumps(_tune_payload(insights, candidate, result),
                                  indent=2, ensure_ascii=False))
            else:
                print(i18n.t("cli.tune.rejected", reason=result.reason))
                if candidate.unified_diff:
                    print(candidate.unified_diff)
            return 1

    if not getattr(args, "apply", False):
        if getattr(args, "json", False):
            print(_json.dumps(_tune_payload(insights, candidate, result),
                              indent=2, ensure_ascii=False))
        else:
            if not insights:
                print(i18n.t("cli.tune.no_traces",
                             path=trajectories.directory(root).as_posix()))
            else:
                for insight in insights:
                    files = ", ".join(insight.sample_files) or "(no files)"
                    print(f"{insight.category} x{insight.count}  [{files}]")
                print()
                print(candidate.rationale)
                if candidate.unified_diff:
                    print(candidate.unified_diff)
                print(i18n.t("cli.tune.dry_run_note"))
        return 0

    if not candidate.unified_diff.strip():
        print(i18n.t("cli.tune.nothing_to_apply"))
        return 0
    try:
        path = adaptation.apply_candidate(candidate, root)
    except (ValueError, security.SecurityError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(_json.dumps(_tune_payload(insights, candidate, result,
                                        applied=True, path=path),
                          indent=2, ensure_ascii=False))
    else:
        print(i18n.t("cli.tune.written", path=path.as_posix()))
    return 0


def _cmd_scorecard(args) -> int:
    """`pedacito scorecard render FILE`: print the Markdown summary of a
    stratified scorecard.json, fully offline. Exit 0 ok, 2 unreadable or
    invalid card."""
    from .. import scorecard

    if getattr(args, "action", "") != "render":
        print("usage: pedacito scorecard render FILE", file=sys.stderr)
        return 2
    try:
        data = scorecard.load_scorecard(args.file)
    except scorecard.ScorecardError as exc:
        print(i18n.t("cli.scorecard.unreadable", path=str(args.file),
                     error=str(exc)), file=sys.stderr)
        return 2
    print(scorecard.render_scorecard_markdown(data), end="")
    return 0


def _cmd_dataset(args) -> int:
    """Build redacted train/validation JSONL files without network access."""
    from dataclasses import asdict
    from .. import dataset

    filt = dataset.DatasetFilter(
        verified_only=not bool(getattr(args, "include_unverified", False)),
        edit_formats=tuple(getattr(args, "edit_format", []) or ()),
        min_turns=int(getattr(args, "min_turns", 2)),
        max_tokens=int(getattr(args, "max_tokens", 0)),
        dedupe=not bool(getattr(args, "no_dedupe", False)),
        val_ratio=float(getattr(args, "val_ratio", 0.1)),
        seed=int(getattr(args, "seed", 42)))
    try:
        report = dataset.build_dataset(
            [Path(item) for item in (getattr(args, "sources", None) or ["."])],
            Path(args.out), fmt=str(getattr(args, "dataset_format", "chatml")),
            filt=filt)
    except (OSError, ValueError) as exc:
        print(f"dataset: {exc}", file=sys.stderr)
        return 2
    payload = asdict(report)
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        summary = (f"Dataset: {report.kept_count} kept "
                   f"({report.train_count} train, {report.val_count} validation); "
                   f"{report.dropped_unverified} unverified, "
                   f"{report.dropped_duplicate} duplicates, "
                   f"{report.dropped_secret} secret-bearing dropped")
        if report.dropped_other > 0:
            summary += f", {report.dropped_other} other dropped"
        print(summary + ".")
        print(f"  train: {report.train_path}\n  val:   {report.val_path}")
    if report.kept_count == 0:
        print("dataset: warning: no records were kept; train.jsonl and "
              "val.jsonl are empty. Check the source paths, --include-"
              "unverified and the filters.", file=sys.stderr)
    elif report.train_count == 0 or report.val_count == 0:
        empty = "train" if report.train_count == 0 else "validation"
        print(f"dataset: warning: the {empty} split is empty "
              f"({report.train_count} train, {report.val_count} validation); "
              "adjust --val-ratio or add more verified records.",
              file=sys.stderr)
    return 0


def _cmd_train(args) -> int:
    """Plan or run optional-extra fine-tuning with consent and safety gates."""
    from dataclasses import asdict
    from .. import foundry

    try:
        cfg = _light_config(args)
        backend = (getattr(args, "backend", None)
                   or getattr(cfg, "train_backend", "") or "")
        if not backend:
            raise ValueError("choose --backend (or set train_backend in config)")
        plan = foundry.plan_training(
            cfg, backend=backend, base_model=args.base_model,
            dataset_dir=Path(args.dataset_dir),
            output_dir=Path(args.output),
            qlora_r=int(getattr(args, "qlora_r", 16)),
            max_seq_len=int(getattr(args, "max_seq_len", 8192)),
            license_id=str(getattr(args, "license_id", "") or ""))
        result = foundry.run_training(
            plan, confirm=bool(getattr(args, "yes", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            timeout_s=int(getattr(args, "timeout", 14400)))
        payload = {"plan": asdict(plan), "result": result}
    except (ConfigError, OSError, ValueError) as exc:
        print(f"train: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    elif result.get("dry_run"):
        print("Training dry run; no model was downloaded and no process was started.")
        print("  argv: " + " ".join(result.get("argv") or ()))
        print(f"  estimated VRAM: {plan.estimated_vram_gb:.2f} GB; "
              f"available: {plan.available_vram_gb:.2f} GB")
        if plan.available_vram_gb <= 0:
            print("  VRAM unknown; fit was not rejected.")
        for warning in result.get("warnings") or ():
            print(f"  warning: {warning}")
    elif result.get("ok"):
        print("Training completed.")
    else:
        print(result.get("error") or "training failed", file=sys.stderr)
    return 0 if result.get("ok") else (2 if result.get("refused") else 1)


def _format_usd(value: float) -> str:
    """Format a dollar amount without rounding tiny budget caps to $0.00."""
    value = float(value)
    if abs(value) < 0.01:
        text = f"{value:.6f}".rstrip("0")
        whole, _, fraction = text.partition(".")
        if len(fraction) < 2:
            text = f"{whole}.{fraction.ljust(2, '0')}"
        return f"${text}"
    return f"${value:.2f}"


def _cmd_distill(args) -> int:
    """Run a hosted teacher under the configured dollar cap."""
    from dataclasses import asdict
    from .. import foundry

    try:
        cfg = _light_config(args)
        cap = getattr(args, "max_cost", None)
        if cap is None:
            cap = float(getattr(cfg, "distill_max_cost_usd", 5.0))
        dry_run = bool(getattr(args, "dry_run", False))
        teacher = str(getattr(args, "teacher_profile", "") or "").strip()
        if dry_run:
            if not teacher:
                raise ConfigError("teacher profile must not be empty")
            # `foundry.run_distillation(dry_run=True)` is inert and used to
            # skip loading the teacher profile, so a typo in
            # --teacher-profile only surfaced after spending began. Resolve
            # it through the same config layers before reporting the plan.
            configured = getattr(cfg, "profiles", None)
            real_runner = (
                getattr(foundry.run_distillation, "__module__", "")
                == "pedacito.foundry")
            helper_real = (
                getattr(foundry._load_teacher_cfg, "__module__", "")
                == "pedacito.foundry")
            if configured is not None or real_runner or not helper_real:
                import copy
                probe = copy.copy(args)
                try:
                    setattr(probe, "profile", teacher)
                except Exception:
                    from types import SimpleNamespace
                    probe = SimpleNamespace(**{
                        **vars(args), "profile": teacher})
                probe_cfg = _light_config(probe)
                if not isinstance(probe_cfg, Config):
                    # The loader was stubbed (unit test seam): fall back to
                    # foundry's own teacher-profile loader for validation.
                    foundry._load_teacher_cfg(teacher)
        report = foundry.run_distillation(
            _root(args), cfg,
            teacher_profile=str(args.teacher_profile),
            tasks=list(getattr(args, "task", []) or []),
            max_cost_usd=float(cap),
            dry_run=dry_run)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"distill: {exc}", file=sys.stderr)
        return 2
    payload = asdict(report)
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    elif getattr(args, "dry_run", False):
        print(f"Dry run: would distill {report.tasks_total} task(s) with "
              f"teacher {report.teacher_profile!r} "
              f"(max cost {_format_usd(report.budget_cap_usd)}).")
    else:
        print(f"Distilled {report.tasks_verified}/{report.tasks_attempted} "
              f"verified task(s); cost {_format_usd(report.cost_usd)} of "
              f"{_format_usd(report.budget_cap_usd)}.")
        if report.stopped_by_budget:
            print("Stopped at the configured cost cap.")
        for path in report.trajectory_paths:
            print(f"  {path}")
    if (report.stopped_by_budget
            and report.cost_usd > report.budget_cap_usd + 1e-9
            and report.tasks_verified == 0):
        print(f"distill: cost cap overrun: spent "
              f"{_format_usd(report.cost_usd)} against "
              f"{_format_usd(report.budget_cap_usd)} with no verified task; "
              "raise --max-cost before retrying.", file=sys.stderr)
        return 2
    return 0


__all__ = ['_cmd_profile', '_cmd_profile_advise', '_disable_auto_tune_opt_in', '_cmd_models_refresh', '_cmd_models_show', '_cmd_models_pull', '_cmd_models_serve', '_cmd_models_pack', '_cmd_models_recommend', '_cmd_models_update_catalog', '_recommend_vram_gb', '_cmd_image', '_cmd_calibrate', '_calibrate_all', '_profile_base_urls', '_scan_auth', '_ask_vram', '_scan_filter', '_interactive_pick', '_read_config_text', '_write_config_backup', '_scan_cfg', '_scan_calibrate', '_is_hosted_url', '_host_label', '_scan_hosted', '_to_scan_entry', '_cmd_models_scan', '_profiles_empty_note', '_cmd_profiles', '_cmd_profiles_apply', '_cmd_tune', '_cmd_scorecard', '_cmd_dataset', '_cmd_train', '_cmd_distill']

_common.forward_handlers(globals(), __all__)
