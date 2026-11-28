"""Redacted session export: one session log as Markdown, JSON or HTML.

    from . import export
    text, meta = export.export_session(root, "last", fmt="html", out_path=None)

Every string that leaves this module passes `scrub()`: `safety.redact`, then
`security.scan_text_for_secrets`; any residual finding is masked and re-checked,
and a text that still holds a match after the masking passes is replaced
whole. HTML output is self-contained (inline CSS, no scripts, no external
resources) and escapes all user and model text. A written file goes through the
project containment and sensitive-write gates.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from . import safety, security, sessions

FORMATS = ("html", "md", "json")
SCHEMA = "pedacito.session-export/1"
_MAX_PASSES = 3


class ExportError(Exception):
    """A refused or impossible export; the message is safe to show."""


def scrub(text: str, stats: dict | None = None) -> str:
    """`text` with secret-looking values masked. `stats`, when given, collects
    `redacted` (a pattern changed the text) and `masked` (a scanner finding)."""
    if not text:
        return text or ""
    out = safety.redact(text)
    if stats is not None and out != text:
        stats["redacted"] = stats.get("redacted", 0) + 1
    for _ in range(_MAX_PASSES):
        findings = security.scan_text_for_secrets(out, "<export>")
        if not findings:
            return out
        if stats is not None:
            stats["masked"] = stats.get("masked", 0) + len(findings)
        for finding in findings:
            if finding.secret:
                out = out.replace(finding.secret, safety._REDACTED)
    if security.scan_text_for_secrets(out, "<export>"):
        return safety._REDACTED
    return out


def _scrubbed(value: Any, stats: dict) -> Any:
    if isinstance(value, str):
        return scrub(value, stats)
    if isinstance(value, list):
        return [_scrubbed(v, stats) for v in value]
    if isinstance(value, dict):
        return {k: _scrubbed(v, stats) for k, v in value.items()}
    return value


_CSS = """
body { font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 52rem;
       padding: 0 1rem; color: #1d1f21; background: #fff; line-height: 1.5; }
h1 { font-size: 1.4rem; margin-bottom: 0.2rem; }
h2 { font-size: 1.05rem; border-bottom: 1px solid #ddd; padding-bottom: 0.2rem; }
.meta { color: #666; font-size: 0.9rem; }
pre { background: #f6f8fa; padding: 0.8rem; overflow-x: auto; white-space: pre-wrap;
      word-break: break-word; border-radius: 4px; }
code { font-family: ui-monospace, monospace; font-size: 0.9em; }
li { margin: 0.2rem 0; }
.muted { color: #888; }
.tag { display: inline-block; padding: 0 0.4rem; border-radius: 3px; font-size: 0.8rem;
       background: #e6e6e6; }
.tag.applied { background: #d4f5dc; }
.tag.failed { background: #f9d6d5; }
"""


def _html(doc: dict) -> str:
    e = html.escape

    def items(values: list[str]) -> str:
        return "".join(f"<li>{e(v)}</li>" for v in values) \
            or '<li class="muted">none</li>'

    edits = "".join(
        f'<li><span class="tag {e(ed["status"].lower())}">{e(ed["status"])}</span> '
        f'<code>{e(ed["file"])}</code>'
        + (f": {e(ed['message'])}" if ed["message"] else "") + "</li>"
        for ed in doc["edits"]) or '<li class="muted">none</li>'
    title = e(doc["task"] or doc["session"])
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<meta http-equiv=\"Content-Security-Policy\" "
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">\n"
        "<meta name=\"referrer\" content=\"no-referrer\">\n"
        f"<title>{title}</title>\n<style>{_CSS}</style>\n</head>\n<body>\n"
        f"<h1>{title}</h1>\n"
        f"<p class=\"meta\">Session <code>{e(doc['session'])}</code> &middot; "
        f"exported by pedacito (redacted)</p>\n"
        f"<h2>Lookups</h2>\n<ul>{items(doc['lookups'])}</ul>\n"
        f"<h2>Response</h2>\n<pre>{e(doc['response'] or '(empty)')}</pre>\n"
        f"<h2>Edits</h2>\n<ul>{edits}</ul>\n"
        "</body>\n</html>\n"
    )


def _write(root, out_path: Path) -> tuple[Path, str]:
    base = Path(root).expanduser() if root is not None else Path.cwd()
    try:
        target = security.resolve_safe_path(base, out_path)
    except security.SecurityError as exc:
        raise ExportError(str(exc)) from exc
    rel = target.relative_to(base.expanduser().resolve()).as_posix()
    reason = safety.is_protected(rel, None, write=True)
    if reason:
        raise ExportError(reason)
    allowed, message = security.check_sensitive_write(base, rel, action="write")
    if not allowed:
        raise ExportError(message)
    return target, rel


def export_session(root, session_ref: str = "last", *, fmt: str = "md",
                   out_path: Path | None = None) -> tuple[str, dict]:
    """Render one session log, redacted, in `fmt`. Returns the rendered text
    and metadata. With `out_path` the text is also written inside the project
    (relative paths resolve against `root`, or the working directory when root
    is None)."""
    if fmt not in FORMATS:
        raise ExportError(f"unknown format {fmt!r} (use html, md or json)")
    log = sessions.resolve_ref(root, session_ref)
    if log is None:
        raise ExportError(f"no session named {session_ref!r}")
    try:
        raw = sessions._read_text(log)
    except OSError as exc:
        raise ExportError(f"could not read {log.name}: {exc}") from exc

    stats: dict[str, int] = {}
    if fmt == "md":
        body = scrub(raw, stats)
    else:
        parts = sessions.parse(raw)
        doc = _scrubbed({
            "schema": SCHEMA,
            "session": log.name,
            "task": parts["task"],
            "lookups": parts["lookups"],
            "response": parts["response"],
            "edits": parts["edits"],
        }, stats)
        if fmt == "json":
            body = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        else:
            body = _html(doc)

    rel = None
    if out_path is not None:
        target, rel = _write(root, Path(out_path))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    meta = {
        "format": fmt,
        "session": scrub(log.name),
        "bytes": len(body.encode("utf-8")),
        "path": rel,
        "redactions": {"redacted": stats.get("redacted", 0),
                       "masked": stats.get("masked", 0)},
    }
    return body, meta
