#!/usr/bin/env python3
"""WP-9900 negative-control tests for the Plan 10 v0.9.9 dogfood harness.

Fast (stdlib + pytest only, loopback networking at most, no GPU, no Chrome,
no live drivers).  Proves the v0.9.9 Stage 1.5 ``SH-Orchestrated`` contracts:

* ``sh_orchestrated`` validators fail fast on 3,000-token truncation
  (outbound ``max_tokens`` clamp), ``finish_reason="length"`` recovery
  failures, ``child_id=""`` / missing-role receipts, non-strict or wrong
  $5.00 cost caps, ``[REDACTED]`` path corruptions in ``events/*.jsonl``,
  duplicate ``subagent_*`` events and zero/absent ``sessions.db`` turn
  tokens/cost.
* The O04 composite check (``validate_o04_artifacts``) fails fast in the
  documented order (live DOM -> strict cap -> sessions -> receipts ->
  events -> subagent dedup).
* The dry-run plan carries O01-O05, 3 distinct loopback hosted mocks, $0
  spend, bare ``env -u TMPDIR -u TEMP -u TMP`` and the strict $5.00 cap;
  a missing wheel/pdc is an honest BLOCKED, never a false PASS.
* ``fast_runner`` wires Stage 1.5 ``sh_orchestrated`` (single stage and
  inside ``--stage all``) without breaking the existing stages.
* v0.9.9 case registration: ``lanes_nongpu`` R6-099-protect-bare /
  R8-099-supervise, ``gate0`` G0.1/G0.4 v0.9.9 markers, ``lane_gpu_visual``
  dry-run ``v099_cases`` with ``MODEL_LOAD_BUDGET == 2`` preserved and
  ``sh_interactive`` prior wheel 0.9.9 (Plan 11 rolled the I05 prior wheel
  forward) + T01-T03 v0.9.9 assertions.
* Release metadata 0.9.10 consistency and EN/ES docs parity.

ASCII-only and cp1252-safe by construction.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import re
import sqlite3
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
DOGFOOD = REPO / "scripts" / "dogfood"

_LOADED: dict = {}

# Stdlib-only contract for sh_orchestrated.py (Plan 10 requirement: the
# driver imports only the Python standard library; desktop_cdp.py is loaded
# by path at runtime, never as a top-level import).
_STDLIB_IMPORTS = {
    "__future__", "argparse", "glob", "hashlib", "importlib", "json", "os",
    "re", "shutil", "signal", "socket", "sqlite3", "subprocess", "sys",
    "threading", "time", "tomllib", "urllib", "http", "pathlib", "typing",
}


def load_script(name: str):
    """Import ``scripts/dogfood/<name>.py`` by path (cached per process)."""
    if name in _LOADED:
        return _LOADED[name]
    path = DOGFOOD / f"{name}.py"
    assert path.is_file(), f"script not landed yet: {path}"
    spec = importlib.util.spec_from_file_location(f"wp9900_{name}", path)
    module = importlib.util.module_from_spec(spec)
    saved_path = list(sys.path)
    saved_dwb = sys.dont_write_bytecode
    sys.path.insert(0, str(DOGFOOD))
    sys.dont_write_bytecode = True  # keep scripts/dogfood/__pycache__ clean
    try:
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_dwb
    _LOADED[name] = module
    return module


def script_source(name: str) -> str:
    return (DOGFOOD / f"{name}.py").read_text(encoding="utf-8",
                                              errors="replace")


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def _big_output_text() -> str:
    """~3,600 words -> >=3,500 approximate tokens for recovery checks."""
    return "word " * 3600


# =========================================================================
# 1. sh_orchestrated module contract: constants, aliases, stdlib-only
# =========================================================================
def test_sh_orchestrated_stage_constants():
    orch = load_script("sh_orchestrated")
    assert orch.STAGE == "sh_orchestrated"
    assert orch.CASE_IDS == ("O01", "O02", "O03", "O04", "O05")
    assert orch.ORCHESTRATION_IDS == orch.CASE_IDS
    assert orch.ORCHESTRATED_IDS == orch.CASE_IDS
    assert orch.O_CASE_IDS == orch.CASE_IDS
    assert orch.TIME_BUDGET_S <= 600.0, "Stage 1.5 budget must be <=10 min"
    assert orch.MAX_SPEND_USD == 5.0, "strict $5.00 session cap"
    assert orch.MAX_SPEND_CAP_USD == 5.0
    assert orch.STRICT_CAP_USD == 5.0
    assert orch.MIN_HOSTED_MAX_TOKENS == 8192, "never the 3,000 clamp"
    assert orch.MOCK_SERVER_COUNT == 3, "3 distinct loopback hosted mocks"
    assert orch.BARE_ENV_UNSET == ("TMPDIR", "TEMP", "TMP")
    assert orch.SECRET_CANARY and "sk-" in orch.SECRET_CANARY


def test_sh_orchestrated_validator_aliases_are_identical():
    orch = load_script("sh_orchestrated")
    assert orch.validate_max_tokens is orch.validate_hosted_max_tokens
    assert orch.check_hosted_max_tokens is orch.validate_hosted_max_tokens
    assert orch.validate_length_truncation_recovery is \
        orch.validate_length_recovery
    assert orch.validate_child_attribution is orch.validate_receipt_attribution
    assert orch.validate_sessions_db_turns is orch.validate_sessions_turns
    assert orch.validate_sessions_db is orch.validate_sessions_turns
    assert orch.validate_events_redaction_jsonl is orch.validate_events_redaction
    assert orch.validate_events_no_redacted_paths is orch.validate_events_redaction
    assert orch.validate_no_redacted_paths is orch.validate_events_redaction
    assert orch.validate_events_paths is orch.validate_events_redaction
    assert orch.validate_events_local_paths is orch.validate_events_redaction
    assert orch.validate_events_jsonl is orch.validate_events_redaction
    assert orch.validate_receipts is orch.validate_receipt_attribution
    assert orch.validate_receipts_dir is orch.validate_receipt_attribution
    assert orch.validate_subagent_event_dedup is \
        orch.validate_no_duplicate_subagent_events
    assert orch.validate_subagent_lifecycle_dedup is \
        orch.validate_no_duplicate_subagent_events
    assert orch.validate_worktree_cleanup is orch.validate_no_leaked_worktrees
    assert orch.validate_live_gui_telemetry is orch.validate_live_telemetry_dom
    for name in orch.__all__:
        assert hasattr(orch, name), f"__all__ entry missing: {name}"


def test_sh_orchestrated_imports_stdlib_only():
    tree = ast.parse(script_source("sh_orchestrated"))
    for node in ast.walk(tree):
        mods: list[str] = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import -> would be a package import
                pytest.fail(f"relative import found: {node.module}")
            mods = [(node.module or "").split(".")[0]]
        for mod in mods:
            root = mod.split(".")[0]
            assert root in _STDLIB_IMPORTS, (
                f"sh_orchestrated must stay stdlib-only, found {mod!r}")
            assert not root.startswith("pedacito"), (
                "candidate code must never be imported at module level")
    # desktop_cdp is loaded by path only (no top-level import of it)
    src = script_source("sh_orchestrated")
    assert "desktop_cdp.py" in src and "_load_desktop_cdp" in src


# =========================================================================
# 2. Negative controls: 3,000-token truncation / max_tokens clamp
# =========================================================================
def test_validate_hosted_max_tokens_passes_when_unclamped():
    orch = load_script("sh_orchestrated")
    check = orch.validate_hosted_max_tokens

    # bare int, string, dict and nested body shapes all understood
    ok, msg = check(8192)
    assert ok is True and "8192" in msg, msg
    ok, msg = check("16384")
    assert ok is True, msg
    ok, msg = check({"max_tokens": 8192})
    assert ok is True, msg
    ok, msg = check({"body": {"max_tokens": 12000}})
    assert ok is True, msg
    ok, msg = check([{"max_tokens": 8192}, {"body": {"max_tokens": 9000}}])
    assert ok is True, msg
    # custom minimum still enforced
    ok, msg = check(3000, minimum=2000)
    assert ok is True, msg


def test_validate_hosted_max_tokens_fails_fast_on_3000_clamp():
    orch = load_script("sh_orchestrated")
    check = orch.validate_hosted_max_tokens

    # the legacy 3,000 clamp must fail fast with a clear reason
    ok, msg = check({"max_tokens": 3000})
    assert ok is False
    assert "clamped" in msg.lower() and "3000" in msg, msg
    # one clamped request inside an otherwise healthy list still fails
    ok, msg = check([{"max_tokens": 8192}, {"max_tokens": 3000}])
    assert ok is False and "clamped" in msg.lower(), msg
    # string-typed clamp also caught
    ok, msg = check({"body": {"max_tokens": "3000"}})
    assert ok is False, msg
    # default minimum is the 8,192 floor, never 3,000
    sig_min = inspect.signature(check).parameters["minimum"].default
    assert sig_min == orch.MIN_HOSTED_MAX_TOKENS == 8192


def test_validate_hosted_max_tokens_fails_closed_on_missing():
    orch = load_script("sh_orchestrated")
    check = orch.validate_hosted_max_tokens
    for bad in (None, [], {}, {"other": 1}, {"max_tokens": True}):
        ok, msg = check(bad)
        assert ok is False, f"expected fail-closed for {bad!r}: {msg}"
    ok, msg = check(None)
    assert "no outbound" in msg.lower(), msg


# =========================================================================
# 3. Negative controls: finish_reason="length" recovery failures
# =========================================================================
def test_validate_length_recovery_passes_with_evidence(tmp_path):
    orch = load_script("sh_orchestrated")
    check = orch.validate_length_recovery

    out = tmp_path / "generated_report.py"
    out.write_text(_big_output_text(), encoding="utf-8")

    # bounded recovery events + full recovered output -> ok
    ok, msg = check([{"kind": "truncation_retry"},
                     {"kind": "output_budget_escalated"}],
                    output_path=out, min_tokens=3500)
    assert ok is True, msg
    assert "3500" in msg, msg
    # output file alone is authoritative when no events were recorded
    ok, msg = check(None, output_path=out, min_tokens=3500)
    assert ok is True, msg
    # a recovered truncation_retry with will_retry unset is not terminal
    ok, msg = check({"kind": "truncated_turn", "will_retry": True},
                    output_path=out, min_tokens=3500)
    assert ok is True, msg


def test_validate_length_recovery_fails_fast_on_terminal_truncation(tmp_path):
    orch = load_script("sh_orchestrated")
    check = orch.validate_length_recovery
    out = tmp_path / "generated_report.py"
    out.write_text(_big_output_text(), encoding="utf-8")

    # terminal truncation without bounded recovery -> fail fast
    ok, msg = check([{"kind": "truncated_turn", "will_retry": False}],
                    output_path=out)
    assert ok is False and "terminal" in msg.lower(), msg
    # stop_reason truncated/output_cap without retry or recovery -> fail fast
    ok, msg = check([{"stop_reason": "truncated"}], output_path=out)
    assert ok is False and "terminal" in msg.lower(), msg
    ok, msg = check([{"stop_reason": "output_cap", "recovered": False}],
                    output_path=out)
    assert ok is False and "terminal" in msg.lower(), msg
    # stop_reason output_cap WITH recovery evidence -> ok
    ok, msg = check([{"stop_reason": "output_cap", "recovered": True}],
                    output_path=out)
    assert ok is True, msg


def test_validate_length_recovery_fails_fast_on_missing_or_small_output(
        tmp_path):
    orch = load_script("sh_orchestrated")
    check = orch.validate_length_recovery

    # events supplied but no recovery evidence and no output -> fail fast
    ok, msg = check([{"kind": "run_start"}])
    assert ok is False and "recovery" in msg.lower(), msg
    # nothing supplied at all -> fail fast
    ok, msg = check(None)
    assert ok is False and "no length recovery" in msg.lower(), msg
    # recovery evidence but the written output file is missing -> fail fast
    ok, msg = check([{"kind": "truncation_retry"}],
                    output_path=tmp_path / "never_written.py")
    assert ok is False and "missing" in msg.lower(), msg
    # recovered output far below the >3,500-token write -> fail fast
    small = tmp_path / "small.py"
    small.write_text("word " * 100, encoding="utf-8")
    ok, msg = check([{"kind": "truncation_retry"}], output_path=small,
                    min_tokens=3500)
    assert ok is False and "too small" in msg.lower(), msg


# =========================================================================
# 4. Negative controls: receipts with child_id="" / missing role attribution
# =========================================================================
def test_validate_receipt_attribution_passes_with_real_attribution():
    orch = load_script("sh_orchestrated")
    check = orch.validate_receipt_attribution

    ok, msg = check({"by_child": {"child-impl": {"cost_usd": 0.10}},
                     "by_role": {"implementer": {"cost_usd": 0.10}}})
    assert ok is True, msg
    # entries-style receipts with child_id + worker role
    ok, msg = check({"entries": [
        {"child_id": "c1", "role": "implementer"},
        {"child_id": "c2", "role": "verifier"}]})
    assert ok is True, msg


def test_validate_receipt_attribution_fails_fast_on_empty_or_missing():
    orch = load_script("sh_orchestrated")
    check = orch.validate_receipt_attribution

    # no receipts at all -> fail fast
    ok, msg = check(None)
    assert ok is False and "no billing receipt" in msg.lower(), msg
    ok, msg = check([])
    assert ok is False, msg
    # by_child keyed by "" (the child_id="" defect) -> fail fast
    ok, msg = check({"by_child": {"": {"cost_usd": 0.1}},
                     "by_role": {"implementer": {"cost_usd": 0.1}}})
    assert ok is False and "empty child_id" in msg.lower(), msg
    # only root/coordinator buckets -> no real delegation attribution
    ok, msg = check({"by_child": {"root": {"cost_usd": 0.1}},
                     "by_role": {"coordinator": {"cost_usd": 0.1}}})
    assert ok is False and "child_id" in msg.lower(), msg
    # by_role with an empty/blank label key is a violation even when entries
    # carry real worker roles (fail-fast, not best-effort)
    ok, msg = check({"by_child": {"c1": {}}, "by_role": {"  ": {}}})
    assert ok is False and "role" in msg.lower(), msg
    # entries-only attribution with an empty by_role bucket still passes
    ok, msg = check({"by_child": {"c1": {}}, "by_role": {},
                     "entries": [{"child_id": "c1", "role": "implementer"}]})
    assert ok is True, msg


def test_validate_receipt_attribution_fails_fast_on_entry_role_violations():
    orch = load_script("sh_orchestrated")
    check = orch.validate_receipt_attribution

    # child entry with missing role -> fail fast
    ok, msg = check({"entries": [{"child_id": "c1", "role": ""}]})
    assert ok is False and "role" in msg.lower(), msg
    # child entry attributed to the coordinator role -> fail fast
    ok, msg = check({"entries": [{"child_id": "c1", "role": "coordinator"}]})
    assert ok is False, msg
    # child entry with empty child_id and is_child -> fail fast
    ok, msg = check({"entries": [{"child_id": "", "role": "",
                                  "is_child": True}]})
    assert ok is False and "empty child_id and role" in msg.lower(), msg


def test_validate_receipt_attribution_reads_receipt_directory(tmp_path):
    orch = load_script("sh_orchestrated")
    check = orch.validate_receipt_attribution
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    (receipts / "run-1.json").write_text(json.dumps({
        "by_child": {"child-impl": {"cost_usd": 0.1}},
        "by_role": {"implementer": {"cost_usd": 0.1}}}), encoding="utf-8")
    (receipts / "run-2.json").write_text(json.dumps({
        "entries": [{"child_id": "c2", "role": "verifier"}]}),
        encoding="utf-8")
    ok, msg = check(receipts)
    assert ok is True, msg
    assert "implementer" in msg and "verifier" in msg, msg
    # empty directory -> fail fast
    empty = tmp_path / "empty-receipts"
    empty.mkdir()
    ok, msg = check(empty)
    assert ok is False and "no billing receipt" in msg.lower(), msg


# =========================================================================
# 5. Negative controls: sessions.db turns with zero/absent tokens or cost
# =========================================================================
def test_validate_sessions_turns_passes_with_metered_rows():
    orch = load_script("sh_orchestrated")
    check = orch.validate_sessions_turns

    ok, msg = check([{"tokens_in": 120, "tokens_out": 340,
                      "cost_usd": 0.012}])
    assert ok is True, msg
    # mixed rows: at least one fully metered row is sufficient
    ok, msg = check([{"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0},
                     {"tokens_in": 90, "tokens_out": 10, "cost_usd": 0.001}])
    assert ok is True, msg


def test_validate_sessions_turns_fails_fast_on_zero_or_absent_usage():
    orch = load_script("sh_orchestrated")
    check = orch.validate_sessions_turns

    # empty turns table -> fail fast
    ok, msg = check([])
    assert ok is False and "empty" in msg.lower(), msg
    # zero tokens/cost everywhere -> fail fast
    ok, msg = check([{"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}])
    assert ok is False and "non-zero" in msg.lower(), msg
    # absent keys (None/missing) count as zero -> fail fast
    ok, msg = check([{"tokens_in": None, "tokens_out": None,
                      "cost_usd": None}])
    assert ok is False, msg
    # partial metering (tokens but no cost) -> fail fast
    ok, msg = check([{"tokens_in": 100, "tokens_out": 50, "cost_usd": 0.0}])
    assert ok is False, msg
    # garbage input -> fail closed
    ok, msg = check(42)
    assert ok is False and "supplied" in msg.lower(), msg


def _make_turns_db(path: Path, *, with_usage: bool = True) -> None:
    if path.exists():
        path.unlink()
    con = sqlite3.connect(str(path))
    try:
        if with_usage:
            con.execute("CREATE TABLE turns (id TEXT, "
                        "tokens_in INTEGER, tokens_out INTEGER, "
                        "cost_usd REAL)")
            con.execute(
                "INSERT INTO turns VALUES (?,?,?,?)",
                ("t1", 120, 340, 0.012))
        else:
            con.execute("CREATE TABLE turns (id TEXT, model TEXT)")
            con.execute("INSERT INTO turns VALUES (?,?)", ("t1", "m1"))
        con.commit()
    finally:
        con.close()


def test_validate_sessions_turns_reads_synthetic_db(tmp_path):
    orch = load_script("sh_orchestrated")
    check = orch.validate_sessions_turns

    db = tmp_path / "sessions.db"
    _make_turns_db(db)
    ok, msg = check(db)
    assert ok is True, msg
    # directory input resolves <dir>/.pedacito/sessions.db
    proj = tmp_path / "proj"
    (proj / ".pedacito").mkdir(parents=True)
    _make_turns_db(proj / ".pedacito" / "sessions.db")
    ok, msg = check(proj)
    assert ok is True, msg

    # missing db -> fail fast
    ok, msg = check(tmp_path / "nope.db")
    assert ok is False and "missing" in msg.lower(), msg
    # db without usage columns -> fail fast
    bad = tmp_path / "bad.db"
    _make_turns_db(bad, with_usage=False)
    ok, msg = check(bad)
    assert ok is False and "missing usage columns" in msg.lower(), msg
    # db with a turns table that has only zero rows -> fail fast
    zero = tmp_path / "zero.db"
    con = sqlite3.connect(str(zero))
    try:
        con.execute("CREATE TABLE turns (id TEXT, tokens_in INTEGER, "
                    "tokens_out INTEGER, cost_usd REAL)")
        con.execute("INSERT INTO turns VALUES (?,?,?,?)", ("t1", 0, 0, 0.0))
        con.commit()
    finally:
        con.close()
    ok, msg = check(zero)
    assert ok is False and "non-zero" in msg.lower(), msg


# =========================================================================
# 6. Negative controls: [REDACTED] path corruptions + secret leaks in events
# =========================================================================
def test_validate_events_redaction_passes_with_literal_paths():
    orch = load_script("sh_orchestrated")
    check = orch.validate_events_redaction

    records = [
        {"kind": "tool_call", "tool": "read_file",
         "file": "/mnt/hdd/projects/pedacito/app.py"},
        {"kind": "shell", "cmd": "cat /mnt/hdd/projects/pedacito/app.py"},
        {"kind": "git", "cwd": "/repo/demo", "detail": "git -C /repo/demo"},
    ]
    ok, msg = check(records,
                    forbidden_secrets=(orch.SECRET_CANARY,),
                    required_paths=("/mnt/hdd/projects/pedacito/app.py",))
    assert ok is True, msg
    assert "0 [REDACTED]" in msg, msg


def test_validate_events_redaction_fails_fast_on_path_corruption():
    orch = load_script("sh_orchestrated")
    check = orch.validate_events_redaction

    # path key holding [REDACTED] -> fail fast
    ok, msg = check([{"kind": "tool_call", "file": "[REDACTED]/app.py"}])
    assert ok is False and "corruption" in msg.lower(), msg
    # path-like shell text corruption -> fail fast
    ok, msg = check([{"kind": "shell", "cmd": "cat [REDACTED]/x.py"}])
    assert ok is False and "corruption" in msg.lower(), msg
    ok, msg = check([{"kind": "shell", "cmd": "git -C [REDACTED] status"}])
    assert ok is False and "corruption" in msg.lower(), msg
    # slash-adjacent corruption -> fail fast
    ok, msg = check([{"kind": "note", "detail": "/mnt/x/[REDACTED]/y"}])
    assert ok is False and "corruption" in msg.lower(), msg
    # key=value corruption spelling -> fail fast
    ok, msg = check([{"kind": "note", "detail": "path: [REDACTED]"}])
    assert ok is False and "corruption" in msg.lower(), msg
    # nested structures are scanned too
    ok, msg = check([{"kind": "job", "effects": [{"target": "[REDACTED]/f"}]}])
    assert ok is False and "corruption" in msg.lower(), msg


def test_validate_events_redaction_fails_fast_on_secret_leak_and_missing():
    orch = load_script("sh_orchestrated")
    check = orch.validate_events_redaction

    # secret canary surviving local scrub -> fail fast
    ok, msg = check([{"kind": "note", "text": f"key {orch.SECRET_CANARY}"}],
                    forbidden_secrets=(orch.SECRET_CANARY,))
    assert ok is False and "secret" in msg.lower(), msg
    # required literal path lost -> fail fast
    ok, msg = check([{"kind": "tool_call", "file": "/other/app.py"}],
                    required_paths=("/repo/app.py",))
    assert ok is False and "lost literal path" in msg.lower(), msg
    # no events at all -> fail fast (never a false pass)
    ok, msg = check(None)
    assert ok is False and "no events" in msg.lower(), msg
    ok, msg = check([])
    assert ok is False, msg


def test_validate_events_redaction_reads_jsonl_files(tmp_path):
    orch = load_script("sh_orchestrated")
    check = orch.validate_events_redaction
    events = tmp_path / ".pedacito" / "events"
    events.mkdir(parents=True)
    (events / "run-1.jsonl").write_text(
        json.dumps({"kind": "tool_call", "file": "/repo/app.py"}) + "\n"
        + "\n", encoding="utf-8")
    # project-directory input resolves <dir>/.pedacito/events/*.jsonl
    ok, msg = check(tmp_path, forbidden_secrets=("sk-must-not-appear",))
    assert ok is True, msg
    # same records via a direct jsonl file path
    ok, msg = check(events / "run-1.jsonl")
    assert ok is True, msg
    # corrupt the file on disk -> fail fast on the corrupted artifact
    (events / "run-1.jsonl").write_text(
        json.dumps({"kind": "shell", "cmd": "rm [REDACTED]/important"}) + "\n",
        encoding="utf-8")
    ok, msg = check(tmp_path)
    assert ok is False and "corruption" in msg.lower(), msg


# =========================================================================
# 7. Negative controls: duplicate subagent_* events + leaked worktrees
# =========================================================================
def test_validate_no_duplicate_subagent_events_passes_when_unique():
    orch = load_script("sh_orchestrated")
    check = orch.validate_no_duplicate_subagent_events
    ok, msg = check([
        {"kind": "subagent_start", "child_id": "c1", "run_id": "r1"},
        {"kind": "subagent_finished", "child_id": "c1", "run_id": "r1"},
        {"kind": "subagent_start", "child_id": "c2", "run_id": "r1"},
        {"kind": "run_start"},  # non-subagent kinds are ignored
    ])
    assert ok is True and "0 duplicates" in msg, msg
    # distinct run ids for the same child are NOT duplicates
    ok, msg = check([
        {"kind": "subagent_start", "child_id": "c1", "run_id": "r1"},
        {"kind": "subagent_start", "child_id": "c1", "run_id": "r2"},
    ])
    assert ok is True, msg


def test_validate_no_duplicate_subagent_events_fails_fast():
    orch = load_script("sh_orchestrated")
    check = orch.validate_no_duplicate_subagent_events

    # duplicated subagent_start for the same child/run -> fail fast
    ok, msg = check([
        {"kind": "subagent_start", "child_id": "c1", "run_id": "r1"},
        {"kind": "subagent_start", "child_id": "c1", "run_id": "r1"},
    ])
    assert ok is False and "duplicate" in msg.lower(), msg
    # duplicated subagent_finished pair -> fail fast
    ok, msg = check([
        {"kind": "subagent_finished", "child_id": "c1", "run_id": "r1"},
        {"kind": "subagent_finished", "child_id": "c1", "run_id": "r1"},
    ])
    assert ok is False and "duplicate" in msg.lower(), msg
    # no subagent lifecycle events at all -> fail fast
    ok, msg = check([{"kind": "run_start"}, {"kind": "finish"}])
    assert ok is False and "no subagent" in msg.lower(), msg
    # nothing recorded -> fail fast
    ok, msg = check(None)
    assert ok is False and "no event records" in msg.lower(), msg


def test_validate_no_leaked_worktrees():
    orch = load_script("sh_orchestrated")
    check = orch.validate_no_leaked_worktrees

    # root worktree only + allowed branches -> ok
    ok, msg = check(None, worktree_output="worktree /repo\n",
                    branch_output="main\n")
    assert ok is True, msg
    ok, msg = check(None, worktree_output="worktree /repo\n",
                    branch_output="master\ndev/v0.9.9\n",
                    allowed_branches=("main", "master", "dev/v0.9.9"))
    assert ok is True, msg
    # an extra worktree entry -> leak
    ok, msg = check(None,
                    worktree_output="worktree /repo\nworktree /repo/sub-1\n",
                    branch_output="main\n")
    assert ok is False and "leaked" in msg.lower(), msg
    # orphan branch outside the allowlist -> leak
    ok, msg = check(None, worktree_output="worktree /repo\n",
                    branch_output="main\npedacito/sub-abc\n")
    assert ok is False and "branch:pedacito/sub-abc" in msg, msg


# =========================================================================
# 8. Negative controls: live telemetry DOM + strict cost cap
# =========================================================================
def test_validate_live_telemetry_dom_passes_midrun():
    orch = load_script("sh_orchestrated")
    check = orch.validate_live_telemetry_dom

    ok, msg = check({"running": True, "tokens": 1234, "cost_usd": 0.42})
    assert ok is True and "1234" in msg, msg
    # raw DOM text with token + USD figures
    ok, msg = check({"running": True,
                     "text": "12,345 tokens   $0.87 incl. subagents"})
    assert ok is True, msg
    # string snapshot (bytes-safe) also understood
    ok, msg = check("running 900 tokens cost $0.10")
    assert ok is True, msg


def test_validate_live_telemetry_dom_fails_fast():
    orch = load_script("sh_orchestrated")
    check = orch.validate_live_telemetry_dom

    # not mid-run -> fail fast
    ok, msg = check({"running": False, "tokens": 1234, "cost_usd": 0.42})
    assert ok is False and "mid-run" in msg.lower(), msg
    # zero tokens -> fail fast
    ok, msg = check({"running": True, "tokens": 0, "cost_usd": 0.42})
    assert ok is False and "token" in msg.lower(), msg
    # zero USD cost -> fail fast
    ok, msg = check({"running": True, "tokens": 1234, "cost_usd": 0.0})
    assert ok is False and "cost" in msg.lower(), msg
    # no snapshot at all -> fail closed
    ok, msg = check(42)
    assert ok is False and "no live telemetry" in msg.lower(), msg


def test_validate_strict_cost_cap_passes_at_5_usd():
    orch = load_script("sh_orchestrated")
    check = orch.validate_strict_cost_cap

    ok, msg = check({"strict_cost_budget": True, "max_cost_usd": 5.0,
                     "budget_mode": "strict"})
    assert ok is True and "5.00" in msg, msg
    # nested job/receipt payloads understood
    ok, msg = check({"job": {"strict": True, "cap_usd": 5.0}})
    assert ok is True, msg
    # a list with one valid strict payload passes
    ok, msg = check([{"budget_mode": "advisory"},
                     {"strict_cost_budget": True, "budget_cap_usd": 5.0}])
    assert ok is True, msg
    # default expectation is the $5.00 cap
    sig = inspect.signature(check).parameters["expected_cap"].default
    assert sig == orch.MAX_SPEND_USD == 5.0


def test_validate_strict_cost_cap_fails_fast_on_downgrade():
    orch = load_script("sh_orchestrated")
    check = orch.validate_strict_cost_cap

    # advisory/0.0 downgrade -> fail fast
    ok, msg = check({"strict_cost_budget": True, "max_cost_usd": 0.0})
    assert ok is False and ("missing or zero" in msg.lower()
                            or "advisory" in msg.lower()), msg
    ok, msg = check({"max_cost_usd": 5.0})
    assert ok is False and "downgraded" in msg.lower(), msg
    # explicit advisory mode -> fail fast
    ok, msg = check({"strict_cost_budget": True, "budget_mode": "advisory",
                     "max_cost_usd": 5.0})
    assert ok is False and "downgraded" in msg.lower(), msg
    # wrong cap value (not $5.00) -> fail fast
    ok, msg = check({"strict_cost_budget": True, "max_cost_usd": 10.0})
    assert ok is False and "expected" in msg.lower(), msg
    # garbage payloads fail closed
    ok, msg = check("not-a-dict")
    assert ok is False, msg
    ok, msg = check([{"budget_mode": "advisory", "max_cost_usd": 5.0}])
    assert ok is False and "no strict-cap payload" in msg.lower(), msg


# =========================================================================
# 9. Composite O04 fail-fast order
# =========================================================================
def _good_o04_artifacts(tmp_path: Path) -> dict:
    out = tmp_path / "recovered.py"
    out.write_text(_big_output_text(), encoding="utf-8")
    db = tmp_path / "sessions.db"
    _make_turns_db(db)
    return {
        "live_snapshot": {"running": True, "tokens": 5000, "cost_usd": 0.9},
        "cap_payload": {"strict_cost_budget": True, "max_cost_usd": 5.0,
                        "budget_mode": "strict"},
        "sessions_db": db,
        "receipts": {"by_child": {"child-impl": {}},
                     "by_role": {"implementer": {}}},
        "events": [
            {"kind": "tool_call", "file": "/repo/app.py"},
            {"kind": "subagent_start", "child_id": "c1", "run_id": "r1"},
            {"kind": "subagent_finished", "child_id": "c1", "run_id": "r1"},
        ],
        "forbidden_secrets": ("sk-do-not-leak",),
        "required_paths": ("/repo/app.py",),
    }


def test_validate_o04_artifacts_passes_when_all_proofs_hold(tmp_path):
    orch = load_script("sh_orchestrated")
    ok, msg = orch.validate_o04_artifacts(**_good_o04_artifacts(tmp_path))
    assert ok is True, msg
    for name in ("live_dom", "strict_cap", "sessions_turns",
                 "receipt_attribution", "events_redaction",
                 "subagent_dedup"):
        assert name in msg, f"composite detail missing {name}: {msg}"


def test_validate_o04_artifacts_fails_fast_per_defect(tmp_path):
    orch = load_script("sh_orchestrated")

    def expect_prefix(kwargs: dict, prefix: str) -> None:
        ok, msg = orch.validate_o04_artifacts(**kwargs)
        assert ok is False, msg
        assert msg.startswith(prefix + ":"), msg

    # zero live tokens -> live_dom fails first
    bad = _good_o04_artifacts(tmp_path)
    bad["live_snapshot"] = {"running": True, "tokens": 0, "cost_usd": 0.9}
    expect_prefix(bad, "live_dom")
    # non-strict cap
    bad = _good_o04_artifacts(tmp_path)
    bad["cap_payload"] = {"strict_cost_budget": False, "max_cost_usd": 5.0}
    expect_prefix(bad, "strict_cap")
    # zero turns
    bad = _good_o04_artifacts(tmp_path)
    bad["sessions_db"] = []
    expect_prefix(bad, "sessions_turns")
    # child_id="" receipts
    bad = _good_o04_artifacts(tmp_path)
    bad["receipts"] = {"by_child": {"": {}}, "by_role": {"coordinator": {}}}
    expect_prefix(bad, "receipt_attribution")
    # [REDACTED] path corruption
    bad = _good_o04_artifacts(tmp_path)
    bad["events"] = [{"kind": "tool_call", "file": "[REDACTED]/app.py"}]
    expect_prefix(bad, "events_redaction")
    # duplicate subagent events (redaction still clean)
    bad = _good_o04_artifacts(tmp_path)
    bad["events"] = [
        {"kind": "tool_call", "file": "/repo/app.py"},
        {"kind": "subagent_start", "child_id": "c1", "run_id": "r1"},
        {"kind": "subagent_start", "child_id": "c1", "run_id": "r1"},
    ]
    expect_prefix(bad, "subagent_dedup")
    # documented order: live_dom is checked before strict_cap
    bad = _good_o04_artifacts(tmp_path)
    bad["live_snapshot"] = {"running": True, "tokens": 0, "cost_usd": 0.0}
    bad["cap_payload"] = {"max_cost_usd": 0.0}
    ok, msg = orch.validate_o04_artifacts(**bad)
    assert ok is False and msg.startswith("live_dom:"), msg
    # no artifacts at all -> fail fast
    ok, msg = orch.validate_o04_artifacts()
    assert ok is False and "no o04 artifacts" in msg.lower(), msg


# =========================================================================
# 10. sh_orchestrated dry-run plan + honest BLOCKED preflight
# =========================================================================
def test_sh_orchestrated_dry_run_plan_contract(tmp_path):
    orch = load_script("sh_orchestrated")
    plan = orch.run("", str(tmp_path / "scratch"), pdc="pdc",
                    python=sys.executable, out_dir=str(tmp_path / "out"),
                    dry_run=True)
    assert plan.get("dry_run") is True
    assert plan.get("stage") == "sh_orchestrated"
    assert plan.get("stage_label") == "SH-Orchestrated"
    # O01-O05 plan coverage
    assert plan.get("case_ids") == ["O01", "O02", "O03", "O04", "O05"]
    assert plan.get("cases") == ["O01", "O02", "O03", "O04", "O05"]
    assert plan.get("orchestration_ids") == ["O01", "O02", "O03", "O04",
                                             "O05"]
    # 3 distinct loopback hosted mocks, $0 spend
    assert plan.get("mock_server_count") == 3
    assert plan.get("hosted_mock_servers") == 3
    assert plan.get("spend_usd") == 0.0 and plan.get("cost_usd") == 0.0
    # strict $5.00 cap advertised everywhere
    assert plan.get("max_spend_usd") == 5.0
    assert plan.get("max_spend_cap_usd") == 5.0
    assert plan.get("strict_cap_usd") == 5.0
    # bare env -u TMPDIR -u TEMP -u TMP
    assert plan.get("bare_env") is True
    assert plan.get("bare_env_unset") == ["TMPDIR", "TEMP", "TMP"]
    # loopback-only, GPU-free, within the <=10 min budget
    assert plan.get("loopback_only") is True
    assert plan.get("gpu_required") is False and plan.get("gpu_safe") is True
    assert plan.get("time_budget_s") <= 600.0
    assert plan.get("cleanup_all_owned_processes") is True
    cleanup = plan.get("cleanup") or {}
    assert cleanup.get("owned_processes") is True and cleanup.get("mocks") \
        is True and cleanup.get("ports") is True


def test_sh_orchestrated_preflight_is_honest_blocked(tmp_path):
    orch = load_script("sh_orchestrated")
    # missing pdc executable: every case is an honest BLOCKED, never PASS
    res = orch.run("", str(tmp_path / "scratch"), pdc=str(tmp_path / "no-pdc"),
                   python=sys.executable, out_dir=str(tmp_path / "out"))
    assert res.get("verdict") == "BLOCKED", res.get("verdict")
    assert res.get("ok") is True  # no FAIL: blocked is not a failure
    assert [c["id"] for c in res["cases"]] == ["O01", "O02", "O03", "O04",
                                               "O05"]
    assert all(c["status"] == "BLOCKED" for c in res["cases"]), res["cases"]
    assert all("preflight blocked" in c["detail"] for c in res["cases"])
    # missing candidate wheel is also an honest BLOCKED
    if sys.platform == "win32":
        # CreateProcess cannot run a POSIX shebang script; use a real PE
        # executable (--version exits 0) to exercise the missing-wheel path.
        pdc = Path(sys.executable)
    else:
        pdc = tmp_path / "bin" / "pdc"
        pdc.parent.mkdir(parents=True)
        pdc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        pdc.chmod(0o755)
    res2 = orch.run(str(tmp_path / "missing.whl"), str(tmp_path / "scratch"),
                    pdc=str(pdc), python=sys.executable,
                    out_dir=str(tmp_path / "out2"))
    assert res2.get("verdict") == "BLOCKED", res2.get("verdict")
    assert all(c["status"] == "BLOCKED" for c in res2["cases"])
    assert any("wheel unavailable" in c["detail"] for c in res2["cases"])


def test_sh_orchestrated_isolated_env_bare_and_key_stripping(tmp_path,
                                                             monkeypatch):
    orch = load_script("sh_orchestrated")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-hosted-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real-deepseek")
    monkeypatch.setenv("PYTHONPATH", "/host/pythonpath")
    monkeypatch.setenv("PEDACITO_SOMETHING", "1")
    monkeypatch.setenv("TMPDIR", "/host/tmpdir")

    root = tmp_path / "iso"
    env = orch.isolated_env(root, pdc=str(tmp_path / "bin" / "pdc"),
                            python=sys.executable, bare_tmp=True)
    # bare env: TMPDIR/TEMP/TMP fully unset (env -u TMPDIR -u TEMP -u TMP)
    for key in ("TMPDIR", "TEMP", "TMP"):
        assert key not in env, f"{key} must be unset under bare_tmp"
    # hosted API keys and python env never leak into the driver env
    for key in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        assert key not in env
    assert "PYTHONPATH" not in env
    # host PEDACITO_* vars stripped; only the driver's own safety pins remain
    ped_keys = {k for k in env if k.startswith("PEDACITO_")}
    assert ped_keys == {"PEDACITO_CHECK_FOR_UPDATES",
                        "PEDACITO_AUTO_REFRESH_MODEL_CATALOG"}, ped_keys
    assert env.get("PEDACITO_CHECK_FOR_UPDATES") == "0"
    # dead-loopback proxies + loopback-only no_proxy
    assert env["HTTP_PROXY"] == "http://127.0.0.1:9"
    assert "127.0.0.1" in env["NO_PROXY"]
    # private XDG/HOME isolation
    assert Path(env["HOME"]) == root / "home"
    assert Path(env["XDG_CONFIG_HOME"]) == root / "xdg-config"
    # non-bare mode keeps a private writable TMPDIR
    env2 = orch.isolated_env(tmp_path / "iso2", pdc="pdc",
                             python=sys.executable, bare_tmp=False)
    assert Path(env2["TMPDIR"]) == tmp_path / "iso2" / "tmp"


# =========================================================================
# 11. Three distinct loopback hosted mocks ($0, loopback only)
# =========================================================================
def _chat_post(base_url: str, model: str, max_tokens: int) -> dict:
    body = json.dumps({"model": model, "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": "ping"}]}
                      ).encode("utf-8")
    req = urllib.request.Request(
        base_url + "/chat/completions", data=body,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def test_loopback_hosted_mocks_are_three_distinct_loopback_servers(tmp_path):
    orch = load_script("sh_orchestrated")
    mocks = [orch.LoopbackHostedMock(tmp_path / name, name,
                                     models=(f"orch-{name}",))
             for name in ("coord", "impl", "verify")]
    try:
        assert orch.MOCK_SERVER_COUNT == 3
        assert len({m.port for m in mocks}) == 3, "mocks must use distinct ports"
        assert len({m.base_url for m in mocks}) == 3
        for m in mocks:
            assert m.base_url.startswith("http://127.0.0.1:")
            assert m.root_url.startswith("http://127.0.0.1:")
        # one real loopback chat completion per mock (still $0 spend)
        for m in mocks:
            payload = _chat_post(m.base_url, m.models[0], 8192)
            assert payload["choices"][0]["finish_reason"] == "stop"
            assert payload["usage"]["total_tokens"] > 0
            ok, detail = orch.validate_hosted_max_tokens(m.chat_requests())
            assert ok is True, detail
        # a 3,000-token clamp observed on a mock fails the O03 contract
        _chat_post(mocks[0].base_url, mocks[0].models[0], 3000)
        ok, detail = orch.validate_hosted_max_tokens(mocks[0].chat_requests())
        assert ok is False and "clamped" in detail.lower(), detail
    finally:
        for m in mocks:
            assert m.stop() is True, f"mock {m.name} port not closed"


# =========================================================================
# 12. fast_runner Stage 1.5 wiring (single stage + --stage all)
# =========================================================================
def _fr_namespace(tmp_path: Path, stage: str) -> SimpleNamespace:
    return SimpleNamespace(
        wheel="", scratch_root=str(tmp_path / "scratch"),
        expected_version="", expected_sha256="", min_free_gb=15.0,
        shared_venv=None, run_dir=None, stage=stage, no_evidence=True,
        json=True, negative_control="", lanes_timeout=120.0,
        gate0_timeout=120.0, prior_wheel="", lemonade_offline=None)


def _fake_stage_module(name: str, log: list, payload: dict,
                       fn_name: str = "run"):
    calls: list = []

    def stage_fn(**kwargs):
        calls.append(kwargs)
        log.append(name)
        res = dict(payload)
        res.setdefault("stage", name)
        return res

    mod = SimpleNamespace(__file__="", **{fn_name: stage_fn})
    mod._calls = calls
    return mod


def test_fast_runner_exposes_sh_orchestrated_stage(tmp_path, monkeypatch):
    fr = load_script("fast_runner")
    assert "sh_orchestrated" in fr.STAGES
    assert "sh-orchestrated" in fr.STAGES
    # existing stages preserved unchanged
    for stage in ("preflight", "gate0", "lanes", "gpu", "sh", "all"):
        assert stage in fr.STAGES, f"existing stage lost: {stage}"

    src = script_source("fast_runner")
    assert '_run_helper("sh_orchestrated", "run",' in src
    assert '"results-sh-orchestrated.json"' in src
    # Stage 1.5 runs after Stage D inside --stage all and is part of the
    # aggregate verdict + first-failure attribution
    i_sh = src.index('_run_helper("sh_interactive", "run"')
    i_orch = src.index('_run_helper("sh_orchestrated", "run"', i_sh)
    assert 'and orch_res.get("ok")' in src[i_orch:]
    assert "for res in (lanes_res, gpu_res, sh_res, orch_res):" in src

    # dynamic: the sh_orchestrated stage routes through the real helper
    log: list = []
    payload = {"ok": True, "stage": "sh_orchestrated",
               "cases": [{"id": "O01", "ok": True, "status": "PASS"}]}
    mod = _fake_stage_module("sh_orchestrated", log, payload)
    monkeypatch.setattr(fr, "preflight",
                        lambda wheel, scratch, **kw: {
                            "ok": True, "run_dir": str(tmp_path / "run"),
                            "pdc": "pdc", "python": sys.executable,
                            "version": "0.9.9", "wheel_sha256": "abc123",
                            "shared_venv": None, "evidence_dir": ""})
    monkeypatch.setattr(fr, "_import_sibling", lambda name: mod)
    rc, res = fr.execute_stages(_fr_namespace(tmp_path, "sh_orchestrated"))
    assert rc == 0 and res.get("ok") is True, res
    assert log == ["sh_orchestrated"]
    assert mod._calls, "stage run() was never invoked"
    kwargs = mod._calls[0]
    assert Path(kwargs["out_dir"]).name == "run"
    assert (tmp_path / "run" / "results-sh-orchestrated.json").is_file()


def test_fast_runner_all_stage_includes_orchestrated_last(tmp_path,
                                                          monkeypatch):
    fr = load_script("fast_runner")
    log: list = []
    ok_payload = {"ok": True, "cases": [{"id": "X", "ok": True}]}
    gate_mod = _fake_stage_module("gate0", log, ok_payload, "run_gate0")
    lanes_mod = _fake_stage_module("lanes_nongpu", log, ok_payload, "run_lanes")
    gpu_mod = _fake_stage_module("lane_gpu_visual", log, ok_payload)
    sh_mod = _fake_stage_module("sh_interactive", log, ok_payload)
    orch_mod = _fake_stage_module("sh_orchestrated", log, ok_payload)
    modules = {"gate0": gate_mod, "lanes_nongpu": lanes_mod,
               "lane_gpu_visual": gpu_mod, "sh_interactive": sh_mod,
               "sh_orchestrated": orch_mod}
    monkeypatch.setattr(fr, "preflight",
                        lambda wheel, scratch, **kw: {
                            "ok": True, "run_dir": str(tmp_path / "run"),
                            "pdc": "pdc", "python": sys.executable,
                            "version": "0.9.9", "wheel_sha256": "abc123",
                            "shared_venv": None, "evidence_dir": ""})
    monkeypatch.setattr(fr, "_import_sibling",
                        lambda name: modules[name])
    # never touch the real host Lemonade state
    monkeypatch.setattr(
        fr, "lemonade_offline_state",
        lambda **kw: {"available": False, "offline": None, "error": ""})

    rc, res = fr.execute_stages(_fr_namespace(tmp_path, "all"))
    assert rc == 0, res
    assert res.get("ok") is True, res
    # Stage 1.5 runs last, after Stage D, without the GPU lock gate
    assert log == ["gate0", "lanes_nongpu", "lane_gpu_visual",
                   "sh_interactive", "sh_orchestrated"], log
    stages = [s.get("stage") for s in res.get("stages") or []]
    assert "sh_orchestrated" in stages

    # an orchestrated-stage failure flips the aggregate verdict and is
    # reported as the first failure (backward compat: other stages ok)
    log.clear()
    bad_orch = _fake_stage_module("sh_orchestrated", log, {
        "ok": False, "stage": "sh_orchestrated", "cases": [],
        "first_failure": {"id": "O04", "detail": "events corrupted"}})
    modules["sh_orchestrated"] = bad_orch
    rc2, res2 = fr.execute_stages(_fr_namespace(tmp_path, "all"))
    assert rc2 == 1
    assert res2.get("ok") is False
    ff = res2.get("first_failure") or {}
    assert ff.get("id") == "O04", res2.get("first_failure")


# =========================================================================
# 13. v0.9.9 case registration: lanes_nongpu (R6-099 / R8-099)
# =========================================================================
def test_lanes_nongpu_v099_case_registration():
    lanes = load_script("lanes_nongpu")
    worker = lanes.LaneWorker
    b1 = inspect.getsource(worker._b1)
    b2 = inspect.getsource(worker._b2)
    b3 = inspect.getsource(worker._b3)

    assert '"R6-099-protect-bare"' in b1, "B1 must register R6-099-protect-bare"
    assert '"R8-099-supervise"' in b3, "B3 must register R8-099-supervise"
    # v0.9.8 registrations preserved (backward compatibility)
    assert '"R6-098-diagnose"' in b1 and '"R7-098-cost-bench"' in b1
    assert '"R11-098-skills"' in b2
    assert '"R5-098-loops"' in b3 and '"R12-098-intel-bench"' in b3

    # R6-099 contract: bare-env protect-config, surrogate creds, 5s async,
    # fast sensors, brokered external move/delete + denylist + bwrap block
    low1 = b1.lower()
    for token in ("protect-config", "surrogate", "async", "sensor",
                  "external_move", "external_delete", "bwrap", "denylist",
                  "tmpdir"):
        assert token in low1, f"R6-099 missing {token!r}"
    # R8-099 contract: issue-to-PR, read-only Critic, Observe/Silence,
    # SIM recipes, Rule-to-Sensor, dry-run imports
    low3 = b3.lower()
    for token in ("issue", "critic", "observe", "silence", "recipe",
                  "promote-sensor", "import"):
        assert token in low3, f"R8-099 missing {token!r}"


# =========================================================================
# 14. v0.9.9 markers: gate0 G0.1 / G0.4
# =========================================================================
def _gate0_runner_class(gate):
    return next(v for v in vars(gate).values()
                if isinstance(v, type) and hasattr(v, "case_g01"))


def test_gate0_v099_markers_registered():
    gate = load_script("gate0")
    full = script_source("gate0")
    # G0.1-G0.5 case table preserved
    for cid in ("G0.1", "G0.2", "G0.3", "G0.4", "G0.5"):
        assert f'("{cid}",' in full, f"{cid} not registered in run_gate0"
    cls = _gate0_runner_class(gate)

    # G0.1: WP-9900A/B 2-intent composer + Essential Settings + onboarding
    g01 = inspect.getsource(cls.case_g01)
    assert "_open_essential_settings(" in g01, \
        "G0.1 must open the WP-9900B Essential Settings view"
    for sel in ("#intentBar", "#intentBuild", "#intentPlan", "#powerOptions"):
        assert sel in g01, f"G0.1 missing 2-intent composer probe {sel}"
    assert "2-intent" in g01.lower()
    assert "already installed locally" in g01.lower(), \
        "G0.1 must verify honest 'Already installed locally' copy"
    assert "fits vram" in g01.lower(), "G0.1 must verify VRAM/RAM fit badge"

    # G0.4: WP-9902A live mid-run telemetry + events local-path preservation
    g04 = inspect.getsource(cls.case_g04)
    assert "_send_prompt_with_live_sample(" in g04, \
        "G0.4 must sample live telemetry while the run is active"
    assert "GATE0_LIVE_TEL" in g04
    assert "SECRET_CANARY" in g04, "G0.4 must keep the secret canary check"
    assert "[REDACTED]" in g04, \
        "G0.4 must fail on [REDACTED] path corruption in events/*.jsonl"
    assert "path_corrupt" in g04 or "REDACTED" in g04
    # the live sample must be non-zero tokens AND USD before G0.4 can pass
    assert "live_sample" in g04 and "GateFailure" in g04


# =========================================================================
# 15. lane_gpu_visual v0.9.9 dry-run plan (2-load budget preserved)
# =========================================================================
def test_lane_gpu_visual_dry_run_plan_v099(tmp_path):
    lane = load_script("lane_gpu_visual")
    plan = lane.run("", str(tmp_path), pdc="pdc", python=sys.executable,
                    out_dir=str(tmp_path / "stage-c"), dry_run=True)
    assert plan.get("dry_run") is True
    assert plan.get("stage") == "gpu"
    # hard 2-load GPU discipline preserved from v0.9.8
    assert lane.MODEL_LOAD_BUDGET == 2
    assert plan.get("model_load_budget") == 2

    # v0.9.9 cases folded into Window 1
    v099 = set(plan.get("v099_cases") or [])
    assert v099 == {"R1-099-zeroconfig", "R3-099-sessionbar",
                    "R13-099-newuser"}, plan.get("v099_cases")
    cases = plan.get("cases") or []
    for cid in ("R1-099-zeroconfig", "R3-099-sessionbar", "R13-099-newuser"):
        assert cid in cases, f"dry-run cases missing {cid}"
    # v0.9.8 plan surface preserved (backward compatibility)
    v098 = set(plan.get("v098_cases") or [])
    for cid in ("R3-098-rates", "R5-098-loops", "R1-098-polish",
                "R13-098-newuser", "gp1-error-control", "gp1-cancel",
                "gp7-final-coding-check"):
        assert cid in v098 and cid in cases, f"v098 surface lost: {cid}"
    assert plan.get("blind_case_id") == "R13-098-newuser"
    assert plan.get("blind_case_id_099") == "R13-099-newuser"

    # R13-099 blind fresh-user pass keeps the hard 4B-only boundary
    assert lane.R13_099_CASE_ID == "R13-099-newuser"
    assert lane.R13_099_4B_ONLY_RULE in lane.R13_099_NEWUSER_TASK
    assert lane.blind_prompt_has_4b_only_rule_099(
        lane.R13_099_NEWUSER_TASK) is True
    assert lane.blind_prompt_has_4b_only_rule_099("explore freely") is False
    assert plan.get("blind_prompt_hint_free_099") is True
    assert plan.get("blind_prompt_safety_4b_only_099") is True
    assert plan.get("first_screen_png_099") == "r13-099-first-screen.png"

    # GPU serialization guards preserved
    assert plan.get("lemonade_offline_guard") is True
    assert plan.get("first_paint_capture_guard") is True
    assert "removed" in str(
        (plan.get("gpu_lock") or {}).get("auto_resume_timers", "")).lower()


# =========================================================================
# 16. sh_interactive: I05 prior wheel 0.9.9 + T01-T03 v0.9.9 assertions
# =========================================================================
def test_sh_interactive_prior_wheel_and_v099_assertions(tmp_path):
    sh = load_script("sh_interactive")
    # I05 upgrades from the PUBLISHED v0.9.9 wheel (v0.9.10 candidate);
    # Plan 11 rolled the prior-wheel contract forward from 0.9.8 to 0.9.9
    # and pinned the published wheel SHA-256 prefix fail-closed.
    assert sh.PRIOR_WHEEL_VERSION == "0.9.9"
    assert sh.PRIOR_WHEEL_SHA256_PREFIX == (
        "b38feb9ebd109bfe8026fe546e7a7f4e0571c0e304851ce362a07e6fed53abb0")

    plan = sh.run("", str(tmp_path), pdc="pdc", python=sys.executable,
                  out_dir=str(tmp_path / "stage-d"), dry_run=True)
    assert plan.get("dry_run") is True
    assert plan.get("stage") == "sh"
    for cid in ("I01", "I02", "I03", "I04", "I05"):
        assert cid in (plan.get("isolation_ids") or []), cid
    for cid in ("T01", "T02", "T03", "T04", "T05"):
        assert cid in (plan.get("case_ids") or []), cid
    assert plan.get("prior_wheel_version") == "0.9.9"
    assert "0.9.9" in str(plan.get("prior_wheel_note", ""))
    assert plan.get("prior_wheel_sha256_prefix") == \
        sh.PRIOR_WHEEL_SHA256_PREFIX

    # v0.9.9 assertion map for T01-T03 advertised in the dry-run plan
    va = plan.get("v099_assertions") or {}
    assert set(va.keys()) == {"T01", "T02", "T03"}, va
    assert "composer" in va["T01"].lower() or "2-intent" in va["T01"].lower()
    assert "event" in va["T02"].lower() or "sensor" in va["T02"].lower()
    assert "inbox" in va["T03"].lower() or "comparison" in va["T03"].lower()

    # T01: v0.9.8 rates kept + v0.9.9 default 2-intent composer check
    t01 = inspect.getsource(sh._case_t01)
    assert "_case_t01_rates(" in t01 and "v0.9.8" in t01
    assert "_gui_composer_default_check(" in t01 and "v0.9.9" in t01
    # T02: v0.9.9 events local-path preservation + WP-9904 sensor surface
    t02 = inspect.getsource(sh._case_t02)
    assert "v0.9.8" in t02 and "_loop_evidence(" in t02
    assert "events_corrupted" in t02 and "[REDACTED]" in t02
    assert "rules" in t02 and "sensors" in t02
    # T03: v0.9.9 unified Project Inbox + attempt comparison
    t03 = inspect.getsource(sh._case_t03)
    assert "v0.9.8" in t03 and '"--loop", "direct"' in t03
    assert "inbox" in t03 and "compare" in t03
    # I05 references the prior wheel version constant (0.9.9 contract)
    i05 = inspect.getsource(sh._case_i05)
    assert "PRIOR_WHEEL_VERSION" in i05
    assert "PRIOR_WHEEL_SHA256_PREFIX" in i05


# =========================================================================
# 17. Release metadata 0.9.10 consistency + EN/ES docs parity
# =========================================================================
def test_release_metadata_version_0910_consistent():
    pyproject = _read("pyproject.toml")
    assert re.search(r'^version = "0\.9\.10"$', pyproject, re.M), \
        "pyproject.toml must declare version 0.9.10"
    init_src = _read("pedacito/__init__.py")
    assert re.search(r'__version__ = "0\.9\.10"', init_src, re.M)
    sw = _read("pedacito/gui/static/sw.js")
    assert re.search(r"const PED_VERSION = '0\.9\.10';", sw), \
        "offline-shell service worker cache must track 0.9.10"
    # license untouched by the version bump
    assert 'license = "AGPL-3.0-only"' in pyproject


def test_changelog_and_readme_v0910_sections():
    changelog = _read("CHANGELOG.md")
    # exact dated prerelease heading (em dash via escape: ASCII-safe source)
    assert re.search(r"^## v0\.9\.10 \u2014 2026-12-31 \(Prerelease\)$",
                     changelog, re.M), "missing v0.9.10 prerelease heading"
    for wp in ("WP-91000", "WP-91001A", "WP-91001B", "WP-9903",
               "WP-9905A", "WP-9905B", "WP-91002A", "WP-91002B",
               "WP-91003", "WP-91004"):
        assert wp in changelog, f"CHANGELOG v0.9.10 missing {wp}"
    assert "prerelease candidate" in changelog
    assert "SH-Orchestrated" in changelog
    # no false final-release claim in the new section
    section = changelog.split("## v0.9.9")[0]
    assert "pending" in section.lower()
    # historical v0.9.9 release notes remain present
    assert re.search(r"^## v0\.9\.9 \u2014 2026-12-28 \(Prerelease\)$",
                     changelog, re.M), "missing historical v0.9.9 heading"
    for wp in ("WP-9900", "WP-9901", "WP-9902", "WP-9904", "WP-9906"):
        assert wp in changelog, f"CHANGELOG history missing {wp}"

    en = _read("README.md")
    es = _read("README.es.md")
    assert "## What's new in 0.9.10" in en
    assert "## Novedades en 0.9.10" in es
    # previous-release details range rolled forward to v0.9.9 in both locales
    assert "<summary>Previous releases (v0.3.0 \u2013 v0.9.9)</summary>" in en
    assert "<summary>Versiones anteriores (v0.3.0 \u2013 v0.9.9)</summary>" \
        in es
    # v0.9.9, v0.9.8 and v0.9.7 history sections preserved
    assert "## What's new in 0.9.9" in en and "## Novedades en 0.9.9" in es
    assert "## What's new in 0.9.8" in en and "## Novedades en 0.9.8" in es
    assert "## What's new in 0.9.7" in en and "## Novedades en 0.9.7" in es

    # current 0.9.10 docs sections and historical v0.9.9 sections remain
    historical_docs = {
        "docs/ARCHITECTURE.md": "## v0.9.9 architecture additions",
        "docs/CONFIG.md": "## v0.9.9 settings and guardrails",
        "docs/SECURITY.md": "## v0.9.9 trust boundaries",
        "docs/SKILLS_AND_TOOLS.md": "## v0.9.9 project recipes, sensors "
                                    "and imports",
        "docs/USAGE.md": "## v0.9.9 daily workflows",
        "docs/es/ARCHITECTURE.md": "## A\u00f1adidos de arquitectura "
                                   "de v0.9.9",
        "docs/es/CONFIG.md": "## Ajustes y guardias de v0.9.9",
        "docs/es/SECURITY.md": "## L\u00edmites de confianza de v0.9.9",
        "docs/es/SKILLS_AND_TOOLS.md": "## Recetas de proyecto, sensores "
                                       "e importaciones de v0.9.9",
        "docs/es/USAGE.md": "## Flujos diarios de v0.9.9",
    }
    for rel, heading in historical_docs.items():
        assert heading in _read(rel), f"{rel} missing history {heading!r}"
    current_docs = {
        "docs/ARCHITECTURE.md": "## v0.9.10 architecture additions",
        "docs/CONFIG.md": "## v0.9.10 settings and guardrails",
        "docs/SECURITY.md": "## v0.9.10 trust boundaries",
        "docs/SKILLS_AND_TOOLS.md": "## v0.9.10 extensions, LoRA adapters "
                                    "and IDE/MCP parity",
        "docs/USAGE.md": "## v0.9.10 daily workflows",
        "docs/es/ARCHITECTURE.md": "## A\u00f1adidos de arquitectura "
                                   "de v0.9.10",
        "docs/es/CONFIG.md": "## Ajustes y guardias de v0.9.10",
        "docs/es/SECURITY.md": "## L\u00edmites de confianza de v0.9.10",
        "docs/es/SKILLS_AND_TOOLS.md": "## Extensiones, adaptadores LoRA "
                                       "y paridad IDE/MCP de v0.9.10",
        "docs/es/USAGE.md": "## Flujos diarios de v0.9.10",
    }
    for rel, heading in current_docs.items():
        assert heading in _read(rel), f"{rel} missing {heading!r}"


def test_docs_en_es_v099_parity():
    # EN and ES docs must carry matching v0.9.9 sections (unicode escaped
    # to keep this test file ASCII-only).
    en_headings = {
        "docs/ARCHITECTURE.md": "## v0.9.9 architecture additions",
        "docs/CONFIG.md": "## v0.9.9 settings and guardrails",
        "docs/SECURITY.md": "## v0.9.9 trust boundaries",
        "docs/SKILLS_AND_TOOLS.md": "## v0.9.9 project recipes, sensors "
                                    "and imports",
        "docs/USAGE.md": "## v0.9.9 daily workflows",
    }
    es_headings = {
        "docs/es/ARCHITECTURE.md": "## A\u00f1adidos de arquitectura "
                                   "de v0.9.9",
        "docs/es/CONFIG.md": "## Ajustes y guardias de v0.9.9",
        "docs/es/SECURITY.md": "## L\u00edmites de confianza de v0.9.9",
        "docs/es/SKILLS_AND_TOOLS.md": "## Recetas de proyecto, sensores "
                                       "e importaciones de v0.9.9",
        "docs/es/USAGE.md": "## Flujos diarios de v0.9.9",
    }
    for rel, heading in en_headings.items():
        assert heading in _read(rel), f"{rel} missing {heading!r}"
    for rel, heading in es_headings.items():
        assert heading in _read(rel), f"{rel} missing {heading!r}"
    # key v0.9.9 contract tokens present on both sides of the hosted-output
    # budget and external-ops docs (EN/ES parity)
    for rel in ("docs/CONFIG.md", "docs/es/CONFIG.md"):
        text = _read(rel)
        assert "8192" in text and "finish_reason" in text, rel
    for rel in ("docs/SECURITY.md", "docs/es/SECURITY.md"):
        text = _read(rel)
        assert "external_move" in text and "external_delete" in text, rel
    for rel in ("docs/USAGE.md", "docs/es/USAGE.md"):
        text = _read(rel)
        assert "Already installed locally" in text or \
            "pdc inbox" in text, rel