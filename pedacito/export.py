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

import base64
import dataclasses
import html
import json
import platform
import sys
import zipfile
from pathlib import Path
from typing import Any

from . import __version__, fileio, safety, security, sessions

FORMATS = ("html", "md", "json")
SCHEMA = "pedacito.session-export/1"
BUNDLE_SCHEMA = "pedacito.doctor-bundle/1"
BUNDLE_SUFFIX = ".zip"
_BUNDLE_MEMBER_TIME = (1980, 1, 1, 0, 0, 0)
_MAX_PASSES = 3


class ExportError(Exception):
    """A refused or impossible export; the message is safe to show."""


def scrub(text: str, stats: dict | None = None, *,
          redact_paths: bool = True) -> str:
    """`text` with secret-looking values (and private paths) masked. `stats`,
    when given, collects `redacted` (a pattern changed the text) and `masked`
    (a scanner finding)."""
    if not text:
        return text or ""
    out = (safety.redact_for_export(text) if redact_paths
           else safety.redact_secrets_only(text))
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
figure { margin: 1rem 0; }
figcaption { font-weight: 600; margin-bottom: 0.3rem; }
img { max-width: 100%; height: auto; border: 1px solid #e6e6e6; }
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


def _artifact_panels(items: list[dict]) -> str:
    """SVG artifacts as `data:` images (no script can run inside an image);
    HTML artifacts as escaped source, since the export CSP forbids frames."""
    e = html.escape
    parts: list[str] = []
    for item in items:
        title = e(item["title"] or item["artifact_id"])
        if item["content_type"] == "image/svg+xml":
            encoded = base64.b64encode(item["body"].encode("utf-8")).decode("ascii")
            panel = (f'<img alt="{title}" '
                     f'src="data:image/svg+xml;base64,{encoded}">')
        else:
            panel = f"<pre>{e(item['body'])}</pre>"
        parts.append(
            f"<figure><figcaption>{title} <span class=\"muted\">"
            f"({e(item['kind'])})</span></figcaption>{panel}</figure>\n")
    return "".join(parts) or '<p class="muted">none</p>'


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
    artifacts_block = ""
    if "artifacts" in doc:
        artifacts_block = (f"<h2>Review artifacts</h2>\n"
                           f"{_artifact_panels(doc['artifacts'])}")
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<meta http-equiv=\"Content-Security-Policy\" "
        "content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:\">\n"
        "<meta name=\"referrer\" content=\"no-referrer\">\n"
        f"<title>{title}</title>\n<style>{_CSS}</style>\n</head>\n<body>\n"
        f"<h1>{title}</h1>\n"
        f"<p class=\"meta\">Session <code>{e(doc['session'])}</code> &middot; "
        f"exported by pedacito (redacted)</p>\n"
        f"<h2>Lookups</h2>\n<ul>{items(doc['lookups'])}</ul>\n"
        f"<h2>Response</h2>\n<pre>{e(doc['response'] or '(empty)')}</pre>\n"
        f"<h2>Edits</h2>\n<ul>{edits}</ul>\n"
        f"{artifacts_block}"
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


def _artifact_docs(root) -> list[dict]:
    from . import artifacts

    return [{
        "artifact_id": item.artifact_id,
        "kind": item.kind,
        "title": item.title,
        "content_type": item.content_type,
        "body": item.body,
        "created_at": item.created_at,
        "session_id": item.session_id,
    } for item in artifacts.list_artifacts(root)]


def export_session(root, session_ref: str = "last", *, fmt: str = "md",
                   out_path: Path | None = None,
                   include_artifacts: bool = False) -> tuple[str, dict]:
    """Render one session log, redacted, in `fmt`. Returns the rendered text
    and metadata. With `out_path` the text is also written inside the project
    (relative paths resolve against `root`, or the working directory when root
    is None). `include_artifacts` embeds the project's saved review artifacts
    (html and json only), each passed through `scrub` again."""
    if fmt not in FORMATS:
        raise ExportError(f"unknown format {fmt!r} (use html, md or json)")
    if include_artifacts and fmt == "md":
        raise ExportError("--include-artifacts needs --format html or json")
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
        doc = {
            "schema": SCHEMA,
            "session": log.name,
            "task": parts["task"],
            "lookups": parts["lookups"],
            "response": parts["response"],
            "edits": parts["edits"],
        }
        if include_artifacts:
            doc["artifacts"] = _artifact_docs(root)
        doc = _scrubbed(doc, stats)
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


def export_trajectories(root, out_path=None, *, fmt: str = "jsonl",
                        include_content: bool = False) -> dict:
    """Sanitized Pedacito-format JSONL trajectory export.

    Thin forwarder to :func:`pedacito.trajectories.export_jsonl` so exporters
    live beside the session export in this module too. Records come from
    `.pedacito/trajectories/*.json` and every line passes the union redaction
    (`scrub` + secret-scanner masking) and JSON validation.
    """
    from . import trajectories as trajectories_mod
    return trajectories_mod.export_jsonl(
        root, out_path=out_path, fmt=fmt, include_content=include_content)


export_trajectory_jsonl = export_trajectories


# ---------------------------------------------------------------------------
# `pdc doctor --bundle`: a deterministic, redacted support archive
# ---------------------------------------------------------------------------

_BUNDLE_README = """\
Pedacito doctor bundle
======================

This archive is a local diagnostic snapshot. It contains no project source
files, no environment files and no raw credentials. Every member was passed
through safety.redact and security.scan_text_for_secrets; API-key fields and
other secret-shaped config values are omitted or masked.

Members:
  doctor.json       the combined report (environment, sandbox, extras, events,
                    config values and their origins)
  config.json       effective non-secret settings
  environment.json  the detected project interpreter / PATH / package manager
  sandbox.json      the OS sandbox state and detail
  deps.json         optional-extra install status
  events.json       the last five local events, redacted
  profiler.json     the hardware snapshot used by auto_tune

Generated by `pdc doctor --bundle`; review it before sharing.
"""

# Config keys that can carry a credential or a secret-bearing command table.
# Values are omitted entirely, not merely masked, so an API key cannot survive
# in a nested profile or MCP environment block.
_SECRET_CONFIG_KEYS = frozenset({
    "api_key", "api_key_env", "api_key_keyring", "hooks", "mcp_servers",
    "notify_webhook_url", "profiles", "sources",
})
_SECRET_CONFIG_PREFIXES = ("api_key",)
_SECRET_CONFIG_FRAGMENTS = ("secret", "password", "credential")


def _secret_config_key(name: str) -> bool:
    low = str(name or "").lower()
    return (low in _SECRET_CONFIG_KEYS
            or low.startswith(_SECRET_CONFIG_PREFIXES)
            or any(part in low for part in _SECRET_CONFIG_FRAGMENTS))


def _json_safe(value: Any) -> Any:
    """A JSON-serialisable copy of `value`, without calling repr() on secrets."""
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Path):
        return value.as_posix()
    return str(value)


_SECRET_QUERY_NAMES = ("key", "token", "secret", "password", "passwd",
                       "auth", "credential", "signature", "sig")


def _safe_url(value: str) -> str:
    """A URL with userinfo and secret-looking query values removed."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if not parts.scheme or not parts.netloc:
        return value
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host + (f":{port}" if port else "")
    query = []
    for name, raw in parse_qsl(parts.query, keep_blank_values=True):
        low = name.lower()
        if any(token in low for token in _SECRET_QUERY_NAMES):
            query.append((name, "<redacted>"))
        else:
            query.append((name, raw))
    return urlunsplit((parts.scheme, netloc, parts.path,
                       urlencode(query, doseq=True), parts.fragment))


def _strip_secret_fields(value: Any) -> Any:
    """Drop nested dict keys that name a credential; recurse into containers."""
    if isinstance(value, dict):
        return {str(k): _strip_secret_fields(v) for k, v in value.items()
                if not _secret_config_key(str(k))}
    if isinstance(value, (list, tuple)):
        return [_strip_secret_fields(v) for v in value]
    if isinstance(value, str) and "://" in value:
        return _safe_url(value)
    return value


def _display_path(root: Path, path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except (OSError, ValueError):
        return Path(path).as_posix()


def _redacted_text(text: str, stats: dict) -> str:
    """`text` after safety.redact plus the secret scanner; never raw."""
    out = scrub(text, stats)
    if security.scan_text_for_secrets(out, "<doctor-bundle>"):
        out = safety._REDACTED
    return out


def _redacted_json(payload: Any, stats: dict) -> str:
    """`payload` as redacted, secret-free JSON text."""
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False,
                      default=str) + "\n"
    return _redacted_text(text, stats)


def _config_field_names(cfg) -> list[str]:
    try:
        return [field.name for field in dataclasses.fields(cfg)]
    except TypeError:
        return sorted(name for name in vars(cfg) if not name.startswith("_"))


def _config_summary(cfg) -> dict:
    """Effective non-secret settings as plain values; secret keys omitted."""
    out: dict[str, Any] = {}
    for name in _config_field_names(cfg):
        if _secret_config_key(name):
            continue
        value = getattr(cfg, name, None)
        out[name] = _json_safe(_strip_secret_fields(value))
    return out


def _config_origins(cfg) -> dict:
    """Where each non-secret setting came from (diagnostic, not required)."""
    sources = getattr(cfg, "sources", None) or {}
    out: dict[str, str] = {}
    for name in _config_field_names(cfg):
        if _secret_config_key(name):
            continue
        out[name] = str(sources.get(name, "default"))
    return out


def _environment_summary(root: Path) -> dict:
    from . import env_resolve

    resolved = env_resolve.resolve_environment(Path(root))
    return {
        "kind": resolved.kind,
        "package_manager": resolved.package_manager,
        "python": _display_path(root, resolved.python),
        "bin_dirs": [_display_path(root, p) for p in resolved.bin_dirs],
        "workspace_root": _display_path(root, resolved.workspace_root),
        "evidence": list(resolved.evidence),
    }


def _events_summary(root: Path) -> list[dict]:
    from . import events

    return [_json_safe(event) for event in events.load(Path(root),
                                                       limit_files=5)[-5:]]


def _doctor_payload(root: Path, cfg) -> tuple[dict, dict]:
    """The combined doctor report plus its reusable member payloads."""
    from . import deps, profiler, sandbox

    environment = _environment_summary(root)
    sandbox_state, sandbox_detail = sandbox.status(cfg)
    sandbox_report = {"state": sandbox_state, "detail": sandbox_detail}
    extras = [deps.status_to_dict(s) for s in deps.all_extras_status()]
    profile = profiler.snapshot()
    events = _events_summary(root)
    config = _config_summary(cfg)
    report = {
        "schema": BUNDLE_SCHEMA,
        "pedacito_version": __version__,
        "safe_mode": bool(getattr(cfg, "safe_mode", False)),
        "runtime": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "environment": environment,
        "sandbox": sandbox_report,
        "deps": extras,
        "profiler": profile,
        "events": events,
        "config": config,
        "config_origins": _config_origins(cfg),
    }
    members = {
        "config.json": config,
        "deps.json": extras,
        "doctor.json": report,
        "environment.json": environment,
        "events.json": events,
        "profiler.json": profile,
        "sandbox.json": sandbox_report,
    }
    return report, members


def _bundle_target(root: Path, out_path: Path, cfg) -> tuple[Path, str | None]:
    """Contained, non-sensitive target for the archive; `(path, rel_or_None)`."""
    base = Path(root).expanduser().resolve()
    if not base.is_dir():
        raise ExportError(f"project root is not a directory: {root}")
    raw = Path(out_path).expanduser()
    if raw.is_absolute():
        target = raw.resolve()
    else:
        try:
            target = security.resolve_safe_path(base, raw)
        except security.SecurityError as exc:
            raise ExportError(str(exc)) from exc
    if target.suffix.lower() != BUNDLE_SUFFIX:
        raise ExportError(
            f"doctor bundle must be a .zip archive, got {target.name!r}")
    if security.is_sensitive_path(target):
        raise ExportError(f"refusing to write a diagnostic bundle to {target}")
    rel: str | None = None
    if target.is_relative_to(base):
        rel = target.relative_to(base).as_posix()
        reason = safety.is_protected(rel, cfg, write=True)
        if reason:
            raise ExportError(reason)
        allowed, message = security.check_sensitive_write(
            base, rel, action="write")
        if not allowed:
            raise ExportError(message)
    if target.is_dir():
        raise ExportError(f"doctor bundle target is a directory: {target}")
    return target, rel


def _write_bundle_member(archive: zipfile.ZipFile, name: str, text: str) -> None:
    info = zipfile.ZipInfo(name, date_time=_BUNDLE_MEMBER_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    archive.writestr(info, text.encode("utf-8"))


def create_doctor_bundle(root: Path, cfg, out_path: Path) -> dict:
    """Write a deterministic, redacted diagnostic ZIP and return its metadata.

    Every member is redacted with `scrub` (safety.redact plus the secret
    scanner) and the archive holds no project source, `.env` file or raw
    secret. Member order and ZIP timestamps are fixed, so two bundles built
    from the same state are byte-identical.
    """
    base = Path(root).expanduser().resolve()
    target, rel = _bundle_target(base, Path(out_path), cfg)
    stats: dict[str, int] = {}
    _report, payloads = _doctor_payload(base, cfg)
    members: dict[str, str] = {"README.txt": _redacted_text(_BUNDLE_README,
                                                            stats)}
    for name, payload in payloads.items():
        members[name] = _redacted_json(payload, stats)

    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED,
                         allowZip64=True) as archive:
        for name in sorted(members):
            _write_bundle_member(archive, name, members[name])
    blob = buffer.getvalue()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(target, blob)
    except OSError as exc:
        raise ExportError(f"could not write {target.name}: {exc}") from exc
    stats.setdefault("redacted", 0)
    stats.setdefault("masked", 0)
    return {
        "schema": BUNDLE_SCHEMA,
        "path": rel if rel is not None else target.as_posix(),
        "bytes": len(blob),
        "members": sorted(members),
        "redactions": {"redacted": stats["redacted"],
                       "masked": stats["masked"]},
        "safe_mode": bool(getattr(cfg, "safe_mode", False)),
    }
