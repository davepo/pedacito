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
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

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


def _check_thinking_effort(cfg: Any, body: Mapping[str, Any],
                           model_id: str, base_url: str, provider: str,
                           effort: str) -> tuple[bool, str]:
    """Validate whether ``effort`` is supported by this profile's thinking spec."""
    norm_effort = _EFFORT_ALIASES.get(str(effort or "").strip().lower(),
                                      thinking_mod.normalize_level(effort))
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
        if norm_effort not in levels:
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
    if norm_effort not in spec.levels:
        return False, (
            f"profile '{model_id}' does not support thinking effort "
            f"'{norm_effort}' (supported levels: {', '.join(spec.levels)})"
        )
    return True, ""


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
            )
            return res, issues

    # Inline thinking suffix like "gemini_h:low"
    inline_effort = ""
    if ":" in raw_ref and raw_ref not in profiles:
        head, maybe_lvl = thinking_mod.parse_inline_thinking(raw_ref)
        if maybe_lvl:
            raw_ref = head
            inline_effort = maybe_lvl
    eff = thinking_effort or inline_effort
    eff = _EFFORT_ALIASES.get(eff.strip().lower(), eff.strip().lower()) if eff else ""

    req_local, req_hosted, cleaned = _extract_location_hint(raw_ref)
    cleaned_lower = cleaned.lower()
    raw_lower = raw_ref.lower()

    # Stage 1: Exact profile key match (case-insensitive)
    exact_key = [k for k in profiles if k.lower() in (raw_lower, cleaned_lower)]
    # Stage 2: Exact model ID or explicit alias match
    exact_alias: list[str] = []
    if not exact_key:
        for name, body in profiles.items():
            model_l = str(body.get("model") or "").strip().lower()
            aliases_l = _profile_aliases_lower(body)
            if cleaned_lower and (model_l == cleaned_lower or cleaned_lower in aliases_l):
                exact_alias.append(name)
            elif raw_lower and (model_l == raw_lower or raw_lower in aliases_l):
                exact_alias.append(name)

    # Stage 3: Token-subset match against profile name, model, aliases, server
    token_matches: list[str] = []
    if not exact_key and not exact_alias:
        q_tokens = [
            t for t in _tokenize_ref(cleaned)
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
        elif req_local:
            issues.append(ValidationIssue(
                code="missing_profile",
                subject=ref,
                message=(
                    f"Requested local profile '{ref}' matched only hosted "
                    f"profile(s): {', '.join(sorted(candidates))}."
                ),
            ))
            return None, issues
        elif req_hosted:
            issues.append(ValidationIssue(
                code="missing_profile",
                subject=ref,
                message=(
                    f"Requested hosted profile '{ref}' matched only local "
                    f"profile(s): {', '.join(sorted(candidates))}."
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
        issues.append(ValidationIssue(
            code="missing_profile",
            subject=ref,
            message=f"Could not resolve profile '{ref}' in configured profiles.",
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

    # Thinking effort validation
    thinking_ok, thinking_err = _check_thinking_effort(
        cfg, body, model_id, base_url, provider, eff,
    )
    if not thinking_ok:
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
    )
    return resolution, issues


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
    default_role = "explore" if (
        _READ_ONLY_DELEGATE_RE.search(text)
        and not re.search(r"\b(?:refactor|edit|implement|fix|code|cambios|refactorizar)\b", text, re.I)
    ) else "general"

    for m_del in _DELEGATE_RE.finditer(text):
        for raw_item in _split_worker_list(m_del.group("workers")):
            separate = bool(re.search(r"\b(?:separate|separad[oa]|dedicated)\b", raw_item, re.I))
            m_eff = _EFFORT_TRAIL_RE.search(raw_item)
            eff = ""
            ref_clean = raw_item
            if m_eff:
                eff = _EFFORT_ALIASES.get(m_eff.group("effort").lower(), m_eff.group("effort").lower())
                ref_clean = (raw_item[:m_eff.start()] + raw_item[m_eff.end():]).strip()
            worker_requests.append({
                "ref": ref_clean,
                "role": default_role,
                "thinking_effort": eff,
                "separate_instance": separate,
                "brief": f"Delegated {default_role} stage for {ref_clean}",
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

    return ParsedDelegationPrompt(
        execution_mode=execution_mode,
        parent_ref=parent_ref,
        worker_requests=tuple(worker_requests),
        preserve_user_edits=preserve_edits,
        unattended=unattended,
        run_checks=run_checks,
        verification_command="python -m pytest" if run_checks else "",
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
    allow_hosted = (
        bool(getattr(cfg, "auto_route_allow_hosted", False)) and not eff_local_only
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

    # Build worker specs
    raw_workers = list(workers) if workers is not None else list(parsed.worker_requests)
    resolved_workers: list[DelegationWorkerSpec] = []
    subagent_specs_for_scope: list[subagent_mod.SubagentSpec] = []
    prior_general_ids: list[str] = []

    for idx, spec_in in enumerate(raw_workers, start=1):
        w_id = str(spec_in.get("worker_id") or f"w{idx}")
        role = str(spec_in.get("role") or "explore").strip().lower()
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
        for name, model_id, kind in seen:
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
    allow_hosted = bool(getattr(cfg, "auto_route_allow_hosted", False)) and not local_only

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
    for name, model_id, kind in entries:
        lines.append(f"- {name}: {model_id} [{kind}]")
    return "\n".join(lines)
