"""WP-9504 04a: bounded, cited evidence capabilities.

Three deterministic capabilities compose existing Pedacito primitives, never
call a model and never execute commands copied from untrusted logs:

``change_impact``
    symbol/file -> definitions, callers/references (AST graph + optional LSP),
    affected files and affected tests.  Composes ``index.Index`` /
    ``Index.graph``, ``testsel.impacted_tests`` and the optional ``lsp``
    client.

``failure_extraction``
    saved log text/path -> sanitized failure classes, failing assertions,
    project source locations, distinct OS errors and reproduction commands
    from ``failure_triage.REPRO_REGISTRY`` only.  Composes
    ``failure_triage``, ``test_classify``, ``loop.failure_identities`` and
    bounded source reads.

``completion_evidence``
    requirement -> diff, check and unresolved obligation.  Composes
    ``verify.requirements.RequirementTracker``, ``review`` diffs,
    ``testsel``/``testlinks`` file links and check verdicts.

Every result is a JSON-ready dict with the frozen envelope
``pedacito/evidence-v1`` (see :data:`OUTPUT_SCHEMAS` and
:func:`validate_output`): bounded lists, source citations with file digests,
explicit ``unknowns``, truncation accounting and optional ``drilldown``
actions.  The output schema is frozen for WP-9504 04b skill recipes.
"""

from __future__ import annotations

import copy
import hashlib
import re
from pathlib import Path
from typing import Any

from . import __version__ as PEDACITO_VERSION
from . import failure_triage, fileio, gitinfo, security

EVIDENCE_SCHEMA = "pedacito/evidence-v1"
SCHEMA_VERSION = 1
KINDS = ("change_impact", "failure_extraction", "completion_evidence")
FIXTURE_SCHEMA = failure_triage.FIXTURE_SCHEMA

# Hard output caps.  Callers may ask for less, never for an unbounded result.
HARD_CAPS = {
    "max_definitions": 32,
    "max_callers": 100,
    "max_sites_per_caller": 8,
    "max_affected_files": 100,
    "max_tests": 50,
    "max_citations": 120,
    "max_unknowns": 32,
    "max_drilldown": 16,
    "max_failures": 40,
    "max_frames": 20,
    "max_source_lines": 12,
    "max_requirements": 64,
    "max_diff_files": 100,
    "max_hunks_per_file": 32,
    "max_checks": 64,
    "max_obligations": 64,
}

DEFAULT_LIMITS = {
    "max_definitions": 8,
    "max_callers": 20,
    "max_sites_per_caller": 3,
    "max_affected_files": 20,
    "max_tests": 12,
    "max_citations": 60,
    "max_unknowns": 16,
    "max_drilldown": 8,
    "max_failures": 8,
    "max_frames": 6,
    "max_source_lines": 3,
    "max_requirements": 16,
    "max_diff_files": 20,
    "max_hunks_per_file": 8,
    "max_checks": 16,
    "max_obligations": 32,
}

_MAX_LOG_BYTES = 512 * 1024
_MAX_LOG_EXCERPT_CHARS = 1600
_MAX_LINE_CHARS = 240
_MAX_BLOCK_CHARS = 800
_MAX_SUMMARY_CHARS = 400
_MAX_CHECK_OUTPUT_CHARS = 600
_MAX_CHECK_HASH_CHARS = 20000

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PATH_TOKEN_RE = re.compile(
    r"(?<![\w/.-])(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|pyi|js|jsx|ts|"
    r"tsx|mjs|cjs|go|rs|rb|java|cs|cc|cpp|c|h|hpp|php|kt|kts|swift|scala|"
    r"lua)\b")
_IMPORT_LINE_RE = re.compile(r"^\s*(?:from\s+\S+\s+)?import\s+")
_DEF_LINE_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+")


# ------------------------------------------------------------------ helpers

def _clamp(name: str, value: Any) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = DEFAULT_LIMITS[name]
    hard = HARD_CAPS[name]
    return max(1, min(n, hard))


def _limits(**overrides: Any) -> dict[str, int]:
    out = dict(DEFAULT_LIMITS)
    for key, value in overrides.items():
        if key in out and value is not None:
            out[key] = _clamp(key, value)
    return out


def _strip_control(text: str) -> str:
    text = _ANSI_RE.sub("", str(text or ""))
    return _CTRL_RE.sub("", text)


def _scrub(text: Any, limit: int | None = None) -> str:
    """Sanitize untrusted text and optionally bound it."""
    clean = failure_triage.sanitize(_strip_control(str(text or "")))
    if limit is not None and len(clean) > limit:
        return clean[:max(0, limit - 16)].rstrip() + "\n[... clipped]"
    return clean


def _bounded(text: Any, limit: int) -> tuple[str, bool]:
    body = str(text or "")
    if len(body) <= limit:
        return body, False
    return body[:max(0, limit - 16)].rstrip() + "\n[... clipped]", True


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8", "replace")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha(path: Path) -> str:
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return ""


def _rel_path(root: Path | None, value: Any) -> str:
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        return ""
    if root is not None:
        try:
            p = Path(text).expanduser()
            if not p.is_absolute():
                p = root / p
            return p.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError, RuntimeError):
            return ""
    return fileio.normalise_rel(text)


def _safe_source_path(root: Path, raw: Any) -> tuple[Path | None, str, str]:
    """(resolved path, project-relative path, refusal code)."""
    text = str(raw or "").strip().strip("\"'`")
    if not text:
        return None, "", "empty_path"
    try:
        resolved = security.resolve_safe_path(root, text)
    except (security.SecurityError, OSError, ValueError):
        return None, "", "source_outside_root"
    rel = ""
    try:
        rel = resolved.relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None, "", "source_outside_root"
    if security.is_sensitive_path(rel):
        return None, rel, "sensitive_source"
    return resolved, rel, ""


def _display_path(root: Path | None, value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    rel = _rel_path(root, text)
    if rel:
        return rel
    # Never leak an external absolute path or home directory into evidence.
    return Path(text.replace("\\", "/")).name or "<external>"


def _same_path(a: str, b: str) -> bool:
    ka = fileio.path_key(fileio.normalise_rel(a or ""))
    kb = fileio.path_key(fileio.normalise_rel(b or ""))
    return bool(ka and kb and (ka == kb or ka.endswith("/" + kb)
                               or kb.endswith("/" + ka)))


def _unknown(code: str, message: str) -> dict[str, str]:
    return {"code": str(code)[:80], "message": _scrub(message, 240)}


class _Caps:
    def __init__(self) -> None:
        self.sections: list[dict[str, Any]] = []

    def note(self, section: str, shown: int, total: int) -> None:
        if total > shown:
            self.sections.append(
                {"section": section, "shown": int(shown), "total": int(total)})

    def as_dict(self) -> dict[str, Any]:
        return {"any": bool(self.sections), "sections": list(self.sections)}


class _Citations:
    """Bounded citation registry: every cited file/line has a stable id."""

    def __init__(self, root: Path | None, limit: int) -> None:
        self.root = root
        self.limit = int(limit)
        self.items: list[dict[str, Any]] = []
        self._index: dict[tuple, str] = {}
        self._hashes: dict[str, str] = {}
        self.overflow = 0

    def _hash_of(self, rel: str, given: str | None) -> str:
        if given is not None:
            return str(given)[:64]
        if not rel or self.root is None:
            return ""
        if rel not in self._hashes:
            self._hashes[rel] = _file_sha(self.root / rel)
        return self._hashes[rel]

    def add(self, source: str, path: Any = "", start_line: int | None = None,
            end_line: int | None = None, *, sha256: str | None = None,
            note: str = "") -> str:
        rel = _display_path(self.root, path)
        start = int(start_line) if start_line else None
        end = int(end_line) if end_line else start
        key = (source, rel, start, end)
        if key in self._index:
            return self._index[key]
        if len(self.items) >= self.limit:
            self.overflow += 1
            return ""
        cid = f"C{len(self.items) + 1}"
        rec: dict[str, Any] = {
            "id": cid,
            "source": str(source)[:40],
            "path": rel,
            "start_line": start,
            "end_line": end,
            "sha256": self._hash_of(rel, sha256),
            "note": _scrub(note, 160),
        }
        self.items.append(rec)
        self._index[key] = cid
        return cid

    def as_list(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.items]


def _versions(root: Path | None, index: Any = None) -> dict[str, Any]:
    revision = ""
    if root is not None:
        try:
            revision = str(gitinfo.head(root) or "")
        except Exception:
            revision = ""
    return {
        "pedacito": PEDACITO_VERSION,
        "source_revision": revision,
        "index_generation": getattr(index, "generation", None),
        "schema": EVIDENCE_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "failure_fixture_schema": FIXTURE_SCHEMA,
    }


def _envelope(kind: str, root: Path | None, *, status: str,
              query: dict[str, Any], summary: str,
              evidence: dict[str, Any], citations: _Citations,
              unknowns: list[dict[str, str]], caps: _Caps,
              limits: dict[str, int], drilldown: list[dict[str, Any]],
              index: Any = None) -> dict[str, Any]:
    unk: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in unknowns:
        code = str(item.get("code") or "")
        if not code or code in seen:
            continue
        seen.add(code)
        unk.append(item)
        if len(unk) >= limits["max_unknowns"]:
            break
    if len(unknowns) > len(unk):
        caps.note("unknowns", len(unk), len(unknowns))
    if citations.overflow:
        caps.note("citations", len(citations.items),
                  len(citations.items) + citations.overflow)
    dd = list(drilldown)[:limits["max_drilldown"]]
    if len(drilldown) > len(dd):
        caps.note("drilldown", len(dd), len(drilldown))
    return {
        "schema": EVIDENCE_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "version": _versions(root, index),
        "status": status,
        "query": query,
        "summary": _scrub(summary, _MAX_SUMMARY_CHARS),
        "evidence": evidence,
        "citations": citations.as_list(),
        "unknowns": unk,
        "truncated": caps.as_dict(),
        "limits": dict(limits),
        "drilldown": dd,
    }


# ----------------------------------------------------------- change impact

def _resolve_index(root: Path, index: Any = None) -> tuple[Any | None, str]:
    idx = index
    if idx is None:
        from . import index as index_mod
        idx = index_mod.Index.load(root)
    if idx is None:
        return None, "index_unavailable"
    return idx, ""


def _stale_snapshot(root: Path, idx: Any, rels: list[str]) -> dict[str, Any]:
    hashes = getattr(idx, "file_hashes", {}) or {}
    changed: list[str] = []
    missing: list[str] = []
    checked = 0
    for rel in sorted({r for r in rels if r}):
        path = root / rel
        if not path.is_file():
            missing.append(rel)
            continue
        known = hashes.get(rel)
        if not known:
            continue
        checked += 1
        try:
            now = _file_sha(path)
        except Exception:
            continue
        if now and not (now == known or now[:len(str(known))] == str(known)):
            changed.append(rel)
    return {"checked": checked, "hashes_known": bool(hashes),
            "changed": changed, "missing": missing}


def _symbol_hits(idx: Any, symbol: str) -> list[Any]:
    base = symbol.split(".")[-1]
    cls = symbol.rsplit(".", 1)[0] if "." in symbol else ""
    defs = list(idx.find_symbol(symbol) or [])
    if cls and defs:
        tight = [d for d in defs
                 if str(getattr(d, "qualname", "")).split("#")[0] == cls
                 or str(getattr(d, "qualname", "")).split("#")[0].startswith(cls + ".")]
        defs = tight or defs
    if not defs:
        # A bare member name may resolve through an owning class chunk.
        defs = [c for c in (idx.find_symbol(base) or [])
                if base in (getattr(c, "members", None) or ())]
    return defs


def _call_sites_in_chunk(root: Path, chunk: Any, base: str,
                         limit: int) -> list[dict[str, Any]]:
    rel = str(getattr(chunk, "file", "") or "")
    try:
        lines = fileio.read_lines_cached(root / rel)
    except OSError:
        return []
    rx = re.compile(r"(?<![\w])" + re.escape(base) + r"\s*\(")
    start = max(1, int(getattr(chunk, "start", 1) or 1))
    end = min(len(lines), int(getattr(chunk, "end", 0) or len(lines)))
    out: list[dict[str, Any]] = []
    for n in range(start, end + 1):
        line = lines[n - 1]
        stripped = line.strip()
        if not stripped or _IMPORT_LINE_RE.match(line) \
                or _DEF_LINE_RE.match(line):
            continue
        if not rx.search(line):
            continue
        out.append({"line": n, "excerpt": _scrub(stripped)[:_MAX_LINE_CHARS]})
        if len(out) >= limit:
            break
    return out


def _lsp_references(root: Path, cfg: Any, rel: str, line: int,
                    symbol: str, limit: int) -> tuple[str, list[dict[str, Any]], str]:
    """(status, locations, detail) using the optional LSP client."""
    try:
        from . import lsp
    except Exception as exc:  # pragma: no cover - import guard
        return "error", [], f"lsp import failed: {type(exc).__name__}"
    try:
        command = lsp.command_for(root, rel, cfg)
    except Exception as exc:
        return "error", [], f"lsp detect failed: {type(exc).__name__}"
    if not command:
        return "unavailable", [], "no language server configured or found"
    base = symbol.split(".")[-1]
    try:
        lines = fileio.read_lines_cached(root / rel)
        text = lines[line - 1] if 1 <= line <= len(lines) else ""
        col = text.find(base) + 1 if base in text else 1
    except OSError:
        col = 1
    try:
        client = lsp.client_for(root, rel, cfg)
        data = client.request_for("references", rel, line, col)
    except Exception as exc:
        return "error", [], f"lsp references failed: {_scrub(str(exc), 160)}"
    if isinstance(data, dict) and "result" in data:
        data = data["result"]
    raw_items = data if isinstance(data, list) else (
        [data] if isinstance(data, dict) and data else [])
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri") or item.get("targetUri") or ""
        rng = item.get("range") or item.get("targetRange") or {}
        start = (rng.get("start") or {}) if isinstance(rng, dict) else {}
        end = (rng.get("end") or {}) if isinstance(rng, dict) else {}
        path_text = lsp._from_uri(uri) if str(uri).startswith("file:") else str(uri)
        rp = _rel_path(root, path_text)
        if not rp:
            continue
        try:
            sl = int(start.get("line", 0)) + 1
            el = max(sl, int(end.get("line", start.get("line", 0))) + 1)
        except (TypeError, ValueError):
            sl, el = 1, 1
        out.append({"path": rp, "start_line": sl, "end_line": el})
        if len(out) >= limit:
            break
    return "ok", out, ""


def change_impact(root, target: str | None = None, *, symbol: str = "",
                  file: str = "", index: Any = None, cfg: Any = None,
                  max_definitions: int = DEFAULT_LIMITS["max_definitions"],
                  max_callers: int = DEFAULT_LIMITS["max_callers"],
                  max_sites_per_caller: int = DEFAULT_LIMITS["max_sites_per_caller"],
                  max_affected_files: int = DEFAULT_LIMITS["max_affected_files"],
                  max_tests: int = DEFAULT_LIMITS["max_tests"],
                  max_depth: int = 2) -> dict[str, Any]:
    """Bound change impact for a symbol or file: callers + affected tests."""
    limits = _limits(
        max_definitions=max_definitions, max_callers=max_callers,
        max_sites_per_caller=max_sites_per_caller,
        max_affected_files=max_affected_files, max_tests=max_tests)
    root = Path(root).expanduser().resolve()
    citations = _Citations(root, limits["max_citations"])
    caps = _Caps()
    unknowns: list[dict[str, str]] = []
    drilldown: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {
        "target": {"kind": "", "symbol": "", "file": "", "resolved": False,
                   "stale": False},
        "definitions": [],
        "callers": [],
        "importers": [],
        "affected_files": [],
        "affected_tests": [],
        "lsp": {"status": "disabled" if not (cfg and getattr(cfg, "allow_lsp", False)) else "pending",
                "reference_count": 0, "detail": ""},
        "stale": {"checked": 0, "hashes_known": False, "changed": [],
                  "missing": []},
    }
    symbol = str(symbol or "").strip()
    file = str(file or "").strip()
    text_target = str(target or "").strip()
    idx, idx_err = _resolve_index(root, index)
    query: dict[str, Any] = {"symbol": symbol, "file": file,
                             "target": text_target, "max_depth": int(max_depth)}
    if idx is None:
        unknowns.append(_unknown("index_unavailable",
                                 "No usable index exists at this project; run an index build first."))
        return _envelope("change_impact", root, status="unknown", query=query,
                         summary="Change impact unavailable: no usable project index.",
                         evidence=evidence, citations=citations,
                         unknowns=unknowns, caps=caps, limits=limits,
                         drilldown=drilldown)
    if text_target and not symbol and not file:
        if idx.resolve_file(text_target) or (root / text_target).is_file():
            file = text_target
        else:
            symbol = text_target
    query["symbol"] = symbol
    query["file"] = file
    if not symbol and not file:
        unknowns.append(_unknown("target_required",
                                 "Provide a symbol or file to analyze."))
        return _envelope("change_impact", root, status="unknown", query=query,
                         summary="Change impact unavailable: no target given.",
                         evidence=evidence, citations=citations,
                         unknowns=unknowns, caps=caps, limits=limits,
                         drilldown=drilldown)
    base = symbol.split(".")[-1] if symbol else ""
    defs: list[Any] = []
    rels: list[str] = []
    if file:
        rel = idx.resolve_file(file) or _rel_path(root, file)
        if not rel or not (root / rel).is_file():
            unknowns.append(_unknown("file_not_found",
                                     f"File {file!r} does not exist inside the project."))
            return _envelope("change_impact", root, status="unknown", query=query,
                             summary=f"Change impact unavailable: file {file!r} not found.",
                             evidence=evidence, citations=citations,
                             unknowns=unknowns, caps=caps, limits=limits,
                             drilldown=drilldown, index=idx)
        if rel not in getattr(idx, "files", ()):  # pragma: no branch
            unknowns.append(_unknown("file_not_indexed",
                                     f"File {rel!r} exists but is not in the index."))
        evidence["target"] = {"kind": "file", "symbol": "", "file": rel,
                              "resolved": True, "stale": False}
        rels = [rel]
    else:
        defs = _symbol_hits(idx, symbol)
        if not defs:
            unknowns.append(_unknown(
                "symbol_not_found",
                f"No indexed definition matches {symbol!r}; callers cannot be attributed."))
            unknowns.append(_unknown(
                "call_graph_approx",
                "Static AST/import/call analysis only; dynamic or unindexed callers may be missing."))
            return _envelope("change_impact", root, status="unknown", query=query,
                             summary=f"Change impact unknown: symbol {symbol!r} was not found in the index.",
                             evidence=evidence, citations=citations,
                             unknowns=unknowns, caps=caps, limits=limits,
                             drilldown=drilldown, index=idx)
        evidence["target"] = {"kind": "symbol", "symbol": symbol,
                              "file": str(defs[0].file), "resolved": True,
                              "stale": False}
        defs_total = len(defs)
        defs = defs[:limits["max_definitions"]]
        caps.note("definitions", len(defs), defs_total)
        for d in defs:
            rel = str(getattr(d, "file", "") or "")
            rels.append(rel)
            start = int(getattr(d, "start", 1) or 1)
            end = int(getattr(d, "end", start) or start)
            cid = citations.add("ast", rel, start, end,
                                note=str(getattr(d, "qualname", "") or ""))
            evidence["definitions"].append({
                "symbol": symbol,
                "qualname": str(getattr(d, "qualname", "") or ""),
                "kind": str(getattr(d, "kind", "") or ""),
                "file": rel,
                "start_line": start,
                "end_line": end,
                "signature": _scrub(getattr(d, "signature", "") or "", 240),
                "source": "ast",
                "citation": cid,
            })
            drilldown.append({"action": "read",
                              "args": {"file": rel, "start": start, "end": end},
                              "reason": "verify the indexed definition source"})

    # --- callers (static AST call graph) ---------------------------------
    all_caller_entries: list[dict[str, Any]] = []
    static_total = 0
    if symbol and defs:
        cls = symbol.rsplit(".", 1)[0] if "." in symbol else ""
        try:
            sure, approx = idx.callers_ranked(symbol if cls else base, defs[0].file)
        except Exception:
            sure, approx = [], []
        def_keys = {(getattr(c, "file", ""), getattr(c, "start", 0)) for c in defs}
        ordered: list[tuple[Any, str]] = []
        for c in list(sure) + list(approx):
            if (getattr(c, "file", ""), getattr(c, "start", 0)) in def_keys:
                continue
            ordered.append((c, "high" if c in sure else "low"))
        static_total = len(ordered)
        for chunk, conf in ordered[:limits["max_callers"]]:
            rel = str(getattr(chunk, "file", "") or "")
            start = int(getattr(chunk, "start", 1) or 1)
            end = int(getattr(chunk, "end", start) or start)
            sites = _call_sites_in_chunk(root, chunk, base,
                                         limits["max_sites_per_caller"])
            site_rows = []
            for site in sites:
                cid = citations.add("ast", rel, site["line"], site["line"],
                                    note="call site")
                site_rows.append({**site, "citation": cid})
            cid = citations.add("ast", rel, start, end,
                                note=str(getattr(chunk, "qualname", "") or ""))
            rels.append(rel)
            all_caller_entries.append({
                "file": rel,
                "qualname": str(getattr(chunk, "qualname", "") or ""),
                "start_line": start,
                "end_line": end,
                "sites": site_rows,
                "confidence": conf,
                "source": "ast_call_graph",
                "citation": cid,
            })
        caps.note("callers", len(all_caller_entries), static_total)

    # --- optional LSP references -----------------------------------------
    lsp_status = "disabled"
    lsp_detail = ""
    lsp_refs: list[dict[str, Any]] = []
    allow_lsp = bool(cfg and getattr(cfg, "allow_lsp", False))
    if allow_lsp and defs:
        first = defs[0]
        lsp_status, lsp_refs, lsp_detail = _lsp_references(
            root, cfg, str(first.file), int(first.start or 1), symbol,
            limit=max(1, min(limits["max_callers"] * 2, 60)))
        evidence["lsp"] = {"status": lsp_status,
                           "reference_count": len(lsp_refs),
                           "detail": _scrub(lsp_detail, 160)}
        if lsp_status == "ok":
            seen_sites = {
                (c["file"], int(s["line"]))
                for c in all_caller_entries for s in c.get("sites", [])
            }
            added = 0
            for ref in lsp_refs:
                if ref["path"] not in rels:
                    rels.append(ref["path"])
                if (ref["path"], ref["start_line"]) in seen_sites:
                    continue
                if added >= max(0, limits["max_callers"] - len(all_caller_entries)):
                    caps.note("lsp_references", added + 1, len(lsp_refs))
                    break
                added += 1
                seen_sites.add((ref["path"], ref["start_line"]))
                try:
                    lines = fileio.read_lines_cached(root / ref["path"])
                    excerpt = (lines[ref["start_line"] - 1].strip()
                               if 1 <= ref["start_line"] <= len(lines) else "")
                except OSError:
                    excerpt = ""
                cid = citations.add("lsp", ref["path"], ref["start_line"],
                                    ref["end_line"], note="lsp reference")
                all_caller_entries.append({
                    "file": ref["path"],
                    "qualname": "",
                    "start_line": ref["start_line"],
                    "end_line": ref["end_line"],
                    "sites": [{"line": ref["start_line"],
                               "excerpt": _scrub(excerpt)[:_MAX_LINE_CHARS],
                               "citation": cid}],
                    "confidence": "high",
                    "source": "lsp_reference",
                    "citation": cid,
                })
                drilldown.append({"action": "read",
                                  "args": {"file": ref["path"],
                                           "start": ref["start_line"],
                                           "end": ref["end_line"]},
                                  "reason": "verify an LSP reference"})
        elif lsp_status == "error":
            unknowns.append(_unknown("lsp_error",
                                     "Optional LSP reference lookup failed; results use the static AST graph only."))
        else:
            unknowns.append(_unknown("lsp_unavailable",
                                     "Optional LSP lookup unavailable; results use the static AST graph only."))
    evidence["callers"] = all_caller_entries[:limits["max_callers"]]

    # --- importers / affected files / tests ------------------------------
    graph = idx.graph
    if file:
        imp = list(graph.importers_of(file) or [])
    else:
        imp = sorted({i for rel in rels for i in (graph.importers_of(rel) or [])
                      if i not in rels})
    imp_total = len(imp)
    imp = imp[:limits["max_affected_files"]]
    caps.note("importers", len(imp), imp_total)
    for f in imp:
        cid = citations.add("graph", f, 1, 1, note="imports target")
        evidence["importers"].append({"file": f, "citation": cid})

    affected: dict[str, int] = {}
    roots_for_impact = [file] if file else sorted({str(d.file) for d in defs})
    for rel in roots_for_impact:
        try:
            reach = graph.impact(rel, depth=max(1, int(max_depth)))
        except Exception:
            reach = {}
        for f, hops in reach.items():
            if f not in roots_for_impact:
                prev = affected.get(f)
                if prev is None or hops < prev:
                    affected[f] = hops
    affected_total = len(affected)
    ordered_aff = sorted(affected.items(), key=lambda kv: (kv[1], kv[0]))
    for f, hops in ordered_aff[:limits["max_affected_files"]]:
        cid = citations.add("graph", f, 1, 1,
                            note=f"transitive dependent, hop {hops}")
        evidence["affected_files"].append({"file": f, "hops": int(hops),
                                           "citation": cid})
        rels.append(f)
    caps.note("affected_files", min(len(ordered_aff), limits["max_affected_files"]),
              affected_total)

    try:
        from . import testsel
        seed_files = [file] if file else sorted({str(d.file) for d in defs})
        picked = testsel.impacted_tests(idx, seed_files,
                                        limit=min(64, limits["max_tests"] + 1))
        tests_total = len(picked)
        picked = picked[:limits["max_tests"]]
        caps.note("affected_tests", len(picked), tests_total)
        for test_rel, why in picked:
            cid = citations.add("test", test_rel, 1, 1, note=str(why))
            evidence["affected_tests"].append({
                "file": test_rel,
                "why": _scrub(why, 200),
                "confidence": "medium",
                "citation": cid,
            })
            rels.append(test_rel)
    except Exception:
        unknowns.append(_unknown("test_selection_unavailable",
                                 "Impacted-test selection failed; no affected tests were listed."))

    # --- stale-source and static-analysis uncertainty --------------------
    stale = _stale_snapshot(root, idx, rels)
    evidence["stale"] = stale
    if stale["changed"] or stale["missing"]:
        evidence["target"]["stale"] = True
        parts = []
        if stale["changed"]:
            parts.append("changed since indexing: " + ", ".join(stale["changed"][:6]))
        if stale["missing"]:
            parts.append("missing since indexing: " + ", ".join(stale["missing"][:6]))
        unknowns.append(_unknown("stale_source",
                                 "Indexed source is stale (" + "; ".join(parts)
                                 + "); re-index before trusting line results."))
    elif not stale["hashes_known"]:
        unknowns.append(_unknown("stale_check_unavailable",
                                 "The index carries no file hashes, so source freshness could not be checked."))
    unknowns.append(_unknown(
        "call_graph_approx",
        "Callers and dependents come from static imports/calls; dynamic, cross-language or unindexed callers may be missing."))

    status = "ok"
    if stale["changed"] or stale["missing"] or caps.as_dict()["any"]:
        status = "partial"
    if not defs and not affected and not evidence["affected_tests"] and file:
        status = "partial"
    if not drilldown and evidence["affected_tests"]:
        t = evidence["affected_tests"][0]
        drilldown.append({"action": "read",
                          "args": {"file": t["file"], "start": 1, "end": 1},
                          "reason": "inspect the affected test"})
    n_def = len(evidence["definitions"])
    n_call = len(evidence["callers"])
    n_test = len(evidence["affected_tests"])
    subject = symbol or file
    summary = (f"Change impact for {subject!r}: {n_def} definition(s), "
               f"{n_call} caller(s), {len(evidence['affected_files'])} affected file(s), "
               f"{n_test} affected test(s); LSP {lsp_status}.")
    return _envelope("change_impact", root, status=status, query=query,
                     summary=summary, evidence=evidence, citations=citations,
                     unknowns=unknowns, caps=caps, limits=limits,
                     drilldown=drilldown, index=idx)


# -------------------------------------------------------- failure extraction

def _read_log_text(log: Any, log_text: Any, log_path: Any,
                   root: Path | None) -> tuple[str, str, bool, str, dict[str, str]]:
    """(raw text, display path, was_truncated, error_code, query_info)."""
    path_value = log_path if log_path is not None else (
        log if isinstance(log, Path) else None)
    if log_path is None and log_text is None and log is not None \
            and not isinstance(log, Path):
        log_text = log
    if log_text is not None:
        raw = str(log_text)
        return raw, "", False, "", {"source": "text", "path": ""}
    if path_value is None or not str(path_value).strip():
        return "", "", False, "log_required", {"source": "none", "path": ""}
    p = Path(str(path_value)).expanduser()
    disp = ""
    if root is not None:
        try:
            resolved = security.resolve_safe_path(root, str(path_value))
        except (security.SecurityError, OSError, ValueError):
            return "", _display_path(root, path_value), False, "log_path_rejected", {
                "source": "path", "path": _display_path(root, path_value)}
        disp = _display_path(root, resolved)
        if security.is_sensitive_path(disp):
            return "", disp, False, "sensitive_log_rejected", {
                "source": "path", "path": disp}
        p = resolved
    else:
        disp = Path(disp or p.name).name
    try:
        size = p.stat().st_size
    except OSError:
        return "", disp, False, "log_unreadable", {"source": "path", "path": disp}
    truncated = False
    try:
        if size <= _MAX_LOG_BYTES:
            data = p.read_bytes()
        else:
            truncated = True
            with p.open("rb") as handle:
                head = handle.read(128 * 1024)
                handle.seek(max(0, size - (_MAX_LOG_BYTES - len(head))))
                tail = handle.read()
            data = head + b"\n[log middle truncated for evidence]\n" + tail
        raw = data.decode("utf-8", "replace")
    except OSError:
        return "", disp, False, "log_unreadable", {"source": "path", "path": disp}
    return raw, disp, truncated, "", {"source": "path", "path": disp}


def _cause_for(failure_class: str, infra_kind: str, os_errors: tuple[str, ...]
               ) -> tuple[str, str, str]:
    if failure_class == "queue":
        return ("infrastructure", "high",
                "Queue/capacity signature: the run never reached a machine.")
    if failure_class == "infrastructure":
        label = infra_kind or ("os_error" if os_errors else "infrastructure")
        conf = "high" if (infra_kind or os_errors) else "medium"
        return ("infrastructure", conf,
                f"Infrastructure signature ({label}); not a product assertion verdict.")
    if failure_class == "genuine_assertion":
        return ("product", "medium",
                "A genuine test assertion failed; likely product/regression, verify against baseline and source.")
    return ("unknown", "low",
            "No decisive failure signature; inspect the bounded excerpt and unresolved frames.")


def _failure_source(root: Path | None, raw_path: str, line: int,
                    citations: _Citations, max_lines: int,
                    unknowns: list[dict[str, str]]) -> tuple[dict[str, Any], str]:
    """Resolve one failure's source location and return (source record, rel)."""
    rec: dict[str, Any] = {
        "available": False, "stale": False, "path": "", "line": 0,
        "end_line": 0, "excerpt": "", "sha256": "", "citation": "",
    }
    if root is None:
        unknowns.append(_unknown("source_root_missing",
                                 "No project root was supplied; failure source excerpts are unavailable."))
        return rec, ""
    resolved, rel, refusal = _safe_source_path(root, raw_path)
    if resolved is None:
        rec["path"] = rel
        if refusal == "source_outside_root":
            unknowns.append(_unknown("source_outside_root",
                                     "A failure frame points outside the project root; no source was read."))
        elif refusal == "sensitive_source":
            unknowns.append(_unknown("sensitive_source",
                                     "A failure frame names a sensitive file; no source was read."))
        return rec, rel
    try:
        lines = fileio.read_lines_cached(resolved)
    except OSError:
        rec["path"] = rel
        rec["stale"] = True
        unknowns.append(_unknown("source_unavailable",
                                 f"Source file {rel!r} could not be read."))
        return rec, rel
    line = int(line or 0)
    rec["path"] = rel
    rec["line"] = line
    if line < 1 or line > len(lines):
        rec["stale"] = True
        unknowns.append(_unknown("source_stale",
                                 f"Failure line {line} is outside {rel!r} ({len(lines)} lines); source may be stale."))
        return rec, rel
    start = max(1, line - max(0, max_lines // 2))
    end = min(len(lines), start + max_lines - 1)
    start = max(1, end - max_lines + 1)
    excerpt = "\n".join(lines[start - 1:end])
    rec["available"] = True
    rec["stale"] = False
    rec["line"] = line
    rec["end_line"] = end
    rec["excerpt"] = _scrub(excerpt, _MAX_BLOCK_CHARS)
    rec["sha256"] = _file_sha(resolved)
    rec["citation"] = citations.add("source_file", rel, start, end,
                                    sha256=rec["sha256"],
                                    note="failure source location")
    return rec, rel


def failure_extraction(log: Any = None, *, log_text: Any = None,
                       log_path: Any = None, root: Any = None,
                       index: Any = None, cfg: Any = None,
                       fixture_id: str = "", revision: str = "",
                       repro_key: str = "",
                       max_failures: int = DEFAULT_LIMITS["max_failures"],
                       max_frames: int = DEFAULT_LIMITS["max_frames"],
                       max_source_lines: int = DEFAULT_LIMITS["max_source_lines"],
                       max_excerpt_chars: int = _MAX_LOG_EXCERPT_CHARS
                       ) -> dict[str, Any]:
    """Extract failing assertions, source locations and likely cause from a
    saved log.  Never executes anything named in the log."""
    limits = _limits(max_failures=max_failures, max_frames=max_frames,
                     max_source_lines=max_source_lines)
    root_path = Path(root).expanduser().resolve() if root is not None else None
    citations = _Citations(root_path, limits["max_citations"])
    caps = _Caps()
    unknowns: list[dict[str, str]] = []
    drilldown: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {
        "failure_class": "",
        "infra_kind": "",
        "likely_cause": "unknown",
        "cause_confidence": "low",
        "cause_reason": "",
        "os_errors": [],
        "repro": "",
        "repro_source": "none",
        "log": {"sha256": "", "bytes": 0, "lines": 0, "truncated": False,
                "excerpt": "", "citation": ""},
        "failures": [],
    }
    raw, disp_path, read_truncated, err, query_log = _read_log_text(
        log, log_text, log_path, root_path)
    query: dict[str, Any] = {"source": query_log["source"],
                             "log_path": disp_path,
                             "fixture_id": str(fixture_id or ""),
                             "revision": str(revision or ""),
                             "repro_key": str(repro_key or "")}
    if err:
        unknowns.append(_unknown(err, "The failure log could not be read safely."))
        return _envelope("failure_extraction", root_path, status="unknown",
                         query=query,
                         summary="Failure extraction unavailable: log input was missing or refused.",
                         evidence=evidence, citations=citations,
                         unknowns=unknowns, caps=caps, limits=limits,
                         drilldown=drilldown, index=index)
    if not raw.strip():
        unknowns.append(_unknown("empty_log", "The log is empty; no failure to extract."))
        return _envelope("failure_extraction", root_path, status="unknown",
                         query=query,
                         summary="Failure extraction unknown: the log is empty.",
                         evidence=evidence, citations=citations,
                         unknowns=unknowns, caps=caps, limits=limits,
                         drilldown=drilldown, index=index)

    clean_log = _scrub(raw)
    log_excerpt, log_clipped = _bounded(clean_log, int(max_excerpt_chars))
    log_sha = _sha256_bytes(raw.encode("utf-8", "replace"))
    log_line_count = raw.count("\n") + (0 if raw.endswith("\n") else 1)
    # Locate a bounded excerpt's line span (1-based) for the citation.
    log_cid = citations.add("log", disp_path, 1, log_line_count,
                            sha256=log_sha, note="sanitized log excerpt")
    evidence["log"] = {
        "sha256": log_sha,
        "bytes": len(raw.encode("utf-8", "replace")),
        "lines": log_line_count,
        "truncated": bool(read_truncated or log_clipped),
        "excerpt": log_excerpt,
        "citation": log_cid,
    }
    if read_truncated or log_clipped:
        caps.note("log_excerpt", len(log_excerpt), len(clean_log))

    # Parse identities from RAW text (paths survive), then sanitize for display.
    from . import loop as loop_mod
    try:
        from . import test_classify
        raw_ids = loop_mod.failure_identities(raw)
    except Exception:
        raw_ids = {}
        test_classify = None
    has_nodes = any(not str(k).startswith("output::") for k in raw_ids)
    ft_class = failure_triage.classify(clean_log)
    infra_kind = ""
    if test_classify is not None:
        try:
            infra_kind = test_classify.classify_output_kind(
                raw, has_node_failures=has_nodes)
        except Exception:
            infra_kind = ""
    if ft_class == "queue":
        infra_kind = infra_kind or "queue"
    elif ft_class == "infrastructure" and not infra_kind:
        infra_kind = "infrastructure"
    failure_class = ft_class or ("infrastructure" if infra_kind and infra_kind
                                 not in ("", "real_failure") else "unknown")
    os_errors = failure_triage.extract_os_errors(raw)
    likely_cause, conf, reason = _cause_for(failure_class, infra_kind, os_errors)
    evidence.update({
        "failure_class": failure_class,
        "infra_kind": infra_kind,
        "likely_cause": likely_cause,
        "cause_confidence": conf,
        "cause_reason": reason,
        "os_errors": list(os_errors),
    })
    if not failure_class:
        unknowns.append(_unknown("failure_not_recognized",
                                 "No failure class matched the log text."))
    if not ft_class and not infra_kind:
        unknowns.append(_unknown("cause_unknown",
                                 "Infrastructure vs product cause could not be determined."))

    # Repro commands come only from the vetted registry; never from log text.
    requested_key = str(repro_key or "").strip()
    repro = failure_triage.repro_command(requested_key) if requested_key else ""
    if requested_key and not repro:
        unknowns.append(_unknown("repro_unavailable",
                                 "The supplied repro_key is not in the vetted registry; no command was emitted."))
    evidence["repro"] = repro
    evidence["repro_source"] = "registry" if repro else "none"

    # Failing identities (bounded and deterministic ordering).
    items = sorted(raw_ids.items(), key=lambda kv: (str(kv[0]),))
    total_failures = len(items)
    shown_failures = items[:limits["max_failures"]]
    caps.note("failures", len(shown_failures), total_failures)
    for idx, (key, ident) in enumerate(shown_failures, 1):
        block_raw = str(getattr(ident, "block", "") or "")
        signature = _scrub(getattr(ident, "signature", "") or "", 240)
        test_id = _scrub(getattr(ident, "test_id", "") or key, 300)
        ident_class = failure_class if failure_class in (
            "queue", "infrastructure") else (
            failure_triage.classify(_scrub(block_raw))
            or failure_class or "unknown")
        i_cause, i_conf, i_reason = _cause_for(ident_class, infra_kind, os_errors)
        raw_file = str(getattr(ident, "file", "") or "")
        raw_line = int(getattr(ident, "line", 0) or 0)
        raw_frames = list(getattr(ident, "frames", []) or [])
        frames_out: list[dict[str, Any]] = []
        frame_rel = ""
        frame_line = 0
        if root_path is not None:
            for fname, fline, func in raw_frames[:limits["max_frames"]]:
                fr, frel, _refusal = _safe_source_path(root_path, fname)
                if fr is None:
                    continue
                fl = int(fline or 0)
                fcid = citations.add("source_file", frel, max(1, fl), max(1, fl),
                                     note=f"frame {func}")
                frames_out.append({"path": frel, "line": fl,
                                   "function": _scrub(func, 120),
                                   "citation": fcid})
                if fl > 0:
                    frame_rel = frel
                    frame_line = fl
        if not raw_file and frame_rel:
            raw_file = frame_rel
        source_rec, source_rel = _failure_source(
            root_path, raw_file, raw_line, citations,
            limits["max_source_lines"], unknowns)
        if not source_rec["available"] and frames_out and not source_rel:
            # Fall back to the last project frame when the summary location is absent.
            if frame_rel:
                source_rec, source_rel = _failure_source(
                    root_path, frame_rel, frame_line or raw_line, citations,
                    limits["max_source_lines"], unknowns)
        failure_cid = citations.add(
            "log", disp_path, 1, log_line_count, sha256=log_sha,
            note=f"failure {idx}: {test_id}")
        if root_path is not None and source_rec["path"]:
            drilldown.append({
                "action": "read",
                "args": {"file": source_rec["path"],
                         "start": max(1, source_rec["line"]),
                         "end": max(1, source_rec["end_line"] or source_rec["line"])},
                "reason": f"inspect failure {idx} source location",
            })
        item_output = _scrub(block_raw or signature, _MAX_BLOCK_CHARS)
        evidence["failures"].append({
            "id": f"F{idx}",
            "node": test_id,
            "assertion": signature,
            "kind": str(getattr(ident, "kind", "failed") or "failed"),
            "failure_class": ident_class,
            "likely_cause": i_cause,
            "cause_confidence": i_conf,
            "cause_reason": i_reason,
            "source": source_rec,
            "frames": frames_out,
            "output": item_output,
            "citation": failure_cid,
        })

    # Log-embedded commands stay inert: we only report source citations and
    # never build a command string from log text.
    if failure_class in ("queue", "infrastructure") and likely_cause == "infrastructure":
        drilldown.append({
            "action": "failure_extraction",
            "args": {"fixture_id": str(fixture_id or ""),
                     "repro_key": requested_key},
            "reason": "compare failure class with the vetted fixture registry",
        })
    elif evidence["failures"]:
        first = evidence["failures"][0]
        drilldown.append({
            "action": "change_impact",
            "args": {"symbol": "", "file": first["source"].get("path", ""),
                     "root": str(root_path or "")},
            "reason": "trace callers around the failing assertion source",
        })

    facts_unresolved = (
        any(not f["source"]["available"] for f in evidence["failures"])
        and failure_class not in ("queue", "infrastructure"))
    if facts_unresolved or read_truncated or log_clipped \
            or total_failures > len(shown_failures):
        status = "partial"
    elif failure_class == "unknown":
        status = "partial" if evidence["failures"] or raw.strip() else "unknown"
    else:
        status = "ok"
    if failure_class == "queue":
        summary = (f"Queued/infrastructure failure ({infra_kind or 'queue'}): "
                   "the run never reached a machine; no product source blame.")
    elif evidence["failures"]:
        summary = (f"{failure_class}: {len(evidence['failures'])} failure(s) "
                   f"({len(shown_failures)}/{total_failures} shown); likely "
                   f"{likely_cause} cause ({conf}).")
    else:
        summary = (f"{failure_class or 'unclassified'} log: likely "
                   f"{likely_cause} cause ({conf}); no failing node extracted.")
    return _envelope("failure_extraction", root_path, status=status,
                     query=query, summary=summary, evidence=evidence,
                     citations=citations, unknowns=unknowns, caps=caps,
                     limits=limits, drilldown=drilldown, index=index)


# ------------------------------------------------------ completion evidence

def _get_field(obj: Any, names: tuple[str, ...], default: Any = None) -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _boolish(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "ok", "passed")
    return bool(value)


def _coerce_results(results: Any) -> list[Any]:
    """Normalize result dicts/objects for observe_edit + review diffs."""
    if results is None:
        return []
    if isinstance(results, (dict, str)) or hasattr(results, "file"):
        results = [results]
    out: list[Any] = []
    from .edits import Result
    for item in results:
        if isinstance(item, str):
            out.append(Result(True, item, "", "", "", "", ""))
            continue
        if isinstance(item, dict):
            rel = str(item.get("file") or item.get("rel") or "")
            before = str(item.get("before") or item.get("search") or "")
            after = str(item.get("after") or item.get("replace") or "")
            ok = _boolish(item.get("ok", True), True)
            sha = str(item.get("sha") or _sha256_text(before))
            out.append(Result(
                ok, rel, str(item.get("message") or ""),
                str(item.get("diff") or ""), before, after, sha,
                deleted=_boolish(item.get("deleted"), False),
                renames_from=tuple(item.get("renames_from") or ())))
            continue
        if hasattr(item, "file") and hasattr(item, "ok"):
            out.append(item)
            continue
        if hasattr(item, "rel"):  # FileDiff-like
            before = str(getattr(item, "before_text", "") or "")
            after = str(getattr(item, "after_text", "") or "")
            out.append(Result(
                True, str(item.rel), str(getattr(item, "message", "") or ""),
                "", before, after,
                str(getattr(item, "sha", "") or _sha256_text(before)),
                deleted=bool(getattr(item, "deleted", False))))
    return out


def _infer_check_files(root: Path, command: str, output: str,
                       idx: Any = None) -> tuple[list[str], bool]:
    """Infer source/test files a check covers from its command/output."""
    text = f"{command}\n{output}"
    tokens: list[str] = []
    for match in _PATH_TOKEN_RE.finditer(text):
        token = match.group(0).replace("\\", "/")
        while token.startswith("./"):
            token = token[2:]
        if token and token not in tokens:
            tokens.append(token)
    if not tokens:
        return [], False
    found: set[str] = set()
    modules_map: dict[tuple, list[str]] = {}
    if idx is not None:
        from . import testlinks
        modules_map, _tests_map = testlinks.build_maps(
            getattr(idx, "files", ()))
    for token in tokens[:40]:
        rel = ""
        if idx is not None:
            rel = idx.resolve_file(token) or ""
        if not rel:
            rp = _rel_path(root, token)
            if rp and (root / rp).is_file():
                rel = rp
        if not rel:
            continue
        from . import testlinks
        is_test, stem, fam = testlinks.classify(rel)
        found.add(rel)
        if idx is not None and is_test:
            try:
                found.update(idx.graph.imports.get(rel, set()))
            except Exception:
                pass
        if is_test and stem and fam:
            for mod in modules_map.get((stem, fam), []) or []:
                found.add(mod)
            # naming link when the maps were not built (no index): match
            # test_<stem>.<ext> against existing sibling modules.
            if not modules_map:
                for cand in (root / (stem + ".py"), root / "src" / (stem + ".py")):
                    if cand.is_file():
                        found.add(_rel_path(root, cand))
    return sorted(f for f in found if f), True


def _diff_entry_from_filediff(fd: Any, root: Path, citations: _Citations,
                              max_hunks: int, caps: _Caps) -> dict[str, Any]:
    rel = str(getattr(fd, "rel", "") or "")
    deleted = bool(getattr(fd, "deleted", False))
    hunks = list(getattr(fd, "hunks", []) or [])
    hunks_total = len(hunks)
    lines = []
    hunk_rows = []
    for h in hunks[:max_hunks]:
        a_start = int(getattr(h, "a_start", 0) or 0)
        b_start = int(getattr(h, "b_start", 0) or 0)
        added = int(getattr(h, "added", 0) or 0)
        removed = int(getattr(h, "removed", 0) or 0)
        clauses = list(getattr(h, "clauses", ()) or ())
        hunk_rows.append({"index": int(getattr(h, "index", 0) or 0),
                          "a_start": a_start, "b_start": b_start,
                          "added": added, "removed": removed,
                          "clauses": [str(c)[:40] for c in clauses[:8]]})
        lines.extend([a_start or 1, b_start or 1])
    caps.note(f"diffs[{rel}].hunks", min(hunks_total, max_hunks), hunks_total)
    start_line = min([x for x in lines if x > 0], default=1)
    end_line = start_line
    for h in hunks[:max_hunks]:
        end_line = max(end_line, int(getattr(h, "b_start", 0) or 0)
                       + int(getattr(h, "b_count", 0) or 0) - 1)
    end_line = max(start_line, end_line)
    # Landed/stale check: the previewed after-text must match the workspace.
    landed: bool | None = None
    stale = False
    path = root / rel
    if deleted:
        landed = not path.exists()
        stale = path.exists()
    else:
        after_text = getattr(fd, "after_text", None)
        if after_text is None:
            landed = None
        elif not path.is_file():
            landed, stale = False, True
        else:
            try:
                current, _style = fileio.read(path, errors="replace")
            except OSError:
                current = ""
            landed = current == str(after_text)
            stale = not landed
    cid = citations.add("diff", rel, start_line, end_line,
                        note=f"+{int(getattr(fd, 'added', 0) or 0)}"
                             f"/-{int(getattr(fd, 'removed', 0) or 0)}")
    return {
        "path": rel,
        "added": int(getattr(fd, "added", 0) or 0),
        "removed": int(getattr(fd, "removed", 0) or 0),
        "deleted": deleted,
        "clauses": [str(c)[:40] for c in (getattr(fd, "clauses", ()) or ())][:8],
        "hunks": hunk_rows,
        "landed": landed,
        "stale": stale,
        "citation": cid,
    }


def _diff_entry_from_dict(item: dict, root: Path, citations: _Citations,
                          max_hunks: int, caps: _Caps) -> dict[str, Any]:
    rel = str(item.get("path") or item.get("rel") or item.get("file") or "")
    rel = _rel_path(root, rel) or rel
    deleted = _boolish(item.get("deleted"), False)
    raw_hunks = list(item.get("hunks") or [])
    hunks_total = len(raw_hunks)
    hunk_rows = []
    for h in raw_hunks[:max_hunks]:
        if not isinstance(h, dict):
            continue
        hunk_rows.append({
            "index": int(h.get("index", len(hunk_rows)) or 0),
            "a_start": int(h.get("a_start", 0) or 0),
            "b_start": int(h.get("b_start", 0) or 0),
            "added": int(h.get("added", 0) or 0),
            "removed": int(h.get("removed", 0) or 0),
            "clauses": [str(c)[:40] for c in (h.get("clauses") or [])][:8],
        })
    caps.note(f"diffs[{rel}].hunks", len(hunk_rows), hunks_total)
    landed = item.get("landed")
    stale = _boolish(item.get("stale"), False)
    if landed is None and "after_text" in item:
        path = root / rel
        if deleted:
            landed = not path.exists()
            stale = path.exists()
        elif not path.is_file():
            landed, stale = False, True
        else:
            try:
                current, _ = fileio.read(path, errors="replace")
            except OSError:
                current = ""
            landed = current == str(item.get("after_text") or "")
            stale = not landed
    start_line = min([int(h.get("a_start", 0) or h.get("b_start", 0) or 1)
                      for h in hunk_rows] or [1])
    end_line = max([int(h.get("b_start", 0) or h.get("a_start", 0) or 1)
                    for h in hunk_rows] or [start_line])
    cid = citations.add("diff", rel, start_line, end_line,
                        note=f"+{int(item.get('added', 0) or 0)}"
                             f"/-{int(item.get('removed', 0) or 0)}")
    return {
        "path": rel,
        "added": int(item.get("added", 0) or 0),
        "removed": int(item.get("removed", 0) or 0),
        "deleted": deleted,
        "clauses": [str(c)[:40] for c in (item.get("clauses") or [])][:8],
        "hunks": hunk_rows,
        "landed": bool(landed) if landed is not None else None,
        "stale": bool(stale),
        "citation": cid,
    }


def completion_evidence(root, task: str = "", *, requirements: Any = None,
                        tracker: Any = None, results: Any = None,
                        diffs: Any = None, checks: Any = None,
                        changed: Any = None, index: Any = None,
                        workspace_revision: Any = None,
                        max_requirements: int = DEFAULT_LIMITS["max_requirements"],
                        max_diff_files: int = DEFAULT_LIMITS["max_diff_files"],
                        max_checks: int = DEFAULT_LIMITS["max_checks"],
                        max_obligations: int = DEFAULT_LIMITS["max_obligations"]
                        ) -> dict[str, Any]:
    """Completion evidence: requirement -> diff, check, unresolved obligation."""
    limits = _limits(max_requirements=max_requirements,
                     max_diff_files=max_diff_files,
                     max_checks=max_checks,
                     max_obligations=max_obligations)
    root = Path(root).expanduser().resolve()
    citations = _Citations(root, limits["max_citations"])
    caps = _Caps()
    unknowns: list[dict[str, str]] = []
    drilldown: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {
        "complete": False,
        "requirements": [],
        "diffs": [],
        "checks": [],
        "obligations": [],
        "stale_files": [],
    }
    from .verify import requirements as req_mod

    tracker_provided = tracker is not None
    task_text = str(task or "")
    if tracker is not None:
        tr = copy.deepcopy(tracker)
    else:
        if requirements is not None:
            if isinstance(requirements, str):
                raw_reqs = [requirements]
            else:
                raw_reqs = [str(r).strip() for r in requirements if str(r).strip()]
            task_text = "\n".join(f"- {r}" for r in raw_reqs)
        if not task_text.strip():
            unknowns.append(_unknown(
                "no_requirements",
                "No task or requirement list was supplied; completion cannot be assessed."))
            return _envelope("completion_evidence", root, status="unknown",
                             query={"task": task_text, "requirements": 0},
                             summary="Completion evidence unknown: no requirements.",
                             evidence=evidence, citations=citations,
                             unknowns=unknowns, caps=caps, limits=limits,
                             drilldown=drilldown, index=index)
        tr = req_mod.RequirementTracker(task_text,
                                        limit=limits["max_requirements"])
    if not getattr(tr, "items", None):
        unknowns.append(_unknown(
            "no_requirements",
            "The task produced no trackable requirements."))
        return _envelope("completion_evidence", root, status="unknown",
                         query={"task": task_text, "requirements": 0},
                         summary="Completion evidence unknown: no trackable requirements.",
                         evidence=evidence, citations=citations,
                         unknowns=unknowns, caps=caps, limits=limits,
                         drilldown=drilldown, index=index)

    result_list = _coerce_results(results)
    # Track edits before building review diffs so clause/hunk provenance is
    # attached from the tracker's own clause_map.
    edit_tracked = False
    if not tracker_provided and result_list:
        try:
            tr.observe_edit(result_list, workspace_revision=workspace_revision)
            edit_tracked = True
        except Exception:
            unknowns.append(_unknown("edit_tracking_failed",
                                     "Edit results could not be applied to the requirement tracker."))
    diff_list: list[Any] = []
    if diffs is not None:
        if isinstance(diffs, dict) or hasattr(diffs, "rel"):
            diff_list = [diffs]
        else:
            diff_list = list(diffs)
    from . import review as review_mod
    if not diff_list and result_list:
        try:
            diff_list = review_mod.diffs_from_results(
                result_list, root=root, clauses=tr.clause_map(),
                clause_texts=tr.clause_texts())
        except Exception:
            diff_list = []
            unknowns.append(_unknown("diff_build_failed",
                                     "Review diffs could not be built from the supplied edit results."))
    if not tracker_provided and not edit_tracked and diff_list:
        edits = []
        for d in diff_list:
            if isinstance(d, dict):
                rel = str(d.get("path") or d.get("rel") or d.get("file") or "")
                body = str(d.get("after_text") or "")
            else:
                rel = str(getattr(d, "rel", "") or "")
                body = str(getattr(d, "after_text", "") or "")
            if rel:
                edits.append({"file": rel, "search": "", "replace": body,
                              "ok": True})
        if edits:
            try:
                tr.observe_edit(edits, workspace_revision=workspace_revision)
            except Exception:
                unknowns.append(_unknown("edit_tracking_failed",
                                         "Diff paths could not be applied to the requirement tracker."))

    # --- diffs (bounded, with landed/stale verification) -----------------
    diff_total = len(diff_list)
    diff_entries: list[dict[str, Any]] = []
    for item in diff_list[:limits["max_diff_files"]]:
        if isinstance(item, dict):
            entry = _diff_entry_from_dict(
                item, root, citations, limits["max_hunks_per_file"], caps)
        else:
            entry = _diff_entry_from_filediff(
                item, root, citations, limits["max_hunks_per_file"], caps)
        if entry["path"]:
            diff_entries.append(entry)
    caps.note("diffs", len(diff_entries), diff_total)
    evidence["diffs"] = diff_entries
    stale_files = sorted({d["path"] for d in diff_entries if d["stale"]})
    evidence["stale_files"] = stale_files
    if stale_files:
        unknowns.append(_unknown(
            "stale_diff_source",
            "Diff preview does not match the current workspace for: "
            + ", ".join(stale_files[:6]) + "."))
    for d in diff_entries:
        if d["landed"] is False and not d["stale"]:
            unknowns.append(_unknown(
                "diff_not_landed",
                f"Diff for {d['path']} does not match the workspace bytes."))

    # --- checks -----------------------------------------------------------
    raw_checks: list[Any] = []
    if checks is not None:
        if isinstance(checks, (dict, str)) or hasattr(checks, "command") \
                or hasattr(checks, "cmd"):
            raw_checks = [checks]
        else:
            raw_checks = list(checks)
    check_total = len(raw_checks)
    check_rows: list[dict[str, Any]] = []
    # Load an index only when needed for file-link inference.
    idx = index
    if idx is None and raw_checks:
        try:
            from . import index as index_mod
            idx = index_mod.Index.load(root)
        except Exception:
            idx = None
    for pos, raw_check in enumerate(raw_checks[:limits["max_checks"]], 1):
        command = str(_get_field(raw_check, ("command", "cmd", "check_cmd"), "") or "")
        output = str(_get_field(
            raw_check,
            ("output", "runner_output", "stdout", "stderr", "log"), "") or "")
        if isinstance(_get_field(raw_check, ("stdout",), None), str) \
                and isinstance(_get_field(raw_check, ("stderr",), None), str):
            output = (str(_get_field(raw_check, ("stdout",), "") or "")
                      + "\n" + str(_get_field(raw_check, ("stderr",), "") or "")).strip()
        rc_raw = _get_field(raw_check, ("returncode", "exit_code", "rc"), None)
        try:
            rc = int(rc_raw) if rc_raw is not None else None
        except (TypeError, ValueError):
            rc = None
        ok_raw = _get_field(raw_check, ("ok", "passed", "success"), None)
        skipped = _boolish(_get_field(raw_check, ("skipped",), False))
        cancelled = _boolish(_get_field(raw_check, ("cancelled",), False))
        subset = _boolish(_get_field(raw_check, ("subset", "is_subset",
                                                 "false_green_subset"), False))
        baseline_failure = _boolish(_get_field(
            raw_check, ("baseline_failure", "tests_preexisting_only"), False))
        modified_tests = _boolish(_get_field(raw_check, ("modified_tests",), False))
        tests_infra = str(_get_field(raw_check, ("tests_infra",), "") or "")
        if ok_raw is not None:
            ok = _boolish(ok_raw)
        elif rc is not None:
            ok = rc == 0
        else:
            ok = False
        if skipped or cancelled or rc == 5:
            status = "skipped"
        elif req_mod._is_skipped_check_output(output, rc):
            status = "skipped"
        elif failure_triage.classify(_scrub(output)) in ("queue", "infrastructure"):
            status = "infrastructure"
        elif ok:
            status = "passed"
        elif tests_infra:
            status = "infrastructure"
        else:
            status = "failed"
        if rc is None:
            rc = 0 if status == "passed" else (None if status == "skipped" else 1)
        explicit_files = _get_field(
            raw_check, ("files", "covered_files", "covers"), None)
        files: list[str] = []
        inferred = False
        if explicit_files is not None:
            if isinstance(explicit_files, str):
                explicit_files = [explicit_files]
            for f in explicit_files or ():
                rel = _rel_path(root, f) or fileio.normalise_rel(str(f))
                if rel and rel not in files:
                    files.append(rel)
        elif _boolish(_get_field(raw_check, ("covers_all",), False)):
            files = sorted({
                f for req in tr.items if req.is_edit
                for f, _a, _b in req.edit_spans if f})
        else:
            files, inferred = _infer_check_files(root, command, output, idx)
        explicit_req_ids = _get_field(raw_check, ("requirement_ids", "requirements"), None)
        explicit_req_ids = ([str(x) for x in explicit_req_ids]
                            if isinstance(explicit_req_ids, (list, tuple)) else (
                                [str(explicit_req_ids)] if explicit_req_ids else []))
        linked: list[str] = []
        if explicit_req_ids:
            linked = [r.req_id for r in tr.items
                      if r.req_id in explicit_req_ids]
            if files == []:
                files = sorted({
                    f for req in tr.items if req.req_id in linked
                    for f, _a, _b in req.edit_spans if f})
        else:
            for req in tr.items:
                if req.kind == "constraint":
                    continue
                req_files = [f for f, _a, _b in req.edit_spans if f]
                if not req_files:
                    req_files = list(req.verified_files or [])
                if any(_same_file_path(f, cf) for f in req_files for cf in files):
                    linked.append(req.req_id)
        scrubbed_cmd = _scrub(command, 300)
        scrubbed_output, out_clipped = _bounded(_scrub(output),
                                                _MAX_CHECK_OUTPUT_CHARS)
        check_cid = citations.add(
            "check", "", 1, 1,
            sha256=_sha256_text(output[:_MAX_CHECK_HASH_CHARS]),
            note=scrubbed_cmd or f"check {pos}")
        applied = False
        if files and status != "skipped":
            try:
                kwargs: dict[str, Any] = {
                    "files": files,
                    "check_cmd": scrubbed_cmd,
                    "runner_output": output[:_MAX_CHECK_HASH_CHARS],
                    "returncode": rc,
                    "workspace_revision": workspace_revision,
                    "tests_ok": status == "passed",
                    "tests_preexisting_only": baseline_failure,
                    "tests_infra": tests_infra,
                    "modified_tests": modified_tests,
                    "subset": subset,
                    "cancelled": cancelled,
                }
                verdict = _get_field(raw_check, ("verdict",), None)
                if verdict is not None:
                    kwargs["verdict"] = verdict
                checks_hash = _get_field(
                    raw_check, ("expected_test_hashes",), None)
                if checks_hash:
                    kwargs["expected_test_hashes"] = checks_hash
                seal = _boolish(_get_field(raw_check, ("seal", "verified"), True), True)
                if seal:
                    tr.observe_verified(root=root, **kwargs)
                else:
                    tested_kwargs = {
                        k: v for k, v in kwargs.items()
                        if k not in ("tests_ok", "subset")}
                    tr.observe_tested(passed=status == "passed", root=root,
                                      **tested_kwargs)
                applied = True
            except Exception:
                unknowns.append(_unknown(
                    "check_apply_failed",
                    f"Check {pos} could not be applied to requirement tracking."))
        # Recompute linked requirement ids from what the tracker actually saw.
        row = {
            "id": f"K{pos}",
            "command": scrubbed_cmd,
            "kind": str(_get_field(raw_check, ("kind", "type"), "test") or "test")[:40],
            "status": status,
            "returncode": rc,
            "covered_files": files,
            "inferred_files": bool(inferred),
            "linked_requirements": linked,
            "used_for_completion": False,
            "reason": "",
            "output_sha256": _sha256_text(output[:_MAX_CHECK_HASH_CHARS]),
            "output_excerpt": scrubbed_output,
            "citation": check_cid,
        }
        if not files and status == "passed":
            row["reason"] = "passed check did not identify covered files; not used as completion evidence"
            unknowns.append(_unknown(
                "check_unmapped",
                f"Check {row['id']} passed but named no covered files; it cannot verify a requirement."))
        elif status == "passed" and not linked:
            row["reason"] = "green check does not cover any tracked requirement"
        elif status == "passed" and applied:
            covered_verified = [
                r for r in tr.items
                if r.req_id in linked and (r.verified or r.tested)
                and not r.blocked]
            row["used_for_completion"] = bool(covered_verified)
            row["reason"] = ("covers linked requirement(s)"
                             if covered_verified
                             else "check did not verify the linked requirement")
        elif status == "failed":
            row["reason"] = "failed check"
        elif status == "infrastructure":
            row["reason"] = "infrastructure failure; not product verdict"
        elif status == "skipped":
            row["reason"] = "skipped or empty check"
        if out_clipped:
            caps.note(f"checks[{row['id']}].output_excerpt",
                      len(scrubbed_output), len(_scrub(output)))
        check_rows.append(row)
    caps.note("checks", len(check_rows), check_total)
    evidence["checks"] = check_rows

    # --- requirement projections + unresolved obligations ----------------
    req_items = list(getattr(tr, "items", []) or [])
    req_total = len(req_items)
    for req in req_items[:limits["max_requirements"]]:
        req_id = req.req_id or f"R{len(evidence['requirements']) + 1}"
        req_files = sorted({
            fileio.normalise_rel(f)
            for f, _a, _b in (req.edit_spans + req.read_spans + req.anchors)
            if f})
        diff_refs = []
        edit_cids: list[str] = []
        for d in diff_entries:
            if d["path"] in req_files or any(
                    _same_file_path(d["path"], f) for f in req_files):
                diff_refs.append({"path": d["path"], "added": d["added"],
                                  "removed": d["removed"],
                                  "deleted": d["deleted"],
                                  "citation": d["citation"]})
                if d["citation"]:
                    edit_cids.append(d["citation"])
        if not edit_cids:
            for f in req_files:
                if (root / f).is_file():
                    cid = citations.add("requirement", f, 1, 1,
                                        note="requirement file")
                    if cid:
                        edit_cids.append(cid)
        req_checks = [k["id"] for k in check_rows
                      if req_id in k.get("linked_requirements", [])]
        unresolved: list[dict[str, str]] = []
        if req.kind != "constraint":
            if req.blocked:
                unresolved.append({
                    "code": f"blocked_{req.blocked_reason or 'check_failed'}",
                    "message": _scrub(
                        f"Verification blocked: {req.blocked_reason or 'check_failed'}",
                        200),
                })
            if not req.implemented and not req.final:
                unresolved.append({
                    "code": "not_implemented",
                    "message": "Requirement has no implementing edit evidence yet.",
                })
            elif req.is_edit and not req.verified:
                covering = any(
                    k["used_for_completion"] and req_id in k["linked_requirements"]
                    for k in check_rows)
                if not covering and not req_checks:
                    unresolved.append({
                        "code": "no_covering_check",
                        "message": "No passing check covers this requirement.",
                    })
                elif not req.verified:
                    unresolved.append({
                        "code": "not_verified",
                        "message": f"Requirement is {req.verification_status}, not verified.",
                    })
            stale_for_req = [d["path"] for d in diff_entries
                             if d["stale"] and (d["path"] in req_files
                                                or any(_same_file_path(d["path"], f)
                                                       for f in req_files))]
            for sf in stale_for_req:
                unresolved.append({
                    "code": "stale_diff_source",
                    "message": f"Diff preview for {sf} does not match the workspace.",
                })
        evidence["requirements"].append({
            "requirement_id": req_id,
            "text": _scrub(req.text, 400),
            "kind": req.kind,
            "state": req.state,
            "verification_status": req.verification_status,
            "implemented": bool(req.implemented),
            "tested": bool(req.tested),
            "verified": bool(req.verified),
            "blocked": bool(req.blocked),
            "blocked_reason": str(req.blocked_reason or "")[:80],
            "check_cmd": _scrub(req.check_cmd, 300),
            "evidence_sha": str(req.evidence_sha or "")[:64],
            "workspace_revision": copy.deepcopy(req.workspace_revision),
            "files": req_files,
            "diff": diff_refs,
            "edit_citations": edit_cids,
            "checks": req_checks,
            "unresolved": unresolved,
        })
        if unresolved and len(drilldown) < limits["max_drilldown"]:
            drilldown.append({
                "action": "completion_evidence",
                "args": {"requirement_id": req_id, "root": str(root)},
                "reason": unresolved[0]["code"],
            })
    caps.note("requirements", len(evidence["requirements"]), req_total)

    obs_total = 0
    obs_out: list[dict[str, Any]] = []
    try:
        raw_obs = list(tr.outstanding_obligations() or [])
    except Exception:
        raw_obs = []
    obs_total = len(raw_obs)
    req_by_id = {r.req_id: r for r in req_items if r.req_id}
    for ob in raw_obs[:limits["max_obligations"]]:
        row = dict(ob)
        row["why_open"] = str(row.get("blocked_reason") or row.get("state")
                              or "open")
        if row.get("source") == "current_task":
            rid = str(row.get("requirement_id") or "")
            req = req_by_id.get(rid)
            if req is not None:
                row["why_open"] = str(req.blocked_reason or req.verification_status
                                      or req.state)
        obs_out.append(row)
    caps.note("obligations", len(obs_out), obs_total)
    evidence["obligations"] = obs_out

    # --- completion verdict ----------------------------------------------
    non_constraint = [r for r in req_items if r.kind != "constraint"]
    edit_reqs = [r for r in non_constraint if r.is_edit]
    missing_check = [r.req_id or r.text for r in edit_reqs
                     if r.verified and not r.check_cmd]
    if missing_check:
        unknowns.append(_unknown(
            "missing_check_evidence",
            "Verified edit requirement(s) carry no check command: "
            + ", ".join(missing_check[:6]) + "."))
    all_met = False
    try:
        all_met = bool(tr.all_requirements_met())
    except Exception:
        all_met = False
    complete = (bool(non_constraint) and all_met and not obs_out
                and not stale_files and not missing_check)
    evidence["complete"] = bool(complete)
    if complete:
        status = "ok"
    elif not non_constraint:
        status = "unknown"
    else:
        status = "partial"
    verified_n = sum(1 for r in evidence["requirements"]
                     if r["verified"] and r["kind"] != "constraint")
    subject_n = sum(1 for r in evidence["requirements"]
                    if r["kind"] != "constraint")
    summary = (f"Completion evidence: {verified_n}/{subject_n} requirement(s) "
               f"verified, {len(obs_out)} open obligation(s), "
               f"{len(check_rows)} check(s), complete={str(complete).lower()}.")
    query = {
        "task": _scrub(task_text, 400),
        "requirement_count": req_total,
        "result_count": len(result_list),
        "diff_count": len(diff_entries),
        "check_count": len(check_rows),
        "tracker_supplied": bool(tracker_provided),
        "changed": [str(c)[:200] for c in (changed or [])][:20]
        if changed else [],
    }
    return _envelope("completion_evidence", root, status=status,
                     query=query, summary=summary, evidence=evidence,
                     citations=citations, unknowns=unknowns, caps=caps,
                     limits=limits, drilldown=drilldown, index=idx)


def _same_file_path(a: str, b: str) -> bool:
    return _same_path(a, b)


# ------------------------------------------------------------- frozen schema

EVIDENCE_COMMON_FIELDS = (
    "schema", "schema_version", "kind", "version", "status", "query",
    "summary", "evidence", "citations", "unknowns", "truncated", "limits",
    "drilldown",
)

EVIDENCE_FIELDS = {
    "change_impact": (
        "target", "definitions", "callers", "importers", "affected_files",
        "affected_tests", "lsp", "stale"),
    "failure_extraction": (
        "failure_class", "infra_kind", "likely_cause", "cause_confidence",
        "cause_reason", "os_errors", "repro", "repro_source", "log",
        "failures"),
    "completion_evidence": (
        "complete", "requirements", "diffs", "checks", "obligations",
        "stale_files"),
}

STATUSES = ("ok", "partial", "unknown")
FAILURE_CLASSES = ("", "queue", "infrastructure", "genuine_assertion", "unknown")
LIKELY_CAUSES = ("infrastructure", "product", "unknown")
CONFIDENCES = ("high", "medium", "low")

# JSON-Schema-like descriptions of the frozen envelope.  Kept data-only so
# 04b recipes/tools and tests can depend on the exact field contract.
_CITATION_SCHEMA = {
    "type": "object",
    "required": ["id", "source", "path", "start_line", "end_line", "sha256",
                 "note"],
    "properties": {
        "id": {"type": "string"},
        "source": {"type": "string"},
        "path": {"type": "string"},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
        "sha256": {"type": "string"},
        "note": {"type": "string"},
    },
}
_UNKNOWN_SCHEMA = {
    "type": "object",
    "required": ["code", "message"],
    "properties": {"code": {"type": "string"},
                   "message": {"type": "string"}},
}
_TRUNCATED_SCHEMA = {
    "type": "object",
    "required": ["any", "sections"],
    "properties": {
        "any": {"type": "boolean"},
        "sections": {"type": "array", "items": {
            "type": "object",
            "required": ["section", "shown", "total"],
            "properties": {"section": {"type": "string"},
                           "shown": {"type": "integer"},
                           "total": {"type": "integer"}},
        }},
    },
}
_OUTPUT_SCHEMA_PROPS = {
    "schema": {"const": EVIDENCE_SCHEMA},
    "schema_version": {"const": SCHEMA_VERSION},
    "kind": {"enum": list(KINDS)},
    "version": {"type": "object", "required": [
        "pedacito", "source_revision", "index_generation", "schema",
        "schema_version", "failure_fixture_schema"]},
    "status": {"enum": list(STATUSES)},
    "query": {"type": "object"},
    "summary": {"type": "string", "maxLength": _MAX_SUMMARY_CHARS},
    "evidence": {"type": "object"},
    "citations": {"type": "array", "items": _CITATION_SCHEMA},
    "unknowns": {"type": "array", "items": _UNKNOWN_SCHEMA},
    "truncated": _TRUNCATED_SCHEMA,
    "limits": {"type": "object"},
    "drilldown": {"type": "array", "items": {
        "type": "object",
        "required": ["action", "args", "reason"],
        "properties": {"action": {"type": "string"},
                       "args": {"type": "object"},
                       "reason": {"type": "string"}},
    }},
}
OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    kind: {
        "$id": f"{EVIDENCE_SCHEMA}/{kind}",
        "title": f"{EVIDENCE_SCHEMA} {kind}",
        "type": "object",
        "required": list(EVIDENCE_COMMON_FIELDS),
        "properties": {
            **_OUTPUT_SCHEMA_PROPS,
            "kind": {"const": kind},
            "evidence": {
                "type": "object",
                "required": list(fields),
                "properties": {f: {} for f in fields},
            },
        },
    }
    for kind, fields in EVIDENCE_FIELDS.items()
}


def get_schema(kind: str | None = None) -> dict[str, Any]:
    """Deep copy of the frozen output schema for `kind` (or all kinds)."""
    if kind is None:
        return copy.deepcopy(OUTPUT_SCHEMAS)
    if kind not in OUTPUT_SCHEMAS:
        raise ValueError(f"unknown evidence kind: {kind!r}")
    return copy.deepcopy(OUTPUT_SCHEMAS[kind])


def validate_output(payload: Any) -> list[str]:
    """Return schema problems for one evidence payload ([] when valid)."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["payload is not an object"]
    for key in EVIDENCE_COMMON_FIELDS:
        if key not in payload:
            errors.append(f"missing field: {key}")
    if payload.get("schema") != EVIDENCE_SCHEMA:
        errors.append(f"schema must be {EVIDENCE_SCHEMA!r}")
    if payload.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    kind = payload.get("kind")
    if kind not in KINDS:
        errors.append(f"unknown kind: {kind!r}")
        return errors
    schema = OUTPUT_SCHEMAS[kind]
    for key in schema["required"]:
        if key not in payload:
            errors.append(f"missing field: {key}")
    if payload.get("status") not in STATUSES:
        errors.append(f"invalid status: {payload.get('status')!r}")
    ev = payload.get("evidence")
    if not isinstance(ev, dict):
        errors.append("evidence must be an object")
    else:
        for key in EVIDENCE_FIELDS[kind]:
            if key not in ev:
                errors.append(f"missing evidence field: {key}")
    for key in ("citations", "unknowns", "drilldown"):
        if not isinstance(payload.get(key), list):
            errors.append(f"{key} must be a list")
    trunc = payload.get("truncated")
    if not isinstance(trunc, dict) or "any" not in trunc \
            or "sections" not in trunc:
        errors.append("truncated must contain any + sections")
    if not isinstance(payload.get("limits"), dict):
        errors.append("limits must be an object")
    if not isinstance(payload.get("version"), dict):
        errors.append("version must be an object")
    return errors


# Short aliases for callers/recipes that name the capability.
impact = change_impact
failure = failure_extraction
completion = completion_evidence

__all__ = [
    "EVIDENCE_SCHEMA",
    "SCHEMA_VERSION",
    "KINDS",
    "FIXTURE_SCHEMA",
    "HARD_CAPS",
    "DEFAULT_LIMITS",
    "EVIDENCE_COMMON_FIELDS",
    "EVIDENCE_FIELDS",
    "STATUSES",
    "FAILURE_CLASSES",
    "LIKELY_CAUSES",
    "CONFIDENCES",
    "OUTPUT_SCHEMAS",
    "change_impact",
    "failure_extraction",
    "completion_evidence",
    "impact",
    "failure",
    "completion",
    "get_schema",
    "validate_output",
]
