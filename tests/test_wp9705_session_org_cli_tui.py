"""WP-9705 Part A (Slice 5D): `pdc sessions` organization CLI, EN/ES help,
locale coverage and the PTY TUI `/sessions` grouped browser.

Covers list/--group-by, folder set/clear/list/create/rename/delete, tag
add/rm/list, pin/unpin/archive/unarchive, search with folder/tag filters,
gc --dry-run/--apply/default, the strict default `{"sessions": [...]}` JSON
contract, localized help without raw locale keys, headless TUI browser
state/rendering at 80x24 and 120x36, and one real PTY open/filter/close/quit
run per width via scripts/dogfood/tui_driver.py.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli  # noqa: E402
from pedacito import i18n  # noqa: E402
from pedacito import session_store as ss  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
DRIVER = REPO / "scripts" / "dogfood" / "tui_driver.py"
DAY = 86400.0

LOCALE_FILES = ("en", "es", "de", "fr", "ja", "pt-br", "zh")


def _out(capsys):
    return capsys.readouterr().out


def _run(argv):
    return cli.main(argv)


def _seed_cli(proj: Path):
    """Three sessions: ids[0] in Work+urgent, ids[1] in Research, ids[2] bare."""
    ids: list[str] = []
    with ss.SessionStore(proj) as store:
        for j in range(3):
            rec = store.create_session(title=f"CLI{j} task", mode="chat")
            ids.append(rec.session_id)
            store.append_turn(rec.session_id, "user",
                              f"CLIUNIQ{j} unique searchable token content")
        store.set_folder(ids[0], "Work")
        store.add_tags(ids[0], ["urgent"])
        store.set_folder(ids[1], "Research")
    return ids


def _make_old_session(store, title: str = "stale cli job"):
    rec = store.create_session(title=title, mode="chat")
    old = time.time() - 40 * DAY
    with store._conn:
        store._conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            (old, rec.session_id))
    return rec


def _make_scratch(proj: Path, name: str, *, days: int = 10) -> Path:
    scratch = proj / ".pedacito" / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    path = scratch / name
    path.write_text("log line\n", encoding="utf-8")
    old = time.time() - days * DAY
    os.utime(path, (old, old))
    return path


# --------------------------------------------------------------------------- #
# CLI: list + JSON contract + grouping
# --------------------------------------------------------------------------- #
def test_cli_sessions_list_json_contract_unchanged(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    ids = _seed_cli(proj)
    code = _run(["sessions", "--project", str(proj), "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert set(payload.keys()) == {"sessions"}
    assert {s["session_id"] for s in payload["sessions"]} == set(ids)


def test_cli_sessions_list_group_by_folder_human(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed_cli(proj)
    code = _run(["sessions", "--group-by", "folder", "--project",
                 str(proj)])
    assert code == 0
    out = _out(capsys)
    assert "Work" in out
    assert "Research" in out
    assert "CLI0 task" in out


def test_cli_sessions_list_group_by_json(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    ids = _seed_cli(proj)
    for flag in ("--group-by", "--group"):
        code = _run(["sessions", flag, "status", "--project", str(proj),
                     "--json"])
        assert code == 0
        payload = json.loads(_out(capsys))
        assert payload["sessions"]
        assert payload.get("group_by") == "status"
        groups = payload.get("groups")
        assert isinstance(groups, list) and groups
        for group in groups:
            assert "key" in group and "label" in group
            assert group.get("count", len(group.get("sessions", []))) == \
                len(group.get("sessions", []))
    # Every session lands in exactly one status group.
    code = _run(["sessions", "--group-by", "status", "--project", str(proj),
                 "--json"])
    payload = json.loads(_out(capsys))
    seen = [s["session_id"] for g in payload["groups"]
            for s in g["sessions"]]
    assert sorted(seen) == sorted(ids)


def test_cli_sessions_list_folder_and_tag_filters(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    ids = _seed_cli(proj)
    code = _run(["sessions", "--folder", "Work", "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert {s["session_id"] for s in payload["sessions"]} == {ids[0]}
    code = _run(["sessions", "--tag", "urgent", "--project", str(proj),
                 "--json"])
    payload = json.loads(_out(capsys))
    assert {s["session_id"] for s in payload["sessions"]} == {ids[0]}


# --------------------------------------------------------------------------- #
# CLI: folder / tag / pin / archive
# --------------------------------------------------------------------------- #
def test_cli_folder_set_clear_list(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    ids = _seed_cli(proj)
    code = _run(["sessions", "folder", "set", ids[2], "Backlog", "--project",
                 str(proj), "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload.get("ok") is True
    with ss.SessionStore(proj) as store:
        assert store.get_session(ids[2]).folder_name == "Backlog"
    code = _run(["sessions", "folder", "list", "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    names = payload.get("names") or payload.get("folder_names") or \
        [f["name"] for f in payload.get("folders", [])]
    assert "Backlog" in names and "Work" in names
    code = _run(["sessions", "folder", "clear", ids[2], "--project",
                 str(proj)])
    assert code == 0
    with ss.SessionStore(proj) as store:
        assert store.get_session(ids[2]).folder_name == ""


def test_cli_folder_create_rename_delete(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed_cli(proj)
    code = _run(["sessions", "folder", "create", "Ops", "--project",
                 str(proj)])
    assert code == 0
    code = _run(["sessions", "folder", "rename", "Ops", "Operations",
                 "--project", str(proj)])
    assert code == 0
    with ss.SessionStore(proj) as store:
        names = store.list_folders()
        assert "Operations" in names and "Ops" not in names
    code = _run(["sessions", "folder", "delete", "Operations", "--project",
                 str(proj)])
    assert code == 0
    with ss.SessionStore(proj) as store:
        assert "Operations" not in store.list_folders()


def test_cli_tag_add_rm_list(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    ids = _seed_cli(proj)
    code = _run(["sessions", "tag", "add", ids[1], "backend", "docs",
                 "--project", str(proj)])
    assert code == 0
    _out(capsys)  # drain human output so the JSON read stays clean
    with ss.SessionStore(proj) as store:
        assert {"backend", "docs"} <= set(store.get_session(ids[1]).tags)
    code = _run(["sessions", "tag", "rm", ids[1], "backend", "--project",
                 str(proj)])
    assert code == 0
    _out(capsys)
    with ss.SessionStore(proj) as store:
        tags = set(store.get_session(ids[1]).tags)
        assert "backend" not in tags and "docs" in tags
    code = _run(["sessions", "tag", "list", ids[1], "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert "docs" in payload.get("tags", [])


def test_cli_pin_unpin_archive_unarchive_json(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    ids = _seed_cli(proj)
    sid = ids[0]
    for action in ("pin", "unpin", "archive", "unarchive"):
        code = _run(["sessions", action, sid, "--project", str(proj),
                     "--json"])
        assert code == 0
        payload = json.loads(_out(capsys))
        assert payload.get("ok") is True
    with ss.SessionStore(proj) as store:
        rec = store.get_session(sid)
        assert rec.pinned is False and rec.archived is False


def test_cli_search_with_folder_and_tag_filters(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    ids = _seed_cli(proj)
    code = _run(["sessions", "search", "unique", "--folder", "Work",
                 "--project", str(proj), "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["sessions"]
    assert {s["session_id"] for s in payload["sessions"]} == {ids[0]}
    assert all(s.get("folder_name") == "Work" for s in payload["sessions"])
    code = _run(["sessions", "search", "unique", "--tag", "urgent",
                 "--project", str(proj), "--json"])
    payload = json.loads(_out(capsys))
    assert {s["session_id"] for s in payload["sessions"]} == {ids[0]}
    # Unfiltered search finds everything.
    code = _run(["sessions", "search", "unique", "--project", str(proj),
                 "--json"])
    payload = json.loads(_out(capsys))
    assert {s["session_id"] for s in payload["sessions"]} == set(ids)


# --------------------------------------------------------------------------- #
# CLI: gc
# --------------------------------------------------------------------------- #
def test_cli_gc_dry_run_mutates_nothing(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        stale = _make_old_session(store)
        stale_id = stale.session_id
    old_log = _make_scratch(proj, "cli-gc-old.log", days=10)
    db = proj / ".pedacito" / "sessions.db"
    before = db.read_bytes()
    code = _run(["sessions", "gc", "--dry-run", "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["sessions_archived"] == 1
    assert db.read_bytes() == before
    assert old_log.exists()
    with ss.SessionStore(proj) as store:
        assert store.get_session(stale_id).archived is False


def test_cli_gc_apply_and_default_apply(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        stale = _make_old_session(store, title="stale apply job")
        stale_id = stale.session_id
    old_log = _make_scratch(proj, "cli-gc-apply.log", days=10)
    code = _run(["sessions", "gc", "--apply", "--project", str(proj),
                 "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["dry_run"] is False
    assert not old_log.exists()
    with ss.SessionStore(proj) as store:
        assert store.get_session(stale_id).archived is True
    # The bare `gc` keeps its historical default: apply.
    with ss.SessionStore(proj) as store:
        stale2 = _make_old_session(store, title="stale default job")
        stale2_id = stale2.session_id
    code = _run(["sessions", "gc", "--project", str(proj), "--json"])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["dry_run"] is False
    with ss.SessionStore(proj) as store:
        assert store.get_session(stale2_id).archived is True


# --------------------------------------------------------------------------- #
# CLI help: EN/ES, no raw locale keys, new flags documented
# --------------------------------------------------------------------------- #
def _sessions_help(lang: str, capsys, monkeypatch) -> str:
    from pedacito.cli.parser import build_parser
    monkeypatch.setenv("COLUMNS", "200")
    previous = i18n.get_current_lang()
    try:
        parser = build_parser(lang=lang)
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["sessions", "--help"])
        assert exc.value.code == 0
        return capsys.readouterr().out
    finally:
        i18n.set_current_lang(previous)


def test_cli_sessions_help_en_documents_new_flags(capsys, monkeypatch):
    text = _sessions_help("en", capsys, monkeypatch)
    assert "cli.sessions." not in text
    for flag in ("--group-by", "--folder", "--tag", "--model", "--dry-run",
                 "--apply"):
        assert flag in text, f"EN help missing {flag}"
    for action in ("folder", "tag", "bulk", "gc", "search"):
        assert action in text


def test_cli_sessions_help_es_localized(capsys, monkeypatch):
    text = _sessions_help("es", capsys, monkeypatch)
    assert "cli.sessions." not in text
    markers = ("agrupa las sesiones", "etiqueta", "carpetas", "Ejemplos",
               "limpia", "sin modificar")
    assert any(marker in text for marker in markers), text[:400]
    for flag in ("--group-by", "--folder", "--tag", "--dry-run", "--apply"):
        assert flag in text


def test_cli_sessions_help_es_via_main_lang_flag(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    previous = i18n.get_current_lang()
    try:
        code = None
        try:
            code = _run(["--lang", "es", "sessions", "--help"])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 0
        assert code in (0, None)
        text = capsys.readouterr().out
        assert "cli.sessions." not in text
        assert any(m in text for m in ("carpetas", "Ejemplos", "etiqueta",
                                       "agrupa"))
    finally:
        i18n.set_current_lang(previous)


# --------------------------------------------------------------------------- #
# Locale coverage for the new cli.sessions.* / tui.sessions.* keys
# --------------------------------------------------------------------------- #
def _locale(name: str) -> dict:
    path = REPO / "pedacito" / "locales" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_cli_sessions_locale_keys_in_all_seven_locales():
    required = (
        "cli.sessions.cmd", "cli.sessions.desc",
        "cli.sessions.opt.group_by", "cli.sessions.opt.folder",
        "cli.sessions.opt.tag", "cli.sessions.opt.model",
        "cli.sessions.opt.dry_run", "cli.sessions.opt.apply",
    )
    for name in LOCALE_FILES:
        data = _locale(name)
        for key in required:
            value = data.get(key)
            assert isinstance(value, str) and value.strip(), \
                f"{name}.json missing {key}"


def test_tui_sessions_locale_keys_in_all_seven_locales():
    required = (
        "tui.sessions.title", "tui.sessions.footer",
        "tui.sessions.section.pinned", "tui.sessions.section.active",
        "tui.sessions.section.archived",
    )
    en = _locale("en")
    translated = False
    for name in LOCALE_FILES:
        data = _locale(name)
        for key in required:
            value = data.get(key)
            assert isinstance(value, str) and value.strip(), \
                f"{name}.json missing {key}"
        if any(data.get(k) != en.get(k)
               for k in data if k.startswith("tui.sessions.")):
            translated = True
    assert translated, "no tui.sessions.* key is translated away from EN"


# --------------------------------------------------------------------------- #
# TUI: /sessions registration + headless browser state/rendering
# --------------------------------------------------------------------------- #
def _seed_tui_proj(root: Path):
    with ss.SessionStore(root) as store:
        s1 = store.create_session(title="ZQXA11 pinned deploy task")
        store.set_pinned(s1.session_id, True)
        store.set_folder(s1.session_id, "Work")
        store.add_tags(s1.session_id, ["urgent"])
        s2 = store.create_session(title="ZQXB22 research notes")
        store.set_folder(s2.session_id, "Research")
        s3 = store.create_session(title="ZQXC33 archived job")
        store.set_archived(s3.session_id, True)
        s4 = store.create_session(title="ZQXD44 fork child")
        store.set_parent_session(s4.session_id, s2.session_id)
        store.set_folder(s4.session_id, "Research")
        s5 = store.create_session(title="ZQXE55 work folder task")
        store.set_folder(s5.session_id, "Work")
        s6 = store.create_session(title="ZQXF66 inbox task")
        for rec in (s1, s2, s3, s4, s5, s6):
            store.append_turn(rec.session_id, "user",
                              f"{rec.session_id[:6]} token")
    return s1, s2, s3, s4, s5, s6


def _tui(root: Path, width: int = 80, height: int = 24):
    from pedacito import config as config_mod
    from pedacito.tui import TuiSession
    return TuiSession(root, config_mod.Config(), client=None,
                      headless=True, stdout=io.StringIO(),
                      width=width, height=height)


def test_sessions_slash_command_registered():
    from pedacito.tui import common as tui_common
    assert "/sessions" in tui_common._SLASH_COMMANDS


def test_tui_sessions_browser_sections(tmp_path):
    s1, s2, s3, s4, s5, s6 = _seed_tui_proj(tmp_path)
    tui = _tui(tmp_path)
    tui._open_sessions_browser()
    try:
        assert tui._sessions_browser_open is True
        items = tui._sessions_browser_items
        headers = [it["label"] for it in items if it["kind"] == "header"]
        pinned = i18n.t("tui.sessions.section.pinned", lang=tui.lang)
        active = i18n.t("tui.sessions.section.active", lang=tui.lang)
        archived = i18n.t("tui.sessions.section.archived", lang=tui.lang)
        assert pinned in headers
        assert active in headers
        assert headers[-1] == archived
        # Unpinned folder sessions get their own folder sections.
        assert "Work" in headers and "Research" in headers
        rows = [it for it in items if it["kind"] == "row"]
        by_sid = {r["session_id"]: r for r in rows}
        assert s1.session_id in by_sid
        assert s2.session_id in by_sid
        assert s4.session_id in by_sid
        assert s5.session_id in by_sid
        assert s6.session_id in by_sid
        # Archived stays collapsed while the filter is empty.
        assert s3.session_id not in by_sid
        # The fork child indents under its parent within its group.
        assert by_sid[s4.session_id]["depth"] >= 1
        assert by_sid[s4.session_id]["parent"] == s2.session_id
    finally:
        tui._close_sessions_browser()


def test_tui_sessions_browser_filter_and_keys(tmp_path):
    s1, s2, s3, s4, s5, s6 = _seed_tui_proj(tmp_path)
    tui = _tui(tmp_path)
    tui._open_sessions_browser()
    try:
        tui._sessions_browser_set_query("zqxb22")
        rows = [it for it in tui._sessions_browser_items
                if it["kind"] == "row"]
        assert rows
        for row in rows:
            hay = " ".join((row["title"], row["folder"],
                            " ".join(row["tags"]))).casefold()
            assert "zqxb22" in hay or row.get("fts")
        assert any(r["session_id"] == s2.session_id for r in rows)
        assert not any(r["session_id"] == s1.session_id for r in rows)
        # A query expands the collapsed Archived section.
        tui._sessions_browser_set_query("zqxc33")
        rows = [it for it in tui._sessions_browser_items
                if it["kind"] == "row"]
        assert any(r["session_id"] == s3.session_id for r in rows)
        # Tab/g cycles the grouping mode.
        before = tui._sessions_browser_group_by
        tui._sessions_browser_handle_key("g")
        assert tui._sessions_browser_group_by != before
        # Down moves onto a selectable row.
        tui._sessions_browser_handle_key("DOWN")
        item = tui._sessions_browser_items[tui._sessions_browser_index]
        assert item["kind"] == "row"
        assert tui._sessions_browser_handle_key("ESC") is True
        assert tui._sessions_browser_open is False
    finally:
        tui._close_sessions_browser()


def test_tui_sessions_browser_pin_archive_writes(tmp_path):
    _s1, s2, _s3, _s4, _s5, _s6 = _seed_tui_proj(tmp_path)
    tui = _tui(tmp_path)
    tui._open_sessions_browser()
    try:
        tui._sessions_browser_set_query("zqxb22")
        selected = tui._sessions_browser_selected()
        assert selected is not None
        assert selected["session_id"] == s2.session_id
        tui._sessions_browser_handle_key("p")
        with ss.SessionStore(tmp_path) as store:
            assert store.get_session(s2.session_id).pinned is True
        tui._sessions_browser_handle_key("a")
        with ss.SessionStore(tmp_path) as store:
            assert store.get_session(s2.session_id).archived is True
    finally:
        tui._close_sessions_browser()


@pytest.mark.parametrize("width,height", [(80, 24), (120, 36)])
def test_tui_sessions_browser_render_no_clipping(width, height, tmp_path):
    from pedacito.tui.common import _display_width
    _seed_tui_proj(tmp_path)
    tui = _tui(tmp_path, width=width, height=height)
    tui._open_sessions_browser()
    try:
        lines = tui._sessions_browser_popup_lines(width, max_rows=height)
        assert len(lines) <= height
        for line in lines:
            assert _display_width(line) <= width - 1, \
                f"line overflows {width} cols: {line!r}"
        assert lines[0].strip(), "missing overlay header"
        assert lines[-1].strip(), "missing overlay footer"
        joined = "\n".join(lines)
        assert "ZQXA11" in joined
    finally:
        tui._close_sessions_browser()


# --------------------------------------------------------------------------- #
# TUI: real PTY /sessions browser via scripts/dogfood/tui_driver.py
# --------------------------------------------------------------------------- #
_ALPHA_CONFIG = (
    'default_profile = "alpha"\n'
    'model = "alpha-model"\n'
    'base_url = "http://127.0.0.1:19999/v1"\n'
    "\n"
    "[profiles.alpha]\n"
    'model = "alpha-model"\n'
    'base_url = "http://127.0.0.1:19999/v1"\n'
)


def _driver(session: str, *args: str, timeout: float = 25.0) -> dict:
    proc = subprocess.run(
        [sys.executable, str(DRIVER), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    assert proc.returncode == 0, (
        f"driver {args[0]} failed rc={proc.returncode}: "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    return json.loads(proc.stdout)


def _rpc(session: str, action: str, **extra) -> dict:
    args = [action, "--session", session]
    for key, value in extra.items():
        args.append(f"--{key.replace('_', '-')}")
        if value is not None:
            args.append(str(value))
    return _driver(session, *args)


def _frame(session: str) -> str:
    return str(_rpc(session, "frame").get("frame") or "")


def _poll_frame(session: str, predicate, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    frame = ""
    while time.monotonic() < deadline:
        frame = _frame(session)
        if predicate(frame):
            return frame
        time.sleep(0.15)
    return frame


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="PTY driver uses POSIX pty/fcntl/termios",
)
@pytest.mark.parametrize("cols,rows", [(80, 24), (120, 36)])
def test_real_pty_sessions_browser_open_filter_close_quit(cols, rows):
    tmp = Path(tempfile.mkdtemp(prefix="wp9705-pty-"))
    repo = tmp / "repo"
    repo.mkdir()
    _seed_tui_proj(repo)
    xdg_config = tmp / "xdg_config"
    xdg_state = tmp / "xdg_state"
    (xdg_config / "pedacito").mkdir(parents=True)
    xdg_state.mkdir()
    (xdg_config / "pedacito" / "config.toml").write_text(
        _ALPHA_CONFIG, encoding="utf-8")
    session = f"wp9705-pty-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(REPO), env.get("PYTHONPATH"))))
    env["PEDACITO_CHECK_FOR_UPDATES"] = "0"
    started = False
    try:
        start = subprocess.run(
            [
                sys.executable, str(DRIVER), "start",
                "--session", session,
                "--cmd", shlex.join(
                    [sys.executable, "-m", "pedacito", "tui", str(repo)]),
                "--cwd", str(repo),
                "--rows", str(rows),
                "--cols", str(cols),
                "--xdg-config", str(xdg_config),
                "--xdg-state", str(xdg_state),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25.0,
            env=env,
        )
        assert start.returncode == 0, (
            f"start failed rc={start.returncode}: "
            f"stdout={start.stdout!r} stderr={start.stderr!r}"
        )
        assert json.loads(start.stdout).get("ok") is True
        started = True

        wait = _rpc(session, "wait", text="pdc tui (alpha) >", timeout="25")
        assert wait.get("matched") is True, wait.get("tail") or wait

        # Open the grouped browser. Wait for the overlay itself (a seeded
        # title or the Pinned section); the slash-completion popup also
        # contains the word "sessions", so never match on that.
        _rpc(session, "send", text="/sessions", enter=None)
        frame = _poll_frame(
            session,
            lambda f: "ZQX" in f or "Pinned" in f,
            timeout=20.0)
        assert "ZQX" in frame or "Pinned" in frame, frame
        for line in frame.splitlines():
            assert len(line) <= cols, f"horizontal overflow at {cols}: " \
                                      f"{line!r}"

        # Live filter by typing (no Enter): the pinned row drops out. Wait
        # for the filtered state itself — the surviving title also contains
        # "ZQXB22", so matching on the raw string would hit unfiltered frames.
        _rpc(session, "send", text="ZQXB22")
        frame = _poll_frame(
            session,
            lambda f: "ZQXB22" in f and "ZQXA11" not in f,
            timeout=10.0)
        assert "ZQXB22" in frame and "ZQXA11" not in frame, frame

        # Esc closes the overlay and restores the normal screen.
        _rpc(session, "key", key="esc")
        frame = _poll_frame(session, lambda f: "ZQXB22" not in f,
                            timeout=10.0)
        assert "ZQXB22" not in frame, frame

        # Quit cleanly with echo restored.
        _rpc(session, "send", text="/quit", enter=None)
        status: dict = {}
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            status = _rpc(session, "status")
            if status.get("alive") is False:
                break
            time.sleep(0.1)
        assert status.get("alive") is False, status
        assert status.get("returncode") == 0, status
        assert status.get("echo_restored") is True, status
    finally:
        if started:
            try:
                _driver(session, "stop", "--session", session)
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)