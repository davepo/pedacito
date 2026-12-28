"""v0.9.6 SEC-4 redaction regressions (R06-622, R07-502, R03-702)."""
from __future__ import annotations

import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy, events, export, index as index_mod  # noqa: E402
from pedacito import loop, notify, workspace  # noqa: E402
from pedacito.config import Config  # noqa: E402


def test_cli_logs_exports_and_summary_cache_mask_secret_and_private_path(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    secret = "sk-r06-canary-9f27c81a62"
    private = str(Path.home() / "private-r06" / "secret.txt")
    normal = "VISIBLE-NORMAL-R06"
    text = f"{normal} {secret} {private}"

    # CLI stdout wrapper (and the shared safe_text path) preserve normal prose.
    from pedacito.cli.common import _scrub_cli_stdout
    cfg = Config()
    out = _scrub_cli_stdout(text + "\n", cfg)
    assert normal in out
    assert secret not in out and private not in out
    assert normal in loop.safe_text(text, cfg)
    assert private not in loop.safe_text(text, cfg)

    # Persisted session markdown, run log, event log and summary cache.
    session = workspace.write_session(
        root, "task", ["read app.py"], text, [], None, "20260101-000000")
    workspace.log_event(root, f"line {text}")
    log = events.EventLog(root, keep=5)
    log.emit("step", action="read", note=text)
    cache: dict = {}
    index_mod._put(cache, "key", text, "fake-model")
    index_mod._save_cache(root, cache)

    event_notes = "\n".join(
        str(json.loads(line).get("note") or "")
        for line in log.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    surfaces = {
        "session": session.read_text(encoding="utf-8"),
        "log": (root / ".pedacito" / "log.txt").read_text(encoding="utf-8"),
        # JSONL escapes Windows backslashes; assert on decoded note values.
        "events": event_notes,
        "summaries": (root / ".pedacito" / "summaries.json").read_text(
            encoding="utf-8"),
    }
    for name, body in surfaces.items():
        assert normal in body, name
        assert secret not in body, name
        if name in ("session", "log", "events"):
            # WP-9704/WP-9902: local transcripts/logs/events keep the user's
            # own filesystem paths readable; only shareable/outbound surfaces
            # mask them.
            assert private in body, name
        else:
            assert private not in body, name

    # Session export (JSON/HTML/MD) is scrubbed too.
    for fmt in ("md", "json", "html"):
        body, _meta = export.export_session(root, "last", fmt=fmt)
        assert normal in body, fmt
        assert secret not in body, fmt
        assert private not in body, fmt


def test_notify_detailed_mode_keeps_detail_but_never_leaks_canaries(monkeypatch):
    secret = "sk-r07-canary-41c9e827"
    private = "/home/dave/secret-project/nested/file.py"
    project = "r07-canary-project"
    monkeypatch.setenv("PEDACITO_NOTIFY_DETAILED", "1")
    seen: list[dict] = []
    cfg = Config(notify_desktop=False, notify_bell=False, notify_gui=True)
    detail = f"Task failed: crash at {private} in {project} ({secret})"
    note = notify.make_notification("failed", detail, project=project,
                                    session_id="sess-canary")
    notify.dispatch(cfg, note, gui_sink=seen.append)
    assert seen
    payload = seen[-1]
    blob = json.dumps(payload)
    assert "failed" in blob.lower() or "crash" in blob.lower()
    assert secret not in blob
    assert private not in blob
    assert project not in blob


def test_debug_report_redacts_private_paths_and_counts_them(tmp_path):
    root = tmp_path / "proj"
    (root / ".pedacito").mkdir(parents=True)
    venv_path = (tmp_path / "pdc-venv" / "lib" / "python3.12" /
                 "site-packages" / "pedacito" / "__main__.py")
    secret = "sk-" + "d" * 32
    (root / ".pedacito" / "log.txt").write_text(
        f"ERROR command: {venv_path} gui --port 0\n"
        f"ERROR token {secret}\n",
        encoding="utf-8")
    packet = autopsy.collect_debug_packet(root)
    report = autopsy.synthesize_debug_report(packet, use_model=False)
    assert str(venv_path) not in report.markdown
    assert secret not in report.markdown
    assert "ERROR command:" in report.markdown
    assert int(report.redaction_stats.get("private_paths", 0)) >= 1
    assert "- private paths: 0" not in report.markdown
    assert "- auth headers: 0" in report.markdown  # truthful zero


def test_persisted_state_preserves_local_paths_while_scrubbing_secrets(tmp_path):
    """DEF-1: local recovery/accounting paths survive round-trip while secrets
    inside those fields and private paths in prose fields stay redacted."""
    from pedacito import journal
    from pedacito.session_store import RootTaskRecord, SessionStore

    root = tmp_path / "proj"
    root.mkdir()
    secret = "sk-r06-canary-9f27c81a62"
    ext_path = str((tmp_path / "ext" / "settings.txt").resolve())
    wt_path = str((tmp_path / "wt-login").resolve())

    # 1. EventLog preserves local workspace/reference paths and scrubs secrets
    # (WP-9902 extends WP-9704 path preservation to local events/*.jsonl).
    log = events.EventLog(root, keep=5)
    log.emit(
        "two_phase_status",
        accepted_effects=[ext_path],
        external_effects=[ext_path, f"token={secret}"],
        note=f"prose {ext_path} {secret}",
    )
    row = json.loads(log.path.read_text(encoding="utf-8").splitlines()[-1])
    assert row["accepted_effects"] == [ext_path]
    assert row["external_effects"][0] == ext_path
    assert secret not in row["external_effects"][1]
    assert ext_path in row["note"]
    assert secret not in row["note"]

    # 2. SessionStore preserves RootTaskRecord.worktree_path and scrubs secrets.
    with SessionStore(root) as store:
        sess = store.create_session(title="paths")
        rec = RootTaskRecord(
            root_task_id="rt-paths",
            objective=f"keep worktree {secret}",
            worktree_path=wt_path,
            ownership={"owner": "agent-1", "worktree_path": wt_path},
        )
        saved = store.save_root_task(sess.session_id, rec)
        assert saved.worktree_path == wt_path
        assert saved.ownership["worktree_path"] == wt_path
        assert secret not in saved.objective

    # 3. TaskJournal preserves checkpoint worktree paths and scrubs secrets.
    tj = journal.TaskJournal(root, "wal-paths", session_id="ses-paths")
    tj.append("checkpoint", worktree=wt_path, note=f"secret {secret}")
    rec_last = journal.read_journal(tj.path)[-1]
    assert rec_last.data["worktree"] == wt_path
    assert secret not in rec_last.data["note"]
