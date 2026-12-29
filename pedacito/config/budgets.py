"""Token-budget fitting and execution-mode resolution for Pedacito.

Split out of the single-module `pedacito.config` in WP-5001A. Every name is
re-exported from `pedacito.config`, so existing imports keep working.
"""

from __future__ import annotations

import copy
import re
import sys
from dataclasses import dataclass, field

from .. import i18n
from .. import kvcache as kv_cache_mod
from . import endpoints as _endpoints
from .endpoints import (
    LOCAL_MOE_MAX_TOKENS,
    LOCAL_MOE_MAX_TOKENS_COMPLEX,
    LOCAL_MOE_TIMEOUT,
)
from .schema import Config, ConfigError


def _localized(key: str, fallback: str, **kwargs) -> str:
    """`i18n.t(key)` with an English fallback when a catalog lacks the key."""
    try:
        text = i18n.t(key, **kwargs)
    except Exception:
        text = key
    if text == key:
        try:
            return fallback.format(**kwargs) if kwargs else fallback
        except (KeyError, ValueError):
            return fallback
    return text


def _max_gathered_override_hint() -> str:
    return _localized(
        "loop.budget.max_gathered_override_hint",
        "Raise max_gathered_chars in config.toml or .pedacito.toml, point "
        "--config FILE at another config, or set "
        "PEDACITO_MAX_GATHERED_CHARS=<chars>.")


def _live(name):
    """Resolve a collaborator on the parent package (monkeypatch parity)."""
    import pedacito.config as _cfg_pkg
    return getattr(_cfg_pkg, name)


def _calibrate_command(cfg: Config) -> str:
    """The actionable re-measure command for this config's active profile."""
    profile = str(getattr(cfg, "active_profile", "") or "").strip()
    return (f"`pdc calibrate --profile {profile}`" if profile
            else "`pdc calibrate`")


def _cfg_is_image_profile(cfg: Config) -> bool:
    """True when `cfg` (its active profile body or top-level config) describes
    an image generator. Shared by the text-budget fit/warning paths so image
    profiles never require VRAM or have their text budgets rewritten."""
    try:
        if str(getattr(cfg, "modality", "") or "").strip().lower() == "image":
            return True
    except Exception:
        pass
    try:
        profiles = getattr(cfg, "profiles", None) or {}
        active = str(getattr(cfg, "active_profile", "") or "").strip()
        body = (profiles.get(active)
                if isinstance(profiles, dict) and active else None)
        if isinstance(body, dict):
            if str(body.get("modality") or "").strip().lower() == "image":
                return True
            from .. import imagegen
            if imagegen.metadata_modality(
                    labels=body.get("labels"),
                    recipe=body.get("recipe")) == "image":
                return True
    except Exception:
        pass
    try:
        from .. import imagegen
        return bool(imagegen.profile_is_image_model(cfg))
    except Exception:
        return False


def _context_pin_vram_warning(cfg: Config) -> str:
    """CFG-02: an explicit context pin that VRAM cannot hold, with a fix hint.

    A pinned window far above ``hardware_context_tokens`` spills the K/V cache
    to system RAM (tokens/sec collapse) instead of failing loudly, so name
    the mismatch and how to correct it. Returns "" when the pin fits, the
    model size is unknown, or the VRAM figure describes a remote LAN server
    rather than the machine serving the model."""
    vram = int(getattr(cfg, "vram_gb", 0) or 0)
    size = int(getattr(cfg, "model_size_bytes", 0) or 0)
    if vram <= 0 or size <= 0:
        return ""
    if not _is_explicit_limit(cfg.sources.get("context_tokens", "default")):
        return ""
    try:
        ctx = int(getattr(cfg, "context_tokens", 0) or 0)
    except (TypeError, ValueError):
        return ""
    if ctx <= 0:
        return ""
    # CFG-04: `auto_clamp_context` sizes this run to the hardware before any
    # request goes out, so the "the KV cache will spill" warning would
    # contradict the effective window the resolved listing shows right below.
    if bool(getattr(cfg, "auto_clamp_context", False)) \
            and oversized_context_pin(cfg):
        return ""
    # `[universal] vram_gb` describes the CLIENT; on a LAN/Tailscale server it
    # says nothing about the serving machine unless the profile pinned it.
    host = _endpoints._hostname(cfg.base_url)
    is_loopback = host in _endpoints._LOCAL_HOSTS
    is_lan = (not is_loopback) and _endpoints._endpoint_is_local(
        cfg.base_url, getattr(cfg, "provider", ""))
    vram_src = str((getattr(cfg, "sources", None) or {}).get(
        "vram_gb", "default"))
    vram_on_profile = (("profile " in vram_src and "explicit" in vram_src)
                       or vram_src.startswith(("--", "env ")))
    if is_lan and not vram_on_profile:
        return ""
    try:
        hw_ctx = hardware_context_tokens(
            vram, size, cfg.k_cache_quant, cfg.v_cache_quant,
            int(cfg.kv_cache_bytes_per_token or 0))
    except (ConfigError, TypeError, ValueError):
        return ""
    if hw_ctx <= 0 or ctx <= hw_ctx:
        return ""
    # C5-M1: `pdc calibrate` measures the model and writes a model card; it
    # never edits config.toml, so it cannot lower an explicit pin. Point the
    # user at the file that actually holds the value instead.
    return (f"configured context_tokens is pinned to {ctx:,} but {vram} GB "
            f"VRAM fits about {hw_ctx:,} tokens for this model; the KV cache "
            f"will spill to system RAM and tokens/sec will drop. Remove the "
            f"context_tokens pin (or lower it to ~{hw_ctx:,}) in "
            f"config.toml and let auto-fit size the window; free VRAM or "
            f"pick a smaller model if you need the longer window; or set "
            f"`auto_clamp_context = true` to clamp this run's effective "
            f"window in memory (config.toml is never rewritten). Run "
            f"`pdc setup` for a fitting-model recommendation or use a hosted "
            f"profile as fallback.")


# CFG-02: a pin more than this many times the local VRAM estimate is treated
# as stale when `auto_clamp_context` asks for the clamp.
CONTEXT_CLAMP_RATIO = 2.0

# C2-B13: a pin at or below this is the old server-probed 4096 shape left by
# imports; anything larger is treated as a deliberate (smaller) explicit cap.
LEGACY_TINY_PIN_TOKENS = 4096


def _vram_describes_remote(cfg: Config) -> bool:
    """True when `vram_gb` is the CLIENT's figure, not the serving machine's.

    `[universal] vram_gb` says nothing about a LAN/Tailscale server unless the
    profile itself pinned it (the same rule auto_fit and the pin warning use).
    """
    host = _endpoints._hostname(cfg.base_url)
    is_loopback = host in _endpoints._LOCAL_HOSTS
    is_lan = (not is_loopback) and _endpoints._endpoint_is_local(
        cfg.base_url, getattr(cfg, "provider", ""))
    vram_src = str((getattr(cfg, "sources", None) or {}).get(
        "vram_gb", "default"))
    vram_on_profile = (("profile " in vram_src and "explicit" in vram_src)
                       or vram_src.startswith(("--", "env ")))
    return bool(is_lan and not vram_on_profile)


def hardware_context_estimate(cfg: Config) -> int:
    """Context tokens the LOCAL VRAM estimate holds for cfg's model, or 0.

    0 means "can't tell": hosted API, unknown model size, no VRAM figure, a
    LAN server whose VRAM belongs to the client, or weights that do not fit.
    """
    try:
        if _live("is_hosted")(cfg):
            return 0
    except Exception:
        pass
    vram = int(getattr(cfg, "vram_gb", 0) or 0)
    size = int(getattr(cfg, "model_size_bytes", 0) or 0)
    if vram <= 0 or size <= 0 or _vram_describes_remote(cfg):
        return 0
    try:
        return hardware_context_tokens(
            vram, size, cfg.k_cache_quant, cfg.v_cache_quant,
            int(cfg.kv_cache_bytes_per_token or 0))
    except (ConfigError, TypeError, ValueError):
        return 0


def oversized_context_pin(cfg: Config,
                          ratio: float = CONTEXT_CLAMP_RATIO) -> bool:
    """CFG-02: is an explicit context pin beyond `ratio` x the VRAM estimate?"""
    if not _is_explicit_limit(cfg.sources.get("context_tokens", "default")):
        return False
    hw_ctx = hardware_context_estimate(cfg)
    try:
        ctx = int(getattr(cfg, "context_tokens", 0) or 0)
    except (TypeError, ValueError):
        return False
    if hw_ctx <= 0 or ctx <= 0:
        return False
    return ctx > hw_ctx * float(ratio)


def clamp_context_to_hardware(cfg: Config, *,
                              ratio: float = CONTEXT_CLAMP_RATIO,
                              force: bool = False) -> int:
    """CFG-02: opt-in clamp of a wildly oversized context pin.

    Applies only when ``cfg.auto_clamp_context`` is on (or ``force``), the
    pin came from a user/config source, and it exceeds the local VRAM estimate
    by more than ``ratio`` (2x by default). The EFFECTIVE ``context_tokens``
    is lowered in memory for this process; `config.toml` on disk is never
    rewritten, so the pin is not silently lost. Returns the tokens removed
    (0 = untouched).
    """
    if not (force or bool(getattr(cfg, "auto_clamp_context", False))):
        return 0
    if not oversized_context_pin(cfg, ratio=ratio):
        return 0
    hw_ctx = hardware_context_estimate(cfg)
    before = int(cfg.context_tokens)
    if hw_ctx <= 0 or hw_ctx >= before:
        return 0
    cfg.context_tokens = hw_ctx
    cfg.sources["context_tokens"] = (
        "auto-fit (auto_clamp_context, in memory only)")
    return before - hw_ctx


def budget_warnings(cfg: Config) -> list[str]:
    """Check token/character budgets against `context_tokens`. Returns
    warnings (empty = fits); never raises.

    CFG-01: these run BEFORE `auto_fit` in the config/calibrate path, so a
    raw tier/default value is compared with the window even though auto-fit
    resolves it one step later -- and the post-fit listing below then showed
    the opposite numbers. The overflow checks therefore use the values
    auto-fit WOULD resolve (a side-effect-free projection) while a user's
    explicit pin is always reported as written.
    """
    w: list[str] = []
    # Hosted APIs have no local window: context_tokens is a budget there, so
    # the "cannot fit" warnings would only be noise.
    if _live("is_hosted")(cfg):
        return w
    # WP-8106/WP-9702: an image-generator profile has no text window to fit
    # -- the text-context budget warnings would only be noise there too.
    if _cfg_is_image_profile(cfg):
        return w
    expected = _post_auto_fit_values(cfg)
    ctx = _effective_context_tokens(cfg, expected)
    reserve = _budget_value(cfg, expected, "reserve_tokens")
    usable = ctx - reserve
    if usable <= 0:
        w.append(f"reserve_tokens ({reserve}) leaves nothing of "
                 f"context_tokens ({ctx}) for prompts; lower "
                 f"reserve_tokens or raise context_tokens (or run "
                 f"{_calibrate_command(cfg)} to re-measure the window)")
        return w
    # WP-8106: a stale explicit context pin (e.g. a server-probed 4096 written
    # into a profile at import time) is called out loudly instead of silently
    # starving every prompt.
    if _is_explicit_limit(cfg.sources.get("context_tokens", "default")):
        # The "barely fits" check uses the reserve exactly as configured: it
        # describes the pin the user wrote, even though auto-fit will shrink a
        # default reserve before a run.
        raw_reserve = int(getattr(cfg, "reserve_tokens", 0) or 0)
        if ctx <= raw_reserve + 1024:
            w.append(
                f"context_tokens ({ctx}) is an explicit pin "
                f"that leaves at most 1024 tokens beyond reserve_tokens "
                f"({raw_reserve}); prompts will barely fit. Raise "
                f"context_tokens to the server's real window, or remove the "
                f"pin and let auto-fit / `pedacito calibrate` size it")
        card = getattr(cfg, "_card", None)
        card_ctx = 0
        if isinstance(card, dict):
            try:
                card_ctx = int((card.get("choices") or {}).get(
                    "context_tokens") or 0)
            except (TypeError, ValueError):
                card_ctx = 0
        if card_ctx > 0 and ctx < card_ctx:
            # CFG-02: `[universal] context_tokens = 8192` is inherited, not an
            # explicit per-profile pin; calling it "an explicit stale pin"
            # told the user to remove a pin they never wrote in the profile.
            if _context_pin_scope(cfg) == "profile":
                # C2-B13: "stale" is reserved for a legacy tiny pin (a
                # server-probed 4096 left in an imported profile). A larger
                # explicit pin below the card window is usually a deliberate
                # memory/speed cap, so describe it neutrally instead.
                if ctx <= LEGACY_TINY_PIN_TOKENS:
                    w.append(
                        f"explicit context_tokens ({ctx}) is below the "
                        f"calibrated model-card window ({card_ctx}); the pin "
                        f"is stale. Remove it, or run `pedacito calibrate "
                        f"--recalibrate` to refresh it")
                else:
                    w.append(
                        f"explicit context_tokens ({ctx}) is smaller than the "
                        f"calibrated model-card window ({card_ctx}); this is a "
                        f"deliberate smaller cap. Raise it to {card_ctx}, or "
                        f"remove it so the card / auto-fit sizes the window")
            else:
                w.append(
                    f"default context_tokens ({ctx}) is below the calibrated "
                    f"model-card window ({card_ctx}); it is inherited from the "
                    f"universal/default settings, not pinned in the profile. "
                    f"Raise it, or remove it so the card / auto-fit sizes it")
        mismatch = _context_pin_vram_warning(cfg)
        if mismatch:
            w.append(mismatch)
    answer = _budget_value(cfg, expected, "max_tokens_answer")
    if answer > ctx:
        w.append(f"max_tokens_answer ({answer}) exceeds "
                 f"context_tokens ({ctx}); the answer will be "
                 f"cut off by the server no matter what pedacito asks for")
    # CFG-01: auto-fit always reallocates the step/map/source budgets to the
    # window, so these checks report the projected values (never the raw
    # default that the resolved listing below replaces).
    step = _projected_value(cfg, expected, "max_tokens_step")
    if step > usable:
        w.append(f"max_tokens_step ({step}) exceeds the usable "
                 f"window (context_tokens - reserve_tokens = {usable}); a "
                 f"gather step can never finish before the window runs out")
    # ~4 chars/token is the BUDGETING ratio the tier presets and auto_fit are
    # tuned with; fit checks on live prompts use the client's calibrated ratio
    # (llm.CHARS_PER_TOKEN = 3.6 until `--doctor` measures the real one).
    gathered_chars = _projected_value(cfg, expected, "max_gathered_chars")
    gathered_tok = gathered_chars // 4
    map_tok = _projected_value(cfg, expected, "flat_map_token_budget")
    summary = _projected_value(cfg, expected, "max_tokens_summary")
    step_headroom = max(step, summary)
    if map_tok + gathered_tok + step_headroom > usable:
        w.append(f"flat_map_token_budget ({map_tok}) + gathered source "
                 f"(~{gathered_tok} tok from max_gathered_chars="
                 f"{gathered_chars}) + one step (~{step_headroom} tok) "
                 f"overflows the usable window ({usable} tok). Lower "
                 f"max_gathered_chars or flat_map_token_budget, or raise "
                 f"context_tokens if your server really has more room.")
    return w


def _budget_value(cfg: Config, expected: Config | None, key: str):
    """The value a warning should report for `key`.

    A user's explicit value is reported exactly as written (so an impossible
    pin is still called out); a default/preset/model-card value uses the
    post-auto-fit projection, because that is what the run will use.
    """
    if expected is None or _is_user_budget(cfg, key):
        return getattr(cfg, key)
    return getattr(expected, key)


def _projected_value(cfg: Config, expected: Config | None, key: str):
    """Post-auto-fit value for a budget auto_fit always reallocates."""
    if expected is None:
        return getattr(cfg, key)
    return getattr(expected, key)


def _is_user_budget(cfg: Config, key: str) -> bool:
    """CFG-01: True only for a value the user really chose.

    Internal adaptive defaults (`local-moe default`, a model card, a provider
    output cap) are not user choices even though `_is_explicit_limit` sees a
    non-"default" source; auto-fit is expected to resize them.
    """
    src = str((getattr(cfg, "sources", None) or {}).get(key, "default"))
    if not _is_explicit_limit(src):
        return False
    low = src.strip().lower()
    return not (low == "preset" or low.endswith(" default")
                or src.startswith(("model card", "max_output_tokens")))


def _effective_context_tokens(cfg: Config, expected: Config | None) -> int:
    """The window this run will actually use.

    CFG-04: with `auto_clamp_context` on, the effective window is the clamped
    one, not the (superseded) pin still written in config.toml.
    """
    try:
        raw = int(getattr(cfg, "context_tokens", 0) or 0)
    except (TypeError, ValueError):
        raw = 0
    if expected is not None and bool(getattr(cfg, "auto_clamp_context", False)):
        try:
            fitted = int(getattr(expected, "context_tokens", 0) or 0)
        except (TypeError, ValueError):
            fitted = raw
        if fitted > 0 and fitted != raw:
            return fitted
    return raw


def _context_pin_scope(cfg: Config) -> str:
    """Where an explicit `context_tokens` came from (CFG-02).

    ``"profile"`` for a pin written in the active ``[profiles.<name>]`` block,
    ``"default"`` for one inherited from ``[universal]``/the defaults, and
    ``"explicit"`` for any other user source (env, `--config`, CLI).
    """
    src = str((getattr(cfg, "sources", None) or {}).get(
        "context_tokens", "default"))
    low = src.strip().lower()
    if "profile '" in low and "explicit" in low:
        return "profile"
    if (src == "default" or low.startswith(("user config", "project config",
                                            "tier "))
            or "preset" in low):
        return "default"
    return "explicit"


def _post_auto_fit_values(cfg: Config) -> Config | None:
    """Project the budgets `auto_fit` would resolve, without touching `cfg`.

    Offline and side-effect-free: no server probe and no stderr output. Returns
    None when auto-fit cannot run for this config (e.g. missing vram_gb), in
    which case callers fall back to the raw pre-fit values.
    """
    if not bool(getattr(cfg, "auto_fit", True)):
        return None
    try:
        clone = copy.copy(cfg)
        clone.sources = dict(getattr(cfg, "sources", None) or {})
        auto_fit(clone, verbose=False, _probe=False, _quiet=True)
    except Exception:
        return None
    return clone


_GIB = 1024 ** 3


def _is_builtin_default_local_config(cfg: Config) -> bool:
    """True when the active local endpoint/model come only from built-ins.

    Used to tolerate a missing ``vram_gb`` on a fresh/default configuration
    (auto-detect hardware or warn) without weakening the explicit
    strict-hardware error for a user-configured local server/profile.
    """
    sources = getattr(cfg, "sources", None) or {}
    for key in ("base_url", "model", "provider"):
        source = str(sources.get(key, "default") or "default").strip()
        if source and source.lower() != "default":
            return False
    return True


def missing_hardware(cfg: Config) -> list[str]:
    """Mandatory hardware settings still unset; always empty for hosted APIs.

    A non-loopback LAN/Tailscale server runs on another machine, so the
    client's `vram_gb` does not describe the GPU serving the model: auto_fit
    already ignores it for those endpoints, and requiring it here would block
    every command on a profile that legitimately has none. An explicitly
    configured `context_tokens` likewise supplies the window auto_fit would
    otherwise derive from VRAM, so VRAM is not mandatory then either.
    """
    if _live("is_hosted")(cfg):
        return []
    # WP-9702: image-generation profiles have no text token budgets to fit,
    # so they never require vram_gb.
    if _cfg_is_image_profile(cfg):
        return []
    host = _endpoints._hostname(cfg.base_url)
    is_loopback = host in _endpoints._LOCAL_HOSTS
    is_lan = (not is_loopback) and _endpoints._endpoint_is_local(
        cfg.base_url, getattr(cfg, "provider", ""))
    if is_lan:
        return []
    ctx_src = str(cfg.sources.get("context_tokens", "default") or "default")
    # A model-card window also supplies the context auto_fit would derive
    # from VRAM, so it waives the VRAM requirement just like a user pin.
    if _is_explicit_limit(ctx_src) or ctx_src.startswith("model card"):
        return []
    return ["vram_gb"] if int(cfg.vram_gb or 0) <= 0 else []


def _clamp_reserve(ctx: int, reserve: int) -> int:
    """Reply headroom that still leaves a usable prompt window.

    Never more than half the window: an explicit reserve at (or above) the
    context pin used to make ``context_tokens - reserve_tokens`` zero or
    negative, so the budget math distributed tokens over a window that did not
    exist."""
    try:
        ctx = max(1, int(ctx or 1))
    except (TypeError, ValueError):
        ctx = 1
    try:
        reserve = max(0, int(reserve or 0))
    except (TypeError, ValueError):
        reserve = 0
    return min(reserve, max(1, ctx // 2))


def hardware_context_tokens(vram_gb: int, model_size_bytes: int,
                            k_cache_quant: str = "",
                            v_cache_quant: str = "",
                            kv_cache_bytes_per_token: int = 0) -> int:
    """Estimate how many context tokens fit in VRAM beside the model weights.

    System RAM is not counted (spilling is slow); 0.5 GB is kept for the
    driver/desktop. Cache bytes per token come from the shared
    `pedacito.kvcache` helper: an explicit `kv_cache_bytes_per_token`
    bypasses every heuristic, otherwise the model file size (see
    `KV_REFERENCE_TOKENS`) is scaled by the K/V quantization bits. Returns 0
    when the model does not fit; callers then keep the fallback budgets.
    """
    if model_size_bytes <= 0:
        return 0
    vram = max(0, int(vram_gb)) * _GIB
    free = vram - int(model_size_bytes) - (_GIB // 2)
    if free <= 0:
        return 0
    try:
        kv_per_token = kv_cache_mod.kv_bytes_per_token(
            kv_cache_bytes_per_token=kv_cache_bytes_per_token,
            model_size_bytes=model_size_bytes,
            k_cache_quant=k_cache_quant,
            v_cache_quant=v_cache_quant)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if kv_per_token <= 0:
        return 0
    return int(free // kv_per_token)


def _is_explicit_limit(source: str) -> bool:
    """True when a budget came from a user choice (file/profile/env/CLI).

    Presets, defaults, earlier auto_fit/auto-detected values, model-card
    fills and provider output caps are fallbacks that hardware-derived
    budgets may replace -- they are not user pins (ARCH-25). Mirrors the
    `_is_user_budget` exclusions so the three auto-tuners agree on what a
    user really chose.
    """
    if not source or source == "default" or "preset" in source:
        return False
    if source.startswith(("auto-fit", "auto-detected", "model card",
                          "max_output_tokens")):
        return False
    return not source.strip().lower().endswith(" default")


# WP-9901 A: hosted coding models advertise per-reply output limits (8k-128k
# via models.dev/signed catalog). The old bare default (3000) truncated tool
# calls mid-JSON. This is the floor we target for a coding turn when the user
# has not pinned a smaller value and the provider/catalog allows it.
HOSTED_DEFAULT_OUTPUT_TOKENS = 16384
HOSTED_MIN_OUTPUT_TOKENS = 8192


def _budget_source_is_explicit(cfg, key: str, default: int) -> bool:
    """True when ``key`` came from an explicit user/profile value.

    Mirrors :func:`_is_explicit_limit`, with one distinction for hand-built
    ``Config`` objects that set a non-default attribute directly without
    populating ``sources``: that non-default value is treated as explicit.
    """
    val = int(getattr(cfg, key, default) or default)
    src = str((getattr(cfg, "sources", None) or {}).get(key, "default")
              or "default")
    low = src.strip().lower()
    if low in ("", "default"):
        return val > 0 and val != default
    if low == "default" or "preset" in low:
        return False
    if low.startswith(("auto-fit", "auto-detected", "model card",
                       "max_output_tokens")):
        return False
    return not low.endswith(" default")


def hosted_catalog_output_tokens(cfg) -> int:
    """The provider's advertised max output tokens for ``cfg``'s model.

    Reads the cached/verified model catalog first (no network), then falls
    back to the bundled offline index when a catalog cache is absent. Returns
    0 for local endpoints, unknown models, or any catalog failure.
    """
    base = str(getattr(cfg, "base_url", "") or "")
    model = str(getattr(cfg, "model", "") or "")
    if not base or not model:
        return 0
    try:
        from .. import model_catalog
        if model_catalog.is_local_base_url(base):
            return 0
        meta = model_catalog.lookup_model_meta(
            base, model, allow_fetch=False, cfg=cfg)
        tok = int((meta or {}).get("output_tokens") or 0)
        if tok > 0:
            return tok
        # Offline deterministic fallback (same provider|model keys as the
        # catalog cache). Never fetches or writes anything.
        index = model_catalog.offline_fallback_index()
        norm = model_catalog.normalize_model_id(model)
        cands = list(model_catalog._candidate_model_ids(norm))
        if "/" in norm:
            bare = norm.split("/", 1)[1]
            for cand in model_catalog._candidate_model_ids(bare):
                if cand not in cands:
                    cands.append(cand)
        pids = list(model_catalog.provider_ids_for_base_url(base))
        if "/" in norm:
            vendor = norm.split("/", 1)[0]
            if vendor not in pids:
                pids.append(vendor)
        for pid in pids:
            for cand in cands:
                hit = index.get(f"{pid}|{cand}")
                if isinstance(hit, dict):
                    val = int(hit.get("output_tokens") or 0)
                    if val > 0:
                        return val
    except Exception:
        return 0
    return 0


def hosted_output_token_ceiling(cfg) -> int:
    """Effective hard output ceiling for a hosted model (0 = no known cap).

    Combines the configured ``max_output_tokens`` provider cap (explicit or
    auto-detected) with the catalog's advertised ``output_tokens``; the lower
    known bound wins so a request never exceeds the provider's limit.
    """
    try:
        hosted = bool(_live("is_hosted")(cfg))
    except Exception:
        try:
            hosted = bool(_endpoints.is_hosted(cfg))
        except Exception:
            hosted = False
    if not hosted:
        return 0
    caps: list[int] = []
    try:
        mot = int(getattr(cfg, "max_output_tokens", 0) or 0)
    except (TypeError, ValueError):
        mot = 0
    if mot > 0:
        caps.append(mot)
    cat = hosted_catalog_output_tokens(cfg)
    if cat > 0:
        caps.append(cat)
    return min(caps) if caps else 0


def effective_hosted_output_budget(
    cfg,
    requested: int | None = None,
    *,
    default: int = HOSTED_DEFAULT_OUTPUT_TOKENS,
) -> int:
    """Resolve the reply output-token budget sent on the wire for one turn.

    Local endpoints keep their historical behaviour exactly (``requested`` or
    ``cfg.max_tokens_answer``). Hosted endpoints resolve deterministically:

    * an explicit caller ``requested`` value wins (still bounded by the
      provider ceiling);
    * an explicit user/profile ``max_tokens_answer`` wins;
    * otherwise a hosted coding turn targets at least ``default`` (16,384),
      raised from the old 3,000 default, never above the provider ceiling;
    * the configured ``max_output_tokens`` and the model catalog's
      ``output_tokens`` bound the result (lower known cap wins).

    Hand-built ``Config`` objects with a non-default ``max_tokens_answer`` and
    no ``sources`` entry count as explicit so tests/callers that set a small
    budget directly keep it.
    """
    try:
        hosted = bool(_live("is_hosted")(cfg))
    except Exception:
        try:
            hosted = bool(_endpoints.is_hosted(cfg))
        except Exception:
            hosted = False
    if not hosted:
        raw = (requested if requested is not None
               else getattr(cfg, "max_tokens_answer", 3000))
        try:
            return max(256, int(raw or 3000))
        except (TypeError, ValueError):
            return 3000
    try:
        cfg_val = int(getattr(cfg, "max_tokens_answer", 3000) or 3000)
    except (TypeError, ValueError):
        cfg_val = 3000
    if requested is not None:
        try:
            candidate = int(requested or 0)
        except (TypeError, ValueError):
            candidate = 0
    elif _budget_source_is_explicit(cfg, "max_tokens_answer", 3000):
        candidate = cfg_val
    else:
        candidate = max(int(default), cfg_val)
    ceiling = hosted_output_token_ceiling(cfg)
    if ceiling > 0:
        candidate = min(candidate, ceiling)
    return max(256, int(candidate))


# Readable aliases for callers that resolve the budget without caring whether
# the target endpoint is hosted (local behaviour is unchanged).
effective_output_budget = effective_hosted_output_budget
resolve_effective_output_budget = effective_hosted_output_budget


def clamp_hosted_output_tokens(cfg, max_tokens) -> int:
    """Clamp a wire output budget to a hosted model's known provider ceiling.

    Never raises a budget above what the caller asked for, and leaves local
    endpoints and unknown models untouched.
    """
    try:
        n = int(max_tokens or 0)
    except (TypeError, ValueError):
        return 0
    if n <= 0:
        return n
    ceiling = hosted_output_token_ceiling(cfg)
    return min(n, ceiling) if ceiling > 0 else n


def _is_moe_config(cfg: Config) -> bool:
    """True when ``cfg`` describes a local sparse Mixture-of-Experts model.

    MoE weights can exceed VRAM and still run fast with partial CPU/RAM
    offload, so auto-fit keeps the configured window instead of treating the
    missing VRAM headroom as fatal. Detection mirrors the rest of the codebase:
    the explicit ``local-moe`` tier, :mod:`pedacito.tiers` parameter parsing
    (``a3b``/``moe``/arch metadata), then the endpoint/provider classifier.
    """
    if str(getattr(cfg, "active_tier", "") or "").strip().lower() == "local-moe":
        return True
    try:
        from .. import tiers as tiers_mod

        _total, _active, is_moe = tiers_mod.model_param_counts(cfg)
        if is_moe:
            return True
    except Exception:
        pass
    try:
        return bool(_endpoints.is_local_moe(cfg))
    except Exception:
        return False


def auto_fit(cfg: Config, verbose: bool = True, *,
             _probe: bool = True, _quiet: bool = False) -> list[str]:
    """Fit every token budget to the server's real context window.

    Built-in budgets assume a roomy window, while servers often default to a
    small one (LM Studio 8192, Ollama 4096). This shrinks budgets that do not
    fit and grows them when there is room:

      * reserve_tokens shrinks first so tiny windows keep usable space;
      * max_tokens_answer / build are clamped to what the window can hold;
      * max_gathered_chars and flat_map_token_budget split the rest so map +
        source + one step fit in (context - reserve);
      * request_max_tokens_cap clamps every max_tokens we send.

    With cfg.auto_detect_context on and no explicit context_tokens, the live
    server is probed (LM Studio native API, Lemonade /v1/models, Ollama
    /api/show) and its configured length is used; probe failures are silent.

    For local servers, `vram_gb` and the model file size feed a KV-cache
    estimate. A server-reported or user-set context length is authoritative
    (the estimate only warns when it is lower); otherwise the estimate caps the
    fallback window. Tier/default budgets are kept when the whole set fits,
    else VRAM-derived ones are used; explicit user values override both.

    Returns notes about what changed (empty = nothing). Raises ConfigError if
    `vram_gb` is missing for a local server.

    ``_probe=False`` and ``_quiet=True`` are for the offline budget projection
    `budget_warnings` uses: they skip the server/hardware probes and every
    stderr message, so projecting the post-fit budgets never has side effects.
    """
    notes: list[str] = []

    # WP-9702: an image-generator profile has no text token budgets to fit
    # and no vram_gb requirement; never mutate it or raise missing-hardware.
    if _cfg_is_image_profile(cfg):
        return []

    # max_output_tokens is a hard provider cap, honoured even with auto_fit
    # off. An auto-detected cap (a guess) must not rewrite explicit user
    # budgets; one the user set themselves does.
    mot0 = int(cfg.max_output_tokens or 0)
    mot_explicit = _is_explicit_limit(
        cfg.sources.get("max_output_tokens", "default"))
    if mot0 > 0:
        for key in ("max_tokens_answer", "max_tokens_build",
                    "max_tokens_plan", "max_tokens_step"):
            v = getattr(cfg, key)
            if v <= mot0:
                continue
            if _is_explicit_limit(cfg.sources.get(key, "default")) \
                    and not mot_explicit:
                continue
            setattr(cfg, key, mot0)
            cfg.sources[key] = f"max_output_tokens ({mot0:,})"
            notes.append(f"{key}: {v:,} -> {mot0:,}")

    if not cfg.auto_fit:
        if mot0 > 0 and verbose and notes:
            print("[config] clamped to max_output_tokens: "
                  + "; ".join(notes), file=sys.stderr)
        return notes

    # Hosted APIs have no local window: context_tokens is a declared budget,
    # so hosted runs only ever grow budgets; shrinking is reserved for
    # servers we can probe.
    hosted = _live("is_hosted")(cfg)

    ctx = cfg.context_tokens
    origin = cfg.sources.get("context_tokens", "default")
    if not hosted:
        # ARCH-25: a zero-config local run probes this machine's GPU instead
        # of crashing on vram_gb. Only loopback describes the machine running
        # the model; on a remote/headless box detection returns 0 and
        # missing_hardware still raises cleanly (LAN endpoints are exempt).
        if _probe and int(cfg.vram_gb or 0) <= 0:
            host0 = _endpoints._hostname(cfg.base_url)
            if host0 in _endpoints._LOCAL_HOSTS:
                try:
                    from .. import servers as servers_mod
                    hw_mem = servers_mod.get_hardware_memory()
                    vram = hw_mem.get("vram") or {}
                    cards = vram.get("cards") or []
                    gpu_gb = max(
                        (float(c.get("total_gb") or 0) for c in cards),
                        default=float(vram.get("total_gb") or 0))
                    gpu_whole = int(round(gpu_gb))
                    if gpu_whole > 0:
                        cfg.vram_gb = gpu_whole
                        cfg.sources["vram_gb"] = "auto-detected from hardware"
                        notes.append(
                            f"vram_gb: auto-detected {gpu_whole} GB from this "
                            "machine's GPU")
                except Exception:
                    pass
        missing = missing_hardware(cfg)
        if missing:
            if (_is_builtin_default_local_config(cfg)
                    and missing == ["vram_gb"]):
                # Default local setup on a host whose GPU could not be read:
                # keep the safe fallback budgets instead of breaking launch.
                if verbose and not _quiet:
                    print(
                        "[config warning] default local model server has no "
                        "vram_gb and no GPU VRAM could be auto-detected; "
                        "using safe fallback context budgets. Set vram_gb or "
                        "run `pedacito config --setup` to pin it.",
                        file=sys.stderr)
            else:
                raise ConfigError(
                    "auto-fit needs vram_gb for local model servers; missing: "
                    + ", ".join(missing) + ".\n"
                    "Set it in whole gigabytes of VRAM on the machine running "
                    "the model, or run `pedacito config --setup`.")
        info: dict = {}
        # A pre-set size saves a round trip and works without a live server.
        preset_size = int(cfg.model_size_bytes or 0)
        need_probe = preset_size <= 0 or (
            cfg.auto_detect_context and origin == "default")
        if need_probe and _probe:
            try:
                from ..llm import LLMClient
                info = LLMClient(cfg).model_info() or {}
            except Exception:
                info = {}
        try:
            model_bytes = int(info.get("size_bytes") or 0)
        except (TypeError, ValueError):
            model_bytes = 0
        if model_bytes <= 0:
            model_bytes = preset_size
        cfg.model_size_bytes = model_bytes
        if model_bytes > 0:
            cfg.sources.setdefault("model_size_bytes",
                                   "auto-detected from server")
            # CFG-01: a model id with no `*B*` token (Inkling-2-Mini) only
            # learns its tier from the file size auto-fit just resolved.
            # Record it so profile listings / status show a real tier, not "-".
            if not str(getattr(cfg, "active_tier", "") or ""):
                try:
                    from .. import tiers as tiers_mod
                    inferred = tiers_mod.tier_from_size_bytes(
                        model_bytes,
                        str(getattr(cfg, "model_quant", "") or ""))
                    if inferred:
                        cfg.active_tier = inferred
                except Exception:
                    pass
        # Only the configured/loaded length is safe to fit to, not the
        # model's advertised maximum (max_context_length).
        detected = info.get("context_length")
        host = _endpoints._hostname(cfg.base_url)
        is_loopback = host in _endpoints._LOCAL_HOSTS
        is_lan = (not is_loopback) and _endpoints._endpoint_is_local(
            cfg.base_url, cfg.provider)
        vram_src = cfg.sources.get("vram_gb", "default")
        vram_on_profile = (
            ("profile " in vram_src and "explicit" in vram_src)
            or vram_src.startswith(("--", "env ")))
        # When talking to a LAN server (e.g. an 8 GB laptop targeting a 24 GB
        # homelab box), `[universal] vram_gb` describes the CLIENT, not the
        # server. Unless the profile itself pinned `vram_gb`, trust the LAN
        # server's own reported context window instead of clamping with the
        # client's VRAM.
        use_vram_estimate = not (is_lan and not vram_on_profile)
        hw_ctx = (hardware_context_tokens(
                      cfg.vram_gb, model_bytes,
                      cfg.k_cache_quant, cfg.v_cache_quant,
                      int(cfg.kv_cache_bytes_per_token or 0))
                  if (model_bytes > 0 and use_vram_estimate) else 0)
        user_ctx = _is_explicit_limit(origin)
        server_ctx = None
        if detected and cfg.auto_detect_context and not user_ctx:
            server_ctx = detected
            if detected != ctx:
                notes.append(f"context: server reports {detected:,} tokens "
                             f"(config fallback was {ctx:,}); using it")
                ctx = detected
                cfg.context_tokens = ctx
                cfg.sources["context_tokens"] = "auto-detected from server"

        # The VRAM estimate caps the window only when neither the server nor
        # the user supplied a length: it is a heuristic that can be off 2-4x
        # (GQA, cache quantization), so a configured length below it only
        # produces a speed warning.
        if model_bytes > 0 and use_vram_estimate:
            size_gb = model_bytes / _GIB
            mem = f"{cfg.vram_gb} GB VRAM"
            kv_hint = ""
            if cfg.kv_cache_bytes_per_token:
                kv_hint = (f"; KV cache assumed "
                           f"{int(cfg.kv_cache_bytes_per_token) / 1024:.0f} "
                           f"KiB/token")
            elif cfg.k_cache_quant or cfg.v_cache_quant:
                kv_hint = (f"; KV cache K={cfg.k_cache_quant or 'f16'}, "
                           f"V={cfg.v_cache_quant or 'f16'}")
            if hw_ctx <= 0:
                if is_loopback and not vram_on_profile and _probe and not _quiet:
                    try:
                        from .. import servers as servers_mod
                        hw_mem = servers_mod.get_hardware_memory()
                        cards = (hw_mem.get("vram") or {}).get("cards") or []
                        gpu_gb = max(
                            (float(c.get("total_gb") or 0) for c in cards),
                            default=float((hw_mem.get("vram") or {}).get(
                                "total_gb") or 0))
                        gpu_whole = int(round(gpu_gb))
                        if gpu_whole > int(cfg.vram_gb or 0):
                            print(
                                f"[config warning] vram_gb is {cfg.vram_gb}, "
                                f"but this machine's GPU reports {gpu_whole} "
                                f"GB VRAM -- set vram_gb = {gpu_whole} in "
                                "config.toml so auto-fit does not under-size "
                                "context and reply budgets.",
                                file=sys.stderr)
                    except Exception:
                        pass
                # No VRAM headroom: the fallback window is a guess, not a
                # measurement. When the server reports a real window, clamp
                # to it (BUG-209) -- deriving 200k-char source budgets from a
                # 262k fallback the hardware cannot hold produces oversized
                # prompts. Budgets below are derived from the clamped value.
                try:
                    det = int(detected) if detected else 0
                except (TypeError, ValueError):
                    det = 0
                moe_model = _is_moe_config(cfg)
                if 0 < det < ctx:
                    if moe_model:
                        notes.append(
                            f"memory: {size_gb:.1f} GB MoE exceeds {mem} "
                            f"(partial RAM offload); clamping the fallback "
                            f"window {ctx:,} -> {det:,} (server-reported) so "
                            f"the budgets stay honest{kv_hint}")
                    else:
                        notes.append(
                            f"memory: model is {size_gb:.1f} GB and {mem} "
                            f"leaves no room after the 0.5 GB system "
                            f"reserve; clamping the fallback window "
                            f"{ctx:,} -> {det:,} (server-reported) so the "
                            f"budgets stay honest{kv_hint}")
                    ctx = det
                    cfg.context_tokens = ctx
                    cfg.sources["context_tokens"] = (
                        "auto-fit (no VRAM headroom; server window)")
                else:
                    if moe_model:
                        notes.append(
                            f"memory: {size_gb:.1f} GB MoE exceeds {mem} "
                            f"(partial RAM offload); keeping the configured/"
                            f"fallback window ({ctx:,} tokens){kv_hint}")
                    else:
                        notes.append(
                            f"memory: model is {size_gb:.1f} GB and {mem} "
                            f"leaves no room after the 0.5 GB system "
                            f"reserve; keeping the configured/fallback window "
                            f"({ctx:,} tokens){kv_hint}")
            else:
                notes.append(
                    f"memory: model {size_gb:.1f} GB on {mem} leaves about "
                    f"{hw_ctx:,} context tokens (0.5 GB kept for the "
                    f"system{kv_hint})")
                # CFG-04: when `auto_clamp_context` is on, the clamp below
                # already sizes this run to the hardware. Printing the "the KV
                # cache will spill" mismatch here contradicted the clamped
                # window the resolved listing shows right afterwards.
                will_clamp = (bool(getattr(cfg, "auto_clamp_context", False))
                              and oversized_context_pin(cfg))
                if user_ctx:
                    new_ctx = ctx
                    if hw_ctx < ctx:
                        mismatch = (
                            f"configured context is {ctx:,} tokens but {mem} "
                            f"fits about {hw_ctx:,} for this model; the KV "
                            f"cache will spill to system RAM and tokens/sec "
                            f"will drop. Fix: lower context_tokens to "
                            f"~{hw_ctx:,} (or remove the pin and let auto-fit "
                            f"size it), free VRAM / pick a smaller model if "
                            f"you need the longer window, or use a hosted "
                            f"profile as fallback; run "
                            f"{_calibrate_command(cfg)} to re-measure it")
                        if will_clamp:
                            notes.append(
                                f"context: auto_clamp_context sizes this run "
                                f"to {hw_ctx:,} tokens; config.toml keeps the "
                                f"pinned value")
                        else:
                            notes.append("warning: " + mismatch)
                            # --resolved runs auto_fit(verbose=False); a
                            # hardware mismatch is actionable, so surface it
                            # regardless.
                            if not _quiet:
                                print(f"[config warning] {mismatch}",
                                      file=sys.stderr)
                    else:
                        notes.append(
                            f"context: keeping configured {ctx:,} (fits the "
                            f"VRAM estimate)")
                elif server_ctx:
                    new_ctx = server_ctx
                    if hw_ctx < server_ctx:
                        notes.append(
                            f"warning: server is configured for {server_ctx:,} "
                            f"tokens but the VRAM estimate only fits about "
                            f"{hw_ctx:,} -- the KV cache will spill to system "
                            f"RAM and tokens/sec will drop. Fix: lower the "
                            f"server's context length (LM Studio 'Context "
                            f"length' / Ollama num_ctx / Lemonade model "
                            f"settings), free VRAM or pick a smaller model, "
                            f"set k_cache_quant/v_cache_quant to match the "
                            f"server, or use a hosted profile as fallback")
                    else:
                        notes.append(
                            f"context: keeping {ctx:,} (fits the VRAM estimate)")
                else:
                    new_ctx = hw_ctx
                    if new_ctx < ctx:
                        notes.append(
                            f"context: VRAM estimate {new_ctx:,} < fallback "
                            f"{ctx:,}; using {new_ctx:,} so the KV cache stays in "
                            f"VRAM")
                    elif new_ctx > ctx:
                        notes.append(
                            f"context: VRAM estimate {new_ctx:,} > fallback "
                            f"{ctx:,}; using {new_ctx:,}")
                    else:
                        notes.append(
                            f"context: keeping {ctx:,} (fits the VRAM estimate)")
                if new_ctx != ctx:
                    ctx = new_ctx
                    cfg.context_tokens = ctx
                    cfg.sources["context_tokens"] = (
                        f"auto-fit (VRAM: {mem}, model {size_gb:.1f} GB)")
        elif model_bytes <= 0:
            notes.append(
                "memory: server did not report the model file size; using "
                "the server/fallback window without a VRAM estimate")

        if clamp_context_to_hardware(cfg) > 0:
            # CFG-02: the opt-in clamp runs AFTER the mismatch warning above,
            # so the run is honest about what changed and why. `ctx` and the
            # derived budgets below all use the clamped window; the file on
            # disk still holds the user's pin.
            ctx = int(cfg.context_tokens)
            notes.append(
                f"context_tokens: clamped to {ctx:,} for this run "
                f"(auto_clamp_context: the pin exceeded the local VRAM "
                f"estimate by more than {CONTEXT_CLAMP_RATIO:g}x; "
                f"config.toml is unchanged)")
            if not _quiet:
                print(f"[config warning] auto_clamp_context: using "
                      f"{ctx:,} context tokens for this run; the pinned value "
                      f"exceeds the local VRAM estimate by more than "
                      f"{CONTEXT_CLAMP_RATIO:g}x and config.toml was not "
                      f"modified", file=sys.stderr)

    def setv(key: str, value):
        cur = getattr(cfg, key)
        if cur == value:
            return
        src = cfg.sources.get(key, "default")
        # Explicit user values are only clamped when bigger than the window.
        if _is_explicit_limit(src) and value < cur:
            hard_max = max(1, ctx - 1)
            if cur <= hard_max:
                return          # user set it and it still fits -- leave it
        # Hosted runs are grow-only.
        if hosted and value < cur:
            return
        setattr(cfg, key, value)
        if key == "max_gathered_chars" and value < cur:
            reason = _localized(
                "loop.budget.max_gathered_reason",
                "capped so the project map, gathered source and reply fit "
                "the {context}-token window",
                context=f"{ctx:,}")
            cfg.sources[key] = (
                f"auto-fit (max_gathered_chars {reason}; override: "
                "max_gathered_chars / PEDACITO_MAX_GATHERED_CHARS)")
            notes.append(
                f"{key}: {cur:,} -> {value:,} chars ({reason}). "
                + _max_gathered_override_hint())
        else:
            cfg.sources[key] = f"auto-fit (window {ctx:,} tok)"
            notes.append(f"{key}: {cur:,} -> {value:,}")

    # Reserve: needs at least ~512 tokens of reply room; ideally >= answer.
    reserve = min(cfg.reserve_tokens, max(512, ctx // 4))
    setv("reserve_tokens", reserve)
    if not hosted:
        # CFG-02: a reserve can never consume the whole window -- not even an
        # explicit one. An 8192 reserve on an 8192 pin leaves 0 prompt tokens
        # and makes every derived budget meaningless; keep half the window.
        reserve_cap = _clamp_reserve(ctx, cfg.reserve_tokens)
        if cfg.reserve_tokens > reserve_cap:
            before = cfg.reserve_tokens
            cfg.reserve_tokens = reserve_cap
            cfg.sources["reserve_tokens"] = f"auto-fit (window {ctx:,} tok)"
            notes.append(
                f"reserve_tokens: {before:,} -> {reserve_cap:,} (kept "
                f"context_tokens - reserve_tokens usable)")
        usable = max(1, ctx - cfg.reserve_tokens)
    else:
        # Hosted runs are grow-only and have no local window to protect.
        usable = max(ctx - cfg.reserve_tokens, ctx // 2)

    # Per-request output caps must fit inside the window itself.
    cap = max(256, min(cfg.request_max_tokens_cap, usable))
    setv("request_max_tokens_cap", cap)

    mot = int(cfg.max_output_tokens or 0)

    # Hardware-derived budgets: tier/default values are floors while the whole
    # set fits the window, else the calculated allocation wins. Explicit user
    # values override both, subject to the window's physical cap.
    if not hosted and model_bytes > 0:
        # The VRAM estimate only caps the window when neither the server nor
        # the user supplied one. When hw_ctx <= 0 (e.g. 9B model on 6 GB VRAM
        # with partial offload), use the resolved window `ctx` rather than 0
        # so derived budgets never collapse to zero (WP-9105).
        if server_ctx or user_ctx or hw_ctx <= 0:
            calc_ctx = ctx
        else:
            calc_ctx = min(hw_ctx, ctx)
        calc_reserve = min(cfg.reserve_tokens, max(512, calc_ctx // 4))
        calc_usable = max(calc_ctx - calc_reserve, calc_ctx // 2)
        calc_step = max(512, min(4096, calc_usable // 8))
        calc_summary = max(160, min(400, calc_step // 4))
        calc_answer = max(min(1500, max(256, calc_usable // 2)),
                          min(24000, calc_usable * 7 // 20))
        calc_build = max(4000, min(32000, calc_usable * 6 // 10))
        calc_plan = max(1200, min(8000, calc_usable // 6))
        if mot > 0:
            calc_step = min(calc_step, mot)
            calc_answer = min(calc_answer, mot)
            calc_build = min(calc_build, mot)
            calc_plan = min(calc_plan, mot)

        def want(key: str, calculated: int) -> int:
            """max(tier/default, calculated); explicit user values win."""
            cur = getattr(cfg, key)
            if _is_explicit_limit(cfg.sources.get(key, "default")):
                return cur
            return max(cur, calculated)

        # Calculated map/source budgets for the VRAM window. On tight 4k-8k
        # windows, do not let a 1500-token map floor starve gathered source.
        calc_prompt_room = max(calc_usable - calc_answer, 256)
        map_floor = 1500 if calc_prompt_room >= 4500 else 256
        calc_map = max(map_floor, min(12000, calc_prompt_room // 3))
        calc_map = min(calc_map, max(256, calc_prompt_room - 256))
        calc_gathered = max(calc_prompt_room - calc_map, 256) * 4

        want_step = want("max_tokens_step", calc_step)
        want_summary = want("max_tokens_summary", calc_summary)
        want_answer = want("max_tokens_answer", calc_answer)
        want_build = want("max_tokens_build", calc_build)
        want_plan = want("max_tokens_plan", calc_plan)
        want_map = want("flat_map_token_budget", calc_map)
        want_gathered = want("max_gathered_chars", calc_gathered)

        # Tier/default floors are only safe if the answer prompt fits.
        floors_fit = (want_answer + want_map + want_gathered // 4 <= usable
                      and want_step <= max(128, usable // 2))
        if not floors_fit:
            def or_calculated(key: str, calculated: int) -> int:
                cur = getattr(cfg, key)
                if _is_explicit_limit(cfg.sources.get(key, "default")):
                    return cur
                return calculated
            want_answer = or_calculated("max_tokens_answer", calc_answer)
            want_build = or_calculated("max_tokens_build", calc_build)
            want_plan = or_calculated("max_tokens_plan", calc_plan)
            want_map = or_calculated("flat_map_token_budget", calc_map)
            want_gathered = or_calculated("max_gathered_chars", calc_gathered)
            notes.append(
                "budgets: tier/default floors do not all fit the VRAM "
                "window; using the calculated allocation")

        step_v = min(want_step, max(128, usable // 2))
        summary_v = min(want_summary, max(64, step_v // 3))
        answer_v = min(want_answer, cap, max(256, usable - 256))
        build_v = min(want_build, cap, max(256, usable - 256))
        plan_v = min(want_plan, cap, max(256, usable - 256))

        # Leave room for map + gathered source in the answer prompt.
        prompt_room = max(usable - answer_v, 256)
        map_v = min(want_map, max(256, prompt_room - 256))
        gathered_cap = max(1024, (prompt_room - map_v) * 4)
        gathered_v = min(want_gathered, gathered_cap, 200000)

        targets = (
            ("max_tokens_step", step_v),
            ("max_tokens_summary", summary_v),
            ("max_tokens_answer", answer_v),
            ("max_tokens_build", build_v),
            ("max_tokens_plan", plan_v),
            ("flat_map_token_budget", map_v),
            ("max_gathered_chars", gathered_v),
        )
        changed = False
        for key, value in targets:
            cur = getattr(cfg, key)
            if cur == value:
                continue
            setattr(cfg, key, value)
            if key == "max_gathered_chars":
                if int(value) <= 1024:
                    reason = _localized(
                        "loop.budget.max_gathered_safety_floor",
                        "capped to the 1,024-character safety minimum "
                        "because the project map and reply leave almost no "
                        "room in the {context}-token window",
                        context=f"{ctx:,}")
                else:
                    reason = _localized(
                        "loop.budget.max_gathered_reason",
                        "capped so the project map, gathered source and "
                        "reply fit the {context}-token window",
                        context=f"{ctx:,}")
                cfg.sources[key] = (
                    f"auto-fit (hardware budget, window {ctx:,} tok; "
                    "override: max_gathered_chars / "
                    "PEDACITO_MAX_GATHERED_CHARS)")
                notes.append(
                    f"max_gathered_chars: {cur:,} -> {value:,} chars "
                    f"({reason}). " + _max_gathered_override_hint())
            else:
                cfg.sources[key] = (
                    f"auto-fit (hardware budget, window {ctx:,} tok)")
                notes.append(f"{key}: {cur:,} -> {value:,} (hardware)")
            changed = True
        if changed and floors_fit:
            notes.append(
                "tier/default budgets were used as floors; hardware raised "
                "them where it had room, and explicit user values won")
    else:
        # No model size or a hosted API: keep tier/default values and only
        # clamp what cannot fit (setv never shrinks hosted budgets).
        step_ceiling = max(128, usable // 2)
        if cfg.max_tokens_step > step_ceiling:
            setv("max_tokens_step", step_ceiling)
        summary_ceiling = max(64, min(cfg.max_tokens_summary,
                                      step_ceiling // 3))
        if cfg.max_tokens_summary != summary_ceiling:
            setv("max_tokens_summary", summary_ceiling)

        # Answer/build budgets: never ask for more than fits after the prompt.
        answer_room = max(1, usable - 256)
        setv("max_tokens_answer", min(cfg.max_tokens_answer, cap, answer_room))
        setv("max_tokens_build", min(cfg.max_tokens_build, cap, answer_room))
        setv("max_tokens_plan", min(cfg.max_tokens_plan, cap, answer_room))

        # Provider per-message output ceiling: clamp reply budgets to it
        # (setv leaves explicit budgets alone unless the cap is user-set).
        if mot > 0:
            for key in ("max_tokens_answer", "max_tokens_build",
                        "max_tokens_plan", "max_tokens_step"):
                v = getattr(cfg, key)
                if v > mot:
                    before = v
                    setv(key, mot)
                    if getattr(cfg, key) != before:
                        cfg.sources[key] = (
                            f"auto-fit (max_output_tokens {mot:,})")

        # Map + gathered source share the rest of the window. 4 chars/token.
        left = max(usable - max(cfg.max_tokens_step, cfg.max_tokens_summary),
                   512)
        map_tok = min(cfg.flat_map_token_budget, max(400, left // 3))
        setv("flat_map_token_budget", map_tok)
        gathered_tok = max(left - map_tok, 256)
        setv("max_gathered_chars", min(cfg.max_gathered_chars,
                                       gathered_tok * 4))

    # ARCH-25: a large resolved window (>=64k) deserves large source budgets
    # even on a small-tier model; the tight 4B-14B defaults stay for small
    # windows. Compaction thresholds already follow the live window through
    # tiers.resolve_model_band.
    if ctx >= 65536 and not hosted:
        _scale_large_context_budgets(cfg, ctx, usable, notes)

    # ARCH-25: a measured prefill speed plus max_prefill_seconds cap the
    # prompt budget so the first token arrives within the user's patience
    # window. Applied last so it wins over the large-context growth.
    prefill_cap = _prefill_prompt_cap(cfg)
    if prefill_cap > 0:
        map_tok = int(cfg.flat_map_token_budget or 0)
        gathered = int(cfg.max_gathered_chars or 0)
        if map_tok + gathered // 4 > prefill_cap:
            new_map = map_tok
            if new_map > prefill_cap - 256:
                new_map = max(256, prefill_cap // 3)
            new_gathered = max(0, prefill_cap - new_map) * 4
            for key, val in (("flat_map_token_budget", new_map),
                             ("max_gathered_chars", new_gathered)):
                cur = int(getattr(cfg, key) or 0)
                if val >= cur:
                    continue
                if _is_explicit_limit(cfg.sources.get(key, "default")):
                    continue
                setattr(cfg, key, val)
                cfg.sources[key] = f"auto-fit (prefill cap {prefill_cap:,} tok)"
                notes.append(
                    f"{key}: {cur:,} -> {val:,} (max_prefill_seconds)")

    if not hosted:
        # Final pass: every reply budget must leave room for the prompt
        # (llama.cpp 400s when prompt + max_tokens > n_ctx; Ollama truncates).
        hard_cap = max(128, ctx - 512)
        for key in ("max_tokens_step", "max_tokens_summary", "max_tokens_answer",
                    "max_tokens_build", "max_tokens_plan"):
            v = getattr(cfg, key)
            if v > hard_cap:
                setv(key, hard_cap)
        # WP-8106: clean final clamp against the USABLE window
        # (context_tokens - reserve_tokens). A reply budget above it can
        # never complete with the prompt headroom reserve_tokens holds back,
        # so even an explicit value is clamped (with a note saying why).
        usable_cap = max(128, ctx - cfg.reserve_tokens)
        for key in ("max_tokens_step", "max_tokens_summary", "max_tokens_answer",
                    "max_tokens_build", "max_tokens_plan"):
            v = getattr(cfg, key)
            if v > usable_cap:
                setattr(cfg, key, usable_cap)
                cfg.sources[key] = (
                    f"auto-fit (clamped to context_tokens - reserve_tokens "
                    f"= {usable_cap:,})")
                notes.append(
                    f"{key}: {v:,} -> {usable_cap:,} (clamped to "
                    f"context_tokens - reserve_tokens)")

    if notes and verbose:
        print("[auto-fit] " + "; ".join(notes), file=sys.stderr)
    return notes


def _prefill_prompt_cap(cfg) -> int:
    """Prompt-token ceiling implied by ``max_prefill_seconds`` and a measured
    prefill speed (model card). 0 when either is unset."""
    try:
        secs = float(getattr(cfg, "max_prefill_seconds", 0) or 0)
    except (TypeError, ValueError):
        secs = 0.0
    if secs <= 0:
        return 0
    speed = 0.0
    card = getattr(cfg, "_card", None)
    if isinstance(card, dict):
        try:
            speed = float(card.get("prefill_tok_per_s")
                          or (card.get("measured") or {}).get(
                              "prefill_tok_per_s") or 0)
        except (TypeError, ValueError):
            speed = 0.0
    if speed <= 0:
        try:
            speed = float(getattr(cfg, "prefill_tok_per_s", 0) or 0)
        except (TypeError, ValueError):
            speed = 0.0
    if speed <= 0:
        return 0
    return max(256, int(secs * speed))


def _scale_large_context_budgets(cfg, ctx: int, usable: int,
                                 notes: list) -> None:
    """Grow source/read budgets for a >=64k window (local or hosted).

    Only non-explicit values grow, and nothing ever shrinks here. The map and
    gathered-source budgets share the prompt room left by the answer budget;
    read lines scale with the window (300 at 64k up to 800 at 256k+).
    """
    answer = int(getattr(cfg, "max_tokens_answer", 0) or 0)
    prompt_room = max(usable - answer, 512)
    want_map = min(16000, max(int(cfg.flat_map_token_budget or 0),
                              prompt_room // 3))
    want_gathered = min(200000, max(int(cfg.max_gathered_chars or 0),
                                    max(prompt_room - want_map, 256) * 4))
    want_lines = min(800, max(int(cfg.max_read_lines or 0),
                              300 + max(0, ctx - 65536) // 256))
    for key, val in (("flat_map_token_budget", want_map),
                     ("max_gathered_chars", want_gathered),
                     ("max_read_lines", want_lines)):
        cur = int(getattr(cfg, key) or 0)
        if val <= cur:
            continue
        if _is_explicit_limit(cfg.sources.get(key, "default")):
            continue
        setattr(cfg, key, val)
        cfg.sources[key] = f"auto-fit (large context {ctx:,} tok)"
        notes.append(f"{key}: {cur:,} -> {val:,} (large context)")


EXECUTION_MODES = ("two_phase", "interleaved", "direct", "micro_step",
                   "deep_refactor")

# Task-complexity and constrained-local thresholds used by the deterministic
# auto selector. They are module-level so tests/fixtures can assert the exact
# decision boundaries without parsing rationale prose.
CONSTRAINED_MODEL_MIN_B = 2.5
CONSTRAINED_MODEL_MAX_B = 9.5
TIGHT_CONTEXT_TOKENS = 16_384
CAPABLE_CONTEXT_TOKENS = 32_768
DEEP_CONTEXT_TOKENS = 65_536
LOW_EDIT_FIDELITY = 0.5

_COMPLEX_TASK_RE = re.compile(
    r"\b(?:refactor\w*|architect\w*|migrat\w*|redesign\w*|reorgani[sz]\w*|"
    r"restructur\w*|multi[- ]?file|across (?:the )?(?:codebase|repo|files|"
    r"modules)|throughout (?:the )?(?:codebase|repo|project)|dependency|"
    r"dependencies|impact map|extract (?:a |the )?module|split (?:into )?"
    r"modules?|rename across|extends? modules?)\b", re.I)
_FILE_TOKEN_RE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|"
    r"rb|php|c|h|cpp|hpp|cs|kt|swift|json|toml|yaml|yml|md|txt|sql|sh|css|"
    r"html|xml|ini|cfg|conf))", re.I)
_BOUNDED_TASK_RE = re.compile(
    r"\b(?:fix|typo|threshold|function|method|symbol|class|constant|value|"
    r"line|bug|single|rename|adjust|tweak|correct)\b", re.I)


@dataclass
class LoopDecision:
    """Canonical, deterministic loop-selection result for UI/CLI/trace."""

    mode: str
    rationale: str
    signals: dict = field(default_factory=dict)
    override_applied: bool = False
    fallback_from: str = ""

    @property
    def selected_loop(self) -> str:
        return self.mode

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "selected_loop": self.mode,
            "rationale": self.rationale,
            "signals": dict(self.signals or {}),
            "override_applied": self.override_applied,
            "fallback_from": self.fallback_from,
        }


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


def _safe_float(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _resolve_card(cfg, card) -> dict | None:
    if isinstance(card, dict):
        return card
    stored = getattr(cfg, "_card", None)
    if isinstance(stored, dict):
        return stored
    try:
        from .. import modelcard
        loaded = modelcard.load(cfg)
        return loaded if isinstance(loaded, dict) else None
    except Exception:
        return None


def _card_grammar_only(card) -> bool:
    if not isinstance(card, dict):
        return False
    choices = card.get("choices") or {}
    if not isinstance(choices, dict):
        return False
    if str(choices.get("tool_mode") or "").strip().lower() != "grammar":
        return False
    measured = card.get("measured") or {}
    native = measured.get("tool_choice_native") if isinstance(measured, dict) else None
    if native is None:
        return True
    try:
        return float(native) < 0.85
    except (TypeError, ValueError):
        return True


def _card_native_reliable(card) -> bool:
    if not isinstance(card, dict) or card.get("_needs_recalibrate"):
        return False
    choices = card.get("choices") or {}
    if not isinstance(choices, dict):
        return False
    if str(choices.get("tool_mode") or "").strip().lower() != "native":
        return False
    measured = card.get("measured") or {}
    native = measured.get("tool_choice_native") if isinstance(measured, dict) else None
    if native is None:
        return True
    try:
        return float(native) >= 0.85
    except (TypeError, ValueError):
        return False


def _card_edit_fidelity(card):
    if not isinstance(card, dict):
        return None
    for container in (card.get("measured") or {}, card,
                      card.get("choices") or {}):
        if not isinstance(container, dict):
            continue
        for key in ("edit_format_structured", "edit_accuracy",
                    "edit_fidelity"):
            if key in container and container.get(key) is not None:
                val = _safe_float(container.get(key))
                if val is not None:
                    return val
    return None


def _effective_context_info(cfg, card) -> tuple[int, bool]:
    """Return ``(effective_context, has_local_context_evidence)``.

    A ``cfg.context_tokens`` value counts as evidence only when it came from
    an explicit/measured source or differs from the built-in 8192 default; a
    calibrated card's ``choices.context_tokens`` is measured evidence.
    """
    sources = getattr(cfg, "sources", None)
    source = (str(sources.get("context_tokens", "default") or "default")
              if isinstance(sources, dict) else "default")
    low = source.strip().lower()
    explicit = (_is_explicit_limit(source)
                or low.startswith(("auto-detected", "model card", "auto-fit")))
    cfg_ctx = _safe_int(getattr(cfg, "context_tokens", 0), 0)
    card_ctx = 0
    if isinstance(card, dict):
        choices = card.get("choices") or {}
        if isinstance(choices, dict):
            card_ctx = _safe_int(choices.get("context_tokens"), 0)
        if card_ctx <= 0:
            card_ctx = _safe_int(card.get("context_tokens"), 0)
        if card_ctx <= 0:
            measured = card.get("measured") or {}
            if isinstance(measured, dict):
                card_ctx = _safe_int(measured.get("context_tokens"), 0)
    if card_ctx > 0 and not explicit:
        return card_ctx, True
    if cfg_ctx > 0:
        return cfg_ctx, bool(explicit or cfg_ctx != 8192)
    if card_ctx > 0:
        return card_ctx, True
    return 0, False


def _model_family_name(cfg, card) -> str:
    if isinstance(card, dict):
        choices = card.get("choices") or {}
        if isinstance(choices, dict):
            for key in ("arch_family", "arch_library", "family"):
                val = choices.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        for key in ("arch_family", "arch_library", "family"):
            val = card.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    model = str(getattr(cfg, "model", "") or "").strip()
    if model:
        try:
            from .. import arch_defaults
            arch = arch_defaults.match_arch(model)
            if isinstance(arch, dict) and arch.get("family"):
                return str(arch["family"])
        except Exception:
            pass
    return model


def _task_complexity(task: str) -> str:
    text = str(task or "").strip()
    if not text:
        return "unknown"
    low = text.lower()
    if _COMPLEX_TASK_RE.search(low):
        return "complex"
    files = list(dict.fromkeys(m.group(1) for m in _FILE_TOKEN_RE.finditer(text)))
    if len(files) >= 3:
        return "complex"
    if files:
        return "bounded"
    if _BOUNDED_TASK_RE.search(low):
        return "bounded"
    if len(re.findall(r"[A-Za-z0-9_]+", text)) <= 8:
        return "bounded"
    return "unknown"


def _signal_headroom_mb(cfg, resources, key: str, attrs: tuple[str, ...],
                        gb_attrs: tuple[str, ...] = ()):
    if isinstance(resources, dict):
        for k in (key, key.replace("_headroom_mb", "_free_mb"),
                  key.replace("_headroom_mb", "_mb")):
            if k in resources and resources.get(k) is not None:
                return _safe_float(resources.get(k))
    for attr in attrs:
        val = getattr(cfg, attr, None)
        if val is not None:
            num = _safe_float(val)
            if num is not None:
                return num
    for attr in gb_attrs:
        val = getattr(cfg, attr, None)
        if val is not None:
            num = _safe_float(val)
            if num is not None and num > 0:
                return num * 1024.0
    return None


def select_execution_loop(cfg, *, task: str = "", card=None,
                          resources=None, override=None) -> LoopDecision:
    """Deterministically select one execution loop for this config/task.

    Offline and side-effect free: no server probes, no hardware probes, no
    model calls. Explicit overrides always win; unknown/empty explicit values
    preserve the historical ``two_phase`` safe fallback.
    """
    task_text = str(task or "")
    resolved_card = _resolve_card(cfg, card)
    hosted = False
    local_moe = False
    try:
        hosted = bool(_live("is_hosted")(cfg))
    except Exception:
        hosted = False
    try:
        local_moe = (not hosted) and bool(_endpoints.is_local_moe(cfg))
    except Exception:
        local_moe = False
    band = None
    try:
        from .. import tiers
        band = tiers.resolve_model_band(
            cfg, card=resolved_card if isinstance(resolved_card, dict) else None)
    except Exception:
        band = None
    band_name = str(getattr(band, "band", "") or "")
    model_tier = str(getattr(band, "legacy_tier", "") or
                     getattr(cfg, "active_tier", "") or
                     getattr(cfg, "tier", "") or "").strip().lower()
    if band_name == "hosted":
        hosted = True
    if model_tier == "local-moe":
        local_moe = True
    total_b = active_b = 0.0
    is_moe = False
    try:
        from .. import tiers
        total_b, active_b, is_moe = tiers.model_param_counts(cfg)
    except Exception:
        pass
    effective_context, context_evidence = _effective_context_info(
        cfg, resolved_card)
    grammar_only = (_card_grammar_only(resolved_card)
                    or (resolved_card is None and _grammar_only_card(cfg)))
    calibrated_native = _card_native_reliable(resolved_card)
    if not calibrated_native and resolved_card is None:
        calibrated_native = _calibrated_native(cfg)
    config_tool_mode = str(getattr(cfg, "tool_mode", "") or "").strip().lower()
    native_tools = bool(
        not grammar_only and (
            hosted or local_moe or calibrated_native
            or config_tool_mode == "native"))
    native_verified = bool(
        not grammar_only and (
            hosted or local_moe or calibrated_native or native_tools))
    edit_fidelity = _card_edit_fidelity(resolved_card)
    edit_ratchet = bool(getattr(cfg, "edit_ratchet", True))
    model_family = _model_family_name(cfg, resolved_card)
    complexity = _task_complexity(task_text)
    vram_headroom = _signal_headroom_mb(
        cfg, resources, "vram_headroom_mb",
        ("vram_headroom_mb", "vram_free_mb"),
        ("vram_gb", "vram_free_gb"))
    ram_headroom = _signal_headroom_mb(
        cfg, resources, "ram_headroom_mb",
        ("ram_headroom_mb", "ram_free_mb"),
        ("ram_gb", "ram_free_gb"))

    signals: dict = {
        "model": str(getattr(cfg, "model", "") or ""),
        "model_tier": model_tier,
        "model_band": band_name,
        "model_family": model_family,
        "model_params_b": round(float(total_b or 0.0), 2),
        "effective_context": int(effective_context),
        "native_tools": bool(native_tools),
        "edit_fidelity": (round(float(edit_fidelity), 4)
                          if edit_fidelity is not None else None),
        "task_complexity": complexity,
        "vram_headroom_mb": vram_headroom,
        "ram_headroom_mb": ram_headroom,
        "edit_ratchet": edit_ratchet,
        "hosted": bool(hosted),
        "local_moe": bool(local_moe),
        "context_evidence": bool(context_evidence),
    }

    # Explicit override precedence: call arg first, then cfg.execution_mode.
    explicit_raw = override if override is not None else getattr(
        cfg, "execution_mode", "auto")
    explicit = str(explicit_raw if explicit_raw is not None else "").strip().lower()
    if explicit in EXECUTION_MODES:
        return LoopDecision(
            mode=explicit,
            rationale=f"explicit override: {explicit}",
            signals=signals,
            override_applied=True,
            fallback_from="",
        )
    if explicit == "auto":
        pass
    elif explicit == "":
        # An empty cfg.execution_mode keeps the historical two_phase default;
        # an empty explicit override argument is treated as auto.
        if override is None:
            return LoopDecision(
                mode="two_phase",
                rationale="empty execution_mode fallback: two_phase",
                signals=signals,
                override_applied=False,
                fallback_from="",
            )
    else:
        return LoopDecision(
            mode="two_phase",
            rationale=f"unknown execution_mode {explicit!r}; falling back to two_phase",
            signals=signals,
            override_applied=False,
            fallback_from=explicit,
        )

    constrained_reasons: list[str] = []
    if not hosted and not local_moe:
        # A tight context is only evidence of a constrained *local* model when
        # the model itself is classifiable (size band or explicit tier). An
        # unclassifiable local/loopback model with the starter 8192 default
        # keeps the safe two_phase fallback.
        model_known = bool(
            float(total_b or 0.0) > 0.0
            or model_tier in ("tiny", "small", "medium", "large",
                              "local-moe", "hosted")
            or band_name in ("15b-39b", "40b+", "hosted")
            or effective_context > 16384 and context_evidence)
        if CONSTRAINED_MODEL_MIN_B <= float(total_b or 0.0) <= CONSTRAINED_MODEL_MAX_B:
            constrained_reasons.append(
                f"4B-9B model ({float(total_b):g}B)")
        if context_evidence and 0 < effective_context <= TIGHT_CONTEXT_TOKENS \
                and model_known:
            constrained_reasons.append(
                f"context={effective_context}<=16384")
        if edit_fidelity is not None and edit_fidelity < LOW_EDIT_FIDELITY:
            constrained_reasons.append(
                f"low edit_fidelity={edit_fidelity:g}")
    if constrained_reasons:
        detail = "; ".join(constrained_reasons)
        if edit_ratchet:
            return LoopDecision(
                mode="micro_step",
                rationale=f"constrained local: {detail}",
                signals=signals,
                override_applied=False,
                fallback_from="",
            )
        return LoopDecision(
            mode="two_phase",
            rationale=f"constrained local: {detail}; edit_ratchet disabled -> two_phase",
            signals=signals,
            override_applied=False,
            fallback_from="",
        )

    capable = bool(
        not grammar_only and (
            native_verified or hosted or local_moe
            or band_name in ("40b+", "hosted")
            or model_tier in ("large", "local-moe", "hosted")
            or float(total_b or 0.0) >= 40.0))

    if (effective_context >= DEEP_CONTEXT_TOKENS
            and complexity == "complex" and capable):
        return LoopDecision(
            mode="deep_refactor",
            rationale=(f"capable high-context ({effective_context}>=65536) "
                       f"+ complex task"),
            signals=signals,
            override_applied=False,
            fallback_from="",
        )

    if (effective_context >= CAPABLE_CONTEXT_TOKENS
            and complexity == "bounded" and capable):
        return LoopDecision(
            mode="direct",
            rationale=(f"capable model + bounded task at "
                       f"{effective_context}>=32768 context"),
            signals=signals,
            override_applied=False,
            fallback_from="",
        )

    if native_verified:
        return LoopDecision(
            mode="interleaved",
            rationale="ambiguous/mid-tier with native tools verified",
            signals=signals,
            override_applied=False,
            fallback_from="",
        )
    return LoopDecision(
        mode="two_phase",
        rationale="ambiguous/mid-tier without calibrated native tools; safe two_phase default",
        signals=signals,
        override_applied=False,
        fallback_from="",
    )


def resolve_execution_mode(cfg) -> str:
    """The execution loop a config actually runs.

    Explicit modes pass through unchanged. ``auto`` delegates to
    :func:`select_execution_loop` with the current task when one is attached
    to the config (``cfg._current_task``); unknown/empty values keep the
    historical ``two_phase`` safe fallback.
    """
    task = str(getattr(cfg, "_current_task", "") or "")
    return select_execution_loop(cfg, task=task).mode


def _grammar_only_card(cfg) -> bool:
    """True when the model card says this model only works in grammar mode.

    A card whose chosen ``tool_mode`` is ``"grammar"`` and whose measured
    native tool-choice score is below the interleaved cut (or missing) is a
    grammar-only model. The interleaved engine has no grammar fallback, so
    ``auto`` must prefer two_phase for it even on a hosted/local-MoE band.
    """
    card = getattr(cfg, "_card", None)
    if not isinstance(card, dict):
        try:
            from .. import modelcard
            card = modelcard.load(cfg)
        except Exception:
            return False
    if not isinstance(card, dict):
        return False
    choices = card.get("choices") or {}
    if str(choices.get("tool_mode") or "").strip().lower() != "grammar":
        return False
    measured = card.get("measured") or {}
    native = measured.get("tool_choice_native")
    if native is None:
        return True
    try:
        return float(native) < 0.85
    except (TypeError, ValueError):
        return True


def _calibrated_native(cfg) -> bool:
    """A large local model only interleaves when calibration says its native
    tool-call channel works; an uncalibrated one stays on two_phase."""
    card = getattr(cfg, "_card", None)
    if not isinstance(card, dict):
        try:
            from .. import modelcard
            card = modelcard.load(cfg)
        except Exception:
            card = None
    if not isinstance(card, dict) or card.get("_needs_recalibrate"):
        return False
    choices = card.get("choices") or {}
    if choices.get("tool_mode") != "native":
        return False
    measured = card.get("measured") or {}
    native = measured.get("tool_choice_native")
    try:
        if native is not None and float(native) < 0.85:
            return False
    except (TypeError, ValueError):
        return False
    return True


def apply_local_moe_defaults(cfg) -> bool:
    """Apply the `local-moe` execution defaults to `cfg` in place.

    Only raises budgets, never lowers one the user (or a tier preset) set:
      * max_tokens_step/answer >= 8192; plan/build >= 16384;
      * timeout >= 600 s (weight loading + a slow 30k-token prefill);
      * max_concurrency pinned to 1.

    Idempotent for one model/server pair, and re-applied when a role profile
    switches to a different model. Returns True when the config is local-moe.
    """
    if not _endpoints.is_local_moe(cfg):
        return False
    key = (_endpoints._cfg_get(cfg, "model", ""), _endpoints._cfg_get(cfg, "provider", ""),
           _endpoints._cfg_get(cfg, "base_url", ""))
    if _endpoints._cfg_get(cfg, "_local_moe_applied", None) == key:
        # A role/client reuses this object: still enforce the hardware rule.
        try:
            cfg.max_concurrency = 1
        except Exception:
            pass
        return True
    sources = getattr(cfg, "sources", None)
    if not isinstance(sources, dict):
        sources = {}
        try:
            cfg.sources = sources
        except Exception:
            sources = None

    def raise_to(name: str, value):
        current = getattr(cfg, name, 0) or 0
        if current < value:
            setattr(cfg, name, value)
            if sources is not None:
                sources[name] = "local-moe default"

    raise_to("max_tokens_step", LOCAL_MOE_MAX_TOKENS)
    raise_to("max_tokens_answer", LOCAL_MOE_MAX_TOKENS)
    raise_to("max_tokens_plan", LOCAL_MOE_MAX_TOKENS_COMPLEX)
    raise_to("max_tokens_build", LOCAL_MOE_MAX_TOKENS_COMPLEX)
    try:
        if float(getattr(cfg, "timeout", 0) or 0) < LOCAL_MOE_TIMEOUT:
            cfg.timeout = LOCAL_MOE_TIMEOUT
            if sources is not None:
                sources["timeout"] = "local-moe default"
    except (TypeError, ValueError):
        pass
    try:
        cfg.max_concurrency = 1
        if sources is not None:
            sources["max_concurrency"] = "local-moe (single stream)"
    except Exception:
        pass
    try:
        cfg._local_moe_applied = key
    except Exception:
        pass
    return True
