"""WP-7106: Dogfood Round 2 high-priority fixes.

Pins three findings so a regression stays traceable:

* DF-005 -- `pdc undo` refuses when git `HEAD` moved after the checkpoint.
* DF-026 -- `pdc index --no-summaries` is fully offline (no vram_gb, no server).
* DF-015 -- `pdc acp` answers initialize/session-new before a model is reachable.
"""
from __future__ import annotations

import io
import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, cli  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito.index_store import IndexStore  # noqa: E402

# A port that no test server listens on: any eager probe would fail fast.
DEAD_URL = "http://127.0.0.1:9/v1"


def _git(root: Path, *args: str) -> None:
    import subprocess
    subprocess.run(["git", *args], cwd=str(root), check=True,
                   capture_output=True, text=True, encoding="utf-8",
                   stdin=subprocess.DEVNULL)


def _git_repo(root: Path) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "a@b.c")
    _git(root, "config", "user.name", "test")
    return root


pytest_git = pytest.mark.skipif(not shutil.which("git"), reason="git required")


# --------------------------------------------------------------------------- #
# DF-005 -- undo refuses to restore over a newer git commit
# --------------------------------------------------------------------------- #

@pytest_git
def test_df005_undo_refuses_when_git_head_moved(tmp_path, capsys):
    root = _git_repo(tmp_path)
    (root / "a.py").write_text("a1\n", encoding="utf-8")
    (root / "b.py").write_text("b1\n", encoding="utf-8")
    _git(root, "add", "a.py", "b.py")
    _git(root, "commit", "-qm", "init")

    first = checkpoints.create_checkpoint(root, "before the run")
    (root / "a.py").write_text("a2\n", encoding="utf-8")
    (root / "b.py").write_text("b2\n", encoding="utf-8")
    second = checkpoints.create_checkpoint(root, "the run")
    assert first["id"] != second["id"]

    # A commit after the run moves HEAD; undo would overwrite its files.
    _git(root, "add", "b.py")
    _git(root, "commit", "-qm", "commit b")

    code = cli.main(["undo", "--root", str(root)])
    err = capsys.readouterr().err
    assert code != 0
    assert "--force" in err
    assert "HEAD moved" in err
    # Nothing on disk was mutated by the refusal.
    assert (root / "a.py").read_text(encoding="utf-8") == "a2\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "b2\n"
    assert checkpoints.head_id(root) == second["id"]

    # --force overrides the guard and restores the pre-run snapshot.
    code = cli.main(["undo", "--root", str(root), "--force"])
    assert code == 0
    assert (root / "a.py").read_text(encoding="utf-8") == "a1\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "b1\n"
    assert checkpoints.head_id(root) == first["id"]


def test_df005_legacy_checkpoint_without_git_head_is_not_blocked(tmp_path):
    """Checkpoints written before `git_head` existed keep working."""
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    first = checkpoints.create_checkpoint(tmp_path, "baseline")
    (tmp_path / "a.py").write_text("two\n", encoding="utf-8")
    second = checkpoints.create_checkpoint(tmp_path, "the run")

    index_path = checkpoints.index_path(tmp_path)
    data = json.loads(index_path.read_text(encoding="utf-8"))
    for entry in data["checkpoints"]:
        entry.pop("git_head", None)
    index_path.write_text(json.dumps(data), encoding="utf-8")

    result = checkpoints.undo_last_run(tmp_path)
    assert result["ok"] is True
    assert result["from"] == second["id"]
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "one\n"
    assert checkpoints.head_id(tmp_path) == first["id"]


# --------------------------------------------------------------------------- #
# DF-026 -- `index --no-summaries` needs no config, vram_gb or server
# --------------------------------------------------------------------------- #

def test_df026_index_no_summaries_is_offline_and_prunes(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text(
        "def run():\n    return 1\n", encoding="utf-8")
    (project / "lib.py").write_text(
        "def helper():\n    return 2\n", encoding="utf-8")

    argv = ["index", str(project), "--no-summaries",
            "--url", DEAD_URL, "--model", "offline-stub"]
    code = cli.main(list(argv))
    assert code == 0
    db = project / ".pedacito" / "index.db"
    assert db.is_file()

    with IndexStore(project) as store:
        assert {"app.py", "lib.py"} <= set(store.list_files())

    # A deleted file is pruned on the next static index.
    (project / "lib.py").unlink()
    code = cli.main(list(argv))
    assert code == 0
    with IndexStore(project) as store:
        files = set(store.list_files())
    assert "app.py" in files
    assert "lib.py" not in files


# --------------------------------------------------------------------------- #
# DF-015 -- `pdc acp` starts with no config/server; initialize and session/new
# --------------------------------------------------------------------------- #

def _frames(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_df015_acp_initialize_and_session_new_work_offline(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("X = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "session/new",
         "params": {"cwd": str(outside)}},
        {"jsonrpc": "2.0", "id": 3, "method": "session/new",
         "params": {"cwd": str(project.resolve())}},
    ]
    stdin = io.StringIO(
        "\n".join(json.dumps(req) for req in requests) + "\n")
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)

    code = cli.main(["acp", str(project), "--url", DEAD_URL,
                     "--model", "offline-stub"])
    assert code == 0

    by_id = {frame.get("id"): frame for frame in _frames(stdout.getvalue())}
    assert by_id[1]["result"]["protocolVersion"] == 1
    assert by_id[2]["error"]["code"] == -32002
    assert by_id[3]["result"]["sessionId"]


def test_df015_acp_constructs_client_without_eager_server_check(
        tmp_path, monkeypatch):
    """The ACP bridge still receives a live LLM client for the first prompt
    turn, but the process must not check or warm the server up front."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("X = 1\n", encoding="utf-8")

    seen: dict = {}

    class _StubClient:
        def __init__(self, cfg):
            self.cfg = cfg
            seen["client"] = self

        def check(self, warn: bool = True):
            seen["checked"] = True
            return ""

        def warmup(self):
            seen["warmed"] = True

    def _fake_acp(args, cfg, client, idx, root, locals_ref, run,
                  save_checkpoint, elog):
        seen["acp_client"] = client
        seen["acp_root"] = root
        return 0

    monkeypatch.setattr(cli, "LLMClient", _StubClient)
    monkeypatch.setattr(cli, "cmd_acp", _fake_acp)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))

    code = cli.main(["acp", str(project), "--url", DEAD_URL,
                     "--model", "offline-stub"])
    assert code == 0
    assert seen["acp_client"] is seen["client"]
    assert seen["acp_root"] == project.resolve()
    assert "checked" not in seen
    assert "warmed" not in seen


# --------------------------------------------------------------------------- #
# Dogfood round 2 polish: registry errors, budget warnings and read-only views
# --------------------------------------------------------------------------- #

def test_df017_registry_refusal_is_clean_json(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "missing-config.toml")
    code = cli.main([
        "pkg", "registry", "add",
        "http://insecure.example.com/registry.json", "--json",
    ])
    output = capsys.readouterr()
    assert code == 2
    payload = json.loads(output.out)
    assert payload["ok"] is False
    assert payload["error"]
    assert "Traceback" not in output.out + output.err


def test_default_budget_warning_is_silent_but_explicit_conflict_warns(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "missing-config.toml")
    for field in (
            "flat_map_token_budget", "max_gathered_chars", "context_tokens",
            "reserve_tokens", "max_tokens_step", "profile"):
        monkeypatch.delenv(f"PEDACITO_{field.upper()}", raising=False)
    config_mod.load(require_hardware=False)
    assert "[config warning]" not in capsys.readouterr().err

    explicit = tmp_path / "conflicting-budgets.toml"
    explicit.write_text(
        "[universal]\ncontext_tokens = 8192\n"
        "flat_map_token_budget = 5000\n",
        encoding="utf-8",
    )
    config_mod.load(explicit=explicit, require_hardware=False, use_env=False)
    assert "[config warning]" in capsys.readouterr().err


def test_df022_reopen_and_gc_dry_run_leave_sessions_db_unchanged(
        tmp_path, capsys):
    from pedacito.session_store import SessionStore

    with SessionStore(tmp_path) as store:
        store.create_session(title="read-only check")
    with SessionStore(tmp_path) as store:
        assert store._conn.total_changes == 0

    db_path = tmp_path / ".pedacito" / "sessions.db"
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    assert cli.main([
        "sessions", "gc", "--dry-run", "--json", "--project", str(tmp_path),
    ]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    after = hashlib.sha256(db_path.read_bytes()).hexdigest()
    assert after == before


def test_df013_tree_json_lists_branches_for_each_session_after_clone(
        tmp_path, capsys):
    from pedacito.config import Config
    from pedacito.session_store import SessionStore
    from pedacito.tui import TuiSession

    with SessionStore(tmp_path) as store:
        original = store.create_session(title="branch source")
        store.append_turn(original.session_id, "user", "start")

    tui = TuiSession(tmp_path, Config(), headless=True,
                     stdout=io.StringIO())
    try:
        tui.handle_line("/fork alt-branch")
        tui.handle_line("/clone")
    finally:
        tui.close()

    assert cli.main(["tree", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {"session_id", "project_root", "tree", "branches", "turns",
            "sessions", "count"} <= set(payload)
    original_row = next(
        row for row in payload["sessions"]
        if row["session_id"] == original.session_id)
    assert "alt-branch" in original_row["branches"]
