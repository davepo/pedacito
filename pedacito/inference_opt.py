"""Inference optimization: speculative decoding, prefix-affinity routing and a
hardware-aware server flag advisor (WP-7003).

Three opt-in helpers, all offline-friendly and best-effort:

* :func:`check_speculative_fit` -- decide whether a draft model fits beside the
  target in VRAM and produce the runtime's draft-model flag.
* :func:`record_speculative_acceptance` -- fold ``draft_n`` / ``draft_n_accepted``
  from llama.cpp timings into an acceptance rate and a typed telemetry event.
* :func:`select_prefix_affinity_server` -- pick the warm local server already
  holding the best-matching prompt prefix.
* :func:`advise_server_flags` -- recommend ``-ngl``, ``--n-cpu-moe``, ``-ctk`` /
  ``-ctv`` and ``-fa`` from measured VRAM/RAM and the model size, abstaining
  with a clear note when VRAM is unknown.
* :func:`server_flag_advice` -- pure review of an explicit flag list (CPU
  offload, missing ``-fa`` / KV quant, tiny ``num_ctx``); no probing.

None of this starts or restarts a server, and every knob is off by default so
default behavior and cold-import latency are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import kvcache

GIB = 1024 ** 3

# Draft-model flag spellings per runtime (the documented ``--model-draft`` /
# MLX-LM / vLLM forms the spec names).
_SPEC_FLAGS = {
    "llamacpp": ("--model-draft",),
    "llama.cpp": ("--model-draft",),
    "mlx": ("--draft-model",),
    "mlx-lm": ("--draft-model",),
    "vllm": ("--speculative-model",),
}

_LOCAL_MOE_PROVIDERS = ("strata", "avalon", "local-moe", "local_moe", "localmoe")


@dataclass(frozen=True)
class SpeculativeFit:
    """Whether a draft model fits beside the target, and the flags to use."""

    fits: bool
    target_model: str
    draft_model: str
    target_vram_gb: float
    draft_vram_gb: float
    kv_vram_gb: float
    available_vram_gb: float
    runtime: str
    recommended_flags: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class ServerFlagAdvice:
    """Hardware-aware llama.cpp server flag recommendation."""

    runtime: str
    flags: tuple[str, ...]
    notes: tuple[str, ...]
    estimated_vram_gb: float
    available_vram_gb: float


# ------------------------------------------------------------------ helpers --

def _snapshot() -> dict:
    """A live hardware snapshot, or ``{}`` when profiling is unavailable."""
    try:
        from . import profiler
        return profiler.snapshot()
    except Exception:
        return {}


def _float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _targets_remote_server(cfg) -> bool:
    """True when the configured endpoint runs on another machine.

    The local hardware probe only describes THIS host, so a LAN/Tailscale
    endpoint counts as remote even though it is "local" to the user: configure
    ``vram_gb`` to describe the machine that actually serves the model.
    """
    base_url = str(getattr(cfg, "base_url", "") or "").strip()
    if not base_url:
        return False
    try:
        from .config.endpoints import _LOCAL_HOSTS, _hostname
        host = _hostname(base_url)
        return not (host in _LOCAL_HOSTS or host.endswith(".local"))
    except Exception:  # pragma: no cover - defensive
        return False


def _vram_available(snap: dict | None,
                    cfg=None) -> tuple[float, float]:
    """(total_gb, free_gb) from a snapshot's ``vram``/flat keys.

    The hardware probe only describes the machine running pedacito. When the
    profile targets a remote/LAN model server (or no probe is available), the
    configured ``cfg.vram_gb`` describes the server that actually holds the
    model, so it is used instead of guessing from the local GPU.
    """
    snap = snap or {}
    vram = snap.get("vram") or {}
    total = _float(snap.get("vram_total_gb"), _float(vram.get("total_gb")))
    used = _float(snap.get("vram_used_gb"), _float(vram.get("used_gb")))
    free = _float(vram.get("free_gb"))
    if free <= 0 and total > 0:
        free = max(0.0, total - used)
    configured = _float(getattr(cfg, "vram_gb", 0)) if cfg is not None else 0.0
    if configured > 0 and (total <= 0 or not snap
                           or _targets_remote_server(cfg)):
        return configured, configured
    return total, free


def _quant_bytes_per_param(cfg) -> float:
    from . import profiler
    return profiler.quant_bytes_per_param(
        str(getattr(cfg, "model_quant", "") or ""))


def _params_from_name(name: str) -> tuple[float, float, bool]:
    from . import profiler
    return profiler._parse_params_from_name(name)


def total_active_params(cfg) -> tuple[float, float, bool]:
    """``(total_b, active_b, is_moe)`` via ``tiers.model_param_counts``.

    MoE ``total`` weights drive VRAM / offload / training math; ``active``
    per-token experts drive runtime loop behavior. Dense models report
    ``active == total``.
    """
    try:
        from . import tiers
        return tiers.model_param_counts(cfg)
    except Exception:
        total, active, is_moe = _params_from_name(
            str(getattr(cfg, "model", "") or ""))
        if total <= 0:
            total = _float(getattr(cfg, "model_params_b", 0))
        if active <= 0 and not is_moe:
            active = total
        return total, active, is_moe


def _model_size_gb(cfg, *, model_name: str = "") -> float:
    """The model's weight residency in GiB, from the best evidence available.

    Uses the MoE TOTAL weights (not the active experts) for VRAM/offload math:
    prefers the server-reported file size, then an explicit parameter count,
    then the total parameter count parsed from the model id. Returns 0.0 when
    nothing is known.
    """
    size_bytes = int(getattr(cfg, "model_size_bytes", 0) or 0)
    if size_bytes > 0:
        return size_bytes / GIB
    params_b = _float(getattr(cfg, "model_params_b", 0))
    if params_b <= 0:
        params_b = total_active_params(cfg)[0]
    if params_b <= 0 and model_name:
        total, _active, _moe = _params_from_name(model_name)
        params_b = total
    if params_b <= 0:
        return 0.0
    return params_b * _quant_bytes_per_param(cfg)


def _draft_size_gb(cfg, draft_model: str) -> float:
    """Estimate the draft model's weight residency strictly from its model id."""
    if not draft_model:
        return 0.0
    total, _active, _moe = _params_from_name(draft_model)
    if total <= 0:
        return 0.0
    return total * _quant_bytes_per_param(cfg)


def _kv_cache_gb(cfg) -> float:
    """The KV-cache residency for the configured context window, in GiB."""
    bytes_per_token = kvcache.kv_bytes_per_token(
        kv_cache_bytes_per_token=int(getattr(cfg, "kv_cache_bytes_per_token", 0)
                                      or 0),
        model_size_bytes=int(getattr(cfg, "model_size_bytes", 0) or 0),
        n_layers=int(getattr(cfg, "model_layers", 0) or 0),
        n_kv_heads=int(getattr(cfg, "model_kv_heads", 0) or 0),
        head_dim=int(getattr(cfg, "model_head_dim", 0) or 0),
        k_cache_quant=str(getattr(cfg, "k_cache_quant", "") or ""),
        v_cache_quant=str(getattr(cfg, "v_cache_quant", "") or ""))
    context = int(getattr(cfg, "context_tokens", 0) or 0)
    if bytes_per_token <= 0 or context <= 0:
        return 0.0
    return bytes_per_token * context / GIB


def _is_moe(cfg) -> bool:
    arch = str(getattr(cfg, "model_arch", "") or "").lower()
    provider = str(getattr(cfg, "provider", "") or "").lower()
    if arch in ("moe", "mixture-of-experts"):
        return True
    if provider in _LOCAL_MOE_PROVIDERS:
        return True
    total, active, is_moe = total_active_params(cfg)
    return is_moe or (total > 0 and active > 0 and active < total)


def _spec_flags(runtime: str, draft_model: str) -> tuple[str, ...]:
    key = str(runtime or "").strip().lower()
    lead = _SPEC_FLAGS.get(key, ("--model-draft",))
    return tuple(lead) + (str(draft_model or ""),)


# ------------------------------------------------------------ public helpers --

def check_speculative_fit(cfg, *, draft_model: str,
                          runtime: str = "llamacpp",
                          snapshot: dict | None = None) -> SpeculativeFit:
    """Whether a draft model fits beside the target model in VRAM.

    Sizes the target from the config's model file size (or parameter count),
    the draft from its model id, and the KV cache from the shared
    :func:`kvcache.kv_bytes_per_token` model, then compares the sum against the
    free VRAM reported by :func:`profiler.snapshot`. When VRAM is unknown the
    fit is reported as ``False`` with a reason saying so, so speculative
    decoding is never enabled blind.
    """
    snap = snapshot if snapshot is not None else _snapshot()
    total, free = _vram_available(snap, cfg)
    target_model = str(getattr(cfg, "model", "") or "")
    draft_model = str(draft_model or "").strip()
    target_gb = _model_size_gb(cfg, model_name=target_model)
    draft_gb = _draft_size_gb(cfg, draft_model)
    kv_gb = _kv_cache_gb(cfg)
    required = target_gb + draft_gb + kv_gb
    flags = _spec_flags(runtime, draft_model)
    if not draft_model:
        return SpeculativeFit(
            fits=False, target_model=target_model, draft_model="",
            target_vram_gb=round(target_gb, 2), draft_vram_gb=0.0,
            kv_vram_gb=round(kv_gb, 2), available_vram_gb=round(free, 2),
            runtime=runtime, recommended_flags=(),
            reason="no draft model configured; speculative decoding is off")
    if total <= 0:
        return SpeculativeFit(
            fits=False, target_model=target_model, draft_model=draft_model,
            target_vram_gb=round(target_gb, 2), draft_vram_gb=round(draft_gb, 2),
            kv_vram_gb=round(kv_gb, 2), available_vram_gb=0.0,
            runtime=runtime, recommended_flags=flags,
            reason="VRAM size is unknown; refusing to enable speculative "
                   "decoding blind")
    fits = required <= free
    if fits:
        reason = (f"target + draft + KV cache (~{required:.1f} GB) fits in "
                  f"{free:.1f} GB free VRAM")
    else:
        reason = (f"target + draft + KV cache (~{required:.1f} GB) exceeds "
                  f"{free:.1f} GB free VRAM")
    return SpeculativeFit(
        fits=fits, target_model=target_model, draft_model=draft_model,
        target_vram_gb=round(target_gb, 2), draft_vram_gb=round(draft_gb, 2),
        kv_vram_gb=round(kv_gb, 2), available_vram_gb=round(free, 2),
        runtime=runtime, recommended_flags=flags, reason=reason)


def record_speculative_acceptance(accepted: int, drafted: int, *,
                                  event_bus=None) -> float:
    """Record one speculative-decoding acceptance sample; return the rate.

    ``event_bus``, when given, is called as ``event_bus(kind, **fields)`` with
    ``kind="speculative_telemetry"`` and the accepted/drafted/rate fields. The
    call is best-effort: an event sink that raises is ignored and the rate is
    still returned.
    """
    accepted = max(0, int(accepted or 0))
    drafted = max(0, int(drafted or 0))
    rate = round(accepted / drafted, 4) if drafted > 0 else 0.0
    if event_bus is not None:
        try:
            event_bus("speculative_telemetry", accepted=accepted,
                      drafted=drafted, rate=rate)
        except Exception:
            pass
    return rate


def select_prefix_affinity_server(servers: list[dict], *, prefix_sha: str,
                                  model_id: str) -> dict | None:
    """The warm local server holding the best-matching prompt prefix.

    Walks `servers` (state rows from :func:`servers.list_server_states` or the
    configured-server list) and returns the first whose resident model set
    covers `model_id` *and* whose cached-prefix set (``prefix_hashes`` /
    ``cached_prefixes`` / ``prefix_sha256``) contains `prefix_sha`. An empty
    `model_id` skips the model check; an empty `prefix_sha` matches nothing.
    Returns ``None`` when no server holds the prefix.
    """
    sha = str(prefix_sha or "").strip().lower()
    if not sha:
        return None
    model = str(model_id or "").strip()
    for server in servers or []:
        if not isinstance(server, dict):
            continue
        if model:
            resident = {
                str(m)
                for m in (
                    server.get("loaded_models")
                    or server.get("resident_models")
                    or server.get("models")
                    or []
                )
                if m
            }
            loaded_single = str(server.get("loaded_model") or "").strip()
            if loaded_single:
                resident.add(loaded_single)
            own = str(server.get("model_id") or server.get("model") or "").strip()
            if (resident or own) and (model not in resident and own != model):
                continue
        cached = server.get("prefix_hashes") or server.get("cached_prefixes")
        if isinstance(cached, str):
            cached = [cached]
        cached = {str(c).strip().lower() for c in (cached or []) if c}
        direct = str(server.get("prefix_sha256") or server.get("prefix_sha")
                     or "").strip().lower()
        if sha in cached or direct == sha:
            return server
    return None


def advise_server_flags(cfg, *, runtime: str = "llamacpp",
                        snapshot: dict | None = None) -> ServerFlagAdvice:
    """Recommend llama.cpp server flags from measured hardware and model size.

    Produces ``-ngl`` (layer offload), ``-ctk`` / ``-ctv`` (KV quantization),
    ``-fa`` (flash attention) and, for a tiered MoE, ``--n-cpu-moe``. When the
    VRAM size is unknown the advisor abstains: it returns an empty ``flags``
    tuple and a note explaining why, never a guess.
    """
    snap = snapshot if snapshot is not None else _snapshot()
    total, free = _vram_available(snap, cfg)
    model_gb = _model_size_gb(cfg,
                              model_name=str(getattr(cfg, "model", "") or ""))
    kv_gb = _kv_cache_gb(cfg)
    estimated = model_gb + kv_gb
    flags: list[str] = []
    notes: list[str] = []

    if total <= 0:
        notes.append(
            "VRAM size is unknown (no DRM sysfs, NVIDIA, macOS or Windows "
            "reader reported a total); cannot recommend -ngl / -fa. "
            "Set vram_gb in the config for a manual estimate.")
        return ServerFlagAdvice(
            runtime=runtime, flags=(), notes=tuple(notes),
            estimated_vram_gb=round(estimated, 2),
            available_vram_gb=round(free, 2))

    kq = str(getattr(cfg, "k_cache_quant", "") or "") or "q8_0"
    vq = str(getattr(cfg, "v_cache_quant", "") or "") or "q8_0"
    flags.append(f"-ctk {kq}")
    flags.append(f"-ctv {vq}")

    fits = estimated <= free
    if fits:
        flags.append("-ngl 999")
        flags.append("-fa")
        notes.append(
            f"Model + KV cache (~{estimated:.1f} GB) fits in {free:.1f} GB "
            "free VRAM: offload every layer and enable flash attention.")
    elif model_gb <= free:
        flags.append("-ngl 999")
        notes.append(
            f"Weights (~{model_gb:.1f} GB) fit in {free:.1f} GB free VRAM, "
            f"but the KV cache (~{kv_gb:.1f} GB) does not: lower "
            "context_tokens or use a smaller KV quantization.")
    else:
        flags.append("-ngl 0")
        notes.append(
            f"Weights (~{model_gb:.1f} GB) exceed {free:.1f} GB free VRAM: "
            "run on CPU (-ngl 0) or free VRAM before loading.")

    if _is_moe(cfg):
        flags.append("--n-cpu-moe 2")
        notes.append(
            "Tiered MoE: --n-cpu-moe 2 keeps most experts in CPU RAM so the "
            "active experts stay VRAM-resident.")

    return ServerFlagAdvice(
        runtime=runtime, flags=tuple(flags), notes=tuple(notes),
        estimated_vram_gb=round(estimated, 2), available_vram_gb=round(free, 2))


def server_flag_advice(*, vram_gb: float = 0.0, model_gb: float = 0.0,
                       kv_gb: float = 0.0, context_tokens: int = 0,
                       flags: tuple | list = (),
                       runtime: str = "llamacpp") -> ServerFlagAdvice:
    """Pure review of a server's flag list -- no hardware probe, no cfg reads.

    The caller supplies the numbers (VRAM, weight/KV footprint, configured
    window) and the server's current ``flags``; the returned ``flags`` are the
    suggested additions/corrections and ``notes`` explain each. Calls out CPU
    offload when the footprint exceeds VRAM, missing ``-fa`` / KV-quantization
    flags, and a ``num_ctx`` too small for the configured window. With
    ``vram_gb`` unset the memory verdict abstains but the flag review stands.
    """
    current = [str(f).strip() for f in (flags or []) if str(f).strip()]
    have = {f.split()[0].lower() for f in current}
    vram = max(0.0, float(vram_gb or 0))
    estimated = max(0.0, float(model_gb or 0)) + max(0.0, float(kv_gb or 0))
    suggested: list[str] = []
    notes: list[str] = []

    ngl = next((f for f in current if f.split()[0] == "-ngl"), "")
    ngl_val = ngl.split()[1] if len(ngl.split()) > 1 else ""
    if vram > 0 and estimated > vram:
        if ngl_val != "0":
            suggested.append("-ngl 0")
        notes.append(
            f"Model + KV cache (~{estimated:.1f} GB) exceed {vram:.1f} GB "
            "VRAM: offload to CPU (-ngl 0), lower context_tokens, or use a "
            "smaller KV quantization.")
    elif vram > 0 and "-ngl" not in have:
        suggested.append("-ngl 999")
        notes.append(
            f"Model + KV cache (~{estimated:.1f} GB) fit in {vram:.1f} GB "
            "VRAM: offload every layer (-ngl 999).")

    if "-fa" not in have:
        suggested.append("-fa")
        notes.append(
            "Flash attention (-fa) is missing: it cuts KV-cache memory and "
            "speeds up prefill.")
    if "-ctk" not in have and "-ctv" not in have:
        suggested.extend(["-ctk q8_0", "-ctv q8_0"])
        notes.append(
            "KV-cache quantization (-ctk/-ctv) is missing: q8_0 roughly "
            "halves the cache with negligible quality loss.")

    ctx = int(context_tokens or 0)
    num_ctx = 0
    for f in current:
        parts = f.split()
        if parts[0] in ("-c", "--ctx-size", "--num-ctx") and len(parts) > 1:
            try:
                num_ctx = int(parts[1])
            except ValueError:
                pass
    if ctx > 0 and 0 < num_ctx < ctx:
        suggested.append(f"-c {ctx}")
        notes.append(
            f"num_ctx ({num_ctx:,}) is below the configured window "
            f"({ctx:,}): the server will truncate prompts; raise -c.")
    elif 0 < num_ctx < 4096:
        notes.append(
            f"num_ctx ({num_ctx:,}) is tiny for a coding agent; raise -c to "
            "at least 8192 or the map and task preamble will not fit.")

    return ServerFlagAdvice(
        runtime=runtime, flags=tuple(suggested), notes=tuple(notes),
        estimated_vram_gb=round(estimated, 2), available_vram_gb=round(vram, 2))


__all__ = [
    "SpeculativeFit", "ServerFlagAdvice", "check_speculative_fit",
    "record_speculative_acceptance", "select_prefix_affinity_server",
    "advise_server_flags", "server_flag_advice", "total_active_params",
]
