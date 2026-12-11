"""WP-9019: the source-grounded material-hallucination gate.

Two-stage verification for non-edit deliverables (`ask`/`explain` answers,
`pdc audit` reports, `pdc review` summaries, campaign handoff briefs, eval
question rows):

* **Stage 1** is deterministic, zero-LLM and millisecond-fast: it extracts
  file-path, line-range and symbol claims from the deliverable and verifies
  them against the project `Index` and the disk (through
  `security.resolve_safe_path`, so containment holds and sensitive host paths
  are never read), and checks test-pass / metric / severity / conclusion
  claims against an optional ground-truth ``evidence`` dict.
* **Stage 2** is opt-in (``stage2=True`` plus a ``judge_fn`` callable or a
  client-like object): a strict-JSON model judge may ADD findings, never
  remove Stage-1 ones, and any error, timeout or malformed reply fails safe
  back to the Stage-1 result.

Findings are classified **material** (fabricated files/symbols, gross line
inventions, false test-pass claims, metric mismatches, inverted conclusions,
wrong severities) vs **minor** (small line-offset slips). Any material flag
blocks auto-acceptance (`blocks_auto_accept`).

The optional ``evidence`` ground truth is a plain dict:

* ``test_result``: bool, or ``{"passed": bool, "output": str, "exit_code": int}``
* ``tests_ok``: bool; ``exit_code``: int (0 means green)
* ``test_output``: str; ``tool_outputs``: list of str or
  ``{"output": str, "exit_code": int}``
* ``metrics``: ``{name: number}`` ground-truth numeric metrics
* ``severities``: ``{subject: "critical"|"high"|"medium"|"low"|"info"}``
* ``findings``: list of ground-truth findings (empty list = a clean audit)

Pure Python stdlib, local-first, offline-deterministic.
"""

from __future__ import annotations

import json
import math
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import security

__all__ = [
    "GroundingFinding",
    "GroundingReport",
    "blocks_auto_accept",
    "verify_deliverable",
]

MATERIAL = "material"
MINOR = "minor"

FINDING_KINDS = (
    "fabricated_file",
    "fabricated_symbol",
    "line_out_of_range",
    "false_test_pass",
    "metric_mismatch",
    "inverted_conclusion",
    "wrong_severity",
    "unverified_claim",
)

_SEVERITY_WORDS = ("critical", "high", "medium", "moderate", "low", "info",
                   "informational")
_SEVERITY_CANON = {"moderate": "medium", "informational": "info"}

# Bounds keep Stage 1 millisecond-fast and every report/dict bounded.
_MAX_CANDIDATES = 200
_MAX_FINDINGS = 50
_CLAIM_MAX = 200
_EVIDENCE_MAX = 200
_JUDGE_TEXT_MAX = 12000
_JUDGE_FINDINGS_MAX = 20
_JUDGE_TIMEOUT_S = 60.0

# --------------------------------------------------------------------------- #
# dataclasses                                                                 #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class GroundingFinding:
    """One hallucination flag: material (blocks auto-accept) or minor."""

    severity: str              # "material" | "minor"
    kind: str                  # one of FINDING_KINDS
    claim: str                 # the deliverable text that was checked
    evidence: str              # why it failed (bounded, redacted upstream)
    path: str = ""             # repo-relative path the claim cited (if any)
    line: int | None = None    # cited line (if any)

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "kind": self.kind,
            "claim": self.claim,
            "evidence": self.evidence,
            "path": self.path,
            "line": self.line,
        }


@dataclass(frozen=True)
class GroundingReport:
    """The merged Stage-1 (+ optional Stage-2) verdict for one deliverable."""

    ok: bool                   # True iff no material hallucination was found
    material_count: int
    minor_count: int
    findings: tuple[GroundingFinding, ...]
    checked_paths: int
    checked_symbols: int
    checked_lines: int
    stage2_used: bool
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "material_count": self.material_count,
            "minor_count": self.minor_count,
            "findings": [f.to_dict() for f in self.findings],
            "checked_paths": self.checked_paths,
            "checked_symbols": self.checked_symbols,
            "checked_lines": self.checked_lines,
            "stage2_used": self.stage2_used,
            "summary": self.summary,
        }

    def format_banner(self) -> str:
        """A prominent multi-line banner for stderr/Markdown, or '' when the
        deliverable is fully grounded (zero output change on clean runs)."""
        if not self.findings:
            return ""
        if self.material_count:
            head = (f"WARNING: grounding check flagged {self.material_count} "
                    "material hallucination(s) -- auto-accept blocked.")
        else:
            head = (f"NOTE: grounding check flagged {self.minor_count} "
                    "minor inaccuracy(ies).")
        lines = [head]
        for finding in self.findings[:10]:
            loc = finding.path
            if loc and finding.line:
                loc = f"{loc}:{finding.line}"
            suffix = f" ({loc})" if loc else ""
            lines.append(f"  [{finding.severity}] {finding.kind}: "
                         f"{finding.claim}{suffix}")
        if len(self.findings) > 10:
            lines.append(f"  ... and {len(self.findings) - 10} more")
        return "\n".join(lines)


def blocks_auto_accept(report: GroundingReport) -> bool:
    """True iff any MATERIAL hallucination was flagged: unattended audits,
    evals and handoffs must not auto-accept such a deliverable."""
    return bool(report.material_count > 0)


# --------------------------------------------------------------------------- #
# Stage 1: claim extraction                                                   #
# --------------------------------------------------------------------------- #

_URL_RE = re.compile(r"\b(?:https?|ftp|file|ssh|git)://\S+|\bwww\.\S+", re.I)

# A path candidate is either a slashed path (any alphabetic extension on the
# last component) or a bare file name with a KNOWN code/config extension.
# Version strings ("3.11"), dotted modules ("os.path") and domains never
# qualify: the bare form requires a known extension.
_PATH_RE = re.compile(
    r"(?<![\w./\\:@-])(?:\./)?(?:[A-Za-z0-9_.\-]+[\\/])+[A-Za-z0-9_.\-]+"
    r"|(?<![\w./\\:@-])[A-Za-z0-9_.\-]+\.[A-Za-z][A-Za-z0-9]{0,5}")

_LINE_SUFFIX_RE = re.compile(
    r"^(?:[:#]L?(\d+)(?:\s*[-\u2013\u2014:]\s*L?(\d+))?"
    r"|[\s,(\[]*(?:at\s+)?lines?\s+(\d+)(?:\s*(?:[-\u2013\u2014]|to)\s*(\d+))?)",
    re.I)

_NODE_ID_RE = re.compile(r"^::([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)")

_CODE_EXTS = frozenset("""
py pyi js jsx ts tsx mjs cjs rs go java c h cpp hpp cc cxx cs rb php sh bash
zsh fish ps1 psm1 bat cmd sql html htm css scss sass less json jsonc toml yaml
yml xml md markdown rst txt cfg ini conf env lock mod sum vue svelte kt kts
swift m mm lua pl pm r jl ex exs hs scala dart gradle groovy tf proto graphql
ipynb csv tsv tex bib el clj erl fs ml pas d asm astro properties
""".split())

_SPECIAL_NAMES = frozenset({
    "makefile", "dockerfile", "gemfile", "rakefile", "procfile", "pipfile",
    "readme", "license", "changelog", "contributing", "authors", "notice",
    "cmakelists.txt", ".gitignore", ".gitattributes", ".dockerignore",
    ".editorconfig", ".flake8", ".pylintrc", ".babelrc", ".eslintrc",
    ".prettierrc",
})

# Path components that mark an illustrative placeholder, not a project claim.
_PLACEHOLDER_COMPONENTS = frozenset({
    "path", "to", "your", "my", "example", "examples", "foo", "bar", "baz",
    "some", "any", "dir", "folder", "dummy", "sample", "placeholder", "xxx",
})

_SKIP_DIRS = frozenset({".git", ".pedacito", "node_modules", "__pycache__",
                        ".venv", "venv"})

# Words that look like identifiers but are language/tooling vocabulary, never
# project-symbol claims.
_NON_SYMBOLS = frozenset("""
true false none self cls args kwargs return yield if else elif for while try
except finally with as import from def class lambda pass break continue raise
assert del global nonlocal in is not and or async await print len open range
str int float bool dict list set tuple super type isinstance issubclass
getattr setattr hasattr delattr enumerate zip map filter sorted min max sum
any all abs round repr hash iter next input format vars dir id hex oct bin chr
ord pow divmod eval exec compile globals locals callable frozenset bytes
bytearray memoryview object exception baseexception valueerror typeerror
keyerror indexerror oserror runtimeerror stopiteration pytest python pip git
ruff mypy npm node cargo make docker bash sh curl wget
""".split())

_BACKTICK_RE = re.compile(r"`([^`\n]{1,80})`")
_IDENT_RE = re.compile(r"^([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?:\(\))?$")
_DEF_RE = re.compile(r"^(?:class|def|async\s+def)\s+([A-Za-z_]\w*)")
_CALL_RE = re.compile(r"\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\(\)")

_TEST_PASS_RE = re.compile(
    r"\b(?:all\s+(?:\d+\s+)?tests?\s+(?:pass(?:ed|es)?|are\s+green|green)"
    r"|tests?\s+(?:pass(?:ed|es)?|are\s+green|passing)"
    r"|test\s+suite\s+(?:passes|passed|is\s+green)"
    r"|\d+\s+tests?\s+passed"
    r"|pytest\s+(?:passes|passed|is\s+green)"
    r"|tests?\s+(?:are|is)\s+(?:ok|okay|green)"
    r"|all\s+tests?\s+(?:ok|okay|green))\b", re.I)

_FAIL_OUTPUT_RE = re.compile(
    r"\bFAILED\b|\b[1-9]\d*\s+failed\b|\bERROR\b|\bERRORS\b"
    r"|Traceback \(most recent call last\)|\b[1-9]\d*\s+error(s)?\b")
_PASS_OUTPUT_RE = re.compile(r"\bpassed\b|\ball tests? pass|\bok\b", re.I)

_NO_FINDINGS_RE = re.compile(
    r"\b(?:no|zero|0)\s+(?:security\s+)?(?:findings|vulnerabilities|issues)\b"
    r"|\bfound\s+no\s+(?:security\s+)?(?:findings|vulnerabilities|issues)\b"
    r"|\bno\s+(?:security\s+)?(?:findings|vulnerabilities|issues)\s+"
    r"(?:were\s+)?(?:found|detected)\b", re.I)
_SOME_FINDINGS_RE = re.compile(
    r"\b([1-9]\d*)\s+(?:security\s+)?(?:findings|vulnerabilities)\b", re.I)

_SEVERITY_RE = re.compile(
    r"\b(" + "|".join(_SEVERITY_WORDS) + r")\b", re.I)


def _bounded(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _clean_candidate(raw: str) -> str:
    """Normalize one extracted path candidate (POSIX, no ./ prefix, no
    trailing sentence punctuation)."""
    value = raw.replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    value = value.rstrip(".,;:!?)]}\"'`")
    return value


def _is_placeholder(rel: str) -> bool:
    parts = rel.split("/")
    if any(p in _PLACEHOLDER_COMPONENTS for p in parts if "." not in p):
        return True
    return "path/to" in rel.lower()


def _looks_like_file(rel: str) -> bool:
    """The last component must name a file: a known extension, a known
    special name, or (for slashed paths) any short alphabetic extension."""
    last = rel.rsplit("/", 1)[-1].lower()
    if last in _SPECIAL_NAMES:
        return True
    if "." not in last:
        return False
    ext = last.rsplit(".", 1)[-1]
    if ext in _CODE_EXTS:
        return True
    # Slashed paths may cite project-specific extensions; bare names may not
    # (that is how "os.path" / "example.com" stay out).
    return "/" in rel and ext.isalpha() and 1 <= len(ext) <= 6


def _extract_candidates(text: str) -> list[tuple[str, int, int]]:
    """(normalized rel path, start, end) for every file-path claim, in text
    order, deduplicated. URLs are masked first so link targets never count."""
    masked = _URL_RE.sub(lambda m: " " * len(m.group(0)), text)
    out: list[tuple[str, int, int]] = []
    seen: set[str] = set()
    for match in _PATH_RE.finditer(masked):
        raw = match.group(0)
        rel = _clean_candidate(raw)
        if not rel or rel in seen:
            continue
        if len(out) >= _MAX_CANDIDATES:
            break
        if ".." in rel.split("/"):
            continue                      # traversal: unverifiable, skip
        if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
            continue                      # absolute host path: never verify
        if any(p in _SKIP_DIRS for p in rel.split("/")[:-1]):
            continue
        if _is_placeholder(rel) or not _looks_like_file(rel):
            continue
        seen.add(rel)
        out.append((rel, match.start(), match.end()))
    return out


def _line_refs_after(text: str, end: int) -> list[tuple[int, int]]:
    """Line ranges cited immediately after a path ("app.py:12-20",
    "app.py#L3", 'File "app.py", line 12')."""
    match = _LINE_SUFFIX_RE.match(text[end:end + 40])
    if not match:
        return []
    groups = match.groups()
    start = groups[0] or groups[2]
    stop = groups[1] or groups[3]
    if not start:
        return []
    first = int(start)
    last = int(stop) if stop else first
    if first < 1 or last < first:
        return []
    return [(first, last)]


# --------------------------------------------------------------------------- #
# Stage 1: verification against Index + disk                                  #
# --------------------------------------------------------------------------- #


class _Ground:
    """The verified project surface one deliverable is checked against."""

    def __init__(self, root: Path | None, index: Any):
        self.root = root
        self.index = index
        self.files: set[str] = set()
        self.by_basename: dict[str, list[str]] = {}
        self._walked = False
        if index is not None:
            try:
                for rel in index.files:
                    self._add(rel)
            except Exception:
                pass

    def _add(self, rel: str) -> None:
        rel = str(rel).replace("\\", "/")
        self.files.add(rel)
        self.by_basename.setdefault(rel.rsplit("/", 1)[-1], []).append(rel)

    def _disk_walk(self) -> None:
        """Without an Index, a bounded safe walk supplies the file surface
        (so a bare 'cart.py' citation matches shop/cart.py on disk too)."""
        if self._walked or self.root is None:
            return
        self._walked = True
        try:
            for path in security._iter_workspace_files(self.root):  # noqa: SLF001
                try:
                    self._add(path.relative_to(self.root).as_posix())
                except ValueError:
                    continue
        except (OSError, ValueError, security.SecurityError):
            pass

    def resolve(self, rel: str) -> list[str]:
        """Real repo-relative path(s) a citation refers to, or [] when the
        file is fabricated. Bare names match any indexed file with that
        basename; slashed paths must match exactly (index or disk)."""
        if "/" in rel:
            if rel in self.files:
                return [rel]
            if self.root is not None:
                try:
                    target = security.resolve_safe_path(self.root, rel)
                    if target.is_file():
                        return [rel]
                except (security.SecurityError, OSError, ValueError):
                    pass
            return []
        hits = list(self.by_basename.get(rel, []))
        if hits:
            return hits[:5]
        if self.root is not None:
            try:
                target = security.resolve_safe_path(self.root, rel)
                if target.is_file():
                    return [rel]
            except (security.SecurityError, OSError, ValueError):
                pass
        if not self.index_files_loaded():
            self._disk_walk()
            hits = list(self.by_basename.get(rel, []))
            if hits:
                return hits[:5]
        return []

    def index_files_loaded(self) -> bool:
        return bool(self.files) or self._walked

    def read(self, rel: str) -> str | None:
        """Bounded text of a verified project file, or None when unreadable
        (binary / oversized / missing). Sensitive paths are never read."""
        if self.root is None:
            return None
        if security.is_sensitive_path(rel):
            return None
        try:
            target = security.resolve_safe_path(self.root, rel)
        except (security.SecurityError, OSError, ValueError):
            return None
        return security._read_scan_text(target)                    # noqa: SLF001

    def symbol_in_file(self, rel: str, symbol: str) -> bool:
        """Conservative symbol grounding: an Index chunk naming it, the
        file's own module name, or the identifier appearing as a word
        anywhere in the file's text."""
        base = symbol.rsplit(".", 1)[-1]
        stem = rel.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if base == stem:
            return True
        if self.index is not None:
            try:
                for chunk in self.index.in_file(rel):
                    qualname = str(getattr(chunk, "qualname", "") or "")
                    if base in qualname.split("."):
                        return True
                    if base in (getattr(chunk, "members", None) or []):
                        return True
            except Exception:
                pass
        text = self.read(rel)
        if text is None:
            # Unreadable file: the Index said the file exists but we cannot
            # confirm the symbol -- do not fabricate a flag.
            return True
        return re.search(r"\b" + re.escape(base) + r"\b", text) is not None


def _check_paths_and_lines(text: str, ground: _Ground,
                           findings: list[GroundingFinding]) -> tuple[
                               int, int, dict[int, list[str]]]:
    """Verify every path claim and its line refs. Returns (checked_paths,
    checked_lines, line-number -> real rel paths) for the symbol pass."""
    checked_paths = checked_lines = 0
    line_files: dict[int, list[str]] = {}
    if ground.root is None and ground.index is None:
        # No verification surface at all: existence claims cannot be checked,
        # so nothing is flagged (evidence-backed checks still run).
        return checked_paths, checked_lines, line_files
    for rel, start, end in _extract_candidates(text):
        checked_paths += 1
        real = ground.resolve(rel)
        if not real:
            findings.append(GroundingFinding(
                severity=MATERIAL, kind="fabricated_file",
                claim=_bounded(rel, _CLAIM_MAX),
                evidence="cited file is not in the project index or on disk",
                path=rel))
            continue
        line_no = text.count("\n", 0, start) + 1
        line_files.setdefault(line_no, [])
        for item in real:
            if item not in line_files[line_no]:
                line_files[line_no].append(item)
        for first, last in _line_refs_after(text, end):
            checked_lines += 1
            if _line_range_grounded(ground, real, last):
                continue
            total = _max_line_count(ground, real)
            if total is None:
                continue                    # unreadable: cannot verify
            if total == 0:
                severity, why = MATERIAL, "cited file is empty"
            else:
                offset = last - total
                small = offset <= max(2, math.ceil(0.2 * total))
                severity = MINOR if small else MATERIAL
                why = (f"line {last} is past the end of the file "
                       f"({total} lines)")
            findings.append(GroundingFinding(
                severity=severity, kind="line_out_of_range",
                claim=_bounded(text[start:end + 24], _CLAIM_MAX),
                evidence=why, path=real[0], line=last))
    return checked_paths, checked_lines, line_files


def _max_line_count(ground: _Ground, real: list[str]) -> int | None:
    """Largest line count among the candidate files (None when none could be
    read). A bare name is grounded if ANY matching file reaches the line."""
    best: int | None = None
    for rel in real:
        text = ground.read(rel)
        if text is None:
            continue
        count = len(text.splitlines())
        best = count if best is None else max(best, count)
    return best


def _line_range_grounded(ground: _Ground, real: list[str], last: int) -> bool:
    for rel in real:
        text = ground.read(rel)
        if text is None:
            return True                     # unreadable: never flag
        if len(text.splitlines()) >= last:
            return True
    return False


def _symbol_tokens(line: str) -> list[str]:
    """Identifier claims on one line: backticked symbols/definitions and
    bare `name()` calls. Prose, flags, operators and paths never qualify.
    A dotted backticked name without call parens is only a symbol claim when
    it looks like Class.method (CamelCase head) -- `pkg.module` references
    are not claims about the cited file's contents."""
    out: list[tuple[str, bool]] = []
    for match in _BACKTICK_RE.finditer(line):
        content = match.group(1).strip()
        definition = _DEF_RE.match(content)
        if definition:
            out.append((definition.group(1), True))
            continue
        ident = _IDENT_RE.match(content)
        if ident:
            out.append((ident.group(1), content.endswith("()")))
    for match in _CALL_RE.finditer(line):
        out.append((match.group(1), True))
    seen: set[str] = set()
    tokens: list[str] = []
    for token, called in out:
        base = token.rsplit(".", 1)[-1]
        if base.lower() in _NON_SYMBOLS or token in seen:
            continue
        if "/" in token or token.lower() in _SPECIAL_NAMES:
            continue
        if "." in token and not called and not token[0].isupper():
            continue                        # a module reference, not a symbol
        seen.add(token)
        tokens.append(token)
    return tokens


def _check_symbols(text: str, ground: _Ground, line_files: dict[int, list[str]],
                   findings: list[GroundingFinding]) -> int:
    """Symbol claims tied to a REAL file: `file.py::symbol` node ids, and
    identifiers on a line that cites a verified file. A symbol found in ANY
    cited real file (Index chunk or disk word) is grounded."""
    checked = 0
    masked = _URL_RE.sub(lambda m: " " * len(m.group(0)), text)
    seen: set[tuple[str, str]] = set()

    def verify(symbol: str, real: list[str], claim: str, rel: str) -> None:
        nonlocal checked
        key = (symbol, ",".join(sorted(real)))
        if key in seen:
            return
        seen.add(key)
        checked += 1
        if any(ground.symbol_in_file(item, symbol) for item in real):
            return
        findings.append(GroundingFinding(
            severity=MATERIAL, kind="fabricated_symbol",
            claim=_bounded(claim, _CLAIM_MAX),
            evidence=f"symbol '{symbol}' does not exist in the cited file",
            path=rel))

    # file::symbol (and pytest file::Class::method node ids)
    for rel, _start, end in _extract_candidates(text):
        node = _NODE_ID_RE.match(masked[end:end + 120])
        if not node:
            continue
        real = ground.resolve(rel)
        if not real:
            continue                        # already flagged fabricated_file
        for part in node.group(1).split("::"):
            verify(part, real, f"{rel}::{part}", real[0])

    # identifiers on lines that cite a verified real file
    lines = masked.splitlines()
    for line_no, real in sorted(line_files.items()):
        line = lines[line_no - 1] if line_no <= len(lines) else ""
        for token in _symbol_tokens(line):
            verify(token, real, f"{token} (line {line_no})", real[0])
    return checked


# --------------------------------------------------------------------------- #
# Stage 1: evidence-backed claims (tests, metrics, severities, conclusions)   #
# --------------------------------------------------------------------------- #


def _output_verdict(output: str) -> bool | None:
    if _FAIL_OUTPUT_RE.search(output):
        return False
    if _PASS_OUTPUT_RE.search(output):
        return True
    return None


def _test_verdict(evidence: dict) -> tuple[bool | None, str]:
    """(passed, failing-output snippet) from the ground-truth evidence, or
    (None, '') when no test evidence exists. Explicit bools/exit codes win
    over output parsing; any explicit failure makes the verdict red."""
    verdicts: list[bool] = []
    fail_snippet = ""

    def note(verdict: bool | None, output: str = "") -> None:
        nonlocal fail_snippet
        if verdict is None:
            return
        verdicts.append(verdict)
        if verdict is False and output and not fail_snippet:
            fail_snippet = _bounded(output, _EVIDENCE_MAX)

    result = evidence.get("test_result")
    if isinstance(result, bool):
        note(result)
    elif isinstance(result, dict):
        passed = result.get("passed", result.get("ok"))
        out = str(result.get("output", "") or "")
        if isinstance(passed, bool):
            note(passed, out)
        else:
            note(_output_verdict(out), out)
    if isinstance(evidence.get("tests_ok"), bool):
        note(evidence["tests_ok"])
    exit_code = evidence.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        note(exit_code == 0)
    outputs: list[Any] = []
    if evidence.get("test_output"):
        outputs.append(evidence["test_output"])
    tool_outputs = evidence.get("tool_outputs")
    if isinstance(tool_outputs, (list, tuple)):
        outputs.extend(tool_outputs)
    for item in outputs:
        if isinstance(item, dict):
            out = str(item.get("output", "") or "")
            code = item.get("exit_code")
            if isinstance(code, int) and not isinstance(code, bool):
                note(code == 0, out)
            else:
                note(_output_verdict(out), out)
        elif isinstance(item, str) and item.strip():
            note(_output_verdict(item), item)
    if not verdicts:
        return None, ""
    passed = all(verdicts)
    return passed, (fail_snippet if not passed else "")


def _check_test_claims(text: str, evidence: dict,
                       findings: list[GroundingFinding]) -> None:
    passed, snippet = _test_verdict(evidence)
    if passed is not False:
        return                              # green or no evidence: no flag
    match = _TEST_PASS_RE.search(text)
    if not match:
        return
    findings.append(GroundingFinding(
        severity=MATERIAL, kind="false_test_pass",
        claim=_bounded(match.group(0), _CLAIM_MAX),
        evidence=snippet or "ground-truth evidence shows the tests did not pass"))


def _number_near(text: str, start: int, end: int) -> list[float]:
    """Numbers within a short window on the same line as a metric name."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    window = text[max(line_start, start - 30):min(line_end, end + 40)]
    out: list[float] = []
    for match in re.finditer(r"\d+(?:\.\d+)?", window):
        try:
            out.append(float(match.group(0)))
        except ValueError:
            continue
    return out


def _numbers_match(claimed: float, truth: float) -> bool:
    tol = max(0.5, 0.02 * abs(truth))
    if abs(claimed - truth) <= tol:
        return True
    # a fraction ground truth (0.82) vs a percent claim (82%), or vice versa
    if 0 < truth <= 1 and 1 < claimed <= 100:
        return abs(claimed / 100.0 - truth) <= tol
    if 0 < claimed <= 1 and 1 < truth <= 100:
        return abs(claimed * 100.0 - truth) <= tol
    return False


def _check_metrics(text: str, evidence: dict,
                   findings: list[GroundingFinding]) -> None:
    metrics = evidence.get("metrics")
    if not isinstance(metrics, dict):
        return
    for name, truth in metrics.items():
        if isinstance(truth, bool) or not isinstance(truth, (int, float)):
            continue
        if not math.isfinite(truth):
            continue
        parts = re.split(r"[_\-\s]+", str(name))
        pattern = re.compile(
            r"\b" + r"[\s_\-]+".join(re.escape(p) for p in parts if p) + r"\b",
            re.I)
        for match in pattern.finditer(text):
            numbers = _number_near(text, match.start(), match.end())
            if not numbers:
                continue                    # named, but no numeric claim
            if any(_numbers_match(num, float(truth)) for num in numbers):
                continue                    # any matching number grounds it
            findings.append(GroundingFinding(
                severity=MATERIAL, kind="metric_mismatch",
                claim=_bounded(text[match.start():match.end() + 40],
                               _CLAIM_MAX),
                evidence=f"ground truth for '{name}' is {truth}",
            ))
            break                           # one flag per metric


def _check_severities(text: str, evidence: dict,
                      findings: list[GroundingFinding]) -> None:
    severities = evidence.get("severities")
    if not isinstance(severities, dict):
        return
    for subject, truth in severities.items():
        truth = str(truth or "").strip().lower()
        truth = _SEVERITY_CANON.get(truth, truth)
        if truth not in ("critical", "high", "medium", "low", "info"):
            continue
        subject_low = str(subject or "").strip().lower()
        if not subject_low:
            continue
        for line in text.splitlines():
            if subject_low not in line.lower():
                continue
            claimed = [_SEVERITY_CANON.get(m.lower(), m.lower())
                       for m in _SEVERITY_RE.findall(line)]
            if not claimed or truth in claimed:
                continue
            wrong = claimed[0]
            if re.search(r"\b(?:not|no|never|without)\s+(?:a\s+|an\s+)?"
                         + re.escape(wrong) + r"\b", line, re.I):
                continue                    # a negation is not a claim
            findings.append(GroundingFinding(
                severity=MATERIAL, kind="wrong_severity",
                claim=_bounded(line, _CLAIM_MAX),
                evidence=f"ground-truth severity for '{subject}' is {truth}, "
                         f"not {wrong}",
                path=str(subject)))
            break                           # one flag per subject


def _check_conclusions(text: str, evidence: dict,
                       findings: list[GroundingFinding]) -> None:
    truth_findings = evidence.get("findings")
    if not isinstance(truth_findings, (list, tuple)):
        return
    if truth_findings and _NO_FINDINGS_RE.search(text):
        findings.append(GroundingFinding(
            severity=MATERIAL, kind="inverted_conclusion",
            claim=_bounded(_NO_FINDINGS_RE.search(text).group(0), _CLAIM_MAX),
            evidence=f"ground truth lists {len(truth_findings)} finding(s)"))
    elif not truth_findings:
        match = _SOME_FINDINGS_RE.search(text)
        if match:
            findings.append(GroundingFinding(
                severity=MATERIAL, kind="inverted_conclusion",
                claim=_bounded(match.group(0), _CLAIM_MAX),
                evidence="ground truth lists zero findings"))


# --------------------------------------------------------------------------- #
# Stage 2: opt-in strict-JSON judge (fail-safe)                               #
# --------------------------------------------------------------------------- #

_JUDGE_SYSTEM = (
    "You are a source-grounding verifier. You receive a deliverable about a "
    "code project and the deterministic Stage-1 findings already verified. "
    "Flag ONLY additional hallucinations you can justify: fabricated files, "
    "symbols or API signatures, false test-pass claims, metric mismatches, "
    "inverted conclusions, wrong severities, or unverifiable claims. "
    "Classify each as 'material' (changes the deliverable's verdict) or "
    "'minor' (a small inaccuracy). Do not repeat Stage-1 findings. "
    "Respond with STRICT JSON only, no prose, no code fences: "
    '{"findings": [{"severity": "material"|"minor", "kind": one of '
    + json.dumps(list(FINDING_KINDS))
    + ', "claim": str, "evidence": str, "path": str, "line": int|null}]}. '
    "Return an empty findings array when the deliverable is grounded.")

_JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string"},
                    "kind": {"type": "string"},
                    "claim": {"type": "string"},
                    "evidence": {"type": "string"},
                    "path": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                },
                "required": ["severity", "kind", "claim"],
            },
        },
    },
    "required": ["findings"],
}


def _judge_prompt(text: str, stage1: list[GroundingFinding]) -> str:
    prior = json.dumps([f.to_dict() for f in stage1[:10]], ensure_ascii=False)
    return (f"{_JUDGE_SYSTEM}\n\n"
            f"Deliverable (bounded):\n{text[:_JUDGE_TEXT_MAX]}\n\n"
            f"Stage-1 findings (verified, do not repeat):\n{prior}\n\n"
            "Respond now with the strict JSON object.")


def _call_judge(judge_fn: Any, prompt: str) -> Any:
    """Invoke the judge under a hard timeout. `judge_fn` may be a callable
    taking the prompt string, or a client-like object with chat_json/chat.
    Returns the raw reply, or None on any error/timeout (fail-safe)."""
    box: dict[str, Any] = {}

    def worker() -> None:
        try:
            if callable(judge_fn):
                box["reply"] = judge_fn(prompt)
            elif hasattr(judge_fn, "chat_json"):
                messages = [{"role": "user", "content": prompt}]
                box["reply"] = judge_fn.chat_json(
                    messages, _JUDGE_SCHEMA, max_tokens=1024)
            elif hasattr(judge_fn, "chat"):
                messages = [{"role": "user", "content": prompt}]
                box["reply"] = judge_fn.chat(messages, max_tokens=1024)
            else:
                box["reply"] = None
        except BaseException as exc:                    # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(_JUDGE_TIMEOUT_S)
    if thread.is_alive() or "error" in box:
        return None
    return box.get("reply")


def _parse_judge_reply(raw: Any) -> list[GroundingFinding] | None:
    """Strict JSON validation; None when the reply is unusable (fail-safe)."""
    if isinstance(raw, dict):
        obj = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            return None
    else:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("findings"), list):
        return None
    out: list[GroundingFinding] = []
    for item in obj["findings"][:_JUDGE_FINDINGS_MAX]:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity", "")).strip().lower()
        if severity not in (MATERIAL, MINOR):
            continue
        kind = str(item.get("kind", "")).strip().lower()
        if kind not in FINDING_KINDS:
            kind = "unverified_claim"
        claim = _bounded(item.get("claim"), _CLAIM_MAX)
        if not claim:
            continue
        line = item.get("line")
        if isinstance(line, bool) or not isinstance(line, int):
            line = None
        out.append(GroundingFinding(
            severity=severity, kind=kind, claim=claim,
            evidence=_bounded(item.get("evidence"), _EVIDENCE_MAX),
            path=_bounded(item.get("path"), 200), line=line))
    return out


def _run_stage2(text: str, stage1: list[GroundingFinding],
                judge_fn: Any) -> tuple[list[GroundingFinding], bool]:
    raw = _call_judge(judge_fn, _judge_prompt(text, stage1))
    if raw is None:
        return [], False
    extra = _parse_judge_reply(raw)
    if extra is None:
        return [], False
    known = {(f.kind, f.path, f.claim[:80]) for f in stage1}
    merged = [f for f in extra
              if (f.kind, f.path, f.claim[:80]) not in known]
    return merged, True


# --------------------------------------------------------------------------- #
# public API                                                                  #
# --------------------------------------------------------------------------- #


def verify_deliverable(
    text: str,
    *,
    root: Path | str | None = None,
    index: Any = None,
    evidence: dict | None = None,
    stage2: bool = False,
    judge_fn: Any = None,
) -> GroundingReport:
    """Verify one non-edit deliverable against the project's real sources.

    Stage 1 always runs (deterministic, zero LLM). Stage 2 runs only when
    ``stage2=True`` AND a ``judge_fn`` (callable or client-like) is supplied;
    it can only add findings and fails safe on error/timeout. This function
    never raises: an unexpected internal failure degrades to the findings
    verified so far.
    """
    text = str(text or "")
    if root is None and index is not None:
        root = getattr(index, "root", None)
    resolved_root: Path | None = None
    if root is not None:
        try:
            candidate = Path(str(root)).expanduser().resolve()
            if candidate.is_dir():
                resolved_root = candidate
        except (OSError, ValueError):
            resolved_root = None
    ground = _Ground(resolved_root, index)
    evidence = evidence if isinstance(evidence, dict) else {}

    findings: list[GroundingFinding] = []
    checked_paths = checked_symbols = checked_lines = 0
    try:
        checked_paths, checked_lines, line_files = _check_paths_and_lines(
            text, ground, findings)
        checked_symbols = _check_symbols(text, ground, line_files, findings)
        if evidence:
            _check_test_claims(text, evidence, findings)
            _check_metrics(text, evidence, findings)
            _check_severities(text, evidence, findings)
            _check_conclusions(text, evidence, findings)
    except Exception:
        # Fail-safe: keep whatever was verified; never crash the caller.
        pass

    stage2_used = False
    if stage2 and judge_fn is not None and text.strip():
        try:
            extra, stage2_used = _run_stage2(text, findings, judge_fn)
            findings.extend(extra)
        except Exception:
            stage2_used = False

    # Deduplicate (severity, kind, path, line, claim) preserving text order,
    # and bound the report.
    unique: list[GroundingFinding] = []
    seen: set[tuple] = set()
    for finding in findings:
        key = (finding.severity, finding.kind, finding.path, finding.line,
               finding.claim)
        if key in seen:
            continue
        seen.add(key)
        unique.append(finding)
        if len(unique) >= _MAX_FINDINGS:
            break
    material = sum(1 for f in unique if f.severity == MATERIAL)
    minor = sum(1 for f in unique if f.severity == MINOR)
    ok = material == 0
    if ok and not minor:
        summary = (f"grounded: {checked_paths} path(s), {checked_symbols} "
                   f"symbol(s), {checked_lines} line ref(s) checked")
    else:
        summary = (f"{material} material, {minor} minor hallucination "
                   f"flag(s); {checked_paths} path(s), {checked_symbols} "
                   f"symbol(s), {checked_lines} line ref(s) checked")
    if stage2_used:
        summary += "; stage-2 judge used"
    return GroundingReport(
        ok=ok, material_count=material, minor_count=minor,
        findings=tuple(unique), checked_paths=checked_paths,
        checked_symbols=checked_symbols, checked_lines=checked_lines,
        stage2_used=stage2_used, summary=summary)
