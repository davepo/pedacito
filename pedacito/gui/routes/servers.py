"""Servers routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

@get("/api/procs")
def _procs_get(q, body=None):
    from .. import processes
    root = _effective_root()
    return 200, {"ok": True, "processes": processes.list_procs(root)}

@post("/api/procs")
def _procs_post(q, body):
    from .. import processes
    root = _effective_root()
    action = str(body.get("action") or "list").strip().lower()
    if action == "start":
        command = body.get("command") or ""
        with STATE.lock:
            cfg = STATE.cfg
        try:
            rec = processes.start(
                root, command, name=str(body.get("name") or ""), cfg=cfg,
                wait=float(getattr(cfg, "serve_wait", 3.0) or 3.0))
        except (OSError, ValueError) as e:
            return 400, {"ok": False, "detail": str(e)}
        return 200, {"ok": True, "process": rec,
                     "processes": processes.list_procs(root)}
    if action == "stop":
        name = str(body.get("name") or "").strip()
        if not name:
            return 400, {"ok": False, "detail": "Name the process to stop."}
        detail = processes.stop(root, name)
        return 200, {"ok": not detail.startswith("ERROR"), "detail": detail,
                     "processes": processes.list_procs(root)}
    if action == "logs":
        name = str(body.get("name") or "").strip()
        if not name:
            return 400, {"ok": False, "detail": "Name the process for logs."}
        try:
            tail = int(body.get("tail") or 4000)
        except (TypeError, ValueError):
            tail = 4000
        return 200, {"ok": True, "name": name,
                     "logs": processes.logs(root, name, tail=tail)}
    if action == "list":
        return 200, {"ok": True, "processes": processes.list_procs(root)}
    return 400, {"ok": False, "detail": f"unknown procs action {action!r}"}

def _servers_config():
    """The config the server manager should inspect: the open project's live
    config, else the user's global selection (never a hardware probe)."""
    with STATE.lock:
        cfg = STATE.cfg
    return cfg if cfg is not None else STATE.global_config()

def _profile_availability(config, states) -> dict:
    """Profile name -> available|unavailable|offline|unknown.

    Pure bookkeeping over the server states the caller just fetched: this
    adds no probe and never contacts a hosted endpoint. A profile is matched
    to a state by its normalized effective base_url; a hosted (non-local)
    profile is always "unknown", as is a local profile whose URL is not a
    configured server or whose server returned no model list. Only a positive
    answer with a non-empty list that lacks the model becomes "unavailable" --
    the state the GUI disables and the switch guard refuses.
    """
    from .. import servers
    out: dict[str, str] = {}
    if config is None:
        return out
    by_url: dict[str, dict] = {}
    for state in states or []:
        if not isinstance(state, dict):
            continue
        url = servers.normalize_url(str(state.get("base_url") or ""))
        if not url:
            continue
        # Duplicate spellings are already deduped by configured_local_servers;
        # if a caller hands us both, an online row wins over an offline one.
        if url not in by_url or (state.get("online")
                                 and not by_url[url].get("online")):
            by_url[url] = state
    for name, body in (getattr(config, "profiles", None) or {}).items():
        body = body if isinstance(body, dict) else {}
        base = str(body.get("base_url")
                   or getattr(config, "base_url", "") or "")
        if not base or not servers.is_local_url(base):
            out[str(name)] = "unknown"
            continue
        model = str(body.get("model")
                    or getattr(config, "model", "") or "").strip()
        state = by_url.get(servers.normalize_url(base))
        if state is None:
            out[str(name)] = "unknown"
        elif not state.get("online"):
            out[str(name)] = "offline"
        else:
            models = state.get("models")
            if not isinstance(models, (list, tuple, set)):
                models = []
            if not model or not models:
                out[str(name)] = "unknown"
            elif model in [str(m) for m in models]:
                out[str(name)] = "available"
            else:
                out[str(name)] = "unavailable"
    return out

def _reconcile_server_metadata(config, payload: dict) -> None:
    """Propagate authoritative live server labels/recipe/vision metadata into
    cached model cards and the live profile rows.

    Reconciles a legacy contradictory ``modality="image"`` badge only when the
    server metadata proves the model is a text/vision chat model; profiles on
    endpoints without contradicting metadata keep their explicit setting."""
    from .. import imagegen, modelcard
    from .. import servers as servers_mod
    profiles = getattr(config, "profiles", None)
    if not isinstance(profiles, dict):
        return
    by_url: dict[str, dict[str, dict]] = {}
    for state in payload.get("servers") or []:
        if not isinstance(state, dict):
            continue
        base = str(state.get("base_url") or "").strip()
        if not base:
            continue
        mapping = state.get("model_metadata")
        if not isinstance(mapping, dict):
            continue
        bucket = by_url.setdefault(servers_mod.normalize_url(base), {})
        for mid, meta in mapping.items():
            if not isinstance(meta, dict):
                continue
            if meta.get("labels") is None and not meta.get("recipe"):
                continue
            bucket[str(mid)] = meta
    for body in profiles.values():
        if not isinstance(body, dict):
            continue
        base = str(body.get("base_url")
                   or getattr(config, "base_url", "") or "").strip()
        model = str(body.get("model")
                    or getattr(config, "model", "") or "").strip()
        if not base or not model:
            continue
        bucket = by_url.get(servers_mod.normalize_url(base))
        if not bucket:
            continue
        meta = bucket.get(model)
        if meta is None:
            low = model.lower()
            meta = next((v for k, v in bucket.items()
                         if str(k).lower() == low), None)
        if not isinstance(meta, dict):
            continue
        labels = meta.get("labels")
        recipe = meta.get("recipe")
        if labels is None and not recipe:
            continue
        vision = imagegen.labels_support_vision(labels) \
            if labels is not None else None
        from pedacito import isolation as _isolation
        with _isolation.owner_config_change():
            modelcard.save_server_metadata(
                base, model, labels=labels, recipe=recipe, vision=vision)
        if labels is not None:
            body["labels"] = labels
        if recipe:
            body["recipe"] = recipe
        if vision is not None:
            body["vision"] = bool(vision)
        meta_mod = imagegen.metadata_modality(labels=labels, recipe=recipe)
        if str(body.get("modality") or "").strip().lower() == "image" \
                and meta_mod == "text":
            body["modality"] = "text"


def _server_payload(config, memory=None, fresh_memory=False) -> dict:
    from .. import profiler
    from .. import servers
    # snapshot() is a superset of get_hardware_memory(): same RAM/VRAM shape,
    # plus nvidia-smi / vm_stat / winapi numbers and a source per number.
    # That is what fills the NVIDIA and macOS/Windows live telemetry bar.
    if fresh_memory:
        # Post-action telemetry (load/unload/pin): the burst memo may still
        # hold the pre-action reading, so drop it and measure again.
        profiler.clear_snapshot_cache()
    snap = (memory if memory is not None
            else profiler.snapshot(use_cache=not fresh_memory))
    # Without a selection the discovery API enumerates every profile for
    # legacy callers. Passive GUI refreshes must never opt into that fallback.
    poll_config = config
    if (getattr(config, "profiles", None)
            and not any(str(getattr(config, key, "") or "").strip()
                        for key in ("active_profile", "default_profile"))):
        poll_config = {"auto_evict_servers": getattr(config, "auto_evict_servers", True)}
    out = servers.server_summary(poll_config, memory=snap)
    try:
        _reconcile_server_metadata(config, out)
    except Exception:
        pass
    out["memory"] = snap
    out["hardware"] = snap
    out["vram"] = snap["vram"]
    out["ram"] = snap["ram"]
    out["badge"] = out.get("hardware_label") or servers.memory_badge(snap)
    out["hardware_label"] = servers.hardware_label(
        snap, out.get("servers") or [])
    # Every server's resident models in one list (deduped, probe order), so
    # the top-level field is a list, never null, once servers are probed.
    loaded_all: list[str] = []
    for state in out.get("servers") or []:
        for name in (state.get("all_models_loaded") or []
                     if isinstance(state, dict) else []):
            if name not in loaded_all:
                loaded_all.append(str(name))
    out["all_models_loaded"] = loaded_all
    out["remote_hardware_unknown"] = (
        out["hardware_label"] != servers.memory_badge(snap))
    out["snapshot"] = snap
    # Availability rides this existing poll: no extra interval, no extra
    # network call, and hosted endpoints are classified before any matching.
    availability = _profile_availability(config, out.get("servers") or [])
    out["profile_availability"] = availability
    with STATE.lock:
        STATE.profile_availability = dict(availability)
    return out

@get("/api/servers")
def _servers_get(q, body=None):
    """Live VRAM/RAM plus the selected local server's online state and
    resident model(s). Never errors when a server is asleep."""
    try:
        return 200, _server_payload(_servers_config())
    except Exception as e:
        from .. import profiler
        return 200, {"ok": False, "detail": f"{type(e).__name__}: {e}",
                     "memory": profiler.snapshot(),
                     "servers": [], "all_models_loaded": []}

@get("/api/hardware")
def _hardware_get(q, body=None):
    """Live RAM/VRAM only: a fresh profiler snapshot, no server probes.

    The topbar chip polls this every few seconds, so it must never contact a
    model server -- a sleeping or loading one would stall the numbers behind
    sequential HTTP probes. `use_cache=False` bypasses the snapshot TTL memo
    so each answer reflects the memory right now."""
    from .. import profiler, servers
    snap = profiler.snapshot(use_cache=False)
    return 200, {"ok": True, "memory": snap, "hardware": snap,
                 "vram": snap["vram"], "ram": snap["ram"],
                 "badge": servers.memory_badge(snap)}

def _server_target(body):
    return (body.get("server") or body.get("name")
            or body.get("profile") or body.get("base_url") or "")

@post("/api/servers/load")
def _servers_load(q, body):
    """Load a model on one configured local server and return fresh
    hardware + server telemetry."""
    from .. import servers
    config = _servers_config()
    target = _server_target(body)
    model = str(body.get("model") or "").strip()
    evict_others = bool(body.get("evict_others", True))
    kind = str(body.get("kind") or "").strip()
    result = servers.load_server_model(
        target, model, config, evict_others=evict_others, kind=kind)
    payload = _server_payload(config, fresh_memory=True)
    payload.update(result)
    return (200 if result.get("ok") else 502), payload

@post("/api/servers/unload")
def _servers_unload(q, body):
    """Unload a model (or every resident model) from one server, or from all
    local servers when no target is named. Returns updated telemetry."""
    from .. import servers
    config = _servers_config()
    target = _server_target(body)
    model = str(body.get("model") or "").strip()
    kind = str(body.get("kind") or "").strip()
    if target:
        result = servers.unload_server_model(target, model, config, kind=kind)
        results = [result]
    else:
        results = servers.unload_all_local_servers(config)
        result = {"ok": all(r.get("ok") for r in results),
                  "action": "unload", "server": "all",
                  "detail": f"{sum(1 for r in results if r.get('ok'))} of "
                            f"{len(results)} server(s) acknowledged"}
    payload = _server_payload(config, fresh_memory=True)
    payload.update(result)
    payload["results"] = results
    return (200 if result.get("ok") or not results else 502), payload

@post("/api/servers/pin")
def _servers_pin(q, body):
    """Pin or unpin a loaded Lemonade model and return fresh telemetry."""
    from .. import servers
    config = _servers_config()
    target = _server_target(body)
    model = str(body.get("model") or "").strip()
    pinned = bool(body.get("pinned", True))
    kind = str(body.get("kind") or "").strip()
    result = servers.pin_server_model(target, model, pinned, config, kind=kind)
    payload = _server_payload(config, fresh_memory=True)
    payload.update(result)
    return (200 if result.get("ok") else 502), payload

@post("/api/servers/auto-evict")
def _servers_auto_evict(q, body):
    """Toggle the auto-unload-other-servers handshake and apply it live."""
    enabled = bool(body.get("enabled", body.get("auto_evict_servers", True)))
    with STATE.lock:
        cfg = STATE.cfg
        if cfg is not None:
            cfg.auto_evict_servers = enabled
    try:
        settings_api.apply_changes("user", None,
                                   {"auto_evict_servers": enabled}, [])
    except ConfigError:
        pass
    return 200, {"ok": True, "auto_evict_servers": enabled}

