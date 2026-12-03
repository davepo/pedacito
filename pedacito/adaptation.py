"""Model adaptation: trace insights and an eval-gated prompt/skill optimizer.

    pdc tune . --from-traces                 # offline insights + dry-run diff
    pdc tune . --from-traces --optimize      # dev/holdout eval gate
    pdc tune . --from-traces --apply         # write the reviewed skill file

Three offline pieces (WP-5205):

* :func:`analyze_traces` reads the redacted ChatML trajectories under
  ``.pedacito/trajectories/`` and counts recurring failure signals
  (edit mismatches, tool loops, import/syntax errors, timeouts);
* :func:`propose_skill_diff` turns those insights into a human-readable
  unified diff for ONE Markdown/text file under ``.pedacito/skills/`` or
  ``.pedacito/prompts/``. It can NEVER edit ``.py`` source or any path
  outside those directories -- zero runtime code mutation;
* :func:`evaluate_candidate` accepts a candidate only when it improves the
  dev pass rate by ``min_delta`` AND does not regress the holdout pass rate
  (paired exact sign-test / McNemar margin when per-task results are given).

Even an accepted candidate is only written by :func:`apply_candidate`, which
the CLI reaches solely through an explicit ``--apply``. Every write goes
through ``security.resolve_safe_path``, the secret scanner/redactor and
``fileio.write_bytes`` (atomic). Nothing here calls a model or the network;
the optional eval functions are injected by the caller.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import fileio, safety, security, trajectories

# Failure categories analyze_traces can emit, in report order.
INSIGHT_CATEGORIES = ("edit_mismatch", "tool_loop", "import_error",
                      "syntax_error", "timeout")

DEFAULT_MIN_DELTA = 0.05
DEFAULT_MAX_TRACES = 50
MAX_SAMPLE_FILES = 5

# The optimizer may only ever touch prompt text in these directories, with
# these extensions. `.py` (and every other extension) is refused outright.
ALLOWED_DIRS = ("skills", "prompts")
ALLOWED_EXTENSIONS = (".md", ".txt")

_RULES = {
    "edit_mismatch": (
        "Before editing, `read` the exact target region and copy the SEARCH "
        "text verbatim from disk; when a block fails to match, re-read and "
        "use a SYMBOL/LINES anchor instead of guessing the old text."),
    "tool_loop": (
        "Never repeat an identical tool call more than twice: when a step "
        "returns the same result, change strategy (another file, symbol or "
        "query) or stop and report the blocker."),
    "import_error": (
        "Before importing a module, confirm it exists (`grep`/`callers`) and "
        "check the project's dependency manifest; fix the import path or add "
        "the dependency rather than retrying the same import."),
    "syntax_error": (
        "After every edit, re-read the changed region and check indentation "
        "and balanced brackets; run the project's syntax/lint gate before "
        "declaring the task done."),
    "timeout": (
        "Bound every long-running command with a timeout and narrow the test "
        "selection (one file, `-x`) instead of re-running the whole suite "
        "when a run times out."),
}

_TRIGGER_WORDS = {
    "edit_mismatch": ("edit", "search", "replace", "anchor"),
    "tool_loop": ("loop", "retry", "repeat"),
    "import_error": ("import", "module", "dependency"),
    "syntax_error": ("syntax", "indentation", "lint"),
    "timeout": ("timeout", "slow", "tests"),
}

_SIGNALS = {
    "edit_mismatch": re.compile(
        r"search block not found|search text must occur exactly once|"
        r"search (?:text|block) (?:did not match|not found|mismatch)|"
        r"closest text in the file|failed to apply (?:the )?edit|"
        r"edit (?:block )?failed|SEARCH mismatch|SEARCH/REPLACE mismatch|"
        r"search_mismatch", re.I),
    "import_error": re.compile(
        r"ModuleNotFoundError|ImportError|No module named|cannot import name",
        re.I),
    "syntax_error": re.compile(
        r"SyntaxError|IndentationError|TabError|invalid syntax|unexpected token",
        re.I),
    "timeout": re.compile(
        r"timed out|TimeoutExpired|ReadTimeout|timeout after", re.I),
}

_PATH_RE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\."
    r"(?:py|pyi|ts|tsx|js|jsx|go|rs|md|txt|json|toml|ya?ml|html|css|java|rb|"
    r"c|cpp|h))\b")

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_RULES_HEADING = "## Tuning rules (pdc tune)"
_MASK = "[REDACTED]"


@dataclass(frozen=True)
class TraceInsight:
    category: str          # one of INSIGHT_CATEGORIES
    count: int
    sample_files: tuple[str, ...]
    suggested_rule: str


@dataclass(frozen=True)
class PromptCandidate:
    candidate_id: str
    target_path: str       # POSIX rel path, e.g. ".pedacito/skills/tier_small.md"
    unified_diff: str      # human-readable diff; NEVER mutates runtime code
    rationale: str


@dataclass(frozen=True)
class OptimizationResult:
    accepted: bool
    baseline_pass_rate: float
    candidate_pass_rate: float
    holdout_pass_rate: float
    p_value_or_margin: float
    candidate: PromptCandidate
    reason: str


# --------------------------------------------------------------------- traces

def _message_texts(messages) -> list[str]:
    """Every string payload of a ChatML transcript (content, text parts and
    serialised native tool calls), in order."""
    out: list[str] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    out.append(part["text"])
                elif isinstance(part, str):
                    out.append(part)
        calls = m.get("tool_calls")
        if isinstance(calls, list) and calls:
            try:
                out.append(json.dumps(calls, sort_keys=True, default=str))
            except (TypeError, ValueError):
                pass
    return out


def _loop_hits(messages) -> int:
    """One hit per run of >= 3 consecutive identical assistant steps (native
    tool calls or repeated reply text): the tool-loop failure signature."""
    hits = 0
    prev = None
    run = 0
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            prev, run = None, 0
            continue
        key = None
        calls = m.get("tool_calls")
        if isinstance(calls, list) and calls:
            try:
                key = json.dumps(calls, sort_keys=True, default=str)
            except (TypeError, ValueError):
                key = None
        if key is None:
            content = m.get("content")
            if isinstance(content, str) and len(content.strip()) >= 8:
                key = content.strip()
        if key is None:
            prev, run = None, 0
            continue
        if key == prev:
            run += 1
            if run == 3:
                hits += 1
        else:
            run = 1
        prev = key
    return hits


def _sample_paths(texts: list[str]) -> list[str]:
    """Deduplicated POSIX file paths mentioned in the given messages."""
    out: list[str] = []
    for text in texts:
        for m in _PATH_RE.finditer(text.replace("\\", "/")):
            rel = m.group(1).lstrip("./")
            if rel and rel not in out:
                out.append(safety.redact(rel))
    return out


_EVENT_FIELDS = ("kind", "reason", "error", "message", "detail")


def _event_texts(events) -> list[str]:
    """One text per structured trace event: its string failure fields
    (``kind``, ``reason``, ``error``, ``message``, ``detail``), joined."""
    out: list[str] = []
    if not isinstance(events, list):
        return out
    for ev in events:
        if not isinstance(ev, dict):
            continue
        parts = [ev[f] for f in _EVENT_FIELDS
                 if isinstance(ev.get(f), str) and ev.get(f)]
        if parts:
            out.append("\n".join(parts))
    return out


def analyze_traces(root, *, max_traces: int = DEFAULT_MAX_TRACES) -> list[TraceInsight]:
    """Count recurring failure signals across a project's newest redacted
    trajectories (``.pedacito/trajectories/*.json``), fully offline.

    Traces are sorted deterministically by their ``started_at`` timestamp
    (filename tiebreak) and the newest ``max_traces`` are analysed. Only
    categories with at least one hit are returned, ordered by descending
    count then category name. Unreadable or invalid files are skipped.
    """
    directory = trajectories.directory(root)
    if max_traces <= 0 or not directory.is_dir():
        return []
    loaded: list[tuple[str, str, dict]] = []
    for p in sorted(directory.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        meta = data.get("metadata")
        started = str((meta or {}).get("started_at") or "") \
            if isinstance(meta, dict) else ""
        loaded.append((started, p.name, data))
    loaded.sort(key=lambda row: (row[0], row[1]))
    counts = {cat: 0 for cat in INSIGHT_CATEGORIES}
    samples: dict[str, list[str]] = {cat: [] for cat in INSIGHT_CATEGORIES}

    def add_samples(cat: str, texts: list[str]) -> None:
        for rel in _sample_paths(texts):
            if rel not in samples[cat] and len(samples[cat]) < MAX_SAMPLE_FILES:
                samples[cat].append(rel)

    for _started, _name, data in loaded[-max_traces:]:
        messages = data.get("messages")
        if isinstance(messages, list):
            # Per-message texts keep the sample files near their own signal.
            per_message: list[tuple[dict, list[str]]] = []
            for m in messages:
                if isinstance(m, dict):
                    per_message.append((m, _message_texts([m])))
            for m, texts in per_message:
                joined = "\n".join(texts)
                for cat, rx in _SIGNALS.items():
                    n = len(rx.findall(joined))
                    if n:
                        counts[cat] += n
                        add_samples(cat, texts)
            loops = _loop_hits(messages)
            if loops:
                counts["tool_loop"] += loops
                add_samples("tool_loop",
                            [t for m, texts in per_message
                             if m.get("role") == "assistant" for t in texts])
        for text in _event_texts(data.get("events")):
            for cat, rx in _SIGNALS.items():
                n = len(rx.findall(text))
                if n:
                    counts[cat] += n
                    add_samples(cat, [text])
    out: list[TraceInsight] = []
    for cat in INSIGHT_CATEGORIES:
        if counts[cat] > 0:
            out.append(TraceInsight(
                category=cat, count=counts[cat],
                sample_files=tuple(samples[cat]),
                suggested_rule=_RULES[cat]))
    out.sort(key=lambda i: (-i.count, i.category))
    return out


# ------------------------------------------------------------------ proposing

def _reject_symlink_components(base: Path, rel: str) -> None:
    """Refuse a symlink/junction on the target or any intermediate component.

    A symlink under ``.pedacito/`` (``.pedacito/skills/tune.md ->
    ../../app.py``, or ``.pedacito/skills -> elsewhere``) must never be
    followed by the optimizer: the lexical extension/dir checks pass on the
    unresolved name, so the write could otherwise land on a ``.py`` file or
    outside the project. ``resolve_safe_path`` later catches a link that
    ESCAPES the root, but a link that stays inside (``tune.md -> ../../app.py``
    is still ``<root>/app.py``) needs this explicit component walk.
    """
    current = base
    for part in rel.split("/"):
        current = current / part
        if current.is_symlink() or security.is_junction_or_reparse(current):
            raise ValueError(
                f"refusing symlink/junction in optimizer target: {rel}")


def _validate_target(target_path, root=None) -> tuple[Path, str, Path]:
    """(root, POSIX rel path, resolved path) for a legal optimizer target.

    Legal means: under ``.pedacito/skills/`` or ``.pedacito/prompts/``, a
    ``.md``/``.txt`` extension, a safe filename (no traversal, no Windows
    reserved device name, not a sensitive file), and free of symlinks/junctions
    on the target and every intermediate component. With `root` (or a derivable
    existing project root) the path also passes ``resolve_safe_path`` and is
    re-verified on the RESOLVED path (extension + directory), so a symlink
    escape is refused. Raises ValueError / SecurityError otherwise.
    """
    raw = str(target_path or "").strip().strip("`\"'")
    if not raw:
        raise ValueError("empty optimizer target path")
    norm = raw.replace("\\", "/")
    pp = PurePosixPath(norm)
    if ".." in pp.parts:
        raise ValueError(
            f"path traversal refused ('..' is never allowed): {target_path}")
    parts = pp.parts
    idx = next((i for i in range(len(parts) - 2)
                if parts[i] == ".pedacito" and parts[i + 1] in ALLOWED_DIRS),
               None)
    if idx is None:
        raise ValueError(
            "optimizer target must live under .pedacito/skills/ or "
            f".pedacito/prompts/: {target_path}")
    rel_parts = parts[idx:]
    filename = rel_parts[-1]
    suffix = Path(filename).suffix.lower()
    if suffix == ".py":
        raise ValueError(
            "refusing to mutate Python runtime code (.py): the optimizer "
            "only proposes .md/.txt prompt text (zero runtime code mutation)")
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError(
            f"extension {suffix or '(none)'!r} is not allowed: the optimizer "
            "only writes .md/.txt files under .pedacito/skills/ or "
            ".pedacito/prompts/")
    stem = Path(filename).stem.upper()
    if (not _SAFE_FILENAME_RE.match(filename)
            or stem in _WINDOWS_RESERVED or filename.upper() in _WINDOWS_RESERVED):
        raise ValueError(f"unsafe optimizer target filename: {filename!r}")
    rel = "/".join(rel_parts)
    if root is not None:
        base = Path(root).expanduser().resolve()
    elif pp.is_absolute():
        head = parts[:idx]
        base = Path("/" + "/".join(head[1:])) if head and head[0] == "/" \
            else Path("/".join(head))
    else:
        base = Path.cwd()
    candidate = base / rel
    if security.is_sensitive_path(candidate):
        raise ValueError(f"refusing sensitive optimizer target: {rel}")
    if base.is_dir():
        _reject_symlink_components(base, rel)
        safe = security.resolve_safe_path(base, rel)
        # Re-verify the RESOLVED path: a symlink/junction may have rewritten
        # `.pedacito/skills/tune.md` into an in-repo `.py` (or another dir),
        # which the lexical checks above cannot see.
        try:
            safe_parts = safe.relative_to(base).parts
        except ValueError as exc:
            raise ValueError(
                f"optimizer target escapes the project: {rel}") from exc
        if len(safe_parts) < 2 or tuple(safe_parts[:2]) not in (
                (".pedacito", "skills"), (".pedacito", "prompts")):
            raise ValueError(
                "optimizer target must resolve under .pedacito/skills/ or "
                f".pedacito/prompts/: {rel}")
        safe_suffix = safe.suffix.lower()
        if safe_suffix not in ALLOWED_EXTENSIONS:
            raise ValueError(
                f"extension {safe_suffix or '(none)'!r} is not allowed after "
                "resolving the target: a symlink/junction cannot rewrite a "
                ".md/.txt target into another extension")
        if security.is_sensitive_path(safe):
            raise ValueError(f"refusing sensitive optimizer target: {rel}")
        return base, rel, safe
    # A pure dry-run proposal for a project that does not exist yet: the
    # lexical checks above still hold; apply_candidate re-validates against
    # the real root before any write.
    return base, rel, candidate


def _rules_block(insights) -> str:
    ordered = sorted(insights, key=lambda i: (-i.count, i.category))
    seen: list[str] = []
    for insight in ordered:
        rule = _RULES.get(insight.category) or str(insight.suggested_rule)
        if rule not in seen:
            seen.append(rule)
    if not seen:
        return ""
    lines = [_RULES_HEADING, ""]
    lines += [f"{n}. {rule}" for n, rule in enumerate(seen, 1)]
    return "\n".join(lines)


def _skill_name(filename: str) -> str:
    stem = Path(filename).stem.lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", stem).strip("-")[:41]
    if not slug or not re.match(r"^[a-z0-9]", slug):
        slug = "tune-rules"
    return slug


def _merge_rules(existing: str, block: str, rel: str, tier: str,
                 categories=()) -> str:
    """The proposed full text: replace a previous tuning section in place,
    append to existing prose, or create a fresh tier-tagged skill file."""
    existing = str(existing or "")
    if _RULES_HEADING in existing:
        start = existing.index(_RULES_HEADING)
        rest = existing[start + len(_RULES_HEADING):]
        nxt = re.search(r"(?m)^## ", rest)
        end = start + len(_RULES_HEADING) + (nxt.start() if nxt else len(rest))
        merged = existing[:start] + block + existing[end:]
        return merged.rstrip("\n") + "\n"
    if existing.strip():
        return existing.rstrip("\n") + "\n\n" + block + "\n"
    # A brand-new file.
    if rel.endswith(".md") and "/skills/" in f"/{rel}":
        from . import skills as skills_mod
        name = _skill_name(Path(rel).name)
        tiers = skills_mod._parse_tiers(tier)
        triggers: list[str] = []
        for cat in categories:
            triggers.extend(_TRIGGER_WORDS.get(cat, ()))
        trig = ", ".join(dict.fromkeys(triggers)) or "tune, guardrails"
        tier_line = f"tiers: {', '.join(tiers)}\n" if tiers else ""
        return ("---\n"
                f"name: {name}\n"
                "description: Procedural guardrails tuned from recorded "
                "trajectories\n"
                f"triggers: {trig}\n"
                + tier_line +
                "---\n\n"
                + block + "\n")
    return block + "\n"


def propose_skill_diff(insights, target_path, existing_text, *,
                       root=None, tier: str = "") -> PromptCandidate:
    """A bounded, human-readable unified diff adding the insights' guardrails
    to ONE ``.md``/``.txt`` file under ``.pedacito/skills/`` or
    ``.pedacito/prompts/``. Refuses ``.py`` and out-of-root targets outright
    (zero runtime code mutation). An empty insight list yields an empty diff.
    `tier` tags a newly created skill with ``tiers:`` frontmatter so it only
    auto-selects for that capability tier.
    """
    _base, rel, _safe = _validate_target(target_path, root)
    insights = list(insights or [])
    block = _rules_block(insights)
    if not block:
        cid = "tune_" + hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
        return PromptCandidate(cid, rel, "",
                               "no trajectory insights; nothing to propose")
    existing = str(existing_text or "")
    proposed = _merge_rules(existing, block, rel, tier,
                            [i.category for i in insights])
    diff_lines = list(difflib.unified_diff(
        existing.splitlines(), proposed.splitlines(),
        fromfile=rel, tofile=rel, lineterm=""))
    diff = "\n".join(diff_lines) + "\n" if diff_lines else ""
    cid = "tune_" + hashlib.sha256(
        (rel + "\n" + diff).encode("utf-8")).hexdigest()[:12]
    summary = ", ".join(f"{i.category} x{i.count}"
                        for i in sorted(insights,
                                        key=lambda i: (-i.count, i.category)))
    rationale = safety.redact(
        f"Guardrails from recorded trajectories ({summary}); prompt text "
        f"only, target {rel}")
    return PromptCandidate(cid, rel, diff, rationale)


# -------------------------------------------------------------------- applying

def _apply_unified_diff(old_text: str, diff: str) -> str:
    """Apply a unified diff of the shape `propose_skill_diff` generates.
    Context and removed lines must match the current file exactly; any
    mismatch raises ValueError (the file changed since the proposal --
    re-run tune). The result always ends with one trailing newline."""
    old_lines = str(old_text or "").splitlines()
    out: list[str] = []
    pos = 0
    lines = str(diff or "").splitlines()
    i = 0
    saw_hunk = False
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if not m:
            i += 1                     # ---/+++ headers or blank padding
            continue
        saw_hunk = True
        start = max(0, int(m.group(1)) - 1)
        if start < pos:
            raise ValueError("overlapping diff hunks; re-run tune")
        out.extend(old_lines[pos:start])
        pos = start
        i += 1
        while i < len(lines) and not lines[i].startswith("@@"):
            ln = lines[i]
            if ln.startswith("--- ") or ln.startswith("+++ "):
                break
            if ln == "\\ No newline at end of file":
                i += 1
                continue
            if not ln:
                raise ValueError("malformed diff line (empty); re-run tune")
            tag, content = ln[0], ln[1:]
            if tag == " ":
                if pos >= len(old_lines) or old_lines[pos] != content:
                    raise ValueError(
                        "diff context no longer matches the file; re-run tune")
                out.append(content)
                pos += 1
            elif tag == "-":
                if pos >= len(old_lines) or old_lines[pos] != content:
                    raise ValueError(
                        "diff removal no longer matches the file; re-run tune")
                pos += 1
            elif tag == "+":
                out.append(content)
            else:
                raise ValueError(f"unexpected diff line: {ln[:60]!r}")
            i += 1
    if not saw_hunk:
        raise ValueError("diff has no hunks; nothing to apply")
    out.extend(old_lines[pos:])
    return "\n".join(out) + "\n"


def apply_candidate(candidate: PromptCandidate, root) -> Path:
    """Write an approved candidate's diff to its target file, atomically.

    Re-validates the target against `root` (containment, extension, sensitive
    names), applies the unified diff to the CURRENT file text (refusing a
    stale context), redacts and secret-scans the result, and writes through
    ``fileio.write_bytes``. Returns the written path. Never touches ``.py``.
    """
    _base, rel, safe = _validate_target(candidate.target_path, root)
    if not str(candidate.unified_diff or "").strip():
        raise ValueError("candidate has no diff to apply")
    try:
        existing = safe.read_text(encoding="utf-8") if safe.is_file() else ""
    except OSError as exc:
        raise ValueError(f"cannot read optimizer target {rel}: {exc}") from exc
    new_text = _apply_unified_diff(existing, candidate.unified_diff)
    new_text = safety.redact(new_text)
    findings = security.scan_text_for_secrets(new_text)
    if findings:
        for finding in findings:
            for raw in (finding.secret, finding.raw_match):
                if raw:
                    new_text = new_text.replace(raw, _MASK)
        if security.scan_text_for_secrets(new_text):
            raise ValueError(
                "refusing to write optimizer output: a detected secret "
                "survived redaction")
    fileio.write_bytes(safe, new_text.encode("utf-8"))
    return safe


# ------------------------------------------------------------------ eval gate

def _sign_test_p(b: int, c: int) -> float:
    """Two-sided exact sign test (McNemar) on the discordant pairs: b tasks
    the baseline passed and the candidate failed, c the reverse."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def _rate(result):
    """(pass rate, per-task bools or None) from an eval fn's return value."""
    if isinstance(result, bool):
        return (1.0 if result else 0.0), [result]
    if isinstance(result, (int, float)):
        value = float(result)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError(f"pass rate out of range: {result!r}")
        return value, None
    if isinstance(result, (list, tuple)):
        bools = [bool(x) for x in result]
        return (sum(bools) / len(bools) if bools else 0.0), bools
    raise ValueError(
        "eval fn must return a float pass rate or a sequence of per-task bools")


def evaluate_candidate(candidate: PromptCandidate, dev_eval_fn, holdout_eval_fn,
                       *, min_delta: float = DEFAULT_MIN_DELTA) -> OptimizationResult:
    """The statistical holdout guard. Each eval fn is called with the variant
    string ``"baseline"`` and ``"candidate"`` and returns a pass rate (float
    in [0, 1]) or a sequence of per-task pass/fail bools.

    Accepted ONLY when the dev pass rate improves by >= `min_delta` AND the
    holdout pass rate does not regress (holdout_after >= holdout_before, up
    to float epsilon). `p_value_or_margin` is the exact two-sided McNemar
    sign-test p-value when paired per-task dev results are available, else
    the dev improvement margin. An eval fn that raises fails the gate closed
    (accepted=False). This function never writes anything.
    """
    try:
        delta = float(min_delta)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"min_delta must be a number: {min_delta!r}") from exc
    if not math.isfinite(delta) or delta < 0:
        raise ValueError(f"min_delta must be finite and >= 0: {min_delta!r}")
    try:
        dev_base, dev_base_bools = _rate(dev_eval_fn("baseline"))
        dev_cand, dev_cand_bools = _rate(dev_eval_fn("candidate"))
        hold_base, _hb = _rate(holdout_eval_fn("baseline"))
        hold_cand, _hc = _rate(holdout_eval_fn("candidate"))
    except Exception as exc:
        return OptimizationResult(
            False, 0.0, 0.0, 0.0, 0.0, candidate,
            f"evaluation failed ({type(exc).__name__}: {exc}); not accepted")
    eps = 1e-9
    dev_delta = dev_cand - dev_base
    dev_ok = dev_delta >= delta - eps
    holdout_ok = hold_cand >= hold_base - eps
    accepted = bool(dev_ok and holdout_ok)
    margin = dev_delta
    if (dev_base_bools is not None and dev_cand_bools is not None
            and dev_base_bools and len(dev_base_bools) == len(dev_cand_bools)):
        b = sum(1 for x, y in zip(dev_base_bools, dev_cand_bools)
                if x and not y)
        c = sum(1 for x, y in zip(dev_base_bools, dev_cand_bools)
                if not x and y)
        margin = _sign_test_p(b, c)
    parts = [f"dev {dev_base:.3f} -> {dev_cand:.3f} "
             f"(delta {dev_delta:+.3f}, min {delta:.3f})",
             f"holdout {hold_base:.3f} -> {hold_cand:.3f}"]
    if accepted:
        parts.append("accepted: dev improvement meets min_delta and holdout "
                     "did not regress")
    else:
        if not dev_ok:
            parts.append(f"rejected: dev improvement {dev_delta:+.3f} is "
                         f"below min_delta {delta:.3f}")
        if not holdout_ok:
            parts.append("rejected: holdout pass rate regressed")
    return OptimizationResult(
        accepted, dev_base, dev_cand, hold_cand, margin, candidate,
        "; ".join(parts))


def _added_lines(diff: str) -> str:
    """The candidate's added text (the guardrail body) from its unified diff."""
    added = [ln[1:] for ln in str(diff or "").splitlines()
             if ln.startswith("+") and not ln.startswith("+++")]
    return "\n".join(added).strip()


def make_eval_functions(cfg, client, candidate: PromptCandidate, *,
                        tasks=None, root=None):
    """(dev_eval_fn, holdout_eval_fn) over the offline eval corpus, split
    deterministically by task-id hash (stable across runs and machines).

    Each fn(variant) runs its split's tasks through
    ``benchmarks.run_rubric_task`` in fresh fixture copies; the ``candidate``
    variant installs the candidate's guardrails as a project skill so the
    normal skill catalog surfaces them, the ``baseline`` variant does not.
    Returns per-task bool lists (paired, for the McNemar margin). Requires a
    reachable model client at call time; tests inject a scripted one.
    """
    from . import benchmarks, evalrun

    corpus = list(tasks) if tasks is not None else list(evalrun.TASKS)
    dev: list = []
    holdout: list = []
    for task in corpus:
        digest = hashlib.sha256(str(task.id).encode("utf-8")).hexdigest()
        (dev if int(digest, 16) % 2 == 0 else holdout).append(task)
    if not dev or not holdout:
        dev, holdout = corpus[::2], corpus[1::2]
    rules = _added_lines(candidate.unified_diff) or None

    def make(split):
        def fn(variant: str):
            extra = rules if str(variant) == "candidate" else None
            results = []
            for task in split:
                files = evalrun.FIXTURES[task.fixture]
                row = benchmarks.run_rubric_task(
                    task, cfg, client, files=files, extra_skill_text=extra)
                results.append(bool(row.get("passed")))
            return results
        return fn

    return make(dev), make(holdout)


__all__ = [
    "ALLOWED_DIRS", "ALLOWED_EXTENSIONS", "DEFAULT_MAX_TRACES",
    "DEFAULT_MIN_DELTA", "INSIGHT_CATEGORIES", "OptimizationResult",
    "PromptCandidate", "TraceInsight", "analyze_traces", "apply_candidate",
    "evaluate_candidate", "make_eval_functions", "propose_skill_diff",
]