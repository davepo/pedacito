"""Dogfood v0.5.1 Batch A: SessionStore, daemon blackboard, permission relay.

Covers the eight bugs assigned to this work package:

* BUG-5105 -- `metadata`, `title` and branch `summary` are redacted at rest.
* BUG-5106 -- SessionStore turns are appended incrementally and survive an
  interrupted run.
* BUG-5107 -- CLI turns carry their task checkpoint ids and `tree` shows them.
* BUG-5109 -- `--channels` names unknown/unconfigured channels loudly.
* BUG-5110 -- blackboard publish validates `payload`, `scope` and `topic`.
* BUG-5111 -- an advisory lock cannot be taken for a ghost session.
* BUG-5112 -- `agents`/`sessions` accept `--state-dir` and name it.
* BUG-5117 -- the relay coerces mappings and rejects other types cleanly.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import channels  # noqa: E402
from pedacito import daemon  # noqa: E402
from pedacito import session_store as ss  # noqa: E402
from pedacito.channels import PermissionRelay  # noqa: E402
from pedacito.cli import build_parser  # noqa: E402
from pedacito.cli.dispatch import (  # noqa: E402
    _SessionMirror,
    _persist_session_store,
)
from pedacito.config import Config  # noqa: E402

SECRET = "sk-test1234567890abcdefghij123456"


# --------------------------------------------------------------------------- #
# BUG-5105: redaction at rest
# --------------------------------------------------------------------------- #
def test_metadata_title_and_summary_are_redacted_at_rest(tmp_path):
    store = ss.SessionStore(tmp_path)
    rec = store.create_session(
        title=f"redaction probe {SECRET}", mode="ask",
        metadata={"nested": {"key": SECRET}, "list": [SECRET, {"deep": SECRET}]})
    store.append_turn(rec.session_id, "user", f"deploy with {SECRET}")
    turn = store.append_turn(
        rec.session_id, "assistant", "ok",
        metadata={"note": f"nested {SECRET}",
                  "items": [SECRET, {"deep": SECRET}],
                  "number": 7})
    store.fork_branch(rec.session_id, "feature",
                      summary=f"experiment with {SECRET}")
    store.close()

    # Nothing plaintext survives in the database (or its WAL sidecar).
    db_dir = tmp_path / ".pedacito"
    raw = b"".join(p.read_bytes() for p in db_dir.glob("sessions.db*")
                   if p.is_file())
    assert SECRET.encode("utf-8") not in raw

    # The redacted structure is still usable (and the numeric leaf survives).
    check = ss.SessionStore(tmp_path)
    try:
        got = check.get_turn(turn.turn_id)
        assert "REDACTED" in got.metadata["note"]
        assert "REDACTED" in got.metadata["items"][0]
        assert "REDACTED" in got.metadata["items"][1]["deep"]
        assert got.metadata["number"] == 7
        sess = check.get_session(rec.session_id)
        assert SECRET not in sess.title
        assert "REDACTED" in sess.title
        branch = check.list_branches(rec.session_id)[-1]
        assert SECRET not in branch.summary
        assert "REDACTED" in branch.summary
    finally:
        check.close()


# --------------------------------------------------------------------------- #
# BUG-5106: incremental persistence (interrupted runs keep their transcript)
# --------------------------------------------------------------------------- #
def test_session_mirror_writes_user_turn_before_the_task(tmp_path):
    mirror = _SessionMirror(tmp_path, "ask", "add tag filtering").start()
    try:
        # A second connection sees the user turn while the run is still open.
        probe = ss.SessionStore(tmp_path)
        try:
            sess = probe.latest_session(mode="ask")
            assert sess is not None
            chain = probe.lineage(sess.session_id)
            assert [t.role for t in chain] == ["user"]
            assert chain[0].content == "add tag filtering"
            # Each assistant turn lands as it is produced, not at exit.
            mirror.turn("assistant", "first answer")
            chain = probe.lineage(sess.session_id)
            assert [t.role for t in chain] == ["user", "assistant"]
            assert chain[-1].content == "first answer"
        finally:
            probe.close()
    finally:
        mirror.close()

    store = ss.SessionStore(tmp_path)
    try:
        sess = store.latest_session(mode="ask")
        assert [t.role for t in store.lineage(sess.session_id)] == \
            ["user", "assistant"]
    finally:
        store.close()


def test_session_mirror_capture_flushes_on_interrupt(tmp_path):
    mirror = _SessionMirror(tmp_path, "ask", "work").start()
    # The KeyboardInterrupt handler calls capture(); duplicate content must not
    # create a second copy, but every distinct assistant turn is kept.
    mirror.capture([{"role": "assistant", "content": "partial answer"},
                    {"role": "user", "content": "keep going"}],
                   reply="partial answer")
    mirror.close()
    store = ss.SessionStore(tmp_path)
    try:
        sess = store.latest_session(mode="ask")
        chain = store.lineage(sess.session_id)
        assert [t.role for t in chain] == ["user", "assistant"]
        assert chain[-1].content == "partial answer"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# BUG-5107: checkpoint links + lockstep rewind
# --------------------------------------------------------------------------- #
def test_render_tree_shows_checkpoint_links(tmp_path):
    store = ss.SessionStore(tmp_path)
    try:
        rec = store.create_session(mode="ask")
        store.append_turn(rec.session_id, "user", "hi",
                          checkpoint_id="cp_0001_aaaa")
        store.append_turn(rec.session_id, "assistant", "done",
                          checkpoint_id="cp_0002_bbbb")
        tree = store.render_tree(rec.session_id, ascii_only=True)
        assert "[cp_0001_aaaa]" in tree
        assert "[cp_0002_bbbb]" in tree
    finally:
        store.close()


def test_session_mirror_links_task_checkpoints(tmp_path):
    mirror = _SessionMirror(tmp_path, "ask", "task").start()
    mirror.capture([], "done", checkpoint_id="cp_0002_bbbb",
                   pre_checkpoint_id="cp_0001_aaaa")
    mirror.close()
    store = ss.SessionStore(tmp_path)
    try:
        sess = store.latest_session(mode="ask")
        chain = store.lineage(sess.session_id)
        assert chain[0].checkpoint_id == "cp_0001_aaaa"
        assert chain[1].checkpoint_id == "cp_0002_bbbb"
        # Rewinding to the user turn resolves the pre-run baseline, so a
        # caller restores the files that task started from.
        res = store.rewind(sess.session_id, chain[0].turn_id,
                           restore_files=False)
        assert res.ok and res.checkpoint_id == "cp_0001_aaaa"
    finally:
        store.close()


def test_persist_session_store_mirrors_checkpoint_ids(tmp_path):
    tr = SimpleNamespace(reply="done", checkpoint_id="cp_post",
                         pre_checkpoint_id="cp_pre")
    _persist_session_store(tmp_path, "chat", "task", tr, [],
                           checkpoint_id="cp_post",
                           pre_checkpoint_id="cp_pre")
    store = ss.SessionStore(tmp_path)
    try:
        sess = store.latest_session(mode="chat")
        chain = store.lineage(sess.session_id)
        assert chain[0].checkpoint_id == "cp_pre"
        assert chain[1].checkpoint_id == "cp_post"
    finally:
        store.close()


def test_task_result_carries_checkpoint_fields():
    from pedacito.loop import types as loop_types
    fields = loop_types.TaskResult.__dataclass_fields__
    assert "checkpoint_id" in fields
    assert "pre_checkpoint_id" in fields


# --------------------------------------------------------------------------- #
# BUG-5109: --channels names unknown / unconfigured channels
# --------------------------------------------------------------------------- #
def test_selection_warning_names_unknown_and_unconfigured():
    cfg = Config()
    cfg.permission_relay_channels = []
    msg = channels.selection_warning(cfg, "ntfy,telegram,nosuchchannel")
    assert msg.startswith("relay: 0 of 3 channels active")
    assert "unknown: nosuchchannel" in msg
    assert "unconfigured: ntfy, telegram" in msg


def test_selection_warning_is_quiet_when_all_channels_are_active():
    cfg = Config()
    cfg.permission_relay_channels = [
        {"name": "phone", "kind": "ntfy", "url": "https://ntfy.example/x"},
    ]
    assert channels.selection_warning(cfg, "phone") == ""
    msg = channels.selection_warning(cfg, "phone,slack")
    assert "relay: 1 of 2 channels active" in msg
    assert "unconfigured: slack" in msg
    assert "unknown:" not in msg


def test_cmd_ops_channels_warning_wraps_the_helper():
    from pedacito.cli import cmd_ops
    cfg = Config()
    cfg.permission_relay_channels = []
    warning = cmd_ops._channels_warning(cfg, "nosuchchannel")
    assert "unknown: nosuchchannel" in warning
    assert "relay: 0 of 1 channels active" in warning


# --------------------------------------------------------------------------- #
# daemon helpers
# --------------------------------------------------------------------------- #
def _request(info, method, path, body=None, *, token=None, timeout=4.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Pedacito-Token"] = token
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data, headers=headers,
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload


@pytest.fixture
def daemon_server(tmp_path):
    srv = daemon.DaemonServer(state_dir=tmp_path / "state")
    info = srv.start()
    try:
        yield srv, info
    finally:
        srv.stop()


# --------------------------------------------------------------------------- #
# BUG-5110: publish validation
# --------------------------------------------------------------------------- #
def test_publish_rejects_invalid_payload_scope_and_topic(daemon_server):
    srv, info = daemon_server
    token = info["token"]
    code, body = _request(
        info, "POST", "/v1/blackboard/publish",
        {"scope": "global", "topic": "status", "payload": "not-a-dict"},
        token=token)
    assert code == 400
    assert body["field"] == "payload"
    assert "object" in body["error"]

    code, body = _request(
        info, "POST", "/v1/blackboard/publish",
        {"scope": "  ", "topic": "status", "payload": {}}, token=token)
    assert code == 400
    assert body["field"] == "scope"

    code, body = _request(
        info, "POST", "/v1/blackboard/publish",
        {"scope": "global", "topic": "", "payload": {}}, token=token)
    assert code == 400
    assert body["field"] == "topic"

    # A valid message still round-trips (absent payload stays an empty dict).
    code, body = _request(
        info, "POST", "/v1/blackboard/publish",
        {"scope": "global", "topic": "finding", "payload": {"a": 1}},
        token=token)
    assert code == 200 and body["ok"] is True
    assert body["message"]["payload"] == {"a": 1}

    code, body = _request(
        info, "POST", "/v1/blackboard/publish",
        {"scope": "global", "topic": "finding"}, token=token)
    assert code == 200 and body["message"]["payload"] == {}


# --------------------------------------------------------------------------- #
# BUG-5111: ghost sessions cannot hold advisory locks
# --------------------------------------------------------------------------- #
def test_lock_for_unknown_session_is_refused(daemon_server, tmp_path):
    srv, info = daemon_server
    token = info["token"]
    code, body = _request(
        info, "POST", "/v1/blackboard/locks",
        {"scope": "global", "rel_path": "ghost.py",
         "session_id": "ses_does_not_exist"}, token=token)
    assert code == 404
    assert "unknown session" in body["error"]
    assert body["field"] == "session_id"
    code, listed = _request(
        info, "GET", "/v1/blackboard/locks?scope=global", token=token)
    assert listed["locks"] == []

    root = tmp_path / "proj"
    root.mkdir()
    code, created = _request(
        info, "POST", "/v1/sessions", {"root": str(root)}, token=token)
    sid = created["session_id"]
    code, body = _request(
        info, "POST", "/v1/blackboard/locks",
        {"scope": "global", "rel_path": "app.py", "session_id": sid},
        token=token)
    assert code == 200 and body["ok"] is True

    # Releasing an existing lock survives the holder disappearing, so a ghost
    # lock can still be cleaned up.
    srv._sessions.pop(sid, None)
    code, body = _request(
        info, "POST", "/v1/blackboard/locks",
        {"scope": "global", "rel_path": "app.py", "session_id": sid,
         "action": "release"}, token=token)
    assert code == 200 and body["released"] is True

    # With neither a live session nor a held lock, acquiring is a 404 again.
    code, body = _request(
        info, "POST", "/v1/blackboard/locks",
        {"scope": "global", "rel_path": "app.py", "session_id": sid},
        token=token)
    assert code == 404


# --------------------------------------------------------------------------- #
# BUG-5112: agents/sessions --state-dir
# --------------------------------------------------------------------------- #
def test_agents_and_sessions_parser_accept_state_dir():
    parser = build_parser()
    for argv in (["agents", "list", "--state-dir", "C:/tmp/daemon-state"],
                 ["sessions", "--state-dir", "C:/tmp/daemon-state"]):
        args = parser.parse_args(argv)
        assert args.state_dir == "C:/tmp/daemon-state"


def test_agents_empty_list_names_the_checked_state_dir(tmp_path, capsys):
    from pedacito import cli
    state = tmp_path / "empty-state"
    code = cli.main(["agents", "list", "--state-dir", str(state)])
    assert code == 0
    out = capsys.readouterr().out
    assert "daemon not running" in out
    assert str(state) in out

    code = cli.main(["sessions", "--state-dir", str(state)])
    assert code == 0
    out = capsys.readouterr().out
    assert str(state) in out


def test_agents_empty_list_against_a_running_daemon_names_state_dir(
        tmp_path, capsys):
    from pedacito import cli
    state = tmp_path / "live-state"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    try:
        # Point the CLI at the live daemon: no sessions were created there.
        code = cli.main(["agents", "list", "--state-dir", str(state)])
        assert code == 0
        out = capsys.readouterr().out
        assert str(state) in out
        assert "no active sessions" in out
        assert info["url"]
    finally:
        srv.stop()


# --------------------------------------------------------------------------- #
# BUG-5117: relay accepts mappings, rejects other types cleanly
# --------------------------------------------------------------------------- #
def test_relay_send_prompt_accepts_a_mapping():
    relay = PermissionRelay([], Config())
    outcomes = relay.send_prompt(
        {"request_id": "perm-1", "capability": "shell",
         "target": "pytest -q"})
    assert outcomes == {}
    assert "perm-1" in relay._pending
    pending = relay._pending["perm-1"]
    assert pending.session_id == ""
    assert pending.expires_at > 0
    assert relay.release_all() == 1


def test_relay_register_accepts_a_mapping():
    relay = PermissionRelay([], Config())
    relay.register({"request_id": "perm-2", "session_id": "ses_a",
                    "capability": "shell", "target": "pytest -q",
                    "reason": "tests", "callback_token": "n",
                    "expires_at": 1234.5})
    assert relay._pending["perm-2"].expires_at == 1234.5


@pytest.mark.parametrize("bad", [["not", "a", "prompt"], 42, object()])
def test_relay_invalid_prompt_type_raises_clear_typeerror(bad):
    relay = PermissionRelay([], Config())
    with pytest.raises(TypeError) as err:
        relay.send_prompt(bad)
    assert "RelayPrompt" in str(err.value)
    with pytest.raises(TypeError) as err:
        relay.register(bad)
    assert "RelayPrompt" in str(err.value)
