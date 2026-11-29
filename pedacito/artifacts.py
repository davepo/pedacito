"""Interactive review artifacts: self-contained SVG/HTML panels for review.

    from pedacito import artifacts, review
    art = artifacts.build_diff_heatmap(diffs, session_id=sid)
    artifacts.save_artifact(root, art)
    artifacts.list_artifacts(root)

Every artifact is deterministic and offline: the built-in generators make no
LLM call and no network request. `sanitize_artifact` is the only way a body
enters the system. It drops external `<script src>`, `<link>` and embed tags,
blanks remote `http(s)://` subresources, runs `export.scrub` (redaction plus
the secret scanner) and caps the body at 512 KB. Stored artifacts live under
`.pedacito/artifacts/<id>.json`, newest 30 kept. The GUI serves them with the
opaque-origin preview CSP, and `pdc export --include-artifacts` embeds them
under the strict export CSP.
"""

from __future__ import annotations

import html
import json
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from . import export, fileio, review, security

ARTIFACT_KINDS = ("diagram", "diff_heatmap", "coverage", "html")
CONTENT_TYPES = ("image/svg+xml", "text/html")
MAX_BODY_BYTES = 512 * 1024
KEEP = 30
SCHEMA = "pedacito.review-artifact/1"
ARTIFACTS_DIRNAME = Path(".pedacito") / "artifacts"
MAX_TITLE_CHARS = 200
MAX_ID_CHARS = 128
_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)})
_TRUNCATED = "\n<!-- truncated to 512 KB -->\n"
_MAX_ROWS = 400
_MAX_HUNKS_PER_FILE = 8


@dataclass(frozen=True)
class ReviewArtifact:
    artifact_id: str
    kind: str
    title: str
    content_type: str
    body: str
    created_at: float
    session_id: str = ""


def validate_artifact_id(artifact_id) -> str:
    """The id itself, or ValueError. Rejects traversal and Windows device names."""
    text = str(artifact_id or "")
    if not text or len(text) > MAX_ID_CHARS or not _ID_RE.fullmatch(text):
        raise ValueError(f"invalid artifact id: {text[:40]!r}")
    if text.startswith(".") or text.endswith(".") or ".." in text:
        raise ValueError(f"invalid artifact id: {text[:40]!r}")
    if text.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        raise ValueError(f"artifact id names a reserved device: {text[:40]!r}")
    return text


def new_artifact_id(kind: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    return f"{kind}-{stamp}-{secrets.token_hex(3)}"


_SCRIPT_SRC_RE = re.compile(
    r"<script\b[^>]*\bsrc\s*=[^>]*>(?:.*?</script\s*>)?", re.I | re.S)
_LINK_RE = re.compile(r"<link\b[^>]*>", re.I | re.S)
_EMBED_RE = re.compile(
    r"<(iframe|object|embed|frame|frameset|base|meta)\b[^>]*>(?:.*?</\1\s*>)?",
    re.I | re.S)
_IMPORT_RE = re.compile(r"@import\b[^;]*;", re.I)
_CSS_URL_RE = re.compile(r"url\(\s*[\"']?\s*(?:https?:|//)[^)]*\)", re.I)

# External http(s)/protocol-relative attribute values, QUOTED or UNQUOTED
# (group 2 is the quote character, or None for an unquoted value). A bare
# `<img src=http://tracker/x>` must be blanked exactly like `src="..."`.
_SUBRESOURCE_ATTR_RE = re.compile(
    r"(\b(?:src|xlink:src|poster|srcset|data|background|action|formaction)"
    r"\s*=\s*)"
    r"(?:"
    r"([\"'])\s*(?:https?:|//|ftp:|wss?:)[^\"']*\2"
    r"|\s*(?:https?:|//|ftp:|wss?:)[^\s\"'<>]+"
    r")", re.I)
_SVG_HREF_RE = re.compile(
    r"(<(?:use|image|feimage)\b[^>]*?\b(?:xlink:)?href\s*=\s*)"
    r"(?:"
    r"([\"'])\s*(?:https?:|//)[^\"']*\2"
    r"|\s*(?:https?:|//)[^\s\"'<>]+"
    r")", re.I)


def _blank_external(match) -> str:
    """Replacement for the subresource regexes: keep the attribute prefix and
    blank the value, preserving quotes when the original was quoted."""
    quote = match.group(2)
    if quote:
        return f"{match.group(1)}{quote}{quote}"
    return match.group(1)


def _strip_external(text: str) -> str:
    text = _SCRIPT_SRC_RE.sub("", text)
    text = _LINK_RE.sub("", text)
    text = _EMBED_RE.sub("", text)
    text = _IMPORT_RE.sub("", text)
    text = _CSS_URL_RE.sub("url()", text)
    text = _SUBRESOURCE_ATTR_RE.sub(_blank_external, text)
    text = _SVG_HREF_RE.sub(_blank_external, text)
    return text


def _cap(body: str) -> str:
    data = body.encode("utf-8")
    if len(data) <= MAX_BODY_BYTES:
        return body
    room = MAX_BODY_BYTES - len(_TRUNCATED.encode("utf-8"))
    cut = data[:room].decode("utf-8", errors="ignore")
    end = cut.rfind(">")
    if end > 0:
        cut = cut[:end + 1]
    return cut + _TRUNCATED


def _clean_title(title) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(title or "")).strip()
    return export.scrub(text)[:MAX_TITLE_CHARS]


def _content_type_for(body: str) -> str:
    head = body.lstrip()[:400].lower()
    if head.startswith("<svg") or (head.startswith("<?xml") and "<svg" in head):
        return "image/svg+xml"
    return "text/html"


def sanitize_artifact(kind: str, title, raw_body, *, session_id: str = "",
                      artifact_id: str | None = None,
                      content_type: str | None = None,
                      created_at: float | None = None) -> ReviewArtifact:
    """Clean a candidate body into a storable artifact, or raise ValueError."""
    if kind not in ARTIFACT_KINDS:
        raise ValueError(f"unknown artifact kind: {kind!r}")
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise ValueError("artifact body is empty")
    body = _cap(export.scrub(_strip_external(raw_body)))
    if content_type is None:
        content_type = _content_type_for(body)
    if content_type not in CONTENT_TYPES:
        raise ValueError(f"unsupported artifact content type: {content_type!r}")
    aid = validate_artifact_id(artifact_id) if artifact_id else new_artifact_id(kind)
    return ReviewArtifact(
        artifact_id=aid, kind=kind, title=_clean_title(title or kind),
        content_type=content_type, body=body,
        created_at=float(created_at if created_at is not None else time.time()),
        session_id=export.scrub(str(session_id or ""))[:MAX_ID_CHARS])


_DIFF_ROW_H = 22
_BAR_W = 460
_LABEL_W = 360


def _svg_doc(title: str, rows_svg: list[str], height: int, width: int) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
        f'height="{height}" viewBox="0 0 {width} {height}" '
        'font-family="system-ui, sans-serif" font-size="13">'
        f"<title>{html.escape(title)}</title>"
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>'
        + "".join(rows_svg) + "</svg>\n")


def build_diff_heatmap(diffs: list, *, session_id: str = "") -> ReviewArtifact:
    """Self-contained SVG bars: added (green) and removed (red) lines per file,
    with one indented row per hunk. Zero LLM calls, zero network."""
    stats = review.diff_stats(list(diffs or []))
    rows: list[tuple[str, int, int, int]] = []
    for item in stats:
        if len(rows) >= _MAX_ROWS:
            break
        label = item["rel"] + (" (deleted)" if item["deleted"] else "")
        rows.append((label, item["added"], item["removed"], 0))
        for hunk in item["hunks"][:_MAX_HUNKS_PER_FILE]:
            if len(rows) >= _MAX_ROWS:
                break
            rows.append((f"@ line {hunk['a_start']}", hunk["added"],
                         hunk["removed"], 1))
    omitted = sum(len(item["hunks"]) for item in stats) + len(stats) - len(rows)
    top = max([a + r for _l, a, r, depth in rows if depth == 0] or [1]) or 1
    width = _LABEL_W + _BAR_W + 40
    height = 44 + _DIFF_ROW_H * max(len(rows), 1) + (24 if omitted > 0 else 0)
    svg: list[str] = [
        f'<text x="12" y="24" font-weight="bold">Diff heatmap: '
        f"{len(stats)} file(s)</text>"]
    if not rows:
        svg.append('<text x="12" y="52" fill="#666">No changes.</text>')
    for index, (label, added, removed, depth) in enumerate(rows):
        y = 44 + index * _DIFF_ROW_H
        x = 12 + depth * 18
        svg.append(f'<text x="{x}" y="{y + 15}" fill="#222">'
                   f"{html.escape(label[:120])}</text>")
        scale = _BAR_W / top
        bar_x = _LABEL_W
        if added:
            w = max(2, round(added * scale))
            svg.append(f'<rect x="{bar_x}" y="{y + 3}" width="{w}" height="14" '
                       'fill="#2e7d32"/>')
            bar_x += w
        if removed:
            w = max(2, round(removed * scale))
            svg.append(f'<rect x="{bar_x}" y="{y + 3}" width="{w}" height="14" '
                       'fill="#c62828"/>')
            bar_x += w
        svg.append(f'<text x="{bar_x + 6}" y="{y + 15}" fill="#444">'
                   f"+{added} \u2212{removed}</text>")
    if omitted > 0:
        y = 44 + len(rows) * _DIFF_ROW_H + 16
        svg.append(f'<text x="12" y="{y}" fill="#666">'
                   f"{omitted} more row(s) not shown.</text>")
    body = _svg_doc("Diff heatmap", svg, height, width)
    return sanitize_artifact("diff_heatmap", "Diff heatmap", body,
                             session_id=session_id,
                             content_type="image/svg+xml")


def _coverage_items(data: dict) -> list[tuple[str, int, int]]:
    if not isinstance(data, dict):
        raise ValueError("coverage data must be a mapping")
    raw: list[tuple[str, object]] = []
    modules = data.get("modules")
    if isinstance(modules, list):
        for entry in modules:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise ValueError("each coverage module needs a string 'name'")
            raw.append((entry["name"], entry))
    files = data.get("files")
    if isinstance(files, dict):
        raw.extend((str(name), value) for name, value in files.items())
    if not raw:
        raise ValueError("coverage data has no 'modules' or 'files'")
    out: list[tuple[str, int, int]] = []
    for name, value in raw:
        out.append((name, *_coverage_pair(name, value)))
    out.sort(key=lambda item: item[0])
    return out[:_MAX_ROWS]


def _coverage_pair(name: str, value) -> tuple[int, int]:
    def whole(number) -> int:
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise ValueError(f"coverage value for {name!r} is not numeric")
        return int(number)

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        pct = whole(value)
        if not 0 <= pct <= 100:
            raise ValueError(f"coverage percent for {name!r} is out of range")
        return pct, 100
    if isinstance(value, dict):
        if "covered" in value and "total" in value:
            covered, total = whole(value["covered"]), whole(value["total"])
            if covered < 0 or total < 0 or covered > total:
                raise ValueError(f"covered/total for {name!r} is inconsistent")
            return covered, total
        if "percent" in value:
            pct = whole(value["percent"])
            if not 0 <= pct <= 100:
                raise ValueError(f"coverage percent for {name!r} is out of range")
            return pct, 100
    raise ValueError(f"coverage entry for {name!r} needs covered/total or percent")


def _cov_color(pct: float) -> str:
    if pct >= 80:
        return "#2e7d32"
    if pct >= 50:
        return "#f9a825"
    return "#c62828"


def build_coverage_visual(coverage_data: dict, *, session_id: str = "") -> ReviewArtifact:
    """Self-contained SVG coverage bars per module, from `modules` (name plus
    covered/total or percent) and/or `files` (name -> same). Zero network."""
    items = _coverage_items(coverage_data)
    total_c = sum(c for _n, c, _t in items)
    total_t = sum(t for _n, _c, t in items)
    overall = round(100 * total_c / total_t, 1) if total_t else 0.0
    width = _LABEL_W + _BAR_W + 150
    height = 52 + _DIFF_ROW_H * max(len(items), 1)
    svg: list[str] = [
        f'<text x="12" y="24" font-weight="bold">Coverage: {overall}% '
        f"overall ({len(items)} module(s))</text>"]
    if not items:
        svg.append('<text x="12" y="52" fill="#666">No modules.</text>')
    for index, (name, covered, total) in enumerate(items):
        y = 44 + index * _DIFF_ROW_H
        pct = round(100 * covered / total, 1) if total else 0.0
        fill = max(0, min(_BAR_W, round(_BAR_W * pct / 100)))
        svg.append(f'<text x="12" y="{y + 15}" fill="#222">'
                   f"{html.escape(name[:80])}</text>")
        svg.append(f'<rect x="{_LABEL_W}" y="{y + 3}" width="{_BAR_W}" '
                   'height="14" fill="#e0e0e0"/>')
        svg.append(f'<rect x="{_LABEL_W}" y="{y + 3}" width="{fill}" height="14" '
                   f'fill="{_cov_color(pct)}"/>')
        svg.append(f'<text x="{_LABEL_W + _BAR_W + 8}" y="{y + 15}" fill="#444">'
                   f"{covered}/{total} ({pct}%)</text>")
    body = _svg_doc("Coverage", svg, height, width)
    return sanitize_artifact("coverage", "Coverage", body, session_id=session_id,
                             content_type="image/svg+xml")


def _artifact_path(root, artifact_id: str) -> Path:
    aid = validate_artifact_id(artifact_id)
    return security.resolve_safe_path(Path(root), ARTIFACTS_DIRNAME / f"{aid}.json")


def save_artifact(root, artifact: ReviewArtifact) -> Path:
    """Persist one artifact atomically, redacted again, then prune to KEEP."""
    if artifact.kind not in ARTIFACT_KINDS:
        raise ValueError(f"unknown artifact kind: {artifact.kind!r}")
    if artifact.content_type not in CONTENT_TYPES:
        raise ValueError(f"unsupported artifact content type: {artifact.content_type!r}")
    target = _artifact_path(root, artifact.artifact_id)
    base = Path(root).expanduser().resolve()
    rel = target.relative_to(base).as_posix()
    allowed, reason = security.check_sensitive_write(base, rel, action="write")
    if not allowed:
        raise ValueError(reason)
    payload = {
        "schema": SCHEMA,
        "artifact_id": artifact.artifact_id,
        "kind": artifact.kind,
        "title": _clean_title(artifact.title),
        "content_type": artifact.content_type,
        "body": _cap(export.scrub(_strip_external(artifact.body))),
        "created_at": float(artifact.created_at),
        "session_id": export.scrub(str(artifact.session_id or ""))[:MAX_ID_CHARS],
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    fileio.write_bytes(target, json.dumps(payload, indent=2, sort_keys=True,
                                          ensure_ascii=False).encode("utf-8"))
    for stale in list_artifacts(root)[KEEP:]:
        try:
            _artifact_path(root, stale.artifact_id).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
    return target


def _read(path: Path) -> ReviewArtifact | None:
    try:
        if path.is_symlink() or security.is_junction_or_reparse(path) \
                or not path.is_file():
            return None
        with path.open("rb") as handle:
            raw = handle.read(MAX_BODY_BYTES * 2 + 4096)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None
    try:
        aid = validate_artifact_id(data.get("artifact_id"))
    except ValueError:
        return None
    if aid != path.stem or data.get("kind") not in ARTIFACT_KINDS \
            or data.get("content_type") not in CONTENT_TYPES \
            or not isinstance(data.get("body"), str):
        return None
    created = data.get("created_at")
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        return None
    return ReviewArtifact(
        artifact_id=aid, kind=data["kind"],
        title=str(data.get("title") or ""),
        content_type=data["content_type"], body=data["body"],
        created_at=float(created),
        session_id=str(data.get("session_id") or ""))


def list_artifacts(root) -> list[ReviewArtifact]:
    """Stored artifacts, newest first. Unreadable or foreign files are skipped."""
    try:
        directory = security.resolve_safe_path(Path(root), ARTIFACTS_DIRNAME)
    except (security.SecurityError, OSError, ValueError):
        return []
    if not directory.is_dir():
        return []
    found = [item for item in (_read(p) for p in directory.glob("*.json"))
             if item is not None]
    found.sort(key=lambda a: (a.created_at, a.artifact_id), reverse=True)
    return found


def load_artifact(root, artifact_id) -> ReviewArtifact | None:
    try:
        path = _artifact_path(root, artifact_id)
    except (ValueError, security.SecurityError):
        return None
    return _read(path)


def summary(artifact: ReviewArtifact) -> dict:
    """The list-endpoint shape: everything except the body."""
    return {
        "artifact_id": artifact.artifact_id,
        "kind": artifact.kind,
        "title": artifact.title,
        "content_type": artifact.content_type,
        "created_at": artifact.created_at,
        "session_id": artifact.session_id,
        "bytes": len(artifact.body.encode("utf-8")),
    }


__all__ = [
    "ARTIFACT_KINDS", "CONTENT_TYPES", "KEEP", "MAX_BODY_BYTES", "ReviewArtifact",
    "build_coverage_visual", "build_diff_heatmap", "list_artifacts",
    "load_artifact", "new_artifact_id", "sanitize_artifact", "save_artifact",
    "summary", "validate_artifact_id",
]
