"""Role routing: different call sites may use different models.

    roles = { planner = "big", verifier = "big", summarizer = "tiny" }

    client = roles.client_for(cfg, "verifier", default_client)

A local 9B can do the bulk lookups and edits while a hosted model plans the
checklist and reviews the diff; a tiny local model can write the index's
one-line summaries while a larger one works the tasks. Each role names a
profile from the config (`[profiles.NAME]`); the role's client is that profile
layered over the active settings. Unset roles use the worker's client. A role
whose server cannot be reached falls back to the worker with one warning, so a
sleeping hosted API never blocks a local run.

Roles: worker (default), planner, verifier, summarizer, repair, plus the
recovery rungs `escalate` (one more attempt on this model when a task ends with
no edit applied) and `fallback` (take over when the worker errors out).

`scout_client` lets the gather lookup loop run on the profile
named by `scout_profile` (a fast small model on a second GPU) while every
other call site -- planning, answer synthesis, edits, repair -- stays on the
worker (architect) client.

Specialist routing (`auto_route_specialties`, TECHNIQUES.md #50) picks a
whole-task worker by specialty tag instead: `select_specialist_profile`
scores the task against each profile's tags, and `switch_specialist_client`
loads the winner with a clean VRAM handoff when it shares the worker's local
server. Switches happen at task boundaries only, never mid-gather.
"""

from __future__ import annotations

import copy
import re
import sys
import time

ROLES = ("worker", "planner", "verifier", "summarizer", "repair",
         "escalate", "fallback")

# Second-opinion and recovery roles: a different model ARCHITECTURE family
# (from the model card's `choices.arch_family`) is preferred for these so a
# Qwen worker is verified/repaired/escalated by a Gemma or Mistral rather than
# a same-family model that shares its failure modes (arXiv:2611.17610).
SECOND_OPINION_ROLES = ("verifier", "repair", "escalate")


def arch_family_of(cfg, name: str) -> str:
    """The model card's `choices.arch_family` for profile `name` ('' when the
    profile is unknown or its card has no architecture library match)."""
    card = _profile_card(cfg, name) or {}
    return str((card.get("choices") or {}).get("arch_family") or "")


def prefer_second_opinion_profile(cfg, role: str, name: str) -> str:
    """For a second-opinion/recovery role, prefer a configured profile whose
    `arch_family` differs from the worker's when `name` shares it. Returns
    `name` unchanged when there is no worker family, the named profile is a
    different family already, or no different-family profile is configured.

    Automatic rewrites never cross the local-only boundary: a hosted
    candidate is eligible only with `auto_route_allow_hosted`, and image
    profiles (no chat surface) are never second opinions (ARCH-09)."""
    if role not in SECOND_OPINION_ROLES or not name:
        return name
    active = str(getattr(cfg, "active_profile", "") or "").strip()
    worker_family = arch_family_of(cfg, active)
    if not worker_family:
        return name
    named_family = arch_family_of(cfg, name)
    if not named_family or named_family != worker_family:
        return name
    allow_hosted = bool(getattr(cfg, "auto_route_allow_hosted", False))
    from . import modelcard
    for candidate in (getattr(cfg, "profiles", None) or {}):
        if candidate == name or candidate == active:
            continue
        if not allow_hosted and profile_is_hosted(cfg, candidate):
            continue
        if modelcard._card_is_image(_profile_card(cfg, candidate) or {}):
            continue
        fam = arch_family_of(cfg, candidate)
        if fam and fam != worker_family:
            return candidate
    return name


# Proactive two-path capability escalation (arXiv:2611.16414): before a task
# runs, a zero-token structural-complexity gate and (optionally) a
# boundary-fewshot Scout classifier decide whether it should go straight to
# the `escalate` role instead of starting on the worker.
_ARCHITECTURAL_RE = re.compile(
    r"\b(architect|architecture|refactor|restructure|reorgani[sz]e|"
    r"modulari[sz]e|decouple|redesign|rework|overhaul|migrate|port|"
    r"platform|framework|subsystem|pipeline|layer|boundary|"
    r"cross[- ]cutting|across the (?:codebase|project|app|repo))\b", re.I)
# A task that names this many files is a multi-file touch, whatever the words.
_COMPLEX_FILE_FLOOR = 4
# Total distinct files importing (or imported by) the task's files above which
# the change crosses enough module boundaries to warrant escalation.
_FAN_OUT_FLOOR = 8


def _structural_complexity(cfg, task: str, idx) -> bool:
    """Zero-token structural gate: architectural keywords, a multi-file touch,
    or a large import fan-out / cross-module boundary across the task's files."""
    text = (task or "").lower()
    if _ARCHITECTURAL_RE.search(text):
        return True
    try:
        from . import rank
        files = rank.task_files(idx, task)
    except Exception:
        files = []
    if len(files) >= _COMPLEX_FILE_FLOOR:
        return True
    if files:
        try:
            g = idx.graph
        except Exception:
            g = None
        if g is not None:
            fan: set = set()
            for f in files:
                try:
                    fan |= set(g.dependents(f))
                    fan |= set(g.imports.get(f, ()))
                except Exception:
                    continue
            if len(fan) >= _FAN_OUT_FLOOR:
                return True
    return False


def _single_file_execution(task: str, idx) -> bool:
    """True when the task is a well-defined single-file execution task (one
    clear edit verb and one task-named file) -- the Scout classifier keeps
    exactly these local."""
    text = (task or "").lower()
    if not re.search(r"\b(fix|change|add|modify|update|rename|remove|delete|"
                     r"correct|repair|adjust|tweak|implement|rewrite)\b", text):
        return False
    try:
        from . import rank
        files = rank.task_files(idx, task)
    except Exception:
        files = []
    return len(files) == 1


def proactive_escalation_reason(cfg, task: str, idx) -> str:
    """Why `task` should go straight to the `roles.escalate` role, or "" to
    keep it on the worker. Requires `proactive_escalation` on.

    Path 1 (zero tokens): a structural-complexity gate -- open-ended
    architectural keywords, a multi-file touch, or a large import fan-out /
    cross-module boundary -- escalates immediately.
    Path 2 (boundary few-shot): when a scout_profile is configured and the
    task is ambiguous (neither clearly structural nor a well-defined
    single-file edit), the Scout classifies it; a well-defined single-file
    execution task stays local."""
    if not getattr(cfg, "proactive_escalation", False):
        return ""
    if _structural_complexity(cfg, task, idx):
        return ("structurally complex task (architectural keywords, "
                "multi-file touch, or a large import fan-out)")
    if _single_file_execution(task, idx):
        return ""
    # Ambiguous task: a configured scout classifies it (keeps well-defined
    # single-file execution tasks local); with no scout it stays local.
    return ""


def _refresh_hosted_flags(new) -> None:
    """Re-derive hosted-ness from THIS profile's own tier + endpoint (ARCH-09).

    The worker's `_hosted_server` flag and `active_tier = "hosted"` must not
    leak onto a role/scout profile pointing at a different (local) server:
    tier is display metadata, locality comes from the endpoint/profile. A
    genuinely hosted endpoint (or a profile explicitly declaring
    tier="hosted", including a loopback hosted mock) re-acquires the hosted
    tier for display and billing. The parent's top-level `tier` is ignored
    here so a local derived profile never inherits hosted flags.
    """
    from . import config as config_mod
    tier = str(getattr(new, "active_tier", "") or "")
    if tier.strip().lower() == "hosted":
        new.active_tier = ""
    active = str(getattr(new, "active_profile", "") or "")
    profiles = getattr(new, "profiles", None)
    body = (profiles.get(active)
            if isinstance(profiles, dict) and active else None)
    body = body if isinstance(body, dict) else {}
    body_tier = str(
        body.get("tier") or body.get("active_tier") or ""
    ).strip().lower()
    if body_tier == "hosted":
        hosted = True
    elif body_tier in ("local", "self-hosted", "self_hosted", "lan"):
        hosted = False
    else:
        provider = str(
            body.get("provider") or getattr(new, "provider", "") or "")
        endpoint_hosted = not config_mod._endpoint_is_local(
            str(getattr(new, "base_url", "") or ""), provider)
        # Preserve legacy top-level `tier = "hosted"` semantics for profiles
        # that carry no tier of their own (e.g. loopback hosted mocks), while
        # a profile with its own non-hosted tier + local endpoint stays local
        # under a hosted parent (ARCH-09).
        top_hosted = (
            not body_tier
            and str(getattr(new, "tier", "") or "").strip().lower()
            == "hosted")
        hosted = bool(endpoint_hosted or top_hosted)
    new._hosted_server = bool(hosted)
    if hosted:
        if not str(getattr(new, "active_tier", "") or "") \
                or body_tier == "hosted":
            new.active_tier = "hosted"
    else:
        if str(getattr(new, "active_tier", "") or "").strip().lower() == "hosted":
            new.active_tier = ""
        # A derived local profile must not let the parent's top-level
        # tier="hosted" make config.is_hosted() report it as hosted.
        if str(getattr(new, "tier", "") or "").strip().lower() == "hosted":
            new.tier = ""


def _policy_override_active(cfg, policy_mode: str | None = None) -> bool:
    """True only when a policy mode is active AND an override is set."""
    from . import model_policy as mp
    mode = mp.cfg_policy_mode(cfg) if policy_mode is None else policy_mode
    return bool(mode and str(getattr(cfg, "model_policy_override", "") or "").strip())


def _validated_client_cache(cfg, cache_attr: str) -> dict:
    """Return a per-config cached-client dict, clearing it whenever the config's
    policy revision or policy-affecting signature changed."""
    from . import model_policy as mp
    token_attr = f"{cache_attr}_policy_token"
    cur_token = (
        int(getattr(cfg, "_policy_revision", 0) or 0),
        mp.policy_signature(cfg),
    )
    cache = cfg.__dict__.setdefault(cache_attr, {})
    if cfg.__dict__.get(token_attr) != cur_token:
        cache.clear()
        cfg.__dict__[token_attr] = cur_token
    return cache


def _clear_inherited_credentials(cfg):
    for key in ("api_key", "api_key_env", "api_key_keyring", "api_key_ref", "credential_id"):
        setattr(cfg, key, "")
        cfg.sources.pop(key, None)


def _profile_body_is_image(body) -> bool:
    """True when a profile body describes an image generator (explicit
    `modality="image"` or authoritative `labels`/`recipe` metadata)."""
    if not isinstance(body, dict):
        return False
    try:
        if str(body.get("modality") or "").strip().lower() == "image":
            return True
        from . import imagegen
        return imagegen.metadata_modality(
            labels=body.get("labels"), recipe=body.get("recipe")) == "image"
    except Exception:
        return False


def derive_config(cfg, profile: str, *, _policy_res=None,
                  bypass_text_policy: bool = False):
    """A copy of `cfg` with profile `profile`'s settings (and tier preset)
    applied on top; None when the profile does not exist."""
    from . import config as config_mod
    requested_profile = str(profile or "").strip()
    body = (cfg.profiles or {}).get(profile)
    inline_thinking = ""
    alias_effort = ""
    if body is None:
        from . import thinking as thinking_mod
        clean_profile, maybe_level = thinking_mod.parse_inline_thinking(profile)
        if maybe_level and clean_profile in (cfg.profiles or {}):
            profile = clean_profile
            body = cfg.profiles[profile]
            inline_thinking = maybe_level
    if body is None:
        from .config.profile_alias import split_profile_effort_alias
        clean_profile, maybe_level = split_profile_effort_alias(
            profile, cfg.profiles or {})
        if maybe_level and clean_profile in (cfg.profiles or {}):
            profile = clean_profile
            body = cfg.profiles[profile]
            alias_effort = maybe_level
    if body is None:
        return None
    # WP-9702: image-generation profiles never pass through the text
    # model-policy resolver (a balanced/fixed text route would otherwise
    # substitute a text LLM such as DaisyRose-27B onto an image profile).
    is_image_profile = _profile_body_is_image(body)
    # WP-9618: when a model policy is configured, every profile derivation goes
    # through the single resolver. A denial (e.g. hybrid consent missing) raises
    # BEFORE any client/dispatch is constructed; fixed-model pins and manual
    # overrides select the one resolved profile/route.
    from . import model_policy as mp
    explicit_parent = mp.explicit_profile_selection(cfg)
    if bypass_text_policy or is_image_profile:
        policy_res = mp.ConfigPolicyResolution(configured=False)
    elif _policy_res is not None:
        policy_res = _policy_res
    else:
        policy_res = mp.resolve_cfg_route(cfg, profile_ref=profile)
    policy_route = None
    if policy_res.configured:
        decision = policy_res.decision
        if decision is None or not decision.allowed:
            reasons = ", ".join(decision.reasons) if decision else "denied"
            raise mp.ModelPolicyError(
                "model policy denied dispatch: " + reasons
                + (f" ({decision.explanation})" if decision else ""))
        policy_route = policy_res.route
        if policy_res.selected_profile \
                and policy_res.selected_profile in (cfg.profiles or {}):
            profile = policy_res.selected_profile
            body = cfg.profiles[profile]
            inline_thinking = ""
    new = copy.copy(cfg)
    new.sampler = dict(cfg.sampler or {})
    new.sources = dict(cfg.sources or {})
    merged, tier = config_mod._apply_preset(profile, body, "role")
    if (profile != getattr(cfg, "active_profile", "")
            or str(merged.get("base_url", cfg.base_url)).rstrip("/")
            != str(cfg.base_url).rstrip("/")):
        # A role inherits tuning, never another profile's credentials.
        _clear_inherited_credentials(new)
    for key, value in merged.items():
        if key not in config_mod._FIELDS and key not in config_mod.PROFILE_EXTRA_FIELDS:
            continue
        setattr(new, key, config_mod._coerce(key, value))
        new.sources[key] = f"role profile '{profile}'"
    if inline_thinking:
        new.thinking_level = config_mod._coerce("thinking_level", inline_thinking)
        new.disable_thinking = (new.thinking_level == "off")
        new.sources["thinking_level"] = f"role profile '{profile}:{inline_thinking}'"
    if alias_effort:
        from .config.profile_alias import apply_profile_effort_alias
        apply_profile_effort_alias(
            new, alias_effort,
            source=(f"role profile alias "
                    f"'{requested_profile}' -> '{profile}'"))
    new.active_profile = profile
    new.active_tier = tier or cfg.active_tier
    # WP-9701: preserve an explicit user profile marker only when this
    # derivation targets that same explicit profile. Internal role/scout/
    # specialist derivations never become explicit, and policy-selected
    # profiles are not mislabeled as user selections.
    if explicit_parent and profile == explicit_parent:
        new._explicit_profile = explicit_parent
        new._explicit_profile_selection = True
        origin = getattr(cfg, "_explicit_profile_origin", "")
        if origin:
            new._explicit_profile_origin = origin
    else:
        new._explicit_profile = ""
        new._explicit_profile_selection = False
        new.__dict__.pop("_explicit_profile_origin", None)
    if policy_route is not None:
        new = mp.apply_route_to_cfg(
            new, policy_route,
            selected_profile=policy_res.selected_profile or profile)
    # A different server/model re-derives hosted-ness from its OWN endpoint
    # before the local-MoE floors and auto-tune run, so the worker's hosted
    # flag/tier never leaks onto a local scout (ARCH-09).
    _refresh_hosted_flags(new)
    # WP-9618 Repair 2: remember the root source config + requested profile so
    # an already-constructed derived client still detects in-place policy /
    # consent mutations on the parent session config before its next dispatch.
    root_cfg = getattr(cfg, "_policy_parent_cfg", None) or cfg
    new._policy_parent_cfg = root_cfg
    new._policy_profile_ref = requested_profile or profile
    # H5-16: a LOCAL derived profile must not inherit the hosted parent's
    # provider-table prices -- local calls bill $0.0000 unless the profile
    # explicitly configures prices. Without this, a local worker inside a
    # hosted campaign was billed at the hosted gate's rates (phantom spend
    # corrupting --max-cost and the ledger).
    if not new._hosted_server:
        for price_key in ("price_input_per_mtok", "price_output_per_mtok",
                          "price_cached_per_mtok", "price_cache_write_per_mtok"):
            if price_key not in merged:
                setattr(new, price_key, 0.0)
                new.sources[price_key] = "local endpoint (no hosted billing)"
    # A tiered MoE profile gets its output/timeout/stream floors BEFORE
    # auto_fit, so the window clamp sees the real budgets rather than raising
    # them back above a small context afterwards.
    config_mod.apply_local_moe_defaults(new)
    try:
        from . import profiler
        profiler.apply_auto_tune(new)
    except Exception:
        pass
    if new._hosted_server and "json_mode" not in merged:
        new.json_mode = "object"
    # WP-9702: image-generation profiles have no text token budgets to fit;
    # never run text auto_fit (or require vram_gb) on them.
    derived_is_image = bool(is_image_profile)
    if not derived_is_image:
        try:
            derived_is_image = (
                str(getattr(new, "modality", "") or "").strip().lower()
                == "image"
                or _profile_body_is_image(merged))
            if not derived_is_image:
                from . import imagegen
                derived_is_image = bool(imagegen.profile_is_image_model(new))
        except Exception:
            pass
    if not derived_is_image:
        try:
            config_mod.auto_fit(new, verbose=False, _probe=False)
        except Exception:
            pass
    return new


def client_for(cfg, role: str, default):
    """The client for `role`: a dedicated one when `cfg.roles[role]` names a
    profile, else `default`. Clients are cached on the config."""
    from . import model_policy as mp
    # Fixed-model pin / manual override / hybrid consent resolution owns route
    # selection: role profiles and second-opinion routing cannot reroute.
    policy_mode = mp.cfg_policy_mode(cfg)
    policy_override = _policy_override_active(cfg, policy_mode)
    name = (getattr(cfg, "roles", None) or {}).get(role)
    if (role in SECOND_OPINION_ROLES and name and not policy_mode
            and not policy_override):
        # Cross-family ensembling: a verifier/repair/escalate role prefers a
        # profile whose architecture family differs from the worker's, so the
        # second opinion is not a same-family model sharing its failure modes.
        preferred = prefer_second_opinion_profile(cfg, role, str(name))
        if preferred and preferred != name:
            print(f"[roles] '{role}' prefers a different architecture family: "
                  f"using '{preferred}' instead of '{name}'", file=sys.stderr)
            name = preferred
    if not name or default is None:
        return default
    cache = _validated_client_cache(cfg, "_role_clients")
    if role in cache:
        cached = cache[role]
        if cached is not None:
            _share_ledger(default, cached)
            return cached
        return default
    from .llm import LLMClient, LLMError
    new_cfg = derive_config(cfg, str(name))
    if new_cfg is None:
        print(f"[roles] role '{role}' names unknown profile '{name}'; using "
              "the worker model", file=sys.stderr)
        cache[role] = None
        return default
    try:
        client = LLMClient(new_cfg)
        _share_ledger(default, client)
        client.check(warn=False)
        client.warmup()
    except LLMError as e:
        if policy_mode == "fixed_model" or policy_override:
            # A fixed-model pin (or manual override) is never rerouted to a
            # cheaper/unapproved fallback because a role client is down.
            raise mp.ModelPolicyError(
                f"fixed/override model policy cannot fall back for role "
                f"{role!r}: {str(e).splitlines()[0][:160]}") from e
        print(f"[roles] role '{role}' ({name}) is unavailable "
              f"({str(e).splitlines()[0][:100]}); using the worker model",
              file=sys.stderr)
        cache[role] = None
        return default
    client.active_model_role = {"profile": str(name), "model": new_cfg.model,
                                "role": str(role), "specialty": ""}
    cache[role] = client
    return client


def scout_client(cfg, default):
    """The gather-phase scout client named by `cfg.scout_profile`.

    Dual-model scout/architect routing: a fast profile answers the per-tool
    lookup steps (grep, outline, read, symbol, usages, run_test) while the
    worker (architect) keeps planning, synthesis, and edits. Returns `default`
    -- the worker client -- when no scout is configured, the name matches the
    active profile, the profile does not exist, or its server is unreachable
    (one warning, verdict cached on the config so it is asked once)."""
    from . import model_policy as mp
    policy_mode = mp.cfg_policy_mode(cfg)
    if policy_mode in ("fixed_model",) or _policy_override_active(
            cfg, policy_mode):
        if default is not None and hasattr(default, "refresh_policy"):
            default.refresh_policy()
        return default
    name = str(getattr(cfg, "scout_profile", "") or "").strip()
    if not name or default is None or name == getattr(cfg, "active_profile", ""):
        return default
    cache = _validated_client_cache(cfg, "_scout_clients")
    if name in cache:
        cached = cache[name]
        if cached is not None:
            _share_ledger(default, cached)
            return cached
        return default
    from . import llm as llm_mod
    new_cfg = derive_config(cfg, name)
    if new_cfg is None:
        print(f"[scout] scout_profile names unknown profile '{name}'; gather "
              "runs on the active profile", file=sys.stderr)
        cache[name] = None
        return default

    def _build_and_load():
        client = llm_mod.LLMClient(new_cfg)
        _share_ledger(default, client)
        client.check(warn=False)
        client.warmup()
        return client

    try:
        swap = swap_client(
            cfg, default, new_cfg, child_loader=_build_and_load,
            parent_loader=(lambda: default.warmup())
            if hasattr(default, "warmup") else None,
            cancel_event=getattr(default, "cancel_event", None))
    except (llm_mod.CancelledError, KeyboardInterrupt):
        # A Stop must never degrade into "gather runs on the active profile".
        raise
    if not swap.get("ok") or swap.get("client") is None:
        print(f"[scout] scout profile '{name}' is unavailable "
              f"({str(swap.get('error') or 'load failed').splitlines()[0][:100]}"
              f"); gather runs on the active profile", file=sys.stderr)
        cache[name] = None
        return default
    client = swap["client"]
    client.active_model_role = {"profile": str(name), "model": new_cfg.model,
                                "role": "scout", "specialty": ""}
    cache[name] = client
    return client


def resolve_model_config(cfg, provider: str, model: str):
    """A config copy pointed at an explicit (provider, model) pair.

    `provider` names a profile in [profiles.*] (by its name or its `provider`
    label), or a base URL ("http://127.0.0.1:1234/v1"); empty keeps the active
    endpoint. `model` overrides the model id. Shared by split-stage hybrid
    routing (the Stage-1 architect) and the sandbox arena's contestants.
    Returns None when `model` is empty -- there is nothing to resolve."""
    from . import config as config_mod
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    if not model:
        return None
    new = None
    if provider:
        profiles = getattr(cfg, "profiles", None) or {}
        name = provider if provider in profiles else next(
            (n for n, body in profiles.items()
             if str((body or {}).get("provider", "") or "").strip()
             == provider), "")
        if name:
            new = derive_config(cfg, name)
        elif "://" in provider:
            new = copy.copy(cfg)
            new.sampler = dict(cfg.sampler or {})
            new.sources = dict(cfg.sources or {})
            new.base_url = provider
            if provider.rstrip("/") != str(cfg.base_url).rstrip("/"):
                _clear_inherited_credentials(new)
    if new is None:
        new = copy.copy(cfg)
        new.sampler = dict(cfg.sampler or {})
        new.sources = dict(cfg.sources or {})
    new.model = model
    new.sources["model"] = f"selected model '{model}'"
    # WP-9618 Repair 4 (bounded P2): raw-URL / no-provider resolution must
    # remember the root policy source just like derive_config so in-place
    # policy/consent updates propagate to an already-built child client.
    if not getattr(new, "_policy_parent_cfg", None):
        new._policy_parent_cfg = getattr(cfg, "_policy_parent_cfg", None) or cfg
    if not getattr(new, "_policy_profile_ref", ""):
        new._policy_profile_ref = str(
            provider or getattr(cfg, "active_profile", "") or "")
    from . import model_policy as mp
    policy_res = mp.resolve_cfg_route(cfg, profile_ref=provider)
    if policy_res.configured:
        if policy_res.decision is None or not policy_res.decision.allowed:
            reasons = (", ".join(policy_res.decision.reasons)
                       if policy_res.decision else "denied")
            raise mp.ModelPolicyError(
                "model policy denied explicit model selection: " + reasons)
        if policy_res.route is not None:
            new = mp.apply_route_to_cfg(
                new, policy_res.route,
                selected_profile=policy_res.selected_profile)
    # A different endpoint/model re-derives hosted-ness and its budgets from
    # the endpoint alone -- never from the worker's leaked flags (ARCH-09).
    _refresh_hosted_flags(new)
    if new._hosted_server:
        new.json_mode = "object"
    try:
        config_mod.auto_fit(new, verbose=False, _probe=False)
    except Exception:
        pass
    return new


# ------------------------------------------------- specialist routing (#50)
# auto_route_specialties sends each task to the profile whose specialty tags
# best match it. Routing happens ONLY at task boundaries (never mid-gather):
# the gather conversation's KV prefix stays cacheable on whichever server
# owns it. On a single local server the outgoing model is unloaded first so
# the specialist fits in VRAM (the clean handoff); profiles on different
# servers stay warm together. An unreachable specialist falls back to the
# worker with one warning, exactly like the other roles.

_SPECIALTY_TAG_RE = re.compile(r"\[specialty:\s*([A-Za-z0-9_-]+)\s*\]")


def _profile_card(cfg, name: str):
    """The saved model card for a profile (matched on base_url+model, the
    same key `calibrate` uses), or None."""
    from types import SimpleNamespace

    from . import modelcard
    body = (cfg.profiles or {}).get(name) or {}
    probe = SimpleNamespace(
        base_url=str(body.get("base_url") or cfg.base_url or ""),
        model=str(body.get("model") or cfg.model or ""))
    try:
        return modelcard.load(probe)
    except Exception:
        return None


def detected_specialties(cfg, name: str) -> tuple[str, ...]:
    """The tags a profile's model card reports; with no card (or cards off)
    the model-name heuristics stand in."""
    from . import modelcard
    if getattr(cfg, "use_model_card", True):
        card = _profile_card(cfg, name)
        if card:
            tags = (card.get("measured") or {}).get("specialties") \
                or (card.get("choices") or {}).get("specialties")
            if tags:
                return tuple(str(t) for t in tags)
    body = (cfg.profiles or {}).get(name) or {}
    model = str(body.get("model") or cfg.model or "")
    return tuple(modelcard.infer_name_specialties(model))


def specialties_for(cfg, name: str) -> tuple[str, ...]:
    """The tags that count for routing: an explicit `specialties` list in
    the profile body wins, then the active config's own effective list,
    then the detected tags."""
    from . import config as config_mod
    body = (cfg.profiles or {}).get(name) or {}
    explicit = body.get("specialties")
    if explicit:
        try:
            return config_mod._coerce("specialties", explicit)
        except config_mod.ConfigError:
            pass
    if name == getattr(cfg, "active_profile", "") \
            and getattr(cfg, "specialties", ()):
        return tuple(cfg.specialties)
    return detected_specialties(cfg, name)


def profile_is_hosted(cfg, name: str) -> bool:
    """True when profile `name` points at a remote API rather than a
    self-hosted server.

    Routing decides this from the ENDPOINT, not the profile's `tier`: a local
    GGUF whose name happens to contain "deepseek" may carry tier = "hosted"
    from the old name heuristic, but it still runs on the user's box and must
    stay in a local specialist pool. Only a non-local base_url (api.deepseek.com,
    OpenAI, a tunnel to a hosted endpoint) is excluded."""
    from types import SimpleNamespace

    from . import llm as llm_mod
    body = (cfg.profiles or {}).get(name) or {}
    body_base = str(body.get("base_url") or "")
    body_provider = str(body.get("provider") or body.get("server_type") or "")
    cfg_base = str(getattr(cfg, "base_url", "") or "")
    cfg_provider = str(getattr(cfg, "provider", "") or "")
    # A profile that names its OWN endpoint decides locality from that
    # endpoint alone: never inherit the active config's provider label, which
    # would misclassify api.deepseek.com as local when cfg.provider="lemonade".
    if body_base:
        base = body_base
        provider = body_provider
    elif body_provider:
        # A profile that names a hosted provider without its own base_url is
        # hosted: never inherit the active config's (possibly local) base_url.
        from . import providers as providers_mod
        if not providers_mod.is_local_runtime_label(body_provider):
            return True
        base = cfg_base
        provider = body_provider
    else:
        base = cfg_base
        provider = cfg_provider
    try:
        return not llm_mod._is_local_server(
            SimpleNamespace(base_url=base, provider=provider))
    except Exception:
        from .config import _LOCAL_HOSTS, _hostname
        return _hostname(base) not in _LOCAL_HOSTS


def _task_specialty_scores(task: str, idx=None) -> dict[str, float]:
    """Keyword + file-extension scores per canonical tag for one task."""
    from .config import SPECIALTIES
    text = (task or "").lower()
    scores = {tag: 0.0 for tag in SPECIALTIES}
    for tag, meta in SPECIALTIES.items():
        for kw in meta["keywords"]:
            if re.search(r"\b" + re.escape(kw) + r"\b", text):
                scores[tag] += 1.0
    # Files the task names: resolved through the index when there is one,
    # else raw file-shaped tokens (a bare "styles.css" still counts).
    files: list[str] = []
    if idx is not None:
        try:
            from . import rank
            files = rank.task_files(idx, task)
        except Exception:
            files = []
    if not files:
        files = re.findall(r"[A-Za-z0-9_][A-Za-z0-9_./\-]*\.[A-Za-z0-9]+",
                           task or "")
    for f in files:
        low = f.lower()
        ext = "." + low.rsplit(".", 1)[-1] if "." in low else ""
        for tag, meta in SPECIALTIES.items():
            if ext in meta["extensions"]:
                scores[tag] += 1.0
        base = low.rsplit("/", 1)[-1]
        if (base.startswith("test_") or base.endswith("_test.py")
                or ".test." in base or ".spec." in base
                or "/tests/" in low or base == "conftest.py"):
            scores["testing_qa"] += 1.5
    return scores


# Which measured micro-probe speaks for each specialty tag (item 16): the
# domain probe, not the name, is the evidence that a profile can do the work.
# Split probes (`frontend_ui`, `graphics_3d_svg`, `coding_logic`) fall back to
# their legacy keys when reading older saved cards.
_DOMAIN_PROBES = {
    "frontend_ui": ("frontend_ui", "svg_ui"),
    "3d_graphics_svg": ("graphics_3d_svg", "svg_ui"),
    "math_algorithms": ("math_algo",),
    "sql_data": ("sql_data",),
    "testing_qa": ("testing_qa",),
    "coding": ("coding_logic", "edit_format"),
    "translation_i18n": ("translation",),
    "general": ("general_use",),
}

# A larger preset tier is a small tie-break bonus, never enough to outvote a
# measured skill difference (item 16).
_TIER_BONUS = {"tiny": 0.0, "small": 0.01, "medium": 0.02,
               "large": 0.03, "hosted": 0.03}

# The active profile keeps a task it already fits unless a candidate's
# composite skill beats it by at least this much (item 16).
_INERTIA_MARGIN = 0.08

# A fallback worker must at least hold the edit format: a specialist that
# streamed unbounded hidden reasoning and wrote nothing must hand the task to
# a profile measured above the same competence gate the specialty tags use
# (item 15). A top edit-format card (1.0) also qualifies as a math/algorithm
# worker when no math specialist can finish the task.
_CODING_FALLBACK_MIN_EDIT = 0.65


def _specialist_skill(cfg, profiles: dict, name: str, tag: str) -> float:
    """Composite skill of one profile for one tag (item 16):
    0.40 * the tag's domain probe + 0.35 * edit_format + 0.25 * overall,
    plus a small tier bonus. An uncalibrated profile scores only its tier."""
    card = _profile_card(cfg, name) or {}
    m = card.get("measured") or {}
    probes = _DOMAIN_PROBES.get(tag, ())
    if isinstance(probes, str):
        probes = (probes,)
    domain = 0.0
    for probe in probes:
        if probe in m and m[probe] is not None:
            domain = float(m[probe] or 0.0)
            break
    ed = float(m.get("edit_format", 0.0) or 0.0)
    overall = float(m.get("overall", 0.0) or 0.0)
    tier = str((profiles.get(name) or {}).get("tier") or "")
    return (0.40 * domain + 0.35 * ed + 0.25 * overall
            + _TIER_BONUS.get(tier, 0.0))


# An advisory semantic router recommendation boosts a specialty's keyword score
# by this much (WP-8302). Strong enough to win an otherwise-empty/tied score,
# but the hosted guard, inertia margin and edit-competence gates below still
# decide whether a specialist actually takes the task.
_SEMANTIC_SPECIALTY_BOOST = 2.0


def _semantic_specialty_boost(task: str, cfg,
                              scores: dict[str, float]) -> dict[str, float]:
    """Advisory semantic specialty score boost (Tier 2 of WP-8302).

    Consult the optional CPU semantic router for a specialty recommendation and,
    when it answers confidently with a canonical, specific tag, nudge that tag's
    keyword score up so specialist routing prefers it. The router is strictly
    advisory: it never forces a tag, never overrides ``auto_route_allow_hosted``
    (the hosted guard in :func:`select_specialist_profile` still drops hosted
    profiles), and ``quick_qa`` / ``general`` (no specialist) never boost. The
    routing telemetry is stashed on the config (``cfg._semantic_specialty_telemetry``)
    so WP-8303 can display it.
    """
    if not getattr(cfg, "semantic_router_enabled", False):
        return scores
    from . import hybrid_routing
    from .config import SPECIALTIES, normalize_specialty
    advice, telemetry = hybrid_routing.semantic_specialty_route(task, cfg)
    try:
        cfg.__dict__["_semantic_specialty_telemetry"] = telemetry
    except Exception:
        pass
    if not advice:
        return scores
    specialty, _complexity = advice
    try:
        tag = normalize_specialty(specialty)
    except Exception:
        tag = ""
    if not tag or tag in ("general", "quick_qa") or tag not in SPECIALTIES:
        return scores
    out = dict(scores)
    out[tag] = out.get(tag, 0.0) + _SEMANTIC_SPECIALTY_BOOST
    return out


def select_specialist_profile(task: str, idx, cfg, explicit_tag: str = "",
                              resident=None) -> tuple[str, str]:
    """(profile_name, matched_tag) for the specialist that best fits `task`,
    or ("", "") when the worker should keep it: routing off, fewer than two
    profiles, no positive score, or the active profile already carries a
    winning tag AND no candidate measurably outskills it (item 16: a
    composite lead of >= 0.08, or an active model named like a router /
    orchestrator, overrides the inertia). A "[specialty: TAG]" prefix in the
    task (or `explicit_tag`) forces the tag. Ties prefer a resident model,
    then a separate server (no VRAM handoff needed), then the highest
    composite card skill (domain probe, edit format, overall, tier)."""
    from .config import SPECIALTIES, normalize_specialty
    if not getattr(cfg, "auto_route_specialties", False):
        return "", ""
    from . import model_policy as mp
    policy_mode = mp.cfg_policy_mode(cfg)
    if policy_mode == "fixed_model" or _policy_override_active(
            cfg, policy_mode):
        return "", ""
    profiles = getattr(cfg, "profiles", None) or {}
    if len(profiles) < 2:
        return "", ""
    tag = ""
    if explicit_tag:
        try:
            tag = normalize_specialty(explicit_tag)
        except Exception:
            tag = ""
    if not tag:
        m = _SPECIALTY_TAG_RE.search(task or "")
        if m:
            tag = m.group(1).lower()
    if tag in profiles:
        # A planner asked for a PROFILE by name, not a specialty: the prefix
        # is malformed (a profile name is not a tag). Ignore it and score the
        # task's own words instead of forcing a tag no card carries, which
        # used to leave the orchestrator holding specialist work.
        tag = ""
    base_scores: dict[str, float] = {}
    boosted = False
    if not tag:
        base_scores = _task_specialty_scores(task, idx)
        scores = _semantic_specialty_boost(task, cfg, base_scores)
        boosted = scores is not base_scores
    else:
        scores = {t: (1.0 if t == tag else 0.0) for t in SPECIALTIES}
        scores.setdefault(tag, 1.0)      # custom slugs route too
    active = getattr(cfg, "active_profile", "") or ""
    active_tags = set(specialties_for(cfg, active))
    allow_hosted = bool(getattr(cfg, "auto_route_allow_hosted", False))

    def _candidates(score_set):
        best = max(score_set.values()) if score_set else 0.0
        if best <= 0:
            return [], []
        winners = [t for t, s in score_set.items() if s == best]
        specific = [t for t in winners if t != "general"]
        if specific:
            winners = specific
        rows = []
        for name in profiles:
            if not allow_hosted and profile_is_hosted(cfg, name):
                # Local-only pool (the default): never jump to a paid cloud
                # API just because it carries a matching tag.
                continue
            hit = [t for t in winners if t in set(specialties_for(cfg, name))]
            if hit:
                rows.append((name, hit[0]))
        return winners, rows

    winning, candidates = _candidates(scores)
    if boosted and not candidates and not allow_hosted:
        # An advisory semantic boost can point at a hosted-only specialty that
        # the local-only pool drops, which would otherwise suppress a valid
        # local specialist. Fall back to the unboosted keyword scores.
        winning, candidates = _candidates(base_scores)
    if tag and not candidates:
        # A forced tag no local card carries (a custom slug only the user
        # knows, or a mistyped one): fall back to the task's measured
        # keyword score so the task still leaves an orchestrator.
        winning, candidates = _candidates(_task_specialty_scores(task, idx))
    if not candidates:
        return "", ""
    if active_tags.intersection(winning):
        # Inertia: a profile that already fits keeps the task -- but not at
        # any cost (item 16). A candidate whose composite skill leads by
        # _INERTIA_MARGIN takes it, and a model named like a router /
        # orchestrator never hoards specialist work it cannot do itself.
        active_model = str((profiles.get(active) or {}).get("model")
                           or cfg.model or "").lower()
        hoarding = any(w in active_model for w in ("orchestrator", "router"))
        if not hoarding:
            active_tag = next(t for t in winning if t in active_tags)
            active_skill = _specialist_skill(cfg, profiles, active, active_tag)
            best_skill = max(_specialist_skill(cfg, profiles, n, t)
                             for n, t in candidates)
            if best_skill < active_skill + _INERTIA_MARGIN:
                return "", ""
    resident = set(resident or ())
    worker_base = str(cfg.base_url or "").rstrip("/")

    def sort_key(item):
        name, tag = item
        body = profiles.get(name) or {}
        model = str(body.get("model") or cfg.model or "")
        base = str(body.get("base_url") or cfg.base_url or "").rstrip("/")
        return (0 if model in resident else 1,
                0 if base != worker_base else 1,
                -_specialist_skill(cfg, profiles, name, tag))

    candidates.sort(key=sort_key)
    name, won = candidates[0]
    if name == active:
        return "", ""
    return name, won


def select_coding_fallback(cfg, exclude=()) -> str:
    """Top-scoring LOCAL coding specialist for a zero-edit retry, or "".

    BUG_HUNT #14 Finding #5: a card can carry a specialty (e.g.
    ``math_algorithms``) yet burn its whole answer on hidden reasoning and
    write no files. The specialist router then leaves the task marked failed
    even though a capable coder sits idle. This picks the replacement worker:

    - local profiles only unless ``auto_route_allow_hosted`` is on;
    - ``exclude`` skips the specialist that just failed;
    - a measured card must clear ``_CODING_FALLBACK_MIN_EDIT`` (the same
      ``edit_format >= 0.65`` competence gate the specialty tags use);
    - a profile carrying the ``coding`` tag wins over a card that merely has
      a top edit-format score. The latter stays eligible so a top coding card
      (``edit_format == 1.0``) can take over math/algorithm work when the
      math specialist stalls.

    Ties go to the higher composite coding skill (edit format, overall,
    tier). Returns "" when routing is off or no candidate qualifies."""
    if not getattr(cfg, "auto_route_specialties", False):
        return ""
    from . import model_policy as mp
    policy_mode = mp.cfg_policy_mode(cfg)
    if policy_mode == "fixed_model" or _policy_override_active(
            cfg, policy_mode):
        return ""
    profiles = getattr(cfg, "profiles", None) or {}
    exclude = {str(n) for n in (exclude or ()) if n}
    allow_hosted = bool(getattr(cfg, "auto_route_allow_hosted", False))
    rows: list[tuple[int, float, str]] = []
    for name in profiles:
        if name in exclude:
            continue
        if not allow_hosted and profile_is_hosted(cfg, name):
            continue
        card = _profile_card(cfg, name) or {}
        measured = card.get("measured") or {}
        ed = float(measured.get("edit_format", 0.0) or 0.0)
        tags = set(specialties_for(cfg, name))
        if measured and ed < _CODING_FALLBACK_MIN_EDIT:
            continue
        if "coding" in tags:
            rank = 0
        elif measured and ed >= _CODING_FALLBACK_MIN_EDIT:
            # No coding tag, but a measured top edit format: eligible as the
            # math/algorithm worker the failing specialist could not be.
            rank = 1
        else:
            continue
        rows.append((rank,
                     -_specialist_skill(cfg, profiles, name, "coding"),
                     name))
    if not rows:
        return ""
    rows.sort()
    return rows[0][2]


def _share_ledger(default, client) -> None:
    """One usage ledger, one budget, one cancellation token, and shared
    streaming callbacks: the role/scout/specialist reports into the worker's
    stats dict under the same lock, honours its cancel_event, and forwards
    its live stream/start/call callbacks (warmup included)."""
    if hasattr(default, "stats") and hasattr(client, "stats"):
        client.stats = default.stats
    if hasattr(default, "_stats_lock") and hasattr(client, "_stats_lock"):
        client._stats_lock = default._stats_lock
    if hasattr(default, "cancel_event"):
        client.cancel_event = default.cancel_event
    for attr in ("on_call", "stream_callback", "on_stream",
                 "on_stream_event", "on_start", "echo_stream"):
        if hasattr(default, attr):
            setattr(client, attr, getattr(default, attr))


def _invalidate_evictions(evicted, *, reason: str = "model_swap") -> int:
    """Call ``invalidate_readiness`` for every successfully evicted
    (base_url, model) pair in an ``evict_other_local_servers`` result, per
    ``readiness_invalidation_contract.md``. Returns the count invalidated."""
    removed = 0
    try:
        from .llm.transports.local import invalidate_readiness
    except Exception:
        return 0
    for row in (evicted or []):
        if not isinstance(row, dict) or not row.get("ok"):
            continue
        url = str(row.get("base_url") or "").strip()
        model = str(row.get("model") or "").strip()
        if not url:
            continue
        try:
            removed += int(invalidate_readiness(url, model or None,
                                                reason=reason) or 0)
        except Exception:
            pass
    return removed


def _eviction_vetoed(evicted) -> bool:
    """True when ``evict_other_local_servers`` reported a failed or vetoed/
    skipped eviction on a conflicting local server (a sibling lease or pin),
    meaning the target must NOT be loaded over a still-resident model."""
    if not isinstance(evicted, dict):
        return False
    if evicted.get("ok") is False:
        return True
    for row in (evicted.get("evicted") or []):
        if isinstance(row, dict) and row.get("ok") is False:
            return True
    for entry in (evicted.get("skipped") or []):
        if isinstance(entry, dict):
            reason = str(entry.get("reason") or "").strip().lower()
            if reason in ("vetoed", "leased", "pinned", "failed"):
                return True
            if entry.get("vetoed") or entry.get("ok") is False:
                return True
        else:
            s = str(entry).lower()
            if any(k in s for k in ("vetoed", "leased", "pinned")):
                return True
    return False


def _client_model(client, fallback: str = "") -> str:
    """The ``model`` id of a (possibly duck-typed) client, safe for test
    doubles that carry no ``.cfg`` attribute."""
    child_cfg = getattr(client, "cfg", None)
    if child_cfg is None:
        return str(fallback or "")
    return str(getattr(child_cfg, "model", "") or "") or str(fallback or "")


def swap_client(cfg, parent, child_cfg, *,
                child_loader, parent_loader=None, cancel_event=None,
                timeout_s: float = 300.0, session_id: str = "",
                parent_lease=None, mgr=None,
                verify_eviction=None) -> dict:
    """The unified verified single-GPU model-swap handoff (M9 / LH2).

    Routes `scout_client`, `switch_specialist_client` and local image
    generation through ONE swap sequence: yield the parent's pool slot,
    unload the outgoing model (same-server `diagnostics.unload_model()` with
    adapter verification, or cross-server `servers.evict_other_local_servers()`
    when `single_gpu_pool = True`), `invalidate_readiness` on every verified
    unload, then load the child. Skips the unload when the endpoints are
    hosted/independent or `single_gpu_pool = False`. On a failed child load it
    cleanly reloads the parent; on a failed parent reload it preserves the
    child and surfaces a retry — never silently falls back to a hosted model.

    ``child_loader`` builds + warmups + verifies the child client (raising on
    failure — the injected seam for fault tests). ``parent_loader`` reloads
    the parent (default: ``parent.warmup()``). ``parent_lease`` (optional) is
    the parent's held :class:`~pedacito.leases.LeaseHandle`, suspended via
    `suspend_for_handoff` so the child never self-waits. ``verify_eviction``
    is the adapter residency check (default: probe `loaded_models`).

    Returns a JSON-safe dict; never raises except `CancelledError` on Stop
    (which unwinds the handoff in a ``finally``, leaking zero leases)."""
    from . import leases as leases_mod
    from . import servers as servers_mod
    from . import llm as llm_mod
    from .llm.diagnostics import _cancel_if, verified_unload_model

    mgr = mgr if mgr is not None else leases_mod.default_lease_manager()

    parent_cfg = getattr(parent, "cfg", None)
    parent_url = servers_mod.normalize_url(
        str(getattr(parent_cfg, "base_url", "") or ""))
    parent_model = str(getattr(parent_cfg, "model", "") or "")
    child_url = servers_mod.normalize_url(
        str(getattr(child_cfg, "base_url", "") or ""))
    child_model = str(getattr(child_cfg, "model", "") or "")

    parent_local = bool(llm_mod._is_local_server(parent_cfg)) \
        if parent_cfg is not None else False
    child_local = bool(llm_mod._is_local_server(child_cfg))
    same_server = parent_url == child_url
    same_model = same_server and parent_model == child_model

    need_unload = (parent_local and child_local and not same_model
                   and (same_server or mgr.single_gpu_pool))
    cross_server = (parent_local and child_local and not same_server
                    and mgr.single_gpu_pool)

    out = {"ok": True, "client": None, "unloaded": "", "loaded": child_model,
           "same_server": same_server, "cross_server": cross_server,
           "skipped": False, "verified": True, "reloaded_parent": False,
           "parent_reload_ok": True, "parent_reload_error": "",
           "error": "", "child_lease": None, "ticket": None,
           "parent_lease": None}

    def _reload_parent() -> bool:
        loader = parent_loader
        if loader is None:
            loader = getattr(parent, "warmup", None)
        if not callable(loader):
            return True
        loader()
        return True

    def _resume_parent_before_reload() -> None:
        """Reclaim the parent's reserved slot BEFORE reloading it (M9 Rank 6).

        On a failed child load or unload veto, releasing the child lease and
        calling ``ticket.resume_parent()`` ahead of ``_reload_parent()`` keeps
        the reloaded parent leased (``active_leases == 1``) instead of leaving
        it unprotected so a sibling tab/process can steal the GPU mid-reload.
        """
        if child_lease is not None:
            try:
                child_lease.release()
            except Exception:
                pass
            out["child_lease"] = None
        if ticket is not None:
            try:
                out["parent_lease"] = ticket.resume_parent(
                    cancel_event=cancel_event, timeout_s=timeout_s)
            except Exception:
                out["parent_lease"] = None
            out["ticket"] = None
        try:
            _reload_parent()
            out["reloaded_parent"] = True
            out["parent_reload_ok"] = True
        except Exception as pe:                 # noqa: BLE001 - structured
            out["parent_reload_ok"] = False
            out["parent_reload_error"] = str(pe).splitlines()[0][:200]

    if not need_unload:
        # Independent pools / hosted child / same-model no-swap: no unload.
        out["skipped"] = True
        if same_model:
            # Same model already resident on the same server: reuse the parent.
            out["client"] = parent
            return out
        try:
            out["client"] = child_loader()
            out["loaded"] = _client_model(out["client"], child_model)
        except Exception as exc:                # noqa: BLE001 - structured
            out["ok"] = False
            out["error"] = str(exc).splitlines()[0][:200]
        return out

    ticket = None
    child_lease = None
    completed = False
    try:
        _cancel_if(cancel_event)

        if parent_lease is not None:
            ticket = mgr.suspend_for_handoff(
                parent_lease, leases_mod.ModelKey(child_url, child_model),
                cancel_event=cancel_event, timeout_s=timeout_s)
            out["ticket"] = ticket

        _cancel_if(cancel_event)
        if cross_server:
            evicted = servers_mod.evict_other_local_servers(
                str(getattr(child_cfg, "base_url", "") or ""), cfg)
            evicted_rows = evicted.get("evicted") if isinstance(evicted, dict) \
                else None
            out["unloaded"] = parent_model
            out["verified"] = bool(evicted.get("ok", True)) \
                if isinstance(evicted, dict) else True
            _invalidate_evictions(evicted_rows, reason="model_swap")
            if _eviction_vetoed(evicted):
                # A conflicting local server vetoed/skipped its eviction (a
                # sibling's lease or pin): never load the child over a
                # still-resident model -- abort the child load and resume the
                # parent cleanly.
                out["ok"] = False
                out["error"] = "eviction vetoed on a conflicting local server"
                _resume_parent_before_reload()
                return out
        else:
            res = verified_unload_model(parent, cancel_event=cancel_event,
                                        verify_eviction=verify_eviction,
                                        reason="model_swap")
            out["unloaded"] = str(res.get("model") or "")
            out["verified"] = bool(res.get("verified"))
            if not res.get("ok"):
                out["ok"] = False
                out["skipped"] = bool(res.get("skipped"))
                out["error"] = str(res.get("error") or "unload refused")
                _resume_parent_before_reload()
                return out

        _cancel_if(cancel_event)
        if ticket is not None:
            child_lease = ticket.acquire_child(
                session_id or "swap",
                leases_mod.ModelKey(child_url, child_model),
                cfg=child_cfg, cancel_event=cancel_event, timeout_s=timeout_s)
            out["child_lease"] = child_lease

        try:
            out["client"] = child_loader()
            out["loaded"] = _client_model(out["client"], child_model)
        except Exception as exc:                # failed child load
            from . import model_policy as _mp
            if isinstance(exc, _mp.ModelPolicyError):
                _resume_parent_before_reload()
                raise
            out["ok"] = False
            out["error"] = str(exc).splitlines()[0][:200]
            _resume_parent_before_reload()
            return out
        completed = True
        return out
    finally:
        # Unwind on cancel or any failure that left the handoff open: release
        # the child lease and clear the reservation (zero leaked leases). The
        # failure branches above already resumed the parent (``ticket`` is then
        # no longer active), so ``ticket.abort()`` here only tears down a
        # handoff that was never resumed (cancel / failed parent reload).
        if not completed:
            if ticket is not None:
                try:
                    ticket.abort()
                    out["ticket"] = None
                except Exception:
                    pass
            if child_lease is not None:
                try:
                    child_lease.release()
                    out["child_lease"] = None
                except Exception:
                    pass


def switch_specialist_client(cfg, default, name: str):
    """The specialist profile's client, with a clean VRAM handoff when it
    shares the worker's LOCAL server: evict whoever holds the card (the
    worker, or the previous specialist), then load the new one. Clients are
    cached per profile on the config; the handoff itself runs on every
    switch. A one-shot `_swap_info` dict on the client records the swap for
    telemetry. Returns `default` with one warning when the profile is
    unknown or its server cannot be reached."""
    if not name or default is None:
        return default
    from . import llm as llm_mod
    cache = _validated_client_cache(cfg, "_specialist_clients")
    if cache.get(name) is None and name in cache:
        return default                     # unreachable verdict, cached
    new_cfg = derive_config(cfg, name)
    if new_cfg is None:
        print(f"[specialist router] unknown profile '{name}'; using the "
              "worker model", file=sys.stderr)
        cache[name] = None
        return default
    holder = cfg.__dict__.get("_specialist_on_worker_server", "")
    client = cache.get(name)
    # WP-9618 Repair 2: never reuse a cached specialist client whose bound
    # endpoint/model disagrees with the freshly derived policy-resolved config.
    if client is not None:
        cached_cfg = getattr(client, "cfg", None)
        cached_ep = str(getattr(cached_cfg, "base_url", "") or "").rstrip("/")
        cached_model = str(getattr(cached_cfg, "model", "") or "")
        new_ep = str(getattr(new_cfg, "base_url", "") or "").rstrip("/")
        new_model = str(getattr(new_cfg, "model", "") or "")
        if cached_ep != new_ep or cached_model != new_model:
            cache.pop(name, None)
            client = None
    was_cached = client is not None
    t0 = time.time()

    # Build + reachability check first: an unreachable specialist is cached
    # None with one "unavailable" warning. The check itself does not touch
    # residency, so it runs outside the swap helper.
    if client is None:
        try:
            client = llm_mod.LLMClient(new_cfg)
            _share_ledger(default, client)
            client.check(warn=False)
        except llm_mod.LLMError as e:
            print(f"[specialist router] profile '{name}' is unavailable "
                  f"({str(e).splitlines()[0][:100]}); using the worker model",
                  file=sys.stderr)
            cache[name] = None
            return default

    victim = cache.get(holder) if holder else default

    def _warmup_only():
        _share_ledger(default, client)
        client.warmup()
        return client

    try:
        swap = swap_client(
            cfg, victim or default, new_cfg, child_loader=_warmup_only,
            parent_loader=(lambda: default.warmup())
            if hasattr(default, "warmup") else None,
            cancel_event=getattr(default, "cancel_event", None))
    except (llm_mod.CancelledError, KeyboardInterrupt):
        # A Stop must never be read as "the specialist is unavailable" and
        # silently fall back to the worker model.
        raise
    if swap.get("client") is not None:
        client = swap["client"]
    if not swap.get("ok"):
        verb = "failed to reload" if was_cached else "failed to load"
        print(f"[specialist router] profile '{name}' {verb} "
              f"({str(swap.get('error') or 'load failed').splitlines()[0][:100]}"
              f"); using the worker model", file=sys.stderr)
        cache[name] = None
        cfg.__dict__.pop("_specialist_on_worker_server", None)
        return default
    client.active_model_role = {"profile": str(name), "model": new_cfg.model,
                                "role": "specialist", "specialty": ""}
    # The `_specialist_on_worker_server` marker and the one-shot `_swap_info`
    # describe a SAME-server LOCAL handoff (the specialist holds the worker's
    # server). A cross-server single-GPU eviction loads on a different endpoint
    # and must NOT claim the worker's server.
    if swap.get("same_server") and not swap.get("skipped"):
        cfg.__dict__["_specialist_on_worker_server"] = name
        client._swap_info = {"unloaded": swap.get("unloaded", ""),
                             "loaded": new_cfg.model,
                             "same_server": True,
                             "cross_server": False,
                             "verified": bool(swap.get("verified")),
                             "elapsed_s": round(time.time() - t0, 2)}
    cache[name] = client
    return client


def restore_worker_client(cfg, worker):
    """After a task that did NOT route: when a specialist still holds the
    worker's local server, unload it (verified + readiness-invalidated) and
    re-warm the worker so the next task starts on the model it expects.

    A failed worker reload PRESERVES the specialist's already-applied results
    and surfaces a structured retry (`retry_worker_reload`) — it never
    silently falls back to a hosted model. Returns the swap dict (or None when
    nothing changed)."""
    name = cfg.__dict__.pop("_specialist_on_worker_server", "")
    if not name or worker is None:
        return None
    from .llm.diagnostics import verified_unload_model
    t0 = time.time()
    specialist = cfg.__dict__.get("_specialist_clients", {}).get(name)
    unloaded = ""
    verified = True
    if specialist is not None:
        res = verified_unload_model(
            specialist, cancel_event=getattr(worker, "cancel_event", None),
            reason="model_swap")
        unloaded = str(res.get("model") or "")
        verified = bool(res.get("verified"))
    reload_ok = True
    reload_err = ""
    try:
        worker.warmup()
    except Exception as e:                   # noqa: BLE001 - structured
        reload_ok = False
        reload_err = str(e).splitlines()[0][:200]
        print(f"[specialist router] worker failed to re-warm after "
              f"'{name}' ({reload_err}); results are preserved and the reload "
              "can be retried alone (never a hosted fallback)", file=sys.stderr)
    cfg.__dict__["_worker_reload_pending"] = not reload_ok
    return {"unloaded": unloaded, "verified": verified,
            "loaded": str(getattr(worker.cfg, "model", "") or ""),
            "elapsed_s": round(time.time() - t0, 2),
            "parent_reload_ok": reload_ok,
            "parent_reload_error": reload_err,
            "retry": "retry_worker_reload"}


def retry_worker_reload(cfg, worker):
    """Retry the parent (worker) reload ALONE after a failed restore. The
    specialist's results are already applied and preserved; this never falls
    back to a hosted model. Returns ``{"ok", "loaded", "error"}``."""
    if worker is None:
        return {"ok": False, "loaded": "", "error": "no worker client"}
    try:
        worker.warmup()
        cfg.__dict__.pop("_worker_reload_pending", None)
        return {"ok": True,
                "loaded": str(getattr(worker.cfg, "model", "") or "")}
    except Exception as exc:                 # noqa: BLE001 - structured
        return {"ok": False,
                "loaded": str(getattr(worker.cfg, "model", "") or ""),
                "error": str(exc).splitlines()[0][:200]}


def rewind_after_image(cfg, image_cfg, *, chat_client=None, cancel_event=None,
                       verify_eviction=None, rewarm: bool = True) -> dict:
    """W096 resume half of the unified single-GPU swap: after LOCAL image
    generation, unload the diffusion weights (verified + readiness-invalidated
    via ``verified_unload_model``) and re-warm the chat LLM so the conversation
    continues with context intact. ``chat_client`` is the worker/orchestrator
    client; when omitted it is rebuilt from ``cfg`` (never a hosted fallback).
    Returns ``{"ok", "unloaded", "rewarmed", "error"}`` — never raises except
    ``CancelledError`` on Stop."""
    from types import SimpleNamespace

    from . import llm as llm_mod
    from .llm.diagnostics import _cancel_if, verified_unload_model

    image_model = str(getattr(image_cfg, "model", "") or "")
    out = {"ok": True, "unloaded": "", "rewarmed": False, "error": ""}

    if llm_mod._is_local_server(image_cfg) and image_model:
        _cancel_if(cancel_event)
        fake = SimpleNamespace(cfg=image_cfg, headers={})
        res = verified_unload_model(fake, cancel_event=cancel_event,
                                    verify_eviction=verify_eviction,
                                    reason="unload")
        out["unloaded"] = str(res.get("model") or "")
        if not res.get("ok"):
            out["ok"] = False
            out["error"] = str(res.get("error") or "diffusion unload unconfirmed")

    _cancel_if(cancel_event)
    if not rewarm:
        return out
    client = chat_client
    if client is None and str(getattr(cfg, "model", "") or ""):
        try:
            client = llm_mod.LLMClient(cfg)
        except Exception:
            client = None
    if client is not None and str(getattr(cfg, "model", "") or ""):
        try:
            client.warmup()
            out["rewarmed"] = True
        except Exception as exc:             # noqa: BLE001 - structured
            out["ok"] = False
            out["error"] = (out["error"] + "; " if out["error"] else "") + \
                f"chat LLM re-warm failed: {str(exc).splitlines()[0][:100]}"
    return out


def specialty_planner_note(cfg) -> str:
    """A planner-prompt addendum listing the specialists in play, so plans
    can prefix tasks with [specialty: TAG] and group same-specialty work
    together (fewer VRAM swaps) without breaking dependencies. Empty when
    routing is off or there is nothing to route between."""
    if not getattr(cfg, "auto_route_specialties", False):
        return ""
    profiles = getattr(cfg, "profiles", None) or {}
    if len(profiles) < 2:
        return ""
    tagged = {}
    allow_hosted = bool(getattr(cfg, "auto_route_allow_hosted", False))
    for name in profiles:
        if not allow_hosted and profile_is_hosted(cfg, name):
            continue
        tags = specialties_for(cfg, name)
        if tags and tags != ("general",):
            tagged[name] = tags
    if not tagged:
        return ""
    lines = ["SPECIALIST ROUTING is on: each task runs on the profile whose "
             "specialty tags match it best. Specialists:"]
    for name, tags in tagged.items():
        lines.append(f"- {name}: {', '.join(tags)}")
    vocabulary = sorted({t for tags in tagged.values() for t in tags
                         if t != "general"})
    if vocabulary:
        lines.append("TAG vocabulary (the ONLY values allowed after "
                     "'[specialty: '): " + ", ".join(vocabulary) + ".")
    lines.append(
        "Prefix a task title with [specialty: TAG] when one specialty "
        "clearly fits; TAG must come from that vocabulary -- never a "
        "profile name. When dependencies allow it, group tasks that use "
        "the same specialist next to each other: every switch between "
        "specialists on one server costs a model unload/load. Never move a "
        "task before the tasks it depends on.")
    return "\n".join(lines)


def describe(cfg) -> list[str]:
    """One line per configured role for `pedacito config`."""
    return [f"{r}: profile '{p}'" for r, p in sorted((cfg.roles or {}).items())]


def suggest_local_team(profiles: dict, cards: dict | None = None) -> dict:
    """1-click Auto-Assign Local Team (ARCH-25): suggest role -> profile
    assignments from the LOCAL profiles only, using saved cards as evidence.

    Pure -- no disk reads, no config mutation: `profiles` maps names to
    profile bodies, `cards` maps the same names to card dicts (missing/None =
    uncalibrated). The caller writes the suggestions into `roles` /
    `scout_profile` after the user confirms. Heuristics:

      worker     strongest coding-capable local model (size x card score)
      planner    largest model (planning benefits from raw capacity)
      verifier   second opinion: a different arch family when available
      repair     strong coder, different family from the worker if possible
      escalate   strongest model that is not the worker (else the worker)
      fallback   any other local profile (else the worker)
      summarizer / scout   the smallest, fastest model

    Returns {} when no local profile exists; with a single local profile
    every role names it. Ties break deterministically by profile name.
    """
    from .config import endpoints as _endpoints
    cards = cards if isinstance(cards, dict) else {}
    local: dict = {}
    for name, body in (profiles or {}).items():
        body = body if isinstance(body, dict) else {}
        base = str(body.get("base_url") or "")
        provider = str(body.get("provider") or "")
        try:
            if _endpoints._endpoint_is_local(base, provider):
                local[name] = body
        except Exception:
            continue
    if not local:
        return {}

    def _card(name) -> dict:
        card = cards.get(name)
        return card if isinstance(card, dict) else {}

    def _params(name, body, card) -> float:
        for value in (body.get("model_params_b"),
                      (card.get("measured") or {}).get("inferred_params_b")):
            try:
                v = float(value or 0)
                if v > 0:
                    return v
            except (TypeError, ValueError):
                pass
        try:
            from . import profiler
            total, _active, _moe = profiler._parse_params_from_name(
                str(body.get("model") or ""))
            if total > 0:
                return total
        except Exception:
            pass
        tier = str(body.get("tier") or "")
        return {"tiny": 3.0, "small": 8.0, "medium": 24.0,
                "large": 70.0, "local-moe": 35.0}.get(tier, 8.0)

    def _score(card) -> float:
        try:
            return float((card.get("measured") or {}).get("overall") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _family(card) -> str:
        return str((card.get("choices") or {}).get("arch_family") or "")

    def _speed(card) -> float:
        measured = card.get("measured") or {}
        try:
            return float(measured.get("decode_tok_per_s")
                         or measured.get("tok_per_s") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _tags(name, body, card) -> tuple:
        explicit = body.get("specialties")
        if isinstance(explicit, (list, tuple)) and explicit:
            return tuple(str(t) for t in explicit)
        tags = (card.get("measured") or {}).get("specialties") \
            or (card.get("choices") or {}).get("specialties")
        if tags:
            return tuple(str(t) for t in tags)
        from . import modelcard
        return tuple(modelcard.infer_name_specialties(
            str(body.get("model") or "")))

    info: dict = {}
    for name, body in local.items():
        card = _card(name)
        measured = card.get("measured") or {}
        try:
            edit = float(measured.get("edit_format") or 0)
        except (TypeError, ValueError):
            edit = 0.0
        tags = _tags(name, body, card)
        # Uncalibrated models keep the name-heuristic benefit of the doubt;
        # a measured card must hold the edit format to count as a coder.
        coding = ("coding" in tags or edit >= _CODING_FALLBACK_MIN_EDIT
                  or not card)
        params = _params(name, body, card)
        info[name] = {"params": params, "score": _score(card),
                      "family": _family(card), "speed": _speed(card),
                      "coding": coding,
                      "strength": params * (0.5 + 0.5 * _score(card))}

    def _pick(candidates, key):
        def sort_key(n):
            value = key(n)
            parts = value if isinstance(value, tuple) else (value,)
            return tuple(-p for p in parts) + (n,)
        return sorted(candidates, key=sort_key)[0]

    names = sorted(info)
    worker = _pick(names, lambda n: (info[n]["coding"], info[n]["strength"]))
    planner = _pick(names, lambda n: (info[n]["params"], info[n]["score"]))
    others = [n for n in names if n != worker]
    worker_family = info[worker]["family"]
    cross = [n for n in others
             if info[n]["family"] and info[n]["family"] != worker_family]
    verifier = (_pick(cross, lambda n: (info[n]["score"], info[n]["params"]))
                if cross else worker)
    repair_pool = [n for n in names if info[n]["coding"]] or names
    repair_cross = [n for n in repair_pool if n in cross]
    repair = (_pick(repair_cross, lambda n: info[n]["strength"])
              if repair_cross else
              _pick(repair_pool, lambda n: info[n]["strength"]))
    escalate = (_pick(others, lambda n: (info[n]["params"],
                                         info[n]["strength"]))
                if others else worker)
    fallback = others[0] if others else worker
    summarizer = _pick(names, lambda n: (-info[n]["params"],
                                         info[n]["speed"]))
    scout_pool = others or names
    scout = _pick(scout_pool, lambda n: (-info[n]["params"],
                                        info[n]["speed"]))
    team = {"worker": worker, "planner": planner, "verifier": verifier,
            "summarizer": summarizer, "repair": repair, "escalate": escalate,
            "fallback": fallback, "scout": scout}
    return team
