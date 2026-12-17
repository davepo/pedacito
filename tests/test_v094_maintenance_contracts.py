"""WP13 (P2): maintenance parser, indexing and diagnostic consistency.

Covers the four v0.9.4 maintenance contracts:
* `prune --keep-events` retention (explicit zero vs omitted config default,
  and protection of the active/today event stream);
* literal CJK lookup in the SQLite FTS path and the in-memory BM25 path;
* scorecard schema v1/v2 validation shared by the renderer and producers;
* teacher-profile validation on `distill --dry-run`.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import evalrun, events, index as index_mod, scorecard  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito.cli import build_parser, cmd_models, main  # noqa: E402
from pedacito.index_store import IndexStore  # noqa: E402


# --------------------------------------------------------------- 1. prune ---
def _event_files(root: Path, names: list[str]) -> Path:
    d = root / ".pedacito" / "events"
    d.mkdir(parents=True, exist_ok=True)
    for name in names:
        (d / name).write_text("{}\n", encoding="utf-8")
    return d


def _prune_file(tmp_path: Path, keep_events: int | None = None) -> Path:
    path = tmp_path / f"cfg-{keep_events}.toml"
    lines = ["vram_gb = 8", "log_sessions = false"]
    if keep_events is not None:
        lines.append(f"keep_events = {keep_events}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_events_prune_zero_keeps_all_and_current_is_protected(tmp_path):
    d = _event_files(tmp_path, [
        "20200101-000000-1.jsonl",
        "20200102-000000-1.jsonl",
        "20200103-000000-1.jsonl",
    ])
    assert events.prune(tmp_path, 0) == 0
    assert len(list(d.glob("*.jsonl"))) == 3
    # `None` (omitted retention) is also a no-op, never a crash.
    assert events.prune(tmp_path, None) == 0
    assert len(list(d.glob("*.jsonl"))) == 3
    # The explicitly supplied current stream survives even with an old date.
    current = d / "20200103-000000-1.jsonl"
    assert events.prune(tmp_path, 1, current=current) == 2
    assert list(d.glob("*.jsonl")) == [current]
    assert events.prune(tmp_path, 1, current=current, dry_run=True) == 0


def test_prune_cli_explicit_zero_overrides_config_retention(tmp_path, monkeypatch,
                                                            capsys):
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    _event_files(proj, [f"2020010{i}-000000-1.jsonl" for i in range(1, 6)])
    cfg = _prune_file(tmp_path, keep_events=2)

    args = build_parser().parse_args([
        "prune", str(proj), "--config", str(cfg), "--keep-events", "0"])
    assert args.keep_events == 0
    assert main(["prune", str(proj), "--config", str(cfg),
                 "--keep-events", "0"]) == 0
    capsys.readouterr()
    assert len(list((proj / ".pedacito" / "events").glob("*.jsonl"))) == 5

    # Omitted --keep-events uses configured keep_events (2), keeping the
    # protected current-day file plus its budget of newest old files.
    today = datetime.now().strftime("%Y%m%d")
    current = proj / ".pedacito" / "events" / f"{today}-120000-1.jsonl"
    current.write_text("{}\n", encoding="utf-8")
    assert main(["prune", str(proj), "--config", str(cfg)]) == 0
    capsys.readouterr()
    remaining = sorted(p.name for p in
                       (proj / ".pedacito" / "events").glob("*.jsonl"))
    assert current.name in remaining
    assert "20200104-000000-1.jsonl" not in remaining
    assert len(remaining) == 2  # protected current file + newest old file

    # A dry run reports the event count without unlinking.
    cfg3 = _prune_file(tmp_path, keep_events=1)
    before = sorted(p.name for p in
                    (proj / ".pedacito" / "events").glob("*.jsonl"))
    assert main(["prune", str(proj), "--config", str(cfg3),
                 "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would remove: 0 session(s)" in out
    assert sorted(p.name for p in
                  (proj / ".pedacito" / "events").glob("*.jsonl")) == before


# ----------------------------------------------------------------- 2. CJK ---
def test_literal_cjk_lookup_in_memory_and_sqlite_fts(tmp_path):
    (tmp_path / "i18n.py").write_text(
        'GREETING = "你好世界"\n'
        'TOKYO = "東京の天気"\n'
        'SEOUL = "한국어 테스트"\n',
        encoding="utf-8",
    )
    idx = index_mod.build([str(tmp_path)], config_mod.Config(), client=None,
                          root=tmp_path, summarise=False, verbose=False)
    for query, expected in (("世界", "i18n.py"), ("你好", "i18n.py"),
                            ("天気", "i18n.py"), ("테스트", "i18n.py")):
        hits = idx.search(query, limit=5)
        assert hits, query
        assert hits[0][1].file == expected
    # Not a contiguous substring: literal CJK must not match across chars.
    assert idx.search("界你", limit=5) == []
    assert idx.search("存在しない語", limit=5) == []

    # Reloaded lazy Index goes through IndexStore.search_fts.
    loaded = index_mod.Index.load(tmp_path)
    assert loaded is not None
    for query in ("世界", "天気", "테스트"):
        hits = loaded.search(query, limit=5)
        assert any(c.file == "i18n.py" for _s, c in hits), query

    with IndexStore(tmp_path, read_only=True) as store:
        for query in ("世界", "天気", "테스트"):
            hits = store.search_fts(query, limit=5)
            assert any(c.file == "i18n.py" for _s, c in hits), query
        assert store.search_fts("界你", limit=5) == []


def test_literal_cjk_lookup_in_chunk_metadata_and_like_fallback(tmp_path):
    from pedacito.chunker import Chunk
    from pedacito.search import BM25Index

    chunk = Chunk(
        file="src/中文.py", qualname="問候", kind="function",
        start=1, end=2, signature="def 問候()", docline="返回問候語",
        summary="", lex=["你好世界"], sha="x", source="",
    )
    bm = BM25Index([chunk])
    assert bm.query("問候")
    assert bm.query("世界")
    assert not bm.query("界你")

    with IndexStore(tmp_path) as store:
        store.upsert_file(
            "src/中文.py", [chunk], file_hash="h", mtime_ns=1, size=1,
            imports=[], file_summary="",
        )
        store._fts5_enabled = False
        store._drop_fts()
    with IndexStore(tmp_path, read_only=True) as store:
        hits = store.search_fts("世界", limit=5)
        assert any("你好世界" in c.lex and c.qualname == "問候"
                   for _s, c in hits)


# ----------------------------------------------------------- 3. scorecard ---
def _v2_card() -> dict:
    rows = []
    for task in evalrun.TASKS:
        row = {
            "id": task.id, "kind": task.kind, "repeat": 0, "seed": 7,
            "passed": False, "failure": "wrong file", "located": 0.0,
            "repair_calls": 0, "prompt_tokens": 100,
            "completion_tokens": 20, "seconds": 1.0,
        }
        if task.kind == "edit":
            row["first_apply_clean"] = False
            row["tests_ok"] = False if task.test_cmd else None
        rows.append(row)
    meta = {
        "harness_version": "0.4.0", "model": "model-v2", "provider": "test",
        "profile_hash": "a" * 64, "tokenizer": evalrun.TOKEN_PROVENANCE,
        "environment": {"os": "test"}, "seeds": [7],
        "disable_thinking": False,
        "taxonomy_version": evalrun.TAXONOMY_VERSION,
        "metrics_version": evalrun.METRICS_VERSION,
    }
    return evalrun.make_scorecard(rows, metadata=meta)


def test_scorecard_validates_and_renders_both_schema_versions(tmp_path):
    v2 = _v2_card()
    assert scorecard.validate_scorecard(v2) == []
    md = scorecard.render_scorecard_markdown(v2)
    md.encode("ascii")
    assert "schema v2" in md and "model-v2" in md
    assert "| Stratum |" in md and "edit_format" in md
    out = tmp_path / "v2.json"
    scorecard.write_scorecard(out, v2)
    assert scorecard.load_scorecard(out) == v2

    # A v1 card with open-ended band names still validates and renders in
    # canonical tier order.
    band_card = {
        "schema_version": 1, "generated_at": "", "pedacito_version": "",
        "tiers": ["<=14b", "hosted"], "languages": ["python", "go"],
        "entries": [
            {"tier": "hosted", "model": "h", "language": "go",
             "tasks_total": 0, "tasks_passed": 0, "pass_rate": 0.0,
             "first_apply_clean_rate": 0.0, "median_tokens": 0,
             "median_seconds": 0.0, "kv_cache_hit_pct": 0.0},
            {"tier": "<=14b", "model": "s", "language": "python",
             "tasks_total": 1, "tasks_passed": 1, "pass_rate": 1.0,
             "first_apply_clean_rate": 1.0, "median_tokens": 10,
             "median_seconds": 1.0, "kv_cache_hit_pct": 50.0},
        ],
    }
    assert scorecard.validate_scorecard(band_card) == []
    rendered = scorecard.render_scorecard_markdown(band_card)
    assert rendered.index("4b-9b") < rendered.index("hosted-frontier")

    # Invalid cards of either version are rejected by the same entry point.
    malformed_v2 = dict(v2)
    malformed_v2.pop("rows")
    assert scorecard.validate_scorecard(malformed_v2)
    bad_version = dict(band_card, schema_version=True)
    assert scorecard.validate_scorecard(bad_version)


# ------------------------------------------------------------- 4. distill ---
@pytest.fixture()
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "home" / "config.toml")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    (tmp_path / "home").mkdir()
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)
    return tmp_path / "home" / "config.toml"


def _distill_args(root: Path, teacher: str) -> SimpleNamespace:
    return SimpleNamespace(
        teacher_profile=teacher, task=["a"], max_cost=1.0, dry_run=True,
        json=False, config=None, profile=None, root=str(root))


def test_distill_dry_run_validates_teacher_profile(tmp_path,
                                                   isolated_config, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    isolated_config.write_text(
        'vram_gb = 8\n'
        '[profiles.teacher]\n'
        'model = "teacher-model"\n'
        'base_url = "https://api.example.invalid/v1"\n',
        encoding="utf-8",
    )
    assert cmd_models._cmd_distill(_distill_args(proj, "teacher")) == 0
    out = capsys.readouterr().out
    assert "Dry run: would distill 1 task(s)" in out
    assert not (proj / ".pedacito" / "trajectories").exists()

    assert cmd_models._cmd_distill(
        _distill_args(proj, "missing-teacher")) == 2
    err = capsys.readouterr().err
    assert "missing-teacher" in err and "No profile named" in err
    assert not (proj / ".pedacito" / "trajectories").exists()
