"""Non-Python deterministic gates: TS/JS, Rust and Go (WP-5105).

    results = lang_gates.run_lang_gates(root, ["src/app.ts", "src/lib.rs"])
    for r in results:
        if r.status == "failed":
            for d in r.new_diagnostics:   # only what the edit introduced
                ...

A thin, offline layer over toolchains the project already has installed:
nothing is bundled, no Node/Rust/Go runtime is required by Pedacito itself,
and a missing tool is reported as ``status="unavailable"`` -- never a crash
and never a reason to fail an otherwise-green Python run.

Every check runs through the bounded process runner (:mod:`pedacito.proc`)
as an argv list with ``shell=False`` and the scrubbed environment from
:mod:`pedacito.env_resolve`. Diagnostics are normalised to project-relative
POSIX paths, filtered to the changed files, and diffed against a pre-edit
baseline by :meth:`LangDiagnostic.identity` (a line-number-independent key),
so only problems an edit actually introduced are fed back to repair.

Detection:

    TS/JS   tsc --noEmit --incremental (when tsconfig.json is present) plus
            biome check --reporter=json (when biome.json/biome.jsonc is
            present) else eslint --format=json on the changed files.
    Rust    cargo check --message-format=json, parsed line-by-line (NDJSON)
            for "reason": "compiler-message", filtered to changed spans.
    Go      go vet scoped strictly to the unique package directories of the
            changed .go files, parsing `file:line:col: msg` lines.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import env_resolve, proc

__all__ = [
    "GateResult",
    "LangDiagnostic",
    "run_go_gate",
    "run_lang_gates",
    "run_rust_gate",
    "run_ts_gate",
]

# File extensions each language gate owns.
_JS_EXTS = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts",
                      ".cts"})
_RUST_EXTS = frozenset({".rs"})
_GO_EXTS = frozenset({".go"})

# Bounded observation: a gate runs inline in the post-edit chain, so it must
# stay well under a whole-suite test timeout and never sink memory on a
# hostile or generated tree. JSON reporters need more room than a lint line.
_GATE_TIMEOUT = 90
_MAX_OUTPUT = 200_000


@dataclass(frozen=True)
class LangDiagnostic:
    """One structured finding from a non-Python checker.

    ``file`` is a project-relative POSIX path; ``line``/``col`` are 1-based
    (0 when the tool does not report a position). ``identity()`` is the
    line-number-independent key used for pre/post baseline diffing."""

    language: str                      # "ts" | "js" | "rust" | "go"
    tool: str                          # "tsc" | "biome" | "eslint" | "cargo" | "go_vet"
    file: str                          # project-relative POSIX path
    line: int
    col: int
    code: str
    severity: str                      # "error" | "warning"
    message: str

    def identity(self) -> tuple[str, str, str, str]:
        """Line-number-independent key for pre/post baseline diffing."""
        return (self.tool, self.file, self.code, self.message.strip())


@dataclass(frozen=True)
class GateResult:
    """The verdict of one tool run over the changed files.

    ``status`` is "passed" | "failed" | "unavailable" | "timeout".
    ``diagnostics`` holds every parsed finding scoped to the changed files;
    ``new_diagnostics`` holds only those absent from the pre-edit baseline
    (all of them when no baseline was supplied)."""

    language: str
    tool: str
    status: str
    diagnostics: tuple[LangDiagnostic, ...]
    new_diagnostics: tuple[LangDiagnostic, ...]
    elapsed_s: float
    raw_summary: str = ""


# ---------------------------------------------------------------------------
# Path / environment helpers
# ---------------------------------------------------------------------------

def _which(name: str, *, environment=None) -> str:
    """Resolve an executable to a launchable path (never a bare shell word).

    On Windows this finds ``npx.cmd`` / ``biome.cmd`` / ``cargo.exe`` /
    ``go.exe`` through :func:`env_resolve.find_executable` (which honours
    PATHEXT) before falling back to :func:`shutil.which`."""
    if environment is not None:
        found = env_resolve.find_executable(environment, name)
        if found is not None:
            return str(found)
    return shutil.which(name) or ""


def _local_node_bin(name: str, environment) -> str | None:
    """An existing project-local ``node_modules/.bin/<name>`` executable, or
    None. Detection only: never invokes npm/npx and never touches the network."""
    roots: list[Path] = []
    for attr in ("root", "workspace_root"):
        value = getattr(environment, attr, None) if environment is not None else None
        if value:
            try:
                roots.append(Path(value))
            except (TypeError, ValueError):
                pass
    for root in roots:
        base = root / "node_modules" / ".bin"
        if os.name == "nt":
            # Windows CreateProcess cannot run the extensionless POSIX shim;
            # prefer the .cmd/.bat/.exe wrappers npm creates next to it.
            candidates = [base / (name + ext)
                          for ext in (".cmd", ".bat", ".exe")]
            candidates.append(base / name)
        else:
            candidates = [base / name]
        for candidate in candidates:
            try:
                if not candidate.is_file():
                    continue
                if os.name != "nt" and not os.access(str(candidate), os.X_OK):
                    continue
                return str(candidate)
            except OSError:
                continue
    return None


def _resolve_cmd(name: str, environment) -> list[str] | None:
    """The argv prefix that invokes ``name`` offline, or None when absent.

    R12-NEW-02: resolve ONLY a directly-installed binary (project-local
    ``node_modules/.bin`` from the resolved environment, or PATH). Never fall
    back to ``npx``: modern npm probes the registry even with ``--no-install``
    when the package is absent, stalling an offline edit for ~70s. cargo/go
    have the same direct-only resolution.
    """
    direct = _which(name, environment=environment)
    if direct:
        return [direct]
    if name in ("tsc", "biome", "eslint"):
        local = _local_node_bin(name, environment)
        if local:
            return [local]
        return None
    return None


def _norm_path(root: Path, raw: str) -> str:
    """Normalise a tool-reported path to a project-relative POSIX string.

    Backslashes become forward slashes, an absolute path under the project
    root is stripped to its relative form, and a leading ``./`` is removed.
    Paths outside the project are returned normalised but absolute."""
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    try:
        root_resolved = root.resolve()
    except OSError:
        root_resolved = root
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            pass
        root_posix = root_resolved.as_posix().rstrip("/")
        a, b = text, root_posix
        if os.name == "nt":
            a, b = a.lower(), b.lower()
        if a.startswith(b + "/"):
            text = text[len(root_posix) + 1:]
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if not text:
        return ""
    return PurePosixPath(text).as_posix()


def _norm_changed(changed_files) -> list[str]:
    """The changed files as clean project-relative POSIX paths (deduped)."""
    out: list[str] = []
    for f in changed_files or []:
        rel = str(f or "").strip().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        if rel and rel not in out:
            out.append(rel)
    return out


def _suffix(rel: str) -> str:
    return PurePosixPath(rel).suffix.lower()


def _run_tool(argv: list[str], root: Path, environment, cfg,
              timeout: int, cap: int) -> tuple[int | None, str, str, float]:
    """Run one checker argv with the scrubbed env and bounded observation."""
    child_env = env_resolve.command_env(environment, cfg)
    return proc.run(
        argv, cwd=root, timeout=timeout, idle_timeout=0,
        max_output=cap, env=child_env, bin_dirs=environment.bin_dirs)


def _limits(cfg) -> tuple[int, int]:
    timeout = int(getattr(cfg, "diagnostics_timeout", _GATE_TIMEOUT)
                  or _GATE_TIMEOUT)
    cap = max(8000, int(getattr(cfg, "max_diagnostics_chars", _MAX_OUTPUT)
                        or _MAX_OUTPUT))
    # JSON reporters need headroom beyond a lint-line cap to stay parseable.
    return max(1, timeout), max(cap, _MAX_OUTPUT)


def _split_new(diagnostics: list[LangDiagnostic], baseline) -> tuple[
        tuple[LangDiagnostic, ...], tuple[LangDiagnostic, ...]]:
    """(all, new) diagnostic tuples; ``new`` excludes baseline identities."""
    all_t = tuple(diagnostics)
    if baseline is None:
        return all_t, all_t
    base = set(baseline)
    return all_t, tuple(d for d in diagnostics if d.identity() not in base)


_MISSING_TOOL_MARKERS = re.compile(
    r"(?:enoent|not found|command not found|cannot find module|"
    r"cannot find package|is not recognized as an internal or external "
    r"command|npx canceled due to missing packages)", re.I)
_TOOL_NAME_RE = re.compile(
    r"\b(?:eslint|biome|oxlint|tslint|stylelint|jshint|standard|prettier|"
    r"tsc)\b", re.I)


def _missing_tool_from_output(out: str) -> str:
    """The checker binary a failed run could not start, or '' (B9).

    `npx --no-install` still reaches the network-less fallback when the tool
    is merely absent from node_modules, so the only signal is the runner's
    own "not found"/ENOENT text. That is an unavailable toolchain, never a
    lint verdict about the changed code."""
    text = str(out or "")
    if not _MISSING_TOOL_MARKERS.search(text):
        return ""
    match = _TOOL_NAME_RE.search(text)
    if match:
        return match.group(0).lower()
    if "npx canceled due to missing packages" in text.lower():
        return "the configured tool"
    if "enoent" in text.lower() or "command not found" in text.lower() \
            or "not found" in text.lower():
        return "the configured tool"
    return ""


def _status(rc, stopped: str, diagnostics: list[LangDiagnostic],
            out: str = "") -> str:
    if stopped == "error":
        return "unavailable"
    if stopped in ("timeout", "idle", "cancelled", "unreaped"):
        return "timeout"
    if _missing_tool_from_output(out):
        return "unavailable"
    if any(d.severity == "error" for d in diagnostics):
        return "failed"
    if rc not in (0, None):
        return "failed"
    return "passed"


def _summary(diagnostics: list[LangDiagnostic], out: str) -> str:
    errors = sum(1 for d in diagnostics if d.severity == "error")
    warnings = sum(1 for d in diagnostics if d.severity == "warning")
    head = f"{errors} error(s), {warnings} warning(s)"
    if not diagnostics and out:
        first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        if first:
            head += f" -- {first[:160]}"
    return head


def _unavailable(language: str, tool: str, why: str) -> GateResult:
    return GateResult(language, tool, "unavailable", (), (), 0.0, why)


# ---------------------------------------------------------------------------
# TS/JS parsers
# ---------------------------------------------------------------------------

# tsc concise: `src/app.ts(12,5): error TS2322: message`.
_TSC_CONCISE_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*"
    r"(?P<sev>error|warning)\s+TS(?P<code>\d+):\s*(?P<msg>.*)$")
# tsc pretty: `src/app.ts:12:5 - error TS2322: message`.
_TSC_PRETTY_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+)\s*-\s*"
    r"(?P<sev>error|warning)\s+TS(?P<code>\d+):\s*(?P<msg>.*)$")


def _parse_tsc(out: str, root: Path, changed: set[str],
               language: str) -> list[LangDiagnostic]:
    found: list[LangDiagnostic] = []
    for raw in (out or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _TSC_CONCISE_RE.match(line) or _TSC_PRETTY_RE.match(line)
        if not m:
            continue
        rel = _norm_path(root, m.group("file"))
        if rel not in changed:
            continue
        found.append(LangDiagnostic(
            language=language, tool="tsc", file=rel,
            line=int(m.group("line")), col=int(m.group("col")),
            code="TS" + m.group("code"), severity=m.group("sev"),
            message=m.group("msg").strip()))
    return found


def _biome_position(location: dict) -> tuple[int, int]:
    """Best-effort (line, col) from a biome byte span + source snippet."""
    try:
        span = location.get("span") or []
        source = location.get("sourceCode") or ""
        start = int(span[0])
        if source and 0 <= start <= len(source):
            prefix = source[:start]
            line = prefix.count("\n") + 1
            col = start - (prefix.rfind("\n") + 1) + 1
            return line, col
    except (TypeError, ValueError, IndexError):
        pass
    return 0, 0


def _parse_biome(out: str, root: Path, changed: set[str],
                 language: str) -> list[LangDiagnostic]:
    try:
        data = json.loads(out or "")
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    found: list[LangDiagnostic] = []
    for diag in data.get("diagnostics") or []:
        if not isinstance(diag, dict):
            continue
        location = diag.get("location") or {}
        path = (location.get("path") or {}).get("file") or ""
        rel = _norm_path(root, path)
        if not rel or rel not in changed:
            continue
        sev = str(diag.get("severity") or "error").lower()
        severity = "error" if sev in ("error", "fatal") else "warning"
        line, col = _biome_position(location)
        message = str(diag.get("description") or diag.get("message") or "")
        found.append(LangDiagnostic(
            language=language, tool="biome", file=rel, line=line, col=col,
            code=str(diag.get("category") or ""), severity=severity,
            message=message.strip()))
    return found


def _parse_eslint(out: str, root: Path, changed: set[str],
                  language: str) -> list[LangDiagnostic]:
    try:
        data = json.loads(out or "")
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    found: list[LangDiagnostic] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        rel = _norm_path(root, entry.get("filePath") or "")
        if not rel or rel not in changed:
            continue
        for msg in entry.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            severity = "error" if int(msg.get("severity") or 0) == 2 \
                else "warning"
            found.append(LangDiagnostic(
                language=language, tool="eslint", file=rel,
                line=int(msg.get("line") or 0),
                col=int(msg.get("column") or 0),
                code=str(msg.get("ruleId") or ""), severity=severity,
                message=str(msg.get("message") or "").strip()))
    return found


# ---------------------------------------------------------------------------
# Rust / Go parsers
# ---------------------------------------------------------------------------

def _parse_cargo(out: str, root: Path, changed: set[str]) -> list[LangDiagnostic]:
    """Parse cargo's NDJSON stream, keeping compiler-message spans that name a
    changed file. Non-JSON lines and other reasons are skipped."""
    found: list[LangDiagnostic] = []
    for raw in (out or "").splitlines():
        line = raw.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict) or obj.get("reason") != "compiler-message":
            continue
        message = obj.get("message") or {}
        if not isinstance(message, dict):
            continue
        spans = message.get("spans") or []
        primary = next((s for s in spans if s.get("is_primary")), None)
        span = primary or (spans[0] if spans else None)
        if not isinstance(span, dict):
            continue
        rel = _norm_path(root, span.get("file_name") or "")
        if not rel or rel not in changed:
            continue
        code_obj = message.get("code") or {}
        code = str(code_obj.get("code") or "") if isinstance(code_obj, dict) else ""
        level = str(message.get("level") or "error").lower()
        severity = "error" if level in ("error", "error: internal compiler error") \
            else "warning"
        found.append(LangDiagnostic(
            language="rust", tool="cargo", file=rel,
            line=int(span.get("line_start") or 0),
            col=int(span.get("column_start") or 0),
            code=code, severity=severity,
            message=str(message.get("message") or "").strip()))
    return found


# go vet: `pkg/auth/auth.go:12:5: message` (column optional). `# package`
# header lines are skipped.
_GO_VET_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?:(?P<col>\d+):)?\s*(?P<msg>.+)$")


def _parse_go_vet(out: str, root: Path, changed: set[str]) -> list[LangDiagnostic]:
    found: list[LangDiagnostic] = []
    for raw in (out or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _GO_VET_RE.match(line)
        if not m:
            continue
        rel = _norm_path(root, m.group("file"))
        if not rel or rel not in changed:
            continue
        found.append(LangDiagnostic(
            language="go", tool="go_vet", file=rel,
            line=int(m.group("line")),
            col=int(m.group("col") or 0),
            code="", severity="error", message=m.group("msg").strip()))
    return found


# ---------------------------------------------------------------------------
# Gate runners
# ---------------------------------------------------------------------------

def _finish(language: str, tool: str, rc, out: str, stopped: str, secs: float,
            diagnostics: list[LangDiagnostic], baseline) -> GateResult:
    all_t, new_t = _split_new(diagnostics, baseline)
    return GateResult(
        language=language, tool=tool,
        status=_status(rc, stopped, diagnostics, out),
        diagnostics=all_t, new_diagnostics=new_t,
        elapsed_s=float(secs), raw_summary=_summary(diagnostics, out))


def run_ts_gate(root, changed_files, *, cfg=None, baseline=None,
                environment=None) -> list[GateResult]:
    """Incremental tsc (when tsconfig.json exists) plus biome (when a biome
    config exists) else eslint, over the changed TS/JS files."""
    root = Path(root)
    if environment is None:
        environment = env_resolve.resolve_environment(root)
    changed = _norm_changed(changed_files)
    js_changed = [f for f in changed if _suffix(f) in _JS_EXTS]
    if not js_changed:
        return []
    changed_set = set(js_changed)
    language = "ts" if any(_suffix(f) in (".ts", ".tsx", ".mts", ".cts")
                           for f in js_changed) else "js"
    timeout, cap = _limits(cfg)
    results: list[GateResult] = []

    # tsc --noEmit --incremental over the whole project, filtered to changed.
    if (root / "tsconfig.json").is_file():
        prefix = _resolve_cmd("tsc", environment)
        if prefix is None:
            results.append(_unavailable(language, "tsc", "tsc not found offline (checked node_modules/.bin and PATH)"))
        else:
            argv = prefix + ["--noEmit", "--incremental", "--pretty", "false"]
            rc, out, stopped, secs = _run_tool(
                argv, root, environment, cfg, timeout, cap)
            diags = _parse_tsc(out, root, changed_set, language)
            results.append(_finish(language, "tsc", rc, out, stopped, secs,
                                   diags, baseline))

    # biome when configured, else eslint on the changed files.
    has_biome = (root / "biome.json").is_file() or (root / "biome.jsonc").is_file()
    if has_biome:
        prefix = _resolve_cmd("biome", environment)
        if prefix is None:
            results.append(_unavailable(language, "biome", "biome not found offline (checked node_modules/.bin and PATH)"))
        else:
            argv = prefix + ["check", "--reporter=json", *js_changed]
            rc, out, stopped, secs = _run_tool(
                argv, root, environment, cfg, timeout, cap)
            diags = _parse_biome(out, root, changed_set, language)
            results.append(_finish(language, "biome", rc, out, stopped, secs,
                                   diags, baseline))
    else:
        prefix = _resolve_cmd("eslint", environment)
        if prefix is None:
            results.append(_unavailable(language, "eslint", "eslint not found offline (checked node_modules/.bin and PATH)"))
        else:
            argv = prefix + ["--format=json", *js_changed]
            rc, out, stopped, secs = _run_tool(
                argv, root, environment, cfg, timeout, cap)
            diags = _parse_eslint(out, root, changed_set, language)
            results.append(_finish(language, "eslint", rc, out, stopped, secs,
                                   diags, baseline))
    return results


def run_rust_gate(root, changed_files, *, cfg=None, baseline=None,
                  environment=None) -> list[GateResult]:
    """cargo check --message-format=json, filtered to changed .rs spans."""
    root = Path(root)
    if environment is None:
        environment = env_resolve.resolve_environment(root)
    changed = _norm_changed(changed_files)
    rs_changed = [f for f in changed if _suffix(f) in _RUST_EXTS]
    if not rs_changed:
        return []
    if not (root / "Cargo.toml").is_file():
        return []
    prefix = _resolve_cmd("cargo", environment)
    if prefix is None:
        return [_unavailable("rust", "cargo", "cargo not found")]
    timeout, cap = _limits(cfg)
    argv = prefix + ["check", "--message-format=json"]
    rc, out, stopped, secs = _run_tool(argv, root, environment, cfg, timeout, cap)
    diags = _parse_cargo(out, root, set(rs_changed))
    return [_finish("rust", "cargo", rc, out, stopped, secs, diags, baseline)]


def run_go_gate(root, changed_files, *, cfg=None, baseline=None,
                environment=None) -> list[GateResult]:
    """go vet scoped strictly to the unique package directories of the changed
    .go files (e.g. ./pkg/auth), parsing `file:line:col: msg` lines."""
    root = Path(root)
    if environment is None:
        environment = env_resolve.resolve_environment(root)
    changed = _norm_changed(changed_files)
    go_changed = [f for f in changed if _suffix(f) in _GO_EXTS]
    if not go_changed:
        return []
    if not (root / "go.mod").is_file():
        return []
    prefix = _resolve_cmd("go", environment)
    if prefix is None:
        return [_unavailable("go", "go_vet", "go not found")]
    packages = sorted({"./" + PurePosixPath(f).parent.as_posix()
                       if PurePosixPath(f).parent.as_posix() not in ("", ".")
                       else "." for f in go_changed})
    timeout, cap = _limits(cfg)
    argv = prefix + ["vet", *packages]
    rc, out, stopped, secs = _run_tool(argv, root, environment, cfg, timeout, cap)
    diags = _parse_go_vet(out, root, set(go_changed))
    return [_finish("go", "go_vet", rc, out, stopped, secs, diags, baseline)]


def run_lang_gates(root, changed_files, *, cfg=None, baseline=None,
                   environment=None) -> list[GateResult]:
    """Dispatch the language gates the changed files' extensions call for.

    Missing tools return ``status="unavailable"`` cleanly; a failure in one
    language never prevents the others from running, and a Python-only change
    returns an empty list (no gate, no cost)."""
    root = Path(root)
    if environment is None:
        environment = env_resolve.resolve_environment(root)
    changed = _norm_changed(changed_files)
    if not changed:
        return []
    exts = {_suffix(f) for f in changed}
    results: list[GateResult] = []
    runners = (
        (_JS_EXTS, run_ts_gate),
        (_RUST_EXTS, run_rust_gate),
        (_GO_EXTS, run_go_gate),
    )
    for owned, runner in runners:
        if not (exts & owned):
            continue
        try:
            results.extend(runner(
                root, changed, cfg=cfg, baseline=baseline,
                environment=environment))
        except Exception as exc:            # a broken gate must not sink a run
            language = "ts" if owned is _JS_EXTS else (
                "rust" if owned is _RUST_EXTS else "go")
            results.append(_unavailable(
                language, "lang_gates", f"gate error: {type(exc).__name__}"))
    return results
