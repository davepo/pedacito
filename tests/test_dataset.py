from __future__ import annotations

import json
from pathlib import Path

import pytest

from pedacito import dataset


def _record(path: Path, *, messages=None, verified=True, task_hash="task",
            edit_format="quote", **metadata):
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "metadata": {"verify_passed": verified, "task_hash": task_hash,
                     "edit_format": edit_format, **metadata},
        "messages": messages or [
            {"role": "user", "content": "Please make a change"},
            {"role": "assistant", "content": "Done"},
        ],
    }
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_build_dataset_discovers_project_trajectories_and_splits(tmp_path):
    source = tmp_path / "project"
    traj_dir = source / ".pedacito" / "trajectories"
    for index in range(40):
        _record(
            traj_dir / f"{index}.json", task_hash=f"task-{index}",
            messages=[{"role": "user", "content": f"Task {index}"},
                      {"role": "assistant", "content": f"Answer {index}"}])
    out = tmp_path / "out"

    report = dataset.build_dataset([source], out)

    assert report.source_count == 40
    assert report.kept_count == 40
    assert report.train_count + report.val_count == 40
    assert report.val_count > 0
    assert Path(report.train_path).name == "train.jsonl"
    assert Path(report.val_path).name == "val.jsonl"
    assert len((out / "train.jsonl").read_text(encoding="utf-8").splitlines()) \
        == report.train_count
    assert len((out / "val.jsonl").read_text(encoding="utf-8").splitlines()) \
        == report.val_count


def test_build_dataset_filters_unverified_duplicates_and_quality(tmp_path):
    source = tmp_path / "traces"
    _record(source / "verified.json", task_hash="verified")
    _record(source / "unverified.json", verified=None)
    _record(source / "duplicate.json", task_hash="other")
    _record(source / "wrong_format.json", task_hash="wrong",
            edit_format="anchor")
    _record(source / "short.json",
            messages=[{"role": "user", "content": "Only one turn"}])
    output = tmp_path / "out"

    report = dataset.build_dataset(
        [source], output, filt=dataset.DatasetFilter(
            val_ratio=0, edit_formats=("quote",), min_turns=2))

    assert report.kept_count == 1
    assert report.dropped_unverified == 1
    assert report.dropped_duplicate == 1
    assert report.dropped_other == 2
    assert report.train_count == 1
    assert report.val_count == 0


def test_build_dataset_redacts_every_message_string(tmp_path, monkeypatch):
    import pedacito.dataset as dataset_module

    source = _record(
        tmp_path / "record.json",
        messages=[
            {"role": "user", "content": "token = sk-abcdefghijklmnopqrstuvwxyz123456"},
            {"role": "assistant", "content": "Safe"},
        ])
    monkeypatch.setattr(dataset_module.safety, "redact",
                        lambda text: text.replace("sk-", "[MASK]-"))

    report = dataset.build_dataset(
        [source], tmp_path / "out",
        filt=dataset.DatasetFilter(val_ratio=0))

    serialized = (tmp_path / "out" / "train.jsonl").read_text(
        encoding="utf-8")
    assert report.redactions > 0
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in serialized
    assert "[MASK]" in serialized


def test_build_dataset_drops_when_scanner_finds_residual_secret(tmp_path,
                                                               monkeypatch):
    import pedacito.dataset as dataset_module

    class Finding:
        secret = "RESIDUAL"
        raw_match = "RESIDUAL"

    source = _record(
        tmp_path / "record.json",
        messages=[{"role": "user", "content": "RESIDUAL"},
                  {"role": "assistant", "content": "answer"}])
    monkeypatch.setattr(dataset_module.safety, "redact", lambda text: text)
    monkeypatch.setattr(
        dataset_module.security, "scan_text_for_secrets",
        lambda text: [Finding()] if "RESIDUAL" in text
        or "[REDACTED]" in text else [])

    report = dataset.build_dataset(
        [source], tmp_path / "out",
        filt=dataset.DatasetFilter(val_ratio=0))

    assert report.kept_count == 0
    assert report.dropped_secret == 1


@pytest.mark.parametrize("fmt", dataset.DATASET_FORMATS)
def test_formats_preserve_quality_and_tool_metadata(tmp_path, fmt):
    source = _record(
        tmp_path / "source.json", task_hash="stable",
        messages=[
            {"role": "user", "content": "Use the tool"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call-1", "type": "function",
                 "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call-1", "content": "result"},
            {"role": "assistant", "content": "Done"},
        ])

    dataset.build_dataset([source], tmp_path / "out", fmt=fmt,
                          filt=dataset.DatasetFilter(val_ratio=0))
    payload = json.loads((tmp_path / "out" / "train.jsonl")
                         .read_text(encoding="utf-8"))
    if fmt == "sharegpt":
        messages = payload["conversations"]
        assert messages[0]["from"] == "human"
        assert messages[1]["tool_calls"][0]["id"] == "call-1"
        assert messages[2]["tool_call_id"] == "call-1"
    else:
        messages = payload["messages"]
        assert messages[1]["tool_calls"][0]["id"] == "call-1"
        assert messages[2]["tool_call_id"] == "call-1"
    assert payload["metadata"]["verify_passed"] is True


def test_explicit_json_source_and_invalid_format(tmp_path):
    source = _record(tmp_path / "one.json")
    with pytest.raises(ValueError, match="unsupported"):
        dataset.build_dataset([source], tmp_path / "out", fmt="bogus")
    report = dataset.build_dataset([source], tmp_path / "out",
                                   filt=dataset.DatasetFilter(val_ratio=0))
    assert report.source_count == 1


def test_bad_json_is_reported_as_dropped_other(tmp_path):
    source = tmp_path / "traces"
    source.mkdir()
    (source / "bad.json").write_text("{", encoding="utf-8")
    report = dataset.build_dataset([source], tmp_path / "out")
    assert report.source_count == 1
    assert report.dropped_other == 1
