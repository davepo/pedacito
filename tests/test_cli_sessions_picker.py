"""WP-5401: the unified `pdc sessions` picker and `/api/sessions` REST routes.

Covers list/search/rename/pin/unpin/archive/unarchive, ``--search``/``-q``,
``--scope``, ``--branch``, ``--from-pr``, ``--pinned``, ``--archived``,
``--limit``, ``--json`` (the ``{"sessions": [...]}`` contract), live daemon
merging, and the GUI ``/api/sessions/search`` + rename/pin/archive handlers.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli  # noqa: E402
from pedacito import session_store as ss  # noqa: E402


def _seed(proj: Path):
    """Create a project store with a couple of sessions and return them."""
    with ss.SessionStore(proj) as store:
        a = store.create_session(title="Fix login", mode="ask",
                                 git_branch="feat/login")
        store.append_turn(a.session_id, "user", "please fix the login bug")
        b = store.create_session(title="Add feature", mode="chat",
                                 git_branch="main",
                                 pr_url="https://github.com/o/r/pull/123")
        store.append_turn(b.session_id, "assistant", "feature shipped")
    return a.session_id, b.session_id


def _run(argv):
    return cli.main(argv)


def _out(capsys):
    return capsys.readouterr().out


# --------------------------------------------------------------------------- #
# list + --json contract
# --------------------------------------------------------------------------- #
def test_sessions_list_json_contract(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    a, b = _seed(proj)
    code = _run(["sessions", "--project", str(proj), "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert set(payload.keys()) == {"sessions"}
    ids = [s["session_id"] for s in payload["sessions"]]
    assert set(ids) == {a, b}


def test_sessions_list_human_shows_titles(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed(proj)
    code = _run(["sessions", "--project", str(proj)])
    assert code == 0
    out = _out(capsys)
    assert "Fix login" in out and "Add feature" in out


def test_sessions_list_offline_mentions_daemon(tmp_path, capsys, monkeypatch):
    from pedacito import daemon
    monkeypatch.setattr(daemon, "read_daemon_info", lambda *a, **k: None)
    proj = tmp_path / "proj"
    proj.mkdir()
    code = _run(["sessions", "--project", str(proj)])
    assert code == 0
    assert "daemon not running" in _out(capsys)


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #
def test_sessions_search_positional(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed(proj)
    code = _run(["sessions", "search", "login", "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["sessions"]
    assert any("login" in s["snippet"] for s in payload["sessions"])


def test_sessions_search_flag_and_short(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed(proj)
    for flag in (["--search", "login"], ["-q", "login"]):
        code = _run(["sessions", *flag, "--project", str(proj), "--json"])
        assert code == 0
        payload = json.loads(_out(capsys))
        assert payload["sessions"]


# --------------------------------------------------------------------------- #
# filters: --branch, --from-pr, --pinned, --archived, --limit, --scope
# --------------------------------------------------------------------------- #
def test_sessions_branch_filter(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed(proj)
    code = _run(["sessions", "--branch", "feat/login", "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert len(payload["sessions"]) == 1
    assert payload["sessions"][0]["title"] == "Fix login"


def test_sessions_from_pr_filter(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed(proj)
    code = _run(["sessions", "--from-pr", "123", "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert len(payload["sessions"]) == 1
    assert payload["sessions"][0]["title"] == "Add feature"

    code = _run(["sessions", "--from-pr", "999", "--project", str(proj),
                 "--json"])
    payload = json.loads(_out(capsys))
    assert payload["sessions"] == []


def test_sessions_pinned_and_archived_filters(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        p = store.create_session(title="pinned")
        store.set_pinned(p.session_id, True)
        a = store.create_session(title="archived")
        store.set_archived(a.session_id, True)

    _run(["sessions", "--pinned", "--project", str(proj), "--json"])
    payload = json.loads(_out(capsys))
    assert [s["title"] for s in payload["sessions"]] == ["pinned"]

    _run(["sessions", "--archived", "--project", str(proj), "--json"])
    payload = json.loads(_out(capsys))
    titles = {s["title"] for s in payload["sessions"]}
    assert "archived" in titles and "pinned" in titles


def test_sessions_scope_all_includes_worktrees(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    wt = proj / ".pedacito" / "worktrees" / "wt1"
    wt.mkdir(parents=True)
    _seed(proj)
    with ss.SessionStore(wt) as store:
        store.create_session(title="worktree session", mode="task")

    code = _run(["sessions", "--scope", "all", "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    titles = {s["title"] for s in payload["sessions"]}
    assert "worktree session" in titles
    assert "Fix login" in titles


# --------------------------------------------------------------------------- #
# mutations
# --------------------------------------------------------------------------- #
def test_sessions_rename(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    a, _ = _seed(proj)
    code = _run(["sessions", "rename", a, "New Title", "--project",
                 str(proj)])
    assert code == 0
    assert "New Title" in _out(capsys)
    with ss.SessionStore(proj) as store:
        assert store.get_session(a).title == "New Title"


def test_sessions_pin_unpin_archive_unarchive(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    a, _ = _seed(proj)

    assert _run(["sessions", "pin", a, "--project", str(proj)]) == 0
    assert _run(["sessions", "unpin", a, "--project", str(proj)]) == 0
    assert _run(["sessions", "archive", a, "--project", str(proj)]) == 0
    assert _run(["sessions", "unarchive", a, "--project", str(proj)]) == 0

    with ss.SessionStore(proj) as store:
        rec = store.get_session(a)
        assert rec.pinned is False and rec.archived is False


def test_sessions_mutation_unknown_session(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    code = _run(["sessions", "pin", "nope", "--project", str(proj)])
    assert code == 1
    assert "no such session" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# live daemon merging
# --------------------------------------------------------------------------- #
def test_sessions_merges_live_daemon_state(tmp_path, capsys, monkeypatch):
    from pedacito import daemon
    proj = tmp_path / "proj"
    proj.mkdir()
    a, b = _seed(proj)
    monkeypatch.setattr(daemon, "read_daemon_info",
                        lambda *args, **kwargs: {"pid": 1,
                                                 "url": "http://127.0.0.1:1",
                                                 "token": "t"})
    monkeypatch.setattr(daemon, "daemon_request", lambda *args, **kwargs: (
        200, {"sessions": [
            {"session_id": a, "state": "running", "root": str(proj),
             "worktree_branch": "feat/login", "task": "fix login"},
            {"session_id": "ses_live_only", "state": "waiting_permission",
             "root": str(proj), "task": "background work"},
        ]}))
    code = _run(["sessions", "--project", str(proj), "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    by_id = {s["session_id"]: s for s in payload["sessions"]}
    assert by_id[a]["state"] == "running"
    assert by_id[a]["task"] == "fix login"
    # Live-only daemon session appears too.
    assert by_id["ses_live_only"]["state"] == "waiting_permission"


# --------------------------------------------------------------------------- #
# GUI /api/sessions routes
# --------------------------------------------------------------------------- #
def _gui():
    from pedacito.gui import server as gui_server
    return gui_server


def test_gui_sessions_search_route(tmp_path, monkeypatch):
    gui_server = _gui()
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed(proj)
    monkeypatch.setattr(gui_server, "_project_root", lambda: proj)
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/search", {"q": ["login"]}, None)
    assert code == 200 and body["ok"] is True
    assert body["hits"]
    assert any("login" in h["snippet"] for h in body["hits"])


def test_gui_sessions_search_requires_query(tmp_path, monkeypatch):
    gui_server = _gui()
    monkeypatch.setattr(gui_server, "_project_root", lambda: tmp_path)
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/search", {}, None)
    assert code == 400 and body["ok"] is False


def test_gui_sessions_rename_pin_archive(tmp_path, monkeypatch):
    gui_server = _gui()
    proj = tmp_path / "proj"
    proj.mkdir()
    a, _ = _seed(proj)
    monkeypatch.setattr(gui_server, "_project_root", lambda: proj)

    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{a}/rename", {}, {"title": "Renamed"})
    assert code == 200 and body["ok"] is True
    assert body["session"]["title"] == "Renamed"

    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{a}/pin", {}, {"pinned": True})
    assert code == 200 and body["session"]["pinned"] is True

    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{a}/archive", {}, {"archived": True})
    assert code == 200 and body["session"]["archived"] is True

    with ss.SessionStore(proj) as store:
        rec = store.get_session(a)
        assert rec.title == "Renamed" and rec.pinned and rec.archived


def test_gui_sessions_mutation_unknown_id(tmp_path, monkeypatch):
    gui_server = _gui()
    monkeypatch.setattr(gui_server, "_project_root", lambda: tmp_path)
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/nope/rename", {}, {"title": "x"})
    assert code == 404 and body["ok"] is False


def test_gui_sessions_tree_includes_metadata(tmp_path, monkeypatch):
    gui_server = _gui()
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed(proj)
    monkeypatch.setattr(gui_server, "_project_root", lambda: proj)
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions", {}, None)
    assert code == 200
    assert body["sessions"]
    first = body["sessions"][0]
    for key in ("pinned", "archived", "git_branch", "pr_url"):
        assert key in first
