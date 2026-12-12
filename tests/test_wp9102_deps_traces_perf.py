"""WP-9102 Task 2B tests: async deps install/status/cancel, git status perf,
select.suggest_context index cache, trace_store bounded single-pass + W088,
and events.load bounded memory.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pedacito.events as events_mod
import pedacito.select as select_mod
import pedacito.trace_store as trace_store
from pedacito.gui import server as gui_server
from pedacito.gui.routes import git as git_routes
from pedacito.gui.routes import jobs as job_routes


def test_deps_install_async_duplicate_409_status_and_cancel():
    """POST /api/deps/install returns immediately, guards duplicates with 409,
    exposes live status via GET /api/deps/status, and supports POST /api/deps/cancel.
    """
    assert "/api/deps/status" in gui_server.GET_ROUTES
    assert "/api/deps/cancel" in gui_server.POST_ROUTES

    started = threading.Event()
    release = threading.Event()

    def fake_run_upgrade(argv, on_line=None, timeout=300.0, cancel=None):
        started.set()
        if on_line:
            on_line("Collecting pillow...")
        while not release.is_set():
            if cancel is not None and cancel.is_set():
                if on_line:
                    on_line("Cancelled")
                return 1
            time.sleep(0.01)
        return 0

    with patch("pedacito.gui.routes.jobs.update_mod.run_upgrade", side_effect=fake_run_upgrade):
        code, body = job_routes._deps_install({}, {"name": "vision", "confirm": True})
        assert code == 200
        assert body["ok"] is True
        assert body["started"] is True
        assert started.wait(timeout=2.0)

        # Duplicate click returns 409
        code2, body2 = job_routes._deps_install({}, {"name": "vision", "confirm": True})
        assert code2 == 409
        assert body2["ok"] is False

        # Live status survives reopen
        st_code, st_body = job_routes._deps_status({})
        assert st_code == 200
        assert st_body["running"] is True
        assert "Collecting pillow..." in st_body["lines"]

        # Cancel terminates cleanly
        c_code, c_body = job_routes._deps_cancel({})
        assert c_code == 200
        assert c_body["cancelled"] is True

        for _ in range(100):
            _, st_after = job_routes._deps_status({})
            if not st_after["running"]:
                break
            time.sleep(0.02)
        assert st_after["running"] is False
        assert st_after["done"] is True
        assert st_after["success"] is False


def test_git_status_drops_unused_diffs_and_hunks(tmp_path):
    """_git_status_payload only runs `git status` + `git write-tree`, never `git diff`."""
    calls: list[tuple] = []

    def fake_git(root, *args):
        calls.append(args)
        if args and args[0] == "write-tree":
            return SimpleNamespace(
                returncode=0,
                stdout="4b825dc642cb6eb9a060e54bf8d69288fbee4904\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="## main\n M a.py\n", stderr="")

    with patch("pedacito.gitops._require_repo", return_value=tmp_path), \
         patch("pedacito.gitops._git", side_effect=fake_git), \
         patch("pedacito.gitops.scan_staged_secrets", return_value=[]):
        payload = git_routes._git_status_payload(tmp_path)

    assert payload["ok"] is True
    assert payload["dirty"] is True
    assert payload["staged_tree"] == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    assert "staged_diff" not in payload
    assert "unstaged_diff" not in payload
    assert "hunks" not in payload
    assert [c[0] for c in calls] == ["status", "write-tree"]
    assert all(c[0] != "diff" for c in calls)


def test_suggest_context_uses_index_files_without_walking(tmp_path):
    """suggest_context() uses index.files directly without os.walk()."""
    idx = SimpleNamespace(
        root=tmp_path,
        files={f"src/mod_{i}.py": {} for i in range(500)},
        chunks=[],
    )
    with patch("pedacito.select._workspace_files", side_effect=AssertionError("should not walk")):
        results = select_mod.suggest_context(idx, "mod_42", limit=10)
    assert any(r["label"] == "src/mod_42.py" for r in results)


def test_trace_store_bounded_read_pre_redaction_slice_and_w088(tmp_path):
    """trace_store._read_events streams with line cap and tolerates truncated final JSONL (W088)."""
    log_path = tmp_path / "20261212-120000-1.jsonl"
    lines = [
        json.dumps({"kind": "llm_start", "t": 1.0, "run_id": "r1"}),
        json.dumps({"kind": "llm_end", "t": 2.0, "run_id": "r1"}),
        '{"kind": "partial_truncated_record", "t": 3.0',  # W088 incomplete final line
    ]
    log_path.write_text("\n".join(lines), encoding="utf-8")

    events = trace_store._read_events(log_path)
    assert len(events) == 2
    assert events[0]["kind"] == "llm_start"
    assert events[1]["kind"] == "llm_end"


def test_events_load_bounded_memory(tmp_path):
    """events.load() caps returned events to max_events."""
    ev_dir = tmp_path / ".pedacito" / events_mod.EVENT_DIR
    ev_dir.mkdir(parents=True)
    p = ev_dir / "20261212-120000-1.jsonl"
    p.write_text(
        "\n".join(json.dumps({"kind": "tick", "i": i}) for i in range(50)) + "\n",
        encoding="utf-8",
    )
    loaded = events_mod.load(tmp_path, limit_files=5, max_events=10)
    assert len(loaded) == 10
