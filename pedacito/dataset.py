"""Offline, redacted dataset construction from verified Pedacito trajectories."""

from __future__ import annotations

import hashlib
import json
import re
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


# ---------------------------------------------------------------------------
# Decomposition-curriculum trajectory generation (WP-9020)
#
# Extracts *real, verified* multi-step / RLM / gather-then-edit / map-reduce
# trajectories from `.pedacito/`, scrubs them via `safety.scrub()`, and builds
# curriculum-ordered ShareGPT/ChatML records across three progressive stages,
# trimmed to compact-tier token budgets so 4B-14B local student models can
# bootstrap compositional generalization without GPU/torch at generation time.
# ---------------------------------------------------------------------------

CURRICULUM_STAGES = (
    "Stage 1: chunk_extract",
    "Stage 2: map_reduce_synthesis",
    "Stage 3: multi_file_localize_and_patch",
)

_TIER_TOKEN_BUDGETS = {"compact": 2048, "small": 4096, "standard": 8192}

_FILE_EXT_RE = re.compile(
    r"[\w./\\-]+\.(?:py|pyw|js|mjs|ts|tsx|jsx|md|json|toml|txt|css|html|htm|"
    r"c|cc|cpp|cxx|h|hpp|rs|go|java|rb|sh|yml|yaml|sql|vue|svelte)\b",
    re.IGNORECASE)


def _tier_token_budget(target_tier: str) -> int:
    tier = str(target_tier or "compact").strip().lower()
    if tier not in _TIER_TOKEN_BUDGETS:
        raise ValueError(
            f"unsupported curriculum tier {target_tier!r}; choose from "
            f"{sorted(_TIER_TOKEN_BUDGETS)}")
    return _TIER_TOKEN_BUDGETS[tier]


def _tool_turn_count(messages: list[dict[str, Any]]) -> int:
    n = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool" or message.get("tool_calls"):
            n += 1
    return n


def _distinct_file_refs(messages: list[dict[str, Any]]) -> int:
    refs: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            refs.update(_FILE_EXT_RE.findall(content))
        for tc in (message.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            if isinstance(fn, dict):
                refs.update(_FILE_EXT_RE.findall(str(fn.get("name") or "")))
                args = fn.get("arguments")
                if isinstance(args, str):
                    refs.update(_FILE_EXT_RE.findall(args))
                elif isinstance(args, dict):
                    for value in args.values():
                        if isinstance(value, str):
                            refs.update(_FILE_EXT_RE.findall(value))
    return len(refs)


def _classify_stage(metadata: dict[str, Any],
                    messages: list[dict[str, Any]]) -> str:
    """Assign one trajectory to a progressive curriculum stage (deterministic).

    Stage 3 (multi-file localize & patch) wins when several distinct files are
    edited or referenced; Stage 2 (map-reduce synthesis) when the record shows
    gather/map-reduce/RLM signals or many tool turns; otherwise Stage 1
    (chunk extract) is the default.
    """
    files_edited = metadata.get("files_edited")
    if files_edited is None and isinstance(metadata.get("files"), (list, tuple)):
        files_edited = len(metadata["files"])
    flags = " ".join(f"{k} {v}" for k, v in metadata.items()).lower()
    files = _distinct_file_refs(messages)
    tool_turns = _tool_turn_count(messages)
    if metadata.get("multi_file") is True \
            or (isinstance(files_edited, int) and files_edited > 1) \
            or files > 1 or ("multi" in flags and "file" in flags):
        return CURRICULUM_STAGES[2]
    if any(tok in flags for tok in (
            "map_reduce", "map-reduce", "gather", "rlm", "decompos",
            "sub_query", "map_chunks", "parallel")) or tool_turns >= 3:
        return CURRICULUM_STAGES[1]
    return CURRICULUM_STAGES[0]


def _scrub_curriculum(value: Any) -> tuple[Any, bool]:
    """Recursively scrub every string via `safety.scrub()` and report whether a
    secret still survives (residual == drop the record)."""
    if isinstance(value, str):
        clean = safety.scrub(value)
        for finding in security.scan_text_for_secrets(clean):
            raw = finding.secret or finding.raw_match
            if raw and raw in clean:
                clean = clean.replace(raw, _MASK)
        return clean, bool(security.scan_text_for_secrets(clean))
    if isinstance(value, list):
        out, bad = [], False
        for item in value:
            clean, residual = _scrub_curriculum(item)
            out.append(clean)
            bad = bad or residual
        return out, bad
    if isinstance(value, tuple):
        clean, bad = _scrub_curriculum(list(value))
        return clean, bad
    if isinstance(value, dict):
        out, bad = {}, False
        for key, item in value.items():
            clean_key, key_bad = _scrub_curriculum(str(key))
            clean, residual = _scrub_curriculum(item)
            out[clean_key] = clean
            bad = bad or key_bad or residual
        return out, bad
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    return _scrub_curriculum(str(value))


def _clip(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[:cap] + "\n[...]"


def _trim_messages_to_budget(messages: list[dict[str, Any]],
                             max_tokens: int) -> list[dict[str, Any]]:
    """Keep a conversation within a compact-tier token budget (drop middle
    turns, then clip content) while always preserving the first and last turn."""
    if _token_estimate(messages) <= max_tokens:
        return messages
    kept = list(messages)
    while _token_estimate(kept) > max_tokens and len(kept) > 2:
        middle = kept[1:-1]
        if not middle:
            break
        drop = max(middle, key=lambda m: len(str(m.get("content") or "")))
        kept.remove(drop)
    if _token_estimate(kept) > max_tokens:
        cap = max(1, (max_tokens * 4) // max(1, len(kept)))
        kept = [dict(m, content=_clip(str(m.get("content") or ""), cap))
                for m in kept]
    return kept


def _format_curriculum_record(stage: str, messages: list[dict[str, Any]],
                              metadata: dict[str, Any],
                              tier: str) -> dict[str, Any]:
    record = _format_record("sharegpt", messages, metadata)
    record["stage"] = stage
    meta = dict(record.get("metadata") or {})
    meta["stage"] = stage
    meta["curriculum"] = "decomposition_curriculum"
    meta["tier"] = tier
    record["metadata"] = meta
    return record


def _curriculum_hash(record: dict[str, Any]) -> str:
    conv = record.get("conversations") or record.get("messages") or []
    payload = {"stage": record.get("stage", ""), "conversations": conv}
    norm = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _load_curriculum_records(traces_or_records) -> list[dict[str, Any]]:
    if isinstance(traces_or_records, dict):
        traces_or_records = [traces_or_records]
    records: list[dict[str, Any]] = []
    paths: list[Path] = []
    for item in traces_or_records:
        if isinstance(item, dict):
            records.append(item)
        else:
            paths.append(Path(item))
    if paths:
        for p in _source_files(paths):
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                records.append(data)
            elif isinstance(data, list):
                records.extend(r for r in data if isinstance(r, dict))
    return records


def _synthetic_examples() -> list[dict[str, Any]]:
    """A tiny, deterministic, secret-free seed set (one per stage) used to
    bootstrap a curriculum when real trajectories are absent or too few."""
    def _meta(stage: str) -> dict[str, Any]:
        return {"stage": stage, "curriculum": "decomposition_curriculum",
                "tier": "compact", "synthetic": True}

    return [
        {"stage": CURRICULUM_STAGES[0],
         "conversations": [
             {"from": "human",
              "value": "Extract every function name from this code chunk and "
                       "return a compact list."},
             {"from": "gpt",
              "value": "Functions: load_config, apply_safe_mode, "
                       "resolve_endpoint."},
         ],
         "metadata": _meta(CURRICULUM_STAGES[0])},
        {"stage": CURRICULUM_STAGES[1],
         "conversations": [
             {"from": "human",
              "value": "For each chunk, summarize the API it exposes; then "
                       "combine the summaries into one file overview."},
             {"from": "gpt",
              "value": "Chunk 1 exposes config loading; chunk 2 exposes the "
                       "sandbox. Combined: the module loads config and runs a "
                       "sandboxed interpreter."},
         ],
         "metadata": _meta(CURRICULUM_STAGES[1])},
        {"stage": CURRICULUM_STAGES[2],
         "conversations": [
             {"from": "human",
              "value": "Localize the bug across two files and patch both with "
                       "minimal edits."},
             {"from": "gpt",
              "value": "Edited src/a.py (add a guard) and src/b.py (import "
                       "it); tests pass."},
         ],
         "metadata": _meta(CURRICULUM_STAGES[2])},
    ]


def build_decomposition_curriculum(traces_or_records, *,
                                   max_examples: int = 500,
                                   target_tier: str = "compact"
                                   ) -> list[dict]:
    """Build curriculum-ordered training records from verified trajectories.

    ``traces_or_records`` may name trajectory JSON files, trajectory
    directories, or project roots (containing ``.pedacito/trajectories``), or
    it may be a list of already-loaded record dicts. Only records with
    ``verify_passed is True`` survive; every string is scrubbed via
    ``safety.scrub()`` and any residual secret drops the record. Records are
    ordered by progressive stage (chunk_extract -> map_reduce_synthesis ->
    multi_file_localize_and_patch) and trimmed to the ``target_tier`` token
    budget (default ``"compact"`` for 4B-14B local student models).
    """
    budget_tokens = _tier_token_budget(target_tier)
    if max_examples < 0:
        raise ValueError("max_examples must be non-negative")
    records = _load_curriculum_records(traces_or_records)
    examples: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in records:
        if len(examples) >= max_examples:
            break
        if not isinstance(record, dict):
            continue
        metadata = record.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        if metadata.get("verify_passed") is not True:
            continue
        messages = record.get("messages")
        if not isinstance(messages, list) or not messages:
            continue
        try:
            normalised = _normalise_messages(messages)
        except ValueError:
            continue
        stage = _classify_stage(metadata, normalised)
        clean, residual = _scrub_curriculum(
            {"messages": normalised, "metadata": metadata})
        if residual:
            continue
        clean_messages = clean["messages"]
        clean_metadata = clean["metadata"]
        trimmed = _trim_messages_to_budget(clean_messages, budget_tokens)
        if not trimmed:
            continue
        out = _format_curriculum_record(stage, trimmed, clean_metadata,
                                        str(target_tier or "compact"))
        digest = _curriculum_hash(out)
        if digest in seen:
            continue
        seen.add(digest)
        examples.append(out)
    return examples


def export_decomposition_curriculum(root, out_path, *,
                                    max_examples: int = 500,
                                    include_synthetic: bool = True) -> dict:
    """Build and write a decomposition-curriculum JSONL file for a project.

    ``root`` may be a project root or a list of roots; ``out_path`` is the
    JSONL destination. With ``include_synthetic`` (default), a tiny secret-free
    seed set fills the curriculum when real trajectories are absent. Generation
    is pure Python (no GPU/torch). Returns a summary dict.
    """
    roots = root if isinstance(root, (list, tuple)) else [root]
    examples = build_decomposition_curriculum(list(roots),
                                              max_examples=max_examples)
    if include_synthetic:
        existing = {_curriculum_hash(e) for e in examples}
        for synthetic in _synthetic_examples():
            if len(examples) >= max_examples:
                break
            if _curriculum_hash(synthetic) in existing:
                continue
            examples.append(synthetic)
            existing.add(_curriculum_hash(synthetic))

    stage_order = {stage: index for index, stage in enumerate(CURRICULUM_STAGES)}
    examples.sort(key=lambda e: (stage_order.get(e.get("stage", ""), 99),
                                 _curriculum_hash(e)))

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":"))
                    + "\n" for e in examples).encode("utf-8")
    fileio.write_bytes(out_path, lines)

    stage_counts: dict[str, int] = {}
    for e in examples:
        stage_counts[e.get("stage", "")] = \
            stage_counts.get(e.get("stage", ""), 0) + 1
    return {"ok": True, "path": str(out_path), "examples": len(examples),
            "stages": stage_counts, "tier": "compact", "format": "sharegpt"}


__all__ = ["DATASET_FORMATS", "DatasetFilter", "DatasetReport",
           "build_dataset",
           "CURRICULUM_STAGES", "build_decomposition_curriculum",
           "export_decomposition_curriculum"]
