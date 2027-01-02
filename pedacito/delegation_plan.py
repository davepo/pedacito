"""Immutable delegation planning, exact profile resolution & authority contracts (WP-9109 / Task 9A).

Builds and validates an immutable :class:`DelegationRunPlan` *before* any file
edit, worktree creation, or GPU lease handoff occurs:

- Exact profile and alias resolution against ``cfg.profiles`` (flagging missing,
  ambiguous, unavailable, uncredentialed, or unsupported-thinking-effort
  profiles up front).
- Strict endpoint-based local/hosted classification (A2): a local endpoint
  named like a cloud model stays local; ``auto_route_allow_hosted = False`` or
  explicit ``local_only = True`` denies hosted delegation with zero external
  traffic.
- Strict child policy narrowing (``explore`` read-only, ``general`` bounded
  coding/testing gated on ``allow_subagents=True`` outside read-only/plan/
  ``safe_mode``, ``verifier`` read-only cross-family verification — never
  labeling parent fallback as independent verification).
- Atomic shared dollar/token budget reservation contract (A1): refuses unpriced
  hosted calls under a strict dollar cap and guarantees no concurrent overspend.
- Compact orchestrator profile roster builder: emits 0 tokens on single-model
  or tiny/small tiers when multi-profile orchestration is inactive.
"""

from __future__ import annotations

import copy
import math
import os
import re
import uuid
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from . import policy as policy_mod
from . import servers as servers_mod
from . import session_ctx
from . import subagent as subagent_mod
from . import thinking as thinking_mod


# --------------------------------------------------------------------------- #
# Frozen M9 Handoff State Machine & Event Constants
# --------------------------------------------------------------------------- #

HANDOFF_STATES: tuple[str, ...] = (
    "ACTIVE",
    "SUSPENDING_PARENT",
    "PARENT_UNLOADED",
    "CHILD_BATCH_RUNNING",
    "CHILD_UNLOADED",
    "RELOADING_PARENT",
    "FAILED_RELOAD_RECOVERABLE",
    "CANCELLED",
)

HANDOFF_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "ACTIVE": ("SUSPENDING_PARENT", "CANCELLED"),
    "SUSPENDING_PARENT": ("PARENT_UNLOADED", "CANCELLED"),
    "PARENT_UNLOADED": ("CHILD_BATCH_RUNNING", "RELOADING_PARENT", "CANCELLED"),
    "CHILD_BATCH_RUNNING": ("CHILD_UNLOADED", "CANCELLED"),
    "CHILD_UNLOADED": ("CHILD_BATCH_RUNNING", "RELOADING_PARENT", "CANCELLED"),
    "RELOADING_PARENT": ("ACTIVE", "FAILED_RELOAD_RECOVERABLE", "CANCELLED"),
    "FAILED_RELOAD_RECOVERABLE": ("RELOADING_PARENT", "CANCELLED"),
    "CANCELLED": (),
}

SUBAGENT_EVENT_TYPES: tuple[str, ...] = (
    "subagent_start",
    "subagent_step",
    "subagent_finished",
    "subagent_swap",
    "subagent_conflict",
)

SUBAGENT_ROLES: tuple[str, ...] = ("explore", "general", "verifier")

_READ_ONLY_PERMISSION_MODES = frozenset({"plan", "read_only", "readonly"})

_PROVIDER_DEFAULT_ENV: dict[str, tuple[str, ...]] = {
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "together": ("TOGETHER_API_KEY",),
    "xai": ("XAI_API_KEY",),
    "moonshot": ("MOONSHOT_API_KEY",),
}

_LOCAL_HOST_HINTS = frozenset({
    "local", "strata", "ollama", "lemonade", "lemond", "llamacpp",
    "llama.cpp", "llama-server", "vllm", "lmstudio", "localhost",
})
_HOSTED_HINTS = frozenset({"hosted", "cloud", "remote", "api"})

_EFFORT_ALIASES: dict[str, str] = {
    "off": "off",
    "none": "off",
    "minimal": "minimal",
    "low": "low",
    "bajo": "low",
    "baja": "low",
    "medium": "medium",
    "med": "medium",
    "medio": "medium",
    "media": "medium",
    "high": "high",
    "alto": "high",
    "alta": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
    "maximum": "xhigh",
}


# --------------------------------------------------------------------------- #
# Immutable Contract Data Structures
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ValidationIssue:
    """One pre-flight validation finding (blocking issues prevent execution)."""

    code: str
    message: str
    subject: str = ""
    blocking: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "subject": self.subject,
            "blocking": self.blocking,
        }


@dataclass(frozen=True)
class ProfileResolution:
    """Exact resolved profile identity and capabilities (immutable)."""

    requested_ref: str
    profile_name: str
    model_id: str
    base_url: str
    provider: str
    is_hosted: bool
    arch_family: str
    thinking_effort: str = ""
    thinking_supported: bool = True
    has_credentials: bool = True
    price_input_per_mtok: float | None = None
    price_output_per_mtok: float | None = None
    price_cached_per_mtok: float | None = None
    price_cache_write_per_mtok: float | None = None
    cpu_only: bool = False
    device: str = ""
    gpu_device: str = ""

    def pricing_dict(self) -> dict[str, float | None]:
        """Return pricing mapping compatible with :meth:`RunBudget.reserve_call`."""
        if not self.is_hosted:
            return {
                "input": 0.0 if self.price_input_per_mtok is None else self.price_input_per_mtok,
                "output": 0.0 if self.price_output_per_mtok is None else self.price_output_per_mtok,
                "cached": 0.0 if self.price_cached_per_mtok is None else self.price_cached_per_mtok,
                "cache_write": (
                    0.0 if self.price_cache_write_per_mtok is None
                    else self.price_cache_write_per_mtok
                ),
            }
        return {
            "input": self.price_input_per_mtok,
            "output": self.price_output_per_mtok,
            "cached": self.price_cached_per_mtok,
            "cache_write": self.price_cache_write_per_mtok,
        }

    @property
    def has_known_pricing(self) -> bool:
        if not self.is_hosted:
            return True
        return (
            _valid_price(self.price_input_per_mtok) is not None
            and _valid_price(self.price_output_per_mtok) is not None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_ref": self.requested_ref,
            "profile_name": self.profile_name,
            "model_id": self.model_id,
            "base_url": self.base_url,
            "provider": self.provider,
            "is_hosted": self.is_hosted,
            "arch_family": self.arch_family,
            "thinking_effort": self.thinking_effort,
            "thinking_supported": self.thinking_supported,
            "has_credentials": self.has_credentials,
            "has_known_pricing": self.has_known_pricing,
            "cpu_only": self.cpu_only,
            "device": self.device,
            "gpu_device": self.gpu_device,
        }


@dataclass(frozen=True)
class DelegationWorkerSpec:
    """One immutable planned child worker in a :class:`DelegationRunPlan`."""

    worker_id: str
    role: str
    profile: ProfileResolution
    brief: str
    evidence_scope: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    separate_instance: bool = False
    independent_verification: bool = False

    def to_subagent_spec(self) -> subagent_mod.SubagentSpec:
        return subagent_mod.SubagentSpec(
            role=self.role,
            brief=self.brief,
            evidence_scope=self.evidence_scope,
            profile=self.profile.profile_name,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "role": self.role,
            "profile": self.profile.to_dict(),
            "brief": self.brief,
            "evidence_scope": list(self.evidence_scope),
            "depends_on": list(self.depends_on),
            "separate_instance": self.separate_instance,
            "independent_verification": self.independent_verification,
        }


@dataclass(frozen=True)
class DelegationAuthority:
    """Effective authority snapshot and preflight confirmation requirement."""

    allow_subagents: bool
    auto_route_allow_hosted: bool
    allow_write: bool
    allow_shell: bool
    safe_mode: bool
    permission_mode: str
    local_only: bool
    auto_resume_rate_limits: bool
    preserve_user_edits: bool
    unattended: bool
    needs_preflight_confirmation: bool
    missing_authorities: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_subagents": self.allow_subagents,
            "auto_route_allow_hosted": self.auto_route_allow_hosted,
            "allow_write": self.allow_write,
            "allow_shell": self.allow_shell,
            "safe_mode": self.safe_mode,
            "permission_mode": self.permission_mode,
            "local_only": self.local_only,
            "auto_resume_rate_limits": self.auto_resume_rate_limits,
            "preserve_user_edits": self.preserve_user_edits,
            "unattended": self.unattended,
            "needs_preflight_confirmation": self.needs_preflight_confirmation,
            "missing_authorities": list(self.missing_authorities),
        }


@dataclass(frozen=True)
class CostContract:
    """Shared dollar/token cap contract for a delegation run (A1)."""

    max_cost_usd: float = 0.0
    max_tokens: int = 0
    strict_dollar_cap: bool = False
    unpriced_hosted_profiles: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_cost_usd": self.max_cost_usd,
            "max_tokens": self.max_tokens,
            "strict_dollar_cap": self.strict_dollar_cap,
            "unpriced_hosted_profiles": list(self.unpriced_hosted_profiles),
        }


@dataclass(frozen=True)
class DelegationRunPlan:
    """Immutable, pre-validated multi-stage delegation plan."""

    plan_id: str
    prompt: str
    execution_mode: str
    parent: ProfileResolution
    workers: tuple[DelegationWorkerSpec, ...]
    authority: DelegationAuthority
    cost_contract: CostContract
    verification_command: str = ""
    preserve_user_edits: bool = True
    issues: tuple[ValidationIssue, ...] = ()
    hardware_schedule: Any = None

    @property
    def valid(self) -> bool:
        return not any(issue.blocking for issue in self.issues)

    @property
    def blocking_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.blocking)

    @property
    def hosted_profiles(self) -> tuple[str, ...]:
        names: list[str] = []
        if self.parent.is_hosted and self.parent.profile_name:
            names.append(self.parent.profile_name)
        for worker in self.workers:
            if worker.profile.is_hosted and worker.profile.profile_name not in names:
                names.append(worker.profile.profile_name)
        return tuple(names)

    @property
    def local_profiles(self) -> tuple[str, ...]:
        names: list[str] = []
        if not self.parent.is_hosted and self.parent.profile_name:
            names.append(self.parent.profile_name)
        for worker in self.workers:
            if not worker.profile.is_hosted and worker.profile.profile_name not in names:
                names.append(worker.profile.profile_name)
        return tuple(names)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "prompt": self.prompt,
            "execution_mode": self.execution_mode,
            "valid": self.valid,
            "parent": self.parent.to_dict(),
            "workers": [w.to_dict() for w in self.workers],
            "authority": self.authority.to_dict(),
            "cost_contract": self.cost_contract.to_dict(),
            "verification_command": self.verification_command,
            "preserve_user_edits": self.preserve_user_edits,
            "hosted_profiles": list(self.hosted_profiles),
            "local_profiles": list(self.local_profiles),
            "issues": [i.to_dict() for i in self.issues],
            "hardware_schedule": (
                self.hardware_schedule.to_dict()
                if hasattr(self.hardware_schedule, "to_dict")
                else (self.hardware_schedule or None)
            ),
        }


# --------------------------------------------------------------------------- #
# Endpoint, Pricing, Credentials & Thinking Helpers
# --------------------------------------------------------------------------- #


def _valid_price(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0.0:
        return None
    return num


def _is_known_hosted_provider(provider: str) -> bool:
    """True when ``provider`` names a hosted (non-local) API by default.

    Combines the default-env registry (A2) with the canonical hosted-provider
    catalogue (which adds ``qwen``/``openrouter`` etc.). A profile that names
    one of these and omits ``base_url`` is hosted — never a local
    ``cfg.base_url`` inherited underneath it.
    """
    p = str(provider or "").strip().lower()
    if not p:
        return False
    if p in _PROVIDER_DEFAULT_ENV:
        return True
    try:
        from . import providers as providers_mod
        return p in providers_mod.hosted_provider_ids()
    except Exception:
        return False


def profile_endpoint_is_hosted(cfg: Any, profile_name: str,
                               body: Mapping[str, Any] | None = None) -> bool:
    """True iff the profile's *endpoint* is non-local (A2).

    Hosted-ness is strictly decided by ``servers.is_local_url(base_url, provider)``,
    never by model name or profile name. A local endpoint serving a model named
    ``deepseek-flash`` or ``gpt-4o`` returns ``False`` and stays local.

    When a profile omits ``base_url`` but declares a known hosted ``provider``
    (e.g. ``{"provider": "gemini"}``), it is classified hosted *without*
    inheriting a local ``cfg.base_url`` — otherwise a local-only isolation
    could be bypassed by naming a hosted provider on a profile with no URL.
    """
    if body is None:
        profiles = getattr(cfg, "profiles", None) or {}
        body = profiles.get(profile_name) if isinstance(profiles, Mapping) else None
    body = body if isinstance(body, Mapping) else {}
    body_base_url = str(body.get("base_url") or "").strip()
    body_provider = str(body.get("provider") or "").strip()
    provider = body_provider or str(getattr(cfg, "provider", "") or "").strip()
    if body_base_url:
        # An explicit profile base_url decides hosted-ness outright.
        return not servers_mod.is_local_url(body_base_url, provider)
    if _is_known_hosted_provider(body_provider):
        # A known hosted provider with no explicit base_url is hosted; never
        # fall back to the (possibly local) cfg.base_url (A2 isolation guard).
        return True
    base_url = str(getattr(cfg, "base_url", "") or "").strip()
    if not base_url:
        return _is_known_hosted_provider(provider)
    return not servers_mod.is_local_url(base_url, provider)


def parent_profile_is_hosted(cfg: Any, parent_res: Any = None) -> bool:
    """True when the running parent itself targets a hosted endpoint.

    The user-facing profile name (explicitly selected profile first, then
    ``active_profile``) decides when it is present in the profile table; the
    top-level endpoint is the fallback. A policy-selected child/route target
    is never mistaken for the parent's own endpoint.
    """
    if cfg is None:
        return bool(getattr(parent_res, "is_hosted", False))
    explicit = ""
    try:
        from . import model_policy as mp
        explicit = str(mp.explicit_profile_selection(cfg) or "").strip()
    except Exception:
        explicit = str(getattr(cfg, "_explicit_profile", "") or "").strip()
    active = str(getattr(cfg, "active_profile", "") or "").strip()
    chosen = explicit or active
    profiles = getattr(cfg, "profiles", None)
    body = None
    if chosen and isinstance(profiles, Mapping):
        body = profiles.get(chosen)
    if body is not None:
        try:
            return bool(profile_endpoint_is_hosted(cfg, chosen, body))
        except Exception:
            pass
    if chosen:
        try:
            return bool(profile_endpoint_is_hosted(cfg, chosen, None))
        except Exception:
            pass
    if parent_res is not None and bool(getattr(parent_res, "is_hosted", False)):
        pname = str(getattr(parent_res, "profile_name", "") or "")
        if not chosen or not pname or pname == chosen:
            return True
    try:
        return bool(profile_endpoint_is_hosted(cfg, chosen or "default", {
            "base_url": str(getattr(cfg, "base_url", "") or ""),
            "provider": str(getattr(cfg, "provider", "") or ""),
        }))
    except Exception:
        try:
            from .config import is_hosted as _cfg_is_hosted
            return bool(_cfg_is_hosted(cfg))
        except Exception:
            return False


def hosted_delegation_allowed(cfg: Any, *, local_only: bool | None = None,
                              parent_res: Any = None) -> bool:
    """Whether a hosted subagent target may run for this parent config.

    - ``local_only`` is a hard invariant: always refuses hosted delegation.
    - ``auto_route_allow_hosted`` permits it for any parent.
    - A parent already running an explicitly selected/active hosted profile
      may delegate explicitly to hosted profiles within the same budget
      ceiling even when ``auto_route_allow_hosted`` is false. A local parent
      still needs the opt-in, so local -> hosted auto-routing stays refused.
    """
    lo = (bool(local_only) if local_only is not None
          else bool(getattr(cfg, "local_only", False)))
    if lo:
        return False
    if bool(getattr(cfg, "auto_route_allow_hosted", False)):
        return True
    return parent_profile_is_hosted(cfg, parent_res)


def _profile_has_credentials(cfg: Any, body: Mapping[str, Any], *,
                             is_hosted: bool,
                             env: Mapping[str, str] | None = None) -> bool:
    if not is_hosted:
        return True
    env_map = env if env is not None else os.environ
    for key_field in ("api_key",):
        val = str(body.get(key_field) or "").strip()
        if val and not val.lower().startswith("keyring:"):
            return True
    kr_ref = str(body.get("api_key_keyring") or "").strip()
    raw_key = str(body.get("api_key") or "").strip()
    if kr_ref or raw_key.lower().startswith("keyring:"):
        try:
            from . import secrets_store
            resolved = secrets_store.resolve_api_key(
                api_key=raw_key, api_key_env="", api_key_keyring=kr_ref)
            if resolved:
                return True
        except Exception:
            pass
    env_name = str(body.get("api_key_env") or getattr(cfg, "api_key_env", "") or "").strip()
    if env_name and str(env_map.get(env_name, "") or "").strip():
        return True
    provider = str(body.get("provider") or getattr(cfg, "provider", "") or "").strip().lower()
    for default_env in _PROVIDER_DEFAULT_ENV.get(provider, ()):
        if str(env_map.get(default_env, "") or "").strip():
            return True
    # Fall back to cfg.api_key only when the profile shares cfg's base_url
    cfg_key = str(getattr(cfg, "api_key", "") or "").strip()
    cfg_url = str(getattr(cfg, "base_url", "") or "").strip()
    prof_url = str(body.get("base_url") or "").strip()
    if cfg_key and (not prof_url or prof_url == cfg_url):
        return True
    return False


def _extract_profile_prices(cfg: Any, body: Mapping[str, Any], *,
                            is_hosted: bool) -> tuple[float | None, float | None,
                                                      float | None, float | None]:
    if not is_hosted:
        return (
            _valid_price(body.get("price_input_per_mtok")),
            _valid_price(body.get("price_output_per_mtok")),
            _valid_price(body.get("price_cached_per_mtok")),
            _valid_price(body.get("price_cache_write_per_mtok")),
        )
    pin = _valid_price(body.get("price_input_per_mtok"))
    pout = _valid_price(body.get("price_output_per_mtok"))
    pcached = _valid_price(body.get("price_cached_per_mtok"))
    pcw = _valid_price(body.get("price_cache_write_per_mtok"))
    # Only inherit cfg-level prices when the profile is the active profile
    # or targets the exact same model & base_url as cfg.
    if pin is None and pout is None:
        cfg_model = str(getattr(cfg, "model", "") or "")
        prof_model = str(body.get("model") or "")
        if prof_model and prof_model == cfg_model:
            pin = _valid_price(getattr(cfg, "price_input_per_mtok", None))
            pout = _valid_price(getattr(cfg, "price_output_per_mtok", None))
            pcached = _valid_price(getattr(cfg, "price_cached_per_mtok", None))
            pcw = _valid_price(getattr(cfg, "price_cache_write_per_mtok", None))
    # Treat 0.0 on a hosted profile as unpriced unless explicitly specified in body
    if "price_input_per_mtok" not in body and pin == 0.0:
        pin = None
    if "price_output_per_mtok" not in body and pout == 0.0:
        pout = None
    return pin, pout, pcached, pcw


def _collapse_effort_to_levels(norm_effort: str,
                               levels: Sequence[str]) -> str:
    """Map an effort alias onto the levels a toggle-only profile supports.

    A profile whose supported levels are exactly ``("off", "on")`` (e.g.
    DeepSeek Flash, Qwen toggles) has no numeric effort dial: any active
    level (low/medium/high/xhigh/minimal) collapses to ``"on"`` and off-like
    spellings collapse to ``"off"``. Profiles with a larger level set keep
    exact validation unchanged.
    """
    levels_t = tuple(str(level) for level in levels or ())
    if not norm_effort:
        return norm_effort
    if norm_effort in levels_t:
        return norm_effort
    if set(levels_t) != {"off", "on"}:
        return norm_effort
    canonical = thinking_mod.normalize_level(norm_effort) or norm_effort
    if canonical in ("off", "none", "false", "0", "disabled", "disable", "no"):
        return "off"
    if canonical in ("on", "low", "medium", "high", "xhigh", "minimal",
                     "true", "1", "enabled", "enable", "yes"):
        return "on"
    return norm_effort


def _norm_thinking_effort(effort: str) -> str:
    return _EFFORT_ALIASES.get(str(effort or "").strip().lower(),
                               thinking_mod.normalize_level(effort))


def _is_openrouter_glm_target(model_id: str, base_url: str,
                              provider: str) -> bool:
    """True when the profile targets OpenRouter's z-ai/glm-* family.

    These endpoints accept a concrete top-level ``reasoning_effort`` dial even
    though the bundled family DB lists GLM as a binary toggle, so effort
    aliases must not be collapsed onto ``on``.
    """
    model = str(model_id or "").strip().lower()
    if not (model.startswith("z-ai/glm") or model.startswith("zai/glm")):
        return False
    try:
        from . import providers
        label = str(provider or "").strip().lower()
        prov = providers.provider_by_id(label) if label else None
        if prov is None:
            prov = providers.provider_for(str(base_url or ""), model)
        pid = str(getattr(prov, "id", "") or "").strip().lower()
    except Exception:
        pid = str(provider or "").strip().lower()
    if not pid and "openrouter.ai" in str(base_url or "").lower():
        pid = "openrouter"
    return pid == "openrouter"


def _check_thinking_effort(cfg: Any, body: Mapping[str, Any],
                           model_id: str, base_url: str, provider: str,
                           effort: str) -> tuple[bool, str]:
    """Validate whether ``effort`` is supported by this profile's thinking spec."""
    norm_effort = _norm_thinking_effort(effort)
    if not norm_effort or norm_effort == "default":
        return True, ""
    # Explicit profile-level override if configured
    explicit_levels = body.get("supported_thinking_levels")
    if explicit_levels is not None:
        levels = thinking_mod.coerce_thinking_levels(explicit_levels)
        if not levels:
            return False, (
                f"profile '{model_id}' does not support thinking effort "
                f"'{norm_effort}' (supported levels: none)"
            )
        mapped = _collapse_effort_to_levels(norm_effort, levels)
        if mapped not in levels:
            return False, (
                f"profile '{model_id}' does not support thinking effort "
                f"'{norm_effort}' (supported levels: {', '.join(levels)})"
            )
        return True, ""
    spec = thinking_mod.resolve_thinking_spec(
        model_id, base_url=base_url, provider=provider, cfg=cfg,
    )
    if not spec.supports_thinking:
        return False, (
            f"profile '{model_id}' does not support thinking effort "
            f"'{norm_effort}' (model has no thinking surface)"
        )
    mapped = _collapse_effort_to_levels(norm_effort, spec.levels)
    if mapped not in spec.levels:
        return False, (
            f"profile '{model_id}' does not support thinking effort "
            f"'{norm_effort}' (supported levels: {', '.join(spec.levels)})"
        )
    return True, ""


def _resolve_thinking_effort(cfg: Any, body: Mapping[str, Any],
                             model_id: str, base_url: str, provider: str,
                             effort: str) -> tuple[bool, str, str]:
    """Validate and map ``effort`` against this profile's thinking spec.

    Returns ``(ok, error, effective_effort)``. For toggle-only profiles the
    effective effort is the canonical collapsed level (``on``/``off``).
    """
    norm_effort = _norm_thinking_effort(effort)
    ok, err = _check_thinking_effort(
        cfg, body, model_id, base_url, provider, effort)
    if not ok:
        return False, err, norm_effort
    if not norm_effort or norm_effort == "default":
        return True, "", norm_effort
    if _is_openrouter_glm_target(model_id, base_url, provider):
        # OpenRouter z-ai/glm-* preserves the concrete effort as
        # reasoning_effort; the family DB toggle must not collapse it.
        return True, "", norm_effort
    explicit_levels = body.get("supported_thinking_levels")
    if explicit_levels is not None:
        levels = thinking_mod.coerce_thinking_levels(explicit_levels)
    else:
        spec = thinking_mod.resolve_thinking_spec(
            model_id, base_url=base_url, provider=provider, cfg=cfg,
        )
        levels = spec.levels
    return True, "", _collapse_effort_to_levels(norm_effort, levels)


def is_independent_verification(parent: ProfileResolution,
                                verifier: ProfileResolution) -> bool:
    """True ONLY when verifier is a distinct profile AND distinct model family.

    Never labels a parent fallback or same-family profile as independent
    cross-family verification (WP-9109 item 5).
    """
    if not parent.profile_name or not verifier.profile_name:
        return False
    if parent.profile_name == verifier.profile_name:
        return False
    if parent.model_id and verifier.model_id and parent.model_id.lower() == verifier.model_id.lower():
        return False
    p_fam = (parent.arch_family or subagent_mod.model_family(parent.model_id)).lower()
    v_fam = (verifier.arch_family or subagent_mod.model_family(verifier.model_id)).lower()
    if not p_fam or not v_fam:
        return False
    return p_fam != v_fam


# --------------------------------------------------------------------------- #
# Exact Profile / Alias Resolution
# --------------------------------------------------------------------------- #

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_NOISE_TOKENS = frozenset({
    "a", "an", "the", "my", "our", "on", "via", "using", "with", "worker",
    "model", "profile", "agent", "subagent", "separate", "dedicated",
    "endpoint", "server", "instance", "reviewer", "verifier", "orchestrator",
})


def _tokenize_ref(text: str) -> list[str]:
    return [tok for tok in _TOKEN_RE.findall(str(text or "").lower()) if tok]


def _extract_location_hint(ref: str) -> tuple[bool, bool, str]:
    """Return ``(require_local, require_hosted, cleaned_ref)``."""
    raw = str(ref or "").strip()
    lower = raw.lower()
    require_local = bool(re.search(
        r"\b(?:local|strata|ollama|lemonade|llamacpp|llama-server|vllm)\b",
        lower,
    ))
    require_hosted = bool(re.search(r"\b(?:hosted|cloud|remote)\b", lower))
    if require_local and require_hosted:
        # "local ... on ..." wins if explicit "local" precedes model name; keep both
        # False only if contradictory — actually let caller's explicit local win if
        # "local" is present without "hosted".
        pass
    cleaned = re.sub(
        r"\b(?:on|via)\s+(?:local\s+)?(?:strata|ollama|lemonade|llamacpp|llama-server|vllm)\b",
        "", raw, flags=re.I,
    )
    cleaned = re.sub(
        r"^(?:a\s+|an\s+|the\s+)?(?:separate\s+|dedicated\s+)?"
        r"(?:local\s+|hosted\s+|cloud\s+|remote\s+)?",
        "", cleaned.strip(), flags=re.I,
    )
    cleaned = re.sub(
        r"\s+(?:worker|model|profile|agent|subagent|reviewer|verifier|orchestrator)$",
        "", cleaned.strip(), flags=re.I,
    ).strip(" ,.;:")
    return require_local, require_hosted, cleaned


def _profile_search_tokens(name: str, body: Mapping[str, Any]) -> set[str]:
    parts = [
        name,
        str(body.get("model") or ""),
        str(body.get("display_name") or ""),
        str(body.get("provider") or ""),
        str(body.get("server") or ""),
        str(body.get("server_name") or ""),
    ]
    aliases = body.get("aliases")
    if isinstance(aliases, (list, tuple, set)):
        parts.extend(str(a) for a in aliases)
    elif isinstance(aliases, str) and aliases.strip():
        parts.append(aliases)
    tokens: set[str] = set()
    for part in parts:
        for tok in _tokenize_ref(part):
            tokens.add(tok)
            # Also split glued letters+digits like "qwen35b" -> "qwen", "35b"
            m = re.match(r"^([a-z]+)(\d+[a-z]*)$", tok)
            if m:
                tokens.add(m.group(1))
                tokens.add(m.group(2))
    return tokens


def _profile_aliases_lower(body: Mapping[str, Any]) -> set[str]:
    aliases = body.get("aliases")
    out: set[str] = set()
    if isinstance(aliases, (list, tuple, set)):
        for a in aliases:
            s = str(a or "").strip().lower()
            if s:
                out.add(s)
    elif isinstance(aliases, str) and aliases.strip():
        out.add(aliases.strip().lower())
    return out


def _profile_body_cpu_only_local(body: Mapping[str, Any] | None) -> bool | None:
    """Explicit profile cpu_only/device flag, or None when omitted."""
    if not isinstance(body, Mapping):
        return None
    for key in ("cpu_only", "cpu-only", "force_cpu", "no_gpu"):
        if key in body:
            val = body.get(key)
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                t = val.strip().lower()
                if t in ("1", "true", "yes", "on"):
                    return True
                if t in ("0", "false", "no", "off"):
                    return False
    for key in ("device", "execution_device", "backend", "runtime_device"):
        if key in body and body.get(key) is not None:
            val = str(body.get(key) or "").strip().lower().replace("_", "-")
            return val in ("cpu", "cpu-only", "cpuonly", "host", "none")
    return None


def _cfg_cpu_only_local(cfg: Any) -> bool:
    if cfg is None:
        return False
    for key in ("cpu_only", "cpu-only", "force_cpu", "no_gpu"):
        val = getattr(cfg, key, None)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, str) and val.strip().lower() in ("1", "true", "yes", "on"):
            return True
    for key in ("device", "execution_device", "backend", "runtime_device",
                "gpu_device"):
        val = getattr(cfg, key, None)
        if val is not None and str(val or "").strip():
            if str(val).strip().lower().replace("_", "-") in (
                    "cpu", "cpu-only", "cpuonly", "host", "none"):
                return True
    return False


def _profile_cpu_only_resolution(cfg: Any, body: Mapping[str, Any] | None,
                                 is_hosted: bool = False) -> bool:
    explicit = _profile_body_cpu_only_local(body)
    if explicit is not None:
        return bool(explicit) and not is_hosted
    return bool(_cfg_cpu_only_local(cfg)) and not is_hosted


def _profile_device_resolution(cfg: Any, body: Mapping[str, Any] | None,
                               base_url: str, is_hosted: bool) -> tuple[str, str]:
    """Return ``(device, gpu_device)`` from explicit profile/config fields."""
    if is_hosted:
        return "", ""
    body = body if isinstance(body, Mapping) else {}
    raw_device = body.get("device")
    if raw_device is None:
        raw_device = body.get("gpu_device")
    if raw_device is None:
        raw_device = body.get("execution_device")
    device = str(raw_device or "").strip()
    gpu_device = str(body.get("gpu_device") or "").strip()
    if not gpu_device and device and device.strip().lower() not in (
            "cpu", "cpu-only", "cpuonly"):
        gpu_device = device
    if not gpu_device and cfg is not None:
        mapping = getattr(cfg, "gpu_devices", None)
        if isinstance(mapping, Mapping) and base_url:
            try:
                from . import leases as leases_mod
                canonical = leases_mod.canonical_device_url(base_url)
                for key, value in mapping.items():
                    if leases_mod.canonical_device_url(str(key)) == canonical \
                            and value:
                        gpu_device = str(value).strip()
                        break
            except Exception:
                pass
        if not gpu_device:
            top = str(getattr(cfg, "gpu_device", "") or "").strip()
            if top and top.lower() not in ("cpu", "cpu-only", "cpuonly"):
                gpu_device = top
    if not device and gpu_device:
        device = gpu_device
    if device.lower() in ("cpu", "cpu-only", "cpuonly", "host", "none"):
        gpu_device = ""
    return device, gpu_device


def resolve_profile_ref(
    cfg: Any,
    ref: str,
    *,
    thinking_effort: str = "",
    available_profiles: Mapping[str, bool] | Sequence[str] | set[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[ProfileResolution | None, list[ValidationIssue]]:
    """Resolve ``ref`` (exact profile name, model ID, or alias) against ``cfg.profiles``.

    Returns ``(ProfileResolution | None, issues)``. Never silently picks one
    among ambiguous matches and never infers hosted-ness from a model name.
    """
    issues: list[ValidationIssue] = []
    # WP-9618: when a model policy is configured, delegation goes through the
    # same single resolver. A fixed-model pin / override forces every parent
    # and worker (including retries and children) onto the one route; a
    # consent/constraint denial becomes a validation issue BEFORE any work.
    policy_res = None
    policy_route = None
    try:
        from . import model_policy as mp
        if mp.cfg_policy_mode(cfg):
            policy_res = mp.resolve_cfg_route(cfg, profile_ref=ref)
            decision = policy_res.decision
            if decision is None or not decision.allowed:
                reasons = (", ".join(decision.reasons) if decision
                           else "denied")
                issues.append(ValidationIssue(
                    code=("consent_denied"
                          if decision and decision.needs_consent
                          else "model_policy_denied"),
                    subject=ref or "worker",
                    message=(f"model policy ({decision.mode if decision else ''}) "
                             f"denied delegation: {reasons}"
                             + (f" — {decision.explanation}"
                                if decision and decision.explanation else "")),
                ))
                return None, issues
            policy_route = policy_res.route
            if policy_res.selected_profile:
                ref = policy_res.selected_profile
    except Exception as exc:
        from . import model_policy as mp
        if isinstance(exc, mp.ModelPolicyError):
            issues.append(ValidationIssue(
                code="model_policy_denied", subject=ref or "worker",
                message=str(exc)))
            return None, issues
        raise
    def _apply_policy_route(res):
        if policy_route is None or res is None:
            return res
        is_hosted_route = not bool(policy_route.local)
        if is_hosted_route:
            # WP-9618 Repair 1: hosted credentials must come from the TARGET
            # profile/route, never inherited from the parent (a local profile
            # has_credentials=True must not survive a hosted policy switch).
            target_name = ""
            try:
                target_name = str(policy_res.selected_profile or "")
            except Exception:
                target_name = ""
            body: Mapping[str, Any] = {}
            if target_name and isinstance(profiles.get(target_name), Mapping):
                body = profiles.get(target_name)
            else:
                for pname, pbody in profiles.items():
                    if not isinstance(pbody, Mapping):
                        continue
                    if (str(pbody.get("base_url") or "").rstrip("/")
                            == str(policy_route.endpoint or "").rstrip("/")
                            and str(pbody.get("model") or "")
                            == str(policy_route.model or "")):
                        body = pbody
                        break
            creds = bool(str(policy_route.credential_id or "").strip()) \
                or _profile_has_credentials(cfg, body, is_hosted=True,
                                            env=env)
        else:
            creds = True
        return replace(
            res,
            model_id=policy_route.model or res.model_id,
            base_url=policy_route.endpoint or res.base_url,
            provider=policy_route.provider or res.provider,
            is_hosted=is_hosted_route,
            arch_family=(subagent_mod.model_family(policy_route.model)
                         if policy_route.model else res.arch_family),
            price_input_per_mtok=(
                policy_route.price_input_per_mtok
                if policy_route.price_input_per_mtok is not None
                else res.price_input_per_mtok),
            price_output_per_mtok=(
                policy_route.price_output_per_mtok
                if policy_route.price_output_per_mtok is not None
                else res.price_output_per_mtok),
            has_credentials=creds,
        )

    profiles_raw = getattr(cfg, "profiles", None) or {}
    profiles: dict[str, Mapping[str, Any]] = (
        {str(k): v for k, v in profiles_raw.items() if isinstance(v, Mapping)}
        if isinstance(profiles_raw, Mapping) else {}
    )
    raw_ref = str(ref or "").strip()
    if not raw_ref:
        active = str(getattr(cfg, "active_profile", "") or "").strip()
        if active and active in profiles:
            raw_ref = active
        else:
            # Synthesize from top-level cfg when no profiles table exists
            base_url = str(getattr(cfg, "base_url", "") or "").strip()
            provider = str(getattr(cfg, "provider", "") or "").strip()
            model_id = str(getattr(cfg, "model", "") or "").strip()
            hosted = profile_endpoint_is_hosted(cfg, active or "default", {
                "base_url": base_url, "provider": provider, "model": model_id,
            })
            res = ProfileResolution(
                requested_ref=active or model_id or "default",
                profile_name=active or "default",
                model_id=model_id,
                base_url=base_url,
                provider=provider,
                is_hosted=hosted,
                arch_family=subagent_mod.model_family(model_id),
                thinking_effort=thinking_effort,
                thinking_supported=True,
                has_credentials=_profile_has_credentials(
                    cfg, {"base_url": base_url, "provider": provider},
                    is_hosted=hosted, env=env,
                ),
                price_input_per_mtok=_valid_price(getattr(cfg, "price_input_per_mtok", None)),
                price_output_per_mtok=_valid_price(getattr(cfg, "price_output_per_mtok", None)),
                cpu_only=_profile_cpu_only_resolution(
                    cfg, {"base_url": base_url, "provider": provider},
                    is_hosted=hosted),
                device=_profile_device_resolution(
                    cfg, {"base_url": base_url, "provider": provider},
                    base_url, hosted)[0],
                gpu_device=_profile_device_resolution(
                    cfg, {"base_url": base_url, "provider": provider},
                    base_url, hosted)[1],
            )
            return _apply_policy_route(res), issues

    # Inline thinking/variant suffixes:
    #   "gemini_h:low"                 -> profile gemini_h + effort low
    #   "provider/model#high"          -> provider/model alias + effort high
    #   "provider/model#variant"       -> strip the non-thinking variant and
    #                                     match the model/profile alias
    # Exact configured profile names keep priority (a name may contain ':'/'#').
    orig_ref = raw_ref
    orig_lower = raw_ref.lower()
    profile_keys_lower = {k.lower() for k in profiles}
    inline_effort = ""
    alias_effort_used = False
    variant_stripped = ""
    if raw_ref.strip().lower() not in profile_keys_lower:
        if "#" in raw_ref:
            head, sep, tail = raw_ref.rpartition("#")
            if sep and head and tail.strip():
                maybe_lvl = ""
                try:
                    _clean, maybe_lvl = thinking_mod.parse_inline_thinking(
                        "variant:" + tail.strip())
                except Exception:
                    maybe_lvl = ""
                if maybe_lvl:
                    raw_ref = head.strip()
                    variant_stripped = raw_ref
                    if not inline_effort:
                        inline_effort = maybe_lvl
                else:
                    # Unknown variant: keep the original for exact alias/model
                    # matching and also try the stripped form.
                    variant_stripped = head.strip()
        if ":" in raw_ref and raw_ref.lower() not in profile_keys_lower:
            head, maybe_lvl = thinking_mod.parse_inline_thinking(raw_ref)
            if maybe_lvl:
                raw_ref = head
                if not inline_effort:
                    inline_effort = maybe_lvl
        if raw_ref.lower() not in profile_keys_lower:
            from .config.profile_alias import split_profile_effort_alias
            base_ref, alias_lvl = split_profile_effort_alias(raw_ref, profiles)
            if alias_lvl and base_ref in profiles:
                raw_ref = base_ref
                alias_effort_used = True
                if not inline_effort:
                    inline_effort = alias_lvl
    eff = thinking_effort or inline_effort
    eff = _EFFORT_ALIASES.get(eff.strip().lower(), eff.strip().lower()) if eff else ""

    req_local, req_hosted, cleaned = _extract_location_hint(raw_ref)
    cleaned_lower = cleaned.lower()
    raw_lower = raw_ref.lower()
    # Alias/model matching also understands the pre-strip spelling (including
    # an explicit '#variant') and the location-hint-cleaned form.
    query_forms: list[str] = []
    cand_list = [orig_ref, raw_ref, cleaned, variant_stripped]
    if variant_stripped:
        _rl, _rh, v_clean = _extract_location_hint(variant_stripped)
        cand_list.extend((variant_stripped, v_clean))
    for cand in cand_list:
        s = str(cand or "").strip().lower()
        if s and s not in query_forms:
            query_forms.append(s)
    if cleaned_lower and cleaned_lower not in query_forms:
        query_forms.append(cleaned_lower)

    # Stage 1: Exact profile key match (case-insensitive)
    exact_key = [k for k in profiles if k.lower() in (orig_lower, raw_lower,
                                                       cleaned_lower)]
    # Stage 2: Exact model ID, (provider, model) or explicit alias match
    def _strip_variant_suffix(text: str) -> str:
        s = str(text or "").strip().lower()
        if "#" in s:
            head, _sep, tail = s.rpartition("#")
            if head and tail:
                return head
        return s

    def _provider_model_match(body: Mapping[str, Any], q: str) -> bool:
        model_l = str(body.get("model") or "").strip().lower()
        provider_l = str(body.get("provider")
                         or body.get("server_type") or "").strip().lower()
        if not q:
            return False
        model_variants = {model_l, _strip_variant_suffix(model_l)} - {""}
        if model_variants and q in model_variants:
            return True
        if provider_l and model_l:
            if q == f"{provider_l}/{model_l}":
                return True
            if q == f"{provider_l}/{_strip_variant_suffix(model_l)}":
                return True
            if model_l.startswith(provider_l + "/") and q == model_l:
                return True
        alias_map: dict[str, str] = {}
        try:
            from . import providers as _providers_mod
            alias_map = dict(getattr(_providers_mod, "_PROVIDER_ID_ALIASES", {}) or {})
        except Exception:
            alias_map = {}
        q_form = q
        for sep in ("/", ":"):
            if sep in q_form:
                q_provider, _, q_model = q_form.partition(sep)
                if not q_provider or not q_model:
                    continue
                q_provider_canon = alias_map.get(q_provider, q_provider)
                provider_canon = alias_map.get(provider_l, provider_l)
                if provider_l and provider_canon != q_provider_canon:
                    continue
                if not provider_l:
                    # A full model id such as "openrouter/model" is matched as-is
                    # above; do not infer a provider when the profile has none.
                    continue
                if q_model in model_variants:
                    return True
                if q_model == _strip_variant_suffix(model_l):
                    return True
                # Configured model carrying a path prefix ("openai/gpt-4o") vs
                # query "openai/gpt-4o" is handled above; compare basenames when
                # the full model id embeds a provider prefix.
                if (model_l.rsplit("/", 1)[-1].lower()
                        == q_model.rsplit("/", 1)[-1].lower()):
                    return True
        return False

    exact_alias: list[str] = []
    if not exact_key:
        for name, body in profiles.items():
            model_l = str(body.get("model") or "").strip().lower()
            aliases_l = _profile_aliases_lower(body)
            prov_l = str(body.get("provider")
                         or body.get("server_type") or "").strip().lower()
            # Provider-qualified forms advertised implicitly by the profile.
            pm_forms = set(aliases_l)
            for alias in list(aliases_l):
                stripped = _strip_variant_suffix(alias)
                if stripped:
                    pm_forms.add(stripped)
            if model_l:
                pm_forms.add(model_l)
                stripped_model = _strip_variant_suffix(model_l)
                if stripped_model:
                    pm_forms.add(stripped_model)
                if prov_l:
                    pm_forms.add(f"{prov_l}/{model_l}")
                    if stripped_model:
                        pm_forms.add(f"{prov_l}/{stripped_model}")
            for q in query_forms:
                if not q:
                    continue
                if q in aliases_l or (model_l and q == model_l):
                    exact_alias.append(name)
                    break
                if q in pm_forms or _provider_model_match(body, q):
                    exact_alias.append(name)
                    break
    exact_alias = [n for n in dict.fromkeys(exact_alias)]

    # Stage 3: Token-subset match against profile name, model, aliases, server
    token_matches: list[str] = []
    if not exact_key and not exact_alias:
        token_source = variant_stripped or cleaned or raw_ref
        try:
            token_source = _extract_location_hint(token_source)[2] or token_source
        except Exception:
            pass
        q_tokens = [
            t for t in _tokenize_ref(token_source)
            if t not in _NOISE_TOKENS and t not in _LOCAL_HOST_HINTS and t not in _HOSTED_HINTS
        ]
        if q_tokens:
            for name, body in profiles.items():
                p_tokens = _profile_search_tokens(name, body)
                if all(qt in p_tokens for qt in q_tokens):
                    token_matches.append(name)

    candidates = exact_key or exact_alias or token_matches

    # Apply explicit location filter (local vs hosted)
    if candidates and (req_local ^ req_hosted):
        filtered = [
            name for name in candidates
            if profile_endpoint_is_hosted(cfg, name, profiles[name]) == req_hosted
        ]
        if filtered:
            candidates = filtered
        else:
            available = ", ".join(sorted(str(k) for k in profiles)) or "(none)"
            if req_local:
                issues.append(ValidationIssue(
                    code="missing_profile",
                    subject=ref,
                    message=(
                        f"Requested local profile '{ref}' matched only hosted "
                        f"profile(s): {', '.join(sorted(candidates))}. "
                        f"Available profiles: {available}."
                    ),
                ))
            else:
                issues.append(ValidationIssue(
                    code="missing_profile",
                    subject=ref,
                    message=(
                        f"Requested hosted profile '{ref}' matched only local "
                        f"profile(s): {', '.join(sorted(candidates))}. "
                        f"Available profiles: {available}."
                    ),
                ))
            return None, issues

    # Disambiguate by server hint if user named e.g. "on local Strata"
    if len(candidates) > 1:
        raw_tokens = set(_tokenize_ref(raw_ref))
        server_filtered = [
            name for name in candidates
            if raw_tokens & _profile_search_tokens(name, {
                "server": profiles[name].get("server", ""),
                "server_name": profiles[name].get("server_name", ""),
                "provider": profiles[name].get("provider", ""),
            })
        ]
        if len(server_filtered) == 1:
            candidates = server_filtered

    if not candidates:
        available = ", ".join(sorted(str(k) for k in profiles)) or "(none)"
        issues.append(ValidationIssue(
            code="missing_profile",
            subject=ref,
            message=(f"Could not resolve profile '{ref}' in configured "
                     f"profiles. Available profiles: {available}."),
        ))
        return None, issues

    if len(candidates) > 1:
        issues.append(ValidationIssue(
            code="ambiguous_profile",
            subject=ref,
            message=(
                f"Profile reference '{ref}' is ambiguous; matches: "
                f"{', '.join(sorted(candidates))}. Use an exact profile name."
            ),
        ))
        return None, issues

    chosen = candidates[0]
    body = profiles[chosen]
    base_url = str(body.get("base_url") or getattr(cfg, "base_url", "") or "").strip()
    provider = str(body.get("provider") or getattr(cfg, "provider", "") or "").strip()
    model_id = str(body.get("model") or chosen).strip()
    is_hosted = profile_endpoint_is_hosted(cfg, chosen, body)

    # Availability check (when caller supplies probe/availability map)
    if available_profiles is not None:
        if isinstance(available_profiles, Mapping):
            if chosen in available_profiles and not bool(available_profiles[chosen]):
                issues.append(ValidationIssue(
                    code="unavailable_profile",
                    subject=chosen,
                    message=f"Profile '{chosen}' ({model_id}) is currently unavailable.",
                ))
        else:
            avail_set = set(available_profiles)
            if chosen not in avail_set:
                issues.append(ValidationIssue(
                    code="unavailable_profile",
                    subject=chosen,
                    message=f"Profile '{chosen}' ({model_id}) is not in the available profiles set.",
                ))

    # Credentials check (hosted only)
    has_creds = _profile_has_credentials(cfg, body, is_hosted=is_hosted, env=env)
    if is_hosted and not has_creds:
        issues.append(ValidationIssue(
            code="missing_credentials",
            subject=chosen,
            message=(
                f"Hosted profile '{chosen}' ({model_id}) has no configured API "
                "credentials."
            ),
        ))

    # Thinking effort validation (toggle-only profiles collapse active
    # levels onto "on"/"off" so `:high` aliases never hard-fail there).
    thinking_ok, thinking_err, eff_effective = _resolve_thinking_effort(
        cfg, body, model_id, base_url, provider, eff,
    )
    # Persist the collapsed level when the profile explicitly declares its
    # levels or is a hosted toggle profile (e.g. deepseek-flash high -> on);
    # local family-derived aliases keep their requested spelling for
    # backwards compatibility while still validating via the collapsed level.
    if (thinking_ok and eff_effective
            and (body.get("supported_thinking_levels") is not None
                 or is_hosted)):
        eff = eff_effective
    if not thinking_ok and not (alias_effort_used and not thinking_effort):
        issues.append(ValidationIssue(
            code="unsupported_thinking_effort",
            subject=chosen,
            message=thinking_err,
        ))

    # Family detection
    arch_fam = ""
    try:
        from . import roles as roles_mod
        arch_fam = roles_mod.arch_family_of(cfg, chosen)
    except Exception:
        arch_fam = ""
    if not arch_fam:
        arch_fam = subagent_mod.model_family(model_id)

    pin, pout, pcached, pcw = _extract_profile_prices(cfg, body, is_hosted=is_hosted)
    cpu_only_res = _profile_cpu_only_resolution(cfg, body, is_hosted=is_hosted)
    device_res, gpu_device_res = _profile_device_resolution(
        cfg, body, base_url, is_hosted)
    if cpu_only_res:
        device_res = "cpu"
        gpu_device_res = ""

    resolution = ProfileResolution(
        requested_ref=ref,
        profile_name=chosen,
        model_id=model_id,
        base_url=base_url,
        provider=provider,
        is_hosted=is_hosted,
        arch_family=arch_fam,
        thinking_effort=eff,
        thinking_supported=thinking_ok,
        has_credentials=has_creds,
        price_input_per_mtok=pin,
        price_output_per_mtok=pout,
        price_cached_per_mtok=pcached,
        price_cache_write_per_mtok=pcw,
        cpu_only=cpu_only_res,
        device=device_res,
        gpu_device=gpu_device_res,
    )
    return _apply_policy_route(resolution), issues


# --------------------------------------------------------------------------- #
# Default-Chat Multi-Stage Prompt Parser (EN + ES)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ParsedDelegationPrompt:
    """Intermediate parsed representation of a default-chat delegation prompt."""

    execution_mode: str              # "auto" | "task"
    parent_ref: str
    worker_requests: tuple[dict[str, Any], ...]
    preserve_user_edits: bool
    unattended: bool
    run_checks: bool
    verification_command: str
    cpu_only: bool = False


_ORCHESTRATE_RE = re.compile(
    r"(?:have|use|let|haz\s+que|usa)\s+(?P<parent>[^.,;\n]+?)\s+"
    r"(?:orchestrate|as\s+(?:the\s+)?orchestrator|orqueste|orquestar)",
    re.I,
)
_DELEGATE_RE = re.compile(
    r"(?:delegate(?:\s+work|\s+tasks)?\s+to|delegar(?:\s+a)?)\s+"
    r"(?P<workers>[^.;\n]+)",
    re.I,
)
_REVIEW_RE = re.compile(
    r"(?:have|use|let|haz\s+que)\s+(?P<reviewer>[^.,;\n]+?)\s+"
    r"(?:review|verify|audit|revise|revisar|verifique|verificar)"
    r"(?:[^.,;\n]*?(?:at|with|en|con)\s+(?:esfuerzo\s+)?(?P<effort1>low|medium|high|xhigh|minimal|off|bajo|medio|alto)(?:\s+effort)?)?",
    re.I,
)
_EFFORT_TRAIL_RE = re.compile(
    r"\b(?:at|with|en|con)\s+(?:esfuerzo\s+)?(?P<effort>low|medium|high|xhigh|minimal|off|bajo|medio|alto)(?:\s+effort)?\b",
    re.I,
)
_STAGE_AUTO_RE = re.compile(
    r"\b(?:in\s+stages|en\s+etapas|multi[- ]step|delegate|delegar|orchestrate|"
    r"orquest|unattended|sin\s+supervisi[oó]n|refactor\s+the\s+project)\b",
    re.I,
)
_PRESERVE_EDITS_RE = re.compile(
    r"\b(?:preserve\s+my\s+edits|keep\s+my\s+edits|preservar\s+mis\s+cambios|"
    r"mantener\s+mis\s+cambios)\b",
    re.I,
)
_UNATTENDED_RE = re.compile(
    r"\b(?:unattended|walk\s+away|sin\s+supervisi[oó]n)\b",
    re.I,
)
_CHECKS_RE = re.compile(
    r"\b(?:run\s+(?:the\s+)?(?:project\s+)?(?:checks|tests)|"
    r"ejecutar\s+(?:las\s+)?(?:pruebas|verificaciones))\b",
    re.I,
)
_READ_ONLY_DELEGATE_RE = re.compile(
    r"\b(?:research|explore|investigate|inspect|investigar|explorar)\b",
    re.I,
)
_IMPLEMENTATION_DELEGATE_RE = re.compile(
    r"\b(?:implement\w*|refactor\w*|edit\w*|fix\w*|code|coding|create|"
    r"add|update|write|build|modify|patch|change|rename|delete|remove|"
    r"migrate|wire|integrat\w*|develop|author|implementar|editar|corregir|"
    r"actualizar|crear|escribir|construir|modificar|refactorizar|cambios)\b",
    re.I,
)
_EXPLICIT_ROLE_RE = re.compile(
    r"(?:\brole\s*[:=]\s*|\b)(explore|general|verifier)\b"
    r"(?:\s+(?:worker|role|subagent|stage))?",
    re.I,
)


def infer_delegation_role(text: str, *, default: str = "general") -> str:
    """Infer the subagent role for a delegation clause/goal.

    Implementation verbs ALWAYS win over incidental research words (a real
    prompt often says "inspect ... and implement ..."), so an implementation
    slice can never be downgraded to read-only ``explore``.  Research-only
    text stays ``explore``; ambiguous text uses ``default``.
    """
    body = str(text or "")
    explicit = _EXPLICIT_ROLE_RE.search(body)
    if explicit:
        role = explicit.group(1).strip().lower()
        if role == "general" or not _IMPLEMENTATION_DELEGATE_RE.search(body):
            return role
    if _IMPLEMENTATION_DELEGATE_RE.search(body):
        return "general"
    if _READ_ONLY_DELEGATE_RE.search(body) or re.search(
            r"\b(?:read[- ]?only|audit|analy[sz]e|scan|survey|map)\b",
            body, re.I):
        return "explore"
    return default if default in SUBAGENT_ROLES else "general"
_CPU_ONLY_RE = re.compile(
    r"\b(?:cpu[- ]only|only\s+(?:on\s+)?cpu|solo\s+cpu|sin\s+gpu|no\s+gpu)\b",
    re.I,
)


def _split_worker_list(clause: str) -> list[str]:
    """Split ``'a separate Qwen 35B worker, Qwen 27B and DeepSeek Flash on local Strata'``."""
    # Extract trailing shared server qualifier like "on local Strata"
    shared_suffix = ""
    m_shared = re.search(
        r"\s+(on\s+(?:local\s+)?(?:strata|ollama|lemonade|llamacpp|llama-server|vllm))\s*$",
        clause, flags=re.I,
    )
    if m_shared:
        shared_suffix = " " + m_shared.group(1).strip()
        clause = clause[:m_shared.start()]
    parts = re.split(r"\s*,\s*|\s+\band\b\s+|\s+\by\b\s+", clause, flags=re.I)
    out: list[str] = []
    for part in parts:
        item = part.strip(" ,.;:")
        if not item:
            continue
        if shared_suffix and not re.search(r"\b(?:hosted|cloud|remote)\b", item, re.I):
            item = item + shared_suffix
        out.append(item)
    return out


def parse_delegation_prompt(prompt: str) -> ParsedDelegationPrompt:
    """Parse a default-chat English or Spanish delegation prompt."""
    text = str(prompt or "").strip()
    m_orch = _ORCHESTRATE_RE.search(text)
    parent_ref = m_orch.group("parent").strip() if m_orch else ""

    worker_requests: list[dict[str, Any]] = []
    # Implementation verbs always win over incidental "inspect/research"
    # words; research-only delegation remains read-only explore.
    default_role = infer_delegation_role(text, default="general")

    for m_del in _DELEGATE_RE.finditer(text):
        for raw_item in _split_worker_list(m_del.group("workers")):
            separate = bool(re.search(r"\b(?:separate|separad[oa]|dedicated)\b", raw_item, re.I))
            m_eff = _EFFORT_TRAIL_RE.search(raw_item)
            eff = ""
            ref_clean = raw_item
            if m_eff:
                eff = _EFFORT_ALIASES.get(m_eff.group("effort").lower(), m_eff.group("effort").lower())
                ref_clean = (raw_item[:m_eff.start()] + raw_item[m_eff.end():]).strip()
            item_role = infer_delegation_role(
                ref_clean, default=default_role)
            if default_role == "general" and item_role == "explore" \
                    and not _READ_ONLY_DELEGATE_RE.search(ref_clean):
                item_role = default_role
            worker_requests.append({
                "ref": ref_clean,
                "role": item_role,
                "thinking_effort": eff,
                "separate_instance": separate,
                "brief": f"Delegated {item_role} stage for {ref_clean}",
            })

    for m_rev in _REVIEW_RE.finditer(text):
        rev_ref = m_rev.group("reviewer").strip()
        eff_raw = m_rev.group("effort1") or ""
        if not eff_raw:
            m_eff = _EFFORT_TRAIL_RE.search(rev_ref)
            if m_eff:
                eff_raw = m_eff.group("effort")
                rev_ref = (rev_ref[:m_eff.start()] + rev_ref[m_eff.end():]).strip()
        eff = _EFFORT_ALIASES.get(eff_raw.lower(), eff_raw.lower()) if eff_raw else ""
        worker_requests.append({
            "ref": rev_ref,
            "role": "verifier",
            "thinking_effort": eff,
            "separate_instance": False,
            "brief": f"Independent review by {rev_ref}",
        })

    execution_mode = "auto" if (_STAGE_AUTO_RE.search(text) or worker_requests) else "task"
    preserve_edits = True if _PRESERVE_EDITS_RE.search(text) else True
    unattended = bool(_UNATTENDED_RE.search(text))
    run_checks = bool(_CHECKS_RE.search(text))
    cpu_only = bool(_CPU_ONLY_RE.search(text))

    return ParsedDelegationPrompt(
        execution_mode=execution_mode,
        parent_ref=parent_ref,
        worker_requests=tuple(worker_requests),
        preserve_user_edits=preserve_edits,
        unattended=unattended,
        run_checks=run_checks,
        verification_command="python -m pytest" if run_checks else "",
        cpu_only=cpu_only,
    )


# --------------------------------------------------------------------------- #
# Policy Narrowing & Authority Grants
# --------------------------------------------------------------------------- #


def derive_child_policy(
    parent_policy: Any,
    cfg: Any,
    role: str,
    *,
    evidence_scope: Sequence[str] = (),
    max_cost_usd: float = 0.0,
) -> Any:
    """Derive a strictly narrowed child policy for ``role``.

    - ``explore`` and ``verifier`` are ALWAYS forced read-only (``plan``).
    - ``general`` requires ``allow_subagents=True``, ``safe_mode=False``, and a
      non-read-only ``permission_mode``; otherwise raises ``PermissionError``.
    - Nested delegation (``cfg._depth >= 1``) is always refused.
    - Non-empty ``evidence_scope`` wraps the policy in ``_ScopedPolicyEngine``.
    """
    role_norm = str(role or "explore").strip().lower()
    if role_norm not in SUBAGENT_ROLES:
        raise ValueError(f"Unsupported subagent role: {role!r}")

    depth = int(getattr(cfg, "_depth", 0) or 0)
    if depth >= 1:
        raise PermissionError("Nested delegation is forbidden (subagents cannot spawn subagents).")

    safe_mode = bool(getattr(cfg, "safe_mode", False))
    perm_mode = str(getattr(cfg, "permission_mode", "ask") or "ask").strip().lower()
    allow_subagents = bool(getattr(cfg, "allow_subagents", False))

    if role_norm == "general":
        if safe_mode:
            raise PermissionError("Coding subagents (`general`) are denied in safe_mode.")
        if perm_mode in _READ_ONLY_PERMISSION_MODES:
            raise PermissionError(
                f"Coding subagents (`general`) are denied in read-only/plan mode ({perm_mode!r})."
            )
        if not allow_subagents:
            raise PermissionError(
                "Coding subagents (`general`) require allow_subagents = true."
            )

    root = getattr(cfg, "_root", None)
    if parent_policy is not None and hasattr(parent_policy, "child_policy"):
        narrowed = parent_policy.child_policy(
            role=role_norm,
            max_cost_usd=max(0.0, float(max_cost_usd or 0.0)),
        )
    else:
        forced = "plan" if role_norm in ("explore", "verifier") else ""
        narrowed = policy_mod.PolicyEngine(
            cfg, root=root, _forced_mode=forced,
        )
        if max_cost_usd and max_cost_usd > 0.0:
            narrowed.max_cost_usd = float(max_cost_usd)

    scope_tuple = tuple(str(s).strip() for s in (evidence_scope or ()) if str(s).strip())
    if scope_tuple:
        narrowed = subagent_mod._ScopedPolicyEngine(narrowed, scope_tuple)
    return narrowed


def apply_approved_grants(cfg: Any, grants: Mapping[str, Any]) -> Any:
    """Return an isolated run-only copy of ``cfg`` with approved grants applied.

    Never mutates global ``cfg``. Explicit ``safe_mode``, ``local_only``, or
    managed denials cannot be overridden by run-only grants (WP-9110 item 1.5).
    """
    isolated = copy.copy(cfg)
    safe_mode = bool(getattr(cfg, "safe_mode", False))
    local_only = bool(getattr(cfg, "local_only", False))
    allowed_keys = (
        "allow_subagents",
        "auto_route_allow_hosted",
        "allow_write",
        "allow_shell",
        "auto_resume_rate_limits",
        "max_cost",
    )
    for key in allowed_keys:
        if key not in grants:
            continue
        val = grants[key]
        if safe_mode and key in ("allow_subagents", "allow_write", "allow_shell") and val:
            continue
        if local_only and key == "auto_route_allow_hosted" and val:
            continue
        setattr(isolated, key, val)
    return isolated


# --------------------------------------------------------------------------- #
# Atomic Shared Budget Reservation Contract (A1)
# --------------------------------------------------------------------------- #


class DelegationBudgetGuard:
    """Thread-safe shared dollar/token reservation guard across concurrent workers (A1).

    Wraps :class:`pedacito.session_ctx.RunBudget` so concurrent hosted workers
    perform atomic cost reservations with zero overspend and immediately refuse
    unpriced hosted calls under a strict dollar cap.
    """

    def __init__(self, budget: session_ctx.RunBudget, *, max_tokens: int = 0) -> None:
        self.budget = budget
        self.max_tokens = max(0, int(max_tokens or 0))
        self._tokens_used = 0
        self._tok_lock = budget._lock

    @property
    def tokens_used(self) -> int:
        with self._tok_lock:
            return self._tokens_used

    def reserve(
        self,
        profile: ProfileResolution,
        input_tokens: int,
        max_output_tokens: int,
    ) -> str:
        """Atomically reserve budget for one worker call.

        Refuses unpriced hosted calls when ``budget.strict`` is True, and
        enforces ``max_tokens`` when configured.
        """
        est_tokens = max(0, int(input_tokens or 0)) + max(0, int(max_output_tokens or 0))
        if self.max_tokens > 0:
            with self._tok_lock:
                if self._tokens_used + est_tokens > self.max_tokens:
                    raise session_ctx.RunBudgetError(
                        f"Token budget exhausted ({self._tokens_used + est_tokens} > "
                        f"{self.max_tokens} max_tokens)."
                    )
        if self.budget.strict and profile.is_hosted and not profile.has_known_pricing:
            raise session_ctx.RunBudgetError(
                f"Strict cost cap: hosted profile '{profile.profile_name}' "
                f"({profile.model_id}) has unknown pricing; refusing to start "
                "an unpriced call."
            )
        return self.budget.reserve_call(
            input_tokens, max_output_tokens, profile.pricing_dict(),
        )

    def settle(
        self,
        reservation: str,
        actual_usd: float | None,
        *,
        actual_tokens: int = 0,
    ) -> None:
        self.budget.settle_call(reservation, actual_usd)
        if actual_tokens > 0:
            with self._tok_lock:
                self._tokens_used += int(actual_tokens)


# --------------------------------------------------------------------------- #
# Hardware-Aware Scheduling (WP-9315 / Slice 15A)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class HardwareCapacity:
    """Measured/declared hardware capacity relevant to delegation dispatch."""

    cpu_only: bool = False
    cpu_concurrency: int = 1
    independent_gpus: tuple[str, ...] = ()
    lan_endpoints: tuple[str, ...] = ()
    gpu_devices: tuple[tuple[str, str], ...] = ()
    resident_models: tuple[tuple[str, str], ...] = ()
    vram_total_gb: float = 0.0
    vram_free_gb: float = 0.0
    vram_headroom_gb: float = 0.0
    kv_headroom_tokens: int = 0
    kv_headroom_mb: float = 0.0
    can_parallel: bool = False
    parallel_kind: str = ""
    parallel_reason: str = ""
    max_lanes: int = 1
    explicit_selection: bool = True

    @property
    def resident_model_ids(self) -> tuple[str, ...]:
        seen: list[str] = []
        for _url, model in self.resident_models:
            if model and model not in seen:
                seen.append(model)
        return tuple(seen)

    @property
    def gpu_device_map(self) -> dict[str, str]:
        return {url: dev for url, dev in self.gpu_devices if url}

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_only": self.cpu_only,
            "cpu_concurrency": self.cpu_concurrency,
            "independent_gpus": list(self.independent_gpus),
            "lan_endpoints": list(self.lan_endpoints),
            "gpu_devices": [
                {"server_url": url, "device": dev}
                for url, dev in self.gpu_devices
            ],
            "resident_models": [
                {"server_url": url, "model_id": model}
                for url, model in self.resident_models
            ],
            "resident_model_ids": list(self.resident_model_ids),
            "vram_total_gb": self.vram_total_gb,
            "vram_free_gb": self.vram_free_gb,
            "vram_headroom_gb": self.vram_headroom_gb,
            "kv_headroom_tokens": self.kv_headroom_tokens,
            "kv_headroom_mb": self.kv_headroom_mb,
            "can_parallel": self.can_parallel,
            "parallel_kind": self.parallel_kind,
            "parallel_reason": self.parallel_reason,
            "max_lanes": self.max_lanes,
            "explicit_selection": self.explicit_selection,
        }

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass(frozen=True)
class ScheduleOption:
    """One priced dispatch option (sequential reuse, resident pair, parallel)."""

    mode: str
    allowed: bool = True
    parallel: bool = False
    lanes: tuple[tuple[str, ...], ...] = ()
    worker_ids: tuple[str, ...] = ()
    estimated_seconds: float = 0.0
    task_time_s: float = 0.0
    load_latency_s: float = 0.0
    swap_latency_s: float = 0.0
    queue_s: float = 0.0
    load_count: int = 0
    swap_count: int = 0
    reused: int = 0
    verified_tasks_per_hour: float = 0.0
    reason: str = ""
    reason_code: str = ""

    @property
    def estimated_wall_s(self) -> float:
        return self.estimated_seconds

    @property
    def loads(self) -> int:
        return self.load_count

    @property
    def swaps(self) -> int:
        return self.swap_count

    @property
    def feasible(self) -> bool:
        return self.allowed

    @property
    def independent_capacity_required(self) -> bool:
        return self.mode in ("parallel_independent", "parallel_lan",
                             "parallel_cpu", "parallel_dispatch")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "allowed": self.allowed,
            "feasible": self.allowed,
            "parallel": self.parallel,
            "lanes": [list(lane) for lane in self.lanes],
            "worker_ids": list(self.worker_ids),
            "estimated_seconds": round(self.estimated_seconds, 6),
            "estimated_wall_s": round(self.estimated_seconds, 6),
            "task_time_s": self.task_time_s,
            "load_latency_s": self.load_latency_s,
            "swap_latency_s": self.swap_latency_s,
            "queue_s": self.queue_s,
            "load_count": self.load_count,
            "loads": self.load_count,
            "swap_count": self.swap_count,
            "swaps": self.swap_count,
            "reused": self.reused,
            "verified_tasks_per_hour": self.verified_tasks_per_hour,
            "reason": self.reason,
            "reason_code": self.reason_code,
        }

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass(frozen=True)
class HardwareScheduleDecision:
    """The selected hardware-aware dispatch decision plus all priced options."""

    chosen: ScheduleOption
    options: tuple[ScheduleOption, ...] = ()
    capacity: HardwareCapacity = HardwareCapacity()
    reason: str = ""
    explicit_selection_preserved: bool = True
    cpu_only: bool = False

    @property
    def mode(self) -> str:
        return self.chosen.mode

    @property
    def parallel(self) -> bool:
        return bool(self.chosen.parallel)

    @property
    def lanes(self) -> tuple[tuple[str, ...], ...]:
        return self.chosen.lanes

    @property
    def estimated_seconds(self) -> float:
        return self.chosen.estimated_seconds

    @property
    def options_by_mode(self) -> dict[str, ScheduleOption]:
        return {opt.mode: opt for opt in self.options}

    def option(self, mode: str) -> ScheduleOption | None:
        return self.options_by_mode.get(mode)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.chosen.mode,
            "parallel": bool(self.chosen.parallel),
            "lanes": [list(lane) for lane in self.chosen.lanes],
            "estimated_seconds": round(self.chosen.estimated_seconds, 6),
            "verified_tasks_per_hour": self.chosen.verified_tasks_per_hour,
            "chosen": self.chosen.to_dict(),
            "options": [opt.to_dict() for opt in self.options],
            "capacity": self.capacity.to_dict(),
            "reason": self.reason,
            "explicit_selection_preserved": self.explicit_selection_preserved,
            "cpu_only": self.cpu_only,
        }

    def __getitem__(self, key: str) -> Any:
        if key in ("mode", "parallel", "lanes", "estimated_seconds"):
            return getattr(self, key)
        if key in self.__dataclass_fields__:
            return getattr(self, key)
        return self.chosen[key]

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except (AttributeError, KeyError):
            return default


def _canonical_url_for(value: str) -> str:
    url = str(value or "").strip()
    if not url:
        return ""
    try:
        from . import leases as leases_mod
        return leases_mod.canonical_device_url(url)
    except Exception:
        return url.rstrip("/")


def _url_host(value: str) -> str:
    try:
        return (urlparse(str(value or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


def _url_is_lan(value: str) -> bool:
    try:
        from . import leases as leases_mod
        return bool(leases_mod.is_lan_url(value))
    except Exception:
        return False


def _resolve_worker_profile(cfg: Any, ref: str) -> ProfileResolution | None:
    ref = str(ref or "").strip()
    if not ref:
        return None
    profiles = getattr(cfg, "profiles", None) if cfg is not None else None
    if isinstance(profiles, Mapping) and ref in profiles and isinstance(
            profiles.get(ref), Mapping):
        res, _issues = resolve_profile_ref(cfg, ref)
        if res is not None:
            return res
    if cfg is not None and (isinstance(profiles, Mapping) and profiles):
        try:
            res, issues = resolve_profile_ref(cfg, ref)
            if res is not None and not any(i.blocking for i in issues):
                return res
        except Exception:
            pass
    model_id = ref
    base_url = str(getattr(cfg, "base_url", "") or "") if cfg is not None else ""
    provider = str(getattr(cfg, "provider", "") or "") if cfg is not None else ""
    hosted = False
    if base_url:
        try:
            hosted = profile_endpoint_is_hosted(
                cfg, ref, {"base_url": base_url, "provider": provider,
                           "model": model_id})
        except Exception:
            hosted = False
    return ProfileResolution(
        requested_ref=ref, profile_name=ref, model_id=model_id,
        base_url=base_url, provider=provider, is_hosted=hosted,
        arch_family=subagent_mod.model_family(model_id),
        cpu_only=_cfg_cpu_only_local(cfg) and not hosted,
    )


def _worker_info(cfg: Any, worker: Any) -> dict[str, Any]:
    """Normalize a DelegationWorkerSpec / SubagentSpec / mapping to target data."""
    is_map = isinstance(worker, Mapping)
    def getv(*names: str, default: Any = None) -> Any:
        if is_map:
            for name in names:
                if name in worker and worker.get(name) is not None:
                    return worker.get(name)
            return default
        for name in names:
            if hasattr(worker, name):
                val = getattr(worker, name)
                if val is not None:
                    return val
        return default

    worker_id = str(getv("worker_id", "child_id", "id", default="") or "")
    role = str(getv("role", default="") or "")
    profile_obj = getv("profile_resolution", default=None)
    if profile_obj is None and not is_map:
        profile_obj = getattr(worker, "profile", None)
    elif profile_obj is None and is_map:
        profile_obj = worker.get("profile")
    if not isinstance(profile_obj, ProfileResolution):
        profile_ref = ""
        if isinstance(profile_obj, str):
            profile_ref = profile_obj
        elif isinstance(profile_obj, Mapping):
            profile_ref = str(profile_obj.get("profile_name")
                              or profile_obj.get("name") or "")
        elif profile_obj is not None:
            profile_ref = str(getattr(profile_obj, "profile_name", "")
                              or getattr(profile_obj, "model_id", "") or "")
        if not profile_ref:
            profile_ref = str(getv("profile_ref", "profile", "profile_name",
                                   default="") or "")
            if isinstance(getv("profile", default=""), Mapping):
                profile_ref = str(getv("profile").get("profile_name")
                                  or getv("profile").get("name") or "")
        profile_obj = _resolve_worker_profile(cfg, profile_ref) if profile_ref else None
    res: ProfileResolution | None = (
        profile_obj if isinstance(profile_obj, ProfileResolution) else None)
    model_id = str(getv("model_id", "model", default="") or "")
    base_url = str(getv("base_url", "server_url", default="") or "")
    is_hosted_val = getv("is_hosted", default=None)
    if res is not None:
        model_id = model_id or res.model_id
        base_url = base_url or res.base_url
    if not model_id and cfg is not None:
        model_id = str(getattr(cfg, "model", "") or "")
    if not base_url and cfg is not None:
        base_url = str(getattr(cfg, "base_url", "") or "")
    if is_hosted_val is None:
        is_hosted = bool(res.is_hosted) if res is not None else False
        if not is_hosted and base_url:
            try:
                is_hosted = profile_endpoint_is_hosted(
                    cfg, res.profile_name if res is not None else model_id,
                    {"base_url": base_url,
                     "provider": getattr(cfg, "provider", "") if cfg is not None else "",
                     "model": model_id})
            except Exception:
                is_hosted = False
    else:
        is_hosted = bool(is_hosted_val)
    cpu_val = getv("cpu_only", default=None)
    if cpu_val is None:
        cpu_val = bool(res.cpu_only) if res is not None else False
    cpu_only = bool(cpu_val) and not is_hosted
    device = str(getv("device", default="") or "")
    gpu_device = str(getv("gpu_device", default="") or "")
    if res is not None:
        device = device or res.device
        gpu_device = gpu_device or res.gpu_device
    if device.strip().lower() in ("cpu", "cpu-only", "cpuonly"):
        cpu_only = True
    if cpu_only:
        device = "cpu"
        gpu_device = ""
    profile_name = ""
    if res is not None:
        profile_name = res.profile_name
    elif isinstance(profile_obj, str):
        profile_name = profile_obj
    return {
        "worker_id": worker_id,
        "role": role,
        "profile": profile_name,
        "model_id": model_id,
        "base_url": base_url,
        "is_hosted": is_hosted,
        "cpu_only": cpu_only,
        "device": device,
        "gpu_device": gpu_device,
        "explicit": True,
    }


def _worker_key(info: Mapping[str, Any]) -> tuple[str, str]:
    return (_canonical_url_for(str(info.get("base_url") or "")),
            str(info.get("model_id") or ""))


def _normalize_resident_entries(entries: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if entries is None:
        return out
    if isinstance(entries, Mapping):
        iterable: list[Any] = []
        for key, value in entries.items():
            if isinstance(value, (list, tuple, set)):
                for item in value:
                    iterable.append({"server_url": key, "model_id": str(item)})
            elif isinstance(value, Mapping):
                iterable.append(value)
        entries = iterable
    for item in (entries or ()):  # type: ignore[assignment]
        url = model = ""
        if isinstance(item, Mapping):
            url = str(item.get("server_url") or item.get("base_url")
                      or item.get("url") or "")
            model = str(item.get("model_id") or item.get("model") or "")
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            url, model = str(item[0]), str(item[1])
        else:
            key = getattr(item, "key", None)
            if key is not None:
                url = str(getattr(key, "server_url", "") or "")
                model = str(getattr(key, "model_id", "") or "")
            else:
                model = str(getattr(item, "model_id", "") or str(item))
        if not model:
            continue
        pair = (_canonical_url_for(url), model)
        if pair not in out:
            out.append(pair)
    return out


def _manager_residents(manager: Any, telemetry: Mapping[str, Any] | None = None) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    if telemetry is None and manager is not None:
        fn = getattr(manager, "telemetry", None)
        if callable(fn):
            try:
                telemetry = fn()
            except Exception:
                telemetry = None
    if isinstance(telemetry, Mapping):
        residency = telemetry.get("residency")
        if isinstance(residency, Mapping):
            raw = residency.get("resident") or residency.get("resident_models")
            entries.extend(_normalize_resident_entries(raw))
        if not entries:
            entries.extend(_normalize_resident_entries(
                telemetry.get("resident_models")))
    if manager is not None:
        try:
            snap_fn = getattr(manager, "snapshot", None)
            snap = snap_fn() if callable(snap_fn) else None
            if isinstance(snap, Mapping):
                raw_leases = [
                    {"server_url": rec.get("server_url"),
                     "model_id": rec.get("model_id")}
                    for rec in (snap.get("active_leases") or [])
                    if isinstance(rec, Mapping)
                ]
                entries.extend(_normalize_resident_entries(raw_leases))
                if snap.get("resident_models"):
                    entries.extend(_normalize_resident_entries(
                        [{"model_id": m} for m in snap.get("resident_models") or []]))
        except Exception:
            pass
    seen: list[tuple[str, str]] = []
    for pair in entries:
        if pair not in seen:
            seen.append(pair)
    return seen


def _profile_extra_value(cfg: Any, info: Mapping[str, Any], *keys: str) -> Any:
    profiles = getattr(cfg, "profiles", None) if cfg is not None else None
    if isinstance(profiles, Mapping):
        name = str(info.get("profile") or "")
        body = profiles.get(name)
        if isinstance(body, Mapping):
            for key in keys:
                if key in body and body.get(key) is not None:
                    return body.get(key)
        model = str(info.get("model_id") or "")
        for pname, pbody in profiles.items():
            if not isinstance(pbody, Mapping):
                continue
            if str(pbody.get("model") or pname) == model:
                for key in keys:
                    if key in pbody and pbody.get(key) is not None:
                        return pbody.get(key)
    return None


def _endpoint_concurrency(cfg: Any, info: Mapping[str, Any]) -> int:
    raw = _profile_extra_value(cfg, info, "max_concurrency")
    if raw is None and cfg is not None:
        raw = getattr(cfg, "max_concurrency", 0)
    try:
        val = int(raw or 0)
    except (TypeError, ValueError):
        val = 0
    return max(1, val) if val > 0 else 1


def detect_hardware_capacity(
    cfg: Any = None,
    *,
    workers: Sequence[Any] = (),
    parent: Any = None,
    manager: Any = None,
    server_states: Sequence[Mapping[str, Any]] | None = None,
    hardware_snapshot: Mapping[str, Any] | None = None,
    resident_models: Any = None,
    telemetry: Mapping[str, Any] | None = None,
) -> HardwareCapacity:
    """Measure/derive hardware capacity without assuming unverified topology.

    Parallel inference is permitted only for verified independent GPUs
    (explicit distinct ``gpu_device``/``gpu_devices``), independent LAN
    capacity (distinct LAN servers or an explicit LAN stream limit), or an
    explicit CPU concurrency limit. Same-host loopback servers with unknown
    placement stay a single serialized GPU pool.
    """
    infos = [_worker_info(cfg, w) for w in (workers or ())]
    parent_info = _worker_info(cfg, parent) if parent is not None else None
    if manager is None:
        mgr_single = True
    else:
        mgr_single = bool(getattr(manager, "single_gpu_pool", True))
    del mgr_single

    all_infos = list(infos)
    if parent_info is not None and parent_info.get("model_id"):
        all_infos.append(parent_info)

    endpoint_devices: dict[str, str] = {}
    # cfg.gpu_devices mapping
    if cfg is not None:
        mapping = getattr(cfg, "gpu_devices", None)
        if isinstance(mapping, Mapping):
            for key, value in mapping.items():
                if value:
                    endpoint_devices[_canonical_url_for(str(key))] = str(value)
        top_dev = str(getattr(cfg, "gpu_device", "") or "").strip()
        if top_dev and top_dev.lower() not in ("cpu", "cpu-only", "cpuonly"):
            # top-level assignment only informs endpoints when nothing more
            # specific exists; all endpoints sharing it remain one device.
            endpoint_devices.setdefault("*", top_dev)

    for info in all_infos:
        if info.get("is_hosted"):
            continue
        canon = _canonical_url_for(str(info.get("base_url") or ""))
        dev = str(info.get("gpu_device") or "").strip()
        if dev and dev.lower() not in ("cpu", "cpu-only", "cpuonly"):
            endpoint_devices[canon] = dev
    # profiles may name endpoints not currently in workers (parent/resident)
    if cfg is not None:
        profiles = getattr(cfg, "profiles", None)
        if isinstance(profiles, Mapping):
            for name, body in profiles.items():
                if not isinstance(body, Mapping):
                    continue
                url = str(body.get("base_url")
                          or getattr(cfg, "base_url", "") or "")
                canon = _canonical_url_for(url)
                dev = body.get("gpu_device")
                if dev is None and body.get("device") is not None:
                    raw_dev = str(body.get("device") or "").strip()
                    if raw_dev.lower() not in ("cpu", "cpu-only", "cpuonly"):
                        dev = raw_dev
                if dev and canon:
                    endpoint_devices[canon] = str(dev).strip()

    def _device_for(url: str) -> str:
        canon = _canonical_url_for(url)
        if canon in endpoint_devices:
            return endpoint_devices[canon]
        if "*" in endpoint_devices:
            # Only apply a top-level device when there is no conflicting
            # endpoint-specific assignment anywhere.
            specific = {d for k, d in endpoint_devices.items() if k != "*"}
            if not specific:
                return endpoint_devices["*"]
        return ""

    gpu_pairs: list[tuple[str, str]] = []
    for canonical, dev in sorted(endpoint_devices.items()):
        if canonical == "*":
            continue
        gpu_pairs.append((canonical, dev))
    used_devices: list[str] = []
    used_lan_urls: list[str] = []
    local_infos = [i for i in infos if not i.get("is_hosted")]
    cpu_workers = [i for i in local_infos if i.get("cpu_only")]
    gpu_workers = [i for i in local_infos if not i.get("cpu_only")]
    for info in local_infos:
        url = str(info.get("base_url") or "")
        if info.get("cpu_only"):
            continue
        dev = _device_for(url)
        if dev and dev not in used_devices:
            used_devices.append(dev)
        if _url_is_lan(url):
            canon = _canonical_url_for(url)
            if canon not in used_lan_urls:
                used_lan_urls.append(canon)
    # Parent endpoint counts toward physical capacity even when no worker is
    # assigned there.
    if parent_info is not None and not parent_info.get("is_hosted") \
            and not parent_info.get("cpu_only"):
        url = str(parent_info.get("base_url") or "")
        dev = _device_for(url)
        if dev and dev not in used_devices:
            used_devices.append(dev)
        if _url_is_lan(url):
            canon = _canonical_url_for(url)
            if canon not in used_lan_urls:
                used_lan_urls.append(canon)

    cfg_cpu_only = _cfg_cpu_only_local(cfg)
    all_local_cpu_only = bool(local_infos) and not gpu_workers and bool(cpu_workers)
    cpu_only = bool(cfg_cpu_only or all_local_cpu_only)

    # Explicit CPU concurrency limit (respects profile-level overrides).
    cpu_limit_raw: Any = None
    for source in list(reversed([i for i in local_infos if i.get("cpu_only")])) + [None]:
        if source is None:
            break
        val = _profile_extra_value(cfg, source, "cpu_max_concurrency",
                                   "cpu_concurrency", "cpu_workers",
                                   "max_concurrency")
        if val is not None:
            cpu_limit_raw = val
            break
    if cpu_limit_raw is None and cfg is not None:
        for attr in ("cpu_max_concurrency", "cpu_concurrency", "cpu_workers",
                     "max_concurrency"):
            val = getattr(cfg, attr, None)
            if val is not None:
                try:
                    if int(val or 0) > 0:
                        cpu_limit_raw = val
                        break
                except (TypeError, ValueError):
                    continue
    try:
        cpu_concurrency = max(1, int(cpu_limit_raw or 1))
    except (TypeError, ValueError):
        cpu_concurrency = 1

    # Residents: explicit > manager telemetry/snapshot > server states > cfg.
    residents: list[tuple[str, str]] = []
    residents.extend(_normalize_resident_entries(resident_models))
    residents.extend(_manager_residents(manager, telemetry))
    for state in (server_states or ()):
        if not isinstance(state, Mapping):
            continue
        url = str(state.get("base_url") or state.get("url") or "")
        for model in (state.get("loaded_models")
                      or state.get("resident_models")
                      or state.get("loaded_model") or ()):
            if isinstance(model, Mapping):
                model = model.get("id") or model.get("model") or ""
            if model:
                residents.append((_canonical_url_for(url), str(model)))
    if cfg is not None:
        loaded = getattr(cfg, "loaded_models", None)
        if isinstance(loaded, Mapping):
            for url, models in loaded.items():
                if isinstance(models, str):
                    models = [models]
                for model in (models or ()):
                    if model:
                        residents.append((_canonical_url_for(str(url)), str(model)))
        elif isinstance(loaded, (list, tuple, set)):
            base = str(getattr(cfg, "base_url", "") or "")
            for model in loaded:
                if model:
                    if isinstance(model, Mapping):
                        url = str(model.get("base_url") or base)
                        mid = str(model.get("model_id") or model.get("model") or "")
                        if mid:
                            residents.append((_canonical_url_for(url), mid))
                    else:
                        residents.append((_canonical_url_for(base), str(model)))
    # Parent model is resident while the parent holds its lease/client.
    if parent_info is not None and not parent_info.get("is_hosted") \
            and parent_info.get("model_id"):
        residents.append((_canonical_url_for(str(parent_info.get("base_url") or "")),
                          str(parent_info.get("model_id") or "")))
    dedup_res: list[tuple[str, str]] = []
    for pair in residents:
        if pair not in dedup_res:
            dedup_res.append(pair)
    residents = dedup_res

    # Headroom measurement (VRAM / KV cache).
    headroom: dict[str, Any] = {}
    if isinstance(telemetry, Mapping) and isinstance(telemetry.get("headroom"), Mapping):
        headroom.update(dict(telemetry["headroom"]))
    measured = {}
    try:
        from . import leases as leases_mod
        measured = leases_mod.measure_hardware_headroom(
            cfg, snapshot=dict(hardware_snapshot) if hardware_snapshot else None)
    except Exception:
        measured = {}
    if measured:
        for key in ("vram_total_gb", "vram_free_gb", "vram_headroom_gb",
                    "kv_headroom_tokens", "kv_headroom_mb"):
            if measured.get(key) not in (None, 0, 0.0) or key not in headroom:
                headroom[key] = measured.get(key, headroom.get(key, 0))

    # Parallel eligibility: independent GPU or LAN capacity (or explicit CPU).
    can_parallel = False
    parallel_kind = ""
    parallel_reason = ""
    max_lanes = 1
    if cpu_only:
        if cpu_concurrency > 1:
            can_parallel = True
            parallel_kind = "cpu"
            max_lanes = cpu_concurrency
            parallel_reason = (
                f"explicit CPU-only concurrency limit {cpu_concurrency}")
        else:
            parallel_reason = (
                "CPU-only execution respects its single-stream/CPU limit")
    else:
        lan_hosts = {_url_host(u) for u in used_lan_urls if _url_host(u)}
        # LAN stream capacity on a single LAN endpoint with explicit
        # max_concurrency > 1 still counts as LAN capacity.
        lan_stream_cap = 1
        for info in local_infos:
            if info.get("cpu_only") or info.get("is_hosted"):
                continue
            url = str(info.get("base_url") or "")
            if _url_is_lan(url):
                lan_stream_cap = max(lan_stream_cap,
                                     _endpoint_concurrency(cfg, info))
        if len(used_devices) >= 2:
            can_parallel = True
            parallel_kind = "independent_gpu"
            max_lanes = len(used_devices)
            parallel_reason = (
                "independent GPUs configured: " + ", ".join(sorted(used_devices)))
        elif len(lan_hosts) >= 2:
            can_parallel = True
            parallel_kind = "lan"
            max_lanes = max(len(lan_hosts), lan_stream_cap)
            parallel_reason = (
                "independent LAN endpoints: " + ", ".join(sorted(lan_hosts)))
        elif len(lan_hosts) == 1 and lan_stream_cap > 1:
            can_parallel = True
            parallel_kind = "lan"
            max_lanes = lan_stream_cap
            parallel_reason = (
                f"LAN endpoint stream capacity {lan_stream_cap}")
        elif bool(getattr(cfg, "hardware_parallel_lan", False) if cfg else False):
            can_parallel = True
            parallel_kind = "lan"
            max_lanes = max(2, int(getattr(cfg, "max_concurrency", 2) or 2))
            parallel_reason = "explicit LAN parallel capacity"
        else:
            parallel_reason = (
                "single GPU / unknown topology: real parallel inference "
                "requires independent GPU or LAN capacity")

    return HardwareCapacity(
        cpu_only=cpu_only,
        cpu_concurrency=cpu_concurrency,
        independent_gpus=tuple(sorted(set(used_devices))),
        lan_endpoints=tuple(used_lan_urls),
        gpu_devices=tuple(gpu_pairs),
        resident_models=tuple(residents),
        vram_total_gb=float(headroom.get("vram_total_gb", 0.0) or 0.0),
        vram_free_gb=float(headroom.get("vram_free_gb", 0.0) or 0.0),
        vram_headroom_gb=float(headroom.get("vram_headroom_gb", 0.0) or 0.0),
        kv_headroom_tokens=int(headroom.get("kv_headroom_tokens", 0) or 0),
        kv_headroom_mb=float(headroom.get("kv_headroom_mb", 0.0) or 0.0),
        can_parallel=can_parallel,
        parallel_kind=parallel_kind,
        parallel_reason=parallel_reason,
        max_lanes=max(1, int(max_lanes)),
        explicit_selection=True,
    )


def _cfg_number(cfg: Any, names: tuple[str, ...], default: float) -> float:
    if cfg is not None:
        for name in names:
            raw = getattr(cfg, name, None)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(val) and val >= 0.0:
                return val
    return float(default)


def _pricing_params(
    cfg: Any,
    telemetry: Mapping[str, Any] | None,
    *,
    load_latency_s: float | None = None,
    swap_latency_s: float | None = None,
    queue_s: float | None = None,
    task_time_s: float | None = None,
    verified_rate: float = 1.0,
) -> dict[str, float]:
    def _telemetry_avg(key: str, group: str = "avg_s") -> float | None:
        if not isinstance(telemetry, Mapping):
            return None
        block = telemetry.get(key)
        if not isinstance(block, Mapping):
            return None
        try:
            count = int(block.get("count", 0) or 0)
        except (TypeError, ValueError):
            count = 0
        if count <= 0:
            return None
        try:
            val = float(block.get(group) or 0.0)
        except (TypeError, ValueError):
            return None
        return val if math.isfinite(val) and val >= 0.0 else None

    t_load = _telemetry_avg("load_latency")
    t_swap = _telemetry_avg("swap_latency")
    t_queue = None
    if isinstance(telemetry, Mapping):
        q = telemetry.get("queue")
        if isinstance(q, Mapping):
            w = q.get("wait")
            if isinstance(w, Mapping):
                try:
                    if int(w.get("count", 0) or 0) > 0:
                        t_queue = float(w.get("avg_s") or 0.0)
                except (TypeError, ValueError):
                    t_queue = None
    load_v = (
        float(load_latency_s) if load_latency_s is not None else
        (t_load if t_load is not None else _cfg_number(
            cfg, ("hardware_load_latency_s", "hw_load_latency_s",
                  "estimated_load_latency_s", "load_latency_s",
                  "_hw_load_latency_s"), 5.0))
    )
    swap_v = (
        float(swap_latency_s) if swap_latency_s is not None else
        (t_swap if t_swap is not None else _cfg_number(
            cfg, ("hardware_swap_latency_s", "hw_swap_latency_s",
                  "estimated_swap_latency_s", "swap_latency_s",
                  "_hw_swap_latency_s"), 2.0))
    )
    queue_v = (
        float(queue_s) if queue_s is not None else
        (t_queue if t_queue is not None else _cfg_number(
            cfg, ("hardware_queue_s", "hw_queue_s", "queue_s"), 0.0))
    )
    task_v = (
        float(task_time_s) if task_time_s is not None else
        _cfg_number(cfg, ("hardware_task_time_s", "hw_task_time_s",
                          "estimated_task_time_s", "task_time_s",
                          "_hw_task_time_s"), 30.0)
    )
    try:
        rate = float(verified_rate)
    except (TypeError, ValueError):
        rate = 1.0
    if not math.isfinite(rate) or rate < 0.0:
        rate = 1.0
    return {
        "load_latency_s": max(0.0, load_v),
        "swap_latency_s": max(0.0, swap_v),
        "queue_s": max(0.0, queue_v),
        "task_time_s": max(0.0, task_v),
        "verified_rate": rate,
    }


def _verified_rate_for(tasks: int, seconds: float, rate: float) -> float:
    if tasks <= 0 or seconds <= 0.0:
        return 0.0
    return round((tasks / seconds) * 3600.0 * rate, 3)


def _resident_set(resident_models: Any, capacity: HardwareCapacity | None,
                  parent_info: Mapping[str, Any] | None) -> set[tuple[str, str]]:
    entries = _normalize_resident_entries(resident_models)
    if capacity is not None:
        entries.extend(list(capacity.resident_models))
    if parent_info is not None and not parent_info.get("is_hosted") \
            and parent_info.get("model_id"):
        entries.append(_worker_key(parent_info))
    return set(entries)


def _lane_price(
    lane_infos: list[dict[str, Any]],
    *,
    resident: set[tuple[str, str]],
    params: Mapping[str, float],
    initial_active: tuple[str, str] | None = None,
) -> dict[str, Any]:
    groups: list[tuple[tuple[str, str], list[dict[str, Any]]]] = []
    for info in lane_infos:
        key = _worker_key(info)
        for existing_key, items in groups:
            if existing_key == key:
                items.append(info)
                break
        else:
            groups.append((key, [info]))
    current_active = initial_active
    loads = swaps = reused = 0
    for key, items in groups:
        if key in resident:
            reused += len(items)
            current_active = key
            continue
        loads += 1
        if current_active is not None and current_active != key:
            swaps += 1
        current_active = key
    secs = (
        len(lane_infos) * params["task_time_s"]
        + loads * params["load_latency_s"]
        + swaps * params["swap_latency_s"]
        + len(lane_infos) * params["queue_s"]
    )
    return {
        "seconds": max(0.0, secs),
        "loads": loads,
        "swaps": swaps,
        "reused": reused,
        "groups": [key for key, _ in groups],
    }


def price_sequential_reuse(
    workers: Sequence[Any],
    *,
    cfg: Any = None,
    capacity: HardwareCapacity | None = None,
    parent: Any = None,
    resident_models: Any = None,
    telemetry: Mapping[str, Any] | None = None,
    load_latency_s: float | None = None,
    swap_latency_s: float | None = None,
    queue_s: float | None = None,
    task_time_s: float | None = None,
    verified_rate: float = 1.0,
) -> ScheduleOption:
    """Price running all workers sequentially, reusing resident weights."""
    infos = [_worker_info(cfg, w) for w in (workers or ())]
    parent_info = _worker_info(cfg, parent) if parent is not None else None
    params = _pricing_params(
        cfg, telemetry, load_latency_s=load_latency_s,
        swap_latency_s=swap_latency_s, queue_s=queue_s,
        task_time_s=task_time_s, verified_rate=verified_rate)
    resident = _resident_set(resident_models, capacity, parent_info)
    # Order groups: resident/parent models first (0-swap reuse), then arrival.
    ordered: list[dict[str, Any]] = []
    seen_order: list[tuple[str, str]] = []
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for info in infos:
        key = _worker_key(info)
        if key not in by_key:
            by_key[key] = []
            seen_order.append(key)
        by_key[key].append(info)
    for key in sorted(seen_order, key=lambda k: 0 if k in resident else 1):
        ordered.extend(by_key[key])
    initial_active = None
    if parent_info is not None and not parent_info.get("is_hosted"):
        initial_active = _worker_key(parent_info)
    priced = _lane_price(
        ordered, resident=resident, params=params,
        initial_active=initial_active)
    lane_ids = tuple(str(i.get("worker_id") or "") for i in ordered)
    mode = "sequential_reuse"
    reason = (
        f"sequential reuse: {priced['loads']} load(s), "
        f"{priced['swaps']} swap(s), {priced['reused']} resident reuse(s)")
    return ScheduleOption(
        mode=mode,
        allowed=True,
        parallel=False,
        lanes=(lane_ids,) if lane_ids else (),
        worker_ids=tuple(str(i.get("worker_id") or "") for i in infos),
        estimated_seconds=round(priced["seconds"], 6),
        task_time_s=params["task_time_s"],
        load_latency_s=params["load_latency_s"],
        swap_latency_s=params["swap_latency_s"],
        queue_s=params["queue_s"],
        load_count=priced["loads"],
        swap_count=priced["swaps"],
        reused=priced["reused"],
        verified_tasks_per_hour=_verified_rate_for(
            len(infos), priced["seconds"], params["verified_rate"]),
        reason=reason,
        reason_code="sequential_reuse",
    )


def price_resident_pair(
    workers: Sequence[Any],
    *,
    cfg: Any = None,
    capacity: HardwareCapacity | None = None,
    parent: Any = None,
    resident_models: Any = None,
    telemetry: Mapping[str, Any] | None = None,
    load_latency_s: float | None = None,
    swap_latency_s: float | None = None,
    queue_s: float | None = None,
    task_time_s: float | None = None,
    verified_rate: float = 1.0,
) -> ScheduleOption:
    """Price concurrent dispatch of two models that are already resident."""
    infos = [_worker_info(cfg, w) for w in (workers or ())]
    parent_info = _worker_info(cfg, parent) if parent is not None else None
    params = _pricing_params(
        cfg, telemetry, load_latency_s=load_latency_s,
        swap_latency_s=swap_latency_s, queue_s=queue_s,
        task_time_s=task_time_s, verified_rate=verified_rate)
    cap = capacity or detect_hardware_capacity(
        cfg, workers=workers, parent=parent, manager=None, telemetry=telemetry)
    resident = _resident_set(resident_models, cap, parent_info)
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    order: list[tuple[str, str]] = []
    for info in infos:
        key = _worker_key(info)
        if key not in by_key:
            by_key[key] = []
            order.append(key)
        by_key[key].append(info)
    resident_keys = [k for k in order if k in resident]
    if not cap.can_parallel or len(resident_keys) < 2:
        reason_code = (
            "no_independent_capacity" if not cap.can_parallel
            else "fewer_than_two_resident_models")
        reason = (
            cap.parallel_reason if not cap.can_parallel
            else "fewer than two distinct resident models to pair")
        return ScheduleOption(
            mode="resident_pair", allowed=False, parallel=True,
            worker_ids=tuple(str(i.get("worker_id") or "") for i in infos),
            estimated_seconds=0.0,
            task_time_s=params["task_time_s"],
            load_latency_s=params["load_latency_s"],
            swap_latency_s=params["swap_latency_s"],
            queue_s=params["queue_s"],
            verified_tasks_per_hour=0.0,
            reason=reason, reason_code=reason_code,
        )
    max_lanes = max(1, int(cap.max_lanes or 1))
    lane_groups: list[list[dict[str, Any]]] = []
    resident_lane_count = 0
    for key in order:
        items = by_key[key]
        if key in resident and len(lane_groups) < max_lanes:
            lane_groups.append(list(items))
            resident_lane_count += 1
        elif lane_groups:
            # Non-resident or extra resident models queue behind the shortest
            # existing lane (priced with its load/swap cost).
            target = min(range(len(lane_groups)), key=lambda i: len(lane_groups[i]))
            lane_groups[target].extend(items)
        else:
            lane_groups.append(list(items))
    if resident_lane_count < 2 or len(lane_groups) < 2:
        return ScheduleOption(
            mode="resident_pair", allowed=False, parallel=True,
            worker_ids=tuple(str(i.get("worker_id") or "") for i in infos),
            estimated_seconds=0.0,
            task_time_s=params["task_time_s"],
            load_latency_s=params["load_latency_s"],
            swap_latency_s=params["swap_latency_s"],
            queue_s=params["queue_s"],
            verified_tasks_per_hour=0.0,
            reason="resident models cannot be placed on two lanes",
            reason_code="resident_pair_no_lane",
        )
    lane_prices = [
        _lane_price(lane, resident=resident, params=params)
        for lane in lane_groups
    ]
    lanes = tuple(tuple(str(i.get("worker_id") or "") for i in lane)
                  for lane in lane_groups)
    wall = max((p["seconds"] for p in lane_prices), default=0.0)
    loads = sum(p["loads"] for p in lane_prices)
    swaps = sum(p["swaps"] for p in lane_prices)
    reused = sum(p["reused"] for p in lane_prices)
    reason = (
        f"resident pair: {resident_lane_count} resident model lane(s), "
        f"no swap for resident work, wall {wall:.2f}s")
    return ScheduleOption(
        mode="resident_pair",
        allowed=True,
        parallel=True,
        lanes=lanes,
        worker_ids=tuple(str(i.get("worker_id") or "") for i in infos),
        estimated_seconds=round(wall, 6),
        task_time_s=params["task_time_s"],
        load_latency_s=params["load_latency_s"],
        swap_latency_s=params["swap_latency_s"],
        queue_s=params["queue_s"],
        load_count=loads,
        swap_count=swaps,
        reused=reused,
        verified_tasks_per_hour=_verified_rate_for(
            len(infos), wall, params["verified_rate"]),
        reason=reason,
        reason_code="resident_pair",
    )


def price_parallel_dispatch(
    workers: Sequence[Any],
    *,
    cfg: Any = None,
    capacity: HardwareCapacity | None = None,
    parent: Any = None,
    resident_models: Any = None,
    telemetry: Mapping[str, Any] | None = None,
    load_latency_s: float | None = None,
    swap_latency_s: float | None = None,
    queue_s: float | None = None,
    task_time_s: float | None = None,
    verified_rate: float = 1.0,
) -> ScheduleOption:
    """Price parallel dispatch and refuse it without independent capacity."""
    infos = [_worker_info(cfg, w) for w in (workers or ())]
    parent_info = _worker_info(cfg, parent) if parent is not None else None
    params = _pricing_params(
        cfg, telemetry, load_latency_s=load_latency_s,
        swap_latency_s=swap_latency_s, queue_s=queue_s,
        task_time_s=task_time_s, verified_rate=verified_rate)
    cap = capacity or detect_hardware_capacity(
        cfg, workers=workers, parent=parent, manager=None, telemetry=telemetry)
    resident = _resident_set(resident_models, cap, parent_info)
    worker_ids = tuple(str(i.get("worker_id") or "") for i in infos)

    def _disallowed(code: str, reason: str) -> ScheduleOption:
        return ScheduleOption(
            mode="parallel_dispatch", allowed=False, parallel=True,
            worker_ids=worker_ids, estimated_seconds=0.0,
            task_time_s=params["task_time_s"],
            load_latency_s=params["load_latency_s"],
            swap_latency_s=params["swap_latency_s"],
            queue_s=params["queue_s"],
            verified_tasks_per_hour=0.0,
            reason=reason, reason_code=code,
        )

    local_infos = [i for i in infos if not i.get("is_hosted")]
    if local_infos and not cap.can_parallel:
        return _disallowed("no_independent_capacity", cap.parallel_reason)
    if not infos:
        return _disallowed("no_workers", "no workers to dispatch")

    # Build per-resource lanes with explicit capacity limits.
    resources: list[str] = []
    capacity_by_resource: dict[str, int] = {}
    workers_by_resource: dict[str, list[dict[str, Any]]] = {}
    for info in infos:
        key = _worker_key(info)
        del key
        if info.get("is_hosted"):
            res = f"hosted:{_canonical_url_for(str(info.get('base_url') or ''))}"
            cap_n = max(1, int(getattr(cfg, "subagent_max_parallel", 3) or 3)
                        if cfg is not None else 3)
        elif info.get("cpu_only"):
            res = "cpu"
            cap_n = max(1, int(cap.cpu_concurrency or 1))
        else:
            url = str(info.get("base_url") or "")
            dev = str(info.get("gpu_device") or _device_for_url(url, cap))
            if dev:
                res = f"gpu:{dev}"
                cap_n = 1
            elif _url_is_lan(url):
                host = _url_host(url) or _canonical_url_for(url)
                res = f"lan:{host}"
                cap_n = _endpoint_concurrency(cfg, info)
                if cap.parallel_kind == "lan":
                    cap_n = max(cap_n, 1 if len(cap.lan_endpoints) > 1 else cap.max_lanes)
            else:
                res = f"local:{_canonical_url_for(url)}"
                cap_n = 1
        if res not in workers_by_resource:
            workers_by_resource[res] = []
            resources.append(res)
            capacity_by_resource[res] = cap_n
        workers_by_resource[res].append(info)

    # A single resource with concurrency 1 means there is no real parallel
    # lane pair -> refuse parallel inference (must fall back to serial reuse).
    total_lane_slots = sum(
        min(len(workers_by_resource[r]), max(1, capacity_by_resource[r]))
        for r in resources)
    if total_lane_slots < 2:
        return _disallowed(
            "no_independent_capacity",
            "parallel dispatch needs at least two independent GPU/LAN/CPU lanes: "
            + cap.parallel_reason)

    lane_groups: list[list[dict[str, Any]]] = []
    for res in resources:
        items = workers_by_resource[res]
        slots = min(max(1, capacity_by_resource[res]), len(items))
        if slots <= 1:
            lane_groups.append(items)
            continue
        # Spread across explicit slots (e.g. CPU limit / LAN streams).
        per_slot: list[list[dict[str, Any]]] = [[] for _ in range(slots)]
        for idx, info in enumerate(items):
            per_slot[idx % slots].append(info)
        lane_groups.extend([slot for slot in per_slot if slot])
    if len(lane_groups) < 2:
        return _disallowed(
            "no_independent_capacity",
            "only one dispatch lane available; parallel inference refused")
    lane_prices = []
    for lane in lane_groups:
        initial_active = None
        if parent_info is not None and not parent_info.get("is_hosted"):
            # Different lane/resource means parent weights on this server only
            # matter when the keys match; matching keys are already resident.
            initial_active = _worker_key(parent_info)
        lane_prices.append(_lane_price(
            lane, resident=resident, params=params,
            initial_active=initial_active))
    lanes = tuple(tuple(str(i.get("worker_id") or "") for i in lane)
                  for lane in lane_groups)
    wall = max((p["seconds"] for p in lane_prices), default=0.0)
    loads = sum(p["loads"] for p in lane_prices)
    swaps = sum(p["swaps"] for p in lane_prices)
    reused = sum(p["reused"] for p in lane_prices)
    if cap.parallel_kind == "independent_gpu":
        mode = "parallel_independent"
        reason = f"parallel independent GPUs: {cap.parallel_reason}"
    elif cap.parallel_kind == "lan":
        mode = "parallel_lan"
        reason = f"parallel LAN capacity: {cap.parallel_reason}"
    elif cap.parallel_kind == "cpu":
        mode = "parallel_cpu"
        reason = f"parallel CPU capacity: {cap.parallel_reason}"
    else:
        mode = "parallel_dispatch"
        reason = "parallel dispatch on independent resources"
    return ScheduleOption(
        mode=mode,
        allowed=True,
        parallel=True,
        lanes=lanes,
        worker_ids=worker_ids,
        estimated_seconds=round(wall, 6),
        task_time_s=params["task_time_s"],
        load_latency_s=params["load_latency_s"],
        swap_latency_s=params["swap_latency_s"],
        queue_s=params["queue_s"],
        load_count=loads,
        swap_count=swaps,
        reused=reused,
        verified_tasks_per_hour=_verified_rate_for(
            len(infos), wall, params["verified_rate"]),
        reason=reason,
        reason_code=mode,
    )


def _device_for_url(url: str, capacity: HardwareCapacity) -> str:
    canonical = _canonical_url_for(url)
    for u, dev in capacity.gpu_devices:
        if _canonical_url_for(u) == canonical and dev:
            return dev
    return ""


def plan_hardware_schedule(
    cfg: Any = None,
    workers: Sequence[Any] | None = None,
    *,
    parent: Any = None,
    manager: Any = None,
    capacity: HardwareCapacity | None = None,
    resident_models: Any = None,
    server_states: Sequence[Mapping[str, Any]] | None = None,
    hardware_snapshot: Mapping[str, Any] | None = None,
    telemetry: Mapping[str, Any] | None = None,
    load_latency_s: float | None = None,
    swap_latency_s: float | None = None,
    queue_s: float | None = None,
    task_time_s: float | None = None,
    verified_rate: float = 1.0,
) -> HardwareScheduleDecision:
    """Price sequential reuse and resident pairs before parallel dispatch.

    Parallel dispatch is considered only when independent GPU or LAN (or an
    explicit CPU concurrency) capacity is verified. Explicit worker/profile
    selection is always preserved; the planner never substitutes models.
    """
    # Flexible call forms: (plan,), (workers,) or (cfg, workers).
    if workers is None and hasattr(cfg, "workers") and not isinstance(
            cfg, (str, bytes, Mapping, list, tuple)):
        plan_obj = cfg
        workers = list(getattr(plan_obj, "workers", ()) or ())
        if parent is None:
            parent = getattr(plan_obj, "parent", None)
        cfg = getattr(plan_obj, "cfg", None) if hasattr(plan_obj, "cfg") else None
    elif workers is None and isinstance(cfg, (list, tuple)):
        workers = list(cfg)
        cfg = None
    workers = list(workers or ())
    if telemetry is None and manager is not None:
        fn = getattr(manager, "telemetry", None)
        if callable(fn):
            try:
                telemetry = fn()
            except Exception:
                telemetry = None
    if capacity is None:
        capacity = detect_hardware_capacity(
            cfg, workers=workers, parent=parent, manager=manager,
            server_states=server_states, hardware_snapshot=hardware_snapshot,
            resident_models=resident_models, telemetry=telemetry,
        )
    common = dict(
        cfg=cfg, capacity=capacity, parent=parent,
        resident_models=resident_models, telemetry=telemetry,
        load_latency_s=load_latency_s, swap_latency_s=swap_latency_s,
        queue_s=queue_s, task_time_s=task_time_s,
        verified_rate=verified_rate,
    )
    seq = price_sequential_reuse(workers, **common)
    pair = price_resident_pair(workers, **common)
    par = price_parallel_dispatch(workers, **common)
    options = (seq, pair, par)
    rank = {
        "sequential_reuse": 0,
        "resident_pair": 1,
        "parallel_independent": 2,
        "parallel_lan": 2,
        "parallel_cpu": 2,
        "parallel_dispatch": 2,
    }
    feasible = [opt for opt in options if opt.allowed]
    if not feasible:
        feasible = [seq]
    chosen = min(
        feasible,
        key=lambda opt: (round(float(opt.estimated_seconds), 9),
                         rank.get(opt.mode, 3), opt.load_count, opt.swap_count),
    )
    if chosen.mode == "sequential_reuse":
        reason = (
            "sequential reuse priced <= resident pair / parallel dispatch "
            f"({seq.reason})")
    elif chosen.mode == "resident_pair":
        reason = (
            "resident pair already loaded and independent -> parallel without "
            f"swap/load ({chosen.reason})")
    else:
        reason = (
            f"parallel dispatch priced faster than sequential reuse with "
            f"verified independent capacity ({chosen.reason})")
    return HardwareScheduleDecision(
        chosen=chosen,
        options=options,
        capacity=capacity,
        reason=reason,
        explicit_selection_preserved=True,
        cpu_only=bool(capacity.cpu_only),
    )


# Convenience aliases with explicit names used by callers/tests.
plan_hardware_aware_schedule = plan_hardware_schedule
price_hardware_schedule = plan_hardware_schedule
build_hardware_schedule = plan_hardware_schedule
choose_dispatch_plan = plan_hardware_schedule
hardware_capacity = detect_hardware_capacity


# --------------------------------------------------------------------------- #
# DelegationRunPlan Builder
# --------------------------------------------------------------------------- #


def build_delegation_plan(
    cfg: Any,
    prompt: str = "",
    *,
    parent_ref: str = "",
    workers: Sequence[Mapping[str, Any]] | None = None,
    available_profiles: Mapping[str, bool] | Sequence[str] | set[str] | None = None,
    verification_command: str = "",
    local_only: bool | None = None,
    max_cost_usd: float | None = None,
    max_tokens: int = 0,
    env: Mapping[str, str] | None = None,
    cpu_only: bool | None = None,
    hardware_snapshot: Mapping[str, Any] | None = None,
    hardware_telemetry: Mapping[str, Any] | None = None,
) -> DelegationRunPlan:
    """Parse, resolve, and validate a complete immutable :class:`DelegationRunPlan`.

    All profile ambiguities, missing profiles, unavailable endpoints,
    unsupported thinking efforts, missing hosted credentials, hosted-policy
    denials, role-authority denials, scope overlaps, and unpriced strict dollar
    caps are surfaced in ``plan.issues`` *before* any edit or model load.
    """
    parsed = parse_delegation_prompt(prompt) if prompt else ParsedDelegationPrompt(
        execution_mode="auto" if workers else "task",
        parent_ref="",
        worker_requests=(),
        preserve_user_edits=True,
        unattended=False,
        run_checks=False,
        verification_command="",
    )

    issues: list[ValidationIssue] = []
    eff_cpu_only = (
        bool(cpu_only) if cpu_only is not None
        else bool(getattr(parsed, "cpu_only", False)
                  or _cfg_cpu_only_local(cfg))
    )

    # Reject nested delegation at depth >= 1
    if int(getattr(cfg, "_depth", 0) or 0) >= 1:
        issues.append(ValidationIssue(
            code="nested_delegation_denied",
            subject="depth",
            message="Nested delegation is not permitted from inside a subagent.",
        ))

    eff_local_only = (
        bool(local_only) if local_only is not None
        else bool(getattr(cfg, "local_only", False))
    )
    allow_subagents = bool(getattr(cfg, "allow_subagents", False))
    allow_write = bool(getattr(cfg, "allow_write", False))
    allow_shell = bool(getattr(cfg, "allow_shell", False))
    safe_mode = bool(getattr(cfg, "safe_mode", False))
    perm_mode = str(getattr(cfg, "permission_mode", "ask") or "ask").strip().lower()
    auto_resume_rl = bool(getattr(cfg, "auto_resume_rate_limits", False))

    # Resolve parent profile
    req_parent = parent_ref or parsed.parent_ref or str(getattr(cfg, "active_profile", "") or "")
    parent_res, parent_issues = resolve_profile_ref(
        cfg, req_parent, available_profiles=available_profiles, env=env,
    )
    issues.extend(parent_issues)
    if parent_res is None:
        parent_res = ProfileResolution(
            requested_ref=req_parent,
            profile_name="",
            model_id="",
            base_url="",
            provider="",
            is_hosted=False,
            arch_family="",
            has_credentials=False,
        )
    elif parent_res.is_hosted and eff_local_only:
        issues.append(ValidationIssue(
            code="hosted_denied",
            subject=parent_res.profile_name,
            message=(
                f"Local-only policy forbids hosted parent profile "
                f"'{parent_res.profile_name}'."
            ),
        ))
    if parent_res is not None and eff_cpu_only and not parent_res.is_hosted \
            and not parent_res.cpu_only:
        parent_res = replace(parent_res, cpu_only=True, device="cpu",
                             gpu_device="")
    # Effective hosted authority: local_only always blocks; a hosted parent
    # explicitly selected/active may delegate to hosted workers, while a local
    # parent still needs auto_route_allow_hosted.
    allow_hosted = hosted_delegation_allowed(
        cfg, local_only=eff_local_only, parent_res=parent_res)

    # Build worker specs
    raw_workers = list(workers) if workers is not None else list(parsed.worker_requests)
    resolved_workers: list[DelegationWorkerSpec] = []
    subagent_specs_for_scope: list[subagent_mod.SubagentSpec] = []
    prior_general_ids: list[str] = []

    for idx, spec_in in enumerate(raw_workers, start=1):
        w_id = str(spec_in.get("worker_id") or f"w{idx}")
        raw_role = str(spec_in.get("role") or "").strip().lower()
        if not raw_role:
            # Implementation workers default to write-capable general; only
            # clearly read-only briefs/prompts default to explore.
            raw_role = infer_delegation_role(
                f"{spec_in.get('brief') or spec_in.get('content') or ''} "
                f"{prompt}", default="general")
        role = raw_role
        if role not in SUBAGENT_ROLES:
            issues.append(ValidationIssue(
                code="invalid_role",
                subject=w_id,
                message=f"Unsupported worker role {role!r}; expected explore, general, or verifier.",
            ))
            continue

        w_ref = str(spec_in.get("profile") or spec_in.get("ref") or "").strip()
        w_effort = str(spec_in.get("thinking_effort") or "").strip()
        w_res, w_issues = resolve_profile_ref(
            cfg, w_ref, thinking_effort=w_effort,
            available_profiles=available_profiles, env=env,
        )
        issues.extend(w_issues)
        if w_res is None:
            continue
        if eff_cpu_only and not w_res.is_hosted and not w_res.cpu_only:
            w_res = replace(w_res, cpu_only=True, device="cpu", gpu_device="")

        # A2: Strict auto_route_allow_hosted / local_only enforcement
        if w_res.is_hosted and not allow_hosted:
            issues.append(ValidationIssue(
                code="hosted_denied",
                subject=w_res.profile_name,
                message=(
                    f"Hosted delegation to '{w_res.profile_name}' ({w_res.model_id}) "
                    "is blocked because auto_route_allow_hosted is false or "
                    "local_only is active."
                ),
            ))

        # Role authority enforcement
        if role == "general":
            if safe_mode:
                issues.append(ValidationIssue(
                    code="general_role_denied",
                    subject=w_id,
                    message="Coding subagent (`general`) is denied while safe_mode is enabled.",
                ))
            elif perm_mode in _READ_ONLY_PERMISSION_MODES:
                issues.append(ValidationIssue(
                    code="general_role_denied",
                    subject=w_id,
                    message=(
                        f"Coding subagent (`general`) is denied in read-only/plan "
                        f"permission_mode ({perm_mode!r})."
                    ),
                ))
            elif not allow_subagents:
                issues.append(ValidationIssue(
                    code="general_role_denied",
                    subject=w_id,
                    message="Coding subagent (`general`) requires allow_subagents = true.",
                ))

        raw_scope = spec_in.get("evidence_scope") or ()
        if isinstance(raw_scope, str):
            scope = tuple(s.strip() for s in raw_scope.split(",") if s.strip())
        else:
            scope = tuple(str(s).strip() for s in raw_scope if str(s).strip())

        depends_raw = spec_in.get("depends_on")
        if depends_raw is not None:
            depends_on = tuple(str(d).strip() for d in depends_raw if str(d).strip())
        elif role == "verifier" and prior_general_ids:
            # Verifier depends on prior coding stages so it reviews the candidate
            depends_on = tuple(prior_general_ids)
        else:
            depends_on = ()

        independent = False
        if role == "verifier":
            independent = is_independent_verification(parent_res, w_res)
            if not independent and bool(spec_in.get("require_independent", False)):
                issues.append(ValidationIssue(
                    code="parent_fallback_not_independent",
                    subject=w_res.profile_name,
                    message=(
                        f"Verifier '{w_res.profile_name}' shares parent model/family "
                        f"'{parent_res.arch_family}'; cannot be marked as independent "
                        "cross-family verification."
                    ),
                ))

        worker_spec = DelegationWorkerSpec(
            worker_id=w_id,
            role=role,
            profile=w_res,
            brief=str(spec_in.get("brief") or f"{role} task on {w_res.profile_name}"),
            evidence_scope=scope,
            depends_on=depends_on,
            separate_instance=bool(spec_in.get("separate_instance", False)),
            independent_verification=independent,
        )
        resolved_workers.append(worker_spec)
        if role == "general":
            prior_general_ids.append(w_id)
        if scope:
            subagent_specs_for_scope.append(worker_spec.to_subagent_spec())

    # Validate disjoint scopes when multiple workers explicitly declare scopes
    if len(subagent_specs_for_scope) > 1:
        try:
            subagent_mod.validate_disjoint_scopes(subagent_specs_for_scope)
        except ValueError as exc:
            issues.append(ValidationIssue(
                code="overlapping_scope",
                subject="evidence_scope",
                message=str(exc),
            ))

    # Cost contract validation (A1)
    cap_usd = (
        float(max_cost_usd) if max_cost_usd is not None
        else float(getattr(cfg, "max_cost", 0.0) or 0.0)
    )
    strict_cap = cap_usd > 0.0
    unpriced_hosted: list[str] = []
    if strict_cap:
        all_profiles = [parent_res] + [w.profile for w in resolved_workers]
        for prof in all_profiles:
            if prof.is_hosted and prof.profile_name and not prof.has_known_pricing:
                if prof.profile_name not in unpriced_hosted:
                    unpriced_hosted.append(prof.profile_name)
                    issues.append(ValidationIssue(
                        code="unpriced_strict_budget",
                        subject=prof.profile_name,
                        message=(
                            f"Strict cost cap (${cap_usd:.4f}) is active, but hosted "
                            f"profile '{prof.profile_name}' ({prof.model_id}) has "
                            "unknown input/output pricing."
                        ),
                    ))

    cost_contract = CostContract(
        max_cost_usd=cap_usd,
        max_tokens=max(0, int(max_tokens or 0)),
        strict_dollar_cap=strict_cap,
        unpriced_hosted_profiles=tuple(unpriced_hosted),
    )

    # Compute missing authorities for consolidated upfront preflight confirmation
    missing_auth: list[str] = []
    has_general = any(w.role == "general" for w in resolved_workers)
    has_hosted = any(w.profile.is_hosted for w in resolved_workers)
    if has_general and not allow_subagents:
        missing_auth.append("allow_subagents")
    if has_hosted and not allow_hosted:
        missing_auth.append("auto_route_allow_hosted")
    if has_general and not allow_write:
        missing_auth.append("allow_write")
    if (parsed.run_checks or verification_command) and not allow_shell:
        missing_auth.append("allow_shell")
    if parsed.unattended and has_hosted and not auto_resume_rl:
        missing_auth.append("auto_resume_rate_limits")

    authority = DelegationAuthority(
        allow_subagents=allow_subagents,
        auto_route_allow_hosted=allow_hosted,
        allow_write=allow_write,
        allow_shell=allow_shell,
        safe_mode=safe_mode,
        permission_mode=perm_mode,
        local_only=eff_local_only,
        auto_resume_rate_limits=auto_resume_rl,
        preserve_user_edits=parsed.preserve_user_edits,
        unattended=parsed.unattended,
        needs_preflight_confirmation=bool(missing_auth),
        missing_authorities=tuple(missing_auth),
    )

    hardware_schedule = None
    if resolved_workers:
        try:
            hardware_schedule = plan_hardware_schedule(
                cfg, workers=resolved_workers, parent=parent_res,
                hardware_snapshot=hardware_snapshot,
                telemetry=hardware_telemetry,
            )
        except Exception:
            hardware_schedule = None

    return DelegationRunPlan(
        plan_id=f"dplan_{uuid.uuid4().hex[:12]}",
        prompt=prompt,
        execution_mode=parsed.execution_mode,
        parent=parent_res,
        workers=tuple(resolved_workers),
        authority=authority,
        cost_contract=cost_contract,
        verification_command=verification_command or parsed.verification_command,
        preserve_user_edits=parsed.preserve_user_edits,
        issues=tuple(issues),
        hardware_schedule=hardware_schedule,
    )


# --------------------------------------------------------------------------- #
# Compact Orchestrator Profile Roster Builder (Gate 4 Zero-Bloat)
# --------------------------------------------------------------------------- #


def _is_compact_single_tier(cfg: Any) -> bool:
    """True for tiny/small local tiers where prompt tokens are strictly capped."""
    tier = str(
        getattr(cfg, "active_tier", "")
        or getattr(cfg, "prompt_pack", "")
        or ""
    ).strip().lower()
    if tier in ("tiny", "small"):
        return True
    try:
        from .prompts import is_lean_profile
        if is_lean_profile(cfg):
            return True
    except Exception:
        pass
    return False


def build_profile_roster(
    cfg: Any,
    *,
    plan: DelegationRunPlan | None = None,
    active: bool | None = None,
) -> str:
    """Build a compact ``name -> model, local/hosted`` roster for the orchestrator.

    Returns ``""`` (0 extra tokens!) on single-model setups or tiny/small/lean
    tiers when multi-profile/subagent orchestration is not active.
    """
    if active is False:
        return ""

    if plan is not None:
        seen: list[tuple[str, str, str]] = []
        added: set[str] = set()
        for prof in [plan.parent] + [w.profile for w in plan.workers]:
            if not prof.profile_name or prof.profile_name in added:
                continue
            added.add(prof.profile_name)
            kind = "hosted" if prof.is_hosted else "local"
            seen.append((prof.profile_name, prof.model_id, kind))
        if len(seen) <= 1 and active is not True:
            return ""
        lines = ["PROFILES (task.profile):"]
        for name, model_id, kind in sorted(seen, key=lambda item: item[0]):
            lines.append(f"- {name}: {model_id} [{kind}]")
        return "\n".join(lines)

    # Without an explicit plan, emit nothing unless subagent orchestration is on
    # and multiple profiles exist on a non-tiny/small tier.
    if not bool(getattr(cfg, "allow_subagents", False)) and active is not True:
        return ""
    if _is_compact_single_tier(cfg) and active is not True:
        return ""

    profiles = getattr(cfg, "profiles", None) or {}
    if not isinstance(profiles, Mapping) or len(profiles) <= 1:
        return ""

    local_only = bool(getattr(cfg, "local_only", False))
    allow_hosted = hosted_delegation_allowed(cfg, local_only=local_only)

    entries: list[tuple[str, str, str]] = []
    for name, body in profiles.items():
        if not isinstance(body, Mapping):
            continue
        hosted = profile_endpoint_is_hosted(cfg, str(name), body)
        if hosted and not allow_hosted:
            continue
        model_id = str(body.get("model") or name).strip()
        entries.append((str(name), model_id, "hosted" if hosted else "local"))

    if len(entries) <= 1 and active is not True:
        return ""

    lines = ["PROFILES (task.profile):"]
    for name, model_id, kind in sorted(entries, key=lambda item: item[0]):
        lines.append(f"- {name}: {model_id} [{kind}]")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Default Delegation Policy (WP-9315 / Slice 15C)
# --------------------------------------------------------------------------- #
#
# Delegation stays OFF by default. It becomes the default execution mode only
# for a configuration that the Slice 15C comparison harness
# (``scripts/bench_delegation_vs_baseline.py``) has *tested* and that proves
# every acceptance criterion on repeatable paired runs:
#
#   1. ``hardware_evidence``          -- the report comes from live endpoint
#                                        execution (backend == "live"), not a
#                                        simulation of it;
#   2. ``mode_tested``                -- at least one delegation mode actually
#                                        ran on this hardware (modes whose
#                                        hardware is missing stay
#                                        ``not_tested`` and can never qualify);
#   3. ``throughput_repeatable_gain`` -- every paired run is at least as fast
#                                        as baseline AND the mean throughput
#                                        gain clears ``min_throughput_gain``;
#   4. ``no_extra_corrections``       -- corrections per task never exceed the
#                                        baseline's;
#   5. ``no_lost_work``               -- no task run was lost (unverified or
#                                        abandoned);
#   6. ``no_policy_failures``         -- no plan validation / authority /
#                                        budget denial anywhere in the report;
#   7. ``foreground_acceptable``      -- candidate foreground p95 latency stays
#                                        inside the interactive budget.
#
# Anything short of all seven retains the safe baseline (no delegation).

DELEGATION_BASELINE_MODE = "baseline"

DELEGATION_EXECUTION_MODES: tuple[str, ...] = (
    "baseline",
    "sequential_reuse",
    "resident_pair",
    "parallel_independent",
)

#: Only live (real endpoint) benchmark executions count as default-enabling
#: evidence. ``simulated`` reports model scheduling behaviour; they never
#: prove real throughput, correction or verification outcomes.
DELEGATION_EVIDENCE_BACKEND = "live"

#: Mean throughput gain (candidate / baseline) required to delegate by default.
DEFAULT_MIN_THROUGHPUT_GAIN = 1.10

#: Interactive foreground latency budget (ms) delegation must not exceed.
DEFAULT_FOREGROUND_BUDGET_MS = 250.0

POLICY_CRITERION_NAMES: tuple[str, ...] = (
    "hardware_evidence",
    "mode_tested",
    "throughput_repeatable_gain",
    "no_extra_corrections",
    "no_lost_work",
    "foreground_acceptable",
    "no_policy_failures",
)


@dataclass(frozen=True)
class PolicyCriterion:
    """One acceptance criterion of the default delegation policy."""

    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True)
class DelegationDefaultDecision:
    """The default-policy verdict for one benchmark report.

    ``enabled`` is True only when every criterion passed; ``mode`` is then the
    winning candidate mode, otherwise the safe ``baseline``.
    """

    enabled: bool
    mode: str
    candidate: str = ""
    criteria: tuple[PolicyCriterion, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def criteria_by_name(self) -> dict[str, PolicyCriterion]:
        return {c.name: c for c in self.criteria}

    def failed_criteria(self) -> tuple[PolicyCriterion, ...]:
        return tuple(c for c in self.criteria if not c.passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "candidate": self.candidate,
            "criteria": [c.to_dict() for c in self.criteria],
            "reasons": list(self.reasons),
        }


def _report_mapping(report: Any, *path: str) -> Mapping[str, Any]:
    node: Any = report
    for key in path:
        if not isinstance(node, Mapping):
            return {}
        node = node.get(key)
    return node if isinstance(node, Mapping) else {}


def _report_number(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _tested_modes(report: Mapping[str, Any]) -> list[str]:
    modes: list[str] = []
    hardware = report.get("hardware")
    hardware = hardware if isinstance(hardware, Mapping) else {}
    for row in hardware.get("modes") or ():
        if not isinstance(row, Mapping):
            continue
        mode = str(row.get("mode") or "")
        status = str(row.get("status") or "")
        if mode and mode != DELEGATION_BASELINE_MODE and status == "tested":
            modes.append(mode)
    return modes


def evaluate_delegation_default_policy(
    report: Mapping[str, Any] | None,
    *,
    min_throughput_gain: float = DEFAULT_MIN_THROUGHPUT_GAIN,
    foreground_budget_ms: float = DEFAULT_FOREGROUND_BUDGET_MS,
    allow_simulated_evidence: bool = False,
) -> DelegationDefaultDecision:
    """Decide whether delegation may become the default for a tested config.

    ``report`` is one Slice 15C harness report (see
    ``scripts/bench_delegation_vs_baseline.py``). The decision retains the
    safe :data:`DELEGATION_BASELINE_MODE` unless the report proves *every*
    criterion; a simulated/scheduler backend never enables delegation by
    default unless ``allow_simulated_evidence=True`` explicitly asks for it.
    """
    report = report if isinstance(report, Mapping) else {}
    criteria: list[PolicyCriterion] = []
    reasons: list[str] = []

    # 1. Evidence provenance: only live endpoint execution proves outcomes.
    backend = str(report.get("backend") or "").strip().lower()
    evidence_ok = (
        backend == DELEGATION_EVIDENCE_BACKEND or allow_simulated_evidence)
    criteria.append(PolicyCriterion(
        "hardware_evidence", evidence_ok,
        (f"report backend '{backend or 'unknown'}' accepted as evidence"
         if evidence_ok else
         f"report backend '{backend or 'unknown'}' is not "
         f"'{DELEGATION_EVIDENCE_BACKEND}' live execution; simulated evidence "
         "cannot enable delegation by default")))
    if not evidence_ok:
        reasons.append(
            "retaining safe baseline: no live hardware evidence in report")

    # 2. Candidate: the tested non-baseline mode with the best mean gain.
    candidate = ""
    best_gain = -1.0
    tested = _tested_modes(report)
    if tested:
        comparison = _report_mapping(report, "summary", "comparison")
        for mode in tested:
            entry = comparison.get(mode)
            entry = entry if isinstance(entry, Mapping) else {}
            gain = _report_number(entry.get("throughput_gain_mean"))
            paired_n = int(_report_number(entry.get("paired_n")))
            if paired_n <= 0:
                continue
            if gain > best_gain:
                best_gain, candidate = gain, mode
    if candidate:
        criteria.append(PolicyCriterion(
            "mode_tested", True,
            f"candidate '{candidate}' tested on this hardware "
            f"(tested modes: {', '.join(tested)})"))
    else:
        criteria.append(PolicyCriterion(
            "mode_tested", False,
            "no delegation execution mode was tested on this hardware; "
            "missing hardware (second GPU / LAN) stays not_tested"))
        reasons.append(
            "retaining safe baseline: no tested delegation mode on this "
            "hardware")

    # 3-7. Candidate criteria. Without a candidate nothing can be certified,
    # so every candidate-scoped criterion fails explicitly (no_policy_failures
    # stays a report-level check below).
    entry = _report_mapping(report, "summary", "comparison").get(candidate) \
        if candidate else {}
    entry = entry if isinstance(entry, Mapping) else {}

    if not candidate:
        for name in ("throughput_repeatable_gain", "no_extra_corrections",
                     "no_lost_work", "foreground_acceptable"):
            criteria.append(PolicyCriterion(
                name, False, "no candidate mode was tested on this hardware"))
        reasons.append(
            "retaining safe baseline: no tested configuration to certify")
    else:
        paired_n = int(_report_number(entry.get("paired_n")))
        gain_mean = _report_number(entry.get("throughput_gain_mean"))
        gain_repeatable = bool(entry.get("throughput_gain_repeatable"))
        if paired_n > 0 and gain_repeatable \
                and gain_mean >= min_throughput_gain:
            criteria.append(PolicyCriterion(
                "throughput_repeatable_gain", True,
                f"mean gain {gain_mean:.3f} >= {min_throughput_gain:.3f} over "
                f"{paired_n} paired runs, repeatable in every pair"))
        else:
            criteria.append(PolicyCriterion(
                "throughput_repeatable_gain", False,
                (f"no paired samples for '{candidate}'" if paired_n <= 0 else
                 f"mean gain {gain_mean:.3f} (need >= "
                 f"{min_throughput_gain:.3f}, repeatable in every pair: "
                 f"{gain_repeatable})")))
            reasons.append(
                "retaining safe baseline: throughput gain not repeatable or "
                f"below threshold {min_throughput_gain:.3f}")

        corrections_delta = int(_report_number(entry.get("corrections_delta")))
        if corrections_delta <= 0:
            criteria.append(PolicyCriterion(
                "no_extra_corrections", True,
                f"corrections delta {corrections_delta} <= 0 vs baseline"))
        else:
            criteria.append(PolicyCriterion(
                "no_extra_corrections", False,
                f"corrections delta {corrections_delta} > 0 vs baseline"))
            reasons.append(
                "retaining safe baseline: delegation adds corrections")

        lost_work = int(_report_number(entry.get("lost_work")))
        if lost_work == 0:
            criteria.append(PolicyCriterion(
                "no_lost_work", True, "no lost work in candidate runs"))
        else:
            criteria.append(PolicyCriterion(
                "no_lost_work", False,
                f"{lost_work} lost task run(s) in candidate runs"))
            reasons.append(
                "retaining safe baseline: delegation loses work")

        fg_p95 = _report_number(entry.get("foreground_p95_ms"), default=-1.0)
        if 0.0 <= fg_p95 <= foreground_budget_ms:
            criteria.append(PolicyCriterion(
                "foreground_acceptable", True,
                f"foreground p95 {fg_p95:.1f}ms <= "
                f"{foreground_budget_ms:.1f}ms"))
        else:
            criteria.append(PolicyCriterion(
                "foreground_acceptable", False,
                (f"no foreground latency measured for '{candidate}'"
                 if fg_p95 < 0.0 else
                 f"foreground p95 {fg_p95:.1f}ms exceeds "
                 f"{foreground_budget_ms:.1f}ms budget")))
            reasons.append(
                "retaining safe baseline: foreground performance not "
                "acceptable")

    cand_policy_failures = int(_report_number(entry.get("policy_failures")))
    total_policy_failures = int(_report_number(
        _report_mapping(report, "summary").get("policy_failures_total")))
    if cand_policy_failures == 0 and total_policy_failures == 0:
        criteria.append(PolicyCriterion(
            "no_policy_failures", True,
            "no policy validations, authority denials or budget refusals"))
    else:
        criteria.append(PolicyCriterion(
            "no_policy_failures", False,
            f"candidate policy failures {cand_policy_failures}, report total "
            f"{total_policy_failures}"))
        reasons.append(
            "retaining safe baseline: policy failures observed in report")

    enabled = all(c.passed for c in criteria)
    mode = candidate if enabled else DELEGATION_BASELINE_MODE
    if not enabled and not reasons:
        reasons.append("retaining safe baseline")
    return DelegationDefaultDecision(
        enabled=enabled,
        mode=mode,
        candidate=candidate,
        criteria=tuple(criteria),
        reasons=tuple(reasons),
    )


def default_delegation_policy(
    report: Mapping[str, Any] | None = None,
    *,
    evidence_path: str | "os.PathLike[str]" | None = None,
    allow_simulated_evidence: bool = False,
    min_throughput_gain: float = DEFAULT_MIN_THROUGHPUT_GAIN,
    foreground_budget_ms: float = DEFAULT_FOREGROUND_BUDGET_MS,
) -> DelegationDefaultDecision:
    """Product entry point for the Slice 15C default policy.

    Returns the safe baseline unless ``report`` (or the JSON report at
    ``evidence_path``) proves every acceptance criterion for a tested
    configuration. Never raises on missing/corrupt evidence: an unusable
    report simply retains the baseline.
    """
    if report is None and evidence_path is not None:
        import json as _json
        from pathlib import Path as _Path
        try:
            report = _json.loads(_Path(evidence_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report = None
    return evaluate_delegation_default_policy(
        report,
        min_throughput_gain=min_throughput_gain,
        foreground_budget_ms=foreground_budget_ms,
        allow_simulated_evidence=allow_simulated_evidence,
    )
