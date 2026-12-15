"""WP-9201-A2 real-boundary regression tests.

Covers:
  * fail-closed pre-run checkpoints across task/interleaved/scaffold/rename/
    codemod with no orphan manifests and readable existing checkpoints (W059);
  * `pdc restore --dry-run --checkpoint` writing nothing and keeping head
    (R6-NEW-01);
  * checkpoint GC retaining non-head branch checkpoints (R6-NEW-02);
  * deterministic rename ambiguity/collision refusals on CLI + HTTP and
    offline missing-grammar fallback with zero parser/network calls
    (R11-NEW-02, R11-NEW-03);
  * Git-LFS pointer detection: index skip and edit refusal without corrupting
    bytes (W024).
"""
from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    checkpoint_gc,
    checkpoints,
    chunker_ts,
    cli,
    edits,
    fileio,
    index as index_mod,
    interleaved,
    loop,
    scaffold,
)
from pedacito.config import Config  # noqa: E402


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _manifest_names(root: Path) -> list[str]:
    d = checkpoints.checkpoint_root(root) / checkpoints.MANIFEST_DIR
    return sorted(p.name for p in d.glob("*.json")) if d.is_dir() else []


def _lfs_pointer(size: int = 12345) -> str:
    return (
        "version https://git-lfs.github.com/spec/v1\n"
        "oid sha256:" + "a" * 64 + "\n"
        f"size {size}\n"
    )


def _cfg() -> Config:
    cfg = Config()
    cfg.allow_write = True
    cfg.backup = False
    cfg.log_events = False
    cfg.log_sessions = False
    return cfg


# ---------------------------------------------------------------- W059


def test_fail_closed_checkpoint_blocks_task_interleaved_and_scaffold(
        tmp_path, monkeypatch, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    source = _write(root / "a.py", "def old_name():\n    return 1\n")
    base = checkpoints.create_checkpoint(root, "base", mode="manual")
    _write(root / "a.py", "def old_name():\n    return 2\n")
    before_bytes = source.read_bytes()
    manifests_before = _manifest_names(root)

    def disk_full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(checkpoints, "create_checkpoint", disk_full)
    cfg = _cfg()

    # task/execute_step helper + real run_task
    with pytest.raises(checkpoints.CheckpointRequiredError) as raised:
        loop._checkpoint_task(root, cfg, "edit a.py", "pre")
    assert "No space left on device" in str(raised.value)
    assert "No files were changed" in str(raised.value)

    idx = SimpleNamespace(root=root, files=["a.py"])
    agent = SimpleNamespace(cfg=cfg, client=object(), index=idx, events=None)
    tr = loop.run_task(root, cfg, object(), agent, idx, "edit a.py",
                       apply=True)
    assert tr.ok is False and tr.applied is False and not tr.results
    assert "checkpoint failed" in tr.reply

    # interleaved entry point aborts before any tool call
    agent_i = SimpleNamespace(cfg=cfg, client=object(),
                              index=SimpleNamespace(root=root), events=None)
    result = interleaved.run_interleaved(
        agent_i, "edit a.py", apply=True, checkpoint=True)
    assert result.ok is False and not result.changed_files
    assert "checkpoint failed" in result.error

    # scaffold refuses before writing a single source file
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    spec = scaffold.Spec(text="a tiny CLI", name_hint="tiny")
    code = scaffold._run_new(fresh, cfg, object(), spec, issues=[], apply=True)
    assert code == 2
    assert not [p for p in fresh.rglob("*") if p.is_file()
                and ".pedacito" not in p.parts]
    assert _manifest_names(fresh) == []

    # zero source edits, zero orphan manifests, old checkpoint still readable
    assert source.read_bytes() == before_bytes
    assert _manifest_names(root) == manifests_before
    assert checkpoints.list_checkpoints(root)[0]["id"] == base["id"]
    snap = checkpoints._checkpoint_snapshot_map(root, base["id"])
    assert "a.py" in snap and snap["a.py"].is_file()
    preview = checkpoints.restore_checkpoint(
        root, base["id"], files=["a.py"], dry_run=True)
    assert preview["ok"] and preview["restored"] == ["a.py"]
    assert "No space left on device" in capsys.readouterr().err


def test_fail_closed_checkpoint_blocks_cli_rename_and_codemod(
        tmp_path, monkeypatch, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root / "a.py", "def old_name():\n    return 1\n")
    base = checkpoints.create_checkpoint(root, "base", mode="manual")
    _write(root / "a.py", "def old_name():\n    return 2\n")
    before = (root / "a.py").read_bytes()
    manifests_before = _manifest_names(root)

    def disk_full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(checkpoints, "create_checkpoint", disk_full)

    args = SimpleNamespace(old="old_name", new="new_name", file=None,
                           strings=False, include_labels=False, apply=True,
                           root=str(root), config=None, profile=None,
                           paths=[])
    assert cli._cmd_rename(args) == 2
    err = capsys.readouterr().err
    assert "checkpoint failed" in err and "No space left" in err
    assert (root / "a.py").read_bytes() == before

    b = _write(root / "b.py", 'print("hello")\n')
    b_before = b.read_bytes()
    codemod_args = SimpleNamespace(
        codemod_action="apply", recipe="print_to_logger", file="b.py",
        symbol="", option=[], root=str(root), config=None, profile=None,
        allow_write=True, paths=[])
    assert cli._cmd_codemod(codemod_args) == 2
    assert "checkpoint" in capsys.readouterr().err.lower()
    assert b.read_bytes() == b_before
    assert _manifest_names(root) == manifests_before
    assert "a.py" in checkpoints._checkpoint_snapshot_map(root, base["id"])


# ---------------------------------------------------------------- R6-NEW-01


def test_cli_restore_dry_run_checkpoint_never_mutates_or_moves_head(
        tmp_path, capsys, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    target = _write(root / "util.py", "v1\n")
    cp = checkpoints.create_checkpoint(root, "one", mode="manual")
    _write(root / "util.py", "v2\n")
    cfg_file = tmp_path / "cfg.toml"
    cfg_file.write_text("vram_gb = 8\nlog_sessions = false\n",
                        encoding="utf-8")

    before = target.read_bytes()
    head_before = checkpoints.head_id(root)
    count_before = len(checkpoints.list_checkpoints(root))
    code = cli.main(["restore", str(root), "--checkpoint", cp["id"],
                     "--dry-run", "--config", str(cfg_file)])
    out = capsys.readouterr()
    assert code == 0
    assert "would restore" in out.err and "head is unchanged" in out.err
    assert target.read_bytes() == before
    assert checkpoints.head_id(root) == head_before
    assert len(checkpoints.list_checkpoints(root)) == count_before


# ---------------------------------------------------------------- R6-NEW-02


def test_checkpoint_gc_retains_non_head_branch_checkpoint(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root / "a.py", "v1\n")
    cp1 = checkpoints.create_checkpoint(root, "base", mode="manual")
    _write(root / "a.py", "v2\n")
    cp2 = checkpoints.create_checkpoint(root, "head", mode="manual")
    checkpoints._set_head(root, cp1["id"])
    _write(root / "a.py", "branch\n")
    cp3 = checkpoints.create_checkpoint(root, "branch", mode="manual")
    checkpoints._set_head(root, cp2["id"])

    protected = checkpoint_gc._protected_snapshot_ids(root)
    assert protected.get(cp3["id"]) == "branch-checkpoint"
    plan = checkpoint_gc.plan_checkpoint_gc(root, 1)
    assert cp3["id"] not in {
        t.get("id") for t in plan["eligible"] if t["kind"] == "snapshot"}
    result = checkpoint_gc.apply_checkpoint_gc(root, plan)
    assert result["error"] is None
    assert cp3["id"] in {
        t.get("id") for t in plan["protected"] if t["kind"] == "snapshot"}
    assert checkpoints.snapshot_manifest_path(root, cp3["id"]).is_file()
    snap = checkpoints._checkpoint_snapshot_map(root, cp3["id"])
    assert snap["a.py"].read_text(encoding="utf-8") == "branch\n"
    assert cp1["id"] in {c["id"] for c in checkpoints.list_checkpoints(root)}
    assert cp2["id"] in {c["id"] for c in checkpoints.list_checkpoints(root)}


# ---------------------------------------------------------------- R11-NEW-02


class _HttpGui:
    def __init__(self, root: Path):
        from pedacito.gui import core, server

        self.core = core
        self.server = server
        self.saved = (core.STATE.root, core.STATE.cfg,
                      core.STATE.idx, core.STATE.job)
        with core.STATE.lock:
            core.STATE.root = root
            core.STATE.cfg = Config()
            core.STATE.idx = None
            core.STATE.job = None
        self.srv = server.create_server(0)
        self.thread = threading.Thread(
            target=self.srv.serve_forever,
            kwargs={"poll_interval": 0.02}, daemon=True,
            name="wp9201a2-gui")
        self.thread.start()

    def post(self, body: dict) -> tuple[int, dict]:
        port = self.srv.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request("POST", "/api/refactor/rename",
                         body=json.dumps(body),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            payload = resp.read()
            return resp.status, json.loads(payload or b"{}")
        finally:
            conn.close()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(5)
        self.core.STATE.root, self.core.STATE.cfg, \
            self.core.STATE.idx, self.core.STATE.job = self.saved


def test_rename_refuses_ambiguity_and_collision_cli_and_http(tmp_path, capsys):
    root = tmp_path / "proj"
    _write(root / "pkg" / "__init__.py", "")
    _write(root / "pkg" / "dup.py", "def duplicate_name():\n    return 1\n")
    _write(root / "pkg" / "other.py",
           "def duplicate_name():\n    return 2\n")
    core = _write(root / "pkg" / "core.py",
                  "def helper():\n    return 1\n"
                  "def compute_total(x):\n    return x\n")
    before = {p: p.read_bytes() for p in root.rglob("*.py")}

    assert cli.main(["rename", "duplicate_name", "renamed_dup",
                     "--root", str(root)]) == 2
    assert "ambiguous" in capsys.readouterr().err
    assert cli.main(["rename", "compute_total", "helper", "--apply",
                     "--root", str(root)]) == 2
    assert "already defined" in capsys.readouterr().err
    assert {p: p.read_bytes() for p in root.rglob("*.py")} == before
    # A refused rename writes no checkpoint either.
    assert checkpoints.list_checkpoints(root) == []

    gui = _HttpGui(root)
    try:
        status, body = gui.post(
            {"old": "duplicate_name", "new": "renamed_dup", "apply": True})
        assert status == 400 and body["ok"] is False
        assert "ambiguous" in body["error"]
        status, body = gui.post(
            {"old": "compute_total", "new": "helper", "apply": True})
        assert status == 400 and body["ok"] is False
        assert "already defined" in body["error"]
        assert (root / "pkg" / "core.py").read_bytes() == core.read_bytes()
        assert {p: p.read_bytes() for p in root.rglob("*.py")} == before
        assert checkpoints.list_checkpoints(root) == []
    finally:
        gui.close()


# ---------------------------------------------------------------- R11-NEW-03


def test_rename_offline_missing_grammar_falls_back_with_no_network(
        tmp_path, monkeypatch, capsys):
    root = tmp_path / "proj"
    _write(root / "pkg" / "__init__.py", "")
    _write(root / "pkg" / "core.py",
           "def compute_total(items):\n    return sum(items)\n")
    _write(root / "pkg" / "labels.js",
           "const label = 'compute_total';\n"
           "export const total = compute_total([1]);\n"
           "test('compute_total label', () => {});\n")

    calls: list[str] = []

    def trap(language):
        calls.append(language)
        raise AssertionError(
            "optional grammar must not be fetched or loaded offline")

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setattr(chunker_ts, "_TS_INITIALIZED", True)
    monkeypatch.setattr(chunker_ts, "get_parser", trap)
    monkeypatch.setattr(chunker_ts, "_PACK_GET_PARSER", trap)
    monkeypatch.setattr(chunker_ts, "_PACK_DOWNLOADED_LANGUAGES", lambda: [])
    monkeypatch.setattr(chunker_ts, "TS_AVAILABLE", True)
    chunker_ts._clear_parsers()
    try:
        code = cli.main([
            "rename", "compute_total", "total_amount", "--strings",
            "--include-labels", "--apply", "--root", str(root),
        ])
    finally:
        chunker_ts._clear_parsers()
    out = capsys.readouterr()
    assert code == 0, out.err
    assert calls == []
    assert "TreeSitterUnavailableError" not in out.err
    assert "no tree-sitter grammar available" in out.out
    assert "syntax gate skipped" in out.out
    assert "def total_amount" in (root / "pkg" / "core.py").read_text(
        encoding="utf-8")
    js = (root / "pkg" / "labels.js").read_text(encoding="utf-8")
    assert "total_amount([1])" in js
    assert "'total_amount label'" in js


# ---------------------------------------------------------------- W024 LFS


def test_git_lfs_pointer_skipped_from_index_and_refused_by_edits(
        tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    pointer_text = _lfs_pointer()
    pointer = _write(root / "weights.py", pointer_text)
    _write(root / "app.py", "VALUE = 1\n")
    assert fileio.is_git_lfs_pointer(pointer) is True

    cfg = Config()
    cfg.log_events = False
    idx = index_mod.build([str(root)], cfg, client=None, root=root,
                          summarise=False, verbose=True)
    out = capsys.readouterr()
    assert "weights.py" not in idx.files
    assert "app.py" in idx.files
    assert "git lfs" in out.err.lower()

    edit = edits.Edit(file="weights.py", search="size 12345",
                      replace="size 1")
    results = edits.apply_edits(root, [edit], backup=False, cfg=cfg)
    assert results and not results[0].ok
    assert "git lfs" in results[0].message.lower()
    assert pointer.read_bytes() == pointer_text.encode("utf-8")

    atomic = edits.apply_edits_atomic(root, [edit], backup=False, cfg=cfg)
    assert atomic and not atomic[0].ok
    assert "git lfs" in atomic[0].message.lower()
    assert pointer.read_bytes() == pointer_text.encode("utf-8")
