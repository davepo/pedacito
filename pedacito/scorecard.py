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

Eval Harness v3 (WP-9018) adds pure aggregation primitives shared by both
artifacts: dense sub-criterion scoring (``dense_metrics``), multi-trial
reliability bars (``reliability_metrics``), 5-bucket token cost accounting
(``derive_token_buckets`` / ``aggregate_token_costs``), the ``min_delta``
noise-margin promotion gate (``compare_scorecards``) and multi-judge panel
averaging (``multi_judge_score``).
"""

from __future__ import annotations

import itertools
import json
import math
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
    """Every reason `data` is not a complete scorecard ([] = ok).

    Schema v1 is the stratified multi-language card this module produces;
    a schema-v2 card is the eval-run card produced by ``evalrun`` and is
    validated by that module's stricter corpus-aware validator, so the
    renderer and readers accept exactly what either producer emits."""
    if not isinstance(data, dict):
        return ["scorecard must be a JSON object"]
    version = data.get("schema_version")
    if isinstance(version, int) and not isinstance(version, bool) \
            and version == 2:
        from . import evalrun
        return evalrun.validate_scorecard(data)
    errors: list[str] = []
    if not isinstance(version, int) or isinstance(version, bool) \
            or version != SCHEMA_VERSION:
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


def _rate_cell(obj) -> tuple[str, str, str]:
    """(passed, total, rendered rate) for a denominator-bearing rate dict."""
    if not isinstance(obj, dict):
        return "-", "-", "-"
    num = obj.get("numerator")
    den = obj.get("denominator")
    rate = obj.get("rate")
    passed = str(num) if isinstance(num, int) else "-"
    total = str(den) if isinstance(den, int) else "-"
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        rendered = f"{float(rate) * 100:.1f}%"
    else:
        rendered = "n/a"
    return passed, total, rendered


def _render_scorecard_v2_markdown(data: dict) -> str:
    """ASCII-safe Markdown for a schema-v2 eval scorecard."""
    lines = [
        "# Pedacito scorecard (schema v2)",
        "",
        "Model: {} | Provider: {} | Harness: {}".format(
            data.get("model", ""), data.get("provider", ""),
            data.get("harness_version", "")),
        "Corpus: {} | Seeds: {}".format(
            data.get("corpus_id", ""),
            ", ".join(str(s) for s in (data.get("seeds") or []))),
        "",
        "| Metric | Passed | Total | Rate |",
        "|---|---|---|---|",
    ]
    summary = data.get("summary") if isinstance(data.get("summary"), dict) \
        else {}
    for key in ("pass", "first_apply_clean"):
        passed, total, rate = _rate_cell(summary.get(key))
        lines.append(f"| {key} | {passed} | {total} | {rate} |")
    by_stratum = summary.get("by_stratum")
    if isinstance(by_stratum, dict) and by_stratum:
        lines.extend([
            "",
            "| Stratum | Runnable | Rows | Passed | Pass rate |",
            "|---|---|---|---|---|",
        ])
        for name in sorted(by_stratum):
            info = by_stratum[name]
            if not isinstance(info, dict):
                continue
            passed, _total, rate = _rate_cell(info.get("pass"))
            lines.append(
                f"| {name} | {'yes' if info.get('runnable') else 'no'} "
                f"| {info.get('rows', '-')} | {passed} | {rate} |")
    return "\n".join(lines) + "\n"


def render_scorecard_markdown(data) -> str:
    """A clean, ASCII-safe Markdown summary table for a scorecard dict
    (``pdc scorecard render``). Accepts both schema v1 (stratified) and
    schema v2 (eval run) cards. No Unicode glyphs: cp1252 consoles are safe."""
    errors = validate_scorecard(data)
    if errors:
        raise ScorecardError("invalid scorecard: " + "; ".join(errors))
    if data.get("schema_version") == 2:
        return _render_scorecard_v2_markdown(data)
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
            tier_idx.get(normalize_scorecard_tier(e["tier"]), 99),
            lang_idx.get(e["language"], 99), e["model"])):
        model = entry["model"] or "(unset)"
        tier = normalize_scorecard_tier(entry["tier"]) or entry["tier"]
        lines.append(
            "| {} | {} | {} | {}/{} | {:.1f}% | {:.1f}% | {} | {:.1f} "
            "| {:.1f}% |".format(
                tier, model.replace("|", "\\|"), entry["language"],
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


# ------------------------------------------------- Eval Harness v3 (WP-9018)
# Dense sub-criterion scoring, multi-trial reliability bars, 5-bucket token
# cost accounting, the `min_delta` noise-margin promotion gate and multi-judge
# panel averaging. Everything here is pure, deterministic stdlib aggregation
# over row dicts, so it works offline on runner rows, eval reports and
# schema-v2 scorecards alike. The hallucination flags are the seam WP-9019's
# `grounding_gate.py` fills in; until then they default to zero.

DEFAULT_RELIABILITY_TRIALS = 3
COST_BUCKETS = ("input", "cache_hit", "cache_write", "reasoning", "answer")


def normalize_criteria(row: dict) -> list[dict]:
    """A task row's sub-criteria as ``{name, passed, weight}`` dicts. A row
    without explicit criteria falls back to one binary criterion carrying the
    row's ``passed`` flag, so dense scoring degrades gracefully to pass@1."""
    if not isinstance(row, dict):
        raise ScorecardError("a scored task row must be an object")
    raw = row.get("criteria")
    if raw is None or (isinstance(raw, (list, tuple)) and not raw):
        return [{"name": "task_passed", "passed": bool(row.get("passed")),
                 "weight": 1.0}]
    if not isinstance(raw, (list, tuple)):
        raise ScorecardError("criteria must be a list of objects")
    out: list[dict] = []
    for i, c in enumerate(raw):
        if not isinstance(c, dict):
            raise ScorecardError(f"criteria[{i}] must be an object")
        name = c.get("name") or f"criterion_{i + 1}"
        if not isinstance(name, str):
            raise ScorecardError(f"criteria[{i}] name must be a string")
        passed = c.get("passed", False)
        if not isinstance(passed, bool):
            raise ScorecardError(f"criteria[{i}] passed must be a boolean")
        weight = c.get("weight", 1.0)
        if not isinstance(weight, (int, float)) or isinstance(weight, bool) \
                or not math.isfinite(weight) or weight <= 0:
            raise ScorecardError(f"criteria[{i}] weight must be a number > 0")
        out.append({"name": name, "passed": passed, "weight": float(weight)})
    return out


def _hallucination_counts(row: dict) -> tuple[int, int]:
    """(material, minor) hallucination counts: the explicit flags when given,
    else derived from `hallucination_findings` entries classified as material
    or minor (WP-9019's grounding gate writes either shape)."""
    findings = row.get("hallucination_findings") or []
    if not isinstance(findings, (list, tuple)):
        raise ScorecardError("hallucination_findings must be a list")

    def classified(f, kind: str) -> bool:
        if not isinstance(f, dict):
            return False
        if f.get(kind) is True:
            return True
        return any(str(f.get(key, "")).strip().lower() == kind
                   for key in ("severity", "classification", "kind"))

    material = row.get("material_hallucinations")
    if material is None:
        material = sum(1 for f in findings if classified(f, "material"))
    minor = row.get("minor_hallucinations")
    if minor is None:
        minor = sum(1 for f in findings if classified(f, "minor"))
    for name, value in (("material_hallucinations", material),
                        ("minor_hallucinations", minor)):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ScorecardError(f"{name} must be an int >= 0")
    return int(material), int(minor)


def _row_all_pass(row: dict) -> bool:
    return all(c["passed"] for c in normalize_criteria(row))


def dense_metrics(rows) -> dict:
    """Dense sub-criterion rates over task rows (one trial each):

    * ``all_pass_rate`` -- classic binary pass@1 (every criterion passed);
    * ``pooled_criterion_pass_rate`` -- passed criterion weight / total
      criterion weight pooled over every task: the smooth hill-climbing
      gradient for `pdc evolve`;
    * ``hallucination_gated_all_pass_rate`` -- all criteria passed AND zero
      material hallucinations;
    * ``near_pass`` -- share of tasks missing 0, <=1 or <=2 criteria.
    """
    rows = list(rows or [])
    n = len(rows)
    passed_w = total_w = 0.0
    all_pass = gated = 0
    missing_counts: list[int] = []
    for r in rows:
        crit = normalize_criteria(r)
        total_w += sum(c["weight"] for c in crit)
        passed_w += sum(c["weight"] for c in crit if c["passed"])
        missing = sum(1 for c in crit if not c["passed"])
        material, _minor = _hallucination_counts(r)
        ok = missing == 0
        all_pass += ok
        gated += ok and material == 0
        missing_counts.append(missing)

    def rate(k: int) -> float:
        return round(k / n, 4) if n else 0.0

    return {
        "all_pass_rate": rate(all_pass),
        "pooled_criterion_pass_rate":
            round(passed_w / total_w, 4) if total_w > 0 else 0.0,
        "hallucination_gated_all_pass_rate": rate(gated),
        "near_pass": {
            "missing_0": rate(all_pass),
            "missing_le_1": rate(sum(1 for m in missing_counts if m <= 1)),
            "missing_le_2": rate(sum(1 for m in missing_counts if m <= 2)),
        },
    }


def reliability_metrics(rows, *, trials: int | None = None) -> dict:
    """Multi-trial reliability bars over rows grouped by task id.

    ``all_n_pass_rate`` is the overnight reliability bar (the task passed ALL
    its N trials); ``at_least_1_pass_rate`` is the pass@N ceiling. With an
    explicit `trials` count a task measured fewer times fail closed: missing
    trials are never counted as passes. ``per_task`` carries
    ``pass_count / trials`` stability stats and ``flakes`` lists the tasks
    that passed some but not all trials.
    """
    if trials is not None and (not isinstance(trials, int)
                               or isinstance(trials, bool) or trials < 1):
        raise ScorecardError("trials must be an int >= 1")
    groups: dict[str, list[dict]] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            raise ScorecardError("a scored task row must be an object")
        tid = str(r.get("id") or "")
        if tid:
            groups.setdefault(tid, []).append(r)
    per_task: dict[str, dict] = {}
    flakes: list[str] = []
    all_n = at_least_1 = max_trials = 0
    for tid in sorted(groups):
        rs = groups[tid]
        passes = sum(1 for r in rs if _row_all_pass(r))
        n = trials if trials is not None else len(rs)
        max_trials = max(max_trials, len(rs))
        per_task[tid] = {"pass_count": passes, "trials": n,
                         "stability": round(passes / n, 4) if n else 0.0}
        if passes >= 1:
            at_least_1 += 1
        if len(rs) >= n and passes == len(rs):
            all_n += 1
        if 0 < passes < len(rs):
            flakes.append(tid)
    t = len(groups)
    return {
        "trials": trials if trials is not None else max_trials,
        "tasks": t,
        "all_n_pass_rate": round(all_n / t, 4) if t else 0.0,
        "at_least_1_pass_rate": round(at_least_1 / t, 4) if t else 0.0,
        "per_task": per_task,
        "flakes": flakes,
    }


def _token_count(value, where: str) -> int:
    if value is None:
        return 0
    if not isinstance(value, (int, float)) or isinstance(value, bool) \
            or not math.isfinite(value):
        raise ScorecardError(f"{where} must be a finite number, got {value!r}")
    return max(0, int(value))


def _cost_number(value, where: str) -> float:
    if value is None:
        return 0.0
    if not isinstance(value, (int, float)) or isinstance(value, bool) \
            or not math.isfinite(value) or value < 0:
        raise ScorecardError(f"{where} must be a finite number >= 0, "
                             f"got {value!r}")
    return float(value)


def derive_token_buckets(row: dict) -> dict:
    """The 5-bucket token breakdown of one task row: ``input`` (non-cached
    prompt), ``cache_hit`` (prompt cache reads), ``cache_write`` (prompt cache
    creation), ``reasoning`` (thinking output) and ``answer`` (visible answer
    / tool output). Explicit ``token_buckets`` win; missing buckets derive
    from the legacy counters: ``input = max(0, prompt_tokens - cache_hit -
    cache_write)`` and ``answer = max(0, completion_tokens - reasoning)``."""
    if not isinstance(row, dict):
        raise ScorecardError("a scored task row must be an object")
    explicit = row.get("token_buckets") or {}
    if not isinstance(explicit, dict):
        raise ScorecardError("token_buckets must be an object")
    prompt = _token_count(row.get("prompt_tokens"), "prompt_tokens")
    completion = _token_count(row.get("completion_tokens"), "completion_tokens")
    cache_hit = _token_count(explicit.get("cache_hit", row.get("cached_tokens")),
                             "cache_hit")
    cache_write = _token_count(
        explicit.get("cache_write", row.get("cache_write_tokens")), "cache_write")
    reasoning = _token_count(explicit.get("reasoning", row.get("reasoning_tokens")),
                             "reasoning")
    inp = _token_count(explicit["input"], "input") if "input" in explicit \
        else max(0, prompt - cache_hit - cache_write)
    answer = _token_count(explicit["answer"], "answer") if "answer" in explicit \
        else max(0, completion - reasoning)
    return {"input": inp, "cache_hit": cache_hit, "cache_write": cache_write,
            "reasoning": reasoning, "answer": answer}


def aggregate_token_costs(rows, *, prices: dict | None = None) -> dict:
    """Run-level 5-bucket token and USD accounting over task rows.

    ``cost_usd`` sums the rows' measured spend. Per-bucket USD is reported
    when the rows carry explicit ``cost_buckets``, or when `prices` (USD per
    1k tokens per bucket) is supplied; otherwise ``cost_buckets`` is None --
    bucket prices differ (cache reads are cheap), so a proportional split of
    the total would invent numbers. ``per_task`` keeps each row's breakdown.
    """
    if prices is not None:
        if not isinstance(prices, dict):
            raise ScorecardError("prices must be an object of bucket -> USD/1k")
        for k, v in prices.items():
            if k not in COST_BUCKETS:
                raise ScorecardError(f"unknown cost bucket {k!r}")
            if not isinstance(v, (int, float)) or isinstance(v, bool) \
                    or not math.isfinite(v) or v < 0:
                raise ScorecardError(f"prices[{k!r}] must be a number >= 0")
    buckets = {b: 0 for b in COST_BUCKETS}
    cost_buckets = {b: 0.0 for b in COST_BUCKETS}
    cost_usd = 0.0
    have_bucket_costs = False
    per_task: list[dict] = []
    for r in rows or []:
        b = derive_token_buckets(r)
        for k in COST_BUCKETS:
            buckets[k] += b[k]
        raw_cost = r.get("cost_usd", 0)
        cost = _cost_number(raw_cost, "cost_usd")
        cost_usd += cost
        explicit = r.get("cost_buckets") or {}
        if explicit:
            if not isinstance(explicit, dict):
                raise ScorecardError("cost_buckets must be an object")
            have_bucket_costs = True
            for k in COST_BUCKETS:
                cost_buckets[k] += _cost_number(explicit.get(k),
                                                f"cost_buckets[{k}]")
        elif prices:
            have_bucket_costs = True
            for k in COST_BUCKETS:
                cost_buckets[k] += b[k] / 1000.0 * float(prices.get(k, 0) or 0)
        per_task.append({"id": str(r.get("id") or ""), "buckets": b,
                         "cost_usd": round(cost, 6)})
    return {
        "buckets": buckets,
        "total_tokens": sum(buckets.values()),
        "cost_usd": round(cost_usd, 6),
        "cost_buckets": {k: round(v, 6) for k, v in cost_buckets.items()}
        if have_bucket_costs else None,
        "per_task": per_task,
    }


def summary_metric(data, metric: str) -> float:
    """One scalar metric from a summary dict, an `eval --out` report or a
    schema-v2 scorecard. Nested rate objects (``{"rate": ...}``) are unwrapped,
    legacy aliases (``pass_rate``) fill in for the v3 names, and a report with
    rows but no pre-computed metric is aggregated on the fly."""
    if not isinstance(data, dict):
        raise ScorecardError("a scorecard/report must be a JSON object")
    s = data.get("summary") if isinstance(data.get("summary"), dict) else data
    v = s.get(metric)
    if v is None:
        aliases = {
            "pooled_criterion_pass_rate": ("all_pass_rate", "pass_rate"),
            "all_pass_rate": ("pass_rate",),
            "hallucination_gated_all_pass_rate": ("all_pass_rate", "pass_rate"),
        }
        for alt in aliases.get(metric, ()):
            if s.get(alt) is not None:
                v = s[alt]
                break
    if isinstance(v, dict):
        v = v.get("rate")
    if v is None and metric in ("all_pass_rate", "pass_rate") \
            and isinstance(s.get("pass"), dict):
        v = s["pass"].get("rate")
    if v is None:
        rows = data.get("rows") or s.get("rows")
        if rows:
            v = dense_metrics(rows).get(metric)
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        raise ScorecardError(f"metric {metric!r} is not available in this "
                             "scorecard/report")
    return float(v)


def compare_scorecards(baseline: dict, candidate: dict, *,
                       min_delta: float = 0.02,
                       metric: str = "pooled_criterion_pass_rate",
                       max_regression: float = 0.0) -> dict:
    """The `min_delta` noise-margin promotion gate (WP-9018).

    A candidate is promoted only when `metric` improves by at least
    `min_delta` over the baseline AND the hallucination-gated all-pass rate
    does not regress by more than `max_regression`. Inputs may be summary
    dicts, `eval --out` reports or schema-v2 scorecards. Returns
    ``{promoted, delta, min_delta, reason, regressions, hallucination_blocked,
    ...}``; nothing is mutated.
    """
    for name, value in (("min_delta", min_delta), ("max_regression", max_regression)):
        if not isinstance(value, (int, float)) or isinstance(value, bool) \
                or not math.isfinite(value) or value < 0:
            raise ScorecardError(f"{name} must be a finite number >= 0, "
                                 f"got {value!r}")
    if not isinstance(metric, str) or not metric.strip():
        raise ScorecardError("metric must be a non-empty string")
    b = summary_metric(baseline, metric)
    c = summary_metric(candidate, metric)
    delta = c - b
    regressions: list[str] = []
    hallucination_blocked = False
    try:
        bh = summary_metric(baseline, "hallucination_gated_all_pass_rate")
        ch = summary_metric(candidate, "hallucination_gated_all_pass_rate")
    except ScorecardError:
        bh = ch = None        # unmeasured on a side: the gate cannot fire
    if bh is not None and ch is not None \
            and bh - ch > max_regression + 1e-9:
        hallucination_blocked = True
        regressions.append(
            f"hallucination_gated_all_pass_rate: {bh:.4f} -> {ch:.4f} "
            f"(drop {bh - ch:.4f} > max_regression {max_regression:.4f})")
    clears = delta + 1e-9 >= min_delta
    promoted = bool(clears and not hallucination_blocked)
    if hallucination_blocked:
        reason = ("blocked: hallucination-gated all-pass rate regressed "
                  "beyond max_regression")
    elif not clears:
        reason = (f"not promoted: {metric} delta {delta:.4f} is below the "
                  f"min_delta noise margin {min_delta:.4f}")
    else:
        reason = (f"promoted: {metric} delta {delta:.4f} clears the "
                  f"min_delta noise margin {min_delta:.4f}")
    return {
        "promoted": promoted,
        "metric": metric,
        "baseline": round(b, 6),
        "candidate": round(c, 6),
        "delta": round(delta, 6),
        "min_delta": float(min_delta),
        "max_regression": float(max_regression),
        "hallucination_blocked": hallucination_blocked,
        "regressions": regressions,
        "reason": reason,
    }


def _judge_number(value):
    """A judge's score as a float in [0, 1]-ish space: numbers pass through,
    booleans become 1.0/0.0, ``{"score": ...}`` / ``{"passed": ...}`` unwrap."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ScorecardError("judge scores must be finite")
        return float(value)
    if isinstance(value, dict):
        return _judge_number(value.get("score", value.get("passed")))
    raise ScorecardError(f"unsupported judge score {value!r}")


def _judge_stats(vals: list[float]) -> dict:
    return {"mean": round(statistics.mean(vals), 4),
            "median": round(statistics.median(vals), 4),
            "spread": round(max(vals) - min(vals), 4),
            "min": round(min(vals), 4), "max": round(max(vals), 4),
            "judges": len(vals)}


def multi_judge_score(judge_scores: list[dict]) -> dict:
    """Average a panel of judges' per-criterion and overall scores.

    Each judge is ``{"overall"|"score": number, "criteria": {name: score} or
    [{"name", "score"|"passed"}]}``. Reports mean, median and spread
    (max - min) per item plus ``inter_judge_agreement``: the mean pairwise
    agreement of the judges' binary verdicts (score >= 0.5) across items.
    A single judge agrees with itself (1.0); an empty panel reports 0.0.
    """
    panels: list[dict] = []
    for j in judge_scores or []:
        if not isinstance(j, dict):
            raise ScorecardError("each judge score must be an object")
        crit_raw = j.get("criteria") or {}
        if isinstance(crit_raw, dict):
            items = list(crit_raw.items())
        elif isinstance(crit_raw, (list, tuple)):
            items = [(c.get("name"), c) for c in crit_raw
                     if isinstance(c, dict)]
        else:
            raise ScorecardError("criteria must be an object or a list")
        crit: dict[str, float] = {}
        for name, val in items:
            score = _judge_number(val)
            if name and score is not None:
                crit[str(name)] = score
        panels.append({"overall": _judge_number(j.get("overall", j.get("score"))),
                       "criteria": crit})
    overall_vals = [p["overall"] for p in panels if p["overall"] is not None]
    names = sorted({name for p in panels for name in p["criteria"]})
    criteria = {name: _judge_stats([p["criteria"][name] for p in panels
                                    if name in p["criteria"]])
                for name in names}
    item_vals = ([overall_vals] if overall_vals else []) + \
        [[p["criteria"][name] for p in panels if name in p["criteria"]]
         for name in names]
    agreements: list[float] = []
    for vals in item_vals:
        if len(vals) < 2:
            continue
        verdicts = [v >= 0.5 for v in vals]
        pairs = list(itertools.combinations(verdicts, 2))
        agreements.append(sum(1 for a, b in pairs if a == b) / len(pairs))
    agreement = round(sum(agreements) / len(agreements), 4) if agreements \
        else (1.0 if panels else 0.0)
    return {
        "judges": len(panels),
        "overall": _judge_stats(overall_vals) if overall_vals else None,
        "criteria": criteria,
        "inter_judge_agreement": agreement,
    }


__all__ = [
    "SCHEMA_VERSION", "SCORECARD_LANGUAGES", "SCORECARD_TIERS",
    "SCORECARD_BANDS", "normalize_scorecard_tier", "scorecard_band",
    "ScorecardError", "build_scorecard", "load_scorecard", "parse_selection",
    "plan_scorecard", "render_scorecard_markdown", "run_scorecard",
    "scorecard_tier", "validate_scorecard", "write_scorecard",
    # Eval Harness v3 (WP-9018)
    "DEFAULT_RELIABILITY_TRIALS", "COST_BUCKETS", "normalize_criteria",
    "dense_metrics", "reliability_metrics", "derive_token_buckets",
    "aggregate_token_costs", "summary_metric", "compare_scorecards",
    "multi_judge_score",
]