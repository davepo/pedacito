"""Hermetic coverage for local voice and rate-limit parking."""
from __future__ import annotations

import base64
import io
import subprocess
import sys
import time
import wave
from pathlib import Path
from types import SimpleNamespace

from pedacito import config, daemon, journal, voice
from pedacito.config.schema import Config, EXEC_FIELDS
from pedacito.llm.errors import RateLimitPausedError


def _wav(path: Path) -> Path:
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\0\0" * 1600)
    return path


def test_voice_module_not_imported_eagerly():
    code = ("import sys, pedacito, pedacito.cli; "
            "assert 'faster_whisper' not in sys.modules and "
            "'pedacito.voice' not in sys.modules")
    result = subprocess.run([sys.executable, "-c", code], shell=False,
                            capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=20)
    assert result.returncode == 0, result.stderr


def test_voice_status_and_whisper_cpp_argv_only_transcription(tmp_path, monkeypatch):
    executable = tmp_path / "whisper-cli"
    executable.write_text("stub", encoding="utf-8")
    audio = _wav(tmp_path / "clip.wav")
    cfg = Config(voice_backend="whisper-cpp", voice_model="ggml-local.bin",
                 whisper_cpp_bin=str(executable))
    monkeypatch.setattr(voice.importlib.util, "find_spec", lambda _name: None)
    assert voice.voice_status(cfg).available
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="recognized locally",
                               stderr="")

    monkeypatch.setattr(voice.subprocess, "run", run)
    result = voice.transcribe_wav(audio, cfg, timeout_s=12)
    assert result.ok and result.text == "recognized locally"
    argv, kwargs = calls[0]
    assert argv == [str(executable.resolve()), "-m", "ggml-local.bin", "-f",
                    str(audio), "--no-timestamps"]
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 12
    assert isinstance(kwargs["env"], dict)


def test_whisper_cpp_bin_is_exec_field_and_rejected_from_untrusted_project_config(
        tmp_path, monkeypatch):
    assert "whisper_cpp_bin" in EXEC_FIELDS
    root = tmp_path / "project"
    root.mkdir()
    (root / ".pedacito.toml").write_text(
        'whisper_cpp_bin = "C:/unsafe/whisper-cli.exe"\n', encoding="utf-8")
    monkeypatch.setattr(config, "USER_CONFIG", tmp_path / "absent-user.toml")
    cfg = config.load(root=root, require_hardware=False, warn_budgets=False,
                      upgrade_user_config=False, use_env=False)
    assert cfg.whisper_cpp_bin == ""


def test_journal_records_rate_limit_pause_and_resume_durably(tmp_path):
    task = journal.TaskJournal(tmp_path, "task", session_id="ses")
    record = task.record_pause(
        "provider cooldown", provider="example", retry_after_s=30,
        reset_at=123.0, resume_payload={"task": "continue"})
    assert record.kind == "rate_limit_pause"
    assert record.durable
    pending = journal.find_paused_tasks(tmp_path)
    assert pending[0]["provider"] == "example"
    task.append("rate_limit_resume", provider="example")
    assert journal.find_paused_tasks(tmp_path) == []
    records = journal.read_journal(task.path)
    assert [r.kind for r in records] == ["rate_limit_pause", "rate_limit_resume"]
    task.close()


def _daemon_session(tmp_path, runner, enabled):
    root = tmp_path / ("project-" + str(enabled))
    root.mkdir()
    srv = daemon.DaemonServer(state_dir=tmp_path / "state", runner=runner)
    srv.start()
    ws = srv.create_session(root)
    ws.task = "resume task"
    ws.state = "paused_rate_limit"
    ws.auto_resume_rate_limits = enabled
    ws.ctx.cfg.auto_resume_rate_limits = enabled
    ws.rate_limit_reset_at = time.time() - 0.1
    return srv, ws, root


def test_daemon_auto_resumes_paused_session_after_cooldown_expires(tmp_path):
    calls = []
    srv, ws, _root = _daemon_session(
        tmp_path, lambda ctx, task, apply_: calls.append(task) or {"reply": "ok"},
        True)
    try:
        limit = time.monotonic() + 5
        while time.monotonic() < limit and not calls:
            time.sleep(0.05)
        assert calls == ["resume task"]
    finally:
        srv.stop()


def test_daemon_stays_paused_when_auto_resume_opt_in_is_false(tmp_path):
    srv, ws, _root = _daemon_session(tmp_path, lambda *_args: {}, False)
    try:
        time.sleep(1.7)
        assert ws.state == "paused_rate_limit"
    finally:
        srv.stop()


def test_daemon_resume_reuses_paused_wal_and_preserves_apply(tmp_path):
    calls = []

    def runner(ctx, task, apply_):
        calls.append(apply_)
        if len(calls) == 1:
            raise RateLimitPausedError(
                "cooldown", provider="example", retry_after_s=30,
                reset_at=time.time() + 30)
        return {"reply": "resumed"}

    root = tmp_path / "wal-project"
    root.mkdir()
    srv = daemon.DaemonServer(
        state_dir=tmp_path / "state",
        cfg=Config(auto_resume_rate_limits=True), runner=runner)
    srv.start()
    ws = srv.create_session(root)
    try:
        srv._spawn_prompt(ws, "same WAL task", False)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ws.state != "paused_rate_limit":
            time.sleep(0.05)
        assert ws.state == "paused_rate_limit"
        pending = journal.find_paused_tasks(root)
        assert len(pending) == 1
        assert pending[0]["wal_id"] == ws.journal_wal_id
        # WP-9105 / W041: when RateLimitPausedError escapes runner without an
        # in-place call wait, the daemon must NOT blind-replay _spawn_prompt()
        # or close the paused WAL even after the 1.5s _cooldown_watch poll.
        ws.rate_limit_reset_at = time.time() - 0.1
        time.sleep(2.1)
        assert calls == [False]
        assert ws.state == "paused_rate_limit"
        assert ws.journal_wal_id
        assert len(journal.find_paused_tasks(root)) == 1
    finally:
        srv.stop()


def test_gui_pause_publishes_on_session_bus(tmp_path, monkeypatch):
    from pedacito.gui import core, jobs

    state = core.State(session_id="gui-rate-limit-regression")
    state.cfg = Config(auto_resume_rate_limits=False)
    events = []
    original_publish = state.bus.publish

    def capture(event_type, **payload):
        events.append((event_type, payload))
        return original_publish(event_type, **payload)

    state.bus.publish = capture

    class StateProxy:
        def _resolve(self):
            return state

        def __getattr__(self, name):
            return getattr(state, name)

    monkeypatch.setattr(jobs, "STATE", StateProxy())
    monkeypatch.setattr(jobs, "_notify_job", lambda *_args: None)
    monkeypatch.setattr(jobs, "_push_hardware", lambda: None)
    monkeypatch.setattr(state, "save_active_thread", lambda **_kwargs: None)

    def paused(_job):
        raise RateLimitPausedError(
            "cooldown", provider="example", retry_after_s=30,
            reset_at=time.time() + 30)

    job = jobs.spawn("task", "pause test", paused)
    assert job is not None
    job.thread.join(timeout=3)
    assert not job.thread.is_alive()
    assert any(kind == "rate_limit_pause"
               and payload["provider"] == "example"
               for kind, payload in events)
    jobs.cancel_parked_rate_limit(state.session_id)


def test_gui_voice_and_rate_limit_auto_resume_endpoints(tmp_path, monkeypatch):
    from pedacito.gui import server

    old_cfg = server.STATE.cfg
    server.STATE.cfg = Config()
    try:
        code, status = server.GET_ROUTES["/api/voice/status"]({}, None)
        assert code == 200 and "available" in status
        captured = []

        def fake_transcribe(path, cfg, **kwargs):
            captured.append(Path(path))
            assert Path(path).is_file()
            return voice.TranscriptionResult(True, "local text", "stub")

        monkeypatch.setattr(voice, "transcribe_wav", fake_transcribe)
        raw_path = _wav(tmp_path / "capture.wav")
        payload = base64.b64encode(raw_path.read_bytes()).decode("ascii")
        code, result = server.POST_ROUTES["/api/voice/transcribe"](
            {}, {"audio": payload})
        assert code == 200 and result["text"] == "local text"
        assert captured and not captured[0].exists()
        published = []
        bus = server.STATE.bus
        original_publish = bus.publish

        def capture_publish(kind, **payload):
            published.append((kind, payload))
            return original_publish(kind, **payload)

        monkeypatch.setattr(bus, "publish", capture_publish)
        code, result = server.POST_ROUTES["/api/rate-limit/auto-resume"](
            {}, {"enabled": True})
        assert code == 200 and result["auto_resume_rate_limits"] is True
        assert server.STATE.cfg.auto_resume_rate_limits is True
        assert ("rate_limit_auto_resume", {"enabled": True}) in published
    finally:
        server.STATE.cfg = old_cfg


def test_tui_voice_status_argument_reports_backend_status(tmp_path, monkeypatch):
    from pedacito.tui import TuiSession

    session = TuiSession(tmp_path, Config(voice_backend="off"), headless=True,
                         stdout=io.StringIO())
    calls = []

    def fake_transcribe(path, cfg, **kwargs):
        calls.append(Path(path))
        return voice.TranscriptionResult(True, "local dictated text", "stub")

    monkeypatch.setattr(voice, "transcribe_wav", fake_transcribe)
    try:
        def transcript():
            return "\n".join(line for _kind, line in session.transcript)

        status = voice.voice_status(session.cfg)
        expected = (f"Local voice: unavailable "
                    f"({status.backend}; model {status.model})")
        for command in ("/voice status", "/voice --status", "/voice"):
            before = len(session.transcript)
            session._slash(command)
            text = "\n".join(
                line for _kind, line in session.transcript[before:])
            assert expected in text, (command, text)
        assert calls == []
        assert not (tmp_path / "status").exists()

        session._slash("/voice help")
        help_text = transcript()
        assert "Usage: /voice [status|WAV]" in help_text
        assert calls == []

        wav = _wav(tmp_path / "clip.wav")
        session._slash(f'/voice "{wav}"')
        text = transcript()
        assert "local dictated text" in text
        assert "not sent to a model" in text
        assert calls == [Path(str(wav))]
    finally:
        session.close()

