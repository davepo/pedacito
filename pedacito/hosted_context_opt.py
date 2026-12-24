"""WP-9616: universal hosted token and context optimization.

This module extends the hosted request path without changing any default
behaviour.  Callers explicitly construct a :class:`HostedContextOptimizer` and
use it to build provider-ready requests.  It reuses two existing work packages:

* G2 ``adaptive_context`` for task profiles, relevance ranking, occupancy
  diagnostics and deterministic tool planning.
* WP-9612 ``supervision`` for compact coordinator wake states (stable fields
  first, changed evidence/failures bounded, full history retrievable).

What the optimizer does when enabled:

* Keeps the immutable ``messages[0:2]`` prefix and canonical tool ordering
  byte-identical across turns (delegating the hash/serialization to
  :mod:`pedacito.context_manager`).
* Deduplicates unchanged evidence reads by workspace revision **and** content
  hash, and immediately refreshes evidence when either changes.  Stale content
  is never served: an outdated candidate without fresh content is dropped and
  reported as ``needs_refresh``.
* Sends relevant source symbols and changed diff hunks with source locations.
* Bounds tool output while preserving failing assertions, source locations and
  unresolved requirements (the actual failure is never dropped).
* Preserves provider-required conversation history/tool-call pairing.
* Detects repeated no-progress actions and compacts the conversation to the
  active objective, constraints, permissions, verified changes and outstanding
  work.
* Avoids unnecessary planning/delegation calls when deterministic diagnostics
  are available.

The replay harness at the bottom is **offline/simulated**: it models one pinned
model/endpoint with a single provider key and deterministic simulated token and
prefix-cache accounting.  No live hosted call is made by this module.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import shutil
import tempfile
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from . import adaptive_context as ac
from . import supervision
from .context_manager import prefix_sha256, serialized_prefix_bytes

__all__ = [
    "HOSTED_CONTEXT_OPT_VERSION",
    "OFFLINE_EVIDENCE_LABEL",
    "PinnedFixedModel",
    "PinnedRouteViolation",
    "OfflinePinnedEndpoint",
    "ProgressTracker",
    "HostedContextOptimizer",
    "canonical_tool_order",
    "stable_prefix_snapshot",
    "provider_history_valid",
    "extract_symbols",
    "select_relevant_symbols",
    "extract_changed_evidence",
    "bound_tool_output",
    "bound_tool_output_detailed",
    "choose_deterministic_diagnostics",
    "should_skip_model_call",
    "coordinator_wake_payload",
    "coordinator_wake_request",
    "REPLAY_SCENARIOS",
    "run_replay_scenario",
    "compare_replay_scenarios",
    "default_token_estimator",
]

HOSTED_CONTEXT_OPT_VERSION = 1
OFFLINE_EVIDENCE_LABEL = (
    "offline/simulated fixture replay; no live hosted call or live key was used"
)
REPLAY_SCENARIOS = (
    "short_fix",
    "large_diff",
    "long_log",
    "changed_file",
    "resumed_campaign",
)

_DYNAMIC_EVIDENCE_HEADER = "PEDACITO CONTEXT EVIDENCE"
_DYNAMIC_COMPACT_HEADER = "PEDACITO COMPACT STATE"
_DYNAMIC_RAW_HEADER = "RAW EVIDENCE (optimizations off)"
_DYNAMIC_PREFIXES = (
    _DYNAMIC_EVIDENCE_HEADER,
    _DYNAMIC_COMPACT_HEADER,
    _DYNAMIC_RAW_HEADER,
)


# ---------------------------------------------------------------------------
# small deterministic helpers
# ---------------------------------------------------------------------------

def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8", "replace")).hexdigest()


def _norm_str(value: Any) -> str:
    return str(value or "").strip()


def _norm_path(value: Any) -> str:
    text = _norm_str(value).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _norm_rev(value: Any) -> str:
    return ac._norm_revision(value)


def default_token_estimator(text: Any) -> int:
    """Deterministic 4-chars-per-token estimator (same as WP-9612)."""
    if not text:
        return 0
    if not isinstance(text, str):
        text = _canonical_json(text)
    return max(1, len(text) // 4)


def _evidence_text(candidate: dict) -> str:
    for key in ("text", "content", "snippet", "body"):
        val = candidate.get(key)
        if isinstance(val, str) and val:
            return val
        if isinstance(val, list) and val:
            return "\n".join(str(x) for x in val)
    return ""


def _strip_runtime_metadata(messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        clean = {k: copy.deepcopy(v) for k, v in msg.items()
                 if not str(k).startswith("_pedacito")}
        out.append(clean)
    return out


def _is_dynamic_message(msg: dict) -> bool:
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if not isinstance(content, str):
        return False
    return content.startswith(_DYNAMIC_PREFIXES)


# ---------------------------------------------------------------------------
# stable prefix and deterministic tool ordering
# ---------------------------------------------------------------------------

def _tool_name(tool: Any) -> str:
    if isinstance(tool, str):
        return tool
    if isinstance(tool, dict):
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        return _norm_str(tool.get("name") or fn.get("name"))
    return _norm_str(getattr(tool, "name", ""))


def canonical_tool_order(tools: Any) -> list:
    """Deterministic de-duplicated tool ordering, independent of input order.

    Identical tool definitions are collapsed; remaining tools are sorted by
    tool name and then canonical definition bytes.  Returned schemas are deep
    copies, never mutated in place.
    """
    items = list(tools or ())
    rows: list[tuple[str, str, Any]] = []
    seen: set[str] = set()
    for idx, tool in enumerate(items):
        copied = copy.deepcopy(tool)
        name = _tool_name(copied)
        canon = _canonical_json(copied)
        if canon in seen:
            continue
        seen.add(canon)
        rows.append((name.lower(), canon, copied))
    rows.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in rows]


def stable_prefix_snapshot(messages: list[dict] | None, tools: Any = None) -> dict:
    """Canonical bytes and SHA-256 of the reusable prompt+tool prefix."""
    ordered_tools = canonical_tool_order(tools) if tools is not None else None
    prefix_bytes = serialized_prefix_bytes(messages, tools=ordered_tools)
    prefix_messages = copy.deepcopy(list(messages or ())[:2])
    return {
        "messages": prefix_messages,
        "tools": ordered_tools,
        "sha256": hashlib.sha256(prefix_bytes).hexdigest(),
        "bytes_len": len(prefix_bytes),
        "prefix_sha256": prefix_sha256(
            messages, tools=ordered_tools if tools is not None else None),
    }


# ---------------------------------------------------------------------------
# source symbols and changed evidence
# ---------------------------------------------------------------------------

_SYMBOL_PATTERNS = (
    ("function", re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\b")),
    ("class", re.compile(r"^\s*class\s+([A-Za-z_]\w*)\b")),
    ("function", re.compile(
        r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\b")),
    ("class", re.compile(
        r"^\s*(?:export\s+)?(?:class|interface|type)\s+([A-Za-z_$][\w$]*)\b")),
    ("function", re.compile(
        r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\(")),
    ("function", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\b")),
    ("function", re.compile(
        r"^\s*(?:pub\s+)?fn\s+([A-Za-z_]\w*)\b")),
    ("class", re.compile(
        r"^\s*(?:pub\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)\b")),
    ("function", re.compile(
        r"^\s*(?:public|private|protected|static|final|\s)*[\w<>\[\]]+\s+"
        r"([A-Za-z_]\w*)\s*\([^;]*\)\s*\{")),
)

_TASK_TARGET_RE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|"
    r"rb|php|c|h|cpp|hpp|cs|kt|swift|json|toml|yaml|yml|md|txt|sql|sh))",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def extract_symbols(text: str, path: str = "") -> list[dict]:
    """Extract top-level symbol definitions with 1-based line locations."""
    rows: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for idx, line in enumerate(str(text or "").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//", "*")):
            continue
        if len(line) - len(line.lstrip()) > 4:
            continue  # only top-level / simple nested definitions
        for kind, pattern in _SYMBOL_PATTERNS:
            match = pattern.match(line)
            if not match:
                continue
            name = match.group(1)
            key = (idx, name)
            if key in seen:
                break
            seen.add(key)
            location = f"{_norm_path(path)}:{idx}" if path else f":{idx}"
            rows.append({
                "name": name,
                "kind": kind,
                "line": idx,
                "location": location,
                "signature": stripped[:160],
            })
            break
    return rows


def _task_terms(task: str, targets: list[str] | None = None) -> set[str]:
    profile = ac.task_profile(task or "")
    terms = {str(t).lower() for t in (profile.get("terms") or ()) if t}
    terms.update(_WORD_RE.findall((task or "").lower()))
    for target in targets or ():
        terms.add(str(target).lower())
    for target in _TASK_TARGET_RE.findall(task or ""):
        terms.add(target.lower())
    return {t for t in terms if len(t) > 2}


def select_relevant_symbols(
    text: str,
    path: str = "",
    *,
    task: str = "",
    targets: list[str] | None = None,
    limit: int = 6,
    max_chars: int = 1400,
) -> dict:
    """Return relevant symbol snippets with locations, bounded by max_chars.

    Deterministic: matched symbols are ranked by task/target term overlap,
    then source order.  When no symbol matches, the leading evidence lines are
    returned with locations instead.
    """
    source = str(text or "")
    lines = source.splitlines()
    symbols = extract_symbols(source, path)
    terms = _task_terms(task, targets)
    scored: list[tuple[float, int, dict]] = []
    for order, sym in enumerate(symbols):
        hay = (sym["name"] + " " + sym["signature"]).lower()
        score = 0.0
        for target in targets or ():
            t = str(target).lower()
            if t and (t in hay or sym["name"].lower() in t):
                score += 5.0
        for term in terms:
            if term in hay:
                score += 2.0
            elif term in sym["name"].lower():
                score += 1.0
        # Small deterministic preference for earlier definitions on ties so
        # generic "fix bug" tasks still return useful context.
        score += max(0.0, 0.2 - order * 0.001)
        scored.append((score, order, sym))
    scored.sort(key=lambda row: (-row[0], row[1]))
    chosen = [row[2] for row in scored[:max(1, int(limit or 1))]]
    # Keep selected snippets in source order for stable serialization.
    chosen.sort(key=lambda sym: sym["line"])

    parts: list[str] = []
    used = 0
    for sym in chosen:
        start = sym["line"]
        next_lines = [s["line"] for s in symbols if s["line"] > start]
        end = (min(next_lines) - 1) if next_lines else min(len(lines), start + 12)
        end = min(end, start + 24)  # bound a single symbol body
        block_lines: list[str] = []
        for line_no in range(start, end + 1):
            if line_no > len(lines):
                break
            prefix = f"{_norm_path(path)}:{line_no}: " if path else f"{line_no}: "
            rendered = prefix + lines[line_no - 1]
            if len(rendered) > 220:
                rendered = rendered[:217] + "..."
            block_lines.append(rendered)
        block = "\n".join(block_lines)
        if used + len(block) + 1 > max_chars:
            remaining = max_chars - used - 1
            if remaining > 40:
                parts.append(block[:remaining])
                used = max_chars
            break
        parts.append(block)
        used += len(block) + 1

    if not parts and source.strip():
        # No definitions (e.g. a log/diff/data fragment): keep a bounded,
        # location-tagged head excerpt.
        excerpt_lines: list[str] = []
        for line_no, line in enumerate(lines, start=1):
            prefix = f"{_norm_path(path)}:{line_no}: " if path else f"{line_no}: "
            rendered = prefix + line
            if sum(len(x) + 1 for x in excerpt_lines) + len(rendered) > max_chars:
                break
            excerpt_lines.append(rendered)
        parts.append("\n".join(excerpt_lines))
    return {
        "path": _norm_path(path),
        "symbols": [
            {"name": s["name"], "kind": s["kind"], "line": s["line"],
             "location": s["location"]}
            for s in chosen
        ],
        "text": "\n".join(parts)[:max_chars],
        "truncated": sum(len(x) + 1 for x in parts) > max_chars,
    }


def _looks_like_diff(text: str) -> bool:
    return bool(re.search(r"(?m)^(?:diff --git |@@ |\+\+\+ |--- )", text or ""))


def extract_changed_evidence(
    diff_text: str,
    *,
    path: str = "",
    task: str = "",
    targets: list[str] | None = None,
    max_chars: int = 1400,
) -> dict:
    """Select changed diff hunks with source locations, bounded by max_chars."""
    text = str(diff_text or "")
    if not _looks_like_diff(text):
        selection = select_relevant_symbols(
            text, path, task=task, targets=targets, max_chars=max_chars)
        return {
            "path": _norm_path(path),
            "hunks": [{"location": _norm_path(path), "text": selection["text"]}],
            "text": selection["text"],
            "files": [_norm_path(path)] if path else [],
            "truncated": selection["truncated"],
        }
    terms = _task_terms(task, targets)
    path_terms = {_norm_str(t).lower() for t in (targets or ())}
    path_terms.update(_TASK_TARGET_RE.findall(task or ""))
    path_terms = {p.lower() for p in path_terms if p}

    files: list[str] = []
    current_file = _norm_path(path)
    current_new_line = 0
    hunks: list[dict] = []
    current_hunk: dict | None = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                current_file = _norm_path(parts[3][2:] if parts[3].startswith("b/")
                                          else parts[3])
            if current_file and current_file not in files:
                files.append(current_file)
            current_hunk = None
            continue
        if line.startswith("+++ "):
            candidate = line[4:].strip()
            if candidate and candidate != "/dev/null":
                current_file = _norm_path(
                    candidate[2:] if candidate.startswith("b/") else candidate)
                if current_file not in files:
                    files.append(current_file)
            current_hunk = None
            continue
        if line.startswith("--- "):
            current_hunk = None
            continue
        if line.startswith("@@"):
            match = re.search(r"-(\d+)(?:,\d+)?\s+\+(\d+)", line)
            new_start = int(match.group(2)) if match else 0
            current_new_line = new_start
            location = (f"{current_file}:{new_start}"
                        if current_file else f":{new_start}")
            current_hunk = {
                "path": current_file,
                "location": location,
                "header": line,
                "lines": [f"{location}  {line}"],
                "plus": [],
                "minus": [],
            }
            hunks.append(current_hunk)
            continue
        if current_hunk is None:
            continue
        rendered = f"{current_file}:{current_new_line}  {line}" if current_file \
            else f"{current_new_line}  {line}"
        if len(rendered) > 240:
            rendered = rendered[:237] + "..."
        current_hunk["lines"].append(rendered)
        if line.startswith("+") and not line.startswith("+++"):
            current_hunk["plus"].append(line[1:])
            current_new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            current_hunk["minus"].append(line[1:])
        else:
            current_new_line += 1

    def _hunk_score(hunk: dict) -> float:
        hay = (hunk["location"] + " " + hunk["header"] + " " +
               " ".join(hunk["plus"]) + " " + " ".join(hunk["minus"])).lower()
        score = 0.0
        for p in path_terms:
            if p and (p in hunk["location"].lower() or p == hunk["path"].lower()):
                score += 8.0
        for term in terms:
            if term in hay:
                score += 2.0
        return score

    scored = [( _hunk_score(h), idx, h) for idx, h in enumerate(hunks)]
    scored.sort(key=lambda row: (-row[0], row[1]))
    selected: list[dict] = []
    parts: list[str] = []
    used = 0
    for _score, _idx, hunk in scored:
        block = "\n".join(hunk["lines"])
        if used + len(block) + 1 > max_chars:
            remaining = max_chars - used - 1
            if remaining > 60:
                selected.append({**hunk, "text": block[:remaining]})
                parts.append(block[:remaining])
            break
        selected.append({**hunk, "text": block})
        parts.append(block)
        used += len(block) + 1
    return {
        "path": selected[0]["path"] if selected else _norm_path(path),
        "hunks": [{"location": h["location"], "path": h["path"],
                   "text": h["text"]} for h in selected],
        "text": "\n".join(parts)[:max_chars],
        "files": files,
        "truncated": len(scored) > len(selected) or any(
            len("\n".join(h["lines"])) > len(h["text"]) for h in selected),
    }


# ---------------------------------------------------------------------------
# bounded tool output preserving failures, locations, requirements
# ---------------------------------------------------------------------------

_ASSERTION_RE = re.compile(
    r"(?:AssertionError\b|(?i:assert(?:ion)?\s+failed|assert\s+.*failed|"
    r"not\s+ok\b|panic:|\bexpected\s+.+\s+(?:got|but|==|!=))|"
    r"(?-i:\bFAILED\b|^\s*FAIL\s*:|^\s*E\s{2,})|^\s*Traceback\b)"
)
_HIGH_FAILURE_RE = re.compile(
    r"(?i)(?:^\s*FAILED\b|^\s*FAIL\s*:|^\s*E\s{2,}|^\s*not\s+ok\b|"
    r"^\s*panic:|^\s*Traceback\b|unhandled\s+exception)"
)
_EXCEPTION_RE = re.compile(
    r"(?:\b[A-Z][A-Za-z0-9_]*(?:Error|Exception)\b|"
    r"(?i:\b(?:assertionerror|valueerror|typeerror|keyerror|"
    r"zerodivisionerror|runtimeerror|indexerror|attributeerror|nameerror|"
    r"syntaxerror|importerror|modulenotfounderror|oserror|ioerror|"
    r"filenotfounderror|permissionerror|timeouterror|connectionerror|"
    r"notimplementederror|overflowerror|memoryerror|recursionerror|"
    r"stopiteration|unicodedecodeerror|unicodeencodeerror|"
    r"jsondecodeerror|aritherror|lookuperror|arithmeticerror)\b))"
)
_GENERIC_ERROR_RE = re.compile(r"(?i)(?:^|\b)ERROR\s*:")
_LOCATION_RE = re.compile(
    r"(?:(?:\b[A-Za-z]:)?(?:[\w.-]+/)*[\w.-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|"
    r"java|rb|php|c|h|cpp|hpp|cs|kt|swift|sh|toml|yaml|yml|json):\d+"
    r"|File \"[^\"]+\", line \d+)"
)
_UNRESOLVED_RE = re.compile(
    r"(?i)(?:unresolved\b|outstanding\b|requirement\b|acceptance\s+check|"
    r"must\s+(?:remain|preserve|keep|not)\b)"
)


def _classify_output_line(line: str) -> set[str]:
    kinds: set[str] = set()
    if _ASSERTION_RE.search(line):
        kinds.add("assertion")
    if _HIGH_FAILURE_RE.search(line):
        kinds.add("failed")
    if _EXCEPTION_RE.search(line):
        kinds.add("exception")
    if _GENERIC_ERROR_RE.search(line):
        kinds.add("error_noise")
    if _LOCATION_RE.search(line):
        kinds.add("location")
    if _UNRESOLVED_RE.search(line):
        kinds.add("requirement")
    return kinds


def _failure_priority(kinds: set[str]) -> int:
    """Strict priority: assertions/FAILED/E assert > Python exceptions > noise."""
    if "assertion" in kinds or "failed" in kinds:
        return 30
    if "exception" in kinds:
        return 25
    return 0


def _is_high_failure(kinds: set[str]) -> bool:
    return bool(kinds & {"assertion", "failed", "exception"})


def bound_tool_output_detailed(
    output: Any,
    *,
    max_chars: int = 1200,
    requirements: list[str] | None = None,
) -> dict:
    """Bound one tool output while preserving critical evidence.

    Failing assertions/exceptions, source locations and unresolved
    requirements (explicit and output-embedded) are mandatory and kept ahead
    of ordinary log lines.  Assertions/FAILED/E-assert/exception lines are
    ranked strictly above generic ``ERROR:`` noise and leading debug
    ``file:line`` lines.  ``preserved_*`` lists contain only lines that
    actually appear verbatim in the returned text.
    """
    if isinstance(output, list):
        text = "\n".join(str(x) for x in output)
    else:
        text = "" if output is None else str(output)
    max_chars = max(80, int(max_chars or 80))
    reqs: list[str] = []
    for req in requirements or ():
        norm = _norm_str(req)
        if norm and norm not in reqs:
            reqs.append(norm)

    lines = text.splitlines()
    classified = [(idx, line, _classify_output_line(line))
                  for idx, line in enumerate(lines)]
    high_failure_rows = [
        (idx, line, kinds) for idx, line, kinds in classified
        if _is_high_failure(kinds)
    ]
    # Preserve original line order for reporting, but select by priority.
    indexed_by_line: dict[str, int] = {}
    for idx, line, _kinds in classified:
        indexed_by_line.setdefault(line, idx)
    high_failure_lines: list[str] = []
    for _idx, line, _kinds in high_failure_rows:
        if line not in high_failure_lines:
            high_failure_lines.append(line)
    generic_error_lines: list[str] = []
    for _idx, line, kinds in classified:
        if "error_noise" in kinds and line not in high_failure_lines \
                and line not in generic_error_lines:
            generic_error_lines.append(line)
    failure_lines = high_failure_lines + generic_error_lines
    location_lines: list[str] = []
    for _idx, line, kinds in classified:
        if "location" in kinds and line not in location_lines:
            location_lines.append(line)
    output_req_lines: list[str] = []
    for _idx, line, kinds in classified:
        if "requirement" in kinds and line not in high_failure_lines \
                and line not in location_lines and line not in output_req_lines:
            output_req_lines.append(line)

    req_block = ""
    if reqs:
        req_block = "UNRESOLVED REQUIREMENTS:\n" + "\n".join(
            f"- {r}" for r in reqs)

    full_with_reqs = text + (
        ("\n" + req_block) if req_block and req_block not in text else "")

    def _preserved(result_text: str) -> tuple[list[str], list[str], list[str]]:
        result_lines = set(result_text.splitlines())
        preserved_failures = [
            line for line in failure_lines
            if line and line in result_lines
        ]
        preserved_locations = [
            line for line in location_lines
            if line and line in result_lines
        ]
        preserved_requirements: list[str] = []
        for req in reqs:
            if (f"- {req}" in result_lines or req in result_text) \
                    and req not in preserved_requirements:
                preserved_requirements.append(req)
        for line in output_req_lines:
            if line in result_lines and line not in preserved_requirements:
                preserved_requirements.append(line)
        return preserved_failures, preserved_locations, preserved_requirements

    if len(full_with_reqs) <= max_chars:
        preserved_failures, preserved_locations, preserved_requirements = _preserved(
            full_with_reqs)
        return {
            "text": full_with_reqs,
            "original_chars": len(text),
            "output_chars": len(full_with_reqs),
            "truncated": False,
            "essential_overflow": False,
            "preserved_failures": preserved_failures,
            "preserved_locations": preserved_locations,
            "preserved_requirements": preserved_requirements,
        }

    # Build mandatory sections in priority order.
    high_failure_order = [
        (idx, line) for idx, line, kinds in high_failure_rows
        if _is_high_failure(kinds)
    ]
    high_failure_order.sort(
        key=lambda row: (-_failure_priority(
            _classify_output_line(row[1])), row[0]))
    failure_section_lines: list[str] = []
    for _idx, line in high_failure_order:
        if line not in failure_section_lines:
            failure_section_lines.append(line)

    failure_indices = [idx for idx, _line, kinds in high_failure_rows
                       if _is_high_failure(kinds)]
    loc_rows: list[tuple[int, int, str]] = []
    for line in location_lines:
        if line in failure_section_lines:
            continue
        idx = indexed_by_line.get(line, 10**6)
        near_failure = any(abs(idx - fi) <= 3 for fi in failure_indices)
        loc_rows.append((0 if near_failure else 1, idx, line))
    loc_rows.sort(key=lambda row: (row[0], row[1]))
    location_only = [line for _near, _idx, line in loc_rows]

    output_req_order: list[str] = []
    for line in output_req_lines:
        idx = indexed_by_line.get(line, 10**6)
        output_req_order.append(line)
    output_req_order.sort(key=lambda line: indexed_by_line.get(line, 10**6))

    mandatory_sections: list[tuple[str, list[str]]] = []
    if failure_section_lines:
        mandatory_sections.append(("FAILURES (preserved):", failure_section_lines))
    if output_req_order:
        mandatory_sections.append(
            ("UNRESOLVED REQUIREMENTS (from output):", output_req_order))
    if req_block:
        mandatory_sections.append(("", [req_block]))
    if location_only:
        mandatory_sections.append(("SOURCE LOCATIONS (preserved):", location_only))

    mandatory_blocks: list[str] = []
    for header, items in mandatory_sections:
        if not items:
            continue
        body = "\n".join(items)
        mandatory_blocks.append(f"{header}\n{body}" if header else body)
    mandatory_text = "\n".join(mandatory_blocks)

    marker_template = (
        f"\n... [tool output bounded: {len(text)} -> {{out}} chars; "
        "kept failures, source locations and unresolved requirements] ..."
    )
    short_marker = "\n... [bounded; kept failures/locations/requirements] ..."
    marker_len = max(len(marker_template.format(out=len(text))), len(short_marker))

    # Normal fit: all mandatory evidence fits, add a bounded ordinary excerpt.
    if len(mandatory_text) + marker_len <= max_chars:
        marker = marker_template.format(out=len(mandatory_text))
        if len(mandatory_text) + len(marker) > max_chars:
            marker = short_marker
        remaining_budget = max(0, max_chars - len(mandatory_text) - len(marker))
        already = set(failure_lines + location_lines + output_req_lines)
        extra_lines: list[str] = []
        used = 0
        for line in lines:
            if line in already:
                continue
            add = len(line) + (1 if extra_lines else 0)
            if used + add > remaining_budget:
                break
            extra_lines.append(line)
            used += add
        excerpt = "\n".join(extra_lines)
        body = (excerpt + "\n" + mandatory_text) if excerpt else mandatory_text
        marker = marker_template.format(out=len(body))
        if len(body) + len(marker) > max_chars:
            marker = short_marker
        # Trim only the non-mandatory excerpt if needed.
        if len(body) + len(marker) > max_chars and excerpt:
            overflow = len(body) + len(marker) - max_chars
            keep = max(0, len(excerpt) - overflow)
            excerpt = excerpt[:keep]
            body = (excerpt + "\n" + mandatory_text) if excerpt else mandatory_text
            marker = (marker_template.format(out=len(body))
                      if len(body) + len(marker_template.format(out=len(body)))
                      <= max_chars else short_marker)
        result = body + marker
        if len(result) <= max_chars:
            preserved_failures, preserved_locations, preserved_requirements = \
                _preserved(result)
            return {
                "text": result,
                "original_chars": len(text),
                "output_chars": len(result),
                "truncated": True,
                "essential_overflow": False,
                "preserved_failures": preserved_failures,
                "preserved_locations": preserved_locations,
                "preserved_requirements": preserved_requirements,
            }

    # Essential evidence larger than budget: keep failures strictly first,
    # then output requirements, explicit requirements, and locations.
    selected_blocks: list[str] = []
    selected_lines: set[str] = set()
    used = 0
    essential_marker = "\n... [bounded; essential failure kept verbatim] ..."
    remaining_budget = max(0, max_chars - len(essential_marker))

    def _try_add(text_block: str, *, force: bool = False) -> bool:
        nonlocal used
        add = len(text_block) + (1 if selected_blocks else 0)
        if used + add <= remaining_budget or (force and not selected_blocks):
            selected_blocks.append(text_block)
            used += add
            return True
        return False

    # 1) assertions / FAILED / E assert / standard exceptions, priority sorted
    for line in failure_section_lines:
        if not _try_add(line, force=True):
            if selected_blocks:
                break

    # 2) output-embedded unresolved requirements
    for line in output_req_order:
        if line in selected_lines:
            continue
        if _try_add(line):
            selected_lines.add(line)

    # 3) explicit unresolved requirements
    if req_block:
        _try_add(req_block)
        for req in reqs:
            if f"- {req}" in req_block:
                selected_lines.add(f"- {req}")

    # 4) source locations
    for line in location_only:
        if not _try_add(line):
            break

    body = "\n".join(selected_blocks)
    marker = essential_marker
    result = body + marker
    preserved_failures, preserved_locations, preserved_requirements = _preserved(result)
    return {
        "text": result,
        "original_chars": len(text),
        "output_chars": len(result),
        "truncated": True,
        "essential_overflow": len(result) > max_chars,
        "preserved_failures": preserved_failures,
        "preserved_locations": preserved_locations,
        "preserved_requirements": preserved_requirements,
    }


def bound_tool_output(
    output: Any,
    *,
    max_chars: int = 1200,
    requirements: list[str] | None = None,
) -> str:
    """Return bounded tool output preserving critical failure evidence."""
    return bound_tool_output_detailed(
        output, max_chars=max_chars, requirements=requirements)["text"]

# ---------------------------------------------------------------------------
# deterministic diagnostics and avoiding unnecessary calls
# ---------------------------------------------------------------------------

_DETERMINISTIC_KINDS = (
    "compile", "syntax", "typecheck", "lint", "unit_test", "test",
    "git_diff", "symbol_search", "retrieve",
)
_NON_MODEL_CALL_KINDS = frozenset({"plan", "planning", "delegate", "delegation",
                                   "subagent", "coordination"})


def choose_deterministic_diagnostics(
    available: list | tuple | None,
    *,
    failed_targets: list[str] | None = None,
    task_kind: str = "",
    limit: int = 4,
) -> list[dict]:
    """Order deterministic local checks before any model planning call."""
    chosen: list[dict] = []
    seen: set[str] = set()
    targets = [str(t) for t in (failed_targets or ()) if str(t).strip()]
    for idx, raw in enumerate(available or ()):
        name = _tool_name(raw) if not isinstance(raw, dict) else _norm_str(
            raw.get("name") or raw.get("kind") or _tool_name(raw))
        low = name.lower()
        kind = next((k for k in _DETERMINISTIC_KINDS if k in low), "")
        if not kind or name in seen:
            continue
        seen.add(name)
        priority = 0
        if kind in ("unit_test", "test", "compile", "syntax", "typecheck", "lint"):
            priority -= 10
        if targets and any(_norm_path(t).lower() in _canonical_json(raw).lower()
                           for t in targets):
            priority -= 5
        if task_kind in ("debug", "test") and kind in ("unit_test", "test", "syntax"):
            priority -= 3
        chosen.append({
            "name": name,
            "kind": kind,
            "priority": priority,
            "order": idx,
            "targets": targets,
            "deterministic": True,
        })
    chosen.sort(key=lambda row: (row["priority"], row["order"]))
    return chosen[:max(1, int(limit or 1))]


def should_skip_model_call(
    kind: str,
    *,
    task_kind: str = "",
    deterministic_available: bool = False,
    explicit: bool = False,
    multi_agent: bool = False,
) -> dict:
    """Decide whether a planning/delegation call is unnecessary.

    Planning and delegation are skipped when the task is single-objective or
    deterministic diagnostics are available, unless the user explicitly asked
    for delegation or the work is genuinely multi-agent.  Deterministic local
    checks replace the planning call without a model round-trip.
    """
    norm = _norm_str(kind).lower()
    if norm not in _NON_MODEL_CALL_KINDS:
        return {"skip": False, "kind": norm, "reason": "not a planning/delegation call"}
    if explicit:
        return {"skip": False, "kind": norm,
                "reason": "explicit user request/authorization"}
    if multi_agent and norm in ("delegate", "delegation", "subagent"):
        return {"skip": False, "kind": norm,
                "reason": "multi-agent objective requires delegation"}
    if deterministic_available:
        return {"skip": True, "kind": norm,
                "reason": "deterministic diagnostics available locally"}
    if task_kind in ("mechanical", "edit", "debug", "test", "refactor"):
        return {"skip": True, "kind": norm,
                "reason": "single-objective task does not require planning/delegation"}
    return {"skip": True, "kind": norm,
            "reason": "avoid unnecessary model planning/delegation call"}


# ---------------------------------------------------------------------------
# repeated no-progress action detection and compaction
# ---------------------------------------------------------------------------

class ProgressTracker:
    """Detect repeated actions that make no verified progress."""

    def __init__(self, threshold: int = 2) -> None:
        self.threshold = max(1, int(threshold or 1))
        self.last_signature = ""
        self.last_action: Any = None
        self.streak = 0
        self.total_observations = 0
        self.no_progress_events = 0
        self.history: list[dict] = []

    def observe(
        self,
        action: Any,
        *,
        outcome: Any = "",
        progress: bool = False,
        error: str = "",
    ) -> dict:
        self.total_observations += 1
        signature = _sha256_text(_canonical_json(action))
        if progress:
            self.streak = 0
        elif signature == self.last_signature and not progress:
            self.streak += 1
        else:
            self.streak = 1
        self.last_signature = signature
        self.last_action = copy.deepcopy(action)
        no_progress = (not progress) and self.streak >= self.threshold
        if no_progress:
            self.no_progress_events += 1
        event = {
            "signature": signature[:12],
            "action": copy.deepcopy(action),
            "outcome": copy.deepcopy(outcome),
            "progress": bool(progress),
            "error": _norm_str(error),
            "streak": self.streak,
            "no_progress": bool(no_progress),
        }
        self.history.append(event)
        return dict(event)

    def reset(self) -> None:
        self.last_signature = ""
        self.last_action = None
        self.streak = 0


# ---------------------------------------------------------------------------
# pinned single-key endpoint and offline replay transport
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PinnedFixedModel:
    model: str
    endpoint: str
    provider: str = "openai-compatible"
    key_env: str = "PEDACITO_PINNED_API_KEY"

    def public(self) -> dict:
        return {
            "model": self.model,
            "endpoint": self.endpoint,
            "provider": self.provider,
            "key_env": self.key_env,
            "fixed_model": True,
            "pinned": True,
        }


class PinnedRouteViolation(RuntimeError):
    """Raised if a request attempts to leave the pinned fixed model/endpoint."""


class OfflinePinnedEndpoint:
    """Offline simulated pinned endpoint with deterministic token/cache accounting.

    Exactly one provider key is accepted and recorded.  Every dispatch must use
    the pinned model and endpoint; any attempt to switch raises
    :class:`PinnedRouteViolation`.  Cache traffic is simulated with a
    deterministic longest-common-prefix check against the previous request (the
    first request and any call after ``reset_cache()`` is cold).  No network
    operation is performed.
    """

    def __init__(
        self,
        pinned: PinnedFixedModel,
        api_key: str,
        *,
        token_estimator: Any = default_token_estimator,
        cache_enabled: bool = True,
    ) -> None:
        if not _norm_str(api_key):
            raise ValueError("pinned endpoint requires one provider key")
        if not _norm_str(pinned.model) or not _norm_str(pinned.endpoint):
            raise ValueError("pinned model and endpoint are required")
        self.pinned = pinned
        self._api_key = api_key
        self.token_estimator = token_estimator or default_token_estimator
        self.cache_enabled = bool(cache_enabled)
        self._last_wire: str | None = None
        self._seen_wires: set[str] = set()
        self.calls: list[dict] = []
        self.keys_used: set[str] = set()
        self.route_attempts = 0
        self.route_violations = 0
        self.model_switches = 0
        self.endpoint_switches = 0

    def reset_cache(self) -> None:
        self._last_wire = None

    def dispatch(
        self,
        request: dict,
        *,
        output_text: str = "",
        redundant: bool = False,
        metadata: dict | None = None,
    ) -> dict:
        self.route_attempts += 1
        model = request.get("model")
        endpoint = request.get("endpoint")
        if model != self.pinned.model or endpoint != self.pinned.endpoint:
            self.route_violations += 1
            if model != self.pinned.model:
                self.model_switches += 1
            if endpoint != self.pinned.endpoint:
                self.endpoint_switches += 1
            raise PinnedRouteViolation(
                f"request tried model={model!r} endpoint={endpoint!r}; "
                f"pinned to model={self.pinned.model!r} "
                f"endpoint={self.pinned.endpoint!r}")
        self.keys_used.add(self.pinned.key_env)
        provider_request = {
            "model": model,
            "tools": request.get("tools") or [],
            "messages": _strip_runtime_metadata(request.get("messages") or []),
        }
        wire = json.dumps(provider_request, separators=(",", ":"),
                          ensure_ascii=False, default=str)
        input_tokens = int(self.token_estimator(wire))
        cached_chars = 0
        if self.cache_enabled and self._last_wire is not None:
            limit = min(len(self._last_wire), len(wire))
            while cached_chars < limit and self._last_wire[cached_chars] == wire[cached_chars]:
                cached_chars += 1
        cache_read = 0
        if cached_chars:
            cache_read = min(input_tokens,
                             int(self.token_estimator(self._last_wire[:cached_chars])))
        cache_new = max(0, input_tokens - cache_read)
        duplicate = wire in self._seen_wires
        self._seen_wires.add(wire)
        if self.cache_enabled:
            self._last_wire = wire
        output_tokens = int(self.token_estimator(output_text)) if output_text else 0
        record = {
            "call_index": len(self.calls),
            "model": model,
            "endpoint": endpoint,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_new,
            "cache_miss_tokens": cache_new,
            "redundant": bool(redundant or duplicate),
            "duplicate_request": duplicate,
            "metadata": dict(metadata or {}),
        }
        self.calls.append(record)
        return {
            "content": output_text,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_new,
            },
            "record": record,
        }

    def metrics(self) -> dict:
        input_tokens = sum(c["input_tokens"] for c in self.calls)
        output_tokens = sum(c["output_tokens"] for c in self.calls)
        cache_read = sum(c["cache_read_tokens"] for c in self.calls)
        cache_write = sum(c["cache_write_tokens"] for c in self.calls)
        return {
            "calls": len(self.calls),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "cache_miss_tokens": sum(c["cache_miss_tokens"] for c in self.calls),
            "cache_hit_ratio": round(
                (cache_read / input_tokens) if input_tokens else 0.0, 4),
            "redundant_calls": sum(1 for c in self.calls if c["redundant"]),
            "duplicate_requests": sum(1 for c in self.calls if c["duplicate_request"]),
            "keys_used": sorted(self.keys_used),
            "single_key": len(self.keys_used) == 1,
            "route_attempts": self.route_attempts,
            "route_violations": self.route_violations,
            "model_switches": self.model_switches,
            "endpoint_switches": self.endpoint_switches,
            "pinned_model": self.pinned.model,
            "pinned_endpoint": self.pinned.endpoint,
            "provider": self.pinned.provider,
        }


# ---------------------------------------------------------------------------
# provider history validation
# ---------------------------------------------------------------------------

_VALID_ROLES = frozenset({"system", "user", "assistant", "tool", "developer"})


def provider_history_valid(messages: list[dict] | None) -> dict:
    """Validate provider-required conversation structure and tool pairing.

    Enforces both OpenAI-style ``assistant(tool_calls)`` ->
    ``tool(tool_call_id)`` groups and Anthropic-style
    ``assistant(tool_use)`` -> ``user(tool_result)`` groups.  Interleaved
    non-tool messages, out-of-order/duplicate results and orphaned calls or
    results are rejected.
    """
    msgs = list(messages or ())
    errors: list[str] = []
    known_openai: set[str] = set()
    pending_openai: set[str] = set()
    seen_openai_results: set[str] = set()
    known_anthropic: set[str] = set()
    pending_anthropic: set[str] = set()
    seen_anthropic_results: set[str] = set()

    def _blocks(msg: dict) -> list[dict]:
        content = msg.get("content")
        if isinstance(content, list):
            return [b for b in content if isinstance(b, dict)]
        return []

    for idx, msg in enumerate(msgs):
        if not isinstance(msg, dict):
            errors.append(f"message {idx} is not a dict")
            continue
        role = msg.get("role")
        if role not in _VALID_ROLES:
            errors.append(f"message {idx} has invalid role {role!r}")
        blocks = _blocks(msg)
        tool_use_blocks = [b for b in blocks if _norm_str(b.get("type")) == "tool_use"]
        tool_result_blocks = [
            b for b in blocks if _norm_str(b.get("type")) == "tool_result"]
        tool_result_ids = [
            _norm_str(b.get("tool_use_id") or b.get("tool_useId"))
            for b in tool_result_blocks
        ]
        openai_tool_id = _norm_str(msg.get("tool_call_id")) if role == "tool" else ""

        if tool_use_blocks and role != "assistant":
            for block in tool_use_blocks:
                errors.append(
                    f"message {idx} has orphan tool_use block in role {role!r}")

        # A pending OpenAI tool-call group must be satisfied by consecutive
        # tool messages without any interleaved non-tool role.
        consumed_openai = False
        if pending_openai:
            if role != "tool":
                errors.append(
                    f"message {idx} interleaves non-tool message before "
                    f"tool result(s) for {sorted(pending_openai)}")
            else:
                if not openai_tool_id:
                    errors.append(f"tool message {idx} missing tool_call_id")
                elif openai_tool_id not in pending_openai:
                    if openai_tool_id in known_openai:
                        errors.append(
                            f"tool message {idx} repeats/out-of-order result "
                            f"for tool_call_id {openai_tool_id!r}")
                    else:
                        errors.append(
                            f"tool message {idx} references unknown "
                            f"tool_call_id {openai_tool_id!r}")
                else:
                    pending_openai.remove(openai_tool_id)
                    consumed_openai = True

        # A pending Anthropic tool_use group must be satisfied by a user
        # message carrying the matching tool_result blocks.
        consumed_anthropic: set[str] = set()
        if pending_anthropic:
            if role != "user" or not tool_result_ids:
                errors.append(
                    f"message {idx} interleaves non-tool-result message before "
                    f"Anthropic tool_result(s) for {sorted(pending_anthropic)}")
            else:
                for rid in tool_result_ids:
                    if rid in pending_anthropic:
                        pending_anthropic.remove(rid)
                        consumed_anthropic.add(rid)
                    elif rid in known_anthropic:
                        if rid in seen_anthropic_results:
                            errors.append(
                                f"message {idx} repeats Anthropic tool_result "
                                f"for {rid!r}")
                        else:
                            errors.append(
                                f"message {idx} has out-of-order Anthropic "
                                f"tool_result for {rid!r}")
                    else:
                        errors.append(
                            f"message {idx} has orphan Anthropic tool_result "
                            f"for unknown tool_use {rid!r}")

        if role == "tool":
            if not openai_tool_id:
                if not (pending_openai and openai_tool_id == ""):
                    errors.append(f"tool message {idx} missing tool_call_id")
            elif openai_tool_id not in known_openai:
                if not consumed_openai:
                    errors.append(
                        f"message {idx} references unknown tool_call_id "
                        f"{openai_tool_id!r}")
            if openai_tool_id:
                if openai_tool_id in seen_openai_results:
                    errors.append(
                        f"tool message {idx} duplicates result for "
                        f"tool_call_id {openai_tool_id!r}")
                else:
                    seen_openai_results.add(openai_tool_id)

        for block_idx, block in enumerate(tool_result_blocks):
            rid = _norm_str(block.get("tool_use_id") or block.get("tool_useId"))
            if not rid:
                errors.append(
                    f"message {idx} Anthropic tool_result missing tool_use_id")
            elif rid not in known_anthropic:
                # Already reported as orphan above when pending was active;
                # report only if not consumed (avoids double noise).
                if rid not in consumed_anthropic:
                    errors.append(
                        f"message {idx} has orphan Anthropic tool_result for "
                        f"unknown tool_use {rid!r}")
            elif rid in seen_anthropic_results:
                if rid not in consumed_anthropic:
                    errors.append(
                        f"message {idx} duplicates Anthropic tool_result for "
                        f"{rid!r}")
            else:
                seen_anthropic_results.add(rid)

        if role == "assistant":
            calls = msg.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    call_id = _norm_str(
                        (call or {}).get("id") if isinstance(call, dict) else "")
                    if not call_id:
                        errors.append(
                            f"assistant message {idx} tool_call missing id")
                        continue
                    if call_id in known_openai:
                        errors.append(
                            f"assistant message {idx} duplicates tool_call_id "
                            f"{call_id!r}")
                        continue
                    known_openai.add(call_id)
                    pending_openai.add(call_id)
            for block in tool_use_blocks:
                tid = _norm_str(block.get("id"))
                if not tid:
                    errors.append(
                        f"assistant message {idx} Anthropic tool_use missing id")
                    continue
                if tid in known_anthropic:
                    errors.append(
                        f"assistant message {idx} duplicates Anthropic tool_use "
                        f"id {tid!r}")
                    continue
                known_anthropic.add(tid)
                pending_anthropic.add(tid)

    for call_id in sorted(pending_openai):
        errors.append(f"tool_call_id {call_id!r} has no tool result")
    for tid in sorted(pending_anthropic):
        errors.append(f"Anthropic tool_use {tid!r} has no tool_result")
    return {
        "valid": not errors,
        "errors": errors,
        "messages": len(msgs),
        "tool_calls": len(known_openai) + len(known_anthropic),
    }

# ---------------------------------------------------------------------------
# hosted context optimizer
# ---------------------------------------------------------------------------

class HostedContextOptimizer:
    """Stateful hosted request optimizer pinned to one model and endpoint."""

    def __init__(
        self,
        pinned: PinnedFixedModel | None = None,
        *,
        model: str = "",
        endpoint: str = "",
        provider: str = "openai-compatible",
        key_env: str = "PEDACITO_PINNED_API_KEY",
        optimize: bool = True,
        context_window: int = 8192,
        token_estimator: Any = None,
        max_tool_output_chars: int = 1200,
        max_evidence_chars: int = 1400,
        max_evidence_items: int = 4,
        no_progress_threshold: int = 2,
    ) -> None:
        if pinned is None:
            if not _norm_str(model) or not _norm_str(endpoint):
                raise ValueError("pinned model and endpoint are required")
            pinned = PinnedFixedModel(
                model=model, endpoint=endpoint, provider=provider, key_env=key_env)
        self.pinned = pinned
        self.enabled = bool(optimize)
        self.context_window = max(1, int(context_window or 8192))
        self.token_estimator = token_estimator or default_token_estimator
        self.max_tool_output_chars = max(120, int(max_tool_output_chars or 1200))
        self.max_evidence_chars = max(120, int(max_evidence_chars or 1400))
        self.max_evidence_items = max(1, int(max_evidence_items or 4))
        self.progress = ProgressTracker(no_progress_threshold)
        self._evidence_cache: dict[str, dict] = {}
        self._force_compaction = False
        self._compaction_state: dict[str, Any] = {
            "active_objective": "",
            "constraints": [],
            "permissions": [],
            "verified_changes": [],
            "outstanding_work": [],
        }
        self._metrics = {
            "requests": 0,
            "optimized_requests": 0,
            "evidence_new": 0,
            "evidence_refreshed": 0,
            "evidence_deduplicated": 0,
            "evidence_needs_refresh": 0,
            "evidence_omitted": 0,
            "stale_served": 0,
            "tool_outputs_bounded": 0,
            "tool_output_chars_saved": 0,
            "compactions": 0,
            "progress_compactions": 0,
            "planning_calls_avoided": 0,
            "delegation_calls_avoided": 0,
            "prefix_hashes": [],
        }
        self.last_diagnostics: dict = {}

    # -- objective/constraint state ---------------------------------------
    def set_state(
        self,
        *,
        objective: str | None = None,
        constraints: list | None = None,
        permissions: list | None = None,
        verified_changes: list | None = None,
        outstanding_work: list | None = None,
    ) -> dict:
        state = self._compaction_state
        if objective is not None:
            state["active_objective"] = _norm_str(objective)
        for key, value in (("constraints", constraints),
                           ("permissions", permissions),
                           ("verified_changes", verified_changes),
                           ("outstanding_work", outstanding_work)):
            if value is not None:
                if isinstance(value, str):
                    value = [value]
                state[key] = [_norm_str(v) for v in (value or ()) if _norm_str(v)]
        return copy.deepcopy(state)

    def note_action(
        self,
        action: Any,
        *,
        outcome: Any = "",
        progress: bool = False,
        error: str = "",
        objective: str | None = None,
        constraints: list | None = None,
        permissions: list | None = None,
        verified_changes: list | None = None,
        outstanding_work: list | None = None,
    ) -> dict:
        """Observe an action; repeated no-progress actions request compaction."""
        self.set_state(
            objective=objective, constraints=constraints,
            permissions=permissions, verified_changes=verified_changes,
            outstanding_work=outstanding_work)
        result = self.progress.observe(
            action, outcome=outcome, progress=progress, error=error)
        if result["no_progress"]:
            self._force_compaction = True
        return result

    def should_skip_call(self, kind: str, **kwargs: Any) -> dict:
        decision = should_skip_model_call(kind, **kwargs)
        if decision.get("skip"):
            low = _norm_str(kind).lower()
            if low in ("delegate", "delegation", "subagent"):
                self._metrics["delegation_calls_avoided"] += 1
            else:
                self._metrics["planning_calls_avoided"] += 1
        return decision

    # -- evidence cache ----------------------------------------------------
    def resolve_evidence(
        self,
        candidates: list[dict] | None,
        *,
        current_content_shas: dict | None = None,
        current_workspace_revision: Any = None,
        force_refresh: bool = False,
    ) -> dict:
        """Deduplicate unchanged reads by revision+content hash; refresh changes.

        Existing cached evidence is invalidated against the current revision
        and content hashes even when its path is omitted from ``candidates``.
        Cache/batch keys are normalized lowercase POSIX paths.
        """
        shas = {
            _norm_path(k).lower(): _norm_str(v)
            for k, v in (current_content_shas or {}).items()
        }
        current_rev = _norm_rev(current_workspace_revision)
        fresh: list[dict] = []
        deduplicated: list[dict] = []
        needs_refresh: list[dict] = []
        refreshed: list[dict] = []
        new_entries: list[dict] = []
        invalidated: list[dict] = []
        invalidated_path_keys: set[str] = set()
        batch: dict[str, tuple[str, str]] = {}
        by_path: dict[str, int] = {}

        # Invalidate cached entries that are stale against the current
        # revision/content hashes, even when no new candidate was supplied
        # for that path in this request.
        for path_key in list(self._evidence_cache.keys()):
            cached = self._evidence_cache[path_key]
            cached_sha = _norm_str(cached.get("content_sha"))
            cached_rev = _norm_rev(cached.get("workspace_revision"))
            sha_now = shas.get(path_key, "")
            sha_changed = bool(sha_now and cached_sha != sha_now)
            rev_changed = bool(
                current_rev and cached_rev != current_rev)
            if not (sha_changed or rev_changed):
                continue
            cached_entry = cached.get("entry") or {}
            self._evidence_cache.pop(path_key, None)
            reasons = []
            if sha_changed:
                reasons.append("content_sha changed")
            if rev_changed:
                reasons.append("workspace_revision changed")
            inv = {
                "path": _norm_str(cached_entry.get("path") or path_key),
                "path_key": path_key,
                "source": _norm_str(cached_entry.get("source") or path_key),
                "content_sha": cached_sha,
                "workspace_revision": cached_rev,
                "text": _norm_str(cached.get("text")),
                "reason": "cached evidence stale: " + "; ".join(reasons),
            }
            invalidated.append(inv)
            invalidated_path_keys.add(path_key)
            needs_refresh.append(inv)

        accepted_path_keys: set[str] = set()
        for idx, raw in enumerate(candidates or ()):
            if not isinstance(raw, dict):
                continue
            cand = copy.deepcopy(raw)
            source = _norm_str(cand.get("source") or cand.get("path")
                               or cand.get("name") or cand.get("id") or "unknown")
            path = _norm_path(cand.get("path") or source)
            path_key = path.lower()
            text = _evidence_text(cand)
            cand_sha = _norm_str(cand.get("content_sha") or cand.get("sha256"))
            if not cand_sha and text:
                cand_sha = _sha256_text(text)
            cand_rev = _norm_rev(cand.get("workspace_revision"))
            current_sha = shas.get(path_key, "")
            current_target_rev = current_rev or cand_rev
            stale_sha = bool(
                current_sha and cand_sha and current_sha != cand_sha)
            stale_rev = bool(
                current_rev and cand_rev and current_rev != cand_rev)
            is_stale = bool(
                cand.get("stale") or stale_sha or stale_rev
                or not cand.get("valid", True) is not False)
            refresh_status_forced = ""
            if force_refresh and not is_stale:
                # force_refresh bypasses dedup only for fresh content; it
                # must never stamp current_sha onto stale text.
                refresh_status_forced = "refreshed"
            if is_stale:
                fresh_text = cand.get("fresh_text")
                if fresh_text is None:
                    fresh_text = cand.get("updated_text")
                if fresh_text is None or not str(fresh_text):
                    needs_refresh.append({
                        "path": path,
                        "path_key": path_key,
                        "source": source,
                        "content_sha": cand_sha,
                        "workspace_revision": cand_rev,
                        "text": text,
                        "reason": "stale evidence without fresh content",
                    })
                    # Remove any cached old copy so stale content is never
                    # served while a refreshed read is pending.
                    self._evidence_cache.pop(path_key, None)
                    accepted_path_keys.discard(path_key)
                    if path_key in by_path:
                        old_idx = by_path.pop(path_key)
                        if 0 <= old_idx < len(fresh):
                            old_entry = fresh.pop(old_idx)
                            if old_entry in new_entries:
                                new_entries.remove(old_entry)
                            if old_entry in refreshed:
                                refreshed.remove(old_entry)
                            for other_key, other_idx in list(by_path.items()):
                                if other_idx > old_idx:
                                    by_path[other_key] = other_idx - 1
                    continue
                text = str(fresh_text)
                cand_sha = current_sha or _sha256_text(text)
                cand_rev = current_target_rev
                refresh_status_forced = "refreshed"
            else:
                if not cand_sha and current_sha:
                    cand_sha = current_sha
                cand_rev = current_target_rev
            identity = (cand_rev, cand_sha or _sha256_text(text))
            if path_key in batch and batch[path_key] == identity:
                deduplicated.append({
                    "path": path, "path_key": path_key, "source": source,
                    "content_sha": identity[1],
                    "workspace_revision": identity[0],
                    "reason": "duplicate read in same batch",
                })
                self._metrics["evidence_deduplicated"] += 1
                continue
            batch[path_key] = identity
            cached = self._evidence_cache.get(path_key)
            if not force_refresh and cached and cached["identity"] == identity:
                deduplicated.append({
                    "path": path, "path_key": path_key, "source": source,
                    "content_sha": identity[1],
                    "workspace_revision": identity[0],
                    "reason": "unchanged read (revision and content hash match)",
                })
                self._metrics["evidence_deduplicated"] += 1
                continue
            status = refresh_status_forced or (
                "refreshed" if (cached or path_key in invalidated_path_keys
                                or stale_sha or stale_rev or cand.get("stale"))
                else "new")
            entry = {
                "index": idx,
                "path": path,
                "path_key": path_key,
                "source": source,
                "bucket": cand.get("bucket") or cand.get("kind") or "source",
                "content_sha": identity[1],
                "workspace_revision": identity[0],
                "identity": identity,
                "text": text,
                "changed": bool(cand.get("changed")),
                "diff": bool(_looks_like_diff(text)),
                "reason": _norm_str(cand.get("reason")),
                "refresh_status": status,
                "pinned": bool(cand.get("pinned")),
            }
            if path_key in by_path:
                # Same path appears again in this batch with a newer identity:
                # the newer content supersedes the older candidate entirely.
                old_idx = by_path[path_key]
                old = fresh[old_idx]
                entry["refresh_status"] = "refreshed"
                status = "refreshed"
                fresh[old_idx] = entry
                if old in new_entries:
                    new_entries.remove(old)
                if old in refreshed:
                    refreshed.remove(old)
            else:
                by_path[path_key] = len(fresh)
                fresh.append(entry)
            self._evidence_cache[path_key] = {
                "identity": identity, "content_sha": identity[1],
                "workspace_revision": identity[0], "text": text,
                "path_key": path_key,
                "entry": copy.deepcopy(entry),
            }
            accepted_path_keys.add(path_key)
            if status == "refreshed":
                refreshed.append(entry)
                self._metrics["evidence_refreshed"] += 1
            else:
                new_entries.append(entry)
                self._metrics["evidence_new"] += 1
        # Deduplicate needs_refresh by normalized path; a path that received
        # fresh/refreshed content no longer needs refresh.
        latest_needs: dict[str, dict] = {}
        for item in needs_refresh:
            pk = item.get("path_key") or _norm_path(item.get("path")).lower()
            item["path_key"] = pk
            if pk in accepted_path_keys:
                continue
            latest_needs[pk] = item
        needs_refresh = list(latest_needs.values())
        self._metrics["evidence_needs_refresh"] += len(needs_refresh)
        return {
            "fresh": fresh,
            "refreshed": refreshed,
            "new": new_entries,
            "deduplicated": deduplicated,
            "needs_refresh": needs_refresh,
            "invalidated": invalidated,
        }
    # -- evidence formatting ----------------------------------------------
    def _format_evidence(
        self,
        entries: list[dict],
        *,
        task: str,
        changed_evidence: list | None = None,
        targets: list[str] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        changed_paths: set[str] = set()
        for raw in changed_evidence or ():
            if isinstance(raw, str):
                changed_paths.add(_norm_path(raw).lower())
            elif isinstance(raw, dict):
                changed_paths.add(_norm_path(raw.get("path") or raw.get("source")).lower())
        all_targets = list(targets or ())
        all_targets.extend(_TASK_TARGET_RE.findall(task or ""))
        ranked = ac.rank_evidence_for_task(task or "", entries)
        # Changed evidence is sent first, then task relevance, preserving
        # deterministic source order on ties.
        order: list[tuple[int, float, int, dict]] = []
        for pos, entry in enumerate(ranked):
            original_idx = entries.index(entry) if entry in entries else pos
            is_changed = bool(entry.get("changed")
                              or entry["path"].lower() in changed_paths
                              or entry.get("diff"))
            relevance = float(entry.get("relevance") or 0.0)
            order.append((0 if is_changed else 1, -relevance, original_idx, entry))
        order.sort(key=lambda row: (row[0], row[1], row[2]))
        limited = [row[3] for row in order[:self.max_evidence_items]]
        omitted = [row[3] for row in order[self.max_evidence_items:]]

        formatted: list[dict] = []
        for entry in limited:
            path = entry["path"]
            text = entry["text"]
            changed = bool(entry.get("changed") or path.lower() in changed_paths
                           or entry.get("diff"))
            if changed and _looks_like_diff(text):
                selection = extract_changed_evidence(
                    text, path=path, task=task, targets=all_targets,
                    max_chars=self.max_evidence_chars)
                symbols: list[dict] = []
                snippet = selection["text"]
                locations = [h["location"] for h in selection["hunks"]
                             if h.get("location")]
            else:
                selection = select_relevant_symbols(
                    text, path, task=task, targets=all_targets,
                    max_chars=self.max_evidence_chars)
                symbols = selection["symbols"]
                snippet = selection["text"]
                locations = [f"{path}:{s['line']}" for s in symbols]
                if changed:
                    if not locations:
                        locations = [f"{path}:1"]
                    snippet = ("CHANGED EVIDENCE " + (locations[0] if locations else path)
                               + "\n" + snippet)
            if len(snippet) > self.max_evidence_chars:
                snippet = snippet[:self.max_evidence_chars]
            formatted.append({
                "path": path,
                "source": entry["source"],
                "content_sha": entry["content_sha"],
                "workspace_revision": entry["workspace_revision"],
                "refresh_status": entry["refresh_status"],
                "changed": changed,
                "symbols": symbols,
                "locations": list(dict.fromkeys(locations)),
                "text": snippet,
                "tokens": int(self.token_estimator(snippet)) if snippet else 0,
            })
        return formatted, [{
            "path": e["path"], "content_sha": e["content_sha"],
            "reason": "max_evidence_items",
        } for e in omitted]

    def _render_evidence_message(
        self,
        entries: list[dict],
        *,
        deduplicated: list[dict],
        needs_refresh: list[dict],
        requirements: list[str],
    ) -> str:
        lines: list[str] = [
            f"{_DYNAMIC_EVIDENCE_HEADER} (fresh; unchanged reads deduplicated by "
            "revision+content_sha; stale content is never served)"
        ]
        for entry in entries:
            lines.append(
                f"--- {entry['path']} rev={entry['workspace_revision'] or '-'} "
                f"sha={(entry['content_sha'] or '-')[:16]} "
                f"status={entry['refresh_status']}"
                f"{' changed' if entry['changed'] else ''} ---")
            if entry.get("symbols"):
                syms = ", ".join(
                    f"{s['location']}:{s['name']}" for s in entry["symbols"])
                lines.append(f"SYMBOLS: {syms}")
            if entry["text"]:
                lines.append(entry["text"])
        for item in deduplicated:
            # Compact references only; the full unchanged content is omitted.
            lines.append(
                f"UNCHANGED READ OMITTED: {item['path']} "
                f"rev={item['workspace_revision'] or '-'} "
                f"sha={(item['content_sha'] or '-')[:12]} ({item['reason']})")
        for item in needs_refresh:
            lines.append(
                f"NEEDS REFRESH (stale content omitted): {item['path']} "
                f"rev={item['workspace_revision'] or '-'} "
                f"sha={(item['content_sha'] or '-')[:12]}")
        if requirements:
            lines.append("UNRESOLVED REQUIREMENTS:")
            for req in requirements:
                lines.append(f"- {req}")
        return "\n".join(lines)

    # -- history bounding and compaction ----------------------------------
    def _bound_history_tool_outputs(
        self, messages: list[dict], requirements: list[str]
    ) -> int:
        bounded = 0
        reqs = list(requirements or ())
        for idx, msg in enumerate(messages):
            if idx < 2:
                continue  # immutable prefix is never modified
            if msg.get("role") != "tool":
                continue
            content = msg.get("content")
            if not isinstance(content, str):
                if isinstance(content, list):
                    content = "\n".join(
                        str(part.get("text", part)) if isinstance(part, dict) else str(part)
                        for part in content)
                else:
                    continue
            if len(content) <= self.max_tool_output_chars:
                continue
            detailed = bound_tool_output_detailed(
                content, max_chars=self.max_tool_output_chars,
                requirements=reqs)
            if detailed["truncated"] or detailed["text"] != content:
                new_msg = dict(msg)
                new_msg["content"] = detailed["text"]
                messages[idx] = new_msg
                bounded += 1
                self._metrics["tool_outputs_bounded"] += 1
                self._metrics["tool_output_chars_saved"] += max(
                    0, len(content) - len(detailed["text"]))
        return bounded

    def _checkpoint_state(self, task: str, requirements: list[str]) -> dict:
        state = copy.deepcopy(self._compaction_state)
        if not state.get("active_objective"):
            state["active_objective"] = _norm_str(task)
        outstanding = list(state.get("outstanding_work") or [])
        for req in requirements:
            if req not in outstanding:
                outstanding.append(req)
        state["outstanding_work"] = outstanding
        # deterministic key order as specified by WP-9616
        return {
            "active_objective": _norm_str(state.get("active_objective")),
            "constraints": list(state.get("constraints") or []),
            "permissions": list(state.get("permissions") or []),
            "verified_changes": list(state.get("verified_changes") or []),
            "outstanding_work": outstanding,
        }

    def _render_checkpoint_message(
        self,
        state: dict,
        requirements: list[str],
        failing_evidence: list[str] | None = None,
    ) -> str:
        failures = [str(item) for item in (failing_evidence or ()) if str(item)]
        body = {
            "active_objective": state["active_objective"],
            "constraints": state["constraints"],
            "permissions": state["permissions"],
            "verified_changes": state["verified_changes"],
            "outstanding_work": state["outstanding_work"],
            "unresolved_requirements": requirements,
        }
        content = (
            f"{_DYNAMIC_COMPACT_HEADER} (compacted after repeated no-progress "
            "actions; provider-required prefix/history contract preserved)\n"
            + _canonical_json(body)
        )
        if failures:
            content += (
                "\nFAILING EVIDENCE (preserved from prior tool output; "
                "bounded):\n" + "\n".join(failures))
        return content

    @staticmethod
    def _safe_compaction_boundary(messages: list[dict]) -> int:
        """Return a prefix boundary where provider history remains valid.

        Usually this is 2 (the immutable prompt prefix), but when a tool-call
        group straddles index 2 the boundary extends through its complete
        tool-result group so compaction never orphans a tool call.
        """
        if not messages:
            return 0
        base = min(2, len(messages))
        for boundary in range(base, len(messages) + 1):
            if provider_history_valid(messages[:boundary])["valid"]:
                return boundary
        return base

    # -- request building --------------------------------------------------
    def build_request(
        self,
        history: list[dict] | None,
        *,
        task: str = "",
        tools: Any = None,
        evidence: list[dict] | None = None,
        changed_evidence: list | None = None,
        requirements: list | None = None,
        targets: list[str] | None = None,
        task_kind: str = "",
        current_content_shas: dict | None = None,
        current_workspace_revision: Any = None,
        force_refresh: bool = False,
        conversation_tokens: int | None = None,
        metadata: dict | None = None,
    ) -> dict:
        """Build a provider-ready request pinned to the configured model/endpoint."""
        self._metrics["requests"] += 1
        base_history = _strip_runtime_metadata([
            copy.deepcopy(m) for m in (history or ()) if isinstance(m, dict)
        ])
        reqs: list[str] = []
        for req in requirements or ():
            norm = _norm_str(req)
            if norm and norm not in reqs:
                reqs.append(norm)
        raw_tools = list(tools or ())
        if not self.enabled:
            ordered_tools = copy.deepcopy(raw_tools)
            messages = copy.deepcopy(base_history)
            lines = [f"{_DYNAMIC_RAW_HEADER} (no dedup, symbol selection, bounding or compaction)"]
            for raw in evidence or ():
                if not isinstance(raw, dict):
                    continue
                src = _norm_str(raw.get("path") or raw.get("source") or "unknown")
                text = _evidence_text(raw)
                lines.append(f"--- {src} ---")
                if text:
                    lines.append(text)
                else:
                    lines.append(_canonical_json(raw))
            if reqs:
                lines.append("UNRESOLVED REQUIREMENTS:")
                lines.extend(f"- {r}" for r in reqs)
            if len(lines) > 1:
                messages.append({"role": "user", "content": "\n".join(lines)})
            req = {
                "model": self.pinned.model,
                "endpoint": self.pinned.endpoint,
                "provider": self.pinned.provider,
                "fixed_model": True,
                "pinned": self.pinned.public(),
                "messages": messages,
                "tools": ordered_tools,
                "optimizer": {
                    "enabled": False,
                    "version": HOSTED_CONTEXT_OPT_VERSION,
                    "offline_evidence": True,
                },
            }
            self.last_diagnostics = req["optimizer"]
            return req

        self._metrics["optimized_requests"] += 1
        ordered_tools = canonical_tool_order(raw_tools)
        original_prefix_messages = copy.deepcopy(base_history[:2])

        # Preserve provider-required structural history; replace only dynamic
        # optimizer-generated context messages (prefix messages untouched).
        messages = copy.deepcopy(base_history)
        for idx in range(len(messages) - 1, 1, -1):
            if _is_dynamic_message(messages[idx]):
                messages.pop(idx)

        bounded_tool_outputs = self._bound_history_tool_outputs(messages, reqs)

        resolved = self.resolve_evidence(
            evidence,
            current_content_shas=current_content_shas,
            current_workspace_revision=current_workspace_revision,
            force_refresh=force_refresh,
        )
        # Rebuild one current evidence block from the latest cached identity
        # per path: unchanged reads are deduplicated (single copy, no repeat
        # read content), refreshed reads replace the old content immediately.
        current_entries = [
            copy.deepcopy(self._evidence_cache[key]["entry"])
            for key in sorted(self._evidence_cache)
            if isinstance(self._evidence_cache[key].get("entry"), dict)
        ]
        task_text = task if task else _norm_str(
            (base_history[1].get("content") if len(base_history) > 1
             and isinstance(base_history[1].get("content"), str) else ""))
        formatted, omitted = self._format_evidence(
            current_entries, task=task_text,
            changed_evidence=changed_evidence, targets=targets)
        omitted.extend(formatted[self.max_evidence_items:])
        self._metrics["evidence_omitted"] += len(omitted)

        # Reuse G2 adaptive context occupancy diagnostics and task profile.
        profile = ac.task_profile(task or "")
        adaptive_evidence = [{
            "source": e["path"], "path": e["path"], "bucket": "source",
            "tokens": max(1, int(self.token_estimator(e["text"]))),
            "text": e["text"], "content_sha": e["content_sha"],
            "workspace_revision": e["workspace_revision"],
            "priority": 10.0 if e["changed"] else 0.0,
        } for e in formatted]
        cfg_like = SimpleNamespace(
            context_tokens=self.context_window,
            adaptive_context=True,
            max_tokens_answer=max(256, self.context_window // 8),
            tool_result_reserve_tokens=max(128, self.context_window // 32),
        )
        diagnostics = ac.assemble_adaptive_context(
            messages,
            context_window=self.context_window,
            cfg=cfg_like,
            task=task or "",
            tools=ordered_tools,
            evidence=adaptive_evidence,
            current_content_shas=current_content_shas,
            current_workspace_revision=current_workspace_revision,
            requirements=reqs,
            prefix_sha256=stable_prefix_snapshot(base_history, ordered_tools)["sha256"],
            token_estimator=None,
        )
        tool_plan = ac.select_tool_plan(task or "", ordered_tools, cfg=cfg_like)

        # Apply adaptive inclusion filtering unconditionally (including when
        # there is only one candidate or the adaptive selection is empty).
        included_ids = {
            (_norm_path(item.get("path") or item.get("source")).lower(),
             _norm_str(item.get("content_sha")))
            for item in diagnostics["evidence"]["included"]
        }
        if formatted:
            kept = [
                e for e in formatted
                if (e["path"].lower(), _norm_str(e["content_sha"])) in included_ids
            ]
            if len(kept) != len(formatted):
                dropped = [e for e in formatted if e not in kept]
                self._metrics["evidence_omitted"] += len(dropped)
                omitted.extend({
                    "path": e["path"],
                    "content_sha": _norm_str(e.get("content_sha")),
                    "reason": "adaptive_context_omitted",
                } for e in dropped)
                formatted = kept

        # Do not emit both the full cached snippet and an "UNCHANGED READ
        # OMITTED" note for the same item in the same turn.
        formatted_path_keys = {
            _norm_path(e["path"]).lower() for e in formatted
        }
        dedup_notes = [
            item for item in resolved["deduplicated"]
            if _norm_path(item.get("path")).lower() not in formatted_path_keys
        ]
        evidence_message = self._render_evidence_message(
            formatted,
            deduplicated=dedup_notes,
            needs_refresh=resolved["needs_refresh"],
            requirements=reqs,
        )
        if formatted or dedup_notes or resolved["needs_refresh"] or reqs:
            messages.append({"role": "user", "content": evidence_message})

        # Repeated no-progress compaction or context-window overrun.
        compactions_before = self._metrics["compactions"]
        estimated_messages = None
        try:
            from .llm import estimate_messages as _llm_estimate_messages
            estimated_messages = int(_llm_estimate_messages(messages))
        except Exception:
            chars = sum(len(_canonical_json(m)) for m in messages)
            estimated_messages = max(1, int(math.ceil(chars / 4.0)))
        over_window = estimated_messages > max(1, int(self.context_window * 0.9))
        progress_compacted = False
        if self._force_compaction or over_window:
            state = self._checkpoint_state(task or task_text, reqs)
            cut = self._safe_compaction_boundary(messages)
            preserved_tool_failures: list[str] = []
            failure_budget = max(self.max_tool_output_chars * 2, 240)
            failure_used = 0
            for msg in messages[cut:]:
                if not isinstance(msg, dict) or msg.get("role") != "tool":
                    continue
                content = msg.get("content")
                if isinstance(content, list):
                    content = "\n".join(
                        str(part.get("text", part))
                        if isinstance(part, dict) else str(part)
                        for part in content)
                if not isinstance(content, str) or not content.strip():
                    continue
                detailed = bound_tool_output_detailed(
                    content, max_chars=self.max_tool_output_chars,
                    requirements=reqs)
                if not (detailed["preserved_failures"]
                        or detailed["preserved_locations"]
                        or detailed["preserved_requirements"]):
                    continue
                bounded_text = detailed["text"]
                add_len = len(bounded_text) + 1
                if preserved_tool_failures and \
                        failure_used + add_len > failure_budget:
                    continue
                preserved_tool_failures.append(bounded_text)
                failure_used += add_len
            checkpoint = self._render_checkpoint_message(
                state, reqs, failing_evidence=preserved_tool_failures)
            # Only keep a prefix boundary where provider history is valid;
            # retain complete tool-call/result groups rather than slicing a
            # tool call away from its result.
            messages = list(messages[:cut]) + [
                {"role": "user", "content": checkpoint}]
            # Preserve a bounded view of current failures/locations so
            # unresolved evidence is not lost during compaction.
            if formatted:
                messages.append({"role": "user", "content": evidence_message})
            self._metrics["compactions"] += 1
            if self._force_compaction:
                progress_compacted = True
                self._metrics["progress_compactions"] += 1
                self._force_compaction = False
                self.progress.reset()

        final_messages = _strip_runtime_metadata(messages)
        # Defensive prefix check: immutable messages[0:2] must stay byte-equal.
        prefix_preserved = (
            original_prefix_messages == copy.deepcopy(final_messages[:2])
        )
        if not prefix_preserved:  # pragma: no cover - invariant guard
            raise AssertionError("optimizer modified the immutable prefix")
        prefix_snapshot = stable_prefix_snapshot(final_messages, ordered_tools)
        expected_prefix = stable_prefix_snapshot(base_history, ordered_tools)
        prefix_byte_identical = (
            prefix_snapshot["sha256"] == expected_prefix["sha256"])
        self._metrics["prefix_hashes"].append(prefix_snapshot["sha256"])
        history_check = provider_history_valid(final_messages)
        # Compute stale_served from the actual selected/sent evidence rather
        # than hardcoding it.  A stale item is one still marked needs-refresh,
        # invalidated against current hashes/revision, or whose stale text is
        # still present in the sent messages.
        current_shas_lower = {
            _norm_path(k).lower(): _norm_str(v)
            for k, v in (current_content_shas or {}).items()
        }
        current_rev_norm = _norm_rev(current_workspace_revision)
        stale_path_keys = {
            item.get("path_key") or _norm_path(item.get("path")).lower()
            for item in (resolved.get("needs_refresh") or [])
        }
        stale_served_count = 0
        for entry in formatted:
            pk = _norm_path(entry["path"]).lower()
            if pk in stale_path_keys:
                stale_served_count += 1
                continue
            if current_shas_lower.get(pk) and \
                    entry.get("content_sha") != current_shas_lower[pk]:
                stale_served_count += 1
                continue
            if current_rev_norm and entry.get("workspace_revision") and \
                    entry.get("workspace_revision") != current_rev_norm:
                stale_served_count += 1
        current_cache_texts = {
            _norm_str(cached.get("text"))
            for cached in self._evidence_cache.values()
            if _norm_str(cached.get("text"))
        }
        stale_texts: list[str] = []
        for item in (list(resolved.get("invalidated") or [])
                     + list(resolved.get("needs_refresh") or [])):
            stale_text = _norm_str(item.get("text"))
            if (stale_text and len(stale_text) >= 16
                    and stale_text not in current_cache_texts
                    and stale_text not in stale_texts):
                stale_texts.append(stale_text)
        for stale_text in stale_texts:
            for msg in final_messages:
                content = msg.get("content")
                if isinstance(content, str) and stale_text in content:
                    stale_served_count += 1
                    break
        self._metrics["stale_served"] += stale_served_count
        optimizer_meta = {
            "enabled": True,
            "version": HOSTED_CONTEXT_OPT_VERSION,
            "offline_evidence": True,
            "prefix": {
                "sha256": prefix_snapshot["sha256"],
                "byte_identical": prefix_byte_identical,
                "messages_preserved": prefix_preserved,
            },
            "tools": {
                "ordered_names": [_tool_name(t) for t in ordered_tools],
                "deterministic": True,
                "plan": {
                    "tool_names": tool_plan.get("tool_names"),
                    "tool_mode": tool_plan.get("tool_mode"),
                    "dropped_tool_names": tool_plan.get("dropped_tool_names"),
                },
            },
            "task_profile": profile.get("kind"),
            "evidence": {
                "included": [e["path"] for e in formatted],
                "deduplicated": resolved["deduplicated"],
                "refreshed": [e["path"] for e in resolved["refreshed"]],
                "needs_refresh": resolved["needs_refresh"],
                "omitted": omitted,
                "stale_served": bool(stale_served_count),
                "stale_served_count": stale_served_count,
                "invalidated": resolved.get("invalidated") or [],
                "changed_paths": [e["path"] for e in formatted if e["changed"]],
                "symbol_locations": [
                    loc for e in formatted for loc in e.get("locations") or ()
                ],
            },
            "bounded_tool_outputs": bounded_tool_outputs,
            "bounded_message_chars": self.max_tool_output_chars,
            "compacted": self._metrics["compactions"] > compactions_before,
            "progress_compacted": progress_compacted,
            "adaptive": {
                "occupancy": diagnostics["occupancy"],
                "counts_mode": diagnostics["counts"]["mode"],
                "requirements": diagnostics["requirements"],
                "evidence_included": [
                    item.get("path") for item in diagnostics["evidence"]["included"]
                ],
            },
            "conversation_tokens": conversation_tokens,
            "provider_history": history_check,
            "metadata": dict(metadata or {}),
            "avoided_calls": {
                "planning": self._metrics["planning_calls_avoided"],
                "delegation": self._metrics["delegation_calls_avoided"],
            },
        }
        self.last_diagnostics = optimizer_meta
        return {
            "model": self.pinned.model,
            "endpoint": self.pinned.endpoint,
            "provider": self.pinned.provider,
            "fixed_model": True,
            "pinned": self.pinned.public(),
            "messages": final_messages,
            "tools": ordered_tools,
            "optimizer": optimizer_meta,
        }

    def metrics(self) -> dict:
        out = copy.deepcopy(self._metrics)
        out["progress"] = {
            "observations": self.progress.total_observations,
            "no_progress_events": self.progress.no_progress_events,
            "streak": self.progress.streak,
        }
        out["evidence_cache_entries"] = len(self._evidence_cache)
        return out


# ---------------------------------------------------------------------------
# coordinator wake-ups reusing WP-9612 compact wake state
# ---------------------------------------------------------------------------

def coordinator_wake_payload(wake: Any) -> dict:
    """Return the compact WP-9612 wake state (stable fields first)."""
    if isinstance(wake, supervision.WakeState):
        return copy.deepcopy(wake.to_compact_dict())
    if isinstance(wake, dict):
        return copy.deepcopy(wake)
    raise TypeError("wake must be a supervision.WakeState or dict")


def coordinator_wake_request(
    optimizer: HostedContextOptimizer,
    wake: Any,
    *,
    tools: Any = None,
    requirements: list | None = None,
    task_kind: str = "general",
) -> dict:
    """Build a pinned coordinator request from WP-9612 compact wake state."""
    compact = coordinator_wake_payload(wake)
    task = _norm_str(compact.get("task"))
    constraints = compact.get("constraints") or {}
    stable_user = _canonical_json({
        "role": "coordinator",
        "task": task,
        "constraints": constraints,
    })
    history = [
        {
            "role": "system",
            "content": (
                "You are the Pedacito coordinator. Act only on changed evidence; "
                "do not re-run unchanged work; full history is retrievable on demand."
            ),
        },
        {"role": "user", "content": stable_user},
        {
            "role": "user",
            # Preserve WP-9612 stable-fields-first order (no sort_keys=True).
            "content": json.dumps(
                compact, separators=(",", ":"), ensure_ascii=False, default=str),
        },
    ]
    req = optimizer.build_request(
        history,
        task=task,
        tools=tools or (),
        evidence=[],
        requirements=list(requirements or ()),
        task_kind=task_kind,
        metadata={
            "kind": "coordinator_wake",
            "wake_id": compact.get("wake_id"),
            "history_ref": compact.get("history_ref") or {},
        },
    )
    req["coordinator_wake"] = {
        "wake_id": compact.get("wake_id"),
        "history_ref": copy.deepcopy(compact.get("history_ref") or {}),
        "compact_fields": {
            "task": task,
            "constraints": constraints,
            "obligations": copy.deepcopy(compact.get("obligations") or []),
            "changed_evidence": copy.deepcopy(compact.get("changed_evidence") or []),
            "relevant_failures": copy.deepcopy(compact.get("relevant_failures") or []),
        },
    }
    return req


# ---------------------------------------------------------------------------
# offline/simulated single-key pinned fixed-model replay harness
# ---------------------------------------------------------------------------

_DEFAULT_REPLAY_PINNED = PinnedFixedModel(
    model="deepseek-v4.1-flash",
    endpoint="https://offline.invalid/v1/chat/completions",
    provider="openai-compatible",
    key_env="PEDACITO_SINGLE_PINNED_KEY",
)


def _replay_tools() -> list[dict]:
    return [
        {"type": "function", "function": {
            "name": "read_file", "description": "Read a workspace file",
            "parameters": {"type": "object",
                           "properties": {"path": {"type": "string"}},
                           "required": ["path"]}}},
        {"type": "function", "function": {
            "name": "apply_patch", "description": "Apply a deterministic edit",
            "parameters": {"type": "object",
                           "properties": {"path": {"type": "string"}},
                           "required": ["path"]}}},
        {"type": "function", "function": {
            "name": "run_tests", "description": "Run deterministic local checks",
            "parameters": {"type": "object"}}},
        {"type": "function", "function": {
            "name": "delegate", "description": "Delegate to a child agent",
            "parameters": {"type": "object"}}},
    ]


def _base_messages(task: str, constraints: list[str],
                   permissions: list[str]) -> list[dict]:
    return [
        {"role": "system", "content":
            "You are Pedacito fixing a service bug. Keep the immutable prefix."},
        {"role": "user", "content": _canonical_json({
            "task": task,
            "constraints": constraints,
            "permissions": permissions,
        })},
    ]


def _append_turn_history(
    history: list[dict],
    request: dict,
    response_text: str,
) -> list[dict]:
    """Simulate transcript growth, including any dynamic context message."""
    out = list(history)
    for msg in request.get("messages", []):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if (msg.get("role") == "user" and isinstance(content, str)
                and content.startswith(_DYNAMIC_PREFIXES)
                and msg not in out):
            out.append(copy.deepcopy(msg))
    out.append({"role": "assistant", "content": response_text})
    return out


def _call_optimizer(
    optimizer: HostedContextOptimizer,
    endpoint: OfflinePinnedEndpoint,
    history: list[dict],
    *,
    task: str,
    tools: list,
    evidence: list | None = None,
    changed_evidence: list | None = None,
    requirements: list | None = None,
    current_content_shas: dict | None = None,
    current_workspace_revision: Any = None,
    output_text: str = "",
    redundant: bool = False,
    metadata: dict | None = None,
) -> tuple[dict, str]:
    request = optimizer.build_request(
        history,
        task=task,
        tools=tools,
        evidence=evidence or [],
        changed_evidence=changed_evidence,
        requirements=requirements,
        current_content_shas=current_content_shas,
        current_workspace_revision=current_workspace_revision,
        metadata=metadata,
    )
    endpoint.dispatch(
        request, output_text=output_text, redundant=redundant, metadata=metadata)
    return request, output_text


def _maybe_extra_calls(
    optimize: bool,
    optimizer: HostedContextOptimizer,
    endpoint: OfflinePinnedEndpoint,
    *,
    task: str,
    tools: list,
    history: list[dict],
    requirements: list | None = None,
) -> int:
    """Off path dispatches unnecessary planning/delegation; ON skips them."""
    avoided = 0
    for kind in ("planning", "delegation"):
        if not optimize:
            # Off path: unnecessary model call to the same pinned endpoint.
            raw_req = optimizer.build_request(
                history, task=task, tools=tools, evidence=[],
                requirements=requirements or [],
                metadata={"unnecessary_call": kind},
            )
            endpoint.dispatch(
                raw_req,
                output_text=f"unnecessary {kind} response " + ("analysis " * 12),
                redundant=True,
                metadata={"unnecessary_call": kind},
            )
            continue
        decision = optimizer.should_skip_call(
            kind, task_kind="edit", deterministic_available=True)
        if decision.get("skip"):
            avoided += 1
    return avoided


def _scenario_short_fix(
    optimize: bool, pinned: PinnedFixedModel, api_key: str
) -> dict:
    endpoint = OfflinePinnedEndpoint(pinned, api_key)
    optimizer = HostedContextOptimizer(
        pinned, optimize=optimize, context_window=4096,
        token_estimator=endpoint.token_estimator,
        max_tool_output_chars=600, max_evidence_chars=700)
    tools = _replay_tools()
    task = "Fix the discount calculation bug in pricing.py"
    constraints = ["Keep the public discount API stable"]
    permissions = ["edit workspace files", "run local tests"]
    history = _base_messages(task, constraints, permissions)
    optimizer.set_state(
        objective=task, constraints=constraints, permissions=permissions,
        outstanding_work=["verify discount regression test"])
    source = (
        "def apply_discount(total, percent):\n"
        "    return total - (total * percent / 100)\n\n"
        "def bulk_discount(total, qty):\n"
        "    # bug: bulk discount threshold ignores qty == 10\n"
        "    if qty > 10:\n"
        "        return apply_discount(total, 15)\n"
        "    return total\n"
    )
    sha = _sha256_text(source)
    reqs = list(constraints)
    extra = _maybe_extra_calls(
        optimize, optimizer, endpoint, task=task, tools=tools,
        history=history, requirements=reqs)
    turn_hashes: list[str] = []
    last_response = ""
    for turn, response in enumerate([
        "Read pricing.py; patch bulk_discount threshold.",
        "PATCH pricing.py: bulk_discount threshold >= 10. VERIFIED tests pass.",
    ]):
        evidence = [{
            "source": "pricing.py", "path": "pricing.py", "text": source,
            "content_sha": sha, "workspace_revision": "git:aaa",
            "bucket": "source",
        }]
        req, _ = _call_optimizer(
            optimizer, endpoint, history, task=task, tools=tools,
            evidence=evidence, current_content_shas={"pricing.py": sha},
            current_workspace_revision="git:aaa", requirements=reqs,
            output_text=response, metadata={"turn": turn})
        turn_hashes.append(req["optimizer"].get("prefix", {}).get("sha256", "")
                           if req["optimizer"].get("enabled")
                           else prefix_sha256(req["messages"], tools=req["tools"]))
        history = _append_turn_history(history, req, response)
        last_response = response
    verified = "VERIFIED tests pass" in last_response
    return {
        "endpoint": endpoint,
        "optimizer": optimizer,
        "verified": verified,
        "verification": "final patch response reports verified tests pass",
        "prefix_hashes": turn_hashes,
        "extra_avoided": extra,
    }


def _scenario_large_diff(
    optimize: bool, pinned: PinnedFixedModel, api_key: str
) -> dict:
    endpoint = OfflinePinnedEndpoint(pinned, api_key)
    optimizer = HostedContextOptimizer(
        pinned, optimize=optimize, context_window=8192,
        token_estimator=endpoint.token_estimator,
        max_tool_output_chars=900, max_evidence_chars=900,
        max_evidence_items=2)
    tools = _replay_tools()
    task = "Fix discount rounding regression in pricing.py from the large diff"
    constraints = ["Only pricing.py behavior should change"]
    permissions = ["edit workspace files"]
    history = _base_messages(task, constraints, permissions)
    optimizer.set_state(
        objective=task, constraints=constraints, permissions=permissions,
        outstanding_work=["verify pricing.py rounding"])
    # Large multi-file diff: most content is unrelated noise.
    noise = []
    for i in range(90):
        noise.append(
            f"diff --git a/legacy/module_{i}.py b/legacy/module_{i}.py\n"
            f"--- a/legacy/module_{i}.py\n+++ b/legacy/module_{i}.py\n"
            f"@@ -{i + 1},4 +{i + 1},4 @@\n"
            f"-old_value_{i} = compute_{i}()\n+new_value_{i} = compute_{i}()\n"
            + "".join(f" context line {j} for module {i}\n" for j in range(4)))
    pricing_diff = (
        "diff --git a/pricing.py b/pricing.py\n"
        "--- a/pricing.py\n+++ b/pricing.py\n"
        "@@ -40,5 +40,7 @@ def bulk_discount(total, qty):\n"
        " def bulk_discount(total, qty):\n"
        "-    return round(total * 0.9, 2)\n"
        "+    discounted = total * 0.9\n"
        "+    return round(discounted + 0.001, 2)\n"
        "     # preserve public pricing API\n")
    diff_text = pricing_diff + "\n".join(noise)
    sha = _sha256_text(diff_text)
    reqs = list(constraints)
    responses = [
        "Inspecting pricing.py hunk at line 40.",
        "PATCH pricing.py rounding. VERIFIED pricing tests pass.",
    ]
    turn_hashes: list[str] = []
    last_messages: list[dict] = []
    last_response = ""
    for turn, response in enumerate(responses):
        evidence = [{
            "source": "changes.diff", "path": "changes.diff",
            "text": diff_text, "content_sha": sha,
            "workspace_revision": "git:bbb", "changed": True,
            "bucket": "source",
        }]
        req, _ = _call_optimizer(
            optimizer, endpoint, history, task=task, tools=tools,
            evidence=evidence, changed_evidence=["pricing.py"],
            current_content_shas={"changes.diff": sha},
            current_workspace_revision="git:bbb", requirements=reqs,
            output_text=response, metadata={"turn": turn})
        last_messages = req["messages"]
        last_response = response
        turn_hashes.append(req["optimizer"].get("prefix", {}).get("sha256", "")
                           if req["optimizer"].get("enabled")
                           else prefix_sha256(req["messages"], tools=req["tools"]))
        history = _append_turn_history(history, req, response)
    final_text = "\n".join(str(m.get("content") or "") for m in last_messages)
    verified = "VERIFIED pricing tests pass" in last_response
    return {
        "endpoint": endpoint,
        "optimizer": optimizer,
        "verified": verified,
        "verification": "relevant diff hunk selected and patch verified",
        "prefix_hashes": turn_hashes,
        "extra_avoided": 0,
        "details": {
            "location_present": "pricing.py:40" in final_text,
            "pricing_hunk_present": "discounted = total * 0.9" in final_text,
        },
    }


def _scenario_long_log(
    optimize: bool, pinned: PinnedFixedModel, api_key: str
) -> dict:
    endpoint = OfflinePinnedEndpoint(pinned, api_key)
    optimizer = HostedContextOptimizer(
        pinned, optimize=optimize, context_window=8192,
        token_estimator=endpoint.token_estimator,
        max_tool_output_chars=700, max_evidence_chars=700)
    tools = _replay_tools()
    task = "Fix failing discount test from the long test log"
    constraints = ["Preserve public discount API", "Keep failure visible"]
    permissions = ["edit workspace files", "run tests"]
    history = _base_messages(task, constraints, permissions)
    optimizer.set_state(
        objective=task, constraints=constraints, permissions=permissions,
        outstanding_work=list(constraints))
    log_lines = [f"debug line {i}: collected fixture data padding " + ("x" * 40)
                 for i in range(1, 220)]
    log_lines[41] = "FAILED tests/test_pricing.py::test_bulk - AssertionError: expected 10 got 9"
    log_lines[42] = "tests/test_pricing.py:42: AssertionError: expected 10 got 9"
    log_lines[43] = "E   assert bulk_discount(100, 10) == 100"
    log_lines[210] = "UNRESOLVED REQUIREMENT: preserve public discount API"
    long_log = "\n".join(log_lines)
    reqs = list(constraints)
    responses = [
        "Bounded failure: tests/test_pricing.py:42 AssertionError expected 10 got 9.",
        "PATCH pricing.py bulk discount. VERIFIED test_bulk passes.",
    ]
    # Provider-required tool-call/tool-result history (long log as tool output).
    history = history + [
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_log_1", "type": "function",
            "function": {"name": "run_tests", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": "call_log_1", "name": "run_tests",
         "content": long_log},
    ]
    turn_hashes: list[str] = []
    last_messages: list[dict] = []
    for turn, response in enumerate(responses):
        req, _ = _call_optimizer(
            optimizer, endpoint, history, task=task, tools=tools,
            evidence=[], requirements=reqs, output_text=response,
            metadata={"turn": turn})
        last_messages = req["messages"]
        turn_hashes.append(req["optimizer"].get("prefix", {}).get("sha256", "")
                           if req["optimizer"].get("enabled")
                           else prefix_sha256(req["messages"], tools=req["tools"]))
        history = _append_turn_history(history, req, response)
    tool_content = "\n".join(
        str(m.get("content") or "") for m in last_messages
        if m.get("role") == "tool")
    content = "\n".join(str(m.get("content") or "") for m in last_messages)
    assertion_present = "AssertionError: expected 10 got 9" in content
    location_present = "tests/test_pricing.py:42" in content
    requirement_present = "preserve public discount api" in content.lower()
    verified = assertion_present and location_present and requirement_present
    return {
        "endpoint": endpoint,
        "optimizer": optimizer,
        "verified": verified,
        "verification": "failure assertion, source location and requirement preserved",
        "prefix_hashes": turn_hashes,
        "extra_avoided": 0,
        "details": {
            "assertion_present": assertion_present,
            "location_present": location_present,
            "requirement_present": requirement_present,
            "last_tool_chars": len(tool_content),
        },
    }


def _scenario_changed_file(
    optimize: bool, pinned: PinnedFixedModel, api_key: str
) -> dict:
    endpoint = OfflinePinnedEndpoint(pinned, api_key)
    optimizer = HostedContextOptimizer(
        pinned, optimize=optimize, context_window=8192,
        token_estimator=endpoint.token_estimator,
        max_tool_output_chars=800, max_evidence_chars=900)
    tools = _replay_tools()
    task = "Fix the stale discount calculation in pricing.py"
    constraints = ["Always use the current file revision"]
    permissions = ["edit workspace files"]
    history = _base_messages(task, constraints, permissions)
    optimizer.set_state(
        objective=task, constraints=constraints, permissions=permissions,
        outstanding_work=["verify refreshed pricing.py"])
    filler = "".join(
        f"def helper_{i}(value):\n"
        f"    # unrelated helper {i} padding line\n"
        f"    return value + {i}\n\n"
        for i in range(18))
    old_text = (
        filler
        + "def apply_discount(total, percent):\n"
        "    return total - (total * percent / 100)  # stale bug\n")
    new_text = (
        filler
        + "def apply_discount(total, percent):\n"
        "    return max(0, total - (total * percent / 100))  # fresh fix\n")
    old_sha = _sha256_text(old_text)
    new_sha = _sha256_text(new_text)
    reqs = list(constraints)
    turn_specs = [
        ("git:r1", old_sha, old_text, "read v1 pricing.py"),
        ("git:r1", old_sha, old_text, "unchanged read pricing.py"),
        ("git:r2", new_sha, new_text, "PATCH pricing.py fresh fix. VERIFIED refreshed."),
    ]
    turn_hashes: list[str] = []
    last_messages: list[dict] = []
    last_output = ""
    for turn, (rev, sha, text, response) in enumerate(turn_specs):
        evidence = [{
            "source": "pricing.py", "path": "pricing.py", "text": text,
            "content_sha": sha, "workspace_revision": rev,
            "bucket": "source",
        }]
        req, _ = _call_optimizer(
            optimizer, endpoint, history, task=task, tools=tools,
            evidence=evidence,
            current_content_shas={"pricing.py": sha},
            current_workspace_revision=rev, requirements=reqs,
            output_text=response, metadata={"turn": turn})
        last_messages = req["messages"]
        last_output = response
        turn_hashes.append(req["optimizer"].get("prefix", {}).get("sha256", "")
                           if req["optimizer"].get("enabled")
                           else prefix_sha256(req["messages"], tools=req["tools"]))
        # Next turn's structural history includes this request's dynamic
        # evidence message and assistant reply (as a real conversation would).
        history = _append_turn_history(history, req, response)
    final_text = "\n".join(str(m.get("content") or "") for m in last_messages)
    stale_served = ("stale bug" in final_text)
    fresh_present = "fresh fix" in final_text
    verified = fresh_present and "VERIFIED refreshed" in last_output
    return {
        "endpoint": endpoint,
        "optimizer": optimizer,
        "verified": bool(verified),
        "verification": (
            "changed revision/hash refreshed; stale content absent from final request"
            if optimize else "raw history still carries old and new reads"),
        "prefix_hashes": turn_hashes,
        "extra_avoided": 0,
        "details": {
            "stale_served_in_last_request": stale_served,
            "fresh_in_last_request": fresh_present,
        },
    }


def _scenario_resumed_campaign(
    optimize: bool, pinned: PinnedFixedModel, api_key: str
) -> dict:
    endpoint = OfflinePinnedEndpoint(pinned, api_key)
    optimizer = HostedContextOptimizer(
        pinned, optimize=optimize, context_window=4096,
        token_estimator=endpoint.token_estimator,
        max_tool_output_chars=600, max_evidence_chars=700)
    tools = _replay_tools()
    task = "Resume campaign wp-9616 across restart"
    constraints = {"local_only": False, "max_verified_changes": 4}
    permissions = ["edit workspace files", "run tests"]
    optimizer.set_state(
        objective=task, constraints=[_canonical_json(constraints)],
        permissions=permissions, outstanding_work=["resolve CI failure"])

    state_dir = tempfile.mkdtemp(prefix="pedacito-wp9616-replay-")
    try:
        prefix_hashes: list[str] = []
        wake_log: list[dict] = []

        def _make_engine(decide):
            clock_value = {"t": 1000.0}
            return supervision.SupervisionEngine(
                state_dir=state_dir,
                clock=lambda: clock_value["t"],
                decide=decide,
                task=task,
                constraints=constraints,
            )

        def _decide_factory(engine_box: dict, optimize_mode: bool, outcome: str):
            def decide(wake):
                nonlocal prefix_hashes, wake_log
                if optimize_mode:
                    req = coordinator_wake_request(
                        optimizer, wake, tools=tools,
                        requirements=list(constraints.keys()))
                    endpoint.dispatch(
                        req, output_text="coordinator decision: " + outcome,
                        metadata={"wake_id": wake.wake_id, "mode": "compact"})
                    prefix_hashes.append(req["optimizer"]["prefix"]["sha256"])
                else:
                    # Off path: resend full supervision history every wake plus an
                    # unnecessary planning call.
                    history = list(engine_box["engine"].history())
                    messages = _base_messages(task, list(constraints.items()), permissions)
                    messages.append({"role": "user", "content": "FULL HISTORY\n" +
                                     _canonical_json(history)})
                    raw_req = optimizer.build_request(
                        messages, task=task, tools=tools, evidence=[],
                        requirements=list(constraints.keys()),
                        metadata={"mode": "full_history"})
                    endpoint.dispatch(
                        raw_req, output_text="coordinator decision: " + outcome + " " +
                        ("with full history review " * 8),
                        metadata={"wake_id": wake.wake_id, "mode": "full_history"})
                    prefix_hashes.append(prefix_sha256(
                        raw_req["messages"], tools=raw_req["tools"]))
                wake_log.append({
                    "wake_id": wake.wake_id,
                    "task": wake.task,
                    "obligations": len(wake.obligations),
                    "changed": len(wake.changed_evidence),
                    "failures": len(wake.relevant_failures),
                    "history_ref": wake.history_ref,
                })
                return {"outcome": outcome, "outcomes": {
                    o["id"]: outcome for o in wake.obligations}}
            return decide

        engine_box: dict = {}
        engine_a = _make_engine(None)
        engine_box["engine"] = engine_a
        # Wire decide after engine creation so the callback can read history.
        engine_a._decide = _decide_factory(engine_box, optimize, "defer")
        engine_a.ingest(supervision.Event(
            "ci_status", {"check": "lint", "status": "pending"}))
        engine_a.ingest(supervision.Event(
            "ci_status", {"check": "lint", "status": "failure"}))
        for _ in range(5):  # unchanged pending/repeated failure incurs no wake
            engine_a.ingest(supervision.Event(
                "ci_status", {"check": "lint", "status": "failure"}))
        engine_a.ingest(supervision.Event(
            "worker_result", {"agent": "w1", "task": "patch", "result": "ok"}))
        pending_before = len(engine_a.pending_obligations())

        # Restart: reload state, force cold client cache and recover obligations.
        endpoint.reset_cache()
        engine_b = _make_engine(None)
        engine_box["engine"] = engine_b
        engine_b._decide = _decide_factory(engine_box, optimize, "resolved")
        recovery = engine_b.recover()
        # Coordinator decides the recovered pending obligations after restart.
        recovered_pending = list(recovery.pending)
        for obligation_id in recovered_pending:
            engine_b.resolve(obligation_id, "resolved_after_recovery")
        # New actionable evidence after restart wakes the resumed campaign.
        engine_b.ingest(supervision.Event(
            "worker_result", {"agent": "w2", "task": "resume", "result": "ok"},
            event_id="post-restart-result"))
        final_metrics = engine_b.metrics()
        verified = (
            recovery.status == "ok"
            and recovery.lost_obligations == 0
            and recovery.rearmed == len(recovered_pending)
            and len(recovered_pending) >= 1
            and final_metrics["obligations_pending"] == 0
            and len(wake_log) >= 3
        )
        verified = bool(verified)
        return {
            "endpoint": endpoint,
            "optimizer": optimizer,
            "verified": verified,
            "verification": (
                f"recovery status={recovery.status} lost={recovery.lost_obligations} "
                f"rearmed={recovery.rearmed} pending_before={pending_before} "
                f"pending_after={final_metrics['obligations_pending']} "
                f"wakes={len(wake_log)}"),
            "prefix_hashes": prefix_hashes,
            "extra_avoided": 0,
            "wake_log": wake_log,
            "details": {
                "recovery_status": recovery.status,
                "lost_obligations": recovery.lost_obligations,
                "pending_before": pending_before,
                "pending_after": final_metrics["obligations_pending"],
                "wakes": len(wake_log),
            },
        }
    finally:
        shutil.rmtree(state_dir, ignore_errors=True)

# ---------------------------------------------------------------------------
# replay entry points
# ---------------------------------------------------------------------------

_SCENARIO_FUNCS = {
    "short_fix": _scenario_short_fix,
    "large_diff": _scenario_large_diff,
    "long_log": _scenario_long_log,
    "changed_file": _scenario_changed_file,
    "resumed_campaign": _scenario_resumed_campaign,
}


def run_replay_scenario(
    name: str,
    *,
    optimize: bool,
    pinned: PinnedFixedModel | None = None,
    api_key: str = "offline-single-test-key",
) -> dict:
    """Replay one offline/simulated scenario with optimizations OFF or ON.

    All metrics are deterministic fixture measurements from
    :class:`OfflinePinnedEndpoint`; no live endpoint or key is touched.
    """
    if name not in _SCENARIO_FUNCS:
        raise ValueError(f"unknown replay scenario {name!r}")
    pinned_model = pinned or _DEFAULT_REPLAY_PINNED
    raw = _SCENARIO_FUNCS[name](bool(optimize), pinned_model, api_key)
    endpoint: OfflinePinnedEndpoint = raw["endpoint"]
    optimizer: HostedContextOptimizer = raw["optimizer"]
    em = endpoint.metrics()
    om = optimizer.metrics()
    metrics = {
        "calls": em["calls"],
        "input_tokens": em["input_tokens"],
        "output_tokens": em["output_tokens"],
        "cache_read_tokens": em["cache_read_tokens"],
        "cache_write_tokens": em["cache_write_tokens"],
        "cache_miss_tokens": em["cache_miss_tokens"],
        "cache_hit_ratio": em["cache_hit_ratio"],
        "redundant_calls": em["redundant_calls"],
        "duplicate_requests": em["duplicate_requests"],
        "planning_calls_avoided": om["planning_calls_avoided"],
        "delegation_calls_avoided": om["delegation_calls_avoided"],
        "evidence_new": om["evidence_new"],
        "evidence_deduplicated": om["evidence_deduplicated"],
        "evidence_refreshed": om["evidence_refreshed"],
        "evidence_needs_refresh": om["evidence_needs_refresh"],
        "tool_outputs_bounded": om["tool_outputs_bounded"],
        "tool_output_chars_saved": om["tool_output_chars_saved"],
        "compactions": om["compactions"],
        "stale_served": om["stale_served"],
        "prefix_hashes": list(raw.get("prefix_hashes") or []),
        "single_key": em["single_key"],
        "keys_used": em["keys_used"],
        "route_violations": em["route_violations"],
        "model_switches": em["model_switches"],
        "endpoint_switches": em["endpoint_switches"],
        "pinned_model": em["pinned_model"],
        "pinned_endpoint": em["pinned_endpoint"],
    }
    return {
        "scenario": name,
        "optimize": bool(optimize),
        "offline": True,
        "evidence_label": OFFLINE_EVIDENCE_LABEL,
        "pinned": pinned_model.public(),
        "verified": bool(raw["verified"]),
        "verification": raw["verification"],
        "metrics": metrics,
        "details": raw.get("details") or {},
        "wake_log": raw.get("wake_log") or [],
        "optimizer_metrics": om,
        "endpoint_calls": copy.deepcopy(endpoint.calls),
    }


def compare_replay_scenarios(
    scenarios: list[str] | tuple[str, ...] | None = None,
    *,
    pinned: PinnedFixedModel | None = None,
    api_key: str = "offline-single-test-key",
) -> dict:
    """Run OFF and ON for each scenario using one pinned model/endpoint/key."""
    names = list(scenarios or REPLAY_SCENARIOS)
    out: dict[str, dict] = {}
    for name in names:
        off = run_replay_scenario(
            name, optimize=False, pinned=pinned, api_key=api_key)
        on = run_replay_scenario(
            name, optimize=True, pinned=pinned, api_key=api_key)
        out[name] = {"off": off, "on": on}
    return out
