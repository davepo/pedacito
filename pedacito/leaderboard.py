"""Open, reproducible leaderboard entries for small-model coding benchmarks.

The module keeps the *standard* rather than a service: one flat JSON document
per measured ``(model_id, gpu_name, harness, harness_version)`` tuple with the
metrics that matter when comparing small local models:

* ``pass_at_1`` -- fraction of benchmark tasks solved on the first attempt;
* ``first_apply_clean`` -- fraction whose first patch applied without repair;
* ``tokens_per_solved`` -- token cost of one solved task;
* ``wall_clock_s`` -- wall-clock seconds for the whole run;
* ``kv_cache_hit_pct`` -- prompt tokens served from a KV cache;
* ``peak_vram_gb`` -- observed peak VRAM during the run.

Nothing here talks to the network. ``write_submission`` redacts every field,
scans the serialised document for credentials twice, and refuses to write when
a secret survives. ``import_external_report`` adapts the JSON produced by
Aider, OpenCode and Claude Code (and a generic Schema) into the same entry.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import fileio, safety, security

LEADERBOARD_SCHEMA_VERSION = 1

_HARNESS_ALIASES = {
    "aider": "aider",
    "opencode": "opencode",
    "open-code": "opencode",
    "open_code": "opencode",
    "claude-code": "claude-code",
    "claude_code": "claude-code",
    "claudecode": "claude-code",
    "pi": "pi",
    "deepseek": "deepseek",
    "generic": "generic",
}


def comparator_availability(
    harnesses=("opencode", "pi", "claude-code", "deepseek"),
) -> dict[str, dict]:
    """Probe local comparator CLIs with `shutil.which` (offline).

    Maps each canonical harness name to `{available, path, status}` where
    status is READY when the executable is on PATH, else
    BLOCKED_UNAVAILABLE."""
    out: dict[str, dict] = {}
    for name in harnesses:
        raw = _text(name)
        canonical = _HARNESS_ALIASES.get(raw.lower(), raw)
        path = shutil.which(canonical) if canonical else None
        out[canonical] = {
            "available": path is not None,
            "path": path,
            "status": "READY" if path is not None else "BLOCKED_UNAVAILABLE",
        }
    return out

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class LeaderboardEntry:
    """One reproducible benchmark result for the open small-model standard."""

    schema_version: int
    harness: str
    harness_version: str
    model_id: str
    quantization: str
    gpu_name: str
    vram_gb: float
    pass_at_1: float
    first_apply_clean: float
    tokens_per_solved: float
    wall_clock_s: float
    kv_cache_hit_pct: float
    peak_vram_gb: float
    benchmark_suite: str
    tasks_total: int
    tasks_passed: int
    recorded_at: str
    provenance_sha256: str

    def to_dict(self) -> dict:
        """A JSON-ready flat dictionary in a stable field order."""
        return asdict(self)


# --------------------------------------------------------------------------- #
# Small numeric helpers
# --------------------------------------------------------------------------- #

def _number(value, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _rate(value, default: float = 0.0) -> float:
    """A 0..1 rate; percentages written as 0..100 are normalised."""
    number = _number(value, default)
    if number > 1.0 and number <= 100.0:
        number /= 100.0
    return min(1.0, max(0.0, number))


def _positive(value, default: float = 0.0) -> float:
    return max(0.0, _number(value, default))


def _int(value, default: int = 0) -> int:
    number = _number(value, float(default))
    try:
        return max(0, int(number))
    except (TypeError, ValueError, OverflowError):
        return max(0, default)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _text(value) -> str:
    return str(value or "").strip()


def _first(mapping: dict, *keys: str, default=""):
    for key in keys:
        value = mapping.get(key)
        if value not in (None, "", [], {}):
            return value
    return default


# --------------------------------------------------------------------------- #
# Pass / metric extraction
# --------------------------------------------------------------------------- #

def _rubric_passed(result: dict) -> bool:
    rubric = result.get("rubric")
    if isinstance(rubric, dict):
        if "ok" in rubric:
            return bool(rubric.get("ok"))
        total = _int(rubric.get("total"))
        passed = _int(rubric.get("passed"))
        return total > 0 and passed >= total
    if "passed" in result:
        return bool(result.get("passed"))
    if "ok" in result:
        return bool(result.get("ok"))
    return False


def _result_passed(result: dict) -> bool:
    model_tests = result.get("model_tests")
    if isinstance(model_tests, dict) and model_tests.get("ran", True):
        if model_tests.get("ok") is False:
            return False
    return _rubric_passed(result)


def _result_tokens(result: dict) -> float:
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    total = _number(_first(stats, "total_tokens", default=0.0))
    if total <= 0:
        total = (_number(stats.get("prompt_tokens"))
                 + _number(stats.get("completion_tokens")))
    if total <= 0:
        total = _number(_first(result, "total_tokens", "tokens", default=0.0))
    return max(0.0, total)


def _result_wall_clock(result: dict) -> float:
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    explicit = _number(result.get("wall_clock_s"), -1.0)
    if explicit >= 0:
        return explicit
    duration = _number(result.get("duration"), -1.0)
    if duration >= 0:
        return duration
    elapsed = _number(result.get("elapsed_s"), -1.0)
    if elapsed >= 0:
        return elapsed
    return _positive(_first(stats, "seconds", "wall_clock_s", "elapsed_s",
                            default=0.0))


def _result_first_apply_clean(result: dict) -> float:
    if "first_apply_clean" in result:
        return _rate(result.get("first_apply_clean"))
    if not _result_passed(result):
        return 0.0
    repairs = _int(result.get("repair_rounds"))
    if repairs == 0 and _int(result.get("generation_rc")) == 0:
        return 1.0
    return 0.0


def _result_kv_cache_hit_pct(result: dict) -> float:
    if "kv_cache_hit_pct" in result:
        return min(100.0, _positive(result.get("kv_cache_hit_pct")))
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    prompt = _number(stats.get("prompt_tokens"))
    cached = _number(stats.get("cached_tokens"))
    if prompt > 0:
        return min(100.0, max(0.0, cached / prompt * 100.0))
    return min(100.0, _positive(result.get("kv_cache_hit_pct")))


def _result_peak_vram_gb(result: dict) -> float:
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    return _positive(_first(result, "peak_vram_gb", default=0.0)) or \
        _positive(_first(stats, "peak_vram_gb", default=0.0))


# --------------------------------------------------------------------------- #
# Entry construction
# --------------------------------------------------------------------------- #

def _provenance(*, harness: str, harness_version: str, model_id: str,
                quantization: str, gpu_name: str, vram_gb: float,
                pass_at_1: float, first_apply_clean: float,
                tokens_per_solved: float, wall_clock_s: float,
                kv_cache_hit_pct: float, peak_vram_gb: float,
                benchmark_suite: str, tasks_total: int,
                tasks_passed: int) -> str:
    payload = {
        "schema_version": LEADERBOARD_SCHEMA_VERSION,
        "harness": harness,
        "harness_version": harness_version,
        "model_id": model_id,
        "quantization": quantization,
        "gpu_name": gpu_name,
        "vram_gb": round(vram_gb, 6),
        "pass_at_1": round(pass_at_1, 9),
        "first_apply_clean": round(first_apply_clean, 9),
        "tokens_per_solved": round(tokens_per_solved, 6),
        "wall_clock_s": round(wall_clock_s, 6),
        "kv_cache_hit_pct": round(kv_cache_hit_pct, 6),
        "peak_vram_gb": round(peak_vram_gb, 6),
        "benchmark_suite": benchmark_suite,
        "tasks_total": tasks_total,
        "tasks_passed": tasks_passed,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _make_entry(*, harness: str, harness_version: str, model_id: str,
                quantization: str = "", gpu_name: str = "",
                vram_gb: float = 0.0, pass_at_1: float = 0.0,
                first_apply_clean: float = 0.0,
                tokens_per_solved: float = 0.0, wall_clock_s: float = 0.0,
                kv_cache_hit_pct: float = 0.0, peak_vram_gb: float = 0.0,
                benchmark_suite: str = "pedacito-core",
                tasks_total: int = 0, tasks_passed: int = 0,
                recorded_at: str = "") -> LeaderboardEntry:
    harness = _HARNESS_ALIASES.get(_text(harness).lower(), _text(harness))
    model_id = _text(model_id)
    harness = harness or "pedacito"
    pass_at_1 = _rate(pass_at_1)
    first_apply_clean = _rate(first_apply_clean)
    tasks_total = max(0, int(tasks_total))
    tasks_passed = min(tasks_total, max(0, int(tasks_passed)))
    if tasks_total and pass_at_1 == 0.0 and tasks_passed:
        pass_at_1 = _rate(tasks_passed / tasks_total)
    provenance = _provenance(
        harness=harness, harness_version=_text(harness_version),
        model_id=model_id, quantization=_text(quantization),
        gpu_name=_text(gpu_name), vram_gb=_positive(vram_gb),
        pass_at_1=pass_at_1, first_apply_clean=first_apply_clean,
        tokens_per_solved=_positive(tokens_per_solved),
        wall_clock_s=_positive(wall_clock_s),
        kv_cache_hit_pct=min(100.0, _positive(kv_cache_hit_pct)),
        peak_vram_gb=_positive(peak_vram_gb),
        benchmark_suite=_text(benchmark_suite) or "pedacito-core",
        tasks_total=tasks_total, tasks_passed=tasks_passed)
    return LeaderboardEntry(
        schema_version=LEADERBOARD_SCHEMA_VERSION,
        harness=harness,
        harness_version=_text(harness_version),
        model_id=model_id,
        quantization=_text(quantization),
        gpu_name=_text(gpu_name),
        vram_gb=round(_positive(vram_gb), 6),
        pass_at_1=round(pass_at_1, 9),
        first_apply_clean=round(first_apply_clean, 9),
        tokens_per_solved=round(_positive(tokens_per_solved), 6),
        wall_clock_s=round(_positive(wall_clock_s), 6),
        kv_cache_hit_pct=round(min(100.0, _positive(kv_cache_hit_pct)), 6),
        peak_vram_gb=round(_positive(peak_vram_gb), 6),
        benchmark_suite=_text(benchmark_suite) or "pedacito-core",
        tasks_total=tasks_total,
        tasks_passed=tasks_passed,
        recorded_at=_text(recorded_at) or _utc_now(),
        provenance_sha256=provenance,
    )


def build_submission(results: list[dict], *, model_id: str,
                     quantization: str = "", gpu_name: str = "",
                     vram_gb: float = 0.0, harness: str = "pedacito",
                     harness_version: str = "",
                     benchmark_suite: str = "pedacito-core"
                     ) -> LeaderboardEntry:
    """Aggregate per-task results into one reproducible leaderboard entry.

    Each result may be a :class:`pedacito.benchmarks.BenchmarkResult` serialised
    with ``to_dict()`` or any dictionary with the same metric keys. Missing
    optional metrics are treated as zero; a task counts as solved when its
    holdout rubric passed and its own tests (when present) did not fail.
    """
    rows = [row for row in (results or []) if isinstance(row, dict)]
    tasks_total = len(rows)
    passed_flags = [_result_passed(row) for row in rows]
    tasks_passed = sum(1 for ok in passed_flags if ok)

    total_tokens = sum(_result_tokens(row) for row in rows)
    total_seconds = sum(_result_wall_clock(row) for row in rows)
    clean = [ _result_first_apply_clean(row) for row in rows ]
    first_apply_clean = (sum(clean) / len(clean)) if clean else 0.0

    prompt_tokens = 0.0
    cached_tokens = 0.0
    kv_values: list[float] = []
    # `vram_gb` records GPU capacity; it must never inflate the MEASURED peak.
    peak = 0.0
    for row in rows:
        stats = row.get("stats") if isinstance(row.get("stats"), dict) else {}
        prompt_tokens += _number(stats.get("prompt_tokens"))
        cached_tokens += _number(stats.get("cached_tokens"))
        kv_values.append(_result_kv_cache_hit_pct(row))
        peak = max(peak, _result_peak_vram_gb(row))
    if prompt_tokens > 0:
        kv_cache_hit_pct = min(100.0, cached_tokens / prompt_tokens * 100.0)
    elif kv_values:
        kv_cache_hit_pct = sum(kv_values) / len(kv_values)
    else:
        kv_cache_hit_pct = 0.0

    pass_at_1 = (tasks_passed / tasks_total) if tasks_total else 0.0
    tokens_per_solved = (total_tokens / tasks_passed) if tasks_passed else 0.0
    return _make_entry(
        harness=harness, harness_version=harness_version, model_id=model_id,
        quantization=quantization, gpu_name=gpu_name, vram_gb=vram_gb,
        pass_at_1=pass_at_1, first_apply_clean=first_apply_clean,
        tokens_per_solved=tokens_per_solved, wall_clock_s=total_seconds,
        kv_cache_hit_pct=kv_cache_hit_pct, peak_vram_gb=peak,
        benchmark_suite=benchmark_suite, tasks_total=tasks_total,
        tasks_passed=tasks_passed)


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #

def validate_submission(payload: dict) -> tuple[bool, list[str]]:
    """Return ``(ok, errors)`` for a decoded leaderboard submission."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return False, ["submission must be a JSON object"]

    required = set(LeaderboardEntry.__dataclass_fields__)
    missing = sorted(required - set(payload))
    if missing:
        errors.append("missing fields: " + ", ".join(missing))

    version = payload.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool):
        errors.append("schema_version must be an integer")
    elif version != LEADERBOARD_SCHEMA_VERSION:
        errors.append(
            f"unsupported schema_version {version}; expected "
            f"{LEADERBOARD_SCHEMA_VERSION}")

    for key in ("harness", "model_id", "recorded_at", "provenance_sha256"):
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{key} must be a non-empty string")
    for key in ("harness_version", "quantization", "gpu_name",
                "benchmark_suite"):
        value = payload.get(key)
        if value is not None and not isinstance(value, str):
            errors.append(f"{key} must be a string")

    rate_keys = ("pass_at_1", "first_apply_clean")
    for key in rate_keys:
        value = payload.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            errors.append(f"{key} must be a number")
        elif not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
            errors.append(f"{key} must be between 0 and 1")

    for key in ("vram_gb", "tokens_per_solved", "wall_clock_s",
                "peak_vram_gb"):
        value = payload.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            errors.append(f"{key} must be a number")
        elif not math.isfinite(float(value)) or float(value) < 0:
            errors.append(f"{key} must be a finite number >= 0")

    kv = payload.get("kv_cache_hit_pct")
    if not isinstance(kv, (int, float)) or isinstance(kv, bool):
        errors.append("kv_cache_hit_pct must be a number")
    elif not math.isfinite(float(kv)) or not 0.0 <= float(kv) <= 100.0:
        errors.append("kv_cache_hit_pct must be between 0 and 100")

    for key in ("tasks_total", "tasks_passed"):
        value = payload.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            errors.append(f"{key} must be a non-negative integer")
    total = payload.get("tasks_total")
    passed = payload.get("tasks_passed")
    if isinstance(total, int) and isinstance(passed, int) and passed > total:
        errors.append("tasks_passed cannot exceed tasks_total")

    stamp = payload.get("recorded_at")
    if isinstance(stamp, str) and stamp:
        try:
            datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            errors.append("recorded_at must be an ISO-8601 timestamp")

    digest = payload.get("provenance_sha256")
    if isinstance(digest, str) and digest and not _SHA256_RE.match(digest):
        errors.append("provenance_sha256 must be 64 lowercase hex characters")

    return not errors, errors


# --------------------------------------------------------------------------- #
# External report adapters
# --------------------------------------------------------------------------- #

def _read_json_report(path: Path) -> object:
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
        return rows


def _report_rows(payload: object) -> tuple[dict, list[dict]]:
    if isinstance(payload, list):
        return {}, [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return {}, []
    for key in ("results", "runs", "tasks", "entries", "tests"):
        value = payload.get(key)
        if isinstance(value, list):
            if value and all(isinstance(item, bool) for item in value):
                return payload, [{"passed": item} for item in value]
            return payload, [item for item in value if isinstance(item, dict)]
    outcomes = payload.get("tests_outcomes")
    if isinstance(outcomes, list):
        return payload, [{"passed": item} for item in outcomes]
    return payload, []


def _external_rate(payload: dict, rows: list[dict], passed: int,
                   total: int) -> float:
    explicit = _first(payload, "pass_at_1", "pass_rate_1", "pass_rate",
                      "pass@1", default=None)
    if explicit is not None:
        return _rate(explicit)
    return _rate(passed / total) if total else 0.0


def _external_metrics(harness: str, payload: object) -> dict:
    meta, rows = _report_rows(payload)
    if not meta and rows:
        meta = rows[0]
    detail = rows[0] if rows else {}

    def pick(*keys: str, default=""):
        return _first(meta, *keys, default=default) or _first(
            detail, *keys, default=default)

    passed = _int(_first(meta, "tasks_passed", "tests_passed", "passed",
                         "num_passed", default=None))
    total = _int(_first(meta, "tasks_total", "tests_total", "total",
                        "num_tests", default=None))
    if rows and not (total or passed):
        flags: list[bool] = []
        for row in rows:
            outcomes = row.get("tests_outcomes")
            if isinstance(outcomes, list):
                flags.extend(bool(item) for item in outcomes)
            elif "rubric" in row or "model_tests" in row:
                flags.append(_result_passed(row))
            else:
                flags.append(bool(row.get("passed", row.get("ok", False))))
        total = len(flags)
        passed = sum(1 for ok in flags if ok)
    elif rows and total and not passed:
        flags = []
        for row in rows:
            outcomes = row.get("tests_outcomes")
            if isinstance(outcomes, list):
                flags.extend(bool(item) for item in outcomes)
            elif "rubric" in row or "model_tests" in row:
                flags.append(_result_passed(row))
            else:
                flags.append(bool(row.get("passed", row.get("ok", False))))
        passed = sum(1 for ok in flags if ok)

    rate = _external_rate(meta, rows, passed, total)
    if total and not passed and rate:
        passed = min(total, int(round(rate * total)))

    total_tokens = _positive(_first(
        meta, "total_tokens", "tokens", "usage_tokens", default=0.0))
    if total_tokens <= 0 and rows:
        total_tokens = sum(_result_tokens(row) for row in rows)
    tokens_per_solved = _positive(_first(
        meta, "tokens_per_solved", "tokens_per_task", default=0.0))
    if tokens_per_solved <= 0 and passed:
        tokens_per_solved = total_tokens / passed

    wall = _positive(_first(meta, "wall_clock_s", "duration", "duration_s",
                            "elapsed_s", "seconds", default=0.0))
    if wall <= 0 and rows:
        wall = sum(_result_wall_clock(row) for row in rows)

    first_clean = _first(meta, "first_apply_clean", "first_apply_rate",
                         default=None)
    if first_clean is None:
        first_clean = (sum(_result_first_apply_clean(row) for row in rows)
                       / len(rows)) if rows else rate
    kv = _positive(_first(meta, "kv_cache_hit_pct", "cache_hit_pct",
                          default=0.0))
    peak = _positive(_first(meta, "peak_vram_gb", "vram_peak_gb",
                            default=0.0))

    model_id = _text(pick("model_id", "model", "model_name",
                          "model_spec", default=""))
    quantization = _text(pick("quantization", "quant", default=""))
    gpu_name = _text(pick("gpu_name", "gpu", "device", default=""))
    vram_gb = _positive(pick("vram_gb", "gpu_vram_gb", default=0.0))
    harness_version = _text(pick(
        "harness_version", f"{harness.replace('-', '_')}_version",
        "version", default=""))
    suite = _text(pick("benchmark_suite", "suite", "benchmark",
                       default=f"{harness}-import"))
    recorded_at = _text(pick("recorded_at", "generated_at",
                             "timestamp", "created_at", default=""))

    return {
        "harness": harness, "harness_version": harness_version,
        "model_id": model_id, "quantization": quantization,
        "gpu_name": gpu_name, "vram_gb": vram_gb, "pass_at_1": rate,
        "first_apply_clean": _rate(first_clean),
        "tokens_per_solved": tokens_per_solved, "wall_clock_s": wall,
        "kv_cache_hit_pct": min(100.0, kv), "peak_vram_gb": peak,
        "benchmark_suite": suite, "tasks_total": total,
        "tasks_passed": passed, "recorded_at": recorded_at,
    }


def import_external_report(harness: str, report_path: Path) -> LeaderboardEntry:
    """Adapt an Aider, OpenCode, Claude Code or generic JSON report.

    Accepts a single JSON object, a list of runs, JSON Lines, or a wrapper with
    a ``results``/``runs``/``tests_outcomes`` array. The adapter never runs the
    external harness and never touches the network.
    """
    name = _text(harness).lower()
    canonical = _HARNESS_ALIASES.get(name)
    if canonical is None:
        raise ValueError(
            f"Unknown harness {harness!r}; choose aider, opencode, "
            "claude-code or generic.")
    try:
        payload = _read_json_report(Path(report_path))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read {report_path}: {exc}") from exc

    if canonical == "generic" and isinstance(payload, dict):
        payload_dict = payload
        if "schema_version" in payload_dict and "provenance_sha256" in payload_dict:
            ok, errors = validate_submission(payload_dict)
            if not ok:
                raise ValueError("Invalid leaderboard submission: "
                                 + "; ".join(errors))
            return LeaderboardEntry(**{
                key: payload_dict[key]
                for key in LeaderboardEntry.__dataclass_fields__
            })

    metrics = _external_metrics(canonical, payload)
    if not metrics["model_id"]:
        raise ValueError(
            f"The {canonical} report does not name its model "
            "(expected model/model_id/model_name).")
    return _make_entry(**metrics)


# --------------------------------------------------------------------------- #
# Redacted, atomic export
# --------------------------------------------------------------------------- #

def _surviving_findings(text: str, label: str) -> list[str]:
    findings = security.scan_text_for_secrets(text, source_label=label)
    return [f"{finding.kind} at line {finding.line}" for finding in findings]


def redact_submission(
    entry: LeaderboardEntry, *, label: str = "leaderboard"
) -> tuple[LeaderboardEntry, dict[str, object], str]:
    """Redact and scan one submission entry both per-field and post-serialization.

    Returns ``(redacted_entry, redacted_payload, serialized_json_text)``.
    Raises :class:`ValueError` if any secret survives redaction.
    """
    payload = entry.to_dict()
    for key, value in list(payload.items()):
        if not isinstance(value, str):
            continue
        cleaned = safety.redact(value)
        findings = _surviving_findings(cleaned, f"leaderboard.{key}")
        if findings:
            raise ValueError(
                "Refusing to write the submission: secret survived "
                f"redaction in {key} ({', '.join(findings)}).")
        payload[key] = cleaned

    text = json.dumps(payload, indent=2, sort_keys=True,
                      ensure_ascii=False) + "\n"
    text = safety.redact(text)
    findings = _surviving_findings(text, label)
    if findings:
        raise ValueError(
            "Refusing to write the submission: secret survived "
            f"redaction after serialisation ({', '.join(findings)}).")
    redacted_payload = json.loads(text)
    redacted_entry = LeaderboardEntry(**redacted_payload)
    return redacted_entry, redacted_payload, text


def write_submission(entry: LeaderboardEntry, out_path: Path) -> Path:
    """Redact and atomically write one submission JSON bundle.

    Each string field is redacted and scanned first, then the serialised
    document is redacted and scanned again. A secret that survives either pass
    raises :class:`ValueError` and nothing is written.
    """
    target = Path(out_path)
    _redacted_entry, _payload, text = redact_submission(entry, label=str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    fileio.write_bytes(target, text.encode("utf-8"))
    return target


# --------------------------------------------------------------------------- #
# Comparison table
# --------------------------------------------------------------------------- #

def _display(value: float, digits: int = 3) -> str:
    text = f"{value:.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def render_leaderboard_table(entries: list[LeaderboardEntry]) -> str:
    """Render a cross-harness Markdown comparison table (best first)."""
    if not entries:
        return "No leaderboard entries."
    ordered = sorted(
        entries,
        key=lambda item: (-item.pass_at_1, item.tokens_per_solved,
                          item.model_id, item.harness))
    lines = [
        "| Model | Quant | GPU | Harness | pass@1 | first-apply | "
        "tok/solved | wall s | KV hit % | peak VRAM GB |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for item in ordered:
        cells = [
            item.model_id or "-",
            item.quantization or "-",
            item.gpu_name or "-",
            f"{item.harness} {item.harness_version}".strip() or "-",
            _display(item.pass_at_1),
            _display(item.first_apply_clean),
            _display(item.tokens_per_solved, 1),
            _display(item.wall_clock_s, 1),
            _display(item.kv_cache_hit_pct, 1),
            _display(item.peak_vram_gb, 2),
        ]
        lines.append("| " + " | ".join(
            str(cell).replace("|", "\\|") for cell in cells) + " |")
    return "\n".join(lines)
