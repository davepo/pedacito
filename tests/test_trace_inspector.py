"""WP-8001: unified Execution Trace Inspector backend.

Hermetic, offline tests for `pedacito.trace_store`, the two read-only GUI
routes (`/api/trace/runs`, `/api/trace`), and the desktop pop-out allowlist.
Every assertion checks redacted metadata (span tree, token/cache accounting,
prefix boundary, autopsy category) -- never prompt text or raw secrets.
"""
from __future__ import annotations

import json
import sys
import threading
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events, prompt_inspect, trace_store  # noqa: E402
from pedacito.gui import desktop, server  # noqa: E402


# --------------------------------------------------------------- helpers ---

def _write_log(root: Path, records: list[dict],
               name: str = "20260101-000000-1.jsonl") -> Path:
    d = root / ".pedacito" / events.EVENT_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return path


def _ev(kind: str, seq: int, t: float | None = None, **fields) -> dict:
    return {"t": float(t if t is not None else seq), "kind": kind,
            "session_id": "s1", "seq": seq, **fields}


def _seed_report(root: Path, *, session_id: str = "s1",
                 model: str = "m") -> prompt_inspect.PromptReport:
    cap = prompt_inspect.PromptCapture(
        model=model, root=root, run_id=None, session_id=session_id,
        schema_actions=("read", "done"))
    cap.add("system:gather", "SYSTEM TEXT", disposition="kept", reason="pack=full")
    cap.prefix_message_count = 2
    cap.prefix_hash = "a" * 64
    report = cap.report()
    prompt_inspect.save_report(root, report, session_id=session_id)
    return report


# --------------------------------------------------------------- traces ---

def test_build_execution_trace_unifies_events_prompt_and_autopsy(tmp_path):
    _seed_report(tmp_path)
    _write_log(tmp_path, [
        _ev("step", 1, action="read", file="a.py"),
        _ev("gate_error", 2, gate="syntax", file="a.py"),
        _ev("call", 3, prompt_tokens=100, completion_tokens=20,
            cached_tokens=40, model="m", provider="p", seconds=0.5),
        _ev("exit", 4, code=1),
    ])
    trace = trace_store.build_execution_trace(tmp_path)
    assert trace.version == trace_store.TRACE_SCHEMA_VERSION
    assert trace.autopsy_category == "format_error"
    assert trace.run_id == "s1"
    assert trace.prefix_hash == "a" * 64

    kinds = {s.kind for s in trace.spans}
    assert {"turn", "tool", "llm_call", "gate", "autopsy"} <= kinds

    # The root turn span is the parent of every other span.
    root_span = next(s for s in trace.spans if s.kind == "turn")
    assert root_span.parent_id == ""
    for span in trace.spans:
        if span.kind != "turn":
            assert span.parent_id == root_span.span_id

    # Token/cache accounting and the KV-cache prefix boundary are surfaced.
    llm = next(s for s in trace.spans if s.kind == "llm_call")
    assert llm.tokens_in == 100
    assert llm.tokens_out == 20
    assert llm.cache_read_tokens == 40
    assert llm.prefix_hash == "a" * 64
    assert llm.prefix_boundary_idx == 2

    d = trace_store.trace_to_dict(trace)
    assert d["autopsy_category"] == "format_error"
    assert d["spans"]
    assert d["kv_cache_hit_pct"] == 40.0


def test_trace_search_and_kind_filter(tmp_path):
    _write_log(tmp_path, [
        _ev("step", 1, action="read", file="a.py"),
        _ev("step", 2, action="write", file="b.py"),
        _ev("gate_error", 3, gate="syntax", file="a.py"),
        _ev("exit", 4, code=1),
    ])
    filtered = trace_store.build_execution_trace(tmp_path, kind_filter="tool")
    assert filtered.spans
    assert all(s.kind == "tool" for s in filtered.spans)

    searched = trace_store.build_execution_trace(tmp_path, search="write")
    assert searched.spans
    assert all("write" in (s.name + s.summary) for s in searched.spans)

    none = trace_store.build_execution_trace(tmp_path, search="zzz-not-there")
    assert none.spans == ()


def test_trace_redacts_secrets_and_blocks_path_traversal(tmp_path):
    # A credential-shaped token that only the security scanner catches (it is
    # not in safety.redact's provider-token list) must never leave the trace.
    secret = "pypi-" + "A" * 24
    _write_log(tmp_path, [
        _ev("step", 1, action="read", file=f"src/{secret}.py"),
        _ev("exit", 2, code=1),
    ])
    trace = trace_store.build_execution_trace(tmp_path)
    blob = json.dumps(trace_store.trace_to_dict(trace))
    assert secret not in blob

    # A secret-shaped run id that matches no log is redacted in the fallback
    # trace (session_id/run_id fallbacks never leak a caller-supplied value).
    secret_run = "sk-" + "b" * 40
    missing = trace_store.build_execution_trace(tmp_path, run_id=secret_run)
    assert missing.spans == ()
    assert secret_run not in json.dumps(trace_store.trace_to_dict(missing))

    # `resolve_safe_path` must refuse an event-directory symlink that escapes
    # the root: the escaping run yields an empty, unknown trace and never
    # surfaces the outside file's content.
    outside = tmp_path.with_name(tmp_path.name + "-escape")
    outside.mkdir(exist_ok=True)
    leak = outside / "leak.jsonl"
    leak.write_text(
        json.dumps({"t": 1.0, "kind": "step", "session_id": "evil", "seq": 1,
                    "action": "read", "file": f"{secret}.py"}) + "\n",
        encoding="utf-8")
    link = tmp_path / ".pedacito" / events.EVENT_DIR / "escape.jsonl"
    try:
        link.symlink_to(leak)
    except OSError:
        # Symlink privilege unavailable (e.g. Windows without developer mode);
        # the redaction assertion above still ran, and the escape refusal is
        # exercised on platforms that can create the link.
        return

    escaped = trace_store.build_execution_trace(tmp_path, run_id="escape")
    assert escaped.spans == ()
    assert escaped.autopsy_category == "unknown"

    # "last" still resolves the valid run and never reads the escaping file.
    trace_last = trace_store.build_execution_trace(tmp_path)
    assert trace_last.run_id == "s1"
    assert secret not in json.dumps(trace_store.trace_to_dict(trace_last))

    runs = trace_store.list_trace_runs(tmp_path)
    assert all(r["run_id"] != "evil" for r in runs)


def test_gui_api_trace_and_runs_endpoints(tmp_path, monkeypatch):
    _seed_report(tmp_path)
    _write_log(tmp_path, [
        _ev("step", 1, action="read", file="a.py"),
        _ev("gate_error", 2, gate="syntax", file="a.py"),
        _ev("exit", 3, code=1),
    ])
    state = types.SimpleNamespace(root=tmp_path, session_id="s1",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)

    status, payload = server._trace_runs({})
    assert status == 200 and payload["ok"] is True
    assert payload["runs"] and payload["runs"][0]["run_id"] == "s1"

    status, payload = server._trace({"run": ["last"]})
    assert status == 200 and payload["ok"] is True
    assert payload["debug_report_ready"] is True
    assert payload["trace"]["autopsy_category"] == "format_error"
    assert payload["trace"]["spans"]

    # Invalid run ids are refused before any disk I/O.
    status, payload = server._trace({"run": ["../bad"]})
    assert status == 400 and payload["ok"] is False

    # No project open -> 400.
    state.root = None
    status, payload = server._trace({"run": ["last"]})
    assert status == 400 and payload["ok"] is False

    # The runs list is empty (not an error) with no project open.
    status, payload = server._trace_runs({})
    assert status == 200 and payload == {"ok": True, "runs": []}


def test_desktop_popout_allows_trace_view(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(desktop.webbrowser, "open",
                        lambda url, **kw: (opened.append(url) or True))
    monkeypatch.setattr(desktop, "desktop_available", lambda: (False, ""))

    assert "trace" in desktop._POPOUT_VIEWS
    bridge = desktop.DesktopBridge(base_url="http://127.0.0.1:1234")
    res = bridge.popout_window("trace")
    assert res["ok"] is True and res["view"] == "trace"
    assert "view=trace" in res["url"]
    assert bridge.popout_window("nope")["ok"] is False
