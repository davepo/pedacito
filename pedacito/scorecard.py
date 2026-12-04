"""Stratified multi-language model scorecard (WP-5205).

    pdc bench --scorecard --out scorecard.json     # measure the active model
    pdc bench --scorecard --dry-run --json         # the stratified plan, offline
    pdc scorecard render scorecard.json            # Markdown summary, offline

One deterministic ``scorecard.json`` (schema_version 1) stratified by model
class (``SCORECARD_TIERS``: 4b-9b, 24b-32b-moe, hosted-frontier) and language
(``SCORECARD_LANGUAGES``: python, typescript, rust, go). Entries aggregate
per-task run records -- pass rate, first-apply-clean rate, median tokens and
seconds, KV-cache hit percentage -- and are sorted canonically so a
regenerated card is diff-friendly.

The artifact is offline and local: ``build_scorecard`` is a pure aggregation,
``write_scorecard`` persists atomically through ``fileio.write_bytes`` after
schema validation and a secret scan, and ``render_scorecard_markdown`` prints
an ASCII-safe summary table. Execution (``run_scorecard``) uses the
multi-language rubric descriptors in ``pedacito.benchmarks`` and an injectable
runner, so unit tests never need a live model server or a language toolchain.

This is a different artifact from the eval A/B scorecard in
``pedacito.evalrun`` (``pdc eval --scorecard`` / ``pdc bench compare``): that
one gates two runs of the same corpus; this one stratifies results across
model classes and languages.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

from . import fileio, security

SCHEMA_VERSION = 1
# `SCORECARD_TIERS` remains the legacy schema-v1 canonical so reads/writes stay
# fully backwards compatible; the open-ended bands (below) are accepted on
# input via `normalize_scorecard_tier` and normalized to the legacy canonical
# on write. `SCORECARD_BANDS` exposes the `tiers.py` open-ended bands.
SCORECARD_TIERS = ("4b-9b", "24b-32b-moe", "hosted-frontier")
SCORECARD_BANDS = ("<=14b", "15b-39b", "40b+", "hosted")
SCORECARD_LANGUAGES = ("python", "typescript", "rust", "go")

# Open-ended band -> legacy schema-v1 tier alias (read/validation).
_BAND_TO_TIER = {
    "<=14b": "4b-9b",
    "15b-39b": "24b-32b-moe",
    "40b+": "24b-32b-moe",
    "hosted": "hosted-frontier",
}
# Legacy tier -> open-ended band (for band-aware reporting).
_TIER_TO_BAND = {
    "tiny": "<=14b", "small": "<=14b",
    "medium": "15b-39b", "large": "40b+",
    "local-moe": "15b-39b", "hosted": "hosted",
}

# Config/profile capability tier -> scorecard model class.
_TIER_MAP = {
    "tiny": "4b-9b",
    "small": "4b-9b",
    "medium": "24b-32b-moe",
    "large": "24b-32b-moe",
    "local-moe": "24b-32b-moe",
    "hosted": "hosted-frontier",
}

_ENTRY_KEYS = ("tier", "model", "language", "tasks_total", "tasks_passed",
               "pass_rate", "first_apply_clean_rate", "median_tokens",
               "median_seconds", "kv_cache_hit_pct")


class ScorecardError(ValueError):
    """A scorecard is invalid, incomparable, or cannot be written/read."""


def _reject_nonfinite(token: str):
    raise ValueError(f"non-finite number {token} is not allowed")


def scorecard_tier(cfg) -> str:
    """The scorecard class of the active model ('' when no tier is set).
    Resolved through the config package at call time (monkeypatch-safe)."""
    try:
        from .config import endpoints as _endpoints
        tier = str(_endpoints.effective_tier(cfg) or "").strip().lower()
    except Exception:
        tier = str(getattr(cfg, "active_tier", "")
                   or getattr(cfg, "tier", "") or "").strip().lower()
    return _TIER_MAP.get(tier, "")


def normalize_scorecard_tier(name) -> str:
    """The legacy canonical tier for any accepted name (legacy or open-ended
    band). ``''`` when unknown, so callers can reject a typo."""
    n = str(name or "").strip().lower()
    if n in SCORECARD_TIERS:
        return n
    return _BAND_TO_TIER.get(n, "")


def scorecard_band(cfg) -> str:
    """The open-ended band (``<=14b``/``15b-39b``/``40b+``/``hosted``) of the
    active model, resolved through ``tiers.resolve_model_band``."""
    try:
        from . import tiers
        return tiers.resolve_model_band(cfg).band
    except Exception:
        tier = str(getattr(cfg, "active_tier", "")
                   or getattr(cfg, "tier", "") or "").strip().lower()
        return _TIER_TO_BAND.get(tier, "")


def _parse_scorecard_tiers(raw) -> tuple[str, ...]:
    """Parse a tier selection accepting open-ended bands AND legacy aliases,
    returning the legacy canonical set (order follows `SCORECARD_TIERS`)."""
    if raw is None:
        return tuple(SCORECARD_TIERS)
    parts = raw.split(",") if isinstance(raw, str) else [str(x) for x in raw]
    wanted: set[str] = set()
    for part in parts:
        part = part.strip().lower()
        if not part:
            continue
        canonical = normalize_scorecard_tier(part)
        if not canonical:
            raise ScorecardError(
                f"unknown tier {part!r}; choose from "
                f"{', '.join(SCORECARD_TIERS)} or "
                f"{', '.join(SCORECARD_BANDS)}")
        wanted.add(canonical)
    return tuple(name for name in SCORECARD_TIERS if name in wanted)


def parse_selection(raw, canonical: tuple[str, ...], label: str) -> tuple[str, ...]:
    """Parse a ``--tiers``/``--languages`` value (comma-separated string or
    iterable of names) against the canonical set. Empty/None means the full
    canonical set; an unknown name raises ScorecardError. Order follows the
    canonical tuple (deterministic)."""
    if raw is None:
        return tuple(canonical)
    parts = raw.split(",") if isinstance(raw, str) else [str(x) for x in raw]
    wanted = {part.strip().lower() for part in parts if part and part.strip()}
    if not wanted:
        return tuple(canonical)
    unknown = sorted(wanted - set(canonical))
    if unknown:
        raise ScorecardError(
            f"unknown {label}(s): {', '.join(unknown)}; "
            f"choose from {', '.join(canonical)}")
    return tuple(name for name in canonical if name in wanted)


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _version() -> str:
    try:
        from . import __version__
        return str(__version__)
    except Exception:
        return ""


def _entry(tier: str, model: str, language: str, runs: list[dict]) -> dict:
    total = len(runs)
    passed = sum(1 for r in runs if r.get("passed"))
    clean = sum(1 for r in runs if r.get("first_apply_clean"))
    tokens = [int(r.get("tokens", 0) or 0) for r in runs]
    seconds = [float(r.get("seconds", 0) or 0) for r in runs]
    kv = [float(r.get("kv_cache_hit_pct", 0) or 0) for r in runs]
    return {
        "tier": tier,
        "model": str(model or ""),
        "language": language,
        "tasks_total": total,
        "tasks_passed": passed,
        "pass_rate": round(passed / total, 3) if total else 0.0,
        "first_apply_clean_rate": round(clean / total, 3) if total else 0.0,
        "median_tokens": int(statistics.median(tokens)) if tokens else 0,
        "median_seconds": round(statistics.median(seconds), 1) if seconds else 0.0,
        "kv_cache_hit_pct": round(sum(kv) / len(kv), 1) if kv else 0.0,
    }


def build_scorecard(runs=(), *, tiers=SCORECARD_TIERS,
                    languages=SCORECARD_LANGUAGES,
                    generated_at: str | None = None,
                    pedacito_version: str | None = None) -> dict:
    """Aggregate per-task run records into the schema-v1 scorecard dict.

    Each run is a dict with ``tier`` (a SCORECARD_TIERS name), ``model``,
    ``language`` (a SCORECARD_LANGUAGES name), ``passed`` and optionally
    ``first_apply_clean``, ``tokens``, ``seconds``, ``kv_cache_hit_pct``
    (the row shape ``benchmarks.run_rubric_task`` returns, plus the stratum).
    Runs outside the selected tiers/languages are filtered out. Entries are
    sorted by canonical tier order, then language order, then model name, so
    the same runs always produce the same card. No runs -> no entries.
    """
    tiers = _parse_scorecard_tiers(tiers)
    languages = parse_selection(languages, SCORECARD_LANGUAGES, "language")
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for run in runs or ():
        if not isinstance(run, dict):
            raise ScorecardError("a scorecard run must be an object")
        raw_tier = str(run.get("tier") or "").strip().lower()
        tier = normalize_scorecard_tier(raw_tier)
        if not tier:
            raise ScorecardError(f"unknown scorecard tier: {raw_tier!r}")
        language = str(run.get("language") or "").strip().lower()
        if language not in SCORECARD_LANGUAGES:
            raise ScorecardError(f"unknown scorecard language: {language!r}")
        if tier not in tiers or language not in languages:
            continue
        model = str(run.get("model") or "")
        groups.setdefault((tier, model, language), []).append(run)
    tier_idx = {t: i for i, t in enumerate(SCORECARD_TIERS)}
    lang_idx = {lang: i for i, lang in enumerate(SCORECARD_LANGUAGES)}
    entries = [
        _entry(tier, model, language, rows)
        for (tier, model, language), rows in sorted(
            groups.items(),
            key=lambda kv: (tier_idx[kv[0][0]], lang_idx[kv[0][2]], kv[0][1]))
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": str(generated_at or _now_stamp()),
        "pedacito_version": str(pedacito_version or _version()),
        "tiers": list(tiers),
        "languages": list(languages),
        "entries": entries,
    }


def plan_scorecard(tiers=SCORECARD_TIERS, languages=SCORECARD_LANGUAGES, *,
                   model: str = "", active_tier: str | None = None,
                   generated_at: str | None = None) -> dict:
    """The dry-run matrix: one zeroed entry (tasks_total 0) per selected
    (tier, language), showing the stratification a real run would fill. The
    configured model name appears only on its own tier's entries; nothing
    was measured."""
    tiers = _parse_scorecard_tiers(tiers)
    languages = parse_selection(languages, SCORECARD_LANGUAGES, "language")
    entries = [_entry(tier, model if tier == active_tier else "", language, [])
               for tier in tiers for language in languages]
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": str(generated_at or _now_stamp()),
        "pedacito_version": _version(),
        "tiers": list(tiers),
        "languages": list(languages),
        "entries": entries,
    }


def validate_scorecard(data) -> list[str]:
    """Every reason `data` is not a complete schema-v1 scorecard ([] = ok)."""
    if not isinstance(data, dict):
        return ["scorecard must be a JSON object"]
    errors: list[str] = []
    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    for key in ("generated_at", "pedacito_version"):
        if not isinstance(data.get(key), str):
            errors.append(f"{key} must be a string")
    tiers = data.get("tiers")
    languages = data.get("languages")
    if not isinstance(tiers, list) or not all(
            isinstance(t, str) and normalize_scorecard_tier(t) for t in tiers):
        errors.append(f"tiers must be a list of {', '.join(SCORECARD_TIERS)}"
                      f" (or {', '.join(SCORECARD_BANDS)})")
        tiers = []
    else:
        tiers = [normalize_scorecard_tier(t) for t in tiers]
    if not isinstance(languages, list) or not all(
            isinstance(lang, str) and lang in SCORECARD_LANGUAGES
            for lang in languages):
        errors.append("languages must be a list of "
                      + ", ".join(SCORECARD_LANGUAGES))
        languages = []
    entries = data.get("entries")
    if not isinstance(entries, list):
        errors.append("entries must be a list")
        return errors
    for n, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"entries[{n}] must be an object")
            continue
        missing = [k for k in _ENTRY_KEYS if k not in entry]
        if missing:
            errors.append(f"entries[{n}] missing keys: {', '.join(missing)}")
            continue
        entry_tier = normalize_scorecard_tier(entry.get("tier"))
        if not entry_tier or entry_tier not in tiers:
            errors.append(f"entries[{n}] tier {entry.get('tier')!r} not in tiers")
        if entry["language"] not in languages:
            errors.append(
                f"entries[{n}] language {entry['language']!r} not in languages")
        if not isinstance(entry["model"], str):
            errors.append(f"entries[{n}] model must be a string")
        total, passed = entry["tasks_total"], entry["tasks_passed"]
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            errors.append(f"entries[{n}] tasks_total must be an int >= 0")
        if (not isinstance(passed, int) or isinstance(passed, bool)
                or passed < 0 or (isinstance(total, int) and passed > total)):
            errors.append(
                f"entries[{n}] tasks_passed must be an int in 0..tasks_total")
        for key in ("pass_rate", "first_apply_clean_rate"):
            value = entry[key]
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or not 0.0 <= float(value) <= 1.0):
                errors.append(f"entries[{n}] {key} must be a rate in [0, 1]")
        if (not isinstance(entry["median_tokens"], int)
                or isinstance(entry["median_tokens"], bool)
                or entry["median_tokens"] < 0):
            errors.append(f"entries[{n}] median_tokens must be an int >= 0")
        secs = entry["median_seconds"]
        if (not isinstance(secs, (int, float)) or isinstance(secs, bool)
                or secs < 0):
            errors.append(f"entries[{n}] median_seconds must be a number >= 0")
        kv = entry["kv_cache_hit_pct"]
        if (not isinstance(kv, (int, float)) or isinstance(kv, bool)
                or not 0.0 <= float(kv) <= 100.0):
            errors.append(
                f"entries[{n}] kv_cache_hit_pct must be a percentage in [0, 100]")
    return errors


def write_scorecard(path, data) -> Path:
    """Validate, secret-scan and atomically write the scorecard JSON.
    Returns the written path; raises ScorecardError on an invalid card or a
    detected secret (nothing is written in either case)."""
    errors = validate_scorecard(data)
    if errors:
        raise ScorecardError("invalid scorecard: " + "; ".join(errors))
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if security.scan_text_for_secrets(text):
        raise ScorecardError(
            "refusing to write scorecard: a detected secret is present")
    target = Path(path)
    fileio.write_bytes(target, text.encode("utf-8"))
    return target


def load_scorecard(path) -> dict:
    """Read and validate a scorecard file (NaN/Infinity refused)."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ScorecardError(f"cannot read scorecard {path}: {exc}") from exc
    try:
        data = json.loads(text, parse_constant=_reject_nonfinite)
    except ValueError as exc:
        raise ScorecardError(f"invalid scorecard JSON in {path}: {exc}") from exc
    errors = validate_scorecard(data)
    if errors:
        raise ScorecardError(f"invalid scorecard {path}: " + "; ".join(errors))
    return data


def render_scorecard_markdown(data) -> str:
    """A clean, ASCII-safe Markdown summary table for a scorecard dict
    (``pdc scorecard render``). No Unicode glyphs: cp1252 consoles are safe."""
    errors = validate_scorecard(data)
    if errors:
        raise ScorecardError("invalid scorecard: " + "; ".join(errors))
    lines = [
        "# Pedacito scorecard (schema v{})".format(data["schema_version"]),
        "",
        "Generated: {} | Pedacito {}".format(
            data["generated_at"], data["pedacito_version"]),
        "",
        "| Tier | Model | Language | Passed | Pass rate | First-apply clean "
        "| Median tokens | Median seconds | KV cache hit |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    entries = data.get("entries") or []
    if not entries:
        lines.append("")
        lines.append("(no entries yet)")
        return "\n".join(lines) + "\n"
    tier_idx = {t: i for i, t in enumerate(SCORECARD_TIERS)}
    lang_idx = {lang: i for i, lang in enumerate(SCORECARD_LANGUAGES)}
    for entry in sorted(entries, key=lambda e: (
            tier_idx.get(e["tier"], 99), lang_idx.get(e["language"], 99),
            e["model"])):
        model = entry["model"] or "(unset)"
        lines.append(
            "| {} | {} | {} | {}/{} | {:.1f}% | {:.1f}% | {} | {:.1f} "
            "| {:.1f}% |".format(
                entry["tier"], model.replace("|", "\\|"), entry["language"],
                entry["tasks_passed"], entry["tasks_total"],
                entry["pass_rate"] * 100, entry["first_apply_clean_rate"] * 100,
                entry["median_tokens"], entry["median_seconds"],
                entry["kv_cache_hit_pct"]))
    return "\n".join(lines) + "\n"


def run_scorecard(cfg, client, *, tiers=SCORECARD_TIERS,
                  languages=SCORECARD_LANGUAGES, runner=None,
                  log=None) -> dict:
    """Measure the active model across the selected languages' rubrics and
    return its scorecard. The active profile's capability tier selects the
    stratum (tiny/small -> 4b-9b, medium/large/local-moe -> 24b-32b-moe,
    hosted -> hosted-frontier); a model with no tier, or one outside the
    selected tiers, raises ScorecardError.

    `runner` is injectable for tests/dry runs: it receives one
    ``benchmarks.LanguageRubric`` and returns a run row (passed,
    first_apply_clean, tokens, seconds, kv_cache_hit_pct). The default runs
    ``benchmarks.run_rubric_task`` -- offline scoring, no language toolchain.
    """
    tiers = _parse_scorecard_tiers(tiers)
    languages = parse_selection(languages, SCORECARD_LANGUAGES, "language")
    active = scorecard_tier(cfg)
    if not active:
        raise ScorecardError(
            "the active model has no capability tier; set tier in its "
            "profile (tiny, small, medium, large, local-moe or hosted)")
    if active not in tiers:
        raise ScorecardError(
            f"the active model's scorecard tier '{active}' is not among the "
            f"selected tiers ({', '.join(tiers)})")
    from . import benchmarks

    if runner is None:
        def runner(rubric):
            return benchmarks.run_rubric_task(
                rubric, cfg, client, files=rubric.fixture)

    model = str(getattr(cfg, "model", "") or "")
    runs: list[dict] = []
    for language in languages:
        for rubric in benchmarks.language_rubrics(language):
            if log is not None:
                try:
                    log(f"scorecard: {language}/{rubric.id} ({rubric.title})")
                except Exception:
                    pass
            row = dict(runner(rubric) or {})
            row.update(tier=active, model=model, language=language)
            runs.append(row)
    return build_scorecard(runs, tiers=tiers, languages=languages)


__all__ = [
    "SCHEMA_VERSION", "SCORECARD_LANGUAGES", "SCORECARD_TIERS",
    "SCORECARD_BANDS", "normalize_scorecard_tier", "scorecard_band",
    "ScorecardError", "build_scorecard", "load_scorecard", "parse_selection",
    "plan_scorecard", "render_scorecard_markdown", "run_scorecard",
    "scorecard_tier", "validate_scorecard", "write_scorecard",
]