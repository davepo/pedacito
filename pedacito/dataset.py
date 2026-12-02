"""Offline, redacted dataset construction from verified Pedacito trajectories."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fileio, safety, security

DATASET_FORMATS = ("chatml", "sharegpt", "tool_calls")
_MASK = "[REDACTED]"


@dataclass(frozen=True)
class DatasetFilter:
    verified_only: bool = True
    edit_formats: tuple[str, ...] = ()
    min_turns: int = 2
    max_tokens: int = 0
    dedupe: bool = True
    val_ratio: float = 0.1
    seed: int = 42


@dataclass(frozen=True)
class DatasetReport:
    source_count: int
    kept_count: int
    dropped_unverified: int
    dropped_duplicate: int
    dropped_secret: int
    dropped_other: int
    train_count: int
    val_count: int
    train_path: str
    val_path: str
    format: str
    redactions: int


def _source_files(sources: list[Path]) -> list[Path]:
    found: set[Path] = set()
    for source in sources:
        path = Path(source).expanduser()
        if path.is_symlink() or security.is_sensitive_path(path):
            continue
        if path.is_file() and path.suffix.lower() == ".json":
            found.add(path.resolve())
        elif path.is_dir():
            trajectory_dir = path / ".pedacito" / "trajectories"
            if trajectory_dir.is_dir():
                candidates = trajectory_dir.glob("*.json")
            elif path.name == "trajectories":
                candidates = path.glob("*.json")
            else:
                candidates = path.rglob("*.json")
            for p in candidates:
                if p.is_symlink() or not p.is_file():
                    continue
                if security.is_sensitive_path(p):
                    continue
                found.add(p.resolve())
    return sorted(found, key=lambda p: p.as_posix().casefold())


def _normalise_messages(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("trajectory messages must be a list")
    messages: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("trajectory message must be an object")
        role = str(item.get("role") or "").strip()
        if not role:
            raise ValueError("trajectory message has no role")
        msg = {"role": role, "content": item.get("content", "")}
        for key in ("name", "tool_calls", "tool_call_id", "function_call"):
            if key in item:
                msg[key] = item[key]
        messages.append(msg)
    if not messages:
        raise ValueError("trajectory has no messages")
    return messages


def _scrub_value(value: Any) -> tuple[Any, int, bool]:
    """Redact strings and report count plus whether a finding survived."""
    if isinstance(value, str):
        clean = safety.redact(value)
        count = int(clean != value)
        findings = security.scan_text_for_secrets(clean)
        for finding in findings:
            raw = finding.secret or finding.raw_match
            if raw and raw in clean:
                clean = clean.replace(raw, _MASK)
                count += 1
        # A backend redactor may have masked an entire pattern without the
        # post-redaction detector reporting it; the changed-string count above
        # still records that event.
        return clean, count, bool(security.scan_text_for_secrets(clean))
    if isinstance(value, list):
        out, count, residual = [], 0, False
        for item in value:
            clean, n, bad = _scrub_value(item)
            out.append(clean)
            count += n
            residual = residual or bad
        return out, count, residual
    if isinstance(value, tuple):
        clean, count, residual = _scrub_value(list(value))
        return clean, count, residual
    if isinstance(value, dict):
        out, count, residual = {}, 0, False
        for key, item in value.items():
            safe_key, n, bad = _scrub_value(str(key))
            clean, m, other_bad = _scrub_value(item)
            out[safe_key] = clean
            count += n + m
            residual = residual or bad or other_bad
        return out, count, residual
    if value is None or isinstance(value, (bool, int, float)):
        return value, 0, False
    return _scrub_value(str(value))


def _collect_secrets(value: Any) -> list[str]:
    """Raw secret values found anywhere in a (pre-redaction) value tree.

    Walks the same strings `_scrub_value` will later redact, so a secret that
    is masked once (e.g. a `password=...` inside a ``tool_calls`` argument)
    can also be masked wherever else the exact value repeats in the record.
    """
    out: list[str] = []
    if isinstance(value, str):
        for finding in security.scan_text_for_secrets(value):
            raw = finding.secret or finding.raw_match
            if raw and raw not in out:
                out.append(raw)
    elif isinstance(value, (list, tuple)):
        for item in value:
            for raw in _collect_secrets(item):
                if raw not in out:
                    out.append(raw)
    elif isinstance(value, dict):
        for key, item in value.items():
            for raw in _collect_secrets(str(key)):
                if raw not in out:
                    out.append(raw)
            for raw in _collect_secrets(item):
                if raw not in out:
                    out.append(raw)
    return out


def _message_text(messages: list[dict[str, Any]]) -> str:
    return " ".join(str(m.get("content") or "") for m in messages)


def _token_estimate(messages: list[dict[str, Any]]) -> int:
    # An intentionally conservative, dependency-free rough count.
    return max(1, (len(_message_text(messages)) + 3) // 4)


def _message_hash(messages: list[dict[str, Any]]) -> str:
    normalized = json.dumps(messages, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), default=str)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _task_hash(metadata: dict[str, Any], transcript_hash: str) -> str:
    value = str(metadata.get("task_hash") or "").strip()
    return value or transcript_hash


def _format_record(fmt: str, messages: list[dict[str, Any]],
                   metadata: dict[str, Any]) -> dict[str, Any]:
    labels = {}
    for key, value in metadata.items():
        if (key in ("verify_passed", "edit_format", "quality",
                    "quality_labels", "tests_passed")
                or key.startswith("quality_")):
            labels[key] = value
    if fmt == "sharegpt":
        conversations = []
        role_map = {"user": "human", "assistant": "gpt"}
        for message in messages:
            entry = {"from": role_map.get(message["role"], message["role"]),
                     "value": message.get("content", "")}
            for key in ("name", "tool_calls", "tool_call_id", "function_call"):
                if key in message:
                    entry[key] = message[key]
            conversations.append(entry)
        return {"conversations": conversations, "metadata": labels}
    if fmt == "tool_calls":
        return {"messages": messages, "metadata": labels}
    return {"messages": messages, "metadata": labels}


def build_dataset(sources: list[Path], out_dir: Path, *,
                  fmt: str = "chatml",
                  filt: DatasetFilter | None = None) -> DatasetReport:
    """Filter trajectories into deterministic train/validation JSONL files.

    ``sources`` may name trajectory JSON files, trajectory directories, or
    project roots containing ``.pedacito/trajectories``.
    """
    if fmt not in DATASET_FORMATS:
        raise ValueError(f"unsupported dataset format {fmt!r}")
    filt = filt or DatasetFilter()
    if filt.min_turns < 0 or filt.max_tokens < 0:
        raise ValueError("min_turns and max_tokens must be non-negative")
    if not 0.0 <= filt.val_ratio <= 1.0:
        raise ValueError("val_ratio must be between 0 and 1")

    files = _source_files(sources)
    counters = {"dropped_unverified": 0, "dropped_duplicate": 0,
                "dropped_secret": 0, "dropped_other": 0}
    redactions = 0
    kept: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()

    for path in files:
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(record, dict):
                raise ValueError("trajectory is not an object")
            metadata = record.get("metadata") or {}
            if not isinstance(metadata, dict):
                raise ValueError("trajectory metadata is not an object")
            if filt.verified_only and metadata.get("verify_passed") is not True:
                counters["dropped_unverified"] += 1
                continue
            edit_format = str(metadata.get("edit_format") or "")
            if filt.edit_formats and edit_format not in filt.edit_formats:
                counters["dropped_other"] += 1
                continue
            messages = _normalise_messages(record.get("messages"))
            # Collect every raw secret value the scanner can see in the
            # ORIGINAL record before any redaction, so a value masked once
            # (e.g. a `password=...` inside a tool_call) is also masked
            # wherever else it repeats in the same record.
            collected_secrets = _collect_secrets(
                {"messages": messages, "metadata": metadata})
            # Scrub metadata too: it is exported alongside the transcript,
            # and can contain user-controlled model/provider strings.
            safe_values, redacted, residual = _scrub_value(
                {"messages": messages, "metadata": metadata})
            redactions += redacted
            if residual:
                counters["dropped_secret"] += 1
                continue
            clean_messages = safe_values["messages"]
            clean_metadata = safe_values["metadata"]
            if len(clean_messages) < filt.min_turns:
                counters["dropped_other"] += 1
                continue
            if filt.max_tokens and _token_estimate(clean_messages) > filt.max_tokens:
                counters["dropped_other"] += 1
                continue
            fingerprint = _message_hash(clean_messages)
            if filt.dedupe and fingerprint in seen:
                counters["dropped_duplicate"] += 1
                continue
            seen.add(fingerprint)
            digest = _task_hash(clean_metadata, fingerprint)
            split_key = hashlib.sha256(
                f"{filt.seed}:{digest}".encode("utf-8")).hexdigest()
            fraction = int(split_key[:16], 16) / float(0xFFFFFFFFFFFFFFFF)
            output = _format_record(fmt, clean_messages, clean_metadata)
            # Post-serialization secret scan catches key-value secrets across
            # structured dicts (e.g. {"password": "..."} inside tool_calls).
            serialized = json.dumps(output, ensure_ascii=False,
                                    separators=(",", ":"))
            redacted_row = safety.redact(serialized)
            if redacted_row != serialized:
                redactions += 1
            # Mask any repeated occurrence of a collected secret anywhere else
            # in the record (the first occurrence is already masked above).
            for raw in collected_secrets:
                if raw in redacted_row:
                    redacted_row = redacted_row.replace(raw, _MASK)
                    redactions += 1
            findings = security.scan_text_for_secrets(redacted_row)
            for finding in findings:
                for raw in (finding.secret, finding.raw_match):
                    if raw and raw in redacted_row:
                        redacted_row = redacted_row.replace(raw, _MASK)
                        redactions += 1
            if security.scan_text_for_secrets(redacted_row):
                counters["dropped_secret"] += 1
                continue
            try:
                output = json.loads(redacted_row)
            except ValueError:
                counters["dropped_secret"] += 1
                continue
            kept.append(("val" if fraction < filt.val_ratio else "train",
                         output))
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError,
                ValueError):
            counters["dropped_other"] += 1

    train = [row for split, row in kept if split == "train"]
    val = [row for split, row in kept if split == "val"]
    out_dir = Path(out_dir)
    train_path, val_path = out_dir / "train.jsonl", out_dir / "val.jsonl"

    def _jsonl(rows: list[dict[str, Any]]) -> bytes:
        return "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                       + "\n" for row in rows).encode("utf-8")

    fileio.write_bytes(train_path, _jsonl(train))
    fileio.write_bytes(val_path, _jsonl(val))
    return DatasetReport(
        source_count=len(files), kept_count=len(kept),
        dropped_unverified=counters["dropped_unverified"],
        dropped_duplicate=counters["dropped_duplicate"],
        dropped_secret=counters["dropped_secret"],
        dropped_other=counters["dropped_other"],
        train_count=len(train), val_count=len(val),
        train_path=str(train_path), val_path=str(val_path),
        format=fmt, redactions=redactions)


__all__ = ["DATASET_FORMATS", "DatasetFilter", "DatasetReport",
           "build_dataset"]
