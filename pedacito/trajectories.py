"""Opt-in full-prompt trajectory export for SFT/GRPO dataset filtering.

    pedacito ask . -t "..." --save-trajectory
    # or, in the config file: record_trajectories = true

This is deliberately a different privacy trade from `replay.py`. A replay
recording keeps prompts as a hash plus a short redacted preview so a
recording can be committed without becoming a copy of your source. A
trajectory keeps the *real* conversation the harness sent and received --
system and user prompts, assistant replies, model tool calls and tool results
-- as ChatML/OpenAI-shaped messages, because that is what an SFT or GRPO
dataset needs. It is therefore opt-in and local only:

* one JSON file per task run under ``.pedacito/trajectories/``;
* every string value passes :func:`pedacito.safety.redact`, then the
  serialised transcript is scanned with
  :func:`pedacito.security.scan_text_for_secrets`; a residual finding is
  masked, and when that is not possible the write is refused;
* nothing is sent anywhere and no telemetry is emitted.

The capture hook lives in :func:`pedacito.loop.run_task`, so the config knob
covers every surface (`ask`, `chat`, `auto`, `rpc`, `eval`) and a capture
failure can never fail the task itself.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import events, fileio, imagegen, safety, security

TRAJECTORY_DIR = "trajectories"
_MASK = "[REDACTED]"
_TOKEN_KEYS = ("calls", "prompt_tokens", "completion_tokens", "total_tokens",
               "reasoning_tokens")


def enabled(cfg) -> bool:
    """True when this run should capture a trajectory.

    ``record_trajectories`` is the persistent knob; ``_save_trajectory`` is the
    per-run override set by ``pdc ask --save-trajectory`` (never written back
    to a config file)."""
    return bool(getattr(cfg, "record_trajectories", False)
                or getattr(cfg, "_save_trajectory", False))


def directory(root) -> Path:
    """The trajectory directory for a project (created on the first write)."""
    return Path(root) / ".pedacito" / TRAJECTORY_DIR


def task_hash(task) -> str:
    """SHA-256 of the task text; the text itself is never stored in metadata."""
    return hashlib.sha256(str(task or "").encode("utf-8", "replace")).hexdigest()


def _warn(message: str) -> None:
    try:
        print(f"[trajectories: {message}]", file=sys.stderr)
    except Exception:
        pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _harness_version() -> str:
    try:
        from . import __version__
        return str(__version__)
    except Exception:
        return ""


def _edit_format(cfg) -> str:
    """The resolved edit dialect: ``anchor`` or the default ``quote``."""
    style = str(getattr(cfg, "edit_style", "") or "").strip().lower()
    return style or "quote"


def _scrub_text(text: str) -> str:
    """One string through the same redaction pipeline as logs and sessions,
    plus a value-level masking pass for anything the detector still sees."""
    out = safety.redact(str(text))
    try:
        for finding in security.scan_text_for_secrets(out):
            raw = finding.secret or finding.raw_match
            if raw:
                out = out.replace(raw, _MASK)
    except Exception:
        pass
    return out


def _scrub(value):
    """Recursively redact every string value before serialisation."""
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, dict):
        return {_scrub_text(str(key)): _scrub(item)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _scrub_text(str(value))


def _message(value) -> dict:
    """Normalise one conversation entry to a ChatML/OpenAI-shaped dict while
    keeping a native tool call or tool result id when the harness used one."""
    if not isinstance(value, dict):
        return {"role": "user", "content": str(value)}
    content = value.get("content", "")
    if isinstance(content, list):
        content = imagegen.sanitize_multimodal_content(content)
    elif content is not None and not isinstance(content, str):
        content = str(content)
    out = {"role": str(value.get("role") or "user"), "content": content}
    for key in ("name", "tool_calls", "tool_call_id", "function_call"):
        if key in value:
            out[key] = value[key]
    return out


def _reply_message(reply):
    """The assistant turn a call returned, or None when there was no reply."""
    if reply is None:
        return None
    if isinstance(reply, str):
        return {"role": "assistant", "content": reply}
    try:
        text = json.dumps(reply, ensure_ascii=False, default=str)
    except Exception:
        text = str(reply)
    return {"role": "assistant", "content": text}


def _common_prefix(left: list, right: list) -> int:
    n = 0
    while n < len(left) and n < len(right) and left[n] == right[n]:
        n += 1
    return n


def _transcript(calls) -> list:
    """Flatten the calls' sent messages into one ordered conversation.

    Every call normally re-sends the previous conversation plus the new
    assistant step and tool result, so appending the unseen suffix is enough.
    A fresh prompt (answer rebuild) or a rewritten history (folding, repair
    collapse) starts a new segment, with the previous reply kept in place so
    the transcript remains chronological. The final reply is appended when no
    later prompt carried it."""
    out: list = []
    pending = None
    for call in calls:
        messages = [_message(m) for m in call.messages]
        if not out:
            out.extend(messages)
        else:
            n = _common_prefix(out, messages)
            if n < len(out):
                if pending is not None:
                    out.append(pending)
                out.extend(messages[n:] if n else messages)
            else:
                out.extend(messages[n:])
        # A later call usually carries this reply in its prompt; keep it as
        # the candidate for when no later prompt does (the last call, or a
        # fresh answer prompt that discarded the gather conversation).
        pending = _reply_message(call.reply)
    if pending is not None:
        out.append(pending)
    return out


class _Call:
    __slots__ = ("kind", "messages", "reply")

    def __init__(self, kind: str, messages, reply):
        self.kind = kind
        self.messages = messages
        self.reply = reply


class _ClientProxy:
    """A transparent client wrapper that records the messages a call sent and
    the reply it received, then delegates everything else."""

    def __init__(self, client, capture: "Capture"):
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "_capture", capture)

    def _call(self, kind: str, messages, fn, *args, **kwargs):
        reply = fn(messages, *args, **kwargs)
        try:
            self._capture.note(kind, messages, reply)
        except Exception:
            pass                # capture is diagnostics, never the call
        return reply

    def chat(self, messages, *args, **kwargs):
        return self._call("chat", messages, self._client.chat,
                          *args, **kwargs)

    def chat_json(self, messages, *args, **kwargs):
        return self._call("chat_json", messages, self._client.chat_json,
                          *args, **kwargs)

    def complete_once(self, messages, *args, **kwargs):
        # One-shot completions are model calls too. The profiler's probe uses
        # its own raw client, but a captured client must not lose a call just
        # because it took the `complete_once` entry point instead of `chat`.
        return self._call("chat", messages, self._client.complete_once,
                          *args, **kwargs)

    def __getattr__(self, name):
        # Special methods are looked up on the class, so chat/chat_json/
        # complete_once above always intercept; every other attribute is a
        # plain delegation (stats, cfg, cancel_event, ...).
        return getattr(self._client, name)

    def __setattr__(self, name, value):
        setattr(self._client, name, value)


class Capture:
    """One run's captured calls, metadata and final write."""

    def __init__(self, root, cfg, task, client):
        self.root = Path(root)
        self.task = str(task or "")
        self.started = _now()
        self._started_mono = time.monotonic()
        self._calls: list[_Call] = []
        self._closed = False
        self._tokens0 = self._event_totals()
        self.model_id = str(getattr(getattr(client, "cfg", None), "model", "")
                            or getattr(cfg, "model", "") or "")
        self.provider = self._provider(client, cfg)

    @staticmethod
    def _provider(client, cfg) -> str:
        try:
            label = getattr(client, "provider_label", None)
            if callable(label):
                return str(label() or "")
        except Exception:
            pass
        role = getattr(client, "active_model_role", None)
        if isinstance(role, dict):
            return str(role.get("profile") or "")
        return str(getattr(cfg, "provider", "")
                   or getattr(cfg, "active_profile", "") or "")

    @staticmethod
    def _event_totals() -> dict:
        try:
            run = events.current_run()
            return run.summary() if run is not None else {}
        except Exception:
            return {}

    def install(self, client, agent):
        """Wrap `client` (and the agent that owns it) and return both."""
        proxy = self.wrap(client)
        try:
            if agent is not None and getattr(agent, "client", None) is client:
                agent.client = proxy
        except Exception:
            pass
        return proxy, agent

    def wrap(self, client):
        """Wrap another client for this capture (the hybrid architect). The
        caller wraps at the call site, never at a cached-client site, so a
        later run starts a fresh proxy for its own capture."""
        return _ClientProxy(client, self)

    def note(self, kind: str, messages, reply) -> None:
        """Record one completed call. Snapshotting must never hurt the call:
        the agent mutates its message list in place between steps."""
        try:
            snapshot = copy.deepcopy(messages)
        except Exception:
            snapshot = messages
        try:
            self._calls.append(_Call(kind, snapshot, reply))
        except Exception:
            pass

    def _tokens(self, tr) -> dict:
        now = self._event_totals()
        if now:
            out = {}
            for key in _TOKEN_KEYS:
                out[key] = max(0, int(now.get(key, 0) or 0)
                               - int(self._tokens0.get(key, 0) or 0))
            return out
        stats = getattr(tr, "stats", None) or {}
        prompt = int(stats.get("prompt_tokens", 0) or 0)
        completion = int(stats.get("completion_tokens", 0) or 0)
        return {
            "calls": int(stats.get("calls", 0) or 0),
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": int(stats.get("total_tokens", 0) or 0)
            or prompt + completion,
            "reasoning_tokens": int(stats.get("reasoning_tokens", 0) or 0),
        }

    def write(self, root=None, cfg=None, tr=None) -> Path | None:
        if self._closed:
            return None
        self._closed = True
        try:
            messages = _transcript(self._calls)
            verify = getattr(tr, "tests_ok", None) if tr is not None else None
            provider = self.provider or str(
                self._event_totals().get("provider") or "")
            metadata = {
                "verify_passed": None if verify is None else bool(verify),
                "harness_version": _harness_version(),
                "edit_format": _edit_format(cfg),
                "model_id": self.model_id,
                "provider": provider,
                "task_hash": task_hash(self.task),
                "started_at": self.started.isoformat(timespec="seconds"),
                "elapsed_s": round(time.monotonic() - self._started_mono, 3),
                "tokens": self._tokens(tr),
            }
            payload = _scrub({"metadata": metadata, "messages": messages})
            return _write_payload(
                directory(root or self.root), payload,
                stamp=self.started.strftime("%Y%m%dT%H%M%SZ"))
        except Exception as e:
            _warn(f"could not write trajectory "
                  f"({type(e).__name__}: {e})")
            return None


def begin(root, cfg, task, client=None) -> Capture | None:
    """Start capturing one run, or return None when the knob is off."""
    if not enabled(cfg) or root is None or client is None:
        return None
    try:
        return Capture(root, cfg, task, client)
    except Exception:
        return None


def finish(capture: Capture | None, root=None, cfg=None, tr=None):
    """Write the trajectory. Never raises: capture is diagnostics, not the
    task, and a full disk must not turn a finished edit into a failure."""
    if capture is None:
        return None
    try:
        return capture.write(root, cfg, tr)
    except Exception as e:                 # belt and braces around the hook
        _warn(f"could not write trajectory ({type(e).__name__}: {e})")
        return None


def _write_payload(target_dir: Path, payload: dict,
                   stamp: str | None = None) -> Path | None:
    """Serialise, re-scan the serialised transcript, then write atomically.

    The per-value pass already ran; this second pass catches a finding that
    only appears after JSON escaping. A value that still matches is masked in
    the serialised text; if the result is not valid JSON (or a finding
    survives), no file is written and a warning names the failure without ever
    echoing the secret."""
    text = json.dumps(payload, ensure_ascii=False, indent=1, default=str)
    findings = security.scan_text_for_secrets(text)
    if findings:
        for finding in findings:
            for raw in (finding.secret, finding.raw_match):
                if raw:
                    text = text.replace(raw, _MASK)
        remaining = security.scan_text_for_secrets(text)
        if remaining:
            _warn("refusing to write a trajectory: a detected secret "
                  f"survived redaction in {len(remaining)} place(s)")
            return None
        try:
            json.loads(text)
        except ValueError:
            _warn("refusing to write a trajectory: masking a residual "
                  "secret left invalid JSON")
            return None

    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = stamp or _now().strftime("%Y%m%dT%H%M%SZ")
    path = target_dir / f"{stamp}_{uuid.uuid4().hex[:8]}.json"
    fileio.write_bytes(path, text.encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# Sanitized Pedacito-format JSONL export (`pdc trajectories export`)
# ---------------------------------------------------------------------------

EXPORT_SCHEMA = "pedacito.trajectory/1"
EXPORT_FORMATS = ("jsonl",)
EXPORT_DEFAULT_REL = Path(".pedacito") / "trajectories_export.jsonl"
_MAX_EXPORT_MASK_PASSES = 4


class TrajectoryExportError(ValueError):
    """A refused or impossible trajectory export; safe to show to the user."""


def _normalise_export_messages(messages) -> list[dict]:
    if not isinstance(messages, list) or not messages:
        raise ValueError("trajectory has no messages")
    out: list[dict] = []
    for item in messages:
        if not isinstance(item, dict):
            raise ValueError("trajectory message is not an object")
        role = str(item.get("role") or "").strip()
        if not role:
            raise ValueError("trajectory message has no role")
        msg = _message(item)
        msg["role"] = role
        out.append(msg)
    return out


def _scrub_export_value(value, stats: dict, export_mod):
    if isinstance(value, str):
        return export_mod.scrub(value, stats)
    if isinstance(value, dict):
        return {_scrub_export_value(str(k), stats, export_mod):
                _scrub_export_value(v, stats, export_mod)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_export_value(v, stats, export_mod) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return export_mod.scrub(str(value), stats)


def _sanitize_export_record(payload: dict, source_id: str, stats: dict,
                            export_mod) -> dict:
    """Build one stable Pedacito-format export record from a capture file."""
    if not isinstance(payload, dict):
        raise ValueError("trajectory payload is not an object")
    messages = _normalise_export_messages(payload.get("messages"))
    meta_in = payload.get("metadata")
    if meta_in is None:
        meta_in = {}
    if not isinstance(meta_in, dict):
        raise ValueError("trajectory metadata is not an object")
    metadata = {
        "task_hash": str(meta_in.get("task_hash") or ""),
        "model_id": str(meta_in.get("model_id") or ""),
        "provider": str(meta_in.get("provider") or ""),
        "verify_passed": meta_in.get("verify_passed"),
        "harness_version": str(meta_in.get("harness_version") or ""),
        "started_at": meta_in.get("started_at") or "",
        "elapsed_s": meta_in.get("elapsed_s"),
        "tokens": (meta_in.get("tokens")
                   if isinstance(meta_in.get("tokens"), dict) else {}),
        "edit_format": str(meta_in.get("edit_format") or ""),
    }
    # Preserve any additional capture metadata (e.g. finished_at/completed_at)
    # without dropping the stable required fields above.
    for key, value in meta_in.items():
        if key not in metadata:
            metadata[key] = value
    record = {
        "schema": EXPORT_SCHEMA,
        "id": str(meta_in.get("id") or source_id),
        "metadata": metadata,
        "messages": messages,
    }
    record = _scrub_export_value(record, stats, export_mod)
    return record


def _sanitize_export_line(record: dict, stats: dict, export_mod) -> str | None:
    """Serialise one record and run the union redaction pass on the line.

    Returns a valid JSON line or None when a residual finding could not be
    masked safely. Never returns a line that still trips the secret scanner.
    """
    line = json.dumps(record, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    line = export_mod.scrub(line, stats)
    for _ in range(_MAX_EXPORT_MASK_PASSES):
        try:
            findings = security.scan_text_for_secrets(
                line, "<trajectory-export>")
        except Exception:
            findings = []
        if not findings:
            break
        changed = False
        for finding in findings:
            raw = getattr(finding, "secret", None) or \
                getattr(finding, "raw_match", None)
            if raw and raw in line:
                masked = line.replace(raw, safety._REDACTED)
                if masked != line:
                    stats["masked"] = stats.get("masked", 0) + 1
                    line = masked
                    changed = True
        if not changed:
            break
    # Re-run the full export scrubber after masking and prove both validity
    # and zero residual findings; any failure drops the record safely.
    line = export_mod.scrub(line, stats)
    try:
        if security.scan_text_for_secrets(line, "<trajectory-export>"):
            return None
        parsed = json.loads(line)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    return line


def _export_target(root: Path, out_path) -> tuple[Path | None, str]:
    """Resolve and gate the export destination. `-` means stdout (None)."""
    raw = "" if out_path is None else str(out_path).strip()
    if raw == "-":
        return None, ""
    rel = raw or EXPORT_DEFAULT_REL.as_posix()
    try:
        target = security.resolve_safe_path(root, rel)
    except security.SecurityError as exc:
        raise TrajectoryExportError(str(exc)) from exc
    try:
        target_rel = target.relative_to(root.resolve()).as_posix()
    except Exception:
        target_rel = rel
    allowed_internal = (target_rel == ".pedacito/trajectories_export.jsonl"
                        or target_rel.startswith(".pedacito/trajectories/"))
    if not allowed_internal:
        reason = safety.is_protected(target_rel, None, write=True)
        if reason:
            raise TrajectoryExportError(reason)
    allowed, message = security.check_sensitive_write(
        root, target_rel, action="write")
    if not allowed:
        raise TrajectoryExportError(message)
    return target, target_rel


def export_jsonl(root, out_path=None, *, fmt: str = "jsonl",
                 include_content: bool = False) -> dict:
    """Export `.pedacito/trajectories/*.json` as sanitized Pedacito JSONL.

    One deterministic JSON record per line with schema
    `pedacito.trajectory/1`, stable metadata and ChatML/OpenAI-shaped
    messages. Every exported record runs the union redaction (secrets +
    private host paths via `export.scrub`, plus `security` findings masked
    across the serialized line), is re-validated as JSON, and never leaks a
    detected secret. Malformed trajectory files are skipped and counted.

    `out_path=None` writes `.pedacito/trajectories_export.jsonl` inside the
    project; `out_path="-"` writes to stdout (callers read `content`).
    Returns a summary dict with `count`, `path`, `redacted`, `skipped`.
    """
    if str(fmt or "").strip().lower() not in EXPORT_FORMATS:
        raise TrajectoryExportError(
            f"unsupported trajectory export format {fmt!r} (use jsonl)")
    try:
        root_dir = Path(root).expanduser()
        root_dir = root_dir.resolve()
        if not root_dir.is_dir():
            raise TrajectoryExportError(
                f"no such project directory: {root}")
    except TrajectoryExportError:
        raise
    except OSError as exc:
        raise TrajectoryExportError(str(exc)) from exc

    from . import export as export_mod

    source_dir = directory(root_dir)
    files: list[Path] = []
    try:
        if source_dir.is_dir():
            for p in sorted(source_dir.glob("*.json"),
                            key=lambda x: x.name.casefold()):
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                    if security.is_sensitive_path(p):
                        continue
                except Exception:
                    continue
                files.append(p)
    except OSError:
        files = []

    stats: dict[str, int] = {}
    lines: list[str] = []
    skipped = 0
    skipped_files: list[str] = []
    for p in files:
        try:
            raw = p.read_text(encoding="utf-8-sig")
            payload = json.loads(raw)
        except Exception:
            skipped += 1
            skipped_files.append(p.name)
            continue
        try:
            record = _sanitize_export_record(payload, p.stem, stats,
                                             export_mod)
            line = _sanitize_export_line(record, stats, export_mod)
        except Exception:
            line = None
        if line is None:
            skipped += 1
            skipped_files.append(p.name)
            continue
        lines.append(line)

    body = "\n".join(lines) + ("\n" if lines else "")
    target, _rel = _export_target(root_dir, out_path)
    if target is not None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fileio.write_bytes(target, body.encode("utf-8"))
        except OSError as exc:
            raise TrajectoryExportError(
                f"could not write {target}: {exc}") from exc

    redacted_total = (int(stats.get("redacted", 0) or 0)
                      + int(stats.get("masked", 0) or 0))
    result = {
        "ok": True,
        "format": "jsonl",
        "schema": EXPORT_SCHEMA,
        "count": len(lines),
        "path": str(target) if target is not None else "",
        "redacted": redacted_total,
        "skipped": int(skipped),
        "skipped_files": skipped_files[:50],
        "source_count": len(files),
        "bytes": len(body.encode("utf-8")),
    }
    if include_content:
        result["content"] = body
    return result


# Convenient alias for callers that prefer the verb form.
export_trajectories = export_jsonl
