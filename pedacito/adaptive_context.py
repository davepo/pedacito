"""WP-9624: adaptive local context, reasoning and edit-method coordination.

This module extends calibration, retrieval, tool selection and context
assembly for local models without changing any default behaviour.  Every new
entry point is opt-in: callers invoke these helpers explicitly, or enable the
runtime hook with ``cfg.adaptive_context = True`` (read via ``getattr`` so a
config object without the attribute keeps the historical behaviour).

Scope:

* Calibration profile keying: key profiles to the actual model, quantization,
  template, endpoint, server and hardware; validate and invalidate when any
  component changes; support explicit manual overrides.
* Task-driven evidence allocation and occupancy diagnostics: reserve room for
  generation and tool results, allocate source/check evidence by task kind,
  detect stale/repeated evidence, preserve requirements through compaction,
  expose instructions/source/tools/conversation/remaining capacity,
  compactions, cache reuse and measured-vs-estimated token counts.
* Focused start -> observable failure adaptation: expand only evidence that
  is relevant to the failed target/error, adjust supported reasoning or the
  edit method (reusing WP-9623 ``select_edit_method``), then offer a stronger
  authorized local profile or ask for clarification.  Fixed models, manual
  overrides, repair/time limits and local-only boundaries are respected; a
  hosted profile is never selected silently and no paid probe is ever started
  automatically (hybrid assistance requires explicit WP-9613 consent).
* Tool selection: deterministic task-aware tool/plan selection with plain vs
  structured/native tool modes derived from bounded capability evidence.

Evidence contract: all behaviour in this module is offline data/logic.  No
live 8K/16K model comparison was run in this work package; any comparison data
in tests is labelled as offline fixture/simulation data.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

ADAPTIVE_CONTEXT_VERSION = 1
PROFILE_KEY_VERSION = 1
PROFILE_KEY_COMPONENTS = (
    "model",
    "quantization",
    "template",
    "endpoint",
    "server",
    "hardware",
)

LIVE_MODEL_COMPARISON_STATUS = (
    "deferred: offline fixture/simulation evidence only; no live 8K/16K "
    "model comparison was run in WP-9624"
)

TASK_KINDS = ("mechanical", "debug", "test", "refactor", "question", "edit",
              "general")

# Task-specific evidence shares.  Checks get a larger share for debugging and
# test failures; edit/refactor tasks favour source evidence.
_TASK_PROFILES = {
    "mechanical": {"source_share": 0.75, "checks_share": 0.25,
                   "preferred_tools": ("retrieve", "edit", "control")},
    "debug": {"source_share": 0.60, "checks_share": 0.40,
              "preferred_tools": ("retrieve", "execute", "edit", "control")},
    "test": {"source_share": 0.55, "checks_share": 0.45,
             "preferred_tools": ("retrieve", "execute", "edit", "control")},
    "refactor": {"source_share": 0.70, "checks_share": 0.30,
                 "preferred_tools": ("retrieve", "edit", "execute", "control")},
    "question": {"source_share": 0.85, "checks_share": 0.15,
                 "preferred_tools": ("retrieve", "control")},
    "edit": {"source_share": 0.80, "checks_share": 0.20,
             "preferred_tools": ("retrieve", "edit", "execute", "control")},
    "general": {"source_share": 0.75, "checks_share": 0.25,
                "preferred_tools": ("retrieve", "edit", "execute", "control")},
}

_CHECK_BUCKETS = frozenset({
    "check", "checks", "diagnostic", "diagnostics", "test", "tests",
    "verify", "lint", "typecheck", "traceback",
})

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when",
    "then", "please", "make", "should", "must", "have", "have", "will",
    "what", "where", "which", "fix", "update", "change", "add", "remove",
})

_PATH_RE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|"
    r"rb|php|c|h|cpp|hpp|cs|kt|swift|json|toml|yaml|yml|md|txt|sql|sh|css|"
    r"html|xml|ini|cfg|conf))",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{2,}")
_PARAMS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b\b", re.IGNORECASE)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8", "replace")).hexdigest()


def _norm_str(value: Any) -> str:
    return str(value or "").strip()


def _canonical_endpoint(value: Any) -> str:
    text = _norm_str(value)
    if not text:
        return ""
    return text.rstrip("/").lower()


def _canonical_hardware(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        if not value:
            return ""
        return _canonical_json(value)
    return _norm_str(value)


def _cfg_hardware(cfg: Any) -> dict:
    if cfg is None:
        return {}
    out: dict = {}
    for attr in (
        "hardware_id", "vram_gb", "ram_gb", "gpu", "gpu_name", "device",
        "platform", "cpu", "accelerator", "kv_cache_bytes_per_token",
    ):
        val = getattr(cfg, attr, None)
        if val not in (None, "", [], {}):
            out[attr] = val
    return out


# ---------------------------------------------------------------------------
# Calibration profile keying, manual override and invalidation
# ---------------------------------------------------------------------------

def compute_profile_key(
    cfg: Any = None,
    *,
    info: dict | None = None,
    hardware: Any = None,
    model: Any = None,
    quantization: Any = None,
    template: Any = None,
    endpoint: Any = None,
    server: Any = None,
    overrides: dict | None = None,
) -> dict:
    """Return the versioned calibration profile key.

    The key is derived from the *actual* served identity, never from a profile
    name alone: model, quantization, chat template, endpoint, server identity
    and hardware.  Missing components are represented as empty strings so a
    previously unknown component becoming known also invalidates the profile.
    """
    info = info if isinstance(info, dict) else {}
    overrides = overrides if isinstance(overrides, dict) else {}

    model_val = model if model is not None else (
        info.get("resolved_model") or info.get("canonical_model")
        or info.get("model") or getattr(cfg, "model", "")
    )
    quant_val = quantization if quantization is not None else (
        info.get("quantization") or info.get("quant")
        or getattr(cfg, "model_quant", "")
        or getattr(cfg, "quantization", "")
    )
    template_val = template if template is not None else (
        info.get("template") or info.get("chat_template")
        or getattr(cfg, "chat_template", "")
        or getattr(cfg, "template", "")
    )
    endpoint_val = endpoint if endpoint is not None else (
        info.get("endpoint") or info.get("base_url")
        or getattr(cfg, "base_url", "")
    )

    server_parts: list[str] = []
    if server is not None:
        server_parts.append(_norm_str(server))
    else:
        for src in (info, cfg):
            if src is None:
                continue
            for key in (
                "server_id", "server_kind", "runtime", "server_build", "build",
                "runtime_version", "server_version",
            ):
                if isinstance(src, dict):
                    val = src.get(key)
                else:
                    val = getattr(src, key, None)
                if val not in (None, "") and _norm_str(val):
                    server_parts.append(_norm_str(val))
    server_val = "|".join(dict.fromkeys(p for p in server_parts if p))

    if hardware is not None:
        hardware_val = _canonical_hardware(hardware)
    else:
        hardware_val = _canonical_json(_cfg_hardware(cfg)) if _cfg_hardware(cfg) else ""

    components = {
        "model": _norm_str(model_val),
        "quantization": _norm_str(quant_val).lower(),
        "template": _norm_str(template_val),
        "endpoint": _canonical_endpoint(endpoint_val),
        "server": server_val,
        "hardware": hardware_val,
    }
    overridden: list[str] = []
    for key in PROFILE_KEY_COMPONENTS:
        if key in overrides:
            overridden.append(key)
            if key == "hardware":
                components[key] = _canonical_hardware(overrides[key])
            elif key == "endpoint":
                components[key] = _canonical_endpoint(overrides[key])
            elif key == "quantization":
                components[key] = _norm_str(overrides[key]).lower()
            else:
                components[key] = _norm_str(overrides[key])
    digest = _sha256_text(_canonical_json({
        "version": PROFILE_KEY_VERSION,
        "components": components,
    }))
    return {
        "version": PROFILE_KEY_VERSION,
        "components": components,
        "digest": digest,
        "overridden": sorted(overridden),
        "offline_evidence": True,
    }


def validate_profile_key(
    saved: dict | None,
    cfg: Any = None,
    *,
    info: dict | None = None,
    hardware: Any = None,
    overrides: dict | None = None,
    **kwargs: Any,
) -> dict:
    """Validate a saved profile key against current evidence.

    Any change to model, quantization, template, endpoint, server or hardware
    invalidates the saved profile (``valid=False`` and the changed component
    names are reported).  A missing saved key is also not valid.
    """
    current = compute_profile_key(
        cfg, info=info, hardware=hardware, overrides=overrides, **kwargs)
    if not isinstance(saved, dict) or not saved:
        return {
            "valid": False,
            "invalidated": True,
            "changed": [],
            "changes": {},
            "reason": "no saved profile key",
            "saved_digest": "",
            "current_digest": current["digest"],
            "current_components": dict(current["components"]),
            "overridden": list(current.get("overridden") or ()),
        }
    saved_components = (
        saved.get("components") if isinstance(saved.get("components"), dict)
        else saved
    )
    saved_digest = _norm_str(saved.get("digest") or "")
    changed: list[str] = []
    changes: dict = {}
    for key in PROFILE_KEY_COMPONENTS:
        old = _norm_str(saved_components.get(key, ""))
        new = _norm_str(current["components"].get(key, ""))
        if old != new:
            changed.append(key)
            changes[key] = {"saved": old, "current": new}
    digest_mismatch = bool(saved_digest and saved_digest != current["digest"])
    valid = not changed and not digest_mismatch
    reason = ""
    if changed:
        reason = "profile key components changed: " + ", ".join(changed)
    elif digest_mismatch:
        reason = "saved profile digest does not match current components"
    elif not saved_digest:
        # Components match but no digest was recorded; still usable as valid
        # because all keyed components are identical.
        valid = True
    return {
        "valid": valid,
        "invalidated": not valid,
        "changed": changed,
        "changes": changes,
        "reason": reason,
        "saved_digest": saved_digest,
        "current_digest": current["digest"],
        "current_components": dict(current["components"]),
        "overridden": list(current.get("overridden") or ()),
    }


def resolve_adaptive_overrides(cfg: Any = None, overrides: dict | None = None) -> dict:
    """Merge manual overrides from the active profile, cfg and explicit arg.

    Precedence (low to high): active profile body ``capability_overrides`` /
    ``calibration_overrides``, cfg ``capability_overrides`` /
    ``calibration_overrides`` / ``manual_overrides``, then explicit call arg.
    """
    out: dict = {}
    if cfg is not None:
        profiles = getattr(cfg, "profiles", None)
        active = _norm_str(getattr(cfg, "active_profile", ""))
        if isinstance(profiles, dict) and active in profiles \
                and isinstance(profiles.get(active), dict):
            body = profiles[active]
            for key in ("capability_overrides", "calibration_overrides"):
                if isinstance(body.get(key), dict):
                    out.update(body[key])
        for attr in ("capability_overrides", "calibration_overrides",
                     "manual_overrides"):
            val = getattr(cfg, attr, None)
            if isinstance(val, dict):
                out.update(val)
    if isinstance(overrides, dict):
        out.update(overrides)
    return out


def fixed_model_name(cfg: Any = None, overrides: dict | None = None) -> tuple[bool, str]:
    """Return ``(is_fixed, model_name)`` for an explicit Fixed-model pin."""
    ov = resolve_adaptive_overrides(cfg, overrides)
    if "fixed_model" in ov and ov.get("fixed_model"):
        val = ov.get("fixed_model")
        if isinstance(val, str):
            return True, val
        return True, _norm_str(getattr(cfg, "model", "") or "")
    if "model" in ov and _norm_str(ov.get("model")):
        return True, _norm_str(ov.get("model"))
    attr = getattr(cfg, "fixed_model", None) if cfg is not None else None
    if isinstance(attr, str) and attr.strip():
        return True, attr.strip()
    if attr:
        return True, _norm_str(getattr(cfg, "model", "") or "")
    if cfg is not None and bool(getattr(cfg, "model_fixed", False)
                               or getattr(cfg, "lock_model", False)):
        return True, _norm_str(getattr(cfg, "model", "") or "")
    return False, ""


def hosted_consent(cfg: Any = None, overrides: dict | None = None) -> bool:
    """True only with explicit WP-9613 hybrid-assistance consent."""
    ov = resolve_adaptive_overrides(cfg, overrides)
    for key in ("hybrid_consent", "hybrid_assist_consent",
                "hybrid_assistance_consent"):
        if key in ov:
            return bool(ov.get(key))
    if cfg is None:
        return False
    for key in ("hybrid_consent", "hybrid_assist_consent",
                "hybrid_assistance_consent"):
        val = getattr(cfg, key, None)
        if val is not None:
            return bool(val)
    return False


_KNOWN_HOSTED_PROVIDER_TOKENS = frozenset({
    "anthropic", "openai", "deepseek", "google", "gemini", "alibaba",
    "dashscope", "mistral", "xai", "grok", "openrouter", "azure", "bedrock",
    "vertex", "cohere", "groq", "together", "fireworks", "perplexity",
    "moonshot", "kimi", "zhipu", "siliconflow", "novita", "replicate",
    "huggingface", "hf", "cloudflare", "watsonx", "databricks", "sambanova",
})
_HOSTED_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _provider_tokens(value: Any) -> set[str]:
    text = _norm_str(value).lower()
    if not text:
        return set()
    return {tok for tok in _HOSTED_TOKEN_SPLIT_RE.split(text) if tok}


def _looks_hosted_provider(candidate: dict) -> bool:
    """True when a provider/profile/model label names a known cloud API."""
    for key in ("provider", "api", "provider_kind", "server_kind", "runtime",
                "server", "name", "model", "active_profile"):
        value = candidate.get(key)
        if not value:
            continue
        tokens = _provider_tokens(value)
        if tokens & _KNOWN_HOSTED_PROVIDER_TOKENS:
            return True
        # Also recognize vendor-prefixed ids such as "deepseek/deepseek-chat"
        # or "openai:gpt-4o" even if the separator split produced extras.
        head = _HOSTED_TOKEN_SPLIT_RE.split(_norm_str(value).lower())[0]
        if head in _KNOWN_HOSTED_PROVIDER_TOKENS:
            return True
    return False


def _endpoint_is_local_url(url: str) -> bool:
    try:
        from .config.endpoints import _endpoint_is_local
        return bool(_endpoint_is_local(url))
    except Exception:
        pass
    try:
        from urllib.parse import urlparse
        import ipaddress
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0",
                    "host.docker.internal") or host.endswith(".local"):
            return True
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            return False
        return bool(addr.is_loopback or addr.is_link_local or addr.is_private)
    except Exception:
        return False


def _looks_hosted(candidate: dict) -> bool:
    tier = _norm_str(candidate.get("tier")).lower()
    if tier == "hosted" or candidate.get("hosted") is True:
        return True
    if candidate.get("local") is False:
        return True
    url = _norm_str(candidate.get("base_url") or candidate.get("endpoint"))
    if url:
        return not _endpoint_is_local_url(url)
    return _looks_hosted_provider(candidate)


def authorize_profile(
    candidate: Any,
    cfg: Any = None,
    *,
    overrides: dict | None = None,
) -> dict:
    """Check whether a candidate profile/model may be used.

    Enforces Fixed-model pinning and denies hosted candidates unless explicit
    WP-9613 hybrid consent is present.  Pure data; never mutates cfg or calls
    a model.
    """
    if isinstance(candidate, str):
        cand = {"name": candidate, "model": candidate}
    elif isinstance(candidate, dict):
        cand = dict(candidate)
    else:
        cand = {}
    name = _norm_str(cand.get("name") or "")
    model = _norm_str(cand.get("model") or name)
    if not model and cfg is not None:
        model = _norm_str(getattr(cfg, "model", ""))
    fixed, fixed_name = fixed_model_name(cfg, overrides)
    hosted = _looks_hosted(cand)
    consent = hosted_consent(cfg, overrides)
    reasons: list[str] = []
    if fixed and fixed_name and model != fixed_name:
        reasons.append(f"fixed model pinned to '{fixed_name}'; refusing '{model or name}'")
    if hosted and not consent:
        reasons.append(
            "hosted assistance requires explicit WP-9613 consent; no silent "
            "hosted routing")
    if hosted and cfg is not None and (bool(getattr(cfg, "local_only", False))
                                       or bool(getattr(cfg, "offline", False))):
        reasons.append("hosted candidate refused: local-only/offline mode")
    return {
        "authorized": not reasons,
        "reasons": reasons,
        "hosted": hosted,
        "fixed_model": fixed,
        "fixed_model_name": fixed_name if fixed else "",
        "hybrid_consent": consent,
        "candidate": {"name": name, "model": model},
    }


def _profile_param_b(candidate: dict) -> float:
    for key in ("model_params_b", "params_b", "parameters_b", "size_b"):
        try:
            val = float(candidate.get(key) or 0)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    text = " ".join(_norm_str(candidate.get(k)) for k in ("name", "model"))
    match = _PARAMS_RE.search(text)
    return float(match.group(1)) if match else 0.0


def offer_stronger_profile(
    cfg: Any = None,
    *,
    current_model: str = "",
    candidates: Any = None,
    overrides: dict | None = None,
) -> dict:
    """Find the strongest authorized profile above the current model.

    Never selects hosted without explicit consent and never overrides a
    Fixed-model pin.  Returns an *offer* for the caller/user, not an automatic
    switch.
    """
    if isinstance(candidates, dict):
        rows = []
        for name, body in candidates.items():
            row = dict(body) if isinstance(body, dict) else {"model": str(body)}
            row.setdefault("name", name)
            rows.append(row)
    elif isinstance(candidates, (list, tuple)):
        rows = [dict(r) if isinstance(r, dict) else {"name": str(r), "model": str(r)}
                for r in candidates]
    else:
        rows = []
    if cfg is not None and not rows:
        profiles = getattr(cfg, "profiles", None)
        if isinstance(profiles, dict):
            for name, body in profiles.items():
                row = dict(body) if isinstance(body, dict) else {"model": str(body)}
                row.setdefault("name", name)
                rows.append(row)
    current = _norm_str(current_model or (getattr(cfg, "model", "") if cfg else ""))
    current_b = 0.0
    match = _PARAMS_RE.search(current)
    if match:
        current_b = float(match.group(1))
    rejected: list[dict] = []
    eligible: list[tuple[float, int, dict]] = []
    for idx, row in enumerate(rows):
        decision = authorize_profile(row, cfg, overrides=overrides)
        if not decision["authorized"]:
            rejected.append({
                "name": row.get("name") or row.get("model"),
                "reasons": decision["reasons"],
            })
            continue
        model = _norm_str(row.get("model") or row.get("name"))
        if model and model == current:
            continue
        params_b = _profile_param_b(row)
        score = 0.0
        try:
            score = float(row.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        stronger = False
        if current_b > 0 and params_b > current_b:
            stronger = True
        elif current_b <= 0 and (params_b > 0 or score > 0):
            stronger = True
        elif params_b > 0 and params_b > current_b:
            stronger = True
        elif score > 0 and current_b <= 0:
            stronger = True
        if not stronger and current_b > 0 and params_b <= current_b:
            rejected.append({
                "name": row.get("name") or model,
                "reasons": [f"not stronger than current model ({params_b or 0}b <= {current_b}b)"],
            })
            continue
        if not stronger:
            rejected.append({
                "name": row.get("name") or model,
                "reasons": ["strength not demonstrated"],
            })
            continue
        eligible.append((params_b, score, {"index": idx, **row}))
    if not eligible:
        return {
            "available": False,
            "profile": None,
            "rejected": rejected,
            "reason": "no stronger authorized local profile is available",
        }
    # Prefer a local profile over a consented hosted profile: this offer is
    # for a stronger authorized LOCAL profile, never a silent hosted switch.
    eligible.sort(key=lambda item: (
        _looks_hosted(item[2]), -item[0], -item[1], item[2].get("index", 0)))
    chosen = dict(eligible[0][2])
    decision = authorize_profile(chosen, cfg, overrides=overrides)
    hosted = bool(decision["hosted"])
    reason = (
        "stronger authorized hosted profile requires explicit WP-9613 "
        "hybrid consent and explicit acceptance"
        if hosted else
        "stronger authorized local profile offered for explicit acceptance"
    )
    return {
        "available": True,
        "profile": {
            "name": _norm_str(chosen.get("name")),
            "model": _norm_str(chosen.get("model") or chosen.get("name")),
            "hosted": hosted,
            "local": not hosted,
            "requires_hybrid_consent": hosted,
            "requires_acceptance": True,
            "authorized": decision["authorized"],
            "model_params_b": _profile_param_b(chosen),
        },
        "rejected": rejected,
        "reason": reason,
    }


def select_stronger_local_profile(
    cfg: Any = None,
    *,
    current_model: str = "",
    candidates: Any = None,
    overrides: dict | None = None,
) -> dict | None:
    """Return a stronger authorized LOCAL profile, or None.

    Hosted profiles are never returned here even under hybrid consent.
    """
    offer = offer_stronger_profile(
        cfg, current_model=current_model, candidates=candidates,
        overrides=overrides)
    profile = offer.get("profile") if offer.get("available") else None
    if not isinstance(profile, dict) or profile.get("hosted"):
        return None
    return profile


# ---------------------------------------------------------------------------
# Task profiles, retrieval relevance and evidence freshness
# ---------------------------------------------------------------------------

def extract_targets(text: str) -> list[str]:
    """Deterministic file-path targets mentioned in task/failure text."""
    found: list[str] = []
    for match in _PATH_RE.finditer(str(text or "")):
        raw = match.group(1).replace("\\", "/").lstrip("./")
        if raw and raw not in found:
            found.append(raw)
    return found


def _task_terms(text: str) -> list[str]:
    terms: list[str] = []
    for match in _WORD_RE.finditer(str(text or "").lower()):
        word = match.group(0).strip("_-")
        if len(word) < 3 or word in _STOPWORDS:
            continue
        if word not in terms:
            terms.append(word)
    return terms[:64]


def task_profile(task: str) -> dict:
    """Classify the task and return its evidence/tool allocation profile."""
    text = str(task or "").lower()
    if re.search(r"\b(rename|mechanical|replace\s+exactly|move\s+symbol)\b", text):
        kind = "mechanical"
    elif re.search(r"\b(debug|traceback|exception|error|bug|failing|failure|crash|regression)\b", text):
        kind = "debug"
    elif re.search(r"\b(test|pytest|unittest|assert|spec|coverage)\b", text):
        kind = "test"
    elif re.search(r"\b(refactor|restructure|reorgani[sz]e|modulari[sz]e|decouple|cleanup)\b", text):
        kind = "refactor"
    elif re.search(r"\b(explain|what\s+does|how\s+does|why\s+does|summari[sz]e|describe|question)\b", text):
        kind = "question"
    elif re.search(r"\b(edit|implement|update|change|add|create|write|fix|modify)\b", text):
        kind = "edit"
    else:
        kind = "general"
    profile = dict(_TASK_PROFILES[kind])
    profile.update({
        "kind": kind,
        "terms": _task_terms(task),
        "targets": extract_targets(task),
    })
    return profile


def _normalize_bucket(raw: Any) -> str:
    kind = _norm_str(raw).lower()
    return "checks" if kind in _CHECK_BUCKETS else "source"


def _evidence_source(candidate: dict) -> str:
    for key in ("source", "path", "name", "id", "target"):
        val = candidate.get(key)
        if val is not None and _norm_str(val):
            return _norm_str(val)
    return "unknown"


def _evidence_text(candidate: dict) -> str:
    for key in ("text", "content", "snippet", "body"):
        val = candidate.get(key)
        if isinstance(val, str) and val:
            return val
        if isinstance(val, list) and val:
            return "\n".join(str(x) for x in val)
    return ""


def _estimate_text_tokens(text: str, estimator=None) -> int:
    if not text:
        return 0
    if callable(estimator):
        try:
            return max(0, int(estimator(text)))
        except Exception:
            pass
    try:
        from .llm import estimate_tokens as _llm_estimate
        return max(0, int(_llm_estimate(text)))
    except Exception:
        return int(math.ceil(len(text) / 3.6))


def _estimate_message_tokens(messages: list[dict], estimator=None) -> int:
    msgs = [m for m in (messages or ()) if isinstance(m, dict)]
    if not msgs:
        return 0
    if callable(estimator):
        try:
            return max(0, int(estimator(msgs)))
        except Exception:
            pass
    try:
        from .llm import estimate_messages as _llm_estimate_messages
        return max(0, int(_llm_estimate_messages(msgs)))
    except Exception:
        chars = sum(len(str(m.get("content") or "")) for m in msgs)
        return int(math.ceil(chars / 3.6))


def _norm_revision(value: Any) -> str:
    if value is None or value == "":
        return ""
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            value = value.to_dict()
        except Exception:
            value = str(value)
    if isinstance(value, dict):
        return _canonical_json(value)
    return _norm_str(value)


def _normalize_evidence(candidate: dict, index: int = 0) -> dict:
    cand = dict(candidate or {})
    source = _evidence_source(cand)
    text = _evidence_text(cand)
    sha = _norm_str(cand.get("content_sha") or cand.get("sha256"))
    if not sha and text:
        sha = _sha256_text(text)
    tokens = 0
    for key in ("tokens", "token_count"):
        if cand.get(key) is not None:
            try:
                tokens = max(0, int(cand[key]))
                break
            except (TypeError, ValueError):
                pass
    if tokens <= 0:
        tokens = _estimate_text_tokens(text) if text else 0
    priority = 0.0
    for key in ("priority", "score"):
        if cand.get(key) is not None:
            try:
                priority = float(cand[key])
                break
            except (TypeError, ValueError):
                pass
    path = _norm_str(cand.get("path") or source).replace("\\", "/").lstrip("./")
    return {
        "index": index,
        "source": source,
        "path": path,
        "bucket": _normalize_bucket(
            cand.get("bucket") or cand.get("kind") or cand.get("category")),
        "tokens": int(tokens),
        "priority": priority,
        "content_sha": sha,
        "workspace_revision": _norm_revision(cand.get("workspace_revision")),
        "stale": bool(cand.get("stale")),
        "valid": cand.get("valid", True) is not False,
        "stale_reason": _norm_str(cand.get("stale_reason") or cand.get("reason_stale")),
        "pinned": bool(cand.get("pinned")),
        "reason": _norm_str(cand.get("reason")),
        "text": text,
        "raw": cand,
    }


def evidence_relevance(candidate: dict, task: str = "",
                       profile: dict | None = None) -> float:
    """Deterministic relevance score of one evidence item for a task."""
    prof = profile if isinstance(profile, dict) else task_profile(task)
    terms = list(prof.get("terms") or [])
    targets = list(prof.get("targets") or [])
    source = _norm_str(candidate.get("source") or candidate.get("path")).replace("\\", "/").lstrip("./")
    source_lower = source.lower()
    text_lower = (_evidence_text(candidate) + " " + source).lower()
    score = 0.0
    try:
        score += float(candidate.get("priority") or 0.0)
    except (TypeError, ValueError):
        pass
    for target in targets:
        t_low = target.lower()
        if source_lower == t_low:
            score += 12.0
        elif source_lower.endswith("/" + t_low) or t_low.endswith("/" + source_lower):
            score += 10.0
        elif t_low in text_lower:
            score += 5.0
    for term in terms:
        if term in source_lower:
            score += 3.0
        elif term in text_lower:
            score += 1.0
    bucket = _normalize_bucket(candidate.get("bucket"))
    kind = prof.get("kind")
    if bucket == "checks" and kind in ("debug", "test"):
        score += 2.0
    if bucket == "source" and kind in ("edit", "refactor", "mechanical"):
        score += 1.0
    if candidate.get("pinned"):
        score += 100.0
    return score


def rank_evidence_for_task(task: str, candidates: list[dict],
                           *, profile: dict | None = None) -> list[dict]:
    prof = profile if isinstance(profile, dict) else task_profile(task)
    ranked: list[tuple[float, int, dict]] = []
    for idx, cand in enumerate(candidates or ()):
        if not isinstance(cand, dict):
            continue
        score = evidence_relevance(cand, task, prof)
        item = dict(cand)
        item["relevance"] = score
        ranked.append((score, idx, item))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    return [row[2] for row in ranked]


def classify_evidence(
    candidates: list[dict] | None,
    *,
    seen: Any = None,
    current_content_shas: dict | None = None,
    current_workspace_revision: Any = None,
) -> list[dict]:
    """Classify each evidence item as fresh/stale/repeated with reasons."""
    shas = {
        _norm_evidence_location(k): _norm_str(v)
        for k, v in (current_content_shas or {}).items()
    }
    current_rev = _norm_revision(current_workspace_revision)
    if isinstance(seen, dict):
        raw_seen = list(seen.keys())
    elif isinstance(seen, (set, list, tuple)):
        raw_seen = list(seen)
    else:
        raw_seen = []
    seen_keys: set = set()
    for item in raw_seen:
        if isinstance(item, tuple) and len(item) >= 2:
            seen_keys.add(_evidence_identity(None, item[0], item[1]))
        else:
            seen_keys.add(item)
    local_keys: set = set()
    out: list[dict] = []
    for idx, raw in enumerate(candidates or ()):
        if not isinstance(raw, dict):
            continue
        norm = _normalize_evidence(raw, idx)
        stale_reasons: list[str] = []
        if norm["stale"]:
            stale_reasons.append(norm["stale_reason"] or "marked stale")
        if not norm["valid"]:
            stale_reasons.append(norm["stale_reason"] or "marked invalid")
        path = norm["path"]
        current_sha = shas.get(_norm_evidence_location(path) or
                               _norm_evidence_location(norm["source"]))
        if current_sha and norm["content_sha"] and current_sha != norm["content_sha"]:
            stale_reasons.append("content_sha changed")
        if current_rev and norm["workspace_revision"] \
                and current_rev != norm["workspace_revision"]:
            stale_reasons.append("workspace_revision changed")
        identity = norm["content_sha"] or _sha256_text(norm["text"]) if (
            norm["content_sha"] or norm["text"]) else ""
        key = _evidence_identity(norm["path"], norm["source"], identity)
        repeated_reason = ""
        if key in local_keys:
            repeated_reason = "duplicate evidence in current selection"
        elif key in seen_keys:
            repeated_reason = "already included in an earlier turn"
        local_keys.add(key)
        norm["identity"] = key
        norm["stale"] = bool(stale_reasons)
        norm["stale_reasons"] = stale_reasons
        norm["repeated"] = bool(repeated_reason)
        norm["repeated_reason"] = repeated_reason
        norm["status"] = (
            "stale" if stale_reasons else
            "repeated" if repeated_reason else "fresh"
        )
        out.append(norm)
    return out


def _norm_evidence_location(value: Any) -> str:
    """Canonical lowercase POSIX path/source used for evidence identity."""
    text = _norm_str(value).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    return text.lower()


def _evidence_identity(path: Any, source: Any, identity: Any) -> tuple:
    location = (_norm_evidence_location(path)
                or _norm_evidence_location(source))
    return (location, _norm_str(identity))


# ---------------------------------------------------------------------------
# Adaptive context assembly & occupancy diagnostics
# ---------------------------------------------------------------------------

def _measured_int(measured: dict, key: str) -> int | None:
    if not isinstance(measured, dict) or key not in measured:
        return None
    val = measured.get(key)
    if val is None or isinstance(val, bool):
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return max(0, n)


def assemble_adaptive_context(
    messages: list[dict] | None = None,
    *,
    context_window: int | None = None,
    cfg: Any = None,
    task: str = "",
    tools: Any = None,
    evidence: list[dict] | None = None,
    pins: list[dict] | None = None,
    seen: Any = None,
    current_content_shas: dict | None = None,
    current_workspace_revision: Any = None,
    generation_reserve: int | None = None,
    tool_result_reserve: int | None = None,
    instructions_tokens: int | None = None,
    task_tokens: int | None = None,
    conversation_tokens: int | None = None,
    tools_tokens: int | None = None,
    measured_tokens: dict | None = None,
    compactions: int = 0,
    cache_reuse: dict | None = None,
    requirements: list | None = None,
    focused: bool = False,
    max_focused_evidence: int | None = None,
    token_estimator: Any = None,
    prefix_sha256: str = "",
) -> dict:
    """Assemble task-aware evidence budgets and structured occupancy data.

    Fixed buckets (instructions, task, tools, conversation) and reserves
    (generation and tool results) are accounted for before any dynamic
    evidence is admitted.  Stale/repeated evidence is excluded and reported.
    The function is pure data: it never mutates ``messages`` or ``cfg``.
    """
    msgs = [m for m in (messages or ()) if isinstance(m, dict)]
    window = int(context_window or getattr(cfg, "context_tokens", 0) or 8192)
    window = max(0, window)
    measured = measured_tokens if isinstance(measured_tokens, dict) else {}

    instr_est = _estimate_message_tokens(msgs[:1], token_estimator)
    task_est = (_estimate_message_tokens(msgs[1:2], token_estimator)
                if len(msgs) > 1 else _estimate_text_tokens(task, token_estimator))
    conv_est = _estimate_message_tokens(msgs[2:], token_estimator)
    if instructions_tokens is not None:
        instr_est = max(0, int(instructions_tokens))
    if task_tokens is not None:
        task_est = max(0, int(task_tokens))
    if conversation_tokens is not None:
        conv_est = max(0, int(conversation_tokens))
    tool_est = 0
    if tools_tokens is not None:
        tool_est = max(0, int(tools_tokens))
    elif tools is not None:
        try:
            tool_est = _estimate_text_tokens(
                json.dumps(tools, sort_keys=True, default=str), token_estimator)
        except Exception:
            tool_est = 0
    gen = generation_reserve
    if gen is None:
        gen = max(256, int(
            getattr(cfg, "max_tokens_answer", 0)
            or getattr(cfg, "reserve_tokens", 0)
            or 1024))
    gen = max(0, int(gen))
    tool_res = tool_result_reserve
    if tool_res is None:
        tool_res = int(getattr(cfg, "tool_result_reserve_tokens", 0) or 0)
        if tool_res <= 0:
            tool_res = max(128, min(512, max(0, window // 32)))
    tool_res = max(0, int(tool_res))

    # Measured counts override estimates per category (honest provenance).
    category_values = {
        "instructions": instr_est,
        "task": task_est,
        "tools": tool_est,
        "conversation": conv_est,
        "generation_reserve": gen,
        "tool_result_reserve": tool_res,
    }
    by_category: dict[str, str] = {}
    for cat in list(category_values.keys()):
        m = _measured_int(measured, cat)
        if m is not None:
            category_values[cat] = m
            by_category[cat] = "measured"
        else:
            by_category[cat] = "estimated"
    fixed_total = sum(category_values.values())
    available = max(0, window - fixed_total)
    feasible = fixed_total <= window
    infeasible_reasons: list[str] = []
    if not feasible:
        infeasible_reasons.append(
            f"fixed allocations ({fixed_total}) exceed context_window ({window})"
        )

    prof = task_profile(task)
    # Evidence classification includes pins as pinned candidates.
    combined: list[dict] = []
    for raw in (evidence or ()):
        if isinstance(raw, dict):
            combined.append(raw)
    for raw in (pins or ()):
        if isinstance(raw, dict):
            item = dict(raw)
            item["pinned"] = True
            item.setdefault("reason", "explicit pin")
            combined.append(item)
    entries = classify_evidence(
        combined, seen=seen, current_content_shas=current_content_shas,
        current_workspace_revision=current_workspace_revision,
    )
    for entry in entries:
        entry["relevance"] = evidence_relevance(entry, task, prof)

    stale = [e for e in entries if e["status"] == "stale"]
    repeated = [e for e in entries if e["status"] == "repeated"]
    fresh = [e for e in entries if e["status"] == "fresh"]
    pin_fresh = [e for e in fresh if e.get("pinned")]
    unpinned = [e for e in fresh if not e.get("pinned")]

    source_share = float(prof.get("source_share", 0.75))
    checks_share = float(prof.get("checks_share", 0.25))
    source_budget = int(available * source_share)
    checks_budget = available - source_budget

    included: list[dict] = []
    omitted: list[dict] = []
    infeasible_pins: list[dict] = []
    source_used = 0
    checks_used = 0
    remaining = available

    def _public(entry: dict, *, reason: str = "", pinned: bool | None = None) -> dict:
        out = {
            "source": entry["source"],
            "path": entry["path"],
            "bucket": entry["bucket"],
            "tokens": int(entry["tokens"]),
            "pinned": bool(entry.get("pinned") if pinned is None else pinned),
            "reason": reason or entry.get("reason") or entry["status"],
            "relevance": round(float(entry.get("relevance") or 0.0), 3),
            "status": entry["status"],
        }
        if entry.get("content_sha"):
            out["content_sha"] = entry["content_sha"]
        return out

    # Pins are honored first, never silently dropped.
    for entry in pin_fresh:
        tok = int(entry["tokens"])
        bucket = entry["bucket"]
        if feasible and tok <= remaining:
            remaining -= tok
            if bucket == "checks":
                checks_used += tok
                checks_budget = max(checks_budget, checks_used)
            else:
                source_used += tok
                source_budget = max(source_budget, source_used)
            included.append(_public(entry, reason=entry.get("reason") or "explicit pin",
                                    pinned=True))
        else:
            feasible = False
            why = (
                f"pin '{entry['source']}' requires {tok} tokens, only "
                f"{remaining} tokens remain in {window}-token window"
            )
            infeasible_reasons.append(why)
            pin_err = {
                "source": entry["source"], "tokens": tok,
                "bucket": bucket, "reason": why,
            }
            infeasible_pins.append(pin_err)
            omitted.append({**_public(entry, reason=f"infeasible_pin: {why}",
                                      pinned=True)})

    # Focused start: keep only relevant evidence (top bounded set).
    focus_limit = max_focused_evidence
    if focus_limit is None:
        focus_limit = int(getattr(cfg, "adaptive_focus_evidence", 2) or 2)
    if focused:
        relevant = [e for e in unpinned if float(e.get("relevance") or 0) > 0]
        if not relevant and unpinned:
            relevant = sorted(unpinned, key=lambda e: (-e["relevance"], e["index"]))[:1]
        relevant.sort(key=lambda e: (-e["relevance"], e["priority"] * -1, e["index"]))
        keep_ids = {id(e) for e in relevant[:max(1, focus_limit)]}
        for entry in unpinned:
            if id(entry) not in keep_ids:
                omitted.append(_public(
                    entry,
                    reason="focused start: not relevant enough to the task"))
        unpinned = [e for e in unpinned if id(e) in keep_ids]

    ordered = sorted(
        unpinned,
        key=lambda e: (-float(e.get("relevance") or 0.0), e["index"]),
    )
    source_headroom = max(0, source_budget - source_used)
    checks_headroom = max(0, checks_budget - checks_used)
    deferred: list[dict] = []
    for entry in ordered:
        tok = int(entry["tokens"])
        bucket = entry["bucket"]
        if bucket == "checks":
            if tok <= checks_headroom and tok <= remaining:
                checks_headroom -= tok
                remaining -= tok
                checks_used += tok
                included.append(_public(entry, reason=entry.get("reason") or "task-relevant check"))
            else:
                deferred.append(entry)
        else:
            if tok <= source_headroom and tok <= remaining:
                source_headroom -= tok
                remaining -= tok
                source_used += tok
                included.append(_public(entry, reason=entry.get("reason") or "task-relevant source"))
            else:
                deferred.append(entry)
    for entry in deferred:
        tok = int(entry["tokens"])
        bucket = entry["bucket"]
        if feasible and tok <= remaining:
            remaining -= tok
            if bucket == "checks":
                checks_used += tok
            else:
                source_used += tok
            included.append(_public(entry, reason=entry.get("reason") or "reclaimed task slack"))
        else:
            omitted.append(_public(
                entry,
                reason=f"exceeds remaining {bucket} budget "
                       f"(needs {tok}, {remaining} remaining)"))

    for entry in stale:
        omitted.append(_public(entry, reason="stale evidence: " + "; ".join(entry["stale_reasons"])))
    for entry in repeated:
        omitted.append(_public(entry, reason="repeated evidence: " + entry["repeated_reason"]))

    source_actual = source_used
    checks_actual = checks_used
    m_src = _measured_int(measured, "source")
    m_chk = _measured_int(measured, "checks")
    if m_src is not None:
        source_actual = m_src
        by_category["source"] = "measured"
    else:
        by_category["source"] = "estimated"
    if m_chk is not None:
        checks_actual = m_chk
        by_category["checks"] = "measured"
    else:
        by_category["checks"] = "estimated"
    m_rem = _measured_int(measured, "remaining_capacity")
    total_used = (
        category_values["instructions"] + category_values["task"]
        + category_values["tools"] + category_values["conversation"]
        + source_actual + checks_actual
        + category_values["generation_reserve"]
        + category_values["tool_result_reserve"]
    )
    if m_rem is not None:
        remaining_capacity = m_rem
        by_category["remaining_capacity"] = "measured"
    else:
        remaining_capacity = max(0, window - total_used) if feasible else 0
        by_category["remaining_capacity"] = "estimated"

    occupancy = {
        "context_window": window,
        "instructions": category_values["instructions"],
        "task": category_values["task"],
        "tools": category_values["tools"],
        "conversation": category_values["conversation"],
        "source": source_actual,
        "checks": checks_actual,
        "source_budget": source_budget,
        "checks_budget": checks_budget,
        "source_used": source_used,
        "checks_used": checks_used,
        "generation_reserve": category_values["generation_reserve"],
        "tool_result_reserve": category_values["tool_result_reserve"],
        "total_used": total_used,
        "total_allocated": total_used,
        "remaining_capacity": remaining_capacity,
        "feasible": feasible,
        "infeasible_reason": "; ".join(infeasible_reasons),
        "source_share": source_share,
        "checks_share": checks_share,
    }

    measured_cats = sorted(k for k, v in by_category.items() if v == "measured")
    estimated_cats = sorted(k for k, v in by_category.items() if v == "estimated")
    if measured_cats and estimated_cats:
        counts_mode = "mixed"
    elif measured_cats:
        counts_mode = "measured"
    else:
        counts_mode = "estimated"
    counts = {
        "mode": counts_mode,
        "by_category": by_category,
        "measured": measured_cats,
        "estimated": estimated_cats,
        "measured_tokens": {
            cat: occupancy.get(cat, 0) for cat in measured_cats
        },
        "estimated_tokens": {
            cat: occupancy.get(cat, 0) for cat in estimated_cats
        },
    }

    cache = {
        "cache_hit_ratio": 0.0,
        "cache_hit_tokens": 0.0,
        "cache_input_tokens": 0.0,
        "cache_write_tokens": 0.0,
    }
    if isinstance(cache_reuse, dict):
        cache.update(cache_reuse)
    prefix_sha = _norm_str(prefix_sha256)
    if not prefix_sha and msgs:
        try:
            from .context_manager import (
                prefix_hash as _prefix_hash,
                prefix_sha256 as _prefix_sha256,
            )
            prefix_sha = (_prefix_sha256(msgs, tools=tools)
                          if tools is not None else _prefix_hash(msgs))
        except Exception:
            prefix_sha = ""

    stale_tokens = sum(int(e.get("tokens") or 0) for e in stale)
    repeated_tokens = sum(int(e.get("tokens") or 0) for e in repeated)
    requirement_list: list[str] = []
    for req in (requirements or ()):
        text = _norm_str(req)
        if text and text not in requirement_list:
            requirement_list.append(text)

    return {
        "version": ADAPTIVE_CONTEXT_VERSION,
        "offline_evidence": True,
        "live_comparison": LIVE_MODEL_COMPARISON_STATUS,
        "mode": "adaptive",
        "task_profile": prof,
        "occupancy": occupancy,
        "counts": counts,
        "measured_vs_estimated": counts,
        "evidence": {
            "included": included,
            "omitted": omitted,
            "stale": [
                {**_public(e, reason="; ".join(e["stale_reasons"])), "reason": "; ".join(e["stale_reasons"])}
                for e in stale
            ],
            "repeated": [
                {**_public(e, reason=e["repeated_reason"]), "reason": e["repeated_reason"]}
                for e in repeated
            ],
            "stale_tokens": stale_tokens,
            "repeated_tokens": repeated_tokens,
            "infeasible_pins": infeasible_pins,
            "focused": bool(focused),
        },
        "compactions": int(compactions or 0),
        "cache_reuse": cache,
        "requirements": requirement_list,
        "prefix": {
            "sha256": prefix_sha,
            "preserved": True,
        },
    }


def build_occupancy_diagnostics(
    messages: list[dict] | None = None,
    *,
    cfg: Any = None,
    **kwargs: Any,
) -> dict:
    """Convenience wrapper returning the occupancy/counts slice for messages."""
    diag = assemble_adaptive_context(messages, cfg=cfg, **kwargs)
    return {
        "occupancy": diag["occupancy"],
        "counts": diag["counts"],
        "compactions": diag["compactions"],
        "cache_reuse": diag["cache_reuse"],
        "prefix": diag["prefix"],
    }


# ---------------------------------------------------------------------------
# Tool selection / reasoning / edit-method adaptation
# ---------------------------------------------------------------------------

_TOOL_CATEGORY_HINTS = {
    "retrieve": ("read", "grep", "search", "find", "glob", "list", "outline",
                 "symbol", "tree", "index"),
    "edit": ("edit", "write", "apply", "replace", "patch", "create", "move",
             "delete", "rename"),
    "execute": ("run", "shell", "exec", "test", "diagnose", "verify", "git",
                "fetch", "mcp_call"),
    "control": ("done", "finish", "report", "plan", "ask", "clarify"),
}


def _tool_name(tool: Any) -> str:
    if isinstance(tool, str):
        return tool
    if isinstance(tool, dict):
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        return _norm_str(tool.get("name") or fn.get("name"))
    return _norm_str(getattr(tool, "name", ""))


def _tool_category(name: str) -> str:
    low = name.lower()
    for cat, hints in _TOOL_CATEGORY_HINTS.items():
        if any(hint in low for hint in hints):
            return cat
    return "other"


def _capability_domain(capabilities: dict | None, name: str) -> dict:
    if not isinstance(capabilities, dict):
        return {}
    domains = capabilities.get("domains")
    if isinstance(domains, dict) and isinstance(domains.get(name), dict):
        return domains[name]
    return {}


def _capability_fallback_choice(capabilities: dict | None, key: str):
    if not isinstance(capabilities, dict):
        return None
    fallback = capabilities.get("fallback")
    if isinstance(fallback, dict) and fallback.get("applied"):
        choices = fallback.get("choices")
        if isinstance(choices, dict):
            return choices.get(key)
    return None


def select_tool_plan(
    task: str,
    available_tools: list | tuple | None,
    *,
    capabilities: dict | None = None,
    cfg: Any = None,
    overrides: dict | None = None,
    max_tools: int | None = None,
) -> dict:
    """Deterministic task-aware tool set and tool/execution mode plan.

    Preserves the input order of kept tool schemas (important for KV-cache
    prefix stability); a limit only drops lower-relevance optional tools.  The
    mode respects manual overrides and conservative capability fallback and
    never triggers a probe or hosted call.
    """
    ov = resolve_adaptive_overrides(cfg, overrides)
    prof = task_profile(task)
    tools = list(available_tools or ())
    named: list[tuple[int, str, str, float]] = []
    for idx, tool in enumerate(tools):
        name = _tool_name(tool)
        cat = _tool_category(name)
        score = 0.0
        preferred = prof.get("preferred_tools") or ()
        if cat in preferred:
            score += 5.0
        low = name.lower()
        for term in prof.get("terms") or ():
            if term in low:
                score += 2.0
        for target in prof.get("targets") or ():
            if target.lower() in low:
                score += 1.0
        named.append((idx, name, cat, score))
    limit = max_tools
    if limit is None:
        try:
            limit = int(getattr(cfg, "adaptive_tool_limit", 0) or 0)
        except (TypeError, ValueError):
            limit = 0
    if limit and limit > 0 and len(named) > limit:
        ranked = sorted(named, key=lambda r: (-r[3], r[0]))
        keep = {r[0] for r in ranked[:limit]}
        kept = [r for r in named if r[0] in keep]
    else:
        kept = named
    selected_tools = [tools[idx] for idx, _n, _c, _s in kept]
    selected_names = [name for _i, name, _c, _s in kept]
    dropped_names = [name for idx, name, _c, _s in named
                     if idx not in {r[0] for r in kept}]

    manual: list[str] = []
    tool_mode = _norm_str(ov.get("tool_mode"))
    if tool_mode:
        manual.append("tool_mode")
    fallback_mode = _capability_fallback_choice(capabilities, "tool_mode")
    domain = _capability_domain(capabilities, "tool_json_fidelity")
    domain_value = domain.get("value") if isinstance(domain.get("value"), dict) else {}
    domain_status = _norm_str(domain.get("status"))
    if not tool_mode:
        if domain_status == "overridden" and isinstance(domain.get("override_value"), dict):
            tool_mode = _norm_str(domain["override_value"].get("tool_mode"))
        if not tool_mode and fallback_mode:
            tool_mode = _norm_str(fallback_mode)
        if not tool_mode and domain_value:
            def _score(*names: str) -> float:
                vals = []
                for name in names:
                    try:
                        vals.append(float(domain_value.get(name) or 0.0))
                    except (TypeError, ValueError):
                        pass
                return max(vals) if vals else 0.0
            native_tool = _score("tool_choice_native")
            native_json = _score("json_ok_native")
            tool = _score("tool_choice")
            json_ok = _score("json_ok")
            plain_json = _score("json_ok_plain")
            if native_tool >= 0.8 and native_json >= 0.8 and domain_status in ("measured", "overridden"):
                tool_mode = "native"
            elif tool >= 0.8 and json_ok >= 0.8:
                tool_mode = "structured"
            elif plain_json >= 0.8 and (json_ok <= 0.5 or tool <= 0.5):
                tool_mode = "plain"
            elif tool <= 0.5 or json_ok <= 0.5:
                tool_mode = "grammar"
        if not tool_mode:
            tool_mode = _norm_str(getattr(cfg, "tool_mode", "") or "grammar") or "grammar"

    execution_override = _norm_str(ov.get("execution_mode"))
    if execution_override:
        manual.append("execution_mode")
    cfg_exec = _norm_str(getattr(cfg, "execution_mode", "") or "") if cfg is not None else ""
    if cfg_exec and cfg_exec.strip().lower() != "auto":
        manual.append("execution_mode")
    try:
        from .config import select_execution_loop
    except Exception:  # pragma: no cover - defensive for partial imports
        select_execution_loop = None
    decision = None
    if select_execution_loop is not None:
        try:
            import copy as _copy
            from types import SimpleNamespace as _SimpleNamespace
            if cfg is not None:
                plan_cfg = _copy.copy(cfg)
                try:
                    plan_cfg.tool_mode = tool_mode
                except Exception:
                    pass
            else:
                plan_cfg = _SimpleNamespace(
                    execution_mode="auto", tool_mode=tool_mode,
                    active_tier="", active_profile="", model="",
                    base_url="http://localhost:1234/v1", provider="",
                    profiles={}, sources={}, json_mode="schema",
                    _hosted_server=False)
            decision = select_execution_loop(
                plan_cfg, task=str(task or ""),
                override=(execution_override if execution_override else None))
        except Exception:
            decision = None
    if decision is not None:
        suggested_exec = decision.mode
        execution_mode = decision.mode
        execution_decision = {
            "selected_loop": decision.selected_loop,
            "rationale": decision.rationale,
            "signals": decision.signals,
            "override_applied": decision.override_applied,
            "fallback_from": decision.fallback_from,
        }
    else:
        suggested_exec = "interleaved" if tool_mode == "native" else "two_phase"
        execution_mode = execution_override or cfg_exec or "auto"
        if execution_mode == "auto":
            execution_mode = suggested_exec
        execution_decision = {
            "selected_loop": execution_mode,
            "rationale": "fallback: adaptive selector unavailable",
            "signals": {},
            "override_applied": bool(execution_override),
            "fallback_from": "",
        }
    return {
        "version": ADAPTIVE_CONTEXT_VERSION,
        "offline_evidence": True,
        "task_kind": prof["kind"],
        "tools": selected_tools,
        "tool_names": selected_names,
        "dropped_tool_names": dropped_names,
        "tool_mode": tool_mode,
        "suggested_execution_mode": suggested_exec,
        "execution_mode": execution_mode,
        "execution_decision": execution_decision,
        "manual_overrides": sorted(set(manual)),
        "reason": (
            f"task={prof['kind']} tools={len(selected_names)}/{len(tools)} "
            f"tool_mode={tool_mode} ({'manual override' if manual else 'capability/default'})"
        ),
        "auto_paid_probes": False,
    }


def choose_reasoning_setting(
    capabilities: dict | None = None,
    *,
    cfg: Any = None,
    overrides: dict | None = None,
    failure_kind: str = "",
) -> dict:
    """Suggest a supported reasoning/thinking setting after a failure."""
    ov = resolve_adaptive_overrides(cfg, overrides)
    if "disable_thinking" in ov:
        val = not bool(ov.get("disable_thinking"))
        return {
            "supported": True,
            "thinking_level": "on" if val else "off",
            "disable_thinking": not val,
            "changed": False,
            "override": True,
            "source": "manual override",
            "reason": "manual override pins disable_thinking",
        }
    if "thinking_level" in ov and _norm_str(ov.get("thinking_level")):
        level = _norm_str(ov.get("thinking_level")).lower()
        return {
            "supported": True,
            "thinking_level": level,
            "disable_thinking": level in ("off", "none", "disabled"),
            "changed": False,
            "override": True,
            "source": "manual override",
            "reason": "manual override pins thinking_level",
        }
    domain = _capability_domain(capabilities, "reasoning_controls")
    value = domain.get("value") if isinstance(domain.get("value"), dict) else {}
    status = _norm_str(domain.get("status"))
    if not value or status in ("unavailable", "failed", "stale"):
        return {
            "supported": False,
            "thinking_level": _norm_str(getattr(cfg, "thinking_level", "") or ""),
            "changed": False,
            "override": False,
            "source": "capability evidence",
            "reason": "model does not advertise measured/verified reasoning controls",
        }
    on_ok = value.get("thinking_on_ok")
    off_ok = value.get("thinking_off_ok")
    verified = bool(value.get("thinking_verified"))
    mode = _norm_str(value.get("thinking_mode") or value.get("thinking_wire_mechanism"))
    numeric = any(isinstance(x, (int, float)) for x in (on_ok, off_ok))
    if not (verified or numeric or mode):
        return {
            "supported": False,
            "thinking_level": _norm_str(getattr(cfg, "thinking_level", "") or ""),
            "changed": False,
            "override": False,
            "source": "capability evidence",
            "reason": "reasoning control support is not evidenced",
        }
    on_score = float(on_ok) if isinstance(on_ok, (int, float)) else (1.0 if verified else 0.0)
    off_score = float(off_ok) if isinstance(off_ok, (int, float)) else (1.0 if verified else 0.0)
    if failure_kind in ("format", "edit_format", "anchor_failure", "wrong_edit",
                        "syntax_error"):
        target = "off" if off_score >= on_score else "on"
    else:
        target = "on" if on_score >= off_score else "off"
    if target == "on" and on_score <= 0.0 and off_score > 0.0:
        target = "off"
    if target == "off" and off_score <= 0.0 and on_score > 0.0:
        target = "on"
    if cfg is not None:
        if bool(getattr(cfg, "disable_thinking", False)):
            current = "off"
        else:
            current = _norm_str(getattr(cfg, "thinking_level", "") or "") or "default"
    else:
        current = "default"
    return {
        "supported": True,
        "thinking_level": target,
        "disable_thinking": target == "off",
        "previous": current,
        "changed": target != current,
        "override": False,
        "source": "capability evidence",
        "reason": (
            f"reasoning controls are supported ({mode or 'verified'}); "
            f"failure_kind={failure_kind or 'general'} -> {target}"
        ),
    }


def _coerce_edit_capability(capability: Any) -> dict:
    if not isinstance(capability, dict):
        return {}
    try:
        from .edits.reliability import EditMethodStats
    except Exception:  # pragma: no cover - defensive
        return {}
    out: dict = {}
    for name, raw in capability.items():
        if isinstance(raw, EditMethodStats):
            out[name] = raw
        elif isinstance(raw, dict):
            fields = (
                "attempts", "verified_solves", "format_failures",
                "anchor_failures", "wrong_edits", "interventions",
                "elapsed_seconds", "repeat_rates",
            )
            kwargs = {}
            for field in fields:
                if field in raw:
                    if field == "repeat_rates":
                        kwargs[field] = tuple(raw[field] or ())
                    else:
                        kwargs[field] = raw[field]
            try:
                out[name] = EditMethodStats(**kwargs)
            except Exception:
                continue
    return out


def select_edit_method_adaptive(
    capability: Any = None,
    *,
    task_kind: str = "general",
    baseline: str = "search_replace",
    cfg: Any = None,
    overrides: dict | None = None,
    min_attempts: int = 3,
    repeatable: bool = True,
    other_tiers: dict | None = None,
    require_other_tier_clear: bool = False,
):
    """Reuse WP-9623 ``select_edit_method`` with manual-override precedence."""
    from .edits.reliability import MethodDecision, select_edit_method
    ov = resolve_adaptive_overrides(cfg, overrides)
    override = _norm_str(
        ov.get("edit_method") or ov.get("edit_style") or "")
    if override:
        style_map = {"anchor": "exact_anchor", "quote": "search_replace"}
        method = style_map.get(override.lower(), override)
        return MethodDecision(
            method, baseline, False,
            f"manual override pins edit method to {method}", False)
    stats = _coerce_edit_capability(capability)
    coerced_tiers = None
    if isinstance(other_tiers, dict):
        coerced_tiers = {
            tier: _coerce_edit_capability(tier_stats)
            for tier, tier_stats in other_tiers.items()
        }
    if baseline not in ("mechanical", "symbol", "exact_anchor",
                       "search_replace"):
        baseline = "search_replace"
    return select_edit_method(
        stats, task_kind=task_kind, baseline=baseline,
        min_attempts=min_attempts, repeatable=repeatable,
        other_tiers=coerced_tiers,
        require_other_tier_clear=require_other_tier_clear,
    )


# ---------------------------------------------------------------------------
# Focused -> failure -> expand/edit/reasoning -> offer/clarify session
# ---------------------------------------------------------------------------

class AdaptiveContextSession:
    """Stateful focused-start adaptive controller (opt-in, pure local).

    The session starts with a focused evidence subset, expands only evidence
    relevant to an observed failure, adapts supported reasoning / edit method
    via WP-9623 selections, then offers a stronger authorized local profile or
    asks for clarification.  It never mutates cfg, never switches models, never
    contacts a hosted endpoint and never starts paid probes.
    """

    def __init__(
        self,
        cfg: Any = None,
        *,
        task: str = "",
        info: dict | None = None,
        hardware: Any = None,
        profile: dict | None = None,
        evidence: list[dict] | None = None,
        workspace_revision: Any = None,
        overrides: dict | None = None,
        capabilities: dict | None = None,
        edit_capability: Any = None,
    ) -> None:
        self.cfg = cfg
        self.task = str(task or "")
        self.info = info if isinstance(info, dict) else {}
        self.hardware = hardware
        self.profile = profile if isinstance(profile, dict) else None
        self.overrides = resolve_adaptive_overrides(cfg, overrides)
        self.capabilities = capabilities
        self.edit_capability = edit_capability
        self.workspace_revision = workspace_revision
        self.profile_key = compute_profile_key(
            cfg, info=self.info, hardware=hardware, overrides=self.overrides)
        self.profile_validation = (
            validate_profile_key(self.profile, cfg, info=self.info,
                                 hardware=hardware, overrides=self.overrides)
            if self.profile is not None else {
                "valid": False, "invalidated": True, "changed": [],
                "reason": "no saved profile", "overridden": [],
            }
        )
        self.evidence_pool: list[dict] = [
            dict(e) for e in (evidence or []) if isinstance(e, dict)
        ]
        self.expanded_sources: set[str] = set()
        self.expanded_targets: list[str] = []
        self.focused = True
        self.phase = "focused"
        self.failure_count = 0
        self.repair_attempts = 0
        self.elapsed_seconds = 0.0
        self.seen_evidence: dict = {}
        self.last_diagnostics: dict = {}
        self.history: list[dict] = []
        self.compactions = 0
        self.cache_reuse: dict = {}

    # -- evidence / context ------------------------------------------------
    def add_evidence(self, candidates: list[dict] | None) -> int:
        added = 0
        for cand in (candidates or ()):
            if isinstance(cand, dict):
                self.evidence_pool.append(dict(cand))
                added += 1
        return added

    def _relevant_initial_sources(self) -> set[str]:
        ranked = rank_evidence_for_task(self.task, self.evidence_pool)
        keep: set[str] = set()
        limit = int(getattr(self.cfg, "adaptive_focus_evidence", 2) or 2)
        for cand in ranked:
            if not isinstance(cand, dict):
                continue
            if cand.get("pinned") or float(cand.get("relevance") or 0) > 0:
                source = _norm_str(cand.get("source") or cand.get("path"))
                if source:
                    keep.add(source)
            if len(keep) >= max(1, limit):
                break
        return keep

    def _active_evidence(self) -> list[dict]:
        if not self.evidence_pool:
            return []
        if self.focused:
            return self.evidence_pool
        allowed = set(self.expanded_sources)
        if not allowed:
            allowed = self._relevant_initial_sources()
        return [
            cand for cand in self.evidence_pool
            if _norm_str(cand.get("source") or cand.get("path")) in allowed
        ]

    def assemble(
        self,
        messages: list[dict] | None = None,
        *,
        tools: Any = None,
        context_window: int | None = None,
        conversation_tokens: int | None = None,
        generation_reserve: int | None = None,
        tool_result_reserve: int | None = None,
        measured_tokens: dict | None = None,
        current_content_shas: dict | None = None,
        current_workspace_revision: Any = None,
        token_estimator: Any = None,
        compactions: int | None = None,
        cache_reuse: dict | None = None,
        **_extra: Any,
    ) -> dict:
        seen_snapshot = dict(self.seen_evidence)
        diag = assemble_adaptive_context(
            messages,
            context_window=context_window,
            cfg=self.cfg,
            task=self.task,
            tools=tools,
            evidence=self._active_evidence(),
            seen=seen_snapshot,
            current_content_shas=current_content_shas,
            current_workspace_revision=(
                current_workspace_revision
                if current_workspace_revision is not None
                else self.workspace_revision),
            conversation_tokens=conversation_tokens,
            generation_reserve=generation_reserve,
            tool_result_reserve=tool_result_reserve,
            measured_tokens=measured_tokens,
            compactions=(self.compactions if compactions is None else compactions),
            cache_reuse=cache_reuse if cache_reuse is not None else self.cache_reuse,
            requirements=list(getattr(self.cfg, "_adaptive_requirements", ()) or ()),
            focused=self.focused,
            token_estimator=token_estimator,
        )
        diag["phase"] = self.phase
        diag["profile_key"] = self.profile_key
        diag["profile_validation"] = self.profile_validation
        diag["overrides"] = sorted(self.overrides)
        diag["focused"] = self.focused
        diag["auto_paid_probes"] = False
        # Remember included evidence identities so later turns can detect
        # repeated evidence; only fresh included items are recorded.
        for item in diag["evidence"]["included"]:
            source = _norm_str(item.get("source") or item.get("path"))
            item_path = _norm_str(item.get("path") or item.get("source"))
            target_loc = (_norm_evidence_location(item_path)
                          or _norm_evidence_location(source))
            sha = _norm_str(item.get("content_sha"))
            if not sha:
                # derive from pool text if available (match normalized path or
                # source so source != path still resolves consistently).
                for cand in self._active_evidence():
                    cand_loc = (_norm_evidence_location(cand.get("path"))
                                or _norm_evidence_location(cand.get("source")))
                    if cand_loc == target_loc:
                        text = _evidence_text(cand)
                        sha = _norm_str(cand.get("content_sha")) or (
                            _sha256_text(text) if text else "")
                        break
            if self.focused:
                self.expanded_sources.add(source)
            key = _evidence_identity(item_path, source, sha)
            self.seen_evidence[key] = {"source": source, "sha": sha}
        self.last_diagnostics = diag
        return diag

    # -- adaptation --------------------------------------------------------
    def observe_compaction(self, result: Any = None) -> int:
        if result is None or getattr(result, "compacted", False):
            self.compactions += 1
        return self.compactions

    def _targets_from(self, targets: Any, detail: str) -> list[str]:
        found: list[str] = []
        for raw in (targets or ()):
            if isinstance(raw, str) and raw.strip():
                norm = raw.strip().replace("\\", "/").lstrip("./")
                if norm not in found:
                    found.append(norm)
        for text in (detail, self.task):
            for target in extract_targets(text):
                if target not in found:
                    found.append(target)
        return found

    def _expand_evidence(self, targets: list[str], failure_kind: str,
                         candidates: list[dict] | None) -> list[dict]:
        # Keep the initially relevant evidence set (computed BEFORE adding new
        # failure-time candidates), then add only candidates whose
        # source/path/text matches a failure target or error keyword.
        initial_sources = (self._relevant_initial_sources()
                           if not self.expanded_sources else set())
        if candidates:
            self.add_evidence(candidates)
        self.expanded_sources |= initial_sources
        targets_low = [t.lower() for t in targets] or [failure_kind.lower()]
        newly_added: list[dict] = []
        for cand in self.evidence_pool:
            source = _norm_str(cand.get("source") or cand.get("path"))
            if not source:
                continue
            source_low = source.replace("\\", "/").lower()
            text_low = _evidence_text(cand).lower()
            matched = any(
                t and (t in source_low or source_low.endswith("/" + t)
                       or t.endswith("/" + source_low) or t in text_low)
                for t in targets_low
            )
            if not matched and failure_kind:
                matched = failure_kind.lower() in text_low
            if matched and source not in self.expanded_sources:
                newly_added.append(dict(cand))
                if source not in self.expanded_targets:
                    self.expanded_targets.append(source)
                self.expanded_sources.add(source)
        return newly_added

    def observe_failure(
        self,
        kind: str = "failure",
        detail: str = "",
        *,
        targets: list[str] | None = None,
        candidates: list[dict] | None = None,
        elapsed_seconds: float = 0.0,
        capability: Any = None,
        edit_capability: Any = None,
        profile_candidates: Any = None,
        current_model: str = "",
        overrides: dict | None = None,
    ) -> dict:
        """React to an observable failure with bounded local adaptation."""
        failure_kind = _norm_str(kind) or "failure"
        self.elapsed_seconds = max(self.elapsed_seconds, float(elapsed_seconds or 0.0))
        max_time = float(getattr(self.cfg, "max_task_seconds", 0) or 0) if self.cfg else 0.0
        if max_time > 0 and self.elapsed_seconds >= max_time:
            action = {
                "kind": "stop",
                "reason": "time_limit",
                "detail": (
                    f"{self.elapsed_seconds:.1f}s elapsed >= "
                    f"max_task_seconds={max_time:g}"),
                "repair_attempts": self.repair_attempts,
                "phase": self.phase,
            }
            self.history.append(action)
            return action
        max_repairs = int(getattr(self.cfg, "repair_rounds", 2) or 0) if self.cfg else 2
        if self.repair_attempts >= max_repairs:
            action = {
                "kind": "stop",
                "reason": "repair_limit",
                "detail": (
                    f"repair attempts {self.repair_attempts} >= "
                    f"repair_rounds={max_repairs}"),
                "repair_attempts": self.repair_attempts,
                "phase": self.phase,
            }
            self.history.append(action)
            return action

        if capability is not None:
            self.capabilities = capability
        if edit_capability is not None:
            self.edit_capability = edit_capability
        if isinstance(overrides, dict):
            self.overrides = resolve_adaptive_overrides(
                self.cfg, {**self.overrides, **overrides})
        self.repair_attempts += 1
        self.failure_count += 1
        failure_targets = self._targets_from(targets, detail)

        if self.phase == "focused":
            expanded = self._expand_evidence(failure_targets, failure_kind,
                                             candidates)
            self.focused = False
            self.phase = "expanded"
            merged_ov = resolve_adaptive_overrides(self.cfg, self.overrides)
            prof = task_profile(self.task)
            baseline = _norm_str(
                merged_ov.get("baseline_edit_method")
                or (getattr(self.cfg, "edit_method", "") if self.cfg else "")
                or "search_replace") or "search_replace"
            if baseline not in ("mechanical", "symbol", "exact_anchor",
                                "search_replace"):
                baseline = "search_replace"
            task_kind = (
                "mechanical" if failure_kind in ("mechanical", "mechanical_rename")
                else prof["kind"])
            edit_decision = select_edit_method_adaptive(
                self.edit_capability,
                task_kind=task_kind,
                baseline=baseline,
                cfg=self.cfg,
                overrides=merged_ov,
            )
            reasoning = choose_reasoning_setting(
                self.capabilities,
                cfg=self.cfg,
                overrides=merged_ov,
                failure_kind=failure_kind,
            )
            action = {
                "kind": "adapt_local",
                "phase": self.phase,
                "failure": failure_kind,
                "targets": failure_targets,
                "expanded": bool(expanded),
                "expanded_evidence": [
                    {"source": _norm_str(c.get("source") or c.get("path")),
                     "tokens": _normalize_evidence(c)["tokens"]}
                    for c in expanded
                ],
                "active_sources": sorted(self.expanded_sources),
                "edit_method": {
                    "method": edit_decision.method,
                    "baseline": edit_decision.baseline,
                    "promoted": bool(edit_decision.promoted),
                    "measured": bool(edit_decision.measured),
                    "reason": edit_decision.reason,
                },
                "reasoning": reasoning,
                "actions": ["expand_relevant_evidence",
                            "adjust_reasoning_or_edit_method"],
                "repair_attempts": self.repair_attempts,
                "manual_overrides": sorted(self.overrides),
                "auto_paid_probes": False,
            }
            self.history.append(action)
            return action

        # Already adapted locally: offer a stronger authorized local profile
        # or ask for clarification; never switch silently.
        model = _norm_str(current_model or (
            getattr(self.cfg, "model", "") if self.cfg else ""))
        cands = profile_candidates
        if cands is None and self.cfg is not None:
            cands = getattr(self.cfg, "adaptive_profile_candidates", None)
            if cands is None:
                cands = getattr(self.cfg, "profiles", None)
        offer = offer_stronger_profile(
            self.cfg, current_model=model, candidates=cands,
            overrides=self.overrides,
        )
        if offer.get("available"):
            action = {
                "kind": "offer_stronger_profile",
                "phase": self.phase,
                "profile": offer["profile"],
                "requires_acceptance": True,
                "rejected": offer.get("rejected") or [],
                "reason": offer.get("reason") or "",
                "repair_attempts": self.repair_attempts,
                "auto_paid_probes": False,
            }
        else:
            fixed, fixed_name = fixed_model_name(self.cfg, self.overrides)
            action = {
                "kind": "clarification",
                "phase": self.phase,
                "question": (
                    "The focused evidence and local reasoning/edit-method "
                    "adjustments did not resolve the failure. Should a "
                    "stronger local profile be configured, or can the task "
                    "be narrowed/clarified? No hosted model will be used "
                    "without explicit consent."
                ),
                "fixed_model": fixed,
                "fixed_model_name": fixed_name if fixed else "",
                "rejected": offer.get("rejected") or [],
                "reason": offer.get("reason") or "",
                "repair_attempts": self.repair_attempts,
                "auto_paid_probes": False,
            }
        self.history.append(action)
        return action


# ---------------------------------------------------------------------------
# Minimal opt-in loop hooks (both two_phase and interleaved)
# ---------------------------------------------------------------------------

def is_adaptive_enabled(cfg: Any) -> bool:
    """The new behaviour is opt-in; absent config keeps historical defaults."""
    return bool(getattr(cfg, "adaptive_context", False))


def note_loop_context(
    agent: Any,
    messages: list[dict] | None,
    *,
    phase: str,
    task: str = "",
    tools: Any = None,
    evidence: list[dict] | None = None,
    cfg: Any = None,
    compactions: int | None = None,
    cache_reuse: dict | None = None,
) -> dict:
    """Record occupancy diagnostics for an opt-in two_phase/interleaved turn.

    Does not mutate messages or tool schemas and never raises.  When
    ``cfg.adaptive_context`` is false (the default) it is a pure no-op.
    """
    cfg = cfg if cfg is not None else getattr(agent, "cfg", agent)
    if not is_adaptive_enabled(cfg):
        return {}
    try:
        session = getattr(agent, "_adaptive_session", None)
        task_text = task or _norm_str(getattr(agent, "_gather_task", ""))
        if not isinstance(session, AdaptiveContextSession) \
                or (task_text and session.task and task_text != session.task):
            session = AdaptiveContextSession(
                cfg, task=task_text,
                evidence=evidence,
                workspace_revision=getattr(agent, "_workspace_revision", None),
            )
            try:
                setattr(agent, "_adaptive_session", session)
            except Exception:
                pass
        elif evidence:
            session.add_evidence(evidence)
        reuse = cache_reuse
        if reuse is None:
            manager = getattr(agent, "context_manager", None) \
                or getattr(agent, "_context_manager", None)
            if manager is not None and hasattr(manager, "cache_metrics_snapshot"):
                reuse = manager.cache_metrics_snapshot()
        diag = session.assemble(
            messages, tools=tools,
            compactions=(compactions if compactions is not None
                         else getattr(agent, "fold_count", 0)),
            cache_reuse=reuse,
        )
        diag["loop"] = str(phase)
        try:
            setattr(agent, "_adaptive_diagnostics", diag)
        except Exception:
            pass
        emit = getattr(agent, "_emit", None)
        if callable(emit):
            try:
                emit("adaptive_context",
                     loop=str(phase),
                     occupancy=diag.get("occupancy"),
                     counts_mode=(diag.get("counts") or {}).get("mode"),
                     compactions=diag.get("compactions", 0))
            except Exception:
                pass
        return diag
    except Exception:
        return {}
