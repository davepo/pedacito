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
* :func:`compatibility_fingerprint` / :func:`compatibility_diagnostics` /
  :func:`recommendation_status` -- the WP-9317 P1 versioned compatibility
  fingerprint (model, quantization, endpoint/runtime, template, reasoning
  parser, KV/cache headroom, context), each dimension with ``measured`` /
  ``estimated`` / ``unavailable`` provenance, and the negative-control gate
  that invalidates a saved recommendation when the model or template behind
  the same endpoint changes. Pure data: probes are inputs, never started here.

None of this starts or restarts a server, and every knob is off by default so
default behavior and cold-import latency are unchanged.
"""

from __future__ import annotations

import hashlib
import json
import math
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


# ------------------------------------------------------ inference telemetry --

_TELEMETRY_FIELDS = (
    "load_ms", "queue_ms", "prefill_ms", "generation_ms", "swaps",
    "cache_reuse", "peak_memory_mb", "lan_ms", "energy_wh", "energy_source",
)

_CANONICAL_KINDS = {
    "llama.cpp": "llama.cpp",
    "llamacpp": "llama.cpp",
    "llama_cpp": "llama.cpp",
    "llama-cpp": "llama.cpp",
    "llama-server": "llama.cpp",
    "llama_server": "llama.cpp",
    "llama": "llama.cpp",
    "ollama": "ollama",
    "lm_studio": "lm_studio",
    "lmstudio": "lm_studio",
    "lm-studio": "lm_studio",
    "lm studio": "lm_studio",
    "lemonade": "lemonade",
    "lemond": "lemonade",
    "mlx_lm": "mlx_lm",
    "mlx-lm": "mlx_lm",
    "mlxlm": "mlx_lm",
    "mlx": "mlx_lm",
    "vllm": "vllm",
    "sglang": "sglang",
    "sgl": "sglang",
    "openai_compat": "openai_compat",
    "openai-compat": "openai_compat",
    "openai_compatible": "openai_compat",
    "openai-compatible": "openai_compat",
    "openai": "openai_compat",
    "custom": "openai_compat",
    "local": "openai_compat",
    "": "openai_compat",
}

# Conservative capability defaults. These describe what a runtime can support;
# probing never enables an option on its own (see `probe_server_capabilities`).
_RUNTIME_CAPABILITIES = {
    "llama.cpp": {"grammar": True, "prompt_lookup": True, "speculative": True},
    "ollama": {"grammar": True, "prompt_lookup": False, "speculative": False},
    "lm_studio": {"grammar": True, "prompt_lookup": False, "speculative": False},
    "lemonade": {"grammar": True, "prompt_lookup": False, "speculative": False},
    "mlx_lm": {"grammar": False, "prompt_lookup": False, "speculative": True},
    "vllm": {"grammar": True, "prompt_lookup": False, "speculative": True},
    "sglang": {"grammar": True, "prompt_lookup": False, "speculative": True},
    "openai_compat": {
        "grammar": False, "prompt_lookup": False, "speculative": False,
    },
}

_CAPABILITY_KEYS = ("grammar", "prompt_lookup", "speculative")

_CAPABILITY_ALIASES = {
    "grammar": (
        "grammar", "grammars", "supports_grammar", "grammar_supported",
        "json_grammar", "constrained_grammar", "structured_output",
        "response_format",
    ),
    "prompt_lookup": (
        "prompt_lookup", "prompt_lookup_num_tokens", "supports_prompt_lookup",
        "prompt_lookup_supported", "lookup_decoding", "ngram_speculative",
    ),
    "speculative": (
        "speculative", "speculative_decoding", "supports_speculative",
        "speculative_supported", "draft_model", "draft_model_supported",
    ),
}


def _canonical_server_kind(server_kind: str) -> str:
    raw = str(server_kind or "").strip().lower()
    if raw in _CANONICAL_KINDS:
        return _CANONICAL_KINDS[raw]
    normalized = raw.replace(" ", "_")
    return _CANONICAL_KINDS.get(normalized, "openai_compat")


def runtime_fingerprint(server_kind: str, *, model: str = "",
                        template: str = "", version: str = "",
                        endpoint: str = "") -> dict:
    """Stable identity fingerprint for a local inference runtime.

    Covers llama.cpp, ollama, LM Studio, Lemonade, MLX-LM, vLLM, SGLang and the
    generic OpenAI-compatible fallback. The returned dict carries the
    normalized runtime kind and inputs plus a deterministic SHA-256 digest
    over all of them; changing model, chat template, runtime version or
    endpoint changes the digest.
    """
    canonical_kind = _canonical_server_kind(server_kind)
    model_text = str(model or "").strip()
    template_text = str(template or "")
    version_text = str(version or "").strip()
    endpoint_text = str(endpoint or "").strip().rstrip("/")
    payload = {
        "server_kind": canonical_kind,
        "model": model_text,
        "template": template_text,
        "version": version_text,
        "endpoint": endpoint_text,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=True)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return {
        **payload,
        "kind": canonical_kind,
        "runtime": canonical_kind,
        "fingerprint": digest,
    }


def _probe_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if value == 0:
            return False
        return True
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on", "supported", "available",
                    "enabled"):
            return True
        if text in ("0", "false", "no", "off", "unsupported",
                    "unavailable", "disabled", "none", "unknown"):
            return False
    if isinstance(value, dict):
        for key in ("supported", "enabled", "available", "ok"):
            if key in value:
                parsed = _probe_bool(value.get(key))
                if parsed is not None:
                    return parsed
    return None


def _probe_sources(probe_response) -> list[dict]:
    sources: list[dict] = []
    if isinstance(probe_response, dict):
        sources.append(probe_response)
        for key in ("capabilities", "features", "support", "supported",
                    "result", "data", "detail"):
            value = probe_response.get(key)
            if isinstance(value, dict):
                sources.append(value)
    elif hasattr(probe_response, "__dict__"):
        sources.append(vars(probe_response))
    return sources


def _probe_error_text(probe_response) -> str:
    if isinstance(probe_response, str):
        return probe_response.lower()
    if not isinstance(probe_response, dict):
        return ""
    parts: list[str] = []
    for key in ("error", "detail", "message", "reason", "response_text",
                "body"):
        value = probe_response.get(key)
        if value is not None and not isinstance(value, (dict, list)):
            parts.append(str(value))
    status = probe_response.get("status_code")
    if status in (400, 404, 405, 422, 500, 501):
        parts.append(str(status))
    return " ".join(parts).lower()


def _probe_explicit(probe_response, capability: str) -> bool | None:
    aliases = _CAPABILITY_ALIASES[capability]
    for source in _probe_sources(probe_response):
        for alias in aliases:
            if alias in source:
                parsed = _probe_bool(source.get(alias))
                if parsed is not None:
                    return parsed
        # A capabilities/features list may name supported features directly.
        for key in ("capabilities", "features"):
            items = source.get(key)
            if isinstance(items, (list, tuple)):
                names = {str(item).strip().lower() for item in items
                         if isinstance(item, (str, int, float))}
                if any(alias in names for alias in aliases):
                    return True
    return None


def probe_server_capabilities(server_kind: str, *, probe_response=None) -> dict:
    """Report supported ``grammar``, ``prompt_lookup`` and ``speculative``.

    ``probe_response`` may be a captured server response/error or an explicit
    capability map. Runtime defaults are conservative, explicit probe signals
    override them, and an error naming a rejected option marks that capability
    unsupported. Probing only reports support: no option is enabled by default
    (``enabled`` is always all ``False`` and ``options`` is empty).
    """
    canonical_kind = _canonical_server_kind(server_kind)
    defaults = dict(_RUNTIME_CAPABILITIES.get(
        canonical_kind, _RUNTIME_CAPABILITIES["openai_compat"]))
    supported: dict[str, bool] = {}
    source = "probe_response" if probe_response is not None else "runtime_default"
    error_text = _probe_error_text(probe_response).lower()
    negative_words = (
        "unsupported", "not supported", "not implemented", "unknown",
        "unrecognized", "unexpected", "invalid", "rejected", "does not support",
        "not available", "failed", "400", "422",
    )
    for capability in _CAPABILITY_KEYS:
        value = defaults.get(capability, False)
        explicit = _probe_explicit(probe_response, capability)
        if explicit is not None:
            value = explicit
        elif error_text and any(alias in error_text
                                for alias in _CAPABILITY_ALIASES[capability]) \
                and any(word in error_text for word in negative_words):
            value = False
        supported[capability] = bool(value)
    enabled = {capability: False for capability in _CAPABILITY_KEYS}
    details = {
        capability: {
            "supported": supported[capability],
            "enabled": False,
            "source": source,
        }
        for capability in _CAPABILITY_KEYS
    }
    return {
        "server_kind": canonical_kind,
        "kind": canonical_kind,
        "runtime": canonical_kind,
        **supported,
        **{f"{name}_supported": supported[name] for name in _CAPABILITY_KEYS},
        **{f"{name}_enabled": False for name in _CAPABILITY_KEYS},
        "supported": dict(supported),
        "enabled": enabled,
        "capabilities": details,
        "options": {},
        "default_enabled": False,
        "probed": probe_response is not None,
        "source": source,
    }


# ------------------------------------------- WP-9317 P1: compatibility fingerprint
# A *versioned* compatibility fingerprint and data-only diagnostics on top of
# the runtime identity above. Where ``runtime_fingerprint`` answers "which
# runtime artifact is this?", the compatibility fingerprint answers "is the
# evidence behind a past recommendation still the evidence it was made
# from?". It covers seven dimensions -- model, quantization, endpoint/runtime,
# template, reasoning parser, KV/cache headroom, context -- and every
# dimension carries a provenance status: ``measured`` (observed from a live
# server or probe), ``estimated`` (derived from configuration or heuristics)
# or ``unavailable`` (unknown). Everything here is pure data: no rendering,
# no file writes, no network -- every probe is an input, never started here.

COMPAT_VERSION = 2

# The provenance statuses of a fingerprint dimension.
MEASURED = "measured"
ESTIMATED = "estimated"
UNAVAILABLE = "unavailable"

# The fingerprint dimensions, in canonical order. WP-9503 03a adds explicit
# weight/file identity, server build and hardware dimensions beside the
# original model/quantization/template/endpoint/reasoning/KV/context set, so
# a saved capability profile is invalidated when any of those change behind
# the same endpoint.
COMPAT_DIMENSIONS = (
    "model",
    "weights",
    "quantization",
    "template",
    "endpoint_runtime",
    "server_build",
    "hardware",
    "reasoning_parser",
    "kv_cache_headroom",
    "context",
    "lora_adapter",
)

# The dimensions a capability profile must be able to compare; used by the
# conservative fallback to name missing evidence instead of guessing.
REQUIRED_COMPAT_DIMENSIONS = (
    "weights",
    "quantization",
    "template",
    "server_build",
    "hardware",
    "context",
)


def _compat_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _compat_field(value, status: str, provenance: str) -> dict:
    """One fingerprint dimension: value + provenance status + source note."""
    return {"value": value, "status": status, "provenance": provenance}


def _compat_has_value(value) -> bool:
    """Whether a dimension value carries evidence ("" / 0 / {} / None do not)."""
    if value is None:
        return False
    if isinstance(value, (str, list, dict)) and not value:
        return False
    if isinstance(value, (int, float)) and not value:
        return False
    return True


def _compat_normalize_endpoint(base_url) -> str:
    """The normalized server root of an endpoint ("" when unknown), so the
    same server spelled ``localhost`` / ``127.0.0.1`` (with or without a
    ``/v1`` suffix) fingerprints once."""
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        from . import discovery
        norm = discovery.normalize_url(raw)
        if norm:
            return norm
    except Exception:
        pass
    return raw.lower()


def _compat_model(cfg, info: dict) -> dict:
    """The served model identity: the server's resolved alias first, then the
    configured profile model."""
    resolved = str(info.get("resolved_model")
                   or info.get("canonical_model") or "").strip()
    if resolved:
        return _compat_field(resolved, MEASURED,
                             "server model_info (resolved alias)")
    served = str(info.get("model") or "").strip()
    if served:
        return _compat_field(served, MEASURED, "server model_info")
    model = str(getattr(cfg, "model", "") or "").strip()
    if model:
        return _compat_field(model, ESTIMATED, "configured profile model")
    return _compat_field("", UNAVAILABLE, "no model identity known")


def _compat_quantization(cfg, info: dict) -> dict:
    """The served quantization: server-reported first, then the configured
    ``model_quant`` or a ``@q4_k_m``-style model-id suffix."""
    quant = str(info.get("quantization") or info.get("quant") or "").strip()
    if quant:
        return _compat_field(quant.lower(), MEASURED,
                             "server model_info quantization")
    quant = str(getattr(cfg, "model_quant", "") or "").strip()
    if quant:
        return _compat_field(quant.lower(), ESTIMATED,
                             "configured model_quant")
    mid = str(getattr(cfg, "model", "") or "")
    if "@" in mid:
        suffix = mid.partition("@")[2]
        if suffix:
            return _compat_field(suffix.lower(), ESTIMATED,
                                 "model-id quantization suffix")
    return _compat_field("", UNAVAILABLE,
                         "no quantization reported or configured")


def _compat_weights(cfg, info: dict, card=None) -> dict:
    """The served weight/file identity: digest and size. Server metadata is
    measured; configured/profile/card evidence is estimated; neither is
    unavailable. This catches a re-quantized or replaced GGUF behind the same
    alias even when the model name did not change."""
    value: dict = {}
    digest = str(
        info.get("weights_digest") or info.get("weights_sha256")
        or info.get("model_digest") or info.get("digest") or ""
    ).strip()
    size = _compat_int(
        info.get("size_bytes") or info.get("model_size_bytes") or 0)
    measured = bool(digest or size)
    if not digest:
        cfg_digest = str(
            getattr(cfg, "model_digest", "")
            or getattr(cfg, "weights_digest", "") or ""
        ).strip()
        if cfg_digest:
            digest = cfg_digest
            measured = False
    if size <= 0:
        cfg_size = _compat_int(getattr(cfg, "model_size_bytes", 0))
        if cfg_size > 0:
            size = cfg_size
            measured = False
    if (not digest or size <= 0) and isinstance(card, dict):
        fp = card.get("fingerprint") if isinstance(card.get("fingerprint"),
                                                   dict) else {}
        measured_card = card.get("measured") if isinstance(
            card.get("measured"), dict) else {}
        if not digest:
            card_digest = str(
                fp.get("model_digest") or fp.get("digest")
                or measured_card.get("model_digest") or ""
            ).strip()
            if card_digest:
                digest = card_digest
                measured = False
        if size <= 0:
            card_size = _compat_int(
                fp.get("size_bytes") or measured_card.get("size_bytes") or 0)
            if card_size > 0:
                size = card_size
                measured = False
    if digest:
        value["digest"] = digest
    if size > 0:
        value["size_bytes"] = size
    if value:
        return _compat_field(
            value, MEASURED if measured else ESTIMATED,
            ("server model_info weight digest/size" if measured else
             "configured or saved card weight digest/size"))
    return _compat_field({}, UNAVAILABLE,
                         "no weight digest or size reported or configured")


def _compat_server_build(cfg, info: dict, label: str = "") -> dict:
    """The serving runtime build/version. A server-reported or discovery
    build is measured; a configured profile build is estimated; neither is
    unavailable. Kept separate from ``endpoint_runtime`` so a runtime upgrade
    behind the same host flips the digest."""
    value: dict = {}
    build = str(
        info.get("server_build") or info.get("build")
        or info.get("runtime_version") or info.get("server_version")
        or ""
    ).strip()
    source = "server model_info build/version"
    measured = bool(build)
    if not build and label:
        build = str(label).strip()
        source = f"discovery fingerprint probe ({label})"
        measured = bool(build)
    if not build:
        build = str(
            getattr(cfg, "server_build", "")
            or getattr(cfg, "server_version", "")
            or getattr(cfg, "runtime_version", "") or ""
        ).strip()
        source = "configured server_build/server_version"
        measured = False
    if not build:
        return _compat_field({}, UNAVAILABLE,
                             "no server build/version reported or configured")
    runtime = ""
    served = str(info.get("runtime") or info.get("source") or "").strip()
    if served:
        runtime = _canonical_server_kind(served)
    else:
        configured = str(getattr(cfg, "server_kind", "") or "").strip()
        if configured:
            runtime = _canonical_server_kind(configured)
    value["build"] = build
    if runtime:
        value["runtime"] = runtime
    return _compat_field(value, MEASURED if measured else ESTIMATED, source)


def _compat_hardware(cfg, info: dict, hardware=None) -> dict:
    """The serving hardware identity: VRAM/RAM and optional hardware id. A
    supplied snapshot/probe is measured; configured VRAM/RAM and a profile
    hardware id are estimated; nothing known is unavailable."""
    value: dict = {}
    measured = False
    if isinstance(hardware, dict) and hardware:
        vram = hardware.get("vram") if isinstance(hardware.get("vram"),
                                                  dict) else {}
        ram = hardware.get("ram") if isinstance(hardware.get("ram"), dict) else {}
        vram_gb = _compat_int(hardware.get("vram_total_gb")
                              or vram.get("total_gb") or 0)
        ram_gb = _compat_int(hardware.get("ram_total_gb")
                             or ram.get("total_gb") or 0)
        hardware_id = str(hardware.get("hardware_id")
                          or hardware.get("gpu") or "").strip()
        platform = str(hardware.get("platform") or "").strip()
        if vram_gb > 0:
            value["vram_gb"] = vram_gb
        if ram_gb > 0:
            value["ram_gb"] = ram_gb
        if hardware_id:
            value["hardware_id"] = hardware_id
        if platform:
            value["platform"] = platform
        measured = bool(value)
    if not value:
        server_vram = _compat_int(info.get("vram_gb") or 0)
        if server_vram > 0:
            value["vram_gb"] = server_vram
            measured = True
        server_hw = str(info.get("hardware_id") or "").strip()
        if server_hw:
            value["hardware_id"] = server_hw
            measured = True
    if not value:
        vram_gb = _compat_int(getattr(cfg, "vram_gb", 0))
        ram_gb = _compat_int(getattr(cfg, "ram_gb", 0))
        hardware_id = str(
            getattr(cfg, "hardware_id", "")
            or getattr(cfg, "gpu", "") or ""
        ).strip()
        platform = str(getattr(cfg, "platform", "") or "").strip()
        if vram_gb > 0:
            value["vram_gb"] = vram_gb
        if ram_gb > 0:
            value["ram_gb"] = ram_gb
        if hardware_id:
            value["hardware_id"] = hardware_id
        if platform:
            value["platform"] = platform
    if not value:
        return _compat_field({}, UNAVAILABLE,
                             "no VRAM/RAM or hardware id reported or configured")
    return _compat_field(
        value, MEASURED if measured else ESTIMATED,
        ("hardware probe snapshot" if measured else
         "configured VRAM/hardware identity"))


def _compat_endpoint_runtime(cfg, info: dict, label: str) -> dict:
    """The endpoint plus the runtime that serves it. A discovery fingerprint
    label (or a server-reported runtime) is measured; a configured
    ``server_kind`` is only estimated; an endpoint alone is known but not
    measured."""
    endpoint = _compat_normalize_endpoint(getattr(cfg, "base_url", ""))
    runtime = ""
    runtime_status = UNAVAILABLE
    runtime_source = ""
    if label:
        runtime = _canonical_server_kind(str(label))
        runtime_status = MEASURED
        runtime_source = f"discovery fingerprint probe ({label})"
    else:
        served = str(info.get("runtime") or info.get("source") or "").strip()
        if served:
            runtime = _canonical_server_kind(served)
            runtime_status = MEASURED
            runtime_source = f"server model_info runtime ({served})"
        else:
            configured = str(getattr(cfg, "server_kind", "") or "").strip()
            if configured:
                runtime = _canonical_server_kind(configured)
                runtime_status = ESTIMATED
                runtime_source = f"configured server_kind ({configured})"
    if not endpoint and not runtime:
        return _compat_field({}, UNAVAILABLE,
                             "no endpoint and no runtime identity known")
    value: dict = {}
    if endpoint:
        value["endpoint"] = endpoint
    if runtime:
        value["runtime"] = runtime
    status = MEASURED if runtime_status == MEASURED else ESTIMATED
    provenance = []
    provenance.append("endpoint: configured base_url (normalized)")
    if runtime_source:
        provenance.append("runtime: " + runtime_source)
    else:
        provenance.append("runtime: unknown")
    return _compat_field(value, status, "; ".join(provenance))


def _compat_template(cfg, info: dict) -> dict:
    """The chat template in force: server-reported first, then the configured
    one. A template change behind the same endpoint must invalidate a saved
    recommendation (WP-9317 P1 negative control), so the text itself rides the
    fingerprint, not just its presence."""
    template = str(info.get("template")
                   or info.get("chat_template") or "").strip()
    if template:
        return _compat_field(template, MEASURED,
                             "server-reported chat template")
    template = str(getattr(cfg, "chat_template", "") or "").strip() \
        or str(getattr(cfg, "template", "") or "").strip()
    if template:
        return _compat_field(template, ESTIMATED,
                             "configured chat template")
    return _compat_field("", UNAVAILABLE,
                         "no chat template reported or configured")


def _compat_lora_adapter(cfg, info: dict) -> dict:
    """Optional local LoRA adapter identity. A configured profile adapter
    (including an explicit empty value = removed) is authoritative; otherwise
    server metadata may advertise one. An absent adapter is ``unavailable``
    with an empty value so old cards without this dimension keep the same
    digest (backward compatibility); attaching, removing or swapping an
    adapter adds/changes the value and flips the digest."""
    raw = ""
    configured = False
    if cfg is not None:
        raw = str(getattr(cfg, "lora_adapter", "") or "").strip()
        configured = True
    else:
        raw = str(info.get("lora_adapter") or info.get("lora")
                  or info.get("adapter") or "").strip()
    if not raw:
        return _compat_field("", UNAVAILABLE,
                             "no LoRA adapter configured or reported")
    try:
        from .lora import lora_adapter_fingerprint_value
        root = getattr(cfg, "_root", None) if cfg is not None else None
        value = lora_adapter_fingerprint_value(raw, root=root)
    except Exception:
        value = f"server:{raw}"
    return _compat_field(
        value, ESTIMATED if configured else MEASURED,
        ("configured lora_adapter profile setting" if configured
         else "server-reported LoRA adapter"))


def _compat_reasoning_parser(cfg, card, thinking) -> dict:
    """The reasoning/thinking parse surface: which wire mechanism carries the
    reasoning and which levels exist. The live ``probe_thinking_control``
    output wins over the saved card; ``thinking_verified`` decides measured
    (live A/B verified) versus estimated (resolved, not verified)."""
    for source, name in ((thinking, "live thinking probe"),
                         (card, "model card")):
        if not isinstance(source, dict):
            continue
        mode = str(source.get("thinking_mode") or "").strip()
        if not mode:
            continue
        wire = str(source.get("thinking_wire_mechanism") or "").strip() or "none"
        value = {"mode": mode, "wire": wire}
        if bool(source.get("thinking_verified")):
            return _compat_field(value, MEASURED,
                                 f"{name}: live A/B verified")
        return _compat_field(value, ESTIMATED,
                             f"{name}: resolved, not live-verified")
    return _compat_field({}, UNAVAILABLE,
                         "no reasoning/thinking signal on the model or card")


def _compat_kv_headroom(cfg, card=None) -> dict:
    """The KV-cache cost per token: the explicit measured
    ``kv_cache_bytes_per_token`` is authoritative; the size/quantization
    heuristic is an estimate; nothing known is unavailable."""
    explicit = _compat_int(getattr(cfg, "kv_cache_bytes_per_token", 0))
    if explicit > 0:
        return _compat_field(explicit, MEASURED,
                             "measured kv_cache_bytes_per_token (authoritative)")
    size = _compat_int(getattr(cfg, "model_size_bytes", 0))
    if size <= 0 and isinstance(card, dict):
        fp = card.get("fingerprint") if isinstance(card.get("fingerprint"),
                                                   dict) else {}
        measured_card = card.get("measured") if isinstance(
            card.get("measured"), dict) else {}
        size = _compat_int(
            fp.get("size_bytes") or measured_card.get("size_bytes") or 0)
    if size <= 0:
        return _compat_field(0, UNAVAILABLE,
                             "no model size and no measured KV cost")
    try:
        cost = kvcache.kv_bytes_per_token(
            model_size_bytes=size,
            k_cache_quant=str(getattr(cfg, "k_cache_quant", "") or ""),
            v_cache_quant=str(getattr(cfg, "v_cache_quant", "") or ""))
    except ValueError as exc:
        return _compat_field(0, UNAVAILABLE,
                             f"unknown cache quantization: {exc}")
    if cost > 0:
        return _compat_field(int(cost), ESTIMATED,
                             "estimated from model size and K/V quantization")
    return _compat_field(0, UNAVAILABLE,
                         "no model size and no measured KV cost")


def _compat_context(cfg, info: dict, card) -> dict:
    """The context window in force: server-reported first, then the window a
    calibration card measured, then the configured pin (an estimate -- auto-fit
    may shrink the live budget without the artifact changing)."""
    served = _compat_int(info.get("context_length") or info.get("max_context"))
    if served > 0:
        return _compat_field(served, MEASURED,
                             "server-reported context window")
    measured = card.get("measured") if isinstance(card, dict) else None
    card_ctx = _compat_int((measured or {}).get("context_length"))
    if card_ctx > 0:
        return _compat_field(card_ctx, MEASURED,
                             "model card (measured at calibration)")
    pinned = _compat_int(getattr(cfg, "context_tokens", 0))
    if pinned > 0:
        return _compat_field(pinned, ESTIMATED, "configured context pin")
    return _compat_field(0, UNAVAILABLE,
                         "no context window reported, measured or pinned")


def _compat_digest(fields: dict, version: int = COMPAT_VERSION) -> str:
    """SHA-256 over the version and every dimension value that carries
    evidence. Any change to a fingerprinted dimension -- the model, the
    template, the quantization, the runtime, the KV cost, the window --
    changes the digest (WP-9317 P1 negative control)."""
    payload = {"version": int(version), "fields": {}}
    for name in COMPAT_DIMENSIONS:
        field = fields.get(name)
        value = field.get("value") if isinstance(field, dict) else None
        if _compat_has_value(value):
            payload["fields"][name] = value
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compatibility_fingerprint(cfg, *, info=None, label: str = "",
                              card=None, thinking=None, hardware=None) -> dict:
    """The versioned compatibility fingerprint for one profile's evidence.

    Ten dimensions (``COMPAT_DIMENSIONS``), each ``{"value", "status",
    "provenance"}`` with ``status`` one of ``measured`` / ``estimated`` /
    ``unavailable``. ``info`` is live ``client.model_info()`` metadata,
    ``label`` a discovery fingerprint label, ``card`` a saved model card,
    ``thinking`` the ``probe_thinking_control`` output, ``hardware`` an
    optional snapshot/identity -- every probe is an input; nothing is
    contacted or written here. The ``digest`` covers the version and all
    valued dimensions, so changing weights, quantization, template, server
    build, hardware or context behind the SAME endpoint changes it and
    invalidates a saved recommendation (see :func:`recommendation_status`).
    """
    info = info if isinstance(info, dict) else {}
    fields = {
        "model": _compat_model(cfg, info),
        "weights": _compat_weights(cfg, info, card),
        "quantization": _compat_quantization(cfg, info),
        "template": _compat_template(cfg, info),
        "endpoint_runtime": _compat_endpoint_runtime(cfg, info, label),
        "server_build": _compat_server_build(cfg, info, label),
        "hardware": _compat_hardware(cfg, info, hardware),
        "reasoning_parser": _compat_reasoning_parser(cfg, card, thinking),
        "kv_cache_headroom": _compat_kv_headroom(cfg, card),
        "context": _compat_context(cfg, info, card),
        "lora_adapter": _compat_lora_adapter(cfg, info),
    }
    return {"version": COMPAT_VERSION, "fields": fields,
            "digest": _compat_digest(fields)}


def _compat_context_fit(cfg, info: dict) -> dict:
    """How many context tokens fit beside the weights in VRAM: the shared
    hardware estimate (weights + 0.5 GiB driver reserve), an estimate by
    nature; unknown when no size/VRAM is known or the model does not fit."""
    size = max(_compat_int(getattr(cfg, "model_size_bytes", 0)),
               _compat_int(info.get("size_bytes")))
    vram = _compat_int(getattr(cfg, "vram_gb", 0))
    if size <= 0:
        return _compat_field(0, UNAVAILABLE,
                             "no model size: KV headroom cannot be estimated")
    if vram <= 0:
        return _compat_field(0, UNAVAILABLE,
                             "no VRAM configured: KV headroom cannot be estimated")
    try:
        from .config.budgets import hardware_context_tokens
        fit = hardware_context_tokens(
            vram, size,
            str(getattr(cfg, "k_cache_quant", "") or ""),
            str(getattr(cfg, "v_cache_quant", "") or ""),
            _compat_int(getattr(cfg, "kv_cache_bytes_per_token", 0)))
    except Exception:
        return _compat_field(0, UNAVAILABLE,
                             "hardware context estimate unavailable")
    if fit > 0:
        return _compat_field(int(fit), ESTIMATED,
                             "VRAM estimate: weights plus a 0.5 GiB driver "
                             "reserve beside the KV cache")
    return _compat_field(0, UNAVAILABLE,
                         "model does not fit in the configured VRAM")


def compatibility_diagnostics(cfg, *, info=None, label: str = "",
                              card=None, thinking=None,
                              hardware=None) -> dict:
    """Data-only diagnostics for one profile (WP-9317 P1): the versioned
    fingerprint, the KV/cache headroom estimates and compact warnings --
    plain JSON-serializable data, no rendering, no file writes, no network
    (every probe is an input, deterministic for the same inputs)."""
    info = info if isinstance(info, dict) else {}
    fingerprint = compatibility_fingerprint(cfg, info=info, label=label,
                                            card=card, thinking=thinking,
                                            hardware=hardware)
    fields = fingerprint["fields"]
    headroom = {
        "kv_bytes_per_token": dict(fields["kv_cache_headroom"]),
        "context_tokens_fit": _compat_context_fit(cfg, info),
    }
    warnings: list[str] = []
    if fields["kv_cache_headroom"]["status"] == UNAVAILABLE:
        warnings.append("KV cache cost is unknown (no model size, no measured "
                        "kv_cache_bytes_per_token); headroom cannot be estimated")
    ctx_value = fields["context"]["value"]
    parser_value = fields["reasoning_parser"]["value"]
    mode = parser_value.get("mode") if isinstance(parser_value, dict) else ""
    if _compat_has_value(ctx_value) and ctx_value <= 8192 \
            and mode not in ("", "none"):
        warnings.append("context window is small for a reasoning model; a "
                        "larger server n_ctx avoids truncated thinking replies")
    if fields["endpoint_runtime"]["status"] != MEASURED:
        warnings.append("runtime identity is configured, not probed; run a "
                        "discovery scan to measure it")
    missing = [name for name in COMPAT_DIMENSIONS
               if not _compat_has_value(
                   (fields.get(name) or {}).get("value"))]
    required_missing = [name for name in REQUIRED_COMPAT_DIMENSIONS
                        if name in missing]
    if required_missing:
        warnings.append("incomplete compatibility metadata ("
                        + ", ".join(required_missing)
                        + "); an unchanged digest cannot be trusted until "
                        "the missing evidence is measured")
    return {
        "version": COMPAT_VERSION,
        "digest": fingerprint["digest"],
        "fingerprint": fingerprint,
        "headroom": headroom,
        "warnings": warnings,
        "missing_dimensions": missing,
        "required_missing": required_missing,
        "complete": not required_missing,
    }


def _compat_fields_of(payload) -> dict:
    """The dimension fields of a fingerprint or diagnostics payload ({} when
    neither shape carries them)."""
    if not isinstance(payload, dict):
        return {}
    fields = payload.get("fields")
    if isinstance(fields, dict):
        return fields
    inner = payload.get("fingerprint")
    if isinstance(inner, dict) and isinstance(inner.get("fields"), dict):
        return inner["fields"]
    return {}


def _compat_version_of(payload):
    """The fingerprint version of a fingerprint or diagnostics payload, or
    ``None`` when no version is recorded (a bare digest record)."""
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    if version is None:
        inner = payload.get("fingerprint")
        if isinstance(inner, dict):
            version = inner.get("version")
    if version is None:
        return None
    try:
        return int(version)
    except (TypeError, ValueError):
        return None


def _compat_digest_of(payload) -> str:
    """The recorded digest of a fingerprint or diagnostics payload ("" when
    absent)."""
    if not isinstance(payload, dict):
        return ""
    digest = str(payload.get("digest") or "").strip()
    if digest:
        return digest
    inner = payload.get("fingerprint")
    if isinstance(inner, dict):
        return str(inner.get("digest") or "").strip()
    return ""


def _compat_missing_dimensions(payload) -> list[str]:
    """Dimension names whose value is absent/unavailable in a fingerprint
    payload (empty when fields are not carried -- a bare digest record)."""
    fields = _compat_fields_of(payload)
    if not fields:
        return []
    missing: list[str] = []
    for name in COMPAT_DIMENSIONS:
        field = fields.get(name)
        value = field.get("value") if isinstance(field, dict) else None
        if not _compat_has_value(value):
            missing.append(name)
    return missing


def recommendation_status(saved, current) -> dict:
    """The WP-9317 P1 negative-control gate for a saved recommendation.

    ``saved`` is the compatibility fingerprint (or the full diagnostics dict,
    or a bare ``{"digest": ...}`` record) captured when the recommendation was
    made; ``current`` is a freshly built fingerprint or diagnostics dict. The
    recommendation stays valid only while the fingerprint version and every
    fingerprinted dimension still agree: changing the model or the template
    behind the SAME endpoint changes the digest and invalidates it.
    ``changed`` names the dimensions whose values differ or appeared/vanished
    (empty when the saved record carried no fields to attribute)."""
    if not isinstance(saved, dict) or not saved:
        return {"valid": False,
                "reason": "No recorded recommendation fingerprint.",
                "changed": [], "incomplete": [],
                "saved_incomplete": []}
    saved_fields = _compat_fields_of(saved)
    current_fields = _compat_fields_of(current)
    if not current_fields:
        return {"valid": False,
                "reason": "No current compatibility fingerprint to compare.",
                "changed": [], "incomplete": [],
                "saved_incomplete": _compat_missing_dimensions(saved)}
    incomplete = _compat_missing_dimensions(current)
    saved_incomplete = _compat_missing_dimensions(saved)
    current_version = _compat_version_of(current)
    if current_version is None:
        current_version = COMPAT_VERSION
    saved_version = _compat_version_of(saved)
    if saved_version is not None and saved_version != current_version:
        return {"valid": False,
                "reason": (f"Fingerprint version mismatch (saved v"
                           f"{saved_version}, current v{current_version}); "
                           "re-measure compatibility."),
                "changed": list(COMPAT_DIMENSIONS),
                "incomplete": incomplete,
                "saved_incomplete": saved_incomplete}
    saved_digest = _compat_digest_of(saved) \
        or _compat_digest(saved_fields, saved_version or current_version)
    current_digest = _compat_digest_of(current) \
        or _compat_digest(current_fields, current_version)
    if saved_digest and saved_digest == current_digest:
        return {"valid": True,
                "reason": "Compatibility fingerprint unchanged.",
                "changed": [], "incomplete": incomplete,
                "saved_incomplete": saved_incomplete}
    changed: list[str] = []
    if saved_fields:
        for name in COMPAT_DIMENSIONS:
            old = saved_fields.get(name)
            new = current_fields.get(name)
            old_value = old.get("value") if isinstance(old, dict) else None
            new_value = new.get("value") if isinstance(new, dict) else None
            old_has = _compat_has_value(old_value)
            new_has = _compat_has_value(new_value)
            if old_has and new_has and old_value != new_value:
                changed.append(name)
            elif old_has != new_has:
                changed.append(name)
    detail = f" on {', '.join(changed)}" if changed else ""
    return {"valid": False,
            "reason": f"Recommendation invalidated: compatibility fingerprint "
                      f"changed{detail}.",
            "changed": changed, "incomplete": incomplete,
            "saved_incomplete": saved_incomplete}


@dataclass(frozen=True)
class InferenceTimings:
    """Normalized per-call inference timings/telemetry.

    Every unavailable metric is ``None`` (unknown), never coerced to ``0``.
    ``energy_source`` is one of ``"measured"``, ``"estimated"`` or
    ``"unknown"`` and is ``"unknown"`` whenever no energy value is available.
    """

    load_ms: float | None = None
    queue_ms: float | None = None
    prefill_ms: float | None = None
    generation_ms: float | None = None
    swaps: int | None = None
    cache_reuse: bool | float | None = None
    peak_memory_mb: float | None = None
    lan_ms: float | None = None
    energy_wh: float | None = None
    energy_source: str = "unknown"

    def to_dict(self) -> dict:
        return {
            "load_ms": self.load_ms,
            "queue_ms": self.queue_ms,
            "prefill_ms": self.prefill_ms,
            "generation_ms": self.generation_ms,
            "swaps": self.swaps,
            "cache_reuse": self.cache_reuse,
            "peak_memory_mb": self.peak_memory_mb,
            "lan_ms": self.lan_ms,
            "energy_wh": self.energy_wh,
            "energy_source": self.energy_source,
        }

    as_dict = to_dict

    def __getitem__(self, key: str):
        return self.to_dict()[key]

    def get(self, key: str, default=None):
        return self.to_dict().get(key, default)


def _meta_sources(response_meta) -> list[dict]:
    sources: list[dict] = []
    seen: set[int] = set()

    def add(value) -> None:
        if isinstance(value, dict) and id(value) not in seen:
            seen.add(id(value))
            sources.append(value)
        elif value is not None and hasattr(value, "__dict__") \
                and not isinstance(value, type):
            mapping = vars(value)
            if id(mapping) not in seen:
                seen.add(id(mapping))
                sources.append(mapping)

    add(response_meta)
    if isinstance(response_meta, dict):
        for key in ("timings", "metrics", "usage", "stats", "telemetry",
                    "durations", "latency", "response_meta", "meta", "extra",
                    "memory", "energy"):
            add(response_meta.get(key))
        usage = response_meta.get("usage")
        if isinstance(usage, dict):
            for key in ("prompt_tokens_details", "input_tokens_details",
                        "completion_tokens_details"):
                add(usage.get(key))
    return sources


def _lookup_meta(sources: list[dict], keys: tuple[str, ...]):
    for source in sources:
        for key in keys:
            if key in source and source[key] is not None:
                return source[key], key
    return None, None


def _finite_number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return max(0.0, number)


def _duration_ms(sources: list[dict], ms_keys: tuple[str, ...],
                 ns_keys: tuple[str, ...] = (),
                 s_keys: tuple[str, ...] = ()) -> float | None:
    value, key = _lookup_meta(sources, ms_keys)
    if key is not None:
        number = _finite_number(value)
        return number
    if ns_keys:
        value, key = _lookup_meta(sources, ns_keys)
        if key is not None:
            number = _finite_number(value)
            return number / 1_000_000.0 if number is not None else None
    if s_keys:
        value, key = _lookup_meta(sources, s_keys)
        if key is not None:
            number = _finite_number(value)
            return number * 1000.0 if number is not None else None
    return None


def _energy_from_meta(sources: list[dict]) -> tuple[float | None, str]:
    explicit_source = None
    measured = estimated = generic = None
    for source in sources:
        if explicit_source is None and source.get("energy_source") is not None:
            explicit_source = str(source.get("energy_source") or "").strip().lower()
        if measured is None:
            val, _ = _lookup_meta([source], (
                "energy_measured_wh", "measured_energy_wh", "measured_wh",
            ))
            if val is not None:
                measured = _finite_number(val)
        if estimated is None:
            val, _ = _lookup_meta([source], (
                "energy_estimated_wh", "estimated_energy_wh", "estimated_wh",
            ))
            if val is not None:
                estimated = _finite_number(val)
        if generic is None:
            val, _ = _lookup_meta([source], (
                "energy_wh", "wh", "energy_value_wh",
            ))
            if val is not None:
                generic = _finite_number(val)
            else:
                val, _ = _lookup_meta([source], ("energy_kwh",))
                if val is not None:
                    number = _finite_number(val)
                    generic = number * 1000.0 if number is not None else None
    if measured is not None:
        energy_wh, inferred = measured, "measured"
    elif estimated is not None:
        energy_wh, inferred = estimated, "estimated"
    elif generic is not None:
        energy_wh, inferred = generic, "unknown"
    else:
        return None, "unknown"
    if explicit_source in ("measured", "estimated", "unknown"):
        source_label = explicit_source
    else:
        source_label = inferred
    if energy_wh is None:
        return None, "unknown"
    return energy_wh, source_label


def extract_inference_telemetry(response_meta, *, lan_ms=None, swaps=None,
                                peak_memory_mb=None) -> dict:
    """Extract normalized detailed inference telemetry from response metadata.

    Understands llama.cpp ``timings`` (``prompt_ms`` / ``predicted_ms`` /
    ``cache_n``), Ollama nanosecond durations (``load_duration`` /
    ``prompt_eval_duration`` / ``eval_duration``), OpenAI-style usage cache
    counters, and explicit millisecond fields. Metrics that are not present
    stay ``None`` (unknown) rather than becoming zero. Optional energy fields
    carry an explicit ``energy_source`` label: ``"measured"``, ``"estimated"``
    or ``"unknown"``.
    """
    sources = _meta_sources(response_meta)

    load_ms = _duration_ms(
        sources,
        ("load_ms", "model_load_ms", "load_duration_ms", "load_time_ms"),
        ("load_duration_ns", "load_ns", "model_load_ns"),
        ("load_duration_s", "load_time_s"),
    )
    if load_ms is None:
        value, key = _lookup_meta(sources, ("load_duration", "load_time"))
        if key is not None:
            number = _finite_number(value)
            if number is not None:
                # Ollama reports durations in nanoseconds.
                load_ms = number / 1_000_000.0 if key.endswith("duration") \
                    else number

    queue_ms = _duration_ms(
        sources,
        ("queue_ms", "queue_time_ms", "queue_duration_ms", "queue_delay_ms"),
        ("queue_ns", "queue_duration_ns"),
        ("queue_time_s", "queue_duration_s"),
    )
    if queue_ms is None:
        value, key = _lookup_meta(sources, ("queue_time", "queue_duration"))
        if key is not None:
            number = _finite_number(value)
            if number is not None:
                queue_ms = number * 1000.0

    prefill_ms = _duration_ms(
        sources,
        ("prefill_ms", "prompt_ms", "prompt_eval_ms", "prefill_time_ms",
         "prompt_eval_duration_ms", "prefill_duration_ms"),
        ("prefill_ns", "prompt_eval_duration_ns", "prefill_duration_ns"),
        ("prefill_time_s", "prefill_duration_s", "prompt_eval_duration_s"),
    )
    if prefill_ms is None:
        value, key = _lookup_meta(
            sources, ("prompt_eval_duration", "prefill_duration"))
        if key is not None:
            number = _finite_number(value)
            if number is not None:
                prefill_ms = number / 1_000_000.0

    generation_ms = _duration_ms(
        sources,
        ("generation_ms", "predicted_ms", "decode_ms", "eval_ms",
         "generation_time_ms", "eval_duration_ms", "generation_duration_ms"),
        ("generation_ns", "eval_duration_ns", "decode_duration_ns",
         "generation_duration_ns"),
        ("generation_time_s", "generation_duration_s", "eval_duration_s"),
    )
    if generation_ms is None:
        value, key = _lookup_meta(
            sources, ("eval_duration", "generation_duration"))
        if key is not None:
            number = _finite_number(value)
            if number is not None:
                generation_ms = number / 1_000_000.0

    swaps_out: int | None
    if swaps is not None:
        number = _finite_number(swaps)
        swaps_out = int(number) if number is not None else None
    else:
        value, key = _lookup_meta(
            sources, ("swaps", "model_swaps", "swap_count", "model_swap_count"))
        number = _finite_number(value) if key is not None else None
        swaps_out = int(number) if number is not None else None

    peak_out: float | None
    if peak_memory_mb is not None:
        peak_out = _finite_number(peak_memory_mb)
    else:
        value, key = _lookup_meta(
            sources, ("peak_memory_mb", "peak_mem_mb", "peak_rss_mb",
                      "memory_peak_mb", "peak_mb", "max_memory_mb"))
        peak_out = _finite_number(value) if key is not None else None
        if peak_out is None:
            value, key = _lookup_meta(sources, ("peak_memory_gb",
                                                 "peak_mem_gb"))
            number = _finite_number(value) if key is not None else None
            peak_out = number * 1024.0 if number is not None else None

    lan_out: float | None
    if lan_ms is not None:
        lan_out = _finite_number(lan_ms)
    else:
        value, key = _lookup_meta(
            sources, ("lan_ms", "network_latency_ms", "rtt_ms"))
        lan_out = _finite_number(value) if key is not None else None

    cache_reuse: bool | float | None = None
    value, key = _lookup_meta(
        sources, ("cache_reuse", "cache_reused", "cache_hit"))
    if key is not None:
        if isinstance(value, bool):
            cache_reuse = value
        elif isinstance(value, str):
            parsed = _probe_bool(value)
            cache_reuse = parsed
        else:
            number = _finite_number(value)
            cache_reuse = number if number is not None else None
    else:
        cached_value, cached_key = _lookup_meta(
            sources, ("cache_n", "cached_tokens", "prompt_cache_hit_tokens",
                      "cache_read_input_tokens", "prefix_cache_tokens",
                      "cached_prompt_tokens"))
        if cached_key is not None:
            cached = _finite_number(cached_value)
            if cached is not None:
                if cached <= 0:
                    cache_reuse = False
                else:
                    total_value, total_key = _lookup_meta(
                        sources, ("prompt_n", "prompt_tokens", "input_tokens",
                                  "prompt_eval_count"))
                    total = _finite_number(total_value) \
                        if total_key is not None else None
                    cache_reuse = (round(cached / total, 4)
                                   if total is not None and total > 0
                                   else True)

    energy_wh, energy_source = _energy_from_meta(sources)

    return InferenceTimings(
        load_ms=load_ms,
        queue_ms=queue_ms,
        prefill_ms=prefill_ms,
        generation_ms=generation_ms,
        swaps=swaps_out,
        cache_reuse=cache_reuse,
        peak_memory_mb=peak_out,
        lan_ms=lan_out,
        energy_wh=energy_wh,
        energy_source=energy_source,
    ).to_dict()


__all__ = [
    "SpeculativeFit", "ServerFlagAdvice", "InferenceTimings",
    "check_speculative_fit", "record_speculative_acceptance",
    "select_prefix_affinity_server", "advise_server_flags",
    "server_flag_advice", "total_active_params", "extract_inference_telemetry",
    "runtime_fingerprint", "probe_server_capabilities",
    "COMPAT_VERSION", "COMPAT_DIMENSIONS", "REQUIRED_COMPAT_DIMENSIONS",
    "MEASURED", "ESTIMATED", "UNAVAILABLE", "compatibility_fingerprint",
    "compatibility_diagnostics", "recommendation_status",
]
