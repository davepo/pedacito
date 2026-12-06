"""WP-8109: cross-platform compatibility audit & remediation (v0.4.1-v0.8.0).

Deterministic, mocked tests that run on every platform: Windows/`POSIX` path and
URI handling, honest OS-sandbox network-off capability reporting, ratchet
reflink/copy fallbacks, `inotify`/fd watch-limit exhaustion, WebView2/WKWebView
desktop preflight, Windows OpenSSH `ControlMaster` omission, desktop
notifications (argv-only, no shell injection), voice/audio capture preflight,
`pdc train` OS/accelerator guards, and ACP CRLF/LF framing.
"""
from __future__ import annotations

import errno
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    acp,
    env_resolve,
    foundry,
    lsp,
    notify,
    ratchet,
    remote_connect as rc,
    sandbox,
    sandbox_linux,
    watcher,
    voice,
)
from pedacito.config import Config  # noqa: E402
from pedacito.gui import desktop as desktop_mod  # noqa: E402


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _fake_os(name: str):
    """A namespace standing in for `env_resolve.os` with only `name` changed."""
    real = os
    return SimpleNamespace(name=name, path=real.path, pathsep=real.pathsep,
                           environ=real.environ)


def _cfg(**kwargs):
    defaults = {
        "kv_cache_bytes_per_token": 0,
        "k_cache_quant": "",
        "v_cache_quant": "",
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _sharing_violation() -> OSError:
    """An OSError shaped like Windows ERROR_SHARING_VIOLATION (WinError 32)."""
    exc = OSError(13, "sharing violation")
    exc.winerror = 32
    return exc


# --------------------------------------------------------------------------- #
# 1. OS sandbox: network-off honesty (never pretend the network is isolated)
# --------------------------------------------------------------------------- #
def _iso_sandbox(monkeypatch, mode="workspace-write"):
    monkeypatch.setattr(sandbox, "effective_sandbox_mode",
                        lambda c, root=None: mode)


def test_network_off_status_is_honest_per_backend(monkeypatch):
    _iso_sandbox(monkeypatch)
    cfg = Config()
    # Pin Landlock ABI < 4: a CI host with ABI v4+ can really block TCP, so
    # unpatched this is not a deterministic "unavailable" assertion.
    monkeypatch.setattr(sandbox_linux, "landlock_abi_version", lambda: 3)
    for backend, expected_state in (("bwrap", "off"), ("seatbelt", "off"),
                                    ("win_restricted", "unavailable"),
                                    ("landlock", "unavailable"), ("", "unavailable")):
        monkeypatch.setattr(sandbox, "backend_name", lambda b=backend: b)
        state, detail = sandbox.network_off_status(cfg)
        assert state == expected_state, (backend, state, detail)
        assert detail, backend

    # ABI >= 4 does enforce TCP rules and is reported as "off", honestly.
    monkeypatch.setattr(sandbox_linux, "landlock_abi_version", lambda: 4)
    monkeypatch.setattr(sandbox, "backend_name", lambda: "landlock")
    state, detail = sandbox.network_off_status(cfg)
    assert state == "off" and "TCP" in detail

    # win_restricted is explicit about the missing AppContainer.
    monkeypatch.setattr(sandbox, "backend_name", lambda: "win_restricted")
    _state, detail = sandbox.network_off_status(cfg)
    assert "AppContainer" in detail and "network" in detail


def test_network_off_status_reports_landlock_abi(monkeypatch):
    _iso_sandbox(monkeypatch)
    cfg = Config()
    monkeypatch.setattr(sandbox, "backend_name", lambda: "landlock")
    monkeypatch.setattr(sandbox_linux, "landlock_abi_version", lambda: 3)
    state, detail = sandbox.network_off_status(cfg)
    assert state == "unavailable" and "ABI < 4" in detail
    monkeypatch.setattr(sandbox_linux, "landlock_abi_version", lambda: 4)
    state, detail = sandbox.network_off_status(cfg)
    assert state == "off" and "TCP" in detail


def test_network_off_status_honors_network_opt_in_and_sandbox_off(monkeypatch):
    _iso_sandbox(monkeypatch)
    cfg = Config()
    monkeypatch.setattr(sandbox, "backend_name", lambda: "bwrap")
    assert sandbox.network_off_status(cfg)[0] == "off"
    cfg.sandbox_network = True
    assert sandbox.network_off_status(cfg)[0] == "on"
    cfg.sandbox_network = False
    _iso_sandbox(monkeypatch, mode="danger-full-access")
    assert sandbox.network_off_status(cfg)[0] == "on"


def test_seatbelt_probe_is_honest_when_denied(monkeypatch, tmp_path):
    _iso_sandbox(monkeypatch)
    cfg = Config()
    monkeypatch.setattr(sandbox, "backend_name", lambda: "seatbelt")
    monkeypatch.setattr(sandbox, "_probe",
                        lambda b, n: (False, "sandbox-exec denied (operation not permitted)"))
    state, detail = sandbox.status(cfg, root=tmp_path)
    assert state == "unavailable"
    assert "seatbelt" in detail and "denied" in detail


def test_seatbelt_missing_falls_back_honestly(monkeypatch, tmp_path):
    _iso_sandbox(monkeypatch)
    cfg = Config()
    monkeypatch.setattr(sandbox, "backend_name", lambda: "")
    state, detail = sandbox.status(cfg, root=tmp_path)
    assert state == "unavailable"
    assert "sandbox-exec" in detail


def test_backend_name_seatbelt_on_darwin(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", lambda n: n == "sandbox-exec")
    assert sandbox.backend_name() == "seatbelt"
    monkeypatch.setattr(shutil, "which", lambda n: None)
    assert sandbox.backend_name() == ""


# --------------------------------------------------------------------------- #
# 2. toolchain / LSP path & URI portability
# --------------------------------------------------------------------------- #
def test_bin_name_and_python_resolution_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(env_resolve, "os", _fake_os("nt"))
    assert env_resolve._bin_name() == "Scripts"
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    (scripts / "python.exe").write_bytes(b"")
    (scripts / "python3.exe").write_bytes(b"")
    assert env_resolve._find_python(scripts).name == "python.exe"


def test_bin_name_and_python_resolution_posix(tmp_path, monkeypatch):
    monkeypatch.setattr(env_resolve, "os", _fake_os("posix"))
    # The POSIX x-bit cannot be created portably on Windows; stub the check.
    monkeypatch.setattr(env_resolve, "_is_executable", lambda p: p.is_file())
    assert env_resolve._bin_name() == "bin"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").write_bytes(b"")
    (bin_dir / "python3").write_bytes(b"")
    assert env_resolve._find_python(bin_dir).name == "python"


def test_find_executable_resolves_cmd_shim_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(env_resolve, "os", _fake_os("nt"))
    resolved = env_resolve.ResolvedEnvironment(
        root=tmp_path, kind="venv", python=None, bin_dirs=(tmp_path,),
        package_manager="pip", workspace_root=tmp_path, evidence=())
    (tmp_path / "pytest.cmd").write_bytes(b"")
    found = env_resolve.find_executable(resolved, "pytest")
    assert found is not None and found.name == "pytest.cmd"


def test_lsp_windows_uri_encoding_decoding():
    # file:///C:/... decodes to a Windows drive path, percent escapes included.
    assert lsp._from_uri("file:///C:/Users/me/app.py") == "C:\\Users\\me\\app.py"
    assert lsp._from_uri("file:///c%3A/app.py").lower() == "c:\\app.py"
    # UNC authority is preserved.
    unc = lsp._from_uri("file://server/share/app.py")
    assert unc == "\\\\server\\share\\app.py"
    # Non-file URIs pass through untouched.
    assert lsp._from_uri("untitled:Untitled-1") == "untitled:Untitled-1"


def test_lsp_to_uri_is_an_absolute_file_uri(tmp_path):
    target = tmp_path / "a.py"
    target.write_text("x", encoding="utf-8")
    uri = lsp._to_uri(target)
    assert uri.startswith("file://")
    assert uri.endswith("/a.py")


def test_lsp_uri_key_case_insensitive_with_normcase(monkeypatch):
    monkeypatch.setattr(os.path, "normcase", lambda p: p.lower())
    a = lsp._uri_key("file:///C:/Users/x/app.py")
    b = lsp._uri_key("file:///c%3A/users/x/app.py")
    assert a == b


# --------------------------------------------------------------------------- #
# 3. ratchet reflink / copy fallbacks
# --------------------------------------------------------------------------- #
def test_ratchet_transient_copy_error_classification():
    assert ratchet._transient_copy_error(_sharing_violation()) is True
    assert ratchet._transient_copy_error(OSError(errno.EBUSY, "busy")) is True
    assert ratchet._transient_copy_error(OSError(errno.ESTALE, "stale")) is True
    # Permanent failures are never retried.
    assert ratchet._transient_copy_error(OSError(errno.EXDEV, "cross-device")) is False
    assert ratchet._transient_copy_error(OSError(errno.ENOTSUP, "no reflink")) is False
    assert ratchet._transient_copy_error(PermissionError(errno.EACCES, "denied")) is False
    assert ratchet._transient_copy_error(ValueError("nope")) is False


def test_ratchet_copy2_robust_retries_sharing_violation(monkeypatch, tmp_path):
    src = tmp_path / "a.py"
    src.write_text("payload", encoding="utf-8")
    dst = tmp_path / "b.py"
    calls = []
    real_copy2 = shutil.copy2

    def flaky(s, d):
        calls.append(1)
        if len(calls) < 3:
            raise _sharing_violation()
        return real_copy2(s, d)

    monkeypatch.setattr(ratchet.shutil, "copy2", flaky)
    ratchet._copy2_robust(src, dst)
    assert len(calls) == 3
    assert dst.read_text(encoding="utf-8") == "payload"


def test_ratchet_reflink_returns_false_on_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(ratchet.os, "name", "nt")
    assert ratchet._reflink(tmp_path / "a.py", tmp_path / "b.py") is False


def test_ratchet_snapshot_uses_independent_copy(tmp_path):
    src = tmp_path / "a.py"
    src.write_text("hello", encoding="utf-8")
    dst = tmp_path / "snap" / "a.py"
    dst.parent.mkdir()
    mode = ratchet._snapshot_file(src, dst)
    assert mode in ("copy", "reflink")
    assert dst.read_text(encoding="utf-8") == "hello"


# --------------------------------------------------------------------------- #
# 4. watcher: inotify / fd watch-limit exhaustion and sharing violations
# --------------------------------------------------------------------------- #
def test_watcher_classify_watch_error_categories():
    assert watcher.classify_watch_error(OSError(errno.ENOSPC, "no space")) == "inotify-limit"
    assert watcher.classify_watch_error(OSError(errno.EMFILE, "too many fds")) == "inotify-limit"
    assert watcher.classify_watch_error(OSError(errno.ENFILE, "fd table full")) == "inotify-limit"
    assert watcher.classify_watch_error(_sharing_violation()) == "sharing-violation"
    assert watcher.classify_watch_error(OSError(errno.EXDEV, "cross-device")) == "cross-device"
    assert watcher.classify_watch_error(OSError(errno.EACCES, "denied")) == "permission"
    assert watcher.classify_watch_error(OSError(errno.ENOENT, "gone")) == "missing"
    assert watcher.classify_watch_error(ValueError("x")) == "unknown"


def test_watcher_error_messages_are_actionable():
    assert "inotify" in watcher.watch_error_message("inotify-limit")
    assert "ERROR_SHARING_VIOLATION" in watcher.watch_error_message("sharing-violation")
    assert "EXDEV" in watcher.watch_error_message("cross-device")


def test_snapshot_records_inotify_limit_once(monkeypatch, tmp_path):
    watcher.reset_watch_warnings()

    def boom(_path):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "scandir", boom)
    assert watcher.snapshot(tmp_path) == {}
    assert watcher.watch_warnings() == ("inotify-limit",)
    # a second poll does not spam the warning
    watcher.snapshot(tmp_path)
    assert watcher.watch_warnings() == ("inotify-limit",)
    watcher.reset_watch_warnings()
    assert watcher.watch_warnings() == ()


# --------------------------------------------------------------------------- #
# 5. desktop: WebView2 / WKWebView preflight and macOS context-menu parity
# --------------------------------------------------------------------------- #
def test_preflight_desktop_linux_backend_probe(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(desktop_mod, "_find_spec", lambda m: m == "webview")
    monkeypatch.setattr(desktop_mod, "probe_linux_backend",
                        lambda: ("qt", "PyQt6.QtWebEngineWidgets"))
    ok, reason = desktop_mod.preflight_desktop()
    assert ok is True and "qt" in reason


def test_preflight_desktop_webview2_runtime_required_on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(desktop_mod, "_find_spec", lambda m: m == "webview")
    monkeypatch.setattr(desktop_mod, "_webview2_runtime_available", lambda: False)
    ok, reason = desktop_mod.preflight_desktop()
    assert ok is False and "WebView2" in reason
    monkeypatch.setattr(desktop_mod, "_webview2_runtime_available", lambda: True)
    ok, reason = desktop_mod.preflight_desktop()
    assert ok is True and "WebView2" in reason


def test_preflight_desktop_macos_wkwebview(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(desktop_mod, "_find_spec", lambda m: m == "webview")
    ok, reason = desktop_mod.preflight_desktop()
    assert ok is True and "WKWebView" in reason


def test_webview2_runtime_available_is_true_off_windows():
    assert desktop_mod._webview2_runtime_available() is True


def test_macos_context_menu_marks_parity(monkeypatch):
    win = SimpleNamespace()
    assert desktop_mod._enable_macos_context_menu(win) is True
    assert win._pedacito_macos_ctx_enabled is True
    assert desktop_mod._enable_macos_context_menu(None) is False


# --------------------------------------------------------------------------- #
# 6. SSH tunnel: never emit POSIX-only ControlMaster/ControlPath/ControlPersist
# --------------------------------------------------------------------------- #
def test_ssh_argv_omits_posix_only_control_flags():
    argv = rc.build_ssh_argv("dev", "host", 12345, 8756, ssh="/usr/bin/ssh")
    assert argv == ["/usr/bin/ssh", "-N", "-L",
                    "127.0.0.1:12345:127.0.0.1:8756", "dev@host"]
    assert rc.is_portable_ssh_argv(argv)
    assert not any(f in argv for f in rc.POSIX_ONLY_SSH_FLAGS)


def test_is_portable_ssh_argv_rejects_control_flags():
    assert rc.is_portable_ssh_argv(["ssh", "-N", "-L", "127.0.0.1:1:127.0.0.1:2", "u@h"])
    assert not rc.is_portable_ssh_argv(["ssh", "-o", "ControlMaster=yes"])
    assert not rc.is_portable_ssh_argv(["ssh", "-oControlMaster=yes"])
    assert not rc.is_portable_ssh_argv(["ssh", "-o", "ControlPath=/tmp/x"])
    assert not rc.is_portable_ssh_argv(["ssh", "ControlPersist=60"])


# --------------------------------------------------------------------------- #
# 7. notifications: argv-only, no shell injection across the three desktops
# --------------------------------------------------------------------------- #
def _payload():
    return {"title": "done; rm -rf /", "body": "boom $(curl evil) &"}


def test_linux_desktop_notification_is_argv_only(monkeypatch):
    seen = {}
    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.setattr(notify, "_headless", lambda: False)
    monkeypatch.setattr(notify.shutil, "which", lambda n: "/usr/bin/notify-send")
    monkeypatch.setattr(notify, "_run_argv",
                        lambda argv, env=None: seen.update(argv=argv) or True)
    assert notify._desktop(_payload()) == "sent"
    argv = seen["argv"]
    assert argv[0] == "/usr/bin/notify-send"
    # title/body travel as separate argv elements, never a shell string
    assert _payload()["title"] in argv and _payload()["body"] in argv


def test_macos_desktop_notification_is_argv_only(monkeypatch):
    seen = {}
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    monkeypatch.setattr(notify, "_headless", lambda: False)
    monkeypatch.setattr(notify.shutil, "which", lambda n: "/usr/bin/osascript")
    monkeypatch.setattr(notify, "_run_argv",
                        lambda argv, env=None: seen.update(argv=argv) or True)
    assert notify._desktop(_payload()) == "sent"
    argv = seen["argv"]
    assert argv[0] == "/usr/bin/osascript"
    assert _payload()["title"] in argv and _payload()["body"] in argv


def test_windows_desktop_notification_puts_text_in_env_not_argv(monkeypatch):
    seen = {}
    monkeypatch.setattr(notify.sys, "platform", "win32")
    monkeypatch.setattr(notify, "_headless", lambda: False)
    monkeypatch.setattr(notify.shutil, "which", lambda n: "powershell")

    def fake_popen(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["env"] = kwargs.get("env")
        return SimpleNamespace()

    monkeypatch.setattr(notify.subprocess, "Popen", fake_popen)
    assert notify._desktop(_payload()) == "sent"
    argv = seen["argv"]
    # The -Command payload is the constant PowerShell script, never the text.
    assert argv[-1] == notify._PS_SCRIPT
    assert _payload()["title"] not in argv and _payload()["body"] not in argv
    assert seen["env"]["PEDACITO_NOTIFY_TITLE"] == _payload()["title"]
    assert seen["env"]["PEDACITO_NOTIFY_BODY"] == _payload()["body"]


# --------------------------------------------------------------------------- #
# 8. voice: audio-capture preflight per OS transport
# --------------------------------------------------------------------------- #
def test_audio_capture_status_wasapi_windows(monkeypatch):
    monkeypatch.setattr(voice.sys, "platform", "win32")
    monkeypatch.setattr(voice, "_audio_capture_backend", lambda: "")
    ok, detail = voice.audio_capture_status()
    assert ok is False and "WASAPI" in detail


def test_audio_capture_status_coreaudio_tcc_hint(monkeypatch):
    monkeypatch.setattr(voice.sys, "platform", "darwin")
    monkeypatch.setattr(voice, "_audio_capture_backend", lambda: "sounddevice")
    ok, detail = voice.audio_capture_status()
    assert ok is True and "CoreAudio" in detail and "Microphone" in detail


def test_audio_capture_status_pipewire_linux(monkeypatch):
    monkeypatch.setattr(voice.sys, "platform", "linux")
    monkeypatch.setattr(voice, "_audio_capture_backend", lambda: "")
    ok, detail = voice.audio_capture_status()
    assert ok is False and "PipeWire/PulseAudio" in detail


def test_audio_capture_backend_detects_importable_lib(monkeypatch):
    monkeypatch.setattr(voice.importlib.util, "find_spec",
                        lambda m: "sounddevice" if m == "sounddevice" else None)
    assert voice._audio_capture_backend() == "sounddevice"


# --------------------------------------------------------------------------- #
# 9. pdc train: OS/accelerator preflight guards
# --------------------------------------------------------------------------- #
def test_backend_preflight_mlx_requires_macos_apple_silicon(monkeypatch):
    monkeypatch.setattr(foundry.sys, "platform", "win32")
    monkeypatch.setattr(foundry, "_machine", lambda: "x86_64")
    ok, msg = foundry.backend_preflight("mlx")
    assert ok is False and "Apple Silicon" in msg

    monkeypatch.setattr(foundry.sys, "platform", "darwin")
    monkeypatch.setattr(foundry, "_machine", lambda: "x86_64")
    ok, msg = foundry.backend_preflight("mlx")
    assert ok is False and "Intel" in msg

    monkeypatch.setattr(foundry, "_machine", lambda: "arm64")
    ok, msg = foundry.backend_preflight("mlx")
    assert ok is True and msg == ""


def test_backend_preflight_unsloth_linux_cuda_rocm(monkeypatch):
    monkeypatch.setattr(foundry.sys, "platform", "linux")
    monkeypatch.setattr(foundry, "_have_cuda", lambda: False)
    monkeypatch.setattr(foundry, "_have_rocm", lambda: False)
    ok, msg = foundry.backend_preflight("unsloth")
    assert ok is True and "CUDA/ROCm" in msg
    monkeypatch.setattr(foundry, "_have_cuda", lambda: True)
    ok, msg = foundry.backend_preflight("unsloth")
    assert ok is True and msg == ""


def test_backend_preflight_unsloth_non_linux_warns(monkeypatch):
    monkeypatch.setattr(foundry.sys, "platform", "win32")
    ok, msg = foundry.backend_preflight("unsloth")
    assert ok is True and "Linux" in msg


def test_backend_preflight_llama_factory_and_axolotl(monkeypatch):
    monkeypatch.setattr(foundry.sys, "platform", "darwin")
    ok, msg = foundry.backend_preflight("llama_factory")
    assert ok is True and "Linux" in msg
    ok, msg = foundry.backend_preflight("axolotl")
    assert ok is True and "Linux" in msg
    monkeypatch.setattr(foundry.sys, "platform", "linux")
    assert foundry.backend_preflight("llama_factory") == (True, "")
    assert foundry.backend_preflight("axolotl") == (True, "")


def test_plan_training_mlx_refuses_on_intel_mac(monkeypatch, tmp_path):
    from pedacito import profiler
    monkeypatch.setattr(profiler, "resolve_architecture", lambda cfg, fetch=False: {})
    monkeypatch.setattr(profiler, "snapshot", lambda: {"vram": {"free_gb": 0}})
    monkeypatch.setattr(foundry.sys, "platform", "darwin")
    monkeypatch.setattr(foundry, "_machine", lambda: "x86_64")
    with pytest.raises(ValueError, match="Apple Silicon"):
        foundry.plan_training(_cfg(), backend="mlx", base_model="m",
                              dataset_dir=tmp_path, output_dir=tmp_path / "o")


def test_training_warnings_surface_backend_note(tmp_path):
    plan = foundry.TrainPlan(
        backend="unsloth", base_model="m", dataset_train=tmp_path / "t",
        dataset_val=tmp_path / "v", output_dir=tmp_path / "o",
        backend_note="unsloth targets Linux with a CUDA GPU")
    warnings = foundry._training_warnings(plan)
    assert any("unsloth targets Linux" in w for w in warnings)


# --------------------------------------------------------------------------- #
# 10. ACP: CRLF/LF framing parity on stdin
# --------------------------------------------------------------------------- #
def test_acp_normalize_line_handles_crlf_lf_cr():
    assert acp._normalize_line('{"a":1}\r\n') == '{"a":1}'
    assert acp._normalize_line('{"a":1}\n') == '{"a":1}'
    assert acp._normalize_line('{"a":1}\r') == '{"a":1}'
    assert acp._normalize_line('  {"a":1}\r\n  ') == '{"a":1}'
    assert acp._normalize_line("") == ""
