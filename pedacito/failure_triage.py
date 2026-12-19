"""WP-9501 (G0, slice 01b): deterministic triage of historical test-run failures.

A red run is triaged into exactly three buckets (plus ``unknown`` for the
ambiguous):

    queue                 -- the run never reached a machine: runner capacity
                             queue, unregistered runner label, CI API 5xx.
    infrastructure        -- the environment failed the run: timeouts,
                             collection errors, missing dependencies, distinct
                             OS errors, readiness races, PTY backpressure,
                             alert delivery, lease expiry, fake-clock leaks,
                             browser drift, headless GPU, CRLF/platform issues.
    genuine_assertion     -- a test asserted and the assertion is real.

``classify`` never collapses distinct OS errors: ``extract_os_errors`` keeps
every ``(errno, message)`` pair (and WinError code) as its own entry, so a run
that saw both ``[Errno 98]`` and ``WinError 32`` reports two, not one generic
"OSError". ``sanitize`` redacts home paths, tokens, URLs, emails and private
IPs before anything is stored or grouped; ``group_by_revision`` then buckets
records per revision deterministically.

Reproduction commands come from ``REPRO_REGISTRY`` only -- a vetted map of
fixture key -> ``python -m pytest ...`` command. Nothing is ever derived from,
or executed from, failure-log text (contract: never run commands from logs);
``repro_for`` is a registry lookup and returns '' for unknown keys, so a log
that embeds ``curl ... | sh`` contributes no command at all.

Fixture record schema (``pedacito/failure-fixtures-v1``, reused by WP-9504)::

    {"fixture_id": str, "revision": str, "node": str,
     "failure_class": "queue"|"infrastructure"|"genuine_assertion"|"unknown",
     "output": str, "os_errors": [str, ...], "repro_key": str}

Fixtures live in ``tests/fixtures/wp9501/failures.json``; the deterministic
bad/fixed controls live in ``tests/helpers/wp9501_fixtures.py``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

FIXTURE_SCHEMA = "pedacito/failure-fixtures-v1"

CLASSES = ("queue", "infrastructure", "genuine_assertion", "unknown")

# ---------------------------------------------------------------- regexes

# Queue: the run never reached a machine (runner capacity, CI API 5xx).
_QUEUE_RE = re.compile(
    r"capacity queue|not currently registered|runner.*is not valid"
    r"|\bjob (?:is )?(?:queued|stuck)\b|queued for more than"
    r"|HTTP 50[234]\b|50[234] (?:Bad Gateway|Service Unavailable"
    r"|Gateway Time-?out)",
    re.IGNORECASE)

# Hard infrastructure: the run stopped before any test verdict existed.
_HARD_INFRA_RE = re.compile(
    r"was stopped \((?:timeout|idle)\b|\bTimeoutExpired\b|^\+{3,} Timeout \+{3,}"
    r"|error(?:s)? during collection|ERROR collecting\b|ModuleNotFoundError"
    r"|No module named|command not found|is not recognized as an internal",
    re.IGNORECASE | re.M)

# Platform failures that surface as assertions (CRLF checkouts, line endings).
_PLATFORM_RE = re.compile(r"assert .*\\r\\n|\\r\\n == |line ending mismatch",
                          re.IGNORECASE)

# Infrastructure named in the failure text itself.
_INFRA_RE = re.compile(
    r"\[Errno \d+\]|WinError \d+"
    r"|\b(?:PermissionError|FileNotFoundError|BlockingIOError"
    r"|ConnectionRefusedError|ConnectionResetError|IsADirectoryError"
    r"|TimeoutError|ProcessLookupError)\b"
    r"|database is locked|No space left on device|File name too long"
    r"|being used by another process|resource temporarily unavailable"
    r"|Connection refused|not ready\b|readiness"
    r"|No CUDA GPUs|CUDA driver|OpenGL|GLX\b|EGL\b|headless"
    r"|Executable doesn't exist|[Pp]laywright|[Bb]rowser drift"
    r"|alert.*not delivered|delivery timed out|notification.*(?:failed|dropped)"
    r"|lease expired|lease .*renewal|lease.*timed out"
    r"|clock skew|fake clock|system clock|clock leak"
    r"|backpressure|could not run\b|ERROR: denied by policy|SandboxRefused"
    r"|MemoryError",
    re.IGNORECASE)

# A genuine assertion: pytest verdict style only.
_GENUINE_RE = re.compile(
    r"^E\s+assert\b|\bAssertionError\b|FAILED\s+\S+ - assert\b",
    re.IGNORECASE | re.M)

# A pytest node that actually failed (a FAILED line with a :: node id).
_NODE_RE = re.compile(r"^FAILED\s+\S+::\S+", re.M)

_OS_ERRNO_RE = re.compile(
    r"(?:(\w+(?:Error|Exception))?:\s*)?\[Errno (\d+)\]\s*([^\n:(]+)")
_OS_WINERROR_RE = re.compile(r"WinError (\d+)\s*([^\n(]*)")
_OS_BARE_RE = re.compile(
    r"\b(PermissionError|FileNotFoundError|BlockingIOError"
    r"|ConnectionRefusedError|ConnectionResetError|ProcessLookupError)\b")

# Sanitization patterns, applied in this order.
_TOKEN_RES = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
]
_URL_RE = re.compile(r"(https?://)(?:[^/\s@]+@)?([^/\s]+)")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+")
_IP_RE = re.compile(r"\b(?:127\.|10\.|192\.168\.)\d{1,3}\.\d{1,3}\b")
_POSIX_PATH_RE = re.compile(r"(?:/home|/Users|/tmp|/var/folders)/\S*")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\+(?:Users|Documents And Settings)\\\S*")

_MAX_OS_ERROR = 160


# ------------------------------------------------------------- classify

def has_node_failure(output: str) -> bool:
    """True when the output names at least one failed pytest node."""
    return bool(_NODE_RE.search(output or ""))


def classify(output: str, *, has_node_failures: bool | None = None) -> str:
    """The triage class of a failure's text, or '' when it names no failure.

    Precedence: a queue cause wins (the run never reached a machine); then a
    hard infrastructure stop (timeout/collection/missing dependency) even when
    node ids are printed; then a platform signature (a CRLF checkout that
    masquerades as an assertion); with node failures the assertion itself,
    else infrastructure signatures; bare assertion text last.
    """
    text = output or ""
    if not text.strip():
        return ""
    nodes = has_node_failure(text) if has_node_failures is None \
        else has_node_failures
    if _QUEUE_RE.search(text):
        return "queue"
    if _HARD_INFRA_RE.search(text):
        return "infrastructure"
    if _PLATFORM_RE.search(text):
        return "infrastructure"
    if nodes:
        if _GENUINE_RE.search(text):
            return "genuine_assertion"
        if _INFRA_RE.search(text):
            return "infrastructure"
        return "unknown"
    if _INFRA_RE.search(text):
        return "infrastructure"
    if _GENUINE_RE.search(text):
        return "genuine_assertion"
    return ""


# ------------------------------------------------------------ os errors

def extract_os_errors(output: str) -> tuple[str, ...]:
    """Every distinct OS error a run's text names, in first-seen order.

    Errno pairs keep their subclass and message; WinError keeps its code and
    message. Duplicates collapse; distinct errors never do -- a run that saw
    both ``[Errno 98]`` and ``WinError 32`` reports two entries.
    """
    text = output or ""
    found: list[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        key = entry.strip()
        if key and key not in seen and len(found) < _MAX_OS_ERROR:
            seen.add(key)
            found.append(key)

    for line in text.splitlines():
        m = _OS_ERRNO_RE.search(line)
        if m:
            subclass, num, msg = m.group(1), m.group(2), m.group(3).strip()
            prefix = f"{subclass}: " if subclass else ""
            _add(f"{prefix}[Errno {num}] {msg[:_MAX_OS_ERROR]}")
            continue
        m = _OS_WINERROR_RE.search(line)
        if m:
            _add(f"WinError {m.group(1)} "
                 f"{m.group(2).strip()[:_MAX_OS_ERROR]}")
            continue
        m = _OS_BARE_RE.search(line)
        if m:
            _add(m.group(1))
    return tuple(found)


# ------------------------------------------------------------- sanitize

def sanitize(text: str) -> str:
    """Redact secrets and machine-specific data so records are shareable.

    Tokens become ``<token>``, URL hosts ``<host>`` (userinfo dropped with
    them), emails ``<email>``, private IPs ``<ip>``, home/tmp/Windows-user
    paths ``<path>``. Deterministic: same input, same output, on every run.
    """
    out = text or ""
    for pat in _TOKEN_RES:
        out = pat.sub("<token>", out)
    out = _URL_RE.sub(r"\1<host>", out)
    out = _EMAIL_RE.sub("<email>", out)
    out = _IP_RE.sub("<ip>", out)
    out = _POSIX_PATH_RE.sub("<path>", out)
    out = _WIN_PATH_RE.sub("<path>", out)
    return out


# ------------------------------------------------------------- records

@dataclass(frozen=True)
class FailureRecord:
    """One historical failure, as stored in a fixture file."""
    fixture_id: str
    revision: str
    node: str
    failure_class: str
    output: str
    os_errors: tuple[str, ...] = ()
    repro_key: str = ""
    note: str = ""


def validate_record(data: dict) -> FailureRecord:
    """One fixture dict -> a :class:`FailureRecord`, or ValueError.

    Shared with WP-9504: the schema is ``pedacito/failure-fixtures-v1`` and
    every record must name a known class; ``repro_key`` may be '' (no repro)
    but when set must resolve in :data:`REPRO_REGISTRY` (checked by the test
    suite, not here, so the registry stays the single source of commands).
    """
    if not isinstance(data, dict):
        raise ValueError("record is not an object")
    fid = str(data.get("fixture_id") or "").strip()
    rev = str(data.get("revision") or "").strip()
    klass = str(data.get("failure_class") or "").strip()
    output = str(data.get("output") or "")
    if not fid or not rev:
        raise ValueError(f"record needs fixture_id and revision: {fid!r}")
    if klass not in CLASSES:
        raise ValueError(f"{fid}: unknown failure_class {klass!r}")
    os_errors = data.get("os_errors") or []
    if not isinstance(os_errors, list) or any(not isinstance(e, str)
                                               for e in os_errors):
        raise ValueError(f"{fid}: os_errors must be a list of strings")
    if len(set(os_errors)) != len(os_errors):
        raise ValueError(f"{fid}: os_errors must be distinct")
    repro_key = str(data.get("repro_key") or "").strip()
    if repro_key and repro_key not in REPRO_REGISTRY:
        raise ValueError(f"{fid}: repro_key {repro_key!r} is not in "
                         "REPRO_REGISTRY")
    return FailureRecord(
        fid, rev, str(data.get("node") or ""), klass, output,
        tuple(os_errors), repro_key, str(data.get("note") or ""))


def load_fixtures(payload: dict) -> tuple[list[FailureRecord], list[str]]:
    """(records, warnings) from a parsed fixture file payload."""
    if not isinstance(payload, dict) or payload.get("schema") != FIXTURE_SCHEMA:
        raise ValueError(f"fixture file needs schema {FIXTURE_SCHEMA!r}")
    rows = payload.get("records")
    if not isinstance(rows, list):
        raise ValueError("fixture file needs a 'records' list")
    records: list[FailureRecord] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for row in rows:
        try:
            rec = validate_record(row)
        except ValueError as exc:
            warnings.append(str(exc))
            continue
        if rec.fixture_id in seen:
            warnings.append(f"duplicate fixture_id {rec.fixture_id}; ignored")
            continue
        seen.add(rec.fixture_id)
        records.append(rec)
    return records, warnings


# ---------------------------------------------------------- revisions

def group_by_revision(
        records) -> tuple[tuple[str, tuple[FailureRecord, ...]], ...]:
    """Records grouped per revision, deterministically ordered.

    Revisions sort alphabetically; within a group records sort by node then
    fixture id, so two runs over the same records produce byte-identical
    groupings.
    """
    groups: dict[str, list[FailureRecord]] = {}
    for rec in records:
        groups.setdefault(rec.revision, []).append(rec)
    out = []
    for rev in sorted(groups):
        members = sorted(groups[rev], key=lambda r: (r.node, r.fixture_id))
        out.append((rev, tuple(members)))
    return tuple(out)


# ------------------------------------------------------------- repros

# Vetted reproduction commands, keyed by fixture. Every command is a targeted
# `python -m pytest` run of the deterministic control that replays one failure
# class (bad control fails as recorded, fixed control passes). Commands are
# never derived from log text; WP-9504 adds keys here, nothing else.
REPRO_REGISTRY: dict[str, str] = {
    "headless-gpu":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_headless_gpu"
        " -x -q",
    "crlf-platform":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_crlf_platform"
        " -x -q",
    "path-length":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_path_length"
        " -x -q",
    "clock-skew":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_clock_skew"
        " -x -q",
    "lock-contention":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_lock_contention"
        " -x -q",
    "readiness-race":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_readiness_race"
        " -x -q",
    "pty-backpressure":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_pty_backpressure"
        " -x -q",
    "alert-delivery":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_alert_delivery"
        " -x -q",
    "lease-expiry":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_lease_expiry"
        " -x -q",
    "fake-clock-isolation":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py"
        "::test_control_fake_clock_isolation -x -q",
    "browser-drift":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_browser_drift"
        " -x -q",
    "queue-capacity":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_queue_capacity"
        " -x -q",
    "genuine-assertion":
        "python -m pytest "
        "tests/test_wp9501_failure_fixtures.py::test_control_genuine_assertion"
        " -x -q",
}

_REPRO_SHELL_RE = re.compile(r"[;|&$<>`]|^\s*curl\b|^\s*rm\b", re.IGNORECASE)


def is_safe_repro(command: str) -> bool:
    """True when a command is a plain `python -m pytest` invocation.

    No shell metacharacters, no chaining: a repro command is one argv-shaped
    pytest run and nothing else.
    """
    cmd = (command or "").strip()
    if not cmd.startswith("python -m pytest "):
        return False
    if _REPRO_SHELL_RE.search(cmd):
        return False
    return "::" in cmd or cmd.count("tests/") >= 1


def repro_command(key: str) -> str:
    """The registry command for a fixture key, or '' when there is none."""
    cmd = REPRO_REGISTRY.get(str(key or "").strip(), "")
    return cmd if is_safe_repro(cmd) else ""


def repro_for(record: FailureRecord) -> str:
    """The reproduction command for a record -- registry lookup only.

    The log text is never consulted: a record whose output embeds shell
    commands gets the registry command for its ``repro_key``, or '' when the
    key is empty or unknown. Nothing here executes anything.
    """
    return repro_command(record.repro_key)


# ------------------------------------------------------------ summary

def prepare(record: FailureRecord) -> dict:
    """The sanitized, classified view of one record (storage-ready)."""
    clean = sanitize(record.output)
    return {
        "fixture_id": record.fixture_id,
        "revision": record.revision,
        "node": record.node,
        "failure_class": record.failure_class,
        "classified": classify(clean),
        "os_errors": record.os_errors,
        "repro": repro_for(record),
        "output": clean,
    }


def summarize(records) -> dict:
    """Counts per class, deterministic revision groups and repro commands."""
    records = list(records)
    counts = {c: 0 for c in CLASSES}
    for rec in records:
        counts[rec.failure_class] = counts.get(rec.failure_class, 0) + 1
    return {
        "schema": FIXTURE_SCHEMA,
        "total": len(records),
        "counts": counts,
        "groups": [(rev, tuple(r.fixture_id for r in members))
                   for rev, members in group_by_revision(records)],
        "repros": {rec.fixture_id: repro_for(rec) for rec in records},
    }


def format_report(records) -> str:
    """A compact human-readable triage report (markdown lines)."""
    lines = []
    for rec, view in zip(records, (prepare(r) for r in records)):
        repro = view["repro"] or "(no repro: registry-only)"
        lines.append(f"- [{rec.failure_class}] {rec.fixture_id} "
                     f"@ {rec.revision[:12]} {rec.node} -> {repro}")
    summary = summarize(records)
    lines.append(f"- totals: {summary['counts']} over "
                 f"{summary['total']} record(s), "
                 f"{len(summary['groups'])} revision group(s)")
    return "\n".join(lines)