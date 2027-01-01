"""The browser GUI's backend: request guards, the event stream, terminal
capture, settings endpoints, job control, and an end-to-end task review against
the fake OpenAI-compatible server (no model or GPU needed)."""
import http.client
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import review as review_mod  # noqa: E402
from pedacito.gui import (  # noqa: E402
    core,
    jobs,
    server,
    settings_api,  # noqa: E402
)

FAKE = Path(__file__).resolve().parent / "fake_llm.py"

EDIT_REPLY = (
    "Make greet return the text.\n\n"
    "--- FILE: app.py\n"
    "<<<<<<< SEARCH\n"
    "def greet(name):\n"
    "    print(\"hello\", name)\n"
    "=======\n"
    "def greet(name):\n"
    "    return f\"hello {name}\"\n"
    ">>>>>>> REPLACE\n"
)
APP = 'def greet(name):\n    print("hello", name)\n\n\ngreet("x")\n'


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Client:
    def __init__(self, port):
        self.port = port

    def req(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        data = raw if raw is not None else (
            None if body is None and method == "GET" else json.dumps(body or {}))
        conn.request(method, path, body=data, headers=hdrs)
        r = conn.getresponse()
        payload = r.read()
        out = (r.status, dict(r.getheaders()), payload)
        conn.close()
        return out

    def get(self, path):
        status, _h, data = self.req("GET", path)
        return status, (json.loads(data) if data[:1] in (b"{", b"[") else data)

    def post(self, path, body=None):
        status, _h, data = self.req("POST", path, body or {})
        return status, json.loads(data)

    def wait_idle(self, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if not self.get("/api/state")[1]["job"]:
                return True
            time.sleep(0.1)
        return False

    def wait_for(self, fn, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            got = fn(self.get("/api/state")[1])
            if got:
                return got
            time.sleep(0.1)
        return None


GUI_THREAD_PREFIX = "pedacito-gui-"


def _live_gui_threads():
    """Daemon workers this fixture started that are still running."""
    current = threading.current_thread()
    return [t for t in threading.enumerate()
            if t is not current and t.is_alive()
            and t.name.startswith(GUI_THREAD_PREFIX)]


def _stop_gui_job(timeout=5):
    """Cancel a job left by a test, release a parked review, and join both."""
    with core.STATE.lock:
        job = core.STATE.job
        rv = core.STATE.review
    if rv is not None:
        rv.done.set()              # unblock a runner parked on the review
    if job is not None:
        try:
            jobs.stop_job()        # raises KeyboardInterrupt in a spinning job
        except Exception:
            pass
        job.cancelled = True
        job.active = False
        done_ev = getattr(job, "done_event", None)
        if done_ev is not None:
            done_ev.set()
        thread = job.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
    for thread in _live_gui_threads():
        thread.join(timeout)


def _clear_thread_store(tmp_path):
    """Remove saved chats for the project-less scope and this test's root."""
    dirs = [core.threads_dir(None)]
    with core.STATE.lock:
        root = core.STATE.root
    if root is not None:
        try:
            if Path(root).resolve().is_relative_to(Path(tmp_path).resolve()):
                dirs.append(core.threads_dir(root))
        except (OSError, ValueError):
            pass
    for path in dirs:
        shutil.rmtree(path, ignore_errors=True)


def _reset_gui_state(tmp_path, *, teardown=False):
    """Stop workers and replace STATE; teardown leaves a fresh active thread."""
    _stop_gui_job()
    try:
        core.STATE.bus.close()
    except Exception:
        pass
    _clear_thread_store(tmp_path)
    if teardown:
        from pedacito import lsp, mcp
        mcp.close_all()
        lsp.close_all()
    # A fresh State always owns one active thread (never threads={}/thread_id="").
    core.STATE.__init__()


@pytest.fixture
def gui(tmp_path, monkeypatch):
    """A fresh GUI server on a free port with an isolated config directory."""
    cfg_path = tmp_path / "cfg" / "config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "RECENT_FILE", tmp_path / "cfg" / "gui_recent.json")
    for var in [k for k in os.environ if k.startswith("PEDACITO_")]:
        monkeypatch.delenv(var)
    # Keep GUI tests offline too (the conftest guard was just scrubbed).
    monkeypatch.setenv("PEDACITO_CHECK_FOR_UPDATES", "false")
    _reset_gui_state(tmp_path)
    srv = server.create_server(0)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True,
                              name=GUI_THREAD_PREFIX + "server")
    thread.start()
    core.install_runner()
    c = Client(srv.server_address[1])
    c.cfg_path = cfg_path
    c.tmp = tmp_path
    yield c
    core.STATE.bus.close()
    for sess in list(getattr(core.REGISTRY, "_sessions", {}).values()):
        try:
            sess.bus.close()
        except Exception:
            pass
    srv.shutdown()
    srv.server_close()
    core.uninstall_runner()
    thread.join(5)
    _reset_gui_state(tmp_path, teardown=True)
    # A test that leaked a daemon worker must fail here, not in the next test.
    assert not thread.is_alive()
    assert not _live_gui_threads(), [t.name for t in _live_gui_threads()]


def test_run_keyboard_interrupt_closes_server_without_same_thread_shutdown(
        monkeypatch):
    class InterruptingServer:
        server_address = ("127.0.0.1", 8765)

        def __init__(self):
            self.shutdown_calls = 0
            self.close_calls = 0

        def serve_forever(self):
            raise KeyboardInterrupt

        def shutdown(self):
            self.shutdown_calls += 1

        def server_close(self):
            self.close_calls += 1

    srv = InterruptingServer()
    monkeypatch.setattr(server, "create_server", lambda _port: srv)
    monkeypatch.setattr(server, "install_tee", lambda: ())
    monkeypatch.setattr(server, "install_runner", lambda: None)
    monkeypatch.setattr(server, "install_permission_broker", lambda: None)
    monkeypatch.setattr(server, "uninstall_permission_broker", lambda: None)
    monkeypatch.setattr(server, "uninstall_runner", lambda: None)
    monkeypatch.setattr(server, "uninstall_tee", lambda _originals: None)
    monkeypatch.setattr(server.update_mod, "check_for_update_async",
                        lambda **_kw: None)

    server.run(open_browser=False, browser_only=True)

    assert srv.shutdown_calls == 0
    assert srv.close_calls == 1


# --- how / help -----------------------------------------------------------------

def test_how_endpoint_returns_cli_gui_and_setting_guidance(gui):
    status, j = gui.post("/api/how", {
        "query": "how do I disable thinking?", "use_model": False})
    assert status == 200 and j["ok"] is True
    assert j["used_model"] is False and j["mode"] == "deterministic"
    gui_match = j["matches"]["gui"][0]
    assert gui_match["id"] == "disable-thinking"
    assert "Profiles" in " ".join(gui_match["steps"])
    assert "Reasoning & Execution Overrides" in " ".join(gui_match["steps"])
    assert "disable_thinking" in [s["key"] for s in j["matches"]["settings"]]
    assert "config" in [c["name"] for c in j["matches"]["cli"]]
    assert "**In the GUI**" in j["answer"]
    assert "**In the Terminal (CLI)**" in j["answer"]
    assert "**Relevant Settings (`config.toml`)**" in j["answer"]
    assert j["topics"] and any("models" in t["label"].lower()
                               for t in j["topics"])

    status, j = gui.post("/api/how", {
        "query": "how do I import models?", "use_model": False})
    assert status == 200
    assert j["matches"]["gui"][0]["id"] == "import-models"
    assert "models scan" in [c["name"] for c in j["matches"]["cli"]]
    assert "Model discovery" in " ".join(j["matches"]["gui"][0]["steps"])


def test_how_endpoint_get_and_empty_query(gui):
    status, j = gui.get(
        "/api/how?q=how%20do%20I%20reset%20my%20config%3F&use_model=0")
    assert status == 200 and j["ok"] is True
    assert j["matches"]["gui"][0]["id"] == "reset-config"
    assert "config" in [c["name"] for c in j["matches"]["cli"]]

    status, j = gui.post("/api/how", {"query": "   "})
    assert status == 400 and j["ok"] is False


# --- security ------------------------------------------------------------------

def test_static_pages_and_security_headers(gui):
    status, headers, body = gui.req("GET", "/")
    assert status == 200 and b"pedacito" in body
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY"
    for name in ("app.css", "app.js", "settings.js"):
        assert gui.req("GET", "/static/" + name)[0] == 200
    assert gui.req("GET", "/static/../gui/server.py")[0] == 404
    assert gui.req("GET", "/static/nope.js")[0] == 404


def test_favicon_is_the_cake_emoji(gui):
    status, _h, body = gui.req("GET", "/")
    assert status == 200
    assert b'rel="icon"' in body and b"/static/icons/pedacito.png" in body
    # The browser's own /favicon.ico probe answers 200 with the same SVG,
    # never a 404 in the console.
    status, headers, body = gui.req("GET", "/favicon.ico")
    assert status == 200
    assert headers["Content-Type"] == "image/svg+xml"
    assert b"<svg" in body and b"pdc-slice" in body


def test_foreign_host_origin_and_non_json_posts_are_refused(gui):
    assert gui.req("GET", "/api/state", headers={"Host": "evil.example"})[0] == 403
    assert gui.req("GET", "/events", headers={"Host": "evil.example"})[0] == 403
    status, _h, _b = gui.req("POST", "/api/clear", raw="{}",
                             headers={"Content-Type": "text/plain"})
    assert status == 403
    status, _h, _b = gui.req("POST", "/api/clear", {},
                             headers={"Origin": "http://evil.example"})
    assert status == 403
    assert gui.post("/api/clear")[0] == 200


def test_malformed_and_oversized_bodies_do_not_crash(gui):
    status, _h, data = gui.req("POST", "/api/run", raw="[1, 2]")
    assert status == 400 and json.loads(data)["ok"] is False
    status, _h, data = gui.req("POST", "/api/run", raw="not json")
    assert status == 400
    assert gui.get("/api/state")[0] == 200


# --- the event bus and stream ---------------------------------------------------

def test_bus_replays_after_a_sequence_number():
    bus = core.Bus()
    for i in range(3):
        bus.publish("x", n=i)
    events, resync = bus.wait(0, 0.01)
    assert [e["n"] for e in events] == [0, 1, 2] and not resync
    events, _ = bus.wait(2, 0.01)
    assert [e["n"] for e in events] == [2]
    assert bus.wait(3, 0.01) == ([], False)


def test_bus_flags_a_gap_when_the_buffer_overflowed():
    bus = core.Bus(cap=3)
    for i in range(10):
        bus.publish("x", n=i)
    _events, resync = bus.wait(2, 0.01)
    assert resync


def test_payload_id_never_clobbers_the_sequence_number():
    bus = core.Bus()
    bus.publish("msg_append", id=7, text="a")
    bus.publish("msg_append", id=7, text="b")
    events, _ = bus.wait(0, 0.01)
    assert [e["seq"] for e in events] == [1, 2]
    assert [e["id"] for e in events] == [7, 7]
    assert [e["seq"] for e in bus.wait(1, 0.01)[0]] == [2]


def test_sse_streams_new_events_with_ids(gui):
    conn = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=10)
    conn.request("GET", "/events?since=0")
    resp = conn.getresponse()
    assert resp.status == 200
    assert resp.getheader("Content-Type") == "text/event-stream"
    core.STATE.add_message("system", "hello")
    core.STATE.append_message(core.STATE.messages[-1]["id"], " world")
    seen = []
    deadline = time.time() + 5
    while time.time() < deadline and len(seen) < 2:
        line = resp.fp.readline().decode()
        if line.startswith("data:"):
            seen.append(json.loads(line[5:]))
    conn.close()
    assert [e["type"] for e in seen] == ["msg_new", "msg_append"]
    assert seen[1]["seq"] == seen[0]["seq"] + 1
    assert seen[1]["id"] == seen[0]["msg"]["id"]


def test_snapshot_rebuilds_a_reloaded_page(gui):
    core.STATE.add_message("user", "hi", mode="task")
    core.STATE.term_write("some output\n")
    status, snap = gui.get("/api/snapshot")
    assert status == 200
    assert snap["messages"][-1]["text"] == "hi"
    assert "some output" in snap["term"]
    assert snap["seq"] == core.STATE.bus.seq


# --- terminal capture -------------------------------------------------------------

def test_tee_mirrors_output_to_the_terminal_pane_and_the_real_stream(capsys):
    core.STATE.__init__()
    orig = core.install_tee()
    try:
        print("to the pane", file=sys.stderr)
        print("and stdout")
    finally:
        core.uninstall_tee(orig)
    assert "to the pane" in core.STATE.term and "and stdout" in core.STATE.term
    captured = capsys.readouterr()
    assert "to the pane" in captured.err and "and stdout" in captured.out


def test_tee_survives_a_broken_real_stream():
    class Broken:
        def write(self, s):
            raise OSError("closed")

        def flush(self):
            raise OSError("closed")

    core.STATE.__init__()
    tee = core.Tee(Broken(), core.STATE.term_write)
    tee.write("still captured")
    tee.flush()
    assert "still captured" in core.STATE.term


# --- files, folders, plans ---------------------------------------------------------

def test_folder_browser_lists_dirs_hides_dotfiles_and_flags_projects(tmp_path):
    (tmp_path / "proj" / ".git").mkdir(parents=True)
    (tmp_path / "plain").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "f.txt").write_text("x", encoding="utf-8")
    out = server.list_dir(str(tmp_path), show_files=False, hidden=False)
    names = {e["name"]: e for e in out["entries"]}
    assert set(names) == {"proj", "plain"}
    assert names["proj"]["project"] and not names["plain"]["project"]
    both = server.list_dir(str(tmp_path), show_files=True, hidden=True)
    assert {"f.txt", ".hidden"} <= {e["name"] for e in both["entries"]}
    # a missing path falls back to its nearest existing parent
    out = server.list_dir(str(tmp_path / "nope" / "deeper"), False, False)
    assert out["path"] == str(tmp_path.resolve())


def test_file_viewer_stays_inside_the_project(gui):
    root = gui.tmp / "p"
    root.mkdir()
    # The viewer returns the file's bytes verbatim; write LF explicitly so
    # Windows' text-mode newline translation does not turn this into CRLF.
    (root / "a.py").write_bytes(b"x = 1\n")
    (root / "b.bin").write_bytes(b"\x00\x01\x02")
    (gui.tmp / "secret.txt").write_text("nope", encoding="utf-8")
    core.STATE.root = root
    assert gui.get("/api/file?path=a.py")[1]["text"] == "x = 1\n"
    assert gui.get("/api/file?path=b.bin")[1]["binary"] is True
    assert gui.get("/api/file?path=../secret.txt")[0] == 400
    assert gui.get("/api/file?path=missing.py")[0] == 400


def test_parse_plan_statuses():
    text = ("# Plan\n\nGoal: x\n\n- [ ] one\n- [x] two\n- [!] three\n- [-] four\n"
            "not a task\n")
    tasks = jobs.parse_plan(text)
    assert [t["status"] for t in tasks] == ["todo", "done", "failed", "skipped"]
    assert [t["title"] for t in tasks] == ["one", "two", "three", "four"]


# --- job control -----------------------------------------------------------------

def test_only_one_job_runs_at_a_time_and_stop_interrupts_it(gui):
    from pedacito.llm import CancelledError

    started = threading.Event()

    def spin(job):
        started.set()
        while not job.cancel_event.wait(0.02):
            pass
        raise CancelledError("stopped")

    job = jobs.spawn("task", "spinning", spin)
    assert job is not None and started.wait(5)
    assert jobs.spawn("task", "second", lambda j: None) is None
    status, body = gui.post("/api/run", {"mode": "explain", "text": "x"})
    assert status in (400, 409)
    assert jobs.stop_job() is True
    assert gui.wait_idle(10)
    assert job.cancelled
    assert any(m.get("kind") == "cancelled" for m in core.STATE.messages)
    # the slot is free again
    assert jobs.spawn("task", "again", lambda j: None) is not None
    assert gui.wait_idle(10)


def test_a_failing_job_reports_the_error_in_the_chat(gui):
    def boom(job):
        raise RuntimeError("kaboom")

    jobs.spawn("task", "failing", boom)
    assert gui.wait_idle(10)
    assert core.STATE.messages[-1]["role"] == "error"
    assert "kaboom" in core.STATE.messages[-1]["text"]
    assert "kaboom" in gui.get("/api/state")[1]["error"]


def test_model_questions_block_until_answered(gui):
    got = {}

    def ask(job):
        got["answer"] = core.STATE.ask_user("Which one?")

    jobs.spawn("task", "asking", ask)
    assert gui.wait_for(lambda s: s["question"], 10)
    qid = next(m["qid"] for m in core.STATE.messages if m["role"] == "question")
    assert gui.post("/api/answer", {"qid": qid + 99, "text": "x"})[0] == 409
    assert gui.post("/api/answer", {"qid": qid, "text": "the first"})[0] == 200
    assert gui.wait_idle(10)
    assert got["answer"] == "the first"
    q = next(m for m in core.STATE.messages if m["role"] == "question")
    assert q["answered"] and q["answer"] == "the first"


def test_steer_requires_a_running_job(gui):
    status, body = gui.post("/api/steer", {"text": "go left"})
    assert status == 409 and not body["ok"]


# --- staged review (no model needed) --------------------------------------------------

def _staged(gui, applied):
    root = gui.tmp / "r"
    root.mkdir(exist_ok=True)       # a test may stage twice in a row
    (root / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    (root / "b.txt").write_text("alpha\n", encoding="utf-8")
    from pedacito import edits
    reply = ("--- FILE: a.txt\n<<<<<<< SEARCH\none\n=======\nONE\n>>>>>>> REPLACE\n"
             "--- FILE: b.txt\n<<<<<<< SEARCH\nalpha\n=======\nBETA\n>>>>>>> REPLACE\n")
    results = edits.apply_edits(root, edits.parse_edits(reply), dry_run=True)
    diffs = review_mod.diffs_from_results(results, root)

    def writer():
        applied.append([d.rel for d in diffs])
        return review_mod.write_files(root, diffs, None)

    out = {}
    thread = threading.Thread(target=lambda: out.update(
        res=review_mod.run("<html>", "n", writer, diffs=diffs, task="t")))
    thread.start()
    assert gui.wait_for(lambda s: s["review"] and s["review"]["pending"], 10)
    return root, thread, out


def test_review_partial_accept_writes_only_selected_files_and_honours_edits(gui):
    applied = []
    core.STATE.job = core.Job(1, "task", "t")        # a job is waiting on the page
    root, thread, out = _staged(gui, applied)
    meta = gui.get("/api/review")[1]["review"]
    assert [f["rel"] for f in meta["files"]] == ["a.txt", "b.txt"]
    assert meta["partial_ok"] and meta["pending"]
    rid = meta["id"]
    status, f = gui.get(f"/api/review/file?id={rid}&rel=a.txt")
    assert status == 200 and f["added"] == 1 and "ONE" in f["after"]
    assert gui.get(f"/api/review/file?id={rid + 5}&rel=a.txt")[0] == 404
    # hand-edit a.txt before accepting
    status, d = gui.post("/api/review/rediff",
                         {"id": rid, "rel": "a.txt", "text": "uno\ntwo\n"})
    assert status == 200 and d["added"] == 1
    # a stale id is refused and leaves the review open
    assert gui.post("/api/review/decide",
                    {"id": rid + 1, "action": "apply"})[0] == 409
    status, body = gui.post("/api/review/decide",
                            {"id": rid, "action": "apply", "files": ["a.txt"]})
    thread.join(10)
    assert status == 200 and body["ok"]
    assert out["res"][0] == "applied"
    assert (root / "a.txt").read_text(encoding="utf-8") == "uno\ntwo\n"      # edited text
    assert (root / "b.txt").read_text(encoding="utf-8") == "alpha\n"         # left out
    assert applied == [["a.txt"]]
    # deciding twice is refused
    assert gui.post("/api/review/decide", {"id": rid, "action": "reject"})[0] == 409
    meta = gui.get("/api/review")[1]["review"]
    assert meta["outcome"] == "applied" and not meta["pending"]


def test_review_reject_changes_nothing_and_unblocks_the_job(gui):
    core.STATE.job = core.Job(1, "task", "t")
    root, thread, out = _staged(gui, [])
    rid = gui.get("/api/review")[1]["review"]["id"]
    assert gui.post("/api/review/decide", {"id": rid, "action": "reject"})[0] == 200
    thread.join(10)
    assert out["res"][0] == "cancelled"
    assert (root / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"


def test_review_apply_with_no_files_selected_is_refused(gui):
    core.STATE.job = core.Job(1, "task", "t")
    root, thread, out = _staged(gui, [])
    rid = gui.get("/api/review")[1]["review"]["id"]
    status, body = gui.post("/api/review/decide",
                            {"id": rid, "action": "apply", "files": []})
    assert status == 409 and "at least one" in body["detail"]
    gui.post("/api/review/decide", {"id": rid, "action": "reject"})
    thread.join(10)


def test_a_staged_review_is_broadcast_with_its_diff_in_the_state(gui):
    """Item #4: the review must reach a polling page as a diff payload, and the
    transcript must say what happened at both ends of the decision."""
    core.STATE.job = core.Job(1, "task", "t")
    root, thread, out = _staged(gui, [])
    state = gui.get("/api/state")[1]
    rv = state["review"]
    assert rv["pending"] and rv["partial_ok"] and rv["task"] == "t"
    assert [f["rel"] for f in rv["files"]] == ["a.txt", "b.txt"]
    a, b = rv["files"]
    assert (a["added"], a["removed"]) == (1, 1) and not a["edited"]
    assert not a["source"] and b["rel"] == "b.txt" and b["added"] == 1
    assert ("Staged changes across 2 file(s) for review."
            in [m["text"] for m in state["messages"]])

    status, body = gui.post("/api/review/decide",
                            {"id": rv["id"], "action": "apply", "files": ["a.txt"]})
    thread.join(10)
    assert status == 200 and body["ok"] and out["res"][0] == "applied"
    rv = gui.get("/api/state")[1]["review"]
    assert not rv["pending"] and rv["outcome"] == "applied"
    assert not any(f["source"] for f in rv["files"])
    assert (root / "a.txt").read_text(encoding="utf-8") == "ONE\ntwo\n"
    assert "Applied changes to 1 file(s)" in [m["text"] for m in
                                              gui.get("/api/state")[1]["messages"]]


def test_staged_review_survives_dirty_global_state_and_repeated_polls(gui, monkeypatch):
    """A pending review must carry its transcript line even when earlier tests
    left a job and saved threads behind, config loading auto-syncs the file,
    and /api/state is polled while staging is still in progress."""
    announcement = "Staged changes across 2 file(s) for review."
    real_add = core.STATE.add_message
    gate = {"on": False, "started": threading.Event(),
            "release": threading.Event()}

    def gated_add(role, text="", **extra):
        # Hold the announcement back, so a poll can reach the moment the old
        # code exposed `review` before this line existed in the transcript.
        if gate["on"] and text.startswith("Staged changes across"):
            gate["started"].set()
            assert gate["release"].wait(10), "announcement was never released"
        return real_add(role, text, **extra)

    monkeypatch.setattr(core.STATE, "add_message", gated_add)

    def stale_thread():
        directory = core.threads_dir(core.STATE.root)
        directory.mkdir(parents=True, exist_ok=True)
        tid = "%032x" % random.randrange(1 << 128)
        (directory / f"{tid}.json").write_text(json.dumps({
            "id": tid, "title": "stale test chat", "created_at": 0,
            "updated_at": 0, "profile": "", "title_custom": False,
            "messages": [{"role": "assistant", "content": "stale",
                          "ts": 0}]}), encoding="utf-8")

    def auto_sync_config():
        gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        gui.cfg_path.write_text("[universal]\nvram_gb = 8\n", encoding="utf-8")
        config_mod.load(root=gui.tmp, use_env=False, require_hardware=False,
                        warn_budgets=False)

    def pollute(seed):
        steps = [
            lambda: core.STATE.add_message("assistant", "stale transcript"),
            lambda: core.STATE.new_thread(),
            stale_thread,
            auto_sync_config,
            lambda: [gui.get("/api/state") for _ in range(3)],
        ]
        if seed is not None:
            random.Random(seed).shuffle(steps)
        core.STATE.job = core.Job(900 + (seed or 0), "task", "stale job")
        for step in steps:
            step()

    def run_once(seed):
        pollute(seed)
        gate["on"] = True
        gate["started"].clear()
        gate["release"].clear()
        result = {}

        def stage():
            try:
                result["staged"] = _staged(gui, [])
            except BaseException as exc:       # surface it on the test thread
                result["error"] = exc

        worker = threading.Thread(target=stage, daemon=True)
        worker.start()
        try:
            assert gate["started"].wait(10), "staging never announced the review"
            during = gui.get("/api/state")[1]
        finally:
            gate["release"].set()
        worker.join(10)
        gate["on"] = False
        if "error" in result:
            raise result["error"]
        assert not worker.is_alive()
        # The state seen while the announcement was held back must not claim a
        # pending review without also showing its transcript line.
        if during["review"] and during["review"]["pending"]:
            assert announcement in [m["text"] for m in during["messages"]]
        _root, thread, out = result["staged"]
        try:
            for _ in range(10):
                state = gui.get("/api/state")[1]
                assert state["review"] and state["review"]["pending"]
                assert announcement in [m["text"] for m in state["messages"]]
            rid = gui.get("/api/review")[1]["review"]["id"]
            assert gui.post("/api/review/decide",
                            {"id": rid, "action": "reject"})[0] == 200
        finally:
            thread.join(10)
        assert out["res"][0] == "cancelled"
        assert announcement in [m["text"] for m in
                                gui.get("/api/state")[1]["messages"]]

    # Twice in a row (the CI sequence), then with the dirty-state events in
    # several deterministic shuffled orders, like neighbouring test files.
    for seed in (None, None, 0, 1, 2):
        run_once(seed)


def test_a_rejected_review_says_so_and_writes_nothing(gui):
    core.STATE.job = core.Job(1, "task", "t")
    root, thread, out = _staged(gui, [])
    rid = gui.get("/api/state")[1]["review"]["id"]
    assert gui.post("/api/review/decide", {"id": rid, "action": "reject"})[0] == 200
    thread.join(10)
    assert out["res"][0] == "cancelled"
    assert (root / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"
    assert (root / "b.txt").read_text(encoding="utf-8") == "alpha\n"
    state = gui.get("/api/state")[1]
    texts = [m["text"] for m in state["messages"]]
    assert "Rejected staged changes" in texts
    kinds = [m.get("kind") for m in state["messages"]]
    assert "review_rejected" in kinds
    assert not state["review"]["pending"]


# --- workspace panel endpoints (Files / Backups) ---------------------------------------

def test_files_api_scans_the_workspace_and_honours_the_ignore_file(gui, tmp_path,
                                                                   monkeypatch):
    """The Files tab shows what is in the project, not only what the index has
    seen: new files included, `.pedacitoignore` and the state dir excluded."""
    root = tmp_path / "scanproj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("1\n", encoding="utf-8")
    (root / "notes.md").write_text("1\n", encoding="utf-8")
    (root / "fresh.txt").write_text("1\n", encoding="utf-8")            # never indexed
    (root / "ignored.txt").write_text("1\n", encoding="utf-8")
    (root / ".pedacitoignore").write_text("ignored.txt\n", encoding="utf-8")
    (root / ".pedacito").mkdir()
    (root / ".pedacito" / "settings.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(core.STATE, "root", root)
    monkeypatch.setattr(core.STATE, "idx", None)
    out = gui.get("/api/files")[1]
    assert out["files"] == ["fresh.txt", "notes.md", "src/a.py"]
    assert out["indexed"] == [] and out["truncated"] is False


def test_files_api_marks_the_indexed_ones_and_keeps_the_signature(gui, tmp_path,
                                                                  monkeypatch):
    class _Idx:
        def __init__(self):
            self.files = {"app.py": [], "new.py": []}
    root = tmp_path / "idxproj"
    root.mkdir()
    (root / "app.py").write_text("1\n", encoding="utf-8")
    (root / "new.py").write_text("1\n", encoding="utf-8")
    monkeypatch.setattr(core.STATE, "root", root)
    monkeypatch.setattr(core.STATE, "idx", _Idx())
    out = gui.get("/api/files")[1]
    assert out["indexed"] == ["app.py", "new.py"]
    assert out["files"] == ["app.py", "new.py"]
    assert out["sig"] == core.STATE.files_signature()


def test_backups_api_lists_snapshots_newest_first(gui):
    from pedacito import workspace
    root = core.STATE.root = gui.tmp / "bk"
    root.mkdir()
    assert gui.get("/api/backups")[1]["backups"] == []      # nothing yet
    old = workspace.new_backup_dir(root, when="20260101-000000", unique=True)
    (old / "a.txt").write_text("one\n", encoding="utf-8")
    new = workspace.new_backup_dir(root, when="20260102-000000", unique=True)
    (new / "a.txt").write_text("one\n", encoding="utf-8")
    (new / "b.txt").write_text("two\n", encoding="utf-8")
    snaps = gui.get("/api/backups")[1]["backups"]
    assert [s["name"] for s in snaps] == [new.name, old.name]
    assert [s["files"] for s in snaps] == [2, 1]
    assert all(s["time"] > 0 for s in snaps)


def test_restore_endpoint_puts_the_last_backup_back(gui, tmp_path, monkeypatch):
    """The BACKUPS tab's one-click restore is the same /api/restore the CLI
    uses: the file comes back byte for byte, and the pane reports it."""
    from pedacito import workspace
    root = tmp_path / "rsp"
    root.mkdir()
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    snap = workspace.new_backup_dir(root, unique=True)
    (snap / "a.txt").write_text("one\n", encoding="utf-8")
    (root / "a.txt").write_text("TWO\n", encoding="utf-8")                   # the edit to undo
    monkeypatch.setattr(core.STATE, "root", root)
    monkeypatch.setattr(core.STATE, "cfg", None)
    monkeypatch.setattr(core.STATE, "idx", None)
    status, body = gui.post("/api/restore", {})
    assert status == 200 and body["ok"], body
    assert (root / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert any("restor" in m["text"].lower() for m in core.STATE.messages)


# --- settings endpoints ----------------------------------------------------------------

def test_settings_first_run_creates_a_working_config(gui):
    status, p = gui.get("/api/settings")
    assert status == 200 and p["user"]["exists"] is False
    assert any(i["name"] == "vram_gb" for i in p["schema"])
    assert gui.get("/api/state")[1]["needs_setup"] is True
    status, body = gui.post("/api/settings/setup",
                            {"base_url": "http://x:1/v1", "model": "m", "vram_gb": "16"})
    assert status == 200 and body["user"]["exists"]
    assert gui.get("/api/state")[1]["needs_setup"] is False
    flat, profiles = config_mod._read(gui.cfg_path)
    assert flat["default_profile"] == "m"
    assert flat["vram_gb"] == 16 and profiles["m"]["model"] == "m"
    # not twice
    assert gui.post("/api/settings/setup",
                    {"base_url": "u", "model": "m"})[0] == 400
    # and the connection is required
    gui.cfg_path.unlink()
    assert gui.post("/api/settings/setup", {"base_url": "", "model": ""})[0] == 400


def _config(gui):
    gui.post("/api/settings/setup",
             {"base_url": "http://x:1/v1", "model": "m", "vram_gb": "8"})


def test_settings_set_profile_edits_keep_comments_and_make_a_backup(gui):
    _config(gui)
    before = gui.cfg_path.read_text(encoding="utf-8")
    status, body = gui.post("/api/settings/set", {
        "file": "user", "profile": "m",
        "changes": {"model": "bigger", "tier": "medium", "api_key": "sk-secret"}})
    assert status == 200
    text = gui.cfg_path.read_text(encoding="utf-8")
    assert re.search(r'^model\s*= "bigger"', text, re.M)
    assert 'tier = "medium"' in text
    assert "# Pedacito configuration." in text
    assert Path(str(gui.cfg_path) + ".bak").read_text(encoding="utf-8") == before
    prof = body["user"]["profiles"]["m"]
    assert prof["api_key"] == "" and "api_key" in prof["_secret_set"]   # masked
    # the structured views never carry it; only the raw editor shows the file
    assert "sk-secret" not in json.dumps(body["user"]["profiles"])
    assert "sk-secret" not in json.dumps(body["user"]["settings"])
    assert "sk-secret" not in json.dumps(body["resolved"])
    # a blank secret means "unchanged"
    gui.post("/api/settings/set", {"file": "user", "profile": "m",
                                   "changes": {"api_key": ""}})
    assert 'api_key = "sk-secret"' in gui.cfg_path.read_text(encoding="utf-8")


def test_settings_invalid_values_are_rejected_and_the_file_is_untouched(gui):
    _config(gui)
    before = gui.cfg_path.read_text(encoding="utf-8")
    status, body = gui.post("/api/settings/set", {
        "file": "user", "changes": {"vram_gb": -4}})
    assert status == 400 and "positive whole number" in body["detail"]
    status, body = gui.post("/api/settings/set", {
        "file": "user", "profile": "m", "changes": {"tier": "gigantic"}})
    assert status == 400
    status, body = gui.post("/api/settings/set", {
        "file": "user", "changes": {"temprature": 1}})
    assert status == 400 and "temprature" in body["detail"]
    status, body = gui.post("/api/settings/raw", {"file": "user", "text": "[oops"})
    assert status == 400 and "invalid TOML" in body["detail"]
    assert gui.cfg_path.read_text(encoding="utf-8") == before


def test_settings_profile_lifecycle(gui):
    _config(gui)
    assert gui.post("/api/settings/profile", {
        "file": "user", "action": "create", "name": "fast",
        "values": {"base_url": "http://y/v1", "model": "tiny"}})[0] == 200
    status, body = gui.post("/api/settings/profile", {
        "file": "user", "action": "duplicate", "name": "fast2", "source": "fast"})
    assert status == 200
    assert {"m", "fast", "fast2"} <= set(body["user"]["profiles"])
    assert body["user"]["profiles"]["fast2"]["model"] == "tiny"
    assert gui.post("/api/settings/profile", {
        "file": "user", "action": "create", "name": "fast", "values": {}})[0] == 400
    status, body = gui.post("/api/settings/profile", {
        "file": "user", "action": "delete", "name": "fast2"})
    assert status == 200 and "fast2" not in body["user"]["profiles"]
    assert gui.post("/api/settings/profile", {
        "file": "user", "action": "delete", "name": "ghost"})[0] == 400


def test_peek_lists_profiles_without_opening_the_project(gui):
    _config(gui)
    gui.post("/api/settings/profile", {"file": "user", "action": "create",
                                       "name": "fast", "values": {"model": "t"}})
    status, out = gui.post("/api/peek", {"path": str(gui.tmp)})
    assert out["ok"] and {"m", "fast"} <= set(out["profiles"])
    assert gui.post("/api/peek", {"path": str(gui.tmp / "missing")})[1]["ok"] is False
    assert core.STATE.root is None                      # nothing was opened


def test_settings_raw_save_and_project_file_needs_a_project(gui):
    _config(gui)
    text = gui.cfg_path.read_text(encoding="utf-8") + "\n# a note\n"
    assert gui.post("/api/settings/raw", {"file": "user", "text": text})[0] == 200
    assert gui.cfg_path.read_text(encoding="utf-8").endswith("# a note\n")
    status, p = gui.get("/api/settings")
    assert p["project"]["available"] is False
    root = gui.tmp / "proj"
    root.mkdir()
    core.STATE.root = root
    status, body = gui.post("/api/settings/set", {
        "file": "project", "changes": {"max_steps": 6}})
    assert status == 200
    assert (root / ".pedacito.toml").read_text(encoding="utf-8").strip().endswith("max_steps = 6")
    assert body["project"]["exists"]


def test_settings_probe_server_reports_models_or_the_error(gui):
    status, out = gui.post("/api/settings/models", {"base_url": ""})
    assert out["ok"] is False
    status, out = gui.post("/api/settings/models",
                           {"base_url": f"http://127.0.0.1:{_free_port()}/v1"})
    assert out["ok"] is False and out["error"]


# --- end to end with the fake server ---------------------------------------------------

@pytest.fixture
def fake_port():
    """Fresh fake model server per test.

    The fake server keeps an action cursor in process-global state that only
    resets on a non-schema request. A schema-only test (e.g. a New-project
    preview) can therefore leave the cursor advanced for the next GUI test in
    the same xdist worker, turning its first gather step into ``done`` and
    suppressing the activity event. Starting a fresh server per test isolates
    that cursor deterministically.
    """
    port = _free_port()
    env = dict(os.environ, FAKE_PORT=str(port), FAKE_REPLY=EDIT_REPLY,
               FAKE_READ_FILE="app.py")
    env.pop("FAKE_ACTIONS", None)
    proc = subprocess.Popen([sys.executable, str(FAKE)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("fake server did not start")
        yield port
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.fixture
def project(gui, fake_port):
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    root = gui.tmp / "proj"
    root.mkdir()
    (root / "app.py").write_text(APP, encoding="utf-8")
    status, body = gui.post("/api/project", {"path": str(root), "profile": ""})
    assert status == 202
    assert gui.wait_idle(30)
    # The background open worker probes the model after the interactive job
    # returns; wait for that probe result so slow runners do not race it.
    assert gui.wait_for(lambda s: s.get("model_ok") is not None, timeout=30)
    state = gui.get("/api/state")[1]
    assert state["root"] == str(root.resolve()), core.STATE.messages
    assert state["model_ok"] is True and state["has_index"] is False
    status, _ = gui.post("/api/index", {"summarise": False})
    assert status == 202 and gui.wait_idle(30)
    assert gui.get("/api/state")[1]["has_index"] is True
    gui.root = root
    return gui


def _review_pending(state):
    return state if state["review"] and state["review"]["pending"] else None


@pytest.mark.network
def test_open_project_lists_files_and_remembers_it(project):
    status, files = project.get("/api/files")
    assert files["files"] == ["app.py"]
    assert project.get("/api/state")[1]["recent"][0] == str(project.root.resolve())
    assert "greet" in project.get("/api/file?path=app.py")[1]["text"]


@pytest.mark.network
def test_build_index_on_empty_workspace_succeeds_and_marks_indexed(gui, fake_port):
    """A folder with 0 indexable files (e.g. just wiped to start fresh) must
    index cleanly: POST /api/index answers 200 ok, writes a valid empty
    index.db, and moves the project out of unindexed mode -- not a silent
    failure that leaves the Build Index banner stuck."""
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    root = gui.tmp / "empty-proj"
    root.mkdir()
    status, _ = gui.post("/api/project", {"path": str(root), "profile": ""})
    assert status == 202 and gui.wait_idle(30)
    state = gui.get("/api/state")[1]
    assert state["root"] == str(root.resolve()), core.STATE.messages
    assert state["has_index"] is False                     # unindexed before

    status, body = gui.post("/api/index", {"summarise": False})
    assert status == 200 and body["ok"] is True, body
    assert gui.wait_idle(10)
    state = gui.get("/api/state")[1]
    assert state["has_index"] is True and state["indexed"] is True
    assert state["index_files"] == 0 and state["index_chunks"] == 0
    assert not state["error"]

    # a valid empty index was persisted to the SQLite store (never index.json)
    assert (root / ".pedacito" / "index.db").is_file()
    assert not (root / ".pedacito" / "index.json").exists()
    from pedacito.index_store import IndexStore
    with IndexStore(root) as store:
        assert store.stats().file_count == 0
        assert store.stats().chunk_count == 0

    # the clear status message reached the transcript
    assert any("0 files in workspace" in m["text"] for m in state["messages"])

    # "with summaries" on an empty workspace also succeeds without a model call
    status, body = gui.post("/api/index", {"summarise": True})
    assert status == 200 and body["ok"] is True, body
    assert gui.get("/api/state")[1]["has_index"] is True


@pytest.mark.network
def test_task_in_review_mode_shows_a_diff_and_accept_writes_it(project):
    originals = core.install_tee()      # pytest swaps stderr between phases
    try:
        _review_accept_flow(project)
    finally:
        core.uninstall_tee(originals)


def _review_accept_flow(project):
    status, body = project.post("/api/run", {
        "mode": "task", "text": "make greet return its greeting",
        "write": "review", "plan": "never"})
    assert status == 202
    state = project.wait_for(_review_pending, 30)
    assert state, core.STATE.messages
    assert (project.root / "app.py").read_text(encoding="utf-8") == APP       # nothing written yet
    # the staged diff reaches a polling page as part of the state payload, and
    # the chat says a review is waiting
    assert [f["rel"] for f in state["review"]["files"]] == ["app.py"]
    assert state["review"]["files"][0]["added"] == 1
    assert "Staged changes across 1 file(s) for review." in [
        m["text"] for m in state["messages"]]
    meta = project.get("/api/review")[1]["review"]
    assert [f["rel"] for f in meta["files"]] == ["app.py"]
    status, f = project.get(f"/api/review/file?id={meta['id']}&rel=app.py")
    kinds = [r[0] for r in f["rows"]]
    assert "replace" in kinds and f["added"] == 1 and f["removed"] == 1
    assert 'return f"hello' in f["after"]
    status, body = project.post("/api/review/decide",
                                {"id": meta["id"], "action": "apply",
                                 "files": ["app.py"]})
    assert status == 200 and body["ok"]
    assert project.wait_idle(30)
    assert 'return f"hello {name}"' in (project.root / "app.py").read_text(encoding="utf-8")
    assert "Applied changes to 1 file(s)" in [
        m["text"] for m in project.get("/api/state")[1]["messages"]]
    result = [m for m in core.STATE.messages if m.get("kind") == "result"][-1]
    assert result["head"] == "Wrote 1 file(s)."
    assert result["results"][0]["file"] == "app.py"
    assert any(m["role"] == "activity" for m in core.STATE.messages)
    assert any(m["role"] == "stream" for m in core.STATE.messages)
    assert "looking things up" in core.STATE.term


@pytest.mark.network
def test_task_review_reject_leaves_the_file_alone(project):
    project.post("/api/run", {"mode": "task", "text": "change greet",
                              "write": "review", "plan": "never"})
    state = project.wait_for(_review_pending, 30)
    assert state
    rid = state["review"]["id"]
    assert project.post("/api/review/decide",
                        {"id": rid, "action": "reject"})[0] == 200
    assert project.wait_idle(30)
    assert (project.root / "app.py").read_text(encoding="utf-8") == APP
    card = [m for m in core.STATE.messages if m["role"] == "review"][-1]
    assert card["outcome"] == "cancelled"
    assert "Rejected staged changes" in [
        m["text"] for m in project.get("/api/state")[1]["messages"]]


@pytest.mark.network
def test_direct_write_then_restore_from_the_backup(project):
    status, _ = project.post("/api/run", {
        "mode": "task", "text": "make greet return its greeting",
        "write": "apply", "plan": "never"})
    assert status == 202 and project.wait_idle(30)
    assert 'return f"hello {name}"' in (project.root / "app.py").read_text(encoding="utf-8")
    assert not (project.root / ".pedacito" / "run.lock").exists()   # released
    snaps = project.get("/api/state")[1]["snapshots"]
    assert snaps
    status, body = project.post("/api/restore", {"snapshot": snaps[0]})
    assert status == 200 and body["ok"]
    assert (project.root / "app.py").read_text(encoding="utf-8") == APP
    assert project.post("/api/restore", {"snapshot": "nope"})[0] == 400


@pytest.mark.network
def test_explain_streams_into_the_chat_as_an_answer(project):
    status, _ = project.post("/api/run", {"mode": "explain",
                                          "text": "how does greet work?"})
    assert status == 202 and project.wait_idle(30)
    answer = [m for m in core.STATE.messages if m.get("kind") == "answer"][-1]
    assert answer["role"] == "assistant" and answer["text"].strip()
    assert (project.root / "app.py").read_text(encoding="utf-8") == APP      # read-only


@pytest.mark.network
def test_explain_populates_the_state_transcript_with_prompt_and_answer(project):
    prompt = "how does greet work?"
    status, _ = project.post("/api/run", {"mode": "explain", "text": prompt})
    assert status == 202
    # The user message is recorded before the worker starts, so it is already
    # visible while the model is still warming up.
    during = project.get("/api/state")[1]["messages"]
    assert any(m["role"] == "user" and m.get("mode") == "explain"
               and prompt in m["text"] for m in during)
    assert project.wait_idle(30)
    messages = project.get("/api/state")[1]["messages"]
    assert any(m["role"] == "user" and prompt in m["text"] for m in messages)
    answer = [m for m in messages
              if m["role"] == "assistant" and m.get("kind") == "answer"]
    assert answer and answer[-1]["text"].strip()
    # and the same transcript is in the reload snapshot
    snapshot = project.get("/api/snapshot")[1]["messages"]
    assert [m["id"] for m in snapshot] == [m["id"] for m in messages]


@pytest.mark.network
def test_explain_without_an_index_is_refused_with_guidance(gui, fake_port):
    """Ask/explain on an unindexed project auto-builds the index on demand
    and answers with an assistant reply (no error refusal)."""
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    root = gui.tmp / "p2"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    gui.post("/api/project", {"path": str(root), "profile": ""})
    assert gui.wait_idle(30)
    assert gui.get("/api/state")[1]["has_index"] is False
    status, _ = gui.post("/api/run", {"mode": "explain", "text": "what does a.py do?"})
    assert status == 202 and gui.wait_idle(30)
    state = gui.get("/api/state")[1]
    assert not state["error"], state["messages"]
    assert state["has_index"] is True and state["index_files"] == 1
    assert any(m.get("kind") == "indexed" for m in state["messages"])
    last = core.STATE.messages[-1]
    assert last["role"] == "assistant" and last["text"].strip()


@pytest.mark.network
def test_task_on_unindexed_dir_auto_indexes_and_runs(gui, fake_port):
    """Run in Task mode without clicking Build Index first: the run initializes
    the index itself, applies the edit, and finishes with the file indexed --
    no "build it first" refusal, no manual index step."""
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    root = gui.tmp / "unindexed"
    root.mkdir()
    (root / "app.py").write_text(APP, encoding="utf-8")
    gui.post("/api/project", {"path": str(root), "profile": ""})
    assert gui.wait_idle(30)
    assert gui.get("/api/state")[1]["has_index"] is False

    status, _ = gui.post("/api/run", {
        "mode": "task", "text": "make greet return its greeting",
        "write": "apply", "plan": "never"})
    assert status == 202 and gui.wait_idle(30)
    state = gui.get("/api/state")[1]
    assert not state["error"], state["messages"]
    assert state["has_index"] is True and state["index_files"] == 1
    assert 'return f"hello {name}"' in (root / "app.py").read_text(encoding="utf-8")
    # the on-demand index announced itself in the transcript
    assert any(m.get("kind") == "indexed" for m in state["messages"])


@pytest.mark.network
def test_task_on_empty_dir_auto_indexes_then_refreshes_new_files(
        gui, fake_port, monkeypatch):
    """An empty folder indexes with 0 files before the run, and the index is
    refreshed with the files the run created when it finishes -- the file
    tree and symbol count are current without another Build Index click."""
    from types import SimpleNamespace

    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    root = gui.tmp / "empty-run"
    root.mkdir()
    gui.post("/api/project", {"path": str(root), "profile": ""})
    assert gui.wait_idle(30)
    assert gui.get("/api/state")[1]["has_index"] is False

    def fake_run_task(root_, cfg, client, agent, idx, task, *,
                      apply=False, review=False, **kw):
        (root_ / "created.py").write_text("def created():\n    return 1\n",
                                          encoding="utf-8")
        return SimpleNamespace(idx=idx, results=[], reply="Created created.py.",
                               applied=True, stats={}, steps=[])

    monkeypatch.setattr(jobs.loop, "run_task", fake_run_task)
    status, _ = gui.post("/api/run", {
        "mode": "task", "text": "create created.py",
        "write": "apply", "plan": "never"})
    assert status == 202 and gui.wait_idle(30)
    state = gui.get("/api/state")[1]
    assert not state["error"], state["messages"]
    assert state["has_index"] is True
    assert state["index_files"] == 1            # refreshed with the new file
    assert "created.py" in gui.get("/api/files")[1]["files"]


@pytest.mark.network
def test_auto_on_unindexed_dir_auto_indexes(gui, fake_port, monkeypatch):
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    root = gui.tmp / "auto-unindexed"
    root.mkdir()
    (root / "app.py").write_text(APP, encoding="utf-8")
    gui.post("/api/project", {"path": str(root), "profile": ""})
    assert gui.wait_idle(30)
    assert gui.get("/api/state")[1]["has_index"] is False

    seen = {}

    def fake_auto(ns, cfg, client, idx, root):
        seen["idx_files"] = len(idx.files)
        return 0

    monkeypatch.setattr(jobs.cli_mod, "_cmd_auto", fake_auto)
    status, _ = gui.post("/api/run", {"mode": "auto",
                                      "text": "make greet return"})
    assert status == 202 and gui.wait_idle(30)
    state = gui.get("/api/state")[1]
    assert not state["error"], state["messages"]
    assert state["has_index"] is True
    assert seen["idx_files"] == 1               # the run started indexed


@pytest.mark.network
def test_new_job_completion_adopts_project_indexes_and_carries_the_turn(
        gui, fake_port, monkeypatch):
    """POST /api/new: when the build finishes, the server's active root IS
    the new project, its files are indexed, the creation turn lives in the
    NEW project's session log, and the completed job payload carries
    project_root -- the frontend auto-switch hook."""
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    target = gui.tmp / "adopted"

    def fake_build(root, cfg, client, spec, **kw):
        (root / "main.py").write_text("def main():\n    return 0\n",
                                      encoding="utf-8")
        return 0

    monkeypatch.setattr(jobs.scaffold, "run_new", fake_build)
    status, _ = gui.post("/api/new", {"text": "a tiny demo cli",
                                      "project": str(target), "build": "build"})
    assert status == 202 and gui.wait_idle(30)
    resolved = str(target.resolve())
    state = gui.get("/api/state")[1]
    assert not state["error"], state["messages"]
    # the workspace switched to the new project, indexed, remembered
    assert state["root"] == resolved
    assert state["has_index"] is True and state["index_files"] == 1
    assert resolved in state["recent"]
    # the status payload exposes the completed New project's root
    assert state["new_project_root"] == resolved
    # the creation turn survived the switch into the new project's session
    texts = [m["text"] for m in state["messages"]]
    assert any("a tiny demo cli" in t for t in texts)
    assert any("Project created at" in t for t in texts)
    assert state["threads"] and state["threads"][0]["message_count"] >= 2
    assert list((target / ".pedacito" / "gui" / "threads").glob("*.json"))
    # the outgoing (project-less) scope kept its own flushed copy
    assert list(core.threads_dir(None).glob("*.json"))
    # the SSE job-end event carries the hook the page listens for
    # (end_job clears job.active before persisting session status and
    # publishing the terminal bus event, so advance the cursor until it lands)
    ends = []
    cursor = 0
    deadline = time.monotonic() + 5.0
    while not ends and time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        events, gap = core.STATE.bus.wait(cursor, timeout=remaining)
        assert not gap
        if events:
            cursor = events[-1]["seq"]
            ends.extend(
                e for e in events
                if e.get("type") == "job"
                and e.get("state") == "end"
                and e.get("kind") == "new"
            )
    assert ends and ends[-1]["project_root"] == resolved


@pytest.mark.network
def test_new_switches_workspace_before_scaffolding_starts(
        gui, fake_port, monkeypatch):
    """The switch is not a post-build adoption: while the scaffold is STILL
    running, the active root is already the target -- indexed with 0 files --
    and the page can poll that state mid-build. Only after the build lands
    does the refresh pick up the written files."""
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    target = gui.tmp / "midbuild"
    gate = threading.Event()
    entered = threading.Event()
    seen = {}

    def fake_build(root, cfg, client, spec, **kw):
        # Entry into the scaffold: the workspace must ALREADY be switched
        # and indexed-empty (the page follows before the first file lands).
        state = gui.get("/api/state")[1]
        seen["root"] = state["root"]
        seen["has_index"] = state["has_index"]
        seen["index_files"] = state["index_files"]
        entered.set()
        assert gate.wait(15), "the test never released the build"
        (root / "main.py").write_text("def main():\n    return 0\n",
                                      encoding="utf-8")
        return 0

    monkeypatch.setattr(jobs.scaffold, "run_new", fake_build)
    status, _ = gui.post("/api/new", {"text": "a tiny demo cli",
                                      "project": str(target), "build": "build"})
    assert status == 202
    resolved = str(target.resolve())
    try:
        # Polling root+job alone can succeed before open_project has installed
        # the empty index. The contract starts at the fake scaffold's entry:
        # wait for that exact point, then the build remains blocked while the
        # page-facing state is checked.
        assert entered.wait(15), "the scaffold never started"
        # mid-build: the page already lives in the new project
        def switched(s):
            return s if s["root"] == resolved and s["job"] else None

        state = gui.wait_for(switched, 15)
        assert state, "the workspace never switched while the build ran"
        assert state["has_index"] is True
        assert state["index_files"] == 0
        assert state["job"]["kind"] == "new"
        assert state["scratchpad"] is False
    finally:
        gate.set()
    assert gui.wait_idle(30)
    # what the scaffold saw at entry matches the mid-build page state
    assert seen["root"] == resolved
    assert seen["has_index"] is True
    assert seen["index_files"] == 0
    state = gui.get("/api/state")[1]
    assert not state["error"], state["messages"]
    assert state["index_files"] == 1          # post-build refresh landed
    assert state["new_project_root"] == resolved
    # the creation turn lives in the NEW project's thread store
    assert list((target / ".pedacito" / "gui" / "threads").glob("*.json"))


def test_frontend_has_the_new_project_auto_switch_hook():
    """The page wires the backend hook: a finished `new` job adopts the
    project (path box + Task mode + state resync) without a manual refresh,
    with a /api/status fallback for a missed SSE event."""
    js = (Path(__file__).resolve().parents[1] / "pedacito" / "gui" / "static"
          / "app.js").read_text(encoding="utf-8")
    assert "function adoptNewProject(root)" in js
    assert "e.state === 'end'" in js
    assert "e.kind === 'new' && e.project_root" in js
    assert "s.new_project_root" in js
    assert "localStorage.setItem('pedacito_mode', 'task')" in js


# --- live hardware telemetry (fast endpoint, fresh actions, SSE push) ----------

def _hw_memory(used_ram=10.0, used_vram=4.0):
    return {
        "ram": {"total_gb": 64.0, "used_gb": used_ram},
        "vram": {"total_gb": 24.0, "used_gb": used_vram},
        "ram_total_gb": 64.0, "ram_used_gb": used_ram,
        "vram_total_gb": 24.0, "vram_used_gb": used_vram,
        "available": True,
    }


def test_hardware_endpoint_returns_fresh_memory_without_probing_servers(
        gui, monkeypatch):
    """GET /api/hardware answers from the profiler alone: the chip's fast
    poll must never contact a configured model server, and must bypass the
    snapshot TTL memo (use_cache=False)."""
    from pedacito import profiler as profiler_mod, servers
    # A configured local server exists, so a probing implementation would
    # have something to probe.
    gui.post("/api/settings/setup",
             {"base_url": "http://127.0.0.1:8123/v1", "model": "m",
              "vram_gb": "8"})
    calls = []

    def fake_snapshot(*a, **k):
        calls.append(k)
        return _hw_memory()

    def no_probes(*a, **k):
        raise AssertionError("/api/hardware must not probe model servers")

    monkeypatch.setattr(profiler_mod, "snapshot", fake_snapshot)
    monkeypatch.setattr(servers, "list_server_states", no_probes)
    status, j = gui.get("/api/hardware")
    assert status == 200 and j["ok"] is True
    assert calls and all(k.get("use_cache") is False for k in calls)
    assert j["memory"] == j["hardware"] == _hw_memory()
    assert j["vram"] == j["memory"]["vram"]
    assert j["ram"] == j["memory"]["ram"]
    assert j["badge"] == "VRAM: 4.0 / 24.0 GB | RAM: 10.0 / 64.0 GB"
    assert "servers" not in j


def test_hardware_endpoint_bypasses_the_snapshot_ttl(gui, monkeypatch):
    """Two polls inside SNAPSHOT_TTL must each measure again: the second
    answer reflects the new reading, not the memoized first one."""
    from pedacito import profiler as profiler_mod, servers
    readings = iter([10.0, 20.0])

    def fake_reader(*a, **k):
        return {"ram": {"total_gb": 64.0, "used_gb": next(readings),
                        "available_gb": 40.0},
                "vram": {"total_gb": 24.0, "used_gb": 4.0, "cards": []}}

    monkeypatch.setattr(servers, "get_hardware_memory", fake_reader)
    monkeypatch.setattr(profiler_mod, "_read_nvidia_smi", lambda **k: [])
    monkeypatch.setattr(profiler_mod, "_read_macos_memory", lambda **k: None)
    monkeypatch.setattr(profiler_mod, "_read_windows_memory", lambda **k: None)
    profiler_mod.clear_snapshot_cache()
    s1, j1 = gui.get("/api/hardware")
    s2, j2 = gui.get("/api/hardware")
    assert s1 == s2 == 200
    assert j1["ram"]["used_gb"] == 10.0
    assert j2["ram"]["used_gb"] == 20.0


def test_server_actions_bust_the_snapshot_cache(gui, monkeypatch):
    """Load, unload and pin answer with post-action memory: each clears the
    burst memo and recomputes with use_cache=False."""
    from pedacito import profiler as profiler_mod, servers
    cleared, snaps = [], []
    real_clear = profiler_mod.clear_snapshot_cache

    def spy_clear():
        cleared.append(True)
        real_clear()

    def spy_snapshot(*a, **k):
        snaps.append(k)
        return _hw_memory(used_ram=32.0, used_vram=20.0)

    monkeypatch.setattr(profiler_mod, "clear_snapshot_cache", spy_clear)
    monkeypatch.setattr(profiler_mod, "snapshot", spy_snapshot)
    monkeypatch.setattr(servers, "list_server_states", lambda *a, **k: [])
    monkeypatch.setattr(
        servers, "load_server_model",
        lambda target, model="", config=None, evict_others=False, kind="":
        {"ok": True, "action": "load", "server": target, "model": model})
    monkeypatch.setattr(
        servers, "unload_server_model",
        lambda target, model="", config=None, kind="":
        {"ok": True, "action": "unload", "server": target, "model": model})
    monkeypatch.setattr(
        servers, "pin_server_model",
        lambda target, model="", pinned=True, config=None, kind="":
        {"ok": True, "action": "pin", "server": target, "model": model,
         "pinned": pinned})
    for path, body in (
            ("/api/servers/load", {"server": "s", "model": "m"}),
            ("/api/servers/unload", {"server": "s", "model": "m"}),
            ("/api/servers/pin", {"server": "s", "model": "m",
                                  "pinned": True})):
        cleared.clear()
        snaps.clear()
        status, j = gui.post(path, body)
        assert status == 200 and j["ok"] is True, (path, j)
        assert cleared, f"{path} must clear the snapshot cache"
        assert snaps and snaps[-1].get("use_cache") is False, path
        assert j["memory"]["vram"]["used_gb"] == 20.0


def test_unload_response_reflects_post_action_memory(gui, monkeypatch):
    """End-to-end against the real TTL memo: a pre-action reading is cached,
    then the unload response carries the freed memory even inside the TTL."""
    from pedacito import profiler as profiler_mod, servers
    state = {"used_vram": 20.0}

    def fake_reader(*a, **k):
        return {"ram": {"total_gb": 64.0, "used_gb": 32.0,
                        "available_gb": 32.0},
                "vram": {"total_gb": 24.0, "used_gb": state["used_vram"],
                         "cards": []}}

    monkeypatch.setattr(servers, "get_hardware_memory", fake_reader)
    monkeypatch.setattr(profiler_mod, "_read_nvidia_smi", lambda **k: [])
    monkeypatch.setattr(profiler_mod, "_read_macos_memory", lambda **k: None)
    monkeypatch.setattr(profiler_mod, "_read_windows_memory", lambda **k: None)
    monkeypatch.setattr(servers, "list_server_states", lambda *a, **k: [])
    monkeypatch.setattr(
        servers, "unload_server_model",
        lambda target, model="", config=None, kind="":
        {"ok": True, "action": "unload", "server": target, "model": model})
    profiler_mod.clear_snapshot_cache()
    # Seed the memo with the pre-action reading (the 2 s burst cache).
    assert profiler_mod.snapshot()["vram"]["used_gb"] == 20.0
    state["used_vram"] = 4.0                     # the unload freed the VRAM
    status, j = gui.post("/api/servers/unload",
                         {"server": "s", "model": "m"})
    assert status == 200 and j["ok"] is True
    assert j["vram"]["used_gb"] == 4.0
    assert j["memory"]["vram"]["used_gb"] == 4.0


def test_job_completion_pushes_a_hardware_event(gui, monkeypatch):
    """A finished job emits a lightweight SSE 'hardware' event with a fresh
    snapshot so the topbar chip follows without a page refresh."""
    from pedacito import profiler as profiler_mod
    monkeypatch.setattr(profiler_mod, "snapshot",
                        lambda *a, **k: {"ram": {}, "vram": {},
                                         "marker": "done"})
    finished = threading.Event()
    job = jobs.spawn("check", "hw push test", lambda j: finished.set())
    assert job is not None
    assert finished.wait(10)
    assert gui.wait_idle(10)
    hw = []
    end = time.time() + 10
    while time.time() < end and not hw:
        events, _resync = core.STATE.bus.wait(0, timeout=0)
        hw = [e for e in events if e["type"] == "hardware"]
        if not hw:
            time.sleep(0.05)
    job.thread.join(5)
    assert hw and hw[-1]["memory"]["marker"] == "done"


def test_eviction_pushes_a_hardware_event(gui, monkeypatch):
    """The auto-evict handshake pushes fresh memory right after unloading
    the other servers, mid-run."""
    from pedacito import profiler as profiler_mod, servers
    monkeypatch.setattr(profiler_mod, "snapshot",
                        lambda *a, **k: {"ram": {}, "vram": {},
                                         "marker": "evicted"})
    monkeypatch.setattr(
        servers, "evict_other_local_servers",
        lambda target, config: {"ok": True,
                                "evicted": [{"server": "other"}],
                                "skipped": []})
    jobs._evict_other_servers(core.STATE.global_config())
    events, _resync = core.STATE.bus.wait(0, timeout=0)
    hw = [e for e in events if e["type"] == "hardware"]
    assert hw and hw[-1]["memory"]["marker"] == "evicted"


def test_frontend_wires_live_hardware_updates():
    """app.js + views/agents.js: one reactive S.memory store fed by the fast
    /api/hardware poll (guarded, paused when hidden, immediate on
    visibilitychange), the SSE push, and the Servers dialog's actions."""
    static = (Path(__file__).resolve().parents[1] / "pedacito" / "gui"
              / "static")
    js = ((static / "app.js").read_text(encoding="utf-8") + "\n"
          + (static / "views" / "agents.js").read_text(encoding="utf-8"))
    assert "memory: null," in js
    assert ("PDC.setMemory = (mem) => { if (mem) { S.memory = mem; emit(); } };"
            in js)
    assert "on('hardware', (ev) => PDC.setMemory(ev.memory));" in js
    badge = js[js.index("function HardwareBadge"):
               js.index("function serversDialog")]
    assert "PDC.api('/api/hardware')" in badge
    assert "setInterval(loadHw, 3000)" in badge
    assert "hwInFlight" in badge                     # no overlapping requests
    assert "document.hidden" in badge                # paused while hidden
    assert ("document.addEventListener('visibilitychange', onVisibility)"
            in badge)
    assert "setInterval(loadServers, 15000)" in badge
    assert "const mem = S.memory;" in badge
    assert "PDC.setMemory(j.memory)" in badge        # registry poll feeds it
    dialog = js[js.index("function serversDialog"):
                js.index("\nfunction procsDialog")]
    assert dialog.count("PDC.setMemory(j.memory)") == 2   # paint() + act()
    # One delayed hardware read after a successful Load/Unload catches the
    # ROCm/CUDA/OS reclamation lag without a manual refresh.
    assert "path === '/api/servers/load' || path === '/api/servers/unload'" \
        in dialog
    assert "PDC.api('/api/hardware')" in dialog
    assert "}, 1500);" in dialog
    # Load and unload route by the registry name AND carry the server kind.
    assert "{ server: s.name, kind: s.kind, model: sel.value }" in dialog
    assert "{ server: s.name, kind: s.kind," in dialog


@pytest.mark.network
def test_carry_transcript_appends_after_existing_history(gui, fake_port):
    """Rebuilding a project that already has a session: the carried creation
    turn is renumbered after the existing messages, so ids never collide."""
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    root = gui.tmp / "carry"
    root.mkdir()
    gui.post("/api/project", {"path": str(root), "profile": ""})
    assert gui.wait_idle(30)
    core.STATE.add_message("user", "existing turn")
    carried = [{"id": 1, "role": "user", "text": "build turn"},
               {"id": 2, "role": "assistant", "text": "built"}]
    core.STATE.carry_transcript(carried, title="the new project")
    msgs = core.STATE.messages_snapshot()
    texts = [m["text"] for m in msgs]
    # the open announcement leads; the carried turn lands after the history
    assert texts[-3:] == ["existing turn", "build turn", "built"]
    ids = [m["id"] for m in msgs]
    assert len(set(ids)) == len(ids) and ids == sorted(ids)
    assert core.STATE.threads[core.STATE.thread_id]["title"] == "the new project"


@pytest.mark.network
def test_new_project_preview_writes_nothing(gui, fake_port):
    gui.post("/api/settings/setup", {"base_url": f"http://127.0.0.1:{fake_port}/v1",
                                     "model": "fake-model", "vram_gb": "8"})
    target = gui.tmp / "brand-new"
    status, _ = gui.post("/api/run", {"mode": "new", "text": "a demo cli",
                                      "project": str(target), "build": "preview"})
    assert status == 202 and gui.wait_idle(30)
    assert not target.exists()
    # and it insists on a folder and a description
    gui.post("/api/run", {"mode": "new", "text": "a demo", "project": ""})
    assert gui.wait_idle(30)
    assert "directory" in core.STATE.messages[-1]["text"]
    gui.post("/api/run", {"mode": "new", "text": "", "project": str(target)})
    assert gui.wait_idle(30)
    assert "Describe" in core.STATE.messages[-1]["text"]


@pytest.mark.network
def test_auto_applies_by_default_backs_up_and_lists_changed_files(
        project, monkeypatch):
    from pedacito import fileio, workspace

    seen = {}
    app = project.root / "app.py"
    cfg = core.STATE.cfg
    before = (cfg.allow_write, cfg.allow_shell, cfg.backup)

    def fake_auto(ns, cfg, client, idx, root):
        seen.update(apply=ns.apply, backup=cfg.backup,
                    allow_write=cfg.allow_write, allow_shell=cfg.allow_shell)
        if ns.apply:
            snap = workspace.new_backup_dir(root, unique=True)
            fileio.backup_copy(app, snap / "app.py")   # pre-edit original
            # Write LF bytes explicitly: the file viewer returns the file's
            # bytes verbatim, and Windows text mode would otherwise store
            # CRLF and break the exact comparison below.
            app.write_bytes(APP.replace("print", "return").encode("utf-8"))
        return 0

    monkeypatch.setattr(jobs.cli_mod, "_cmd_auto", fake_auto)
    (project.root / "PLAN.md").write_text("# Plan\n\n- [x] change greet\n", encoding="utf-8")
    status, _ = project.post("/api/run", {"mode": "auto",
                                          "text": "make greet return"})
    assert status == 202 and project.wait_idle(30)
    assert seen == {"apply": True, "backup": True,
                    "allow_write": True, "allow_shell": True}
    # Auto's trust-boundary opt-ins are scoped to the run.
    assert (cfg.allow_write, cfg.allow_shell, cfg.backup) == before
    result = [m for m in core.STATE.messages
              if m.get("kind") == "result"][-1]
    assert "app.py" in result["text"] and result["files"] == ["app.py"]
    state = project.get("/api/state")[1]
    assert state["snapshots"]
    assert project.get("/api/file?path=app.py")[1]["text"].startswith(
        "def greet(name):\n    return")

    # ...but the explicit Plan only option still makes it read-only.
    seen.clear()
    project.post("/api/run", {"mode": "auto", "text": "plan only",
                              "plan_only": True})
    assert project.wait_idle(30)
    assert seen["apply"] is False
    # Plan-only must not inherit the trust-boundary opt-ins.
    assert (seen["allow_write"], seen["allow_shell"]) == before[:2]
    plan = [m for m in core.STATE.messages
            if m.get("kind") == "plan_ready"][-1]
    assert "Plan ready" in plan["text"]


# --- dual-GPU Scout + Architect (settings) ----------------------------------------

def test_dual_gpu_scout_architect_pairing_updates_the_topbar_badge(gui):
    _config(gui)                     # a user config with [profiles.m]
    assert gui.post("/api/settings/profile", {
        "file": "user", "action": "create", "name": "architect",
        "values": {"base_url": "http://127.0.0.1:1/v1", "model": "arch-27b",
                   "vram_gb": 24, "tier": "medium"}})[0] == 200
    # The scout endpoint points at a dead port on purpose: pairing is a
    # deterministic config write, never a liveness probe, so one GPU (or an
    # offline second card) can be configured today and used tomorrow.
    status, body = gui.post("/api/settings/scout", {
        "architect": "architect", "scout": "scout",
        "scout_spec": {"base_url": "http://127.0.0.1:9/v1",
                       "model": "scout-4b", "vram_gb": 8, "tier": "tiny"}})
    assert status == 200 and body["ok"], body
    assert body["scout"]["architect"] == "architect"
    assert body["scout"]["scout"] == "scout"
    assert "[profiles.scout]" in gui.cfg_path.read_text(encoding="utf-8")
    flat, profiles = config_mod._read(gui.cfg_path)
    assert flat["default_profile"] == "architect"
    assert flat["scout_profile"] == "scout"
    assert profiles["scout"]["vram_gb"] == 8
    assert profiles["scout"]["tier"] == "tiny"
    state = gui.get("/api/state")[1]
    assert state["profile"] == "architect"
    assert state["scout_profile"] == "scout"      # the topbar badge payload
    # Offline scout fallback: gather's client resolver returns the architect
    # client when the second server refuses the connection, without raising.
    from pedacito import roles
    cfg = config_mod.load(root=None, profile="architect",
                          require_hardware=False, warn_budgets=False)
    sentinel = object()
    assert roles.scout_client(cfg, sentinel) is sentinel
    # Re-saving without a spec keeps the two tables and the selectors.
    assert gui.post("/api/settings/scout", {
        "architect": "architect", "scout": "scout"})[0] == 200
    text = gui.cfg_path.read_text(encoding="utf-8")
    assert text.count("[profiles.scout]") == 1
    assert [ln for ln in text.splitlines()
            if ln.strip().startswith("scout_profile =")] == [
                'scout_profile = "scout"']
    # A missing profile is refused with guidance rather than half-written.
    status, bad = gui.post("/api/settings/scout", {
        "architect": "ghost", "scout": "scout"})
    assert status == 400 and "no profile named" in bad["detail"]


def test_autotune_offers_a_dual_gpu_architect_and_scout_split(gui):
    _config(gui)
    answers = {"hardware": "lt8", "model": "small", "codebase": "medium",
               "priority": "balanced"}
    answers["dual_gpu"] = "dual24_8"
    status, body = gui.post("/api/settings/autotune", answers)
    assert status == 200 and body["ok"]
    got = {c["key"]: c["value"] for c in body["changes"]}
    assert got["max_read_tokens"] == 1200
    assert got["max_total_model_calls"] == 40
    dual = body["dual_gpu"]
    assert dual["architect_vram_gb"] == 24 and dual["scout_vram_gb"] == 8
    assert dual["scout_tier"] == "tiny"
    assert dual["suggested_scout_name"] == "scout"
    assert "scout" in dual["reason"].lower()
    # The 16 GB scout option recommends a small tier and its own port.
    _status, big = gui.post("/api/settings/autotune",
                            {**answers, "dual_gpu": "dual24_16"})
    assert big["dual_gpu"]["scout_vram_gb"] == 16
    assert big["dual_gpu"]["scout_tier"] == "small"
    assert big["dual_gpu"]["scout_spec"]["base_url"].startswith(
        "http://localhost:")
    # The default single-GPU recommendation is unchanged.
    _status, plain = gui.post("/api/settings/autotune",
                              {k: v for k, v in answers.items()
                               if k != "dual_gpu"})
    assert "dual_gpu" not in plain


# --- MCP servers: CRUD, probe and the trust boundary ------------------------------

def test_mcp_servers_crud_probe_and_project_trust_boundary(gui, tmp_path):
    fake = Path(__file__).resolve().parent / "fake_mcp.py"
    spec = {"name": "fake", "transport": "stdio",
            "command": sys.executable, "args": [str(fake)],
            "env": {"FAKE_TOKEN": "x"}, "trusted": True, "enabled": True}
    status, body = gui.post("/api/mcp/servers", spec)
    assert status == 200 and body["ok"], body
    assert gui.cfg_path.exists()                 # created from TEMPLATE
    text = gui.cfg_path.read_text(encoding="utf-8")
    assert "[mcp_servers.fake]" in text
    assert 'command = ' in text and 'FAKE_TOKEN' in text
    row = next(s for s in body["servers"] if s["name"] == "fake")
    assert row["transport"] == "stdio" and row["trusted"] is True
    assert [t["name"] for t in row["tools"]] == ["echo"]

    # GET reflects the saved server and its live tools.
    status, got = gui.get("/api/mcp/servers")
    assert status == 200 and got["ok"]
    row = next(s for s in got["servers"] if s["name"] == "fake")
    assert [t["name"] for t in row["tools"]] == ["echo"]
    assert got["user_config"] == str(gui.cfg_path)

    # The test endpoint probes an unsaved body with the same normalisation.
    status, probe = gui.post("/api/mcp/servers/test", {
        "name": "probe", "transport": "stdio", "command": sys.executable,
        "args": [str(fake)]})
    assert status == 200 and probe["ok"], probe
    assert probe["transport"] == "stdio"
    assert [t["name"] for t in probe["tools"]] == ["echo"]

    # A trusted toggle keeps one table (no duplicate server).
    status, body = gui.post("/api/mcp/servers",
                            {**spec, "trusted": False})
    assert status == 200
    text = gui.cfg_path.read_text(encoding="utf-8")
    assert text.count("[mcp_servers.fake]") == 1
    assert "trusted = false" in text
    row = next(s for s in body["servers"] if s["name"] == "fake")
    assert row["trusted"] is False

    # §21: a project file may host execution-capable MCP servers only after
    # `pedacito trust`. Before that the write is refused and nothing changes.
    root = tmp_path / "mcp-proj"
    root.mkdir()
    project_cfg = root / ".pedacito.toml"
    project_cfg.write_text("[agent]\nmax_steps = 3\n", encoding="utf-8")
    core.STATE.root = root
    status, refused = gui.post("/api/mcp/servers",
                               {**spec, "name": "proj", "file": "project"})
    assert status == 400
    assert "not trusted" in refused["detail"]
    assert "[mcp_servers.proj]" not in project_cfg.read_text(encoding="utf-8")
    config_mod.trust_project(project_cfg)
    status, body = gui.post("/api/mcp/servers",
                            {**spec, "name": "proj", "file": "project"})
    assert status == 200, body
    assert "[mcp_servers.proj]" in project_cfg.read_text(encoding="utf-8")
    assert any(s["name"] == "proj" and s["source"] == "project"
               for s in body["servers"])

    # Delete removes the user table and its tools from the listing.
    status, body = gui.post("/api/mcp/servers/delete",
                            {"name": "fake", "file": "user"})
    assert status == 200 and body["deleted"] == "fake"
    assert "fake" not in [s["name"] for s in body["servers"]]
    assert "[mcp_servers.fake]" not in gui.cfg_path.read_text(encoding="utf-8")


# --- project memory and repair lessons -------------------------------------------

def test_memory_api_lists_adds_forgets_and_deletes_repair_lessons(gui, tmp_path):
    root = tmp_path / "memproj"
    root.mkdir()
    core.STATE.root = root
    status, body = gui.post("/api/memory", {
        "action": "add", "text": "tests run with pytest -q",
        "scope": "project"})
    assert status == 200 and body["stored"] is True
    assert any(e["text"] == "tests run with pytest -q"
               for e in body["entries"])
    assert (root / ".pedacito" / "memory.md").exists()
    # A duplicate is reported, not stored twice.
    status, dup = gui.post("/api/memory", {
        "action": "add", "text": "tests run with pytest -q"})
    assert dup["ok"] is False and dup["stored"] is False
    status, body = gui.get("/api/memory")
    assert status == 200 and any(e["text"].startswith("tests run")
                                 for e in body["entries"])
    status, body = gui.post("/api/memory", {
        "action": "forget", "text": "pytest"})
    assert body["forgot"] == 1
    assert not any(e["text"].startswith("tests run") for e in body["entries"])

    facts = root / ".pedacito" / "micro_facts.json"
    facts.write_text(json.dumps({
        "anti_patterns": [{"lesson_id": "L1", "kind": "import",
                           "text": "the package export was missing"}],
        "promoted": [{"lesson_id": "L2", "kind": "lint",
                      "text": "unused import in src/web",
                      "promoted_to": ".pedacito/rules/auto_src.md"}],
    }), encoding="utf-8")
    status, body = gui.get("/api/memory")
    assert any(x["lesson_id"] == "L1" for x in body["lessons"])
    assert any(x["lesson_id"] == "L2" for x in body["promoted"])
    status, body = gui.post("/api/memory",
                            {"action": "forget_lesson", "id": "L1"})
    assert body["forgot"] == 1
    assert not any(x.get("lesson_id") == "L1" for x in body["lessons"])


# --- background dev servers -------------------------------------------------------

def test_procs_api_starts_lists_logs_and_stops_a_server(gui, tmp_path):
    from pedacito import processes
    root = tmp_path / "serveproj"
    root.mkdir()
    core.STATE.root = root
    cfg = config_mod.Config()
    cfg.serve_wait = 0.2
    core.STATE.cfg = cfg
    status, body = gui.post("/api/procs", {
        "action": "start", "name": "demo",
        "command": [sys.executable, "-u", "-c",
                    "import time; print('server ready'); time.sleep(30)"]})
    assert status == 200 and body["ok"], body
    name = body["process"]["name"]
    try:
        status, listed = gui.get("/api/procs")
        assert status == 200
        assert any(p["name"] == name for p in listed["processes"])
        status, logs = gui.post("/api/procs",
                                {"action": "logs", "name": name})
        assert status == 200 and "server ready" in logs["logs"]
        status, stopped = gui.post("/api/procs",
                                   {"action": "stop", "name": name})
        assert status == 200 and stopped["ok"], stopped
        assert not any(p["name"] == name and p["status"] == "running"
                       for p in stopped["processes"])
    finally:
        try:
            processes.stop(root, name)
        except Exception:
            pass


# --- project reset ---------------------------------------------------------------

def test_project_reset_dry_run_preview_then_stop_and_keep_authored_state(
        gui, tmp_path):
    from pedacito import processes, workspace
    root = tmp_path / "resetproj"
    root.mkdir()
    state = workspace.state_dir(root)
    state.mkdir(parents=True, exist_ok=True)
    (state / "memory.md").write_text("# memory\n- a fact\n", encoding="utf-8")
    (state / "rules").mkdir()
    (state / "rules" / "a.md").write_text("a rule\n", encoding="utf-8")
    (state / "sessions").mkdir()
    (state / "sessions" / "s.md").write_text("session\n", encoding="utf-8")
    (state / "index.json").write_text("{}\n", encoding="utf-8")
    rec = processes.start(root, [sys.executable, "-c",
                                 "import time; time.sleep(60)"], wait=0.2)
    core.STATE.root = root
    try:
        status, preview = gui.post("/api/project/reset", {
            "dry_run": True, "keep_memory": True, "keep_config": True})
        assert status == 200 and preview["ok"] and preview["dry_run"]
        assert "memory.md" in preview["kept"]
        assert "rules" in preview["kept"]
        assert "sessions" in preview["removed"]
        assert preview["files"] >= 2
        assert rec["name"] in preview["would_stop"]
        # A preview changes nothing.
        assert (state / "sessions" / "s.md").exists()
        assert any(p["name"] == rec["name"] and p["status"] == "running"
                   for p in processes.list_procs(root))

        status, done = gui.post("/api/project/reset", {
            "keep_memory": True, "keep_config": True})
        assert status == 200 and done["ok"], done
        assert rec["name"] in done["stopped"]
        assert (state / "memory.md").exists()
        assert (state / "rules" / "a.md").exists()
        assert not (state / "sessions").exists()
        assert not (state / "index.json").exists()
        assert (root / ".pedacito").is_dir()      # recreated, empty-ish
        assert processes.list_procs(root) == []   # registry was cleared
    finally:
        try:
            processes.stop(root, rec["name"])
        except Exception:
            pass


# --- on-demand checks and prune ----------------------------------------------------

def test_project_check_and_prune_endpoints(gui, tmp_path, monkeypatch):
    from pedacito import domcheck, workspace
    root = tmp_path / "checkproj"
    root.mkdir()
    core.STATE.root = root
    (root / "index.html").write_text(
        '<!doctype html><script src="missing.js"></script>\n',
        encoding="utf-8")
    status, web = gui.post("/api/project/check", {"kind": "webcheck"})
    assert status == 200 and web["ok"] and web["kind"] == "webcheck"
    assert web["passed"] is False and web["findings"]
    assert "missing.js" in web["report"]

    status, diag = gui.post("/api/project/check", {"kind": "diagnose"})
    assert status == 200 and diag["ok"] and diag["kind"] == "diagnose"
    assert isinstance(diag["passed"], bool) and diag["report"]

    monkeypatch.setattr(
        domcheck, "check",
        lambda root, entry="", timeout=45, baseline=None:
        domcheck.DomResult(entry="index.html", findings=[], snapshot={}))
    status, dom = gui.post("/api/project/check", {"kind": "domcheck"})
    assert status == 200 and dom["ok"] and dom["passed"] is True
    assert dom["entry"] == "index.html"
    status, bad = gui.post("/api/project/check", {"kind": "nope"})
    assert status == 400 and not bad["ok"]

    sessions = workspace.state_dir(root, "sessions")
    sessions.mkdir(parents=True)
    for name in ("20260101.md", "20260102.md", "20260103.md"):
        (sessions / name).write_text("x\n", encoding="utf-8")
    workspace.new_backup_dir(root, when="20260101-000000", unique=True)
    workspace.new_backup_dir(root, when="20260102-000000", unique=True)
    status, preview = gui.post("/api/project/prune", {
        "keep_sessions": 1, "keep_backups": 1, "dry_run": True})
    assert status == 200 and preview["dry_run"]
    assert preview["removed"]["sessions"] == 2
    assert preview["removed"]["backups"] == 1
    assert len(list(sessions.glob("*.md"))) == 3        # preview only
    status, done = gui.post("/api/project/prune", {
        "keep_sessions": 1, "keep_backups": 1})
    assert status == 200 and not done["dry_run"]
    assert done["removed"]["sessions"] == 2
    assert len(list(sessions.glob("*.md"))) == 1
    assert len(workspace.list_backups(root)) == 1


# --- saved theme with no project open ---------------------------------------------

def test_theme_persists_and_loads_with_no_project_open(gui):
    assert core.STATE.root is None
    status, body = gui.post("/api/settings/theme", {"gui_theme": "jazz_solo"})
    assert status == 200 and body["ok"] and body["persisted"] is True
    assert body["created"] is True
    assert 'gui_theme = "jazz_solo"' in gui.cfg_path.read_text(encoding="utf-8")
    # Simulate a fresh GUI process: no live project config, no theme cache.
    core.STATE.cfg = None
    core.STATE._user_cfg = None
    core.STATE._user_cfg_stamp = None
    _status, st = gui.get("/api/state")
    assert st["gui_theme"] == "jazz_solo"
    # The initial HTML already carries the saved theme (no first-paint flash).
    status, _headers, html = gui.req("GET", "/")
    assert status == 200 and b'data-theme="jazz_solo"' in html
    # A later pick persists in place and is what the next load reports.
    assert gui.post("/api/settings/theme",
                    {"gui_theme": "trapper_keeper"})[0] == 200
    core.STATE.cfg = None
    core.STATE._user_cfg = None
    core.STATE._user_cfg_stamp = None
    assert gui.get("/api/state")[1]["gui_theme"] == "trapper_keeper"
    assert 'data-theme="trapper_keeper"' in gui.req("GET", "/")[2].decode()


# --- WP-07 concurrency, resync, reset & theme hardening -----------------------

def test_bus_wait_resyncs_when_after_exceeds_seq(gui):
    bus = core.Bus()
    t0 = time.monotonic()
    events, resync = bus.wait(10, 5.0)
    assert events == [] and resync is True
    assert time.monotonic() - t0 < 1.0
    bus.publish("x", n=1)
    assert bus.wait(10, 5.0) == ([], True)
    # SSE stream with a stale Last-Event-ID after restart triggers resync
    conn = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=5)
    conn.request("GET", "/events?since=999999")
    resp = conn.getresponse()
    assert resp.status == 200
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert "event: resync" in body


def test_project_reset_clears_state_agent_alongside_idx(gui):
    root = gui.tmp / "reset-agent-proj"
    root.mkdir()
    (root / ".pedacito").mkdir()
    with core.STATE.lock:
        core.STATE.root = root
        core.STATE.cfg = config_mod.Config()
        core.STATE.idx = object()
        core.STATE.agent = object()
    status, body = gui.post("/api/project/reset", {})
    assert status == 200 and body["ok"] is True
    with core.STATE.lock:
        assert core.STATE.idx is None
        assert core.STATE.agent is None


def test_save_theme_does_not_clobber_live_client_or_agent(gui):
    sentinel_client = object()
    sentinel_agent = object()
    cfg = config_mod.Config()
    with core.STATE.lock:
        core.STATE.cfg = cfg
        core.STATE.client = sentinel_client
        core.STATE.agent = sentinel_agent
        core.STATE.job = core.Job(99, "task", "running")
    try:
        status, body = gui.post("/api/settings/theme", {"gui_theme": "nord"})
        assert status == 200 and body["ok"] is True
        with core.STATE.lock:
            assert core.STATE.client is sentinel_client
            assert core.STATE.agent is sentinel_agent
            assert core.STATE.cfg.gui_theme == "nord"
    finally:
        with core.STATE.lock:
            core.STATE.job = None


def test_llm_error_recorded_once_in_chat(gui):
    from pedacito.llm import LLMError

    def fail_llm(job):
        raise LLMError("model down")

    jobs.spawn("task", "failing llm", fail_llm)
    assert gui.wait_idle(10)
    matches = [m for m in core.STATE.messages if "model down" in m.get("text", "")]
    assert len(matches) == 1
    assert matches[0]["role"] == "error"


def test_restore_and_rename_refuse_while_job_active(gui):
    root = gui.tmp / "busy-guards"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    with core.STATE.lock:
        core.STATE.root = root
        core.STATE.cfg = config_mod.Config()
        core.STATE.job = core.Job(101, "task", "busy")
    try:
        s1, b1 = gui.post("/api/checkpoints/restore", {"id": "cp-1"})
        assert s1 == 409 and b1["ok"] is False
        s2, b2 = gui.post("/api/refactor/rename", {"old": "x", "new": "y"})
        assert s2 == 409 and b2["ok"] is False
    finally:
        with core.STATE.lock:
            core.STATE.job = None


def test_new_tab_on_indexed_project_does_not_hydrate_chunks(tmp_path, monkeypatch):
    """A + New Tab on an indexed project must stay lazy.

    Regression: the background session index load used to call
    ``apply_index`` -> ``len(idx.chunks)``, which hydrated every chunk row
    while holding ``Index._lock``. The new tab's first /api/snapshot then
    blocked in ``files_signature`` -> ``len(idx.files)`` on that lock, leaving
    the tab stuck on ``RT.identityResolved=false`` until hydration finished.
    """
    from pedacito import index as index_mod
    from pedacito import index_store

    cfg_path = tmp_path / "cfg" / "config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "USER_CONFIG", cfg_path)

    root = tmp_path / "indexed_proj"
    pkg = root / "pkg"
    pkg.mkdir(parents=True)
    for i in range(20):
        (pkg / f"mod_{i}.py").write_text(
            f"def fn_{i}(x):\n    return x + {i}\n\n\n"
            f"class Klass_{i}:\n    def method(self):\n        return {i}\n",
            encoding="utf-8",
        )
    cfg = config_mod.Config()
    built = index_mod.build([str(root)], cfg, client=None, root=root,
                            summarise=False, verbose=False)
    expected_files = len(built.files)
    expected_chunks = len(built.chunks)
    assert expected_files >= 20
    assert expected_chunks >= 40

    hydration_calls = []

    def _no_hydration(self):
        hydration_calls.append("hydrate")
        raise AssertionError("full chunk hydration was triggered")

    monkeypatch.setattr(index_mod.Index, "_ensure_all_chunks_loaded",
                        _no_hydration)
    monkeypatch.setattr(index_store.IndexStore, "get_all_chunks",
                        _no_hydration)

    class _FakeClient:
        def __init__(self, cfg):
            self.cfg = cfg
            self.stats = {}

    registry = core.SessionRegistry()
    base = registry.default()
    base.root = root
    base.cfg = cfg
    base.client = _FakeClient(cfg)

    started = time.monotonic()
    st = registry.create_session(session_id="indexed-tab", activate=False)
    assert st._lazy_index_event is not None
    assert st._lazy_index_event.wait(5.0), \
        "background index load did not finish"
    assert time.monotonic() - started < 5.0

    assert st.index_meta["indexed"] is True
    assert st.index_meta["files"] == expected_files
    assert st.index_meta["chunks"] == expected_chunks

    snap = st.snapshot()
    assert snap["status"]["index_files"] == expected_files
    assert snap["status"]["index_chunks"] == expected_chunks

    # The new tab's isolated index must still be lazy, and the cheap counts
    # must be available without touching the `chunks` hydration path.
    assert st._idx is not None
    assert st._idx._all_chunks_loaded is False
    assert st._idx.file_count == expected_files
    assert st._idx.chunk_count == expected_chunks
    assert hydration_calls == []
    registry.remove("indexed-tab")


def test_lazy_index_load_does_not_deadlock_commands_state_lock(
        tmp_path, monkeypatch):
    """Regression: `/api/commands` resolves `.idx` outside `State.lock`.

    The background lazy-index loader used to hold `_lazy_index_lock` across
    the whole `Index.load()` and then take `State.lock` to install the index.
    A request holding `State.lock` while reading `.idx` entered
    `_ensure_lazy_index()` and waited for `_lazy_index_lock` -- a lock-order
    inversion that deadlocked new-tab `/api/commands` and `/api/snapshot`
    until the page hung on `RT.switchingSession=true`.
    """
    from pedacito import index as index_mod
    from pedacito.gui.routes import files as files_routes

    cfg_path = tmp_path / "cfg" / "config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "USER_CONFIG", cfg_path)

    root = tmp_path / "deadlock_proj"
    root.mkdir()
    (root / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    cfg = config_mod.Config()
    index_mod.build([str(root)], cfg, client=None, root=root,
                    summarise=False, verbose=False)

    entered_load = threading.Event()
    release_load = threading.Event()
    real_load = index_mod.Index.load

    def _slow_load(cls, root_arg):
        entered_load.set()
        if not release_load.wait(5.0):
            raise AssertionError("slow index load was never released")
        return real_load(root_arg)

    monkeypatch.setattr(index_mod.Index, "load", classmethod(_slow_load))

    class _FakeClient:
        def __init__(self, cfg):
            self.cfg = cfg
            self.stats = {}

    registry = core.SessionRegistry()
    base = registry.default()
    base.root = root
    base.cfg = cfg
    base.client = _FakeClient(cfg)
    st = registry.create_session(session_id="deadlock-tab", activate=False)

    entered_ensure = threading.Event()
    orig_ensure = core.State._ensure_lazy_index

    def _traced_ensure(self):
        entered_ensure.set()
        return orig_ensure(self)

    monkeypatch.setattr(core.State, "_ensure_lazy_index", _traced_ensure)
    # Route functions are rebound onto the server module's globals.
    monkeypatch.setattr(server, "STATE", st)

    result = {}

    def _commands():
        try:
            result["resp"] = files_routes._commands_list({})
        except BaseException as exc:  # pragma: no cover - surfaced below
            result["error"] = exc

    worker = threading.Thread(target=_commands, daemon=True,
                              name="test-commands-deadlock")
    worker.start()
    try:
        assert entered_load.wait(5.0), "background index load did not start"
        assert entered_ensure.wait(5.0), "commands route did not resolve idx"
        # Release the slow load only after the route is resolving `.idx`.
        release_load.set()
        worker.join(5.0)
        assert not worker.is_alive(), \
            "lazy index load deadlocked with State.lock"
        assert "error" not in result and "resp" in result, result.get("error")
        status, body = result["resp"]
        assert status == 200 and body["ok"] is True
        assert st._lazy_index_pending is False
        assert st._idx is not None
    finally:
        release_load.set()
        worker.join(1.0)
        registry.remove("deadlock-tab")
