"""Skills: named procedures the model loads on demand.

    skills.catalog(root, cfg)          # 'SKILLS ...' block: names + one line
    skills.load(root, cfg, "add-a-test")  # full text (progressive disclosure)
    skills.select_skills(root, task)   # the <=2 best trigger matches for a task
    skills.save_skill(root, name=..., description=..., triggers=[...], body=...)
    skills.delete_skill(root, "my-skill")
    skills.draft_skill_with_llm(client, "Skill for Alpine.js dark-mode components")

A skill is a markdown file with frontmatter:

    ---
    name: add-a-test
    description: Add a focused test for a function that has none
    triggers: test, coverage, pytest
    tiers: tiny, small       # optional: only auto-select for these model tiers
    context: fork            # optional: run as a sub-agent (needs allow_subagents)
    ---
    1. `callers` the target ... (the procedure)

``tiers:`` (WP-5205) is optional capability-tier metadata: a list
(``tiers: [tiny, small]``) or comma-separated names from ``SKILL_TIERS``.
Automatic selection (``select_skills`` and the ``catalog`` block) skips a
skill whose tiers exclude the active model tier, so 4B-9B models receive
concise procedural guardrails while larger/hosted models skip redundant
scaffolding. A skill without ``tiers:`` applies to every tier, and an
explicit ``load`` always works regardless of tier.

Search order (first name wins): `<root>/.pedacito/skills/<name>/SKILL.md` or
`<root>/.pedacito/skills/<name>.md`, the same two layouts under
`<config dir>/skills/`, then the bundled library of nineteen starters. The
catalog costs a few dozen tokens; a skill's text enters the conversation only
when the model asks for it (or `select_skills` matches its triggers, capped at
two skills / 1,200 chars so a prompt never bloats). Skills are PROMPT TEXT:
Pedacito never executes anything a skill folder contains, and a skill cannot
widen the tools a run has.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from . import fileio, security
from .memory import _frontmatter

# WP-9802: `skill_overrides = [...]` is a profile-only manifest gate override
# persisted inside `[profiles.<name>]`. Register it with the config loader so
# loading/writing a config that carries a profile override preserves it and
# projects it onto `cfg.profiles[<name>]["skill_overrides"]`.
try:  # pragma: no cover - defensive import, config is always importable
    from .config import schema as _config_schema
    if "skill_overrides" not in _config_schema.PROFILE_EXTRA_FIELDS:
        _config_schema.PROFILE_EXTRA_FIELDS["skill_overrides"] = list
except Exception:
    pass

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
MAX_SKILL_CHARS = 3500
# Built-in body budget: crisp checklists only. Custom skills may use the full
# MAX_SKILL_CHARS, but a draft aims for the same concision.
MAX_BUILTIN_BODY_CHARS = 550
# select_skills injects at most this many skills, and at most this many
# characters of skill text in total -- the prompt-size contract.
MAX_SELECTED_SKILLS = 2
MAX_SELECTED_CHARS = 1200

# Capability tiers a skill's optional `tiers:` frontmatter may name (WP-5205).
# These are the config/profile preset tiers (config.endpoints.effective_tier),
# not the scorecard's stratified model classes.
SKILL_TIERS = ("tiny", "small", "medium", "large", "local-moe", "hosted")

# WP-9802 declarative resource/model gates.  The three bands are deliberately
# coarse and deterministic (matched to the public roadmap):
#   tier1  4B-9B / <=16K context  (compact procedural guardrails)
#   tier2  14B-35B / 32K-64K     (multi-file / migration / review skills)
#   tier3  large/frontier / >64K (campaign orchestration, architecture audits)
SKILL_MIN_TIERS = ("tier1", "tier2", "tier3")
SKILL_GATE_FIELDS = ("min_tier", "min_context_tokens", "min_vram_gb",
                     "min_tool_accuracy", "min_edit_fidelity")
TIER_LEVELS = {"tier1": 1, "tier2": 2, "tier3": 3}
SKILL_STATS_FILE = "skill_stats.json"
MAX_SKILL_STATS_ENTRIES = 256


@dataclass(frozen=True)
class SkillGateStatus:
    """Result of evaluating one skill's declarative gates (WP-9802).

    `state` is ``"active"``, ``"compact"`` or ``"gated"``.  A gated skill
    contributes ZERO prompt tokens to `catalog()` / `select_skills()` and its
    body is never injected.  `required` / `observed` are plain JSON-safe dicts
    so CLI/GUI/JSON surfaces can show the exact deterministic reason.
    """
    state: str
    variant: str | None
    reason: str
    required: dict
    observed: dict
    overridden: bool = False


@dataclass(frozen=True)
class SkillDoctorEntry:
    name: str
    scope: str
    tokens: int
    trigger_count: int
    last_triggered_at: str
    triggers: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class SkillDoctorReport:
    entries: tuple[SkillDoctorEntry, ...]
    total_tokens: int
    active_budget_tokens: int
    warnings: tuple[str, ...]


def _skill_stats_path(root: Path | None) -> Path:
    return (Path(root) if root is not None else Path.cwd()) / ".pedacito" / SKILL_STATS_FILE


def _safe_trigger_count(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def record_skill_triggers(root: Path | None, names: Sequence[str]) -> None:
    """Best-effort atomic trigger accounting; read-only workspaces are fine."""
    path = _skill_stats_path(root)
    try:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError, UnicodeDecodeError):
            data = {}
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        for name in dict.fromkeys(str(n).strip().lower() for n in names if n):
            row = data.get(name)
            if not isinstance(row, dict):
                row = {}
            row["trigger_count"] = _safe_trigger_count(
                row.get("trigger_count", 0)) + 1
            row["last_triggered_at"] = now
            data[name] = row
        if len(data) > MAX_SKILL_STATS_ENTRIES:
            ordered = sorted(
                data.items(),
                key=lambda item: (
                    str((item[1] if isinstance(item[1], dict) else {}).get(
                        "last_triggered_at") or ""),
                    _safe_trigger_count(
                        (item[1] if isinstance(item[1], dict) else {}).get(
                            "trigger_count", 0))),
                reverse=True)
            data = dict(ordered[:MAX_SKILL_STATS_ENTRIES])
        fileio.write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except (OSError, ValueError, TypeError):
        return


def skill_doctor(root: Path | None, cfg=None) -> SkillDoctorReport:
    """Report skill prompt cost, usage, trigger metadata, and likely bloat."""
    from .prompt_inspect import estimate_tokens
    path = _skill_stats_path(root)
    try:
        stats = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(stats, dict):
            stats = {}
    except (OSError, ValueError, UnicodeDecodeError):
        stats = {}
    entries: list[SkillDoctorEntry] = []
    for name, info in sorted(_scan(root, cfg).items()):
        body = str(info.get("body") or "").strip()
        header = f"## {name}\n{info.get('description', '')}\n"
        tokens = estimate_tokens(header + body)
        usage = stats.get(name, {})
        if not isinstance(usage, dict):
            usage = {}
        count = _safe_trigger_count(usage.get("trigger_count", 0))
        warnings = []
        if tokens > 600:
            warnings.append("high_token_cost (>600)")
        if not count:
            warnings.append("unused")
        triggers = tuple(str(t) for t in info.get("triggers") or ())
        if not triggers:
            warnings.append("no_triggers")
        source = str(info.get("source") or "")
        if source == "bundled":
            scope = "bundled"
        elif "packages" in Path(source).parts:
            scope = "package"
        else:
            scope = _scope_of(info, root)
        entries.append(SkillDoctorEntry(
            name=name, scope=scope, tokens=tokens, trigger_count=count,
            last_triggered_at=str(usage.get("last_triggered_at") or ""),
            triggers=triggers, warnings=tuple(warnings)))
    total = sum(row.tokens for row in entries)
    budget = max(0, int(getattr(cfg, "max_skill_tokens", MAX_SELECTED_CHARS // 4)
                         or MAX_SELECTED_CHARS // 4))
    report_warnings = tuple(
        f"{row.name}: {warning}" for row in entries for warning in row.warnings
        if warning == "high_token_cost (>600)")
    return SkillDoctorReport(tuple(entries), total, budget, report_warnings)


def _parse_tiers(raw) -> tuple[str, ...]:
    """Normalise `tiers:` frontmatter to known tier names, in written order.

    Accepts a bracketed list (``[tiny, small]``), a comma-separated string
    (``tiny, small``) or a single name. Unknown names are ignored (a newer
    skill must not break an older harness); an empty value means every tier.
    """
    text = str(raw or "").strip().strip("[]")
    out: list[str] = []
    for part in re.split(r"[,\s]+", text):
        name = part.strip().strip("\"'").lower()
        if name in SKILL_TIERS and name not in out:
            out.append(name)
    return tuple(out)


def _first_present(mapping: dict, *keys: str):
    """First non-None/non-empty value among frontmatter aliases."""
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _parse_int_value(raw, default: int = 0) -> int:
    """Lenient integer parser for manifest gates (``32768``, ``32K``, ``32k``)."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        return int(raw)
    text = str(raw).strip().strip("\"'")
    if not text or text.lower() in ("none", "null", "auto", "-"):
        return default
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmg])?", text, re.I)
    if not match:
        match2 = re.search(r"(\d+)", text)
        return int(match2.group(1)) if match2 else default
    try:
        value = float(match.group(1))
    except ValueError:
        return default
    mult = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}.get(
        (match.group(2) or "").lower(), 1)
    return int(value * mult)


def _parse_float_value(raw, default: float = 0.0) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip().strip("\"'")
    if not text or text.lower() in ("none", "null", "auto", "-"):
        return default
    percent = text.endswith("%")
    if percent:
        text = text[:-1].strip()
    try:
        value = float(text)
    except ValueError:
        match = re.search(r"-?\d+(?:\.\d+)?", text)
        if not match:
            return default
        value = float(match.group(0))
    return value / 100.0 if percent else value


def _ratio(value: float) -> float:
    """Normalise capability scores to 0..1 (accepts 80 as 80%)."""
    try:
        value = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if value > 1.0 and value <= 100.0:
        value = value / 100.0
    return round(max(0.0, min(1.0, value)), 4)


def _parse_min_tier(raw) -> str:
    text = str(raw or "").strip().strip("\"'").lower()
    if not text:
        return ""
    if text in SKILL_MIN_TIERS:
        return text
    match = re.search(r"([123])", text)
    if match and ("tier" in text or text.isdigit()):
        return f"tier{match.group(1)}"
    return ""


def _tier_level(tier) -> int:
    if isinstance(tier, int):
        return 1 if tier <= 1 else 2 if tier <= 2 else 3
    return TIER_LEVELS.get(str(tier or "").strip().lower(), 0)


def _extract_compact_variant(meta: dict, body: str) -> tuple[str, str]:
    """Split a skill body into (full_body, compact_body).

    Supports both ``compact_body: ...`` frontmatter and an in-body
    ``<!-- compact -->`` marker.  With the marker, everything before it is the
    full variant and everything after is compact; a paired
    ``<!-- /compact -->`` block is also understood and removed from full.
    """
    meta = meta if isinstance(meta, dict) else {}
    compact = str(meta.get("compact_body") or "").strip()
    full = str(body or "")
    open_match = re.search(r"<!--\s*compact\s*-->", full, re.I)
    if open_match:
        close_match = re.compile(
            r"<!--\s*/\s*compact\s*-->", re.I).search(
                full, open_match.end())
        if close_match:
            before = full[:open_match.start()].strip()
            inside = full[open_match.end():close_match.start()].strip()
            after = full[close_match.end():].strip()
            full = "\n\n".join(part for part in (before, after) if part)
            if not compact:
                compact = inside
        else:
            before = full[:open_match.start()].strip()
            after = full[open_match.end():].strip()
            if before and after:
                full = before
                if not compact:
                    compact = after
            elif after:
                full = after
                if not compact:
                    compact = after
    return full.strip(), compact.strip()


def _parse_gate_fields(meta: dict, body: str) -> dict:
    """Parse declarative WP-9802 gate/variant metadata from frontmatter/body."""
    meta = meta if isinstance(meta, dict) else {}
    full_body, compact_body = _extract_compact_variant(meta, body)
    min_tier = _parse_min_tier(
        _first_present(meta, "min_tier", "gate_tier", "tier_min"))
    min_context = _parse_int_value(
        _first_present(meta, "min_context_tokens", "min_context"), 0)
    min_vram = _parse_float_value(
        _first_present(meta, "min_vram_gb", "min_vram"), 0.0)
    min_tool = _ratio(_parse_float_value(
        _first_present(meta, "min_tool_accuracy", "min_tool_choice",
                       "min_tool_accuracy_score"), 0.0))
    min_edit = _ratio(_parse_float_value(
        _first_present(meta, "min_edit_fidelity", "min_edit_format",
                       "min_edit_score"), 0.0))
    gate_reason = str(_first_present(meta, "gate_reason", "reason") or "")
    gate_reason = gate_reason.strip().strip("\"'")
    return {
        "body": full_body,
        "compact_body": compact_body,
        "min_tier": min_tier,
        "min_context_tokens": max(0, int(min_context or 0)),
        "min_vram_gb": max(0.0, float(min_vram or 0.0)),
        "min_tool_accuracy": max(0.0, float(min_tool or 0.0)),
        "min_edit_fidelity": max(0.0, float(min_edit or 0.0)),
        "gate_reason": gate_reason,
    }


def _tier_of(cfg) -> str:
    """The active model tier for skill filtering ('' when none is set).

    Resolved through the config package at call time so monkeypatched
    collaborators keep working; a plain namespace with `tier`/`active_tier`
    also works (tests, the GUI)."""
    if cfg is None:
        return ""
    try:
        from .config import endpoints as _endpoints
        return str(_endpoints.effective_tier(cfg) or "").strip().lower()
    except Exception:
        return str(getattr(cfg, "active_tier", "")
                   or getattr(cfg, "tier", "") or "").strip().lower()


def _applies_to_tier(info: dict, tier: str) -> bool:
    """A skill with no `tiers:` applies everywhere; an unknown/empty active
    tier keeps every skill (backwards compatibility)."""
    tiers = info.get("tiers") or ()
    return not tiers or not tier or tier in tiers

def _safe_get(obj, key: str, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _safe_int(value, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return int(value)
        return int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if isinstance(value, bool):
            return float(value)
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _sources_of(cfg) -> dict:
    sources = _safe_get(cfg, "sources", None)
    return sources if isinstance(sources, dict) else {}


_DEFAULT_PLACEHOLDER_MODEL = "google/gemma-3-27b"
_DEFAULT_BASE_URL = "http://localhost:1234/v1"


def _is_unconfigured_cfg(cfg, card=None, resources=None) -> bool:
    """True for a bare Config()/None with no profile, hardware or card.

    Preserves backwards compatibility: with no active profile or hardware
    hints the old library is fully available (treated as unconstrained/Tier 3)
    instead of silently hiding skills from existing callers.
    """
    if isinstance(resources, dict) and any(
            k in resources for k in ("tier", "context_tokens", "vram_gb",
                                     "params_b", "tool_accuracy",
                                     "edit_fidelity", "compact")):
        return False
    if cfg is None:
        return True
    if isinstance(card, dict) and card:
        return False
    if isinstance(_safe_get(cfg, "_card", None), dict):
        return False
    if _safe_get(cfg, "active_profile", "") or _safe_get(cfg, "profile", "")             or _safe_get(cfg, "profile_request", ""):
        return False
    if _safe_get(cfg, "active_tier", "") or _safe_get(cfg, "tier", ""):
        return False
    if _safe_float(_safe_get(cfg, "model_params_b", 0)) > 0 \
            or _safe_float(_safe_get(cfg, "model_active_params_b", 0)) > 0:
        return False
    profiles = _safe_get(cfg, "profiles", None)
    if isinstance(profiles, dict) and profiles:
        return False
    if _safe_float(_safe_get(cfg, "vram_gb", 0)) > 0:
        return False
    model = str(_safe_get(cfg, "model", "") or "").strip()
    if model and model != _DEFAULT_PLACEHOLDER_MODEL:
        return False
    context = _safe_int(_safe_get(cfg, "context_tokens", 0), 0)
    if context not in (0, 8192):
        return False
    base_url = str(_safe_get(cfg, "base_url", "") or "").strip()
    if base_url and base_url != _DEFAULT_BASE_URL:
        return False
    sources = _sources_of(cfg)
    for key in ("model", "base_url", "vram_gb", "context_tokens",
                "active_profile", "active_tier"):
        src = str(sources.get(key, "default") or "default")
        if src != "default" and not src.startswith("profile "):
            return False
    return True


def _parse_name_hints(text: str) -> tuple[float, int]:
    """Extract `4b`/`35B` params and `8k`/`128k` context hints from names."""
    low = str(text or "").lower()
    params = 0.0
    ctx = 0
    match = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*b(?![a-z0-9])", low)
    if match:
        try:
            params = float(match.group(1))
        except ValueError:
            params = 0.0
    match = re.search(r"(?<![\d.])(\d+)\s*k(?![a-z0-9])", low)
    if match:
        try:
            ctx = int(match.group(1)) * 1024
        except ValueError:
            ctx = 0
    return params, ctx


def _card_context(card) -> int:
    if not isinstance(card, dict):
        return 0
    choices = card.get("choices") if isinstance(card.get("choices"), dict) else {}
    measured = card.get("measured") if isinstance(card.get("measured"), dict) else {}
    for value in (choices.get("context_tokens"), card.get("context_tokens"),
                  card.get("context_window"), measured.get("context_tokens"),
                  measured.get("context_length"),
                  card.get("context_length")):
        val = _safe_int(value, 0)
        if val > 0:
            return val
    return 0


def _card_metric(card, names: Sequence[str]) -> float:
    if not isinstance(card, dict):
        return 0.0
    containers = [card,
                  card.get("measured") if isinstance(card.get("measured"), dict)
                  else {},
                  card.get("choices") if isinstance(card.get("choices"), dict)
                  else {}]
    for container in containers:
        for name in names:
            if name in container and container.get(name) not in (None, ""):
                val = _safe_float(container.get(name), 0.0)
                if val > 0:
                    return _ratio(val)
    return 0.0


def _card_params(card) -> float:
    if not isinstance(card, dict):
        return 0.0
    measured = card.get("measured") if isinstance(card.get("measured"), dict) else {}
    for value in (measured.get("inferred_params_b"),
                  measured.get("params_b"),
                  measured.get("model_params_b"),
                  card.get("inferred_params_b"),
                  card.get("params_b"), card.get("model_params_b")):
        val = _safe_float(value, 0.0)
        if val > 0:
            return val
    return 0.0


def _resolve_skill_card(cfg, card=None):
    if isinstance(card, dict):
        return card
    if card is not None and hasattr(card, "__dict__"):
        return vars(card)
    if cfg is None:
        return None
    attached = _safe_get(cfg, "_card", None)
    if isinstance(attached, dict):
        return attached
    try:
        from . import modelcard
        loaded = modelcard.load(cfg)
        return loaded if isinstance(loaded, dict) else None
    except Exception:
        return None


def _is_hosted_cfg(cfg) -> bool:
    if cfg is None:
        return False
    try:
        from .config import endpoints as _endpoints
        if _endpoints.is_hosted(cfg):
            return True
    except Exception:
        pass
    if bool(_safe_get(cfg, "_hosted_server", False)):
        return True
    tier = str(_safe_get(cfg, "active_tier", "")
               or _safe_get(cfg, "tier", "") or "").strip().lower()
    if tier == "hosted":
        return True
    base = str(_safe_get(cfg, "base_url", "") or "").strip()
    if base and base != _DEFAULT_BASE_URL:
        try:
            from .config import endpoints as _endpoints
            if not _endpoints._endpoint_is_local(
                    base, str(_safe_get(cfg, "provider", "") or "")):
                return True
        except Exception:
            pass
    return False


def _observed_gate_resources(cfg, *, card=None, resources=None) -> dict:
    """Deterministic observed capability/resource snapshot for skill gates."""
    res = resources if isinstance(resources, dict) else {}
    card = _resolve_skill_card(cfg, card)
    sources = _sources_of(cfg)
    profile = str(res.get("profile")
                  or _safe_get(cfg, "active_profile", "")
                  or _safe_get(cfg, "profile", "")
                  or _safe_get(cfg, "profile_request", "") or "").strip()
    model = str(res.get("model") or _safe_get(cfg, "model", "") or "").strip()
    unconfigured = _is_unconfigured_cfg(cfg, card=card, resources=res)

    profile_params, profile_ctx = _parse_name_hints(profile)
    model_hint = "" if model.strip() == _DEFAULT_PLACEHOLDER_MODEL else model
    model_params, model_ctx = _parse_name_hints(model_hint)
    # Explicit synthetic profile names (local-4b-8k / frontier-128k) carry
    # the intended tier hints, even when the profile omitted a model id and
    # Config still holds its placeholder default.
    name_params = profile_params if profile_params > 0 else model_params
    name_ctx = profile_ctx if profile_ctx > 0 else model_ctx

    # --- parameters (billions) -------------------------------------------
    params = 0.0
    for key in ("params_b", "model_params_b", "total_params_b"):
        val = _safe_float(res.get(key), 0.0)
        if val > 0:
            params = val
            break
    if params <= 0:
        params = _safe_float(_safe_get(cfg, "model_params_b", 0.0), 0.0)
    if params <= 0:
        params = _card_params(card)
    if params <= 0:
        params = name_params

    # --- effective context window ---------------------------------------
    ctx = 0
    for key in ("context_tokens", "context_window", "effective_context_tokens"):
        val = _safe_int(res.get(key), 0)
        if val > 0:
            ctx = val
            break
    if ctx <= 0:
        card_ctx = _card_context(card)
        cfg_ctx = _safe_int(_safe_get(cfg, "context_tokens", 0), 0)
        ctx_src = str(sources.get("context_tokens", "default") or "default")
        explicit_ctx = ("explicit" in ctx_src
                        or (ctx_src.startswith(("env ", "--"))
                            and not ctx_src.startswith("--config ")))
        hint_ctx = name_ctx
        if card_ctx > 0 and (not cfg_ctx or not explicit_ctx):
            ctx = card_ctx
        elif cfg_ctx > 0 and explicit_ctx:
            ctx = cfg_ctx
        elif hint_ctx > 0 and (cfg_ctx <= 0 or not explicit_ctx):
            ctx = max(cfg_ctx, hint_ctx)
        elif cfg_ctx > 0:
            ctx = cfg_ctx
        else:
            ctx = hint_ctx

    # --- VRAM ------------------------------------------------------------
    vram = 0.0
    for key in ("vram_gb", "gpu_vram_gb"):
        val = _safe_float(res.get(key), 0.0)
        if val > 0:
            vram = val
            break
    if vram <= 0:
        vram = _safe_float(_safe_get(cfg, "vram_gb", 0.0), 0.0)

    # --- calibrated capability metrics (when available) ------------------
    tool = 0.0
    for key in ("tool_accuracy", "tool_choice"):
        if key in res and res.get(key) not in (None, ""):
            tool = _ratio(_safe_float(res.get(key), 0.0))
            break
    if tool <= 0:
        tool = _card_metric(card, ("tool_accuracy", "tool_choice",
                                   "tool_acc", "tool_accuracy_score"))
    if tool <= 0:
        for container in (_safe_get(cfg, "capability_overrides", None),
                          _safe_get(cfg, "calibration_overrides", None),
                          _safe_get(cfg, "_manual_overrides", None)):
            if not isinstance(container, dict):
                continue
            for key in ("tool_accuracy", "tool_choice"):
                if key in container:
                    tool = _ratio(_safe_float(container.get(key), 0.0))
                    break
            if tool > 0:
                break
    if tool <= 0:
        tool = _ratio(_safe_float(_safe_get(cfg, "tool_accuracy", 0.0), 0.0))

    edit = 0.0
    for key in ("edit_fidelity", "edit_format"):
        if key in res and res.get(key) not in (None, ""):
            edit = _ratio(_safe_float(res.get(key), 0.0))
            break
    if edit <= 0:
        edit = _card_metric(card, ("edit_fidelity", "edit_format",
                                   "edit_accuracy", "edit_score"))
    if edit <= 0:
        for container in (_safe_get(cfg, "capability_overrides", None),
                          _safe_get(cfg, "calibration_overrides", None),
                          _safe_get(cfg, "_manual_overrides", None)):
            if not isinstance(container, dict):
                continue
            for key in ("edit_fidelity", "edit_format"):
                if key in container:
                    edit = _ratio(_safe_float(container.get(key), 0.0))
                    break
            if edit > 0:
                break
    if edit <= 0:
        edit = _ratio(_safe_float(_safe_get(cfg, "edit_fidelity", 0.0), 0.0))

    if unconfigured:
        # No profile/hardware evidence: keep the historical unconstrained
        # library fully available (Tier 3, wide-enough effective window).
        ctx = max(ctx, 131072)
    hosted = bool(res.get("hosted")) if "hosted" in res else _is_hosted_cfg(cfg)
    explicit_tier = _parse_min_tier(res.get("tier")
                                    or res.get("observed_tier"))
    if explicit_tier:
        level = _tier_level(explicit_tier)
    elif unconfigured:
        # Backwards compatible: no profile/resource evidence -> unconstrained.
        level = 3
    else:
        candidates = []
        if params > 0:
            candidates.append(1 if params <= 9 else 2 if params <= 35 else 3)
        if ctx > 0:
            candidates.append(1 if ctx <= 16384 else
                              2 if ctx <= 65536 else 3)
        legacy = str(_safe_get(cfg, "active_tier", "")
                     or _safe_get(cfg, "tier", "") or "").strip().lower()
        if not legacy:
            try:
                body = ((_safe_get(cfg, "profiles", None) or {})
                        .get(profile) if profile else None)
                if isinstance(body, dict):
                    legacy = str(body.get("tier") or "").strip().lower()
            except Exception:
                pass
        if legacy in ("tiny", "small") and params <= 0:
            candidates.append(1)
        elif legacy == "medium" and params <= 0:
            candidates.append(2)
        elif legacy in ("large", "local-moe", "hosted") and params <= 0:
            candidates.append(3)
        if hosted:
            level = 3
        elif candidates:
            level = max(candidates)
        elif "frontier" in f"{profile} {model}".lower():
            level = 3
        else:
            level = 1
    level = max(1, min(3, int(level or 1)))
    return {
        "tier": f"tier{level}",
        "tier_level": level,
        "context_tokens": int(max(0, ctx)),
        "vram_gb": _clean_number(vram),
        "tool_accuracy": round(tool, 4),
        "edit_fidelity": round(edit, 4),
        "params_b": _clean_number(params),
        "model": model,
        "profile": profile,
        "hosted": bool(hosted),
    }


def _clean_number(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0
    return int(num) if num.is_integer() else round(num, 2)


def _skill_gate_value(skill, key: str, default=None):
    if isinstance(skill, str):
        meta = BUILTIN_SKILL_META.get(skill.strip().lower())
        if key == "name":
            return skill.strip().lower()
        if isinstance(meta, dict) and key in meta:
            return meta.get(key)
        return default
    if not isinstance(skill, dict):
        value = getattr(skill, key, None)
        if value not in (None, ""):
            return value
        meta = getattr(skill, "meta", None)
        if isinstance(meta, dict) and meta.get(key) not in (None, ""):
            return meta.get(key)
        return default
    value = skill.get(key)
    if value not in (None, ""):
        return value
    meta = skill.get("meta")
    if isinstance(meta, dict) and meta.get(key) not in (None, ""):
        return meta.get(key)
    return default


def _skill_requirements_and_variant(skill) -> tuple[dict, str, str]:
    min_tier = _parse_min_tier(_skill_gate_value(skill, "min_tier", ""))
    min_ctx = _parse_int_value(_skill_gate_value(
        skill, "min_context_tokens", 0), 0)
    min_vram = _parse_float_value(_skill_gate_value(
        skill, "min_vram_gb", 0.0), 0.0)
    min_tool = _ratio(_parse_float_value(_skill_gate_value(
        skill, "min_tool_accuracy", 0.0), 0.0))
    min_edit = _ratio(_parse_float_value(_skill_gate_value(
        skill, "min_edit_fidelity", 0.0), 0.0))
    required: dict = {}
    if min_tier:
        required["min_tier"] = min_tier
    if min_ctx > 0:
        required["min_context_tokens"] = min_ctx
    if min_vram > 0:
        required["min_vram_gb"] = _clean_number(min_vram)
    if min_tool > 0:
        required["min_tool_accuracy"] = round(min_tool, 4)
    if min_edit > 0:
        required["min_edit_fidelity"] = round(min_edit, 4)
    gate_reason = str(_skill_gate_value(skill, "gate_reason", "") or "").strip()
    compact_body = str(_skill_gate_value(skill, "compact_body", "") or "").strip()
    body = str(_skill_gate_value(skill, "body", "") or "")
    if not compact_body and "<!--" in body:
        _full, compact_body = _extract_compact_variant({}, body)
    return required, gate_reason, compact_body


def _format_context_tokens(tokens: int) -> str:
    if tokens >= 1024 and tokens % 1024 == 0:
        return f"{tokens // 1024}K"
    if tokens >= 1024:
        return f"{round(tokens / 1024)}K"
    return str(int(tokens))


def _format_gate_reason(required: dict, observed: dict) -> str:
    parts: list[str] = []
    req_ctx = _safe_int(required.get("min_context_tokens"), 0)
    obs_ctx = _safe_int(observed.get("context_tokens"), 0)
    if req_ctx > 0 and obs_ctx < req_ctx:
        parts.append(f">={_format_context_tokens(req_ctx)} ctx")
    req_tier = str(required.get("min_tier") or "")
    req_level = _tier_level(req_tier)
    obs_level = _safe_int(observed.get("tier_level"), 0)
    if req_level > 0 and obs_level < req_level:
        parts.append(f"Tier {req_level}")
    req_vram = _safe_float(required.get("min_vram_gb"), 0.0)
    obs_vram = _safe_float(observed.get("vram_gb"), 0.0)
    if req_vram > 0 and obs_vram + 1e-9 < req_vram:
        parts.append(f">={_clean_number(req_vram)}GB VRAM")
    req_tool = _safe_float(required.get("min_tool_accuracy"), 0.0)
    obs_tool = _safe_float(observed.get("tool_accuracy"), 0.0)
    if req_tool > 0 and obs_tool + 1e-9 < req_tool:
        parts.append(f"tool accuracy >={req_tool:.2f}")
    req_edit = _safe_float(required.get("min_edit_fidelity"), 0.0)
    obs_edit = _safe_float(observed.get("edit_fidelity"), 0.0)
    if req_edit > 0 and obs_edit + 1e-9 < req_edit:
        parts.append(f"edit fidelity >={req_edit:.2f}")
    return ("requires " + " / ".join(parts)) if parts else ""


def _override_names(value, profile_name: str = "") -> set[str]:
    """Normalise an override container (list/set/tuple/dict/str) to names."""
    out: set[str] = set()
    if value is None:
        return out
    def _add(name):
        norm = str(name or "").strip().lower()
        if norm:
            out.add(norm)
    if isinstance(value, dict):
        if "skill_overrides" in value:
            return _override_names(value.get("skill_overrides"), profile_name)
        if profile_name and profile_name in value \
                and isinstance(value.get(profile_name),
                               (list, tuple, set, dict)):
            return _override_names(value.get(profile_name), "")
        for key, enabled in value.items():
            if isinstance(enabled, (list, tuple, set, dict)):
                if len(value) == 1:
                    return _override_names(enabled, "")
                continue
            if isinstance(enabled, str):
                if enabled.strip().lower() in ("1", "true", "yes", "on",
                                               "enabled"):
                    _add(key)
                continue
            if enabled:
                _add(key)
        return out
    if isinstance(value, str):
        parts = re.split(r"[,\s]+", value) if "," in value else [value]
        for part in parts:
            _add(part)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        for name in value:
            if isinstance(name, (list, tuple, set, frozenset)):
                out.update(_override_names(name, ""))
            else:
                _add(name)
    return out


def _compact_requested(cfg, resources, observed: dict) -> bool:
    res = resources if isinstance(resources, dict) else {}
    if "compact" in res:
        try:
            return bool(res.get("compact"))
        except Exception:
            return True
    if _tier_level(observed.get("tier")) == 1:
        return True
    for attr in ("compact_skills", "use_compact_skills",
                 "prefer_compact_skills", "compact_skill_variants"):
        value = _safe_get(cfg, attr, None)
        if value is True:
            return True
    return False


def _compact_disabled(cfg) -> bool:
    for attr in ("compact_skills", "use_compact_skills",
                 "prefer_compact_skills", "compact_skill_variants"):
        value = _safe_get(cfg, attr, None)
        if value is False:
            return True
    return False


def _override_sets_for(skill, cfg, *, profile_name: str = "",
                       session_overrides=None, profile_overrides=None
                       ) -> tuple[str, set[str], set[str]]:
    """Return ``(name, session_set, profile_set)`` for one skill.

    Shared by ``evaluate_skill_gate`` and ``list_skills`` so the row-level
    ``session_overridden`` / ``profile_overridden`` badges agree exactly with
    the gate decision (including cfg-attached in-memory session overrides and
    the explicit-empty session_overrides isolation rule).
    """
    name = ""
    if isinstance(skill, str):
        name = skill.strip().lower()
    elif isinstance(skill, dict):
        name = str(skill.get("name") or "").strip().lower()
    else:
        name = str(getattr(skill, "name", "") or "").strip().lower()
    explicit_session_set = _override_names(session_overrides, profile_name)
    cfg_session_set: set[str] = set()
    if cfg is not None:
        for attr in ("_session_skill_overrides", "session_skill_overrides"):
            try:
                attached = _safe_get(cfg, attr, None)
            except Exception:
                attached = None
            if attached:
                cfg_session_set |= _override_names(attached, profile_name)
    if session_overrides is None:
        session_set = set(cfg_session_set)
    elif explicit_session_set:
        session_set = explicit_session_set | cfg_session_set
    else:
        session_set = set()
    profile_set = _override_names(profile_overrides, profile_name)
    if not profile_set and cfg is not None:
        try:
            profile_set = set(skill_overrides_for_profile(
                cfg, profile_name or None))
        except Exception:
            profile_set = set()
    if cfg is not None and not isinstance(cfg, dict):
        direct = getattr(cfg, "skill_overrides", None)
        if direct and (not profile_name
                       or profile_name == str(getattr(cfg, "active_profile",
                                                      "") or "")):
            profile_set |= _override_names(direct, profile_name)
    return name, session_set, profile_set


def evaluate_skill_gate(skill, cfg, *, card=None, resources=None,
                        session_overrides=None,
                        profile_overrides=None) -> SkillGateStatus:
    """Deterministically evaluate one skill's WP-9802 gates.

    `skill` may be a `_scan`/`list_skills` row dict, a minimal manifest dict
    (``min_tier``/``min_context_tokens``/``compact_body``...), or a bundled
    skill name.  `cfg` is the active Config (or any namespace carrying model/
    context/vram/profile fields); `card` is an optional calibrated model card
    (loaded from cfg when omitted).  `resources` can override observed
    values (``context_tokens``, ``vram_gb``, ``params_b``, ``tool_accuracy``,
    ``edit_fidelity``, ``tier``, ``compact``).

    Overrides exclude the skill from gating: state becomes ``"active"`` with
    variant ``"full"`` and ``overridden=True``; the original gate reason is
    preserved when one applied.  Gated skills always have state ``"gated"``
    and variant ``None`` and must never be injected.
    """
    required, gate_reason, compact_body = _skill_requirements_and_variant(skill)
    observed = _observed_gate_resources(cfg, card=card, resources=resources)
    profile_name = str(observed.get("profile") or "")

    # In-memory session overrides attached to the per-session cfg object
    # (TUI/GUI) participate automatically in catalog/select/load/tool_skill
    # without any persistence or sibling-profile leakage.  An explicit empty
    # session_overrides container means "this caller's session has none" and
    # suppresses any stale cfg-attached mapping; a non-empty explicit set is
    # merged alongside the cfg-attached overrides.
    name, session_set, profile_set = _override_sets_for(
        skill, cfg, profile_name=profile_name,
        session_overrides=session_overrides,
        profile_overrides=profile_overrides)

    failure_reason = _format_gate_reason(required, observed)
    overridden = bool(name and (name in session_set or name in profile_set))
    if overridden:
        return SkillGateStatus(
            state="active", variant="full",
            reason=failure_reason or "enabled by override",
            required=required, observed=observed, overridden=True)
    if failure_reason:
        return SkillGateStatus(
            state="gated", variant=None,
            reason=(gate_reason if (gate_reason and failure_reason
                                    == f"requires Tier {_tier_level(required.get('min_tier'))}"
                                    and gate_reason.startswith("requires"))
                    else failure_reason),
            required=required, observed=observed, overridden=False)
    if compact_body and _compact_requested(cfg, resources, observed) \
            and not _compact_disabled(cfg):
        return SkillGateStatus(
            state="compact", variant="compact", reason="",
            required=required, observed=observed, overridden=False)
    return SkillGateStatus(
        state="active", variant="full", reason="",
        required=required, observed=observed, overridden=False)


# ----------------------------------------------------- override persistence

def _normalise_skill_names(value) -> list[str]:
    names = _override_names(value)
    return sorted(names)


def _register_profile_extra_field() -> None:
    try:
        from .config import schema as _config_schema
        if "skill_overrides" not in _config_schema.PROFILE_EXTRA_FIELDS:
            _config_schema.PROFILE_EXTRA_FIELDS["skill_overrides"] = list
    except Exception:
        pass


def _config_candidate_paths(cfg) -> list[Path]:
    paths: list[Path] = []
    def _add(path):
        if not path:
            return
        try:
            p = Path(str(path)).expanduser()
        except (TypeError, ValueError):
            return
        key = str(p.resolve()) if p.is_absolute() else str(p)
        existing = []
        for item in paths:
            try:
                existing.append(str(item.resolve())
                                if item.is_absolute() else str(item))
            except OSError:
                existing.append(str(item))
        if key not in existing:
            paths.append(p)

    if isinstance(cfg, (str, Path)):
        _add(cfg)
        return paths
    try:
        from . import config as config_mod
        _add(getattr(config_mod, "USER_CONFIG", None))
        root = _safe_get(cfg, "_root", None) or _safe_get(cfg, "root", None)
        if root:
            try:
                proj = config_mod.find_project_config(Path(root))
                _add(proj)
            except Exception:
                pass
            _add(Path(root) / ".pedacito" / "config.toml")
        _add(_safe_get(cfg, "_config_path", None))
        explicit = _safe_get(cfg, "config_path", None)
        _add(explicit)
    except Exception:
        pass
    return paths


def _toml_profile_skill_overrides(path: Path, profile_name: str) -> list[str] | None:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
        data = tomllib.loads(text) if text.strip() else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, dict):
        return None
    body = profiles.get(profile_name)
    if not isinstance(body, dict) or "skill_overrides" not in body:
        return None
    return [str(x).strip().lower() for x in (body.get("skill_overrides") or [])
            if str(x).strip()]


def skill_overrides_for_profile(cfg, profile_name: str | None = None) -> list[str]:
    """Return the persisted skill override list for one profile.

    Reads `[profiles.<name>] skill_overrides = [...]` from the active cfg
    object (loaded profiles) and falls back to the raw TOML config file(s) so
    an override survives even if a config layer did not project unknown
    profile keys.  Sibling profiles are never consulted or mutated.
    """
    profile = str(profile_name
                  or _safe_get(cfg, "active_profile", "")
                  or _safe_get(cfg, "profile", "") or "").strip()
    if not profile:
        return []
    if isinstance(cfg, (str, Path)):
        value = _toml_profile_skill_overrides(Path(cfg), profile)
        return sorted(set(value or []))
    profiles = _safe_get(cfg, "profiles", None)
    if isinstance(profiles, dict):
        body = profiles.get(profile)
        if isinstance(body, dict) and "skill_overrides" in body:
            return sorted(set(_normalise_skill_names(body.get("skill_overrides"))))
    direct = _safe_get(cfg, "skill_overrides", None)
    active = str(_safe_get(cfg, "active_profile", "") or "").strip()
    if direct is not None and (not active or active == profile):
        return sorted(set(_normalise_skill_names(direct)))
    found: list[str] | None = None
    for path in _config_candidate_paths(cfg):
        if not path.is_file():
            continue
        value = _toml_profile_skill_overrides(path, profile)
        if value is not None:
            found = value
    return sorted(set(found or []))


def set_profile_skill_override(config_path_or_cfg, profile_name: str,
                               skill_name: str, enabled: bool) -> Path:
    """Persist one skill override inside `[profiles.<profile_name>]`.

    Edits only the target profile's `skill_overrides` list, preserving all
    comments/keys and every sibling profile.  Accepts a config path or a cfg
    object (using its `_config_path`, else the user config).  Disabling the
    last override removes the key entirely.  Returns the written Path.
    """
    _register_profile_extra_field()
    profile = str(profile_name or "").strip()
    if not profile:
        raise ValueError("a profile name is required for a profile skill override")
    name = _validate_slug(str(skill_name or ""))
    if isinstance(config_path_or_cfg, (str, Path)):
        path = Path(config_path_or_cfg).expanduser()
    else:
        cfg = config_path_or_cfg
        raw_path = _safe_get(cfg, "_config_path", None)
        if raw_path:
            path = Path(str(raw_path)).expanduser()
        else:
            from . import config as config_mod
            path = Path(config_mod.USER_CONFIG).expanduser()
    from . import config_editor
    try:
        text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    except OSError as exc:
        raise ValueError(f"cannot read config {path}: {exc}") from exc
    current: list[str] = []
    if text.strip():
        try:
            data = tomllib.loads(text)
        except ValueError:
            data = {}
        profiles = data.get("profiles") if isinstance(data, dict) else None
        body = profiles.get(profile) if isinstance(profiles, dict) else None
        if isinstance(body, dict) and isinstance(body.get("skill_overrides"),
                                                 (list, tuple)):
            current = [str(x).strip().lower() for x in body.get("skill_overrides")
                       if str(x).strip()]
    if enabled:
        if name not in current:
            current.append(name)
    else:
        current = [x for x in current if x != name]
    if current:
        new_text = config_editor.set_values(
            text, {"skill_overrides": current}, profile=profile)
    else:
        new_text = config_editor.set_values(
            text, removes=["skill_overrides"], profile=profile)
    try:
        config_editor.validate_text(new_text, str(path))
    except Exception as exc:
        raise ValueError(f"refusing invalid config edit for {path}: {exc}") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.write(path, new_text)
    return path


def _session_override_merge(out: dict, value) -> None:
    if value is None:
        return
    if isinstance(value, dict):
        if "skill_overrides" in value:
            _session_override_merge(out, value.get("skill_overrides"))
        if "_skill_tier_overrides" in value:
            _session_override_merge(out, value.get("_skill_tier_overrides"))
        for key, enabled in value.items():
            if key in ("skill_overrides", "_skill_tier_overrides"):
                continue
            if isinstance(enabled, (list, tuple, set, dict)):
                continue
            if isinstance(enabled, str):
                if enabled.strip().lower() in ("1", "true", "yes", "on"):
                    out[str(key).strip().lower()] = True
            elif enabled:
                out[str(key).strip().lower()] = True
        return
    if isinstance(value, str):
        for name in re.split(r"[,\s]+", value):
            if name.strip():
                out[name.strip().lower()] = True
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for name in value:
            if isinstance(name, (list, tuple, set, frozenset, dict)):
                _session_override_merge(out, name)
            elif str(name).strip():
                out[str(name).strip().lower()] = True


def get_session_skill_overrides(session_state) -> dict[str, bool]:
    """Read the session-scoped skill overrides as `{skill_name: True}`.

    Accepts an overrides dict/list/set directly, a session-state dict, or any
    session object (TUI/GUI State) carrying `skill_overrides` /
    `_skill_tier_overrides`.  Never reads or mutates persisted profiles.
    """
    out: dict[str, bool] = {}
    if session_state is None:
        return out
    if isinstance(session_state, (dict, list, tuple, set, frozenset, str)):
        _session_override_merge(out, session_state)
        return out
    for attr in ("skill_overrides", "_skill_tier_overrides",
                 "session_skill_overrides", "session_overrides"):
        try:
            value = getattr(session_state, attr, None)
        except Exception:
            value = None
        if value is not None:
            _session_override_merge(out, value)
    return out


def apply_session_override(session_overrides_list_or_dict, skill_name: str,
                           enable: bool):
    """Enable/disable one skill in an overrides list/dict/set IN PLACE.

    Dict containers map `skill_name -> True`; list/set containers hold names.
    Returns the same container (or a fresh dict when None was passed).
    """
    name = str(skill_name or "").strip().lower()
    if not name:
        return session_overrides_list_or_dict
    if session_overrides_list_or_dict is None:
        return {name: True} if enable else {}
    if isinstance(session_overrides_list_or_dict, dict):
        if enable:
            session_overrides_list_or_dict[name] = True
        else:
            session_overrides_list_or_dict.pop(name, None)
        return session_overrides_list_or_dict
    if isinstance(session_overrides_list_or_dict, set):
        if enable:
            session_overrides_list_or_dict.add(name)
        else:
            session_overrides_list_or_dict.discard(name)
        return session_overrides_list_or_dict
    if isinstance(session_overrides_list_or_dict, list):
        cleaned = [str(x).strip().lower() for x in session_overrides_list_or_dict]
        if enable:
            if name not in cleaned:
                session_overrides_list_or_dict.append(name)
        else:
            session_overrides_list_or_dict[:] = [
                x for x in session_overrides_list_or_dict
                if str(x).strip().lower() != name]
        return session_overrides_list_or_dict
    # Fallback for tuple/frozenset: return an updated list.
    names = _override_names(session_overrides_list_or_dict)
    if enable:
        names.add(name)
    else:
        names.discard(name)
    return sorted(names)


def set_session_skill_override(session_state, skill_name: str,
                               enable: bool) -> dict[str, bool]:
    """Set/clear one session-only skill override on `session_state`.

    Supports a session dict or an object with `skill_overrides` /
    `_skill_tier_overrides` (dict/list/set).  Never writes config.toml and
    never touches profile overrides.  Returns the resulting override mapping.
    """
    name = str(skill_name or "").strip().lower()
    if not name:
        return get_session_skill_overrides(session_state)
    attrs = ("skill_overrides", "_skill_tier_overrides",
             "session_skill_overrides", "session_overrides")
    if isinstance(session_state, dict):
        containers = []
        for key in attrs:
            value = session_state.get(key)
            if isinstance(value, (dict, list, set)):
                containers.append(value)
        if containers:
            # Apply to EVERY nested container so duplicate containers (e.g.
            # skill_overrides + _skill_tier_overrides) can never leave a
            # stale override behind on clear.
            for container in containers:
                apply_session_override(container, name, enable)
        else:
            apply_session_override(session_state, name, enable)
        return get_session_skill_overrides(session_state)
    if isinstance(session_state, (list, set)):
        apply_session_override(session_state, name, enable)
        return get_session_skill_overrides(session_state)
    containers = []
    for attr in attrs:
        try:
            container = getattr(session_state, attr, None)
        except Exception:
            container = None
        if isinstance(container, (dict, list, set)):
            containers.append(container)
    if containers:
        for container in containers:
            apply_session_override(container, name, enable)
        return get_session_skill_overrides(session_state)
    try:
        container = {}
        apply_session_override(container, name, enable)
        setattr(session_state, "skill_overrides", container)
        return get_session_skill_overrides(session_state)
    except Exception:
        return get_session_skill_overrides(session_state)

# name -> (description, checklist body, trigger keywords). Triggers are matched
# against the task text by select_skills; the catalog stays one line per skill.
BUILTIN_SKILLS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "add-a-test": (
        "Add a focused test for a function that has none",
        "1. `context` the target function: note its callers, callees and any "
        "existing `tested by:` file.\n"
        "2. `read` the nearest existing test file to copy its imports, "
        "fixtures and naming style.\n"
        "3. Write ONE test for the main behaviour and ONE for a failure/edge "
        "case. Use real values from the code you read, not invented ones.\n"
        "4. If `run` is enabled, run just that test before and after.\n"
        "5. Do not change the code under test.",
        ("test", "tests", "coverage", "untested", "pytest", "add a test")),
    "fix-a-failing-test": (
        "Diagnose and fix a failing test",
        "1. `run` the failing test first and quote the exact failure line.\n"
        "2. `read` the test, then the code it exercises (`context` finds it).\n"
        "3. Decide whether the TEST or the CODE is wrong, and say why in one "
        "sentence before editing.\n"
        "4. Make the smallest edit that fixes that one failure.\n"
        "5. `run` the same test again; report the result honestly.",
        ("failing test", "failed test", "test failure", "broken test",
         "assertionerror", "red")),
    "refactor-safely": (
        "Rename or restructure code without breaking callers",
        "1. `callers` the symbol: every caller and importer is in scope.\n"
        "2. `read` each caller's call site before changing the signature.\n"
        "3. Change the definition and ALL call sites in the same answer, one "
        "file per block group.\n"
        "4. Never leave the old name behind unless asked for a shim.\n"
        "5. Re-run the impacted tests if `run` is enabled.",
        ("refactor", "restructure", "signature", "callers", "extract")),
    "review-my-diff": (
        "Review the current uncommitted changes for defects",
        "1. `git` with `diff` (or the `diff` action) to see what changed.\n"
        "2. For each changed function: `read` the whole function, not only "
        "the hunk.\n"
        "3. Look for: unhandled errors, off-by-one, missing await, changed "
        "behaviour without a test, stale references (`callers`).\n"
        "4. Report findings as `file:line -- problem`. Say PASS only if you "
        "found none. Do not edit.",
        ("review", "diff", "uncommitted", "defect", "audit")),
    "find-dead-code": (
        "Check whether a file or function is unused",
        "1. `callers` the symbol, and `grep` the file name for imports.\n"
        "2. Check dynamic uses: string-built paths, entry-point tables, "
        "plugin registries, config files (`grep` them).\n"
        "3. Confirm the program's entry point does or does not load it.\n"
        "4. Report evidence, not certainty: 'no references found in N files'.",
        ("dead code", "unused", "unreferenced", "orphan")),
    "surgical-symbol-edit": (
        ("Replace or insert functions and methods in large files using "
         "zero-anchor SYMBOL splices or LINES ranges without echoing old "
         "code."),
        ("1. `outline` the file first. Copy the EXACT symbol names and line "
         "ranges it prints; do not guess them from memory.\n"
         "2. For a >120-line file, or whenever an exact SEARCH block fails to "
         "match, do NOT paste the old code back. Use a splice instead.\n"
         "3. Replace or insert one definition with a zero-anchor SYMBOL "
         "splice: `<<<<<<< SYMBOL path/to/file.py :: Class.method`, the new "
         "body, then `>>>>>>> END_SYMBOL`.\n"
         "4. Insert immediately after a definition with "
         "`<<<<<<< AFTER_SYMBOL path/to/file.py :: symbol` ... "
         "`>>>>>>> END_SYMBOL`.\n"
         "5. As a last resort use a line-range whole-file block: "
         "`--- FILE: path LINES a-b` with an EMPTY `SEARCH` section and the "
         "replacement text in `REPLACE`. Take a-b from `outline`.\n"
         "6. Keep edits minimal: one symbol or one range per block. Re-read "
         "the changed region only to confirm, not to re-quote the whole "
         "file."),
        ("symbol", "splice", "large file", "outline", "lines range")),
    "frontend-dom-audio-debug": (
        ("Verify and fix web UIs, HTML/JS module contracts, canvas "
         "rendering, and silent Web Audio failures."),
        ("1. DOM contract: list every `getElementById(\"...\")` and "
         "`querySelector(\"#...\")` in the JS, then check each id exists "
         "exactly once in the HTML. Fix the mismatch where it is cheapest; "
         "never duplicate an id to make two lookups pass.\n"
         "2. ES modules: import each symbol once per module. A duplicate "
         "top-level import (or a second `type=\"module\"` script re-declaring "
         "the same name) throws at load and leaves the page dead.\n"
         "3. Reproduce with `browser`: load the page, then use "
         "`hold <Key> <seconds>` for a fixed-timestep game loop and `eval` to "
         "return numbers -- element bounding boxes, computed styles, canvas "
         "pixel values or state counters. Quote the numbers as evidence.\n"
         "4. Web Audio: create/resume the `AudioContext` inside a real user "
         "gesture (click/keydown), connect the source through gain to "
         "`ctx.destination`, and assert gain is finite and greater than 0. "
         "`NaN`, 0 gain, a suspended context or a missing connection is "
         "silent -- check those four before changing the sound code.\n"
         "5. Re-run the browser check after the fix and report the observed "
         "numbers, not 'it should work now'."),
        ("dom", "getelementbyid", "web audio", "audiocontext", "es module",
         "web ui")),
    "safe-multi-file-rename": (
        ("Rename a function, class, method, or variable across the project "
         "deterministically without manual multi-file edits."),
        ("1. `usages` the old name first: it lists every reference and "
         "importer, so you can see the true scope before touching anything.\n"
         "2. If `allow_write` is enabled, call `rename` (or `rename_symbol`) "
         "with the old and new names instead of editing files by hand. For a "
         "Python method, use the receiver-qualified form `ClassName.method` "
         "so same-named methods on other classes are left alone.\n"
         "3. Preview first when unsure; apply only after the scope matches "
         "the `usages` list.\n"
         "4. Do not hand-edit strings or comments containing the old name; "
         "the deterministic rename already leaves them untouched.\n"
         "5. Verify with `run_test` (or the impacted tests the harness names) "
         "and `grep` for the old identifier to prove nothing was missed."),
        ("rename", "multi-file", "usages", "identifier")),
    # --- the second eight: domain checklists, each body <= 550 chars ---------
    "fastapi-rest-endpoint": (
        "Add or fix a FastAPI REST endpoint with Pydantic validation and tests",
        "1. `read` the router and its Pydantic models first; reuse existing "
        "schemas, response_model and dependencies.\n"
        "2. Type every path/query/body param; set explicit status_code (201 "
        "create, 204 delete); raise HTTPException with a clear detail.\n"
        "3. Keep handlers thin: validation in Pydantic, logic in a service "
        "function, no I/O in the schema layer.\n"
        "4. Add TestClient tests: happy path, a 422 validation error, one "
        "not-found/auth case.\n"
        "5. `run` the new tests; confirm /docs still loads the schema.",
        ("fastapi", "pydantic", "apireouter", "testclient", "endpoint",
         "status_code", "httpexception")),
    "canvas-svg-2d-3d": (
        "Debug and build canvas/SVG/WebGL rendering and animation loops",
        "1. `read` the render code and its HTML container; the canvas/svg id "
        "must exist once with non-zero width/height before drawing.\n"
        "2. SVG: set viewBox and scale coordinates from it, not client "
        "pixels. Canvas: scale by devicePixelRatio; reset transforms per "
        "frame.\n"
        "3. One requestAnimationFrame loop, delta-time movement; cancel it "
        "on teardown, never stack two loops.\n"
        "4. WebGL/three.js: check shader compile logs; polar/radar math "
        "converts degrees to radians once, at the boundary.\n"
        "5. Verify with `browser` eval: sample pixels or boxes, quote numbers.",
        ("canvas", "svg", "viewbox", "webgl", "three.js",
         "requestanimationframe", "shader", "polar", "radar")),
    "sqlite-sql-migrations": (
        "Write safe SQLite schema migrations and correct SQL queries",
        "1. `read` the current schema (sqlite_master or migration files) "
        "before writing SQL; type and constrain every column.\n"
        "2. Migrations are forward-only and idempotent: IF NOT EXISTS, "
        "guarded ALTER TABLE ADD COLUMN; never rewrite a shipped one.\n"
        "3. PRAGMA foreign_keys = ON per connection; index every foreign key "
        "and every WHERE/JOIN/ORDER BY column.\n"
        "4. GROUP BY every non-aggregated column; explicit JOIN ... ON; "
        "parameterize values (?), never f-string SQL.\n"
        "5. `run` the migration on a database copy; compare row counts.",
        ("sqlite", "sqlite3", "sql", "schema", "migration", "foreign_key",
         "group by", "join")),
    "async-concurrency-safety": (
        "Fix asyncio/threading races, deadlocks and subprocess handling",
        "1. `grep` shared mutable state first: any variable touched by two "
        "tasks/threads is a race candidate; list them before editing.\n"
        "2. asyncio: never block the loop (time.sleep, requests, heavy CPU); "
        "await every coroutine; gather with return_exceptions for partial "
        "failure.\n"
        "3. threading: one Lock per invariant, fixed acquisition order "
        "against deadlock; prefer queue.Queue over shared lists.\n"
        "4. subprocess: always a timeout, captured output, reaped process; "
        "no shell with user input.\n"
        "5. Test the concurrent path twice; assert the invariant.",
        ("asyncio", "async", "await", "threading", "lock", "deadlock",
         "race condition", "subprocess")),
    "security-ssrf-xss-hardening": (
        "Harden code against SSRF, XSS, CSRF, injection and path traversal",
        "1. Treat every external string as hostile: URL, path, HTML, SQL, "
        "header. `grep` where it enters and where it is used.\n"
        "2. SSRF: allowlist scheme and host; reject private/loopback IPs "
        "after DNS resolution; re-check redirects.\n"
        "3. XSS: escape at the output boundary (textContent, autoescape); "
        "never innerHTML with user data; allowlist tags if HTML is needed.\n"
        "4. Path traversal/symlink: resolve() and assert the path stays "
        "under its root; reject escaping symlinks.\n"
        "5. CSRF: token or SameSite cookie on state changes. One regression "
        "test per fixed hole.",
        ("ssrf", "xss", "csrf", "sanitize", "path traversal", "symlink",
         "injection", "allowlist")),
    "i18n-localization-catalog": (
        "Externalize UI strings and keep translation catalogs in sync",
        "1. `grep` the UI for hardcoded strings; move each to the catalog "
        "under a stable key, never the English text as key.\n"
        "2. One source-of-truth locale (UTF-8, no BOM); other locales mirror "
        "its keys; a missing key falls back to the source, not the raw key.\n"
        "3. Named placeholders ({name}) identical across locales; plurals "
        "via the locale's rule, not English -s.\n"
        "4. Locale APIs (Intl, babel) for dates/numbers; layout tolerant of "
        "30% longer strings (Spanish, German).\n"
        "5. Test: load every catalog, assert key and placeholder parity.",
        ("i18n", "locale", "translate", "translation", "spanish", "catalog",
         "placeholder", "utf-8")),
    "parser-lexer-state-machine": (
        "Build lexers, parsers, ASTs and state machines that cannot loop",
        "1. `read` the grammar or existing parser; write down tokens, "
        "precedence and associativity before coding.\n"
        "2. Lexer: one pass, longest match, explicit token kinds, "
        "line/column errors; never swallow unknown characters.\n"
        "3. Parser: Pratt climbing for expressions, recursive descent for "
        "statements; every recursion must consume a token.\n"
        "4. Real typed AST nodes; RPN via a stack with an arity check per "
        "operator.\n"
        "5. State machines: one transition table, invalid transitions "
        "rejected. Test empty input, trailing garbage, deep nesting, each "
        "precedence level.",
        ("lexer", "tokenizer", "parser", "ast", "rpn", "precedence",
         "grammar", "state machine")),
    "performance-memory-profiling": (
        "Find and fix bottlenecks, unbounded caches and memory leaks",
        "1. Measure first: timeit/cProfile the hot path and record the "
        "baseline; a bottleneck is a measurement, not a guess.\n"
        "2. Fix complexity first: O(n^2) scans become dict/set lookups; "
        "hoist invariant work; batch I/O.\n"
        "3. Bound every cache: LRU maxsize or TTL plus eviction; an "
        "unbounded dict cache is a leak. Test the eviction path.\n"
        "4. Stream large files/responses in chunks; close handles and drop "
        "references so GC can collect.\n"
        "5. Re-measure the same workload; report before/after numbers and "
        "watch RSS across repeats.",
        ("lru", "ttl", "cache", "evict", "complexity", "bottleneck",
         "memory leak", "stream")),
    "modern-web-design-ui": (
        "Design modern websites, landing pages and bio/portfolio pages with "
        "high-craft CSS",
        "1. Dark slate (#0b0f17, #131b2e cards, #ffffff14 border, "
        "#f8fafc text, #94a3b8 muted, #38bdf8/#818cf8 accents) or warm "
        "editorial + radial glow; no cartoon gradients/white boxes.\n"
        "2. Type system-ui/'Inter', -.025em headings, clamp(), 65ch prose, "
        "1.7 leading. Links: bordered pills, translateY(-1px) hover.\n"
        "3. No build: no raw @tailwind; full CSS or cdn.tailwindcss.com in "
        "<head>. Never create package.json/tailwind.config.js/"
        "postcss.config.js/src/input.css unless asked (npm/Node/Tailwind "
        "CLI). No unrequested hamburger/contact form/JS.\n"
        "4. Keep exact copy, links, section order.",
        ("website", "webpage", "landing page", "personal site", "bio",
         "portfolio", "styling", "modern", "sleek", "appealing", "css",
         "layout", "theme", "hero", "card")),
    # The palette/keys/game-loop checklist lives in the Builder craft brief
    # (prompts._GUI_CRAFT/_GAME_CRAFT); the items here carry the contracts a
    # live CachyOS run proved missing: tk = None boxes crash on unguarded
    # tk.StringVar(), log/ln/main drift between module and tests fails the
    # post-scaffold suite, tests that only poke a math helper miss broken
    # button handlers, and eval() behind a set(...) charset is not safe
    # expression parsing. This skill alone runs a 580-char budget.
    "desktop-gui-and-games": (
        "Build desktop GUIs and 2D games that install nothing and never "
        "hang headless tests",
        "1. tkinter/tk.Canvas/<canvas>; PyQt6/customtkinter/pygame if "
        "installed/asked.\n"
        "2. mainloop() only if __name__ == \"__main__\":; "
        "app.press(key)/game.step(dt); tests simulate, verify, destroy().\n"
        "3. No .pack()/.grid() mix per parent (TclError); "
        "rowconfigure/columnconfigure weight.\n"
        "4. tk = None (ImportError): if tk is not None: guard "
        "tk.StringVar() (.get()/.set()); log/ln/main match code/tests.\n"
        "5. Handlers end to end: on_button_press -> on_equals -> display, "
        "not just helpers; sin/sqrt on \"0\"/\"\" or a number.\n"
        "6. ast.parse(expr, mode=\"eval\") whitelist; no eval()+set(...) "
        "charsets.",
        ("calculator", "tkinter", "pyqt", "pyside", "gui", "game", "pygame",
         "arcade", "snake", "pong", "tetris", "breakout", "asteroids",
         "sprite", "keypad")),
    "safe-git-commit": (
        "Inspect changes and prepare a safe commit the user can run",
        "1. `git_diff` for status + uncommitted diff; `git` with `log -n 8` to "
        "match the repo's commit-message style.\n"
        "2. Commit or push only when the user explicitly asks; stage only files "
        "this task touched.\n"
        "3. `.git` is read-only in the sandbox: never run git writes yourself -- "
        "hand the user the exact `git add ...` / `git commit -m \"...\"` / "
        "`git push` commands.\n"
        "4. Never `reset --hard`, `clean`, `push --force`; undo agent edits with "
        "`pdc undo` or checkpoints instead.\n"
        "5. Git missing or not a repo: say so, continue without it.",
        ("commit", "git", "stage", "push", "message")),
}

# WP-9802 gate/variant metadata for the bundled library.  Kept separate from
# BUILTIN_SKILLS so the historical 3-tuple shape (description, body, triggers)
# stays backwards compatible for every existing caller and test.
BUILTIN_SKILL_META: dict[str, dict[str, Any]] = {
    # --- Tier 1: focused bug fix, single-file edits, trace/explain, test triage
    "add-a-test": {
        "min_tier": "tier1", "min_context_tokens": 4096,
        "compact_body": (
            "1. `read` the target and nearest test; copy its imports/style.\n"
            "2. Write one happy-path and one edge/failure test with real "
            "values.\n"
            "3. `run` just that test; do not edit the code under test."),
    },
    "fix-a-failing-test": {
        "min_tier": "tier1", "min_context_tokens": 4096,
        "compact_body": (
            "1. `run` the failing test; quote the exact failure line.\n"
            "2. `read` the test and the code (`context`). Decide test vs code; "
            "say why in one sentence.\n"
            "3. Make the smallest fix; `run` the same test again; report "
            "honestly."),
    },
    "surgical-symbol-edit": {
        "min_tier": "tier1", "min_context_tokens": 4096,
        "compact_body": (
            "1. `outline` the file for exact names and line ranges.\n"
            "2. Replace one definition with `<<<<<<< SYMBOL path :: name` ... "
            "`>>>>>>> END_SYMBOL`; `AFTER_SYMBOL` inserts after it.\n"
            "3. Last resort: `--- FILE: path LINES a-b` with empty SEARCH and "
            "the replacement in REPLACE.\n"
            "4. Keep edits minimal; never re-quote the whole file."),
    },
    "find-dead-code": {
        "min_tier": "tier1", "min_context_tokens": 4096,
        "compact_body": (
            "1. `callers` the symbol and `grep` the filename for imports.\n"
            "2. Check dynamic uses: strings, entry points, registries, "
            "configs.\n"
            "3. Confirm whether the entry point loads it.\n"
            "4. Report evidence: 'no references found in N files'."),
    },
    "safe-git-commit": {
        "min_tier": "tier1", "min_context_tokens": 4096,
        "compact_body": (
            "1. `git_diff` for status + diff; `git log -n 8` to match style.\n"
            "2. Commit or push only when asked; stage only task files.\n"
            "3. `.git` is read-only: hand the user exact `git add` / "
            "`git commit` / `git push` commands.\n"
            "4. Never `reset --hard`, `clean`, or `push --force`."),
    },
    # --- Tier 2: multi-file refactors, API migration, impact analysis, review
    "refactor-safely": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "review-my-diff": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "safe-multi-file-rename": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "frontend-dom-audio-debug": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "fastapi-rest-endpoint": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "canvas-svg-2d-3d": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "sqlite-sql-migrations": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "i18n-localization-catalog": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "parser-lexer-state-machine": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "performance-memory-profiling": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "modern-web-design-ui": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    "desktop-gui-and-games": {
        "min_tier": "tier2", "min_context_tokens": 32768},
    # --- Tier 3: campaign orchestration, deep audits, cross-subsystem work
    "async-concurrency-safety": {
        "min_tier": "tier3", "min_context_tokens": 65536,
        "gate_reason": ("requires Tier 3: cross-subsystem concurrency "
                        "reasoning across tasks, locks and subprocesses")},
    "security-ssrf-xss-hardening": {
        "min_tier": "tier3", "min_context_tokens": 65536,
        "gate_reason": ("requires Tier 3: deep cross-subsystem security "
                        "audit over untrusted input boundaries")},
}
# Alias spelling for callers that prefer the "gates" name.
BUILTIN_SKILL_GATES = BUILTIN_SKILL_META

# Historical name kept for callers and drift guards that say "bundled".
BUNDLED = BUILTIN_SKILLS


def _dirs(root, cfg) -> list[Path]:
    dirs = [Path(root) / ".pedacito" / "skills"] if root is not None else []
    try:
        from . import config as config_mod
        dirs.append(config_mod.USER_CONFIG.parent / "skills")
    except Exception:
        pass
    return dirs


def _skill_files(d: Path) -> list[Path]:
    """Both supported layouts, folder form first: <name>/SKILL.md, <name>.md."""
    return sorted(d.glob("*/SKILL.md")) + sorted(
        p for p in d.glob("*.md") if p.is_file())


def _parse_triggers(raw: str) -> list[str]:
    out: list[str] = []
    for part in str(raw or "").split(","):
        # A trigger is one frontmatter VALUE: an embedded newline/control
        # character could inject another metadata key (`x\nname: builtin`)
        # and let a saved skill claim a different (even built-in) name.
        t = re.sub(r"[\x00-\x1f\x7f]+", " ", part)
        t = " ".join(t.strip().strip("\"'").lower().split())
        if t and t not in out:
            out.append(t)
    return out


def _readable_skill(d: Path, p: Path, contained: bool) -> Path | None:
    """`p` when its body may be read into a prompt, else None. A project's
    skill folder is a repository, so a symlink that leads out of it (or into
    credential material) is refused; the user's own skill folder may link
    elsewhere but never to a secret file."""
    if security.is_sensitive_path(p):
        return None
    try:
        real = (security.resolve_safe_path(d, p) if contained
                else p.resolve())
    except (security.SecurityError, OSError, ValueError):
        return None
    return None if security.is_sensitive_path(real) else real


def _make_skill_info(description, meta, body, triggers, tiers, source):
    gate = _parse_gate_fields(meta, body)
    full_body = gate.pop("body")
    info = {"description": description, "body": full_body, "meta": meta,
            "triggers": list(triggers or ()),
            "tiers": tuple(tiers or ()), "source": source}
    info.update(gate)
    return info


def _scan(root, cfg) -> dict[str, dict]:
    """name -> {description, body, meta, source, triggers}, earlier sources win."""
    found: dict[str, dict] = {}
    project_dir = (Path(root) / ".pedacito" / "skills"
                   if root is not None else None)
    for d in _dirs(root, cfg):
        if not d.is_dir():
            continue
        contained = project_dir is not None and d == project_dir
        for p in _skill_files(d):
            real = _readable_skill(d, p, contained)
            if real is None:
                continue
            try:
                meta, body = _frontmatter(real.read_text(encoding="utf-8"))
            except OSError:
                continue
            fallback = p.parent.name if p.name == "SKILL.md" else p.stem
            name = (meta.get("name") or fallback).strip().lower()
            if not _NAME_RE.match(name) or name in found:
                continue
            found[name] = _make_skill_info(
                meta.get("description", "")[:120], meta, body,
                _parse_triggers(meta.get("triggers", "")),
                _parse_tiers(meta.get("tiers", "")), str(p))
    # Package assets are prompt text only; package Python modules are never
    # imported. Resolution and containment are enforced by packages.py.
    try:
        from . import packages as packages_mod
        package_roots = [None]
        if root is not None:
            package_roots.append(Path(root) / ".pedacito" / "packages")
        for package_root in package_roots:
            for asset in packages_mod.package_asset_paths(
                    "skills", root=package_root, cfg=cfg):
                files = ([asset] if asset.is_file() else
                         sorted(p for p in asset.rglob("*.md") if p.is_file()))
                for p in files:
                    if security.is_sensitive_path(p):
                        continue
                    try:
                        meta, body = _frontmatter(
                            p.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError):
                        continue
                    fallback = p.parent.name if p.name == "SKILL.md" else p.stem
                    name = (meta.get("name") or fallback).strip().lower()
                    if not _NAME_RE.match(name) or name in found:
                        continue
                    found[name] = _make_skill_info(
                        meta.get("description", "")[:120], meta, body,
                        _parse_triggers(meta.get("triggers", "")),
                        _parse_tiers(meta.get("tiers", "")), str(p))
    except (OSError, ValueError):
        pass
    for name, (desc, body, triggers) in BUILTIN_SKILLS.items():
        bmeta = dict(BUILTIN_SKILL_META.get(name) or {})
        found.setdefault(name, _make_skill_info(
            desc, bmeta, body, list(triggers),
            _parse_tiers(bmeta.get("tiers", "")), "bundled"))
    return found


def names(root, cfg=None) -> list[str]:
    return sorted(_scan(root, cfg))


def _scope_of(info: dict, root) -> str:
    source = str(info.get("source") or "")
    if source == "bundled":
        return "bundled"
    if root is not None:
        # Path containment, not a string prefix: on Windows `str(Path)`
        # uses backslashes, so `source.startswith(root + "/")` labelled every
        # project skill "user" there.
        try:
            Path(source).resolve().relative_to(Path(root).resolve())
            return "project"
        except (ValueError, OSError):
            pass
    return "user"


def list_skills(root, cfg=None, *, session_overrides=None,
                profile_overrides=None, card=None, resources=None) -> list[dict]:
    """Every skill with its scope badge and WP-9802 gate status.

    Returns rows for `pedacito skills list`, the GUI library and TUI `/skills`:
    ``{name, description, triggers, tiers, body, compact_body, scope, source,
    min_tier, min_context_tokens, min_vram_gb, min_tool_accuracy,
    min_edit_fidelity, gate_reason, state, variant, reason, required,
    observed, overridden, active, compact_available, tokens}``.  Gated rows
    always report ``tokens == 0`` and ``active == False``.
    """
    from .prompt_inspect import estimate_tokens
    rows = []
    for name, info in sorted(_scan(root, cfg).items()):
        skill = {"name": name, **info}
        status = evaluate_skill_gate(
            skill, cfg, card=card, resources=resources,
            session_overrides=session_overrides,
            profile_overrides=profile_overrides)
        observed_profile = str((status.observed or {}).get("profile") or "")
        row_name, session_set, profile_set = _override_sets_for(
            skill, cfg, profile_name=observed_profile,
            session_overrides=session_overrides,
            profile_overrides=profile_overrides)
        compact = str(info.get("compact_body") or "")
        gated = status.state == "gated"
        selected_body = (compact if status.variant == "compact" and compact
                         else str(info.get("body") or ""))
        tokens = 0 if gated else estimate_tokens(
            f"## {name}\n{info.get('description', '')}\n"
            + selected_body.strip())
        rows.append({
            "name": name,
            "description": info["description"],
            "triggers": list(info.get("triggers") or []),
            "tiers": list(info.get("tiers") or ()),
            "body": info["body"],
            "compact_body": compact,
            "scope": _scope_of(info, root),
            "source": info["source"],
            "min_tier": info.get("min_tier") or "",
            "min_context_tokens": int(info.get("min_context_tokens") or 0),
            "min_vram_gb": _clean_number(info.get("min_vram_gb") or 0),
            "min_tool_accuracy": round(float(
                info.get("min_tool_accuracy") or 0.0), 4),
            "min_edit_fidelity": round(float(
                info.get("min_edit_fidelity") or 0.0), 4),
            "gate_reason": info.get("gate_reason") or "",
            "state": status.state,
            "variant": status.variant,
            "reason": status.reason,
            "required": dict(status.required),
            "observed": dict(status.observed),
            "overridden": bool(status.overridden),
            "session_overridden": bool(row_name and row_name in session_set),
            "profile_overridden": bool(row_name and row_name in profile_set),
            "active": not gated,
            "compact_available": bool(compact),
            "tokens": int(tokens),
        })
    return rows


def catalog(root, cfg=None, limit: int | None = None, task: str = "",
            tier: str | None = None, *, session_overrides=None,
            profile_overrides=None, card=None, resources=None) -> str:
    """The skills block ('' when disabled): names with one-line descriptions,
    skills whose name or description share words with `task` listed first, and
    capped to `max_skill_catalog_chars`. Skills whose legacy `tiers:`
    frontmatter excludes the active model tier are left out (WP-5205), and
    WP-9802 gated skills are omitted entirely (zero prompt tokens)."""
    if cfg is not None and not getattr(cfg, "use_skills", True):
        return ""
    limit = int(limit or getattr(cfg, "max_skill_catalog_chars", 900) or 900)
    found = _scan(root, cfg)
    if not found:
        return ""
    active = (tier if tier is not None else _tier_of(cfg)).strip().lower()
    words = set(re.findall(r"[a-z]{4,}", (task or "").lower()))

    def rel(item):
        name, info = item
        text = f"{name} {info['description']}".lower()
        return -sum(1 for w in words if w in text)

    rows = []
    head = "SKILLS (load one with the `skill` action when the task matches)"
    used = len(head)
    for name, info in sorted(found.items(), key=lambda it: (rel(it), it[0])):
        if not _applies_to_tier(info, active):
            continue
        status = evaluate_skill_gate(
            {"name": name, **info}, cfg, card=card, resources=resources,
            session_overrides=session_overrides,
            profile_overrides=profile_overrides)
        if status.state == "gated":
            continue
        row = f"- {name}: {info['description']}"
        if used + len(row) + 1 > limit:
            break
        rows.append(row)
        used += len(row) + 1
    return head + "\n" + "\n".join(rows) if rows else ""


def _trigger_score(triggers, text: str) -> float:
    """How well a skill's triggers match the task: a multi-word phrase is the
    strongest signal, a whole word next, a bare substring least."""
    score = 0.0
    for t in triggers or ():
        t = str(t).strip().lower()
        if not t:
            continue
        if " " in t:
            if t in text:
                score += 2.0
        elif re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", text):
            score += 1.0
        elif len(t) >= 5 and t in text:
            # Substring only for longer triggers: "ast" must not match
            # inside "fastapi", while "requestanimationframe" still matches
            # camelCase identifiers.
            score += 0.5
    return score


def select_skills(root, task, cfg=None, limit: int = MAX_SELECTED_SKILLS,
                  max_chars: int = MAX_SELECTED_CHARS,
                  tier: str | None = None, *, session_overrides=None,
                  profile_overrides=None, card=None,
                  resources=None) -> list[dict]:
    """The best trigger matches for one task, capped so the prompt never
    bloats: at most `limit` skills (default 2) and `max_chars` characters of
    body text in total (default 1,200). Highest score first; ties by name.
    Skills with no trigger match are never returned. Legacy `tiers:`
    exclusions still apply, WP-9802 gated skills are skipped entirely (zero
    prompt tokens), and Tier-1 constrained setups inject the compact variant
    when the skill defines one."""
    if cfg is not None and not getattr(cfg, "use_skills", True):
        return []
    text = " ".join((task or "").lower().split())
    if not text:
        return []
    active = (tier if tier is not None else _tier_of(cfg)).strip().lower()
    scored = []
    for name, info in _scan(root, cfg).items():
        if not _applies_to_tier(info, active):
            continue
        status = evaluate_skill_gate(
            {"name": name, **info}, cfg, card=card, resources=resources,
            session_overrides=session_overrides,
            profile_overrides=profile_overrides)
        if status.state == "gated":
            continue
        score = _trigger_score(info.get("triggers"), text)
        if score > 0:
            scored.append((score, name, info, status))
    scored.sort(key=lambda row: (-row[0], row[1]))
    picked: list[dict] = []
    used = 0
    limit = max(0, int(limit))
    max_chars = max(0, int(max_chars))
    for score, name, info, status in scored[:limit]:
        body = (str(info.get("compact_body") or "")
                if status.variant == "compact" else info["body"]).strip()
        room = max_chars - used
        if room <= 0:
            break
        if len(body) > room:
            body = body[:room].rsplit("\n", 1)[0].rstrip() or body[:room]
        picked.append({"name": name, "description": info["description"],
                       "triggers": list(info.get("triggers") or []),
                       "tiers": list(info.get("tiers") or ()),
                       "body": body, "source": info["source"],
                       "score": score,
                       "state": status.state,
                       "variant": status.variant,
                       "reason": status.reason,
                       "required": dict(status.required),
                       "observed": dict(status.observed),
                       "overridden": bool(status.overridden)})
        used += len(body)
    if picked:
        record_skill_triggers(root, [row["name"] for row in picked])
    return picked


def project_recipe_suggestions(root, task, cfg=None, limit: int = 2,
                               max_chars: int = 800) -> list[dict]:
    """Thin WP-9904 wrapper: active, relevant, tier-applicable project recipes.

    Returns [] when skills are disabled, nothing matches, or recipes are
    stale/retired/gated (zero prompt tokens). Never raises on malformed
    recipe storage."""
    try:
        from . import evidence_recipes as _er
        return _er.select_project_recipes(
            root, task, cfg, limit=limit, max_chars=max_chars)
    except Exception:
        return []


def render_project_recipes(root, task, cfg=None) -> str:
    """Compact bounded project-recipe suggestion block ('' when none)."""
    try:
        from . import evidence_recipes as _er
        return _er.render_project_recipes(root, task, cfg)
    except Exception:
        return ""


def render_selected(root, task, cfg=None, session_overrides=None,
                    profile_overrides=None, card=None,
                    resources=None) -> str:
    """The matched-checklist block for a task's first user turn ('' when
    nothing matches). Whole block capped at MAX_SELECTED_CHARS. Session /
    profile overrides pass straight through to `select_skills`. Relevant
    active project recipes (WP-9904) are appended quietly."""
    picked = select_skills(
        root, task, cfg, session_overrides=session_overrides,
        profile_overrides=profile_overrides, card=card,
        resources=resources)
    parts: list[str] = []
    if picked:
        head = ("SKILLS FOR THIS TASK (matched checklists -- follow them; load "
                "another with the `skill` action):")
        blocks = [head]
        used = len(head)
        for row in picked:
            block = f"## {row['name']}\n{row['body']}"
            if used + len(block) + 2 > MAX_SELECTED_CHARS:
                break
            blocks.append(block)
            used += len(block) + 2
        if len(blocks) > 1:
            parts.append("\n\n".join(blocks))
    project_block = render_project_recipes(root, task, cfg)
    if project_block:
        parts.append(project_block)
    return "\n\n".join(part for part in parts if part)


def load(root, cfg, name: str, *, session_overrides=None,
         profile_overrides=None, card=None, resources=None) -> tuple[str, dict | None]:
    """(text, info) for skill `name`; text is an ERROR line when unknown or
    gated. WP-9802 gated skills never inject their body (zero prompt tokens);
    on Tier 1 constrained setups the compact variant is returned when defined.
    Explicit override of a gated skill returns its full body."""
    key = (name or "").strip().lower()
    found = _scan(root, cfg)
    if key not in found:
        avail = ", ".join(sorted(found)) or "(none)"
        return (f"ERROR: no skill named '{name}'. Available: {avail}.", None)
    info = found[key]
    status = evaluate_skill_gate(
        {"name": key, **info}, cfg, card=card, resources=resources,
        session_overrides=session_overrides,
        profile_overrides=profile_overrides)
    enriched = {"name": key, **info, "state": status.state,
                "variant": status.variant, "reason": status.reason,
                "required": dict(status.required),
                "observed": dict(status.observed),
                "overridden": bool(status.overridden)}
    if status.state == "gated":
        return (f"ERROR: skill '{key}' is gated ({status.reason}). "
                "Enable it for this session/profile to use it.", enriched)
    record_skill_triggers(root, (key,))
    body = (str(info.get("compact_body") or "")
            if status.variant == "compact" else info["body"]).strip()
    body = body[:MAX_SKILL_CHARS]
    return (f"SKILL {key} ({info['source']}):\n{body}", enriched)


def tool_skill(index, cfg, name: str, session_overrides=None,
               profile_overrides=None, card=None, resources=None) -> str:
    if not getattr(cfg, "use_skills", True):
        return "ERROR: skills are disabled (use_skills = false)."
    text, _info = load(index.root, cfg, name,
                       session_overrides=session_overrides,
                       profile_overrides=profile_overrides, card=card,
                       resources=resources)
    return text


# ------------------------------------------------- custom skill management

def _scope_dir(root, scope: str) -> Path:
    scope = (scope or "project").strip().lower()
    if scope in ("user", "global"):
        from . import config as config_mod
        return config_mod.USER_CONFIG.parent / "skills"
    if scope != "project":
        raise ValueError(f"unknown skill scope {scope!r} (project or user)")
    if root is None:
        raise ValueError("a project root is required for scope='project'")
    return Path(root) / ".pedacito" / "skills"


def _scope_root(root, scope: str) -> Path:
    """The containment root for a scope's skill library: the project root, or
    the user config directory (the skills folder's own parent)."""
    scope = (scope or "project").strip().lower()
    if scope in ("user", "global"):
        from . import config as config_mod
        return config_mod.USER_CONFIG.parent
    return Path(root)


def _skill_path(root, scope: str, key: str) -> Path:
    """The skill file for `key` (folder layout preferred), validated: any
    symlink on the scope directory or the target is refused, and the resolved
    path must stay inside the scope's containment root (a symlinked parent
    that escapes is refused by `resolve_safe_path`)."""
    d = _scope_dir(root, scope)
    legacy = d / key / "SKILL.md"
    path = legacy if legacy.is_file() else d / f"{key}.md"
    base = _scope_root(root, scope)
    if (d.is_symlink() or (path.parent != d and path.parent.is_symlink())
            or path.is_symlink()):
        raise ValueError(f"refusing to touch a symlinked skill path: {path}")
    try:
        rel = path.relative_to(base)
    except ValueError:
        raise ValueError(f"skill path {path} lies outside {base}")
    # The scope root must exist before resolve_safe_path can prove containment
    # (a first user-scope save creates the config directory, as before).
    base.mkdir(parents=True, exist_ok=True)
    try:
        security.resolve_safe_path(base, rel)
    except (security.SecurityError, OSError, RuntimeError) as exc:
        raise ValueError(f"refusing unsafe skill path {path}: {exc}") from exc
    return path


def _validate_slug(name: str) -> str:
    key = (name or "").strip().lower()
    if not _NAME_RE.match(key):
        raise ValueError(
            f"invalid skill name {name!r}: use a slug like 'my-skill' "
            "(lowercase letters, digits, '-' and '_', starting with a "
            "letter or digit, at most 41 characters)")
    return key


def _skill_text(name: str, description: str, triggers: list[str],
                body: str, tiers: tuple[str, ...] = (),
                gate_meta: dict | None = None) -> str:
    trig = ", ".join(_parse_triggers(", ".join(triggers or [])))
    tier_line = f"tiers: {', '.join(tiers)}\n" if tiers else ""
    meta = gate_meta if isinstance(gate_meta, dict) else {}
    extra_lines = []
    if meta.get("min_tier"):
        extra_lines.append(f"min_tier: {meta['min_tier']}")
    if meta.get("min_context_tokens"):
        extra_lines.append(
            f"min_context_tokens: {int(meta['min_context_tokens'])}")
    if meta.get("min_vram_gb"):
        extra_lines.append(f"min_vram_gb: {_clean_number(meta['min_vram_gb'])}")
    if meta.get("min_tool_accuracy"):
        extra_lines.append(
            f"min_tool_accuracy: {float(meta['min_tool_accuracy'])}")
    if meta.get("min_edit_fidelity"):
        extra_lines.append(
            f"min_edit_fidelity: {float(meta['min_edit_fidelity'])}")
    if meta.get("gate_reason"):
        extra_lines.append(f"gate_reason: {meta['gate_reason']}")
    compact = str(meta.get("compact_body") or "").strip()
    body_out = body.strip()
    if compact and "\n" not in compact and "\r" not in compact:
        extra_lines.append(f"compact_body: {compact}")
    elif compact:
        body_out += "\n\n<!-- compact -->\n" + compact
    extra = ("\n".join(extra_lines) + "\n") if extra_lines else ""
    return ("---\n"
            f"name: {name}\n"
            f"description: {description}\n"
            f"triggers: {trig}\n"
            + tier_line + extra +
            "---\n\n"
            + body_out + "\n")


def save_skill(root: Path | None, *, name: str, description: str,
               triggers: list[str], body: str,
               scope: str = "project",
               tiers: list[str] | None = None,
               min_tier: str | None = None,
               min_context_tokens: int | None = None,
               min_vram_gb: float | None = None,
               min_tool_accuracy: float | None = None,
               min_edit_fidelity: float | None = None,
               compact_body: str | None = None,
               gate_reason: str | None = None) -> Path:
    """Write a custom skill file and return its path.

    `scope="project"` writes `<root>/.pedacito/skills/<name>.md`;
    `scope="user"` (or "global") writes `~/.config/pedacito/skills/<name>.md`.
    An existing folder-form skill (`<name>/SKILL.md`) in the same scope is
    updated in place so edits keep their layout. The name must be a safe
    slug; description and body must be non-empty. Optional `tiers` names the
    legacy capability tiers (SKILL_TIERS); WP-9802 gate kwargs
    (`min_tier`, `min_context_tokens`, `min_vram_gb`, `min_tool_accuracy`,
    `min_edit_fidelity`, `compact_body`, `gate_reason`) write declarative
    manifest metadata.
    """
    key = _validate_slug(name)
    description = " ".join((description or "").split())[:120]
    body = (body or "").strip()
    if not description:
        raise ValueError("a skill needs a one-line description")
    if not body:
        raise ValueError("a skill needs a checklist body")
    if len(body) > MAX_SKILL_CHARS:
        raise ValueError(f"skill body is {len(body)} chars; the cap is "
                         f"{MAX_SKILL_CHARS}")
    parsed_tiers = _parse_tiers(", ".join(str(t) for t in (tiers or [])))
    if tiers and not parsed_tiers:
        raise ValueError(
            f"unknown skill tiers {tiers!r}: choose from "
            f"{', '.join(SKILL_TIERS)}")
    parsed_min_tier = _parse_min_tier(min_tier)
    if min_tier and not parsed_min_tier:
        raise ValueError(
            f"unknown min_tier {min_tier!r}: choose from "
            f"{', '.join(SKILL_MIN_TIERS)}")
    gate_meta = {
        "min_tier": parsed_min_tier,
        "min_context_tokens": max(0, _parse_int_value(min_context_tokens, 0)),
        "min_vram_gb": max(0.0, _parse_float_value(min_vram_gb, 0.0)),
        "min_tool_accuracy": _ratio(_parse_float_value(
            min_tool_accuracy, 0.0)),
        "min_edit_fidelity": _ratio(_parse_float_value(
            min_edit_fidelity, 0.0)),
        "compact_body": str(compact_body or "").strip(),
        "gate_reason": str(gate_reason or "").strip(),
    }
    path = _skill_path(root, scope, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.write_bytes(
        path,
        _skill_text(key, description, list(triggers or []), body,
                    parsed_tiers, gate_meta).encode("utf-8"))
    return path


def delete_skill(root: Path | None, name: str,
                 scope: str = "project") -> bool:
    """Delete a custom skill file (either layout) from one scope. Built-in
    skills are immutable: with no custom file of that name, returns False.
    A custom file that shadows a built-in IS deletable (the built-in then
    shows through again)."""
    key = _validate_slug(name)
    d = _scope_dir(root, scope)
    base = _scope_root(root, scope)
    for path in (d / key / "SKILL.md", d / f"{key}.md"):
        if (d.is_symlink() or (path.parent != d and path.parent.is_symlink())
                or path.is_symlink()):
            raise ValueError(
                f"refusing to delete a symlinked skill path: {path}")
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(base)
            security.resolve_safe_path(base, rel)
        except (ValueError, security.SecurityError, OSError,
                RuntimeError) as exc:
            raise ValueError(
                f"refusing unsafe skill path {path}: {exc}") from exc
        path.unlink()
        if path.parent != d:
            try:
                path.parent.rmdir()     # only when the folder is now empty
            except OSError:
                pass
        return True
    return False


_DRAFT_SYSTEM = """\
You write Pedacito skills: short procedural checklists a coding assistant
follows for one kind of task. Reply with ONLY one JSON object, no prose and
no code fences, with exactly these keys:
  "name": a slug (lowercase letters/digits/'-'/'_', <= 41 chars)
  "description": one line, <= 120 chars, saying when to use the skill
  "triggers": 4-8 lowercase keywords or short phrases that identify the task
  "body": a numbered checklist of 3-6 concrete steps, <= 550 chars total
Rules: steps must be actionable and specific to the described domain; prefer
exact tool/API names over vague advice; never invent project facts; the body
is prompt text, not code to execute."""


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:41].strip("-")
    if not slug or not _NAME_RE.match(slug):
        return "custom-skill"
    return slug


def draft_skill_with_llm(client, prompt: str) -> dict:
    """Turn a one-sentence description into {name, description, triggers,
    body} using the active model. Raises ValueError on an empty prompt or a
    reply that is not usable skill JSON."""
    prompt = " ".join((prompt or "").split())
    if not prompt:
        raise ValueError("describe what the skill should teach first")
    text = client.chat(
        [{"role": "system", "content": _DRAFT_SYSTEM},
         {"role": "user", "content": f"Write a skill for: {prompt}"}],
        max_tokens=700, stream=False, disable_thinking=True)
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("the model did not return skill JSON; try again")
    try:
        data = json.loads(raw[start:end + 1])
    except ValueError as e:
        raise ValueError(f"the model returned invalid skill JSON: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("the model returned invalid skill JSON (not an object)")
    name = _slugify(str(data.get("name") or prompt[:41]))
    description = " ".join(str(data.get("description") or "").split())[:120]
    if not description:
        description = f"Procedure for: {prompt}"[:120]
    triggers = data.get("triggers") or []
    if isinstance(triggers, str):
        triggers = triggers.split(",")
    triggers = _parse_triggers(", ".join(str(t) for t in triggers))[:12]
    body = str(data.get("body") or "").strip()
    if not body:
        raise ValueError("the model returned an empty skill body; try again")
    if len(body) > MAX_BUILTIN_BODY_CHARS:
        body = body[:MAX_BUILTIN_BODY_CHARS].rsplit("\n", 1)[0].rstrip() \
            or body[:MAX_BUILTIN_BODY_CHARS]
    return {"name": name, "description": description,
            "triggers": triggers, "body": body}
