"""WP-9102 Task 2E: Cross-OS surgical platform fixes and wargame regressions.

Covers:
1. macOS stale lock recovery with LC_ALL=C on `ps -o lstart=` (workspace.py).
2. Windows .cmd/.bat shim wrapping in cmd.exe under CreateProcessAsUserW (sandbox_win.py, W051).
3. UTF-16LE/BE (with BOM), mixed-EOL preservation, and normcase/inode cache keying (fileio.py, W015, W052).
4. Git worktree `carry_over` with Unicode filenames and Windows CRLF patches (worktree.py).
5. MLX-LM / vLLM `load_cmd` and `unload_cmd` lifecycle hook execution (servers.py).
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import edits, fileio, sandbox_win, servers, workspace, worktree  # noqa: E402
from pedacito.config import Config  # noqa: E402


# ---------------------------------------------------------------------------
# 1. macOS stale lock recovery: LC_ALL=C for `ps -o lstart=`
# ---------------------------------------------------------------------------

def test_process_start_time_ps_forces_lc_all_c(monkeypatch):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return types.SimpleNamespace(
            returncode=0,
            stdout="Sat Dec 12 09:30:45 2026\n",
            stderr="",
        )

    monkeypatch.setenv("LC_ALL", "es_ES.UTF-8")
    monkeypatch.setenv("LC_TIME", "ja_JP.UTF-8")
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    monkeypatch.setattr(subprocess, "run", fake_run)

    ts = workspace._process_start_time_ps(4242)
    expected = _dt.datetime(2026, 12, 12, 9, 30, 45).timestamp()
    assert ts == pytest.approx(expected)
    assert captured["cmd"] == ["ps", "-o", "lstart=", "-p", "4242"]
    assert captured["env"] is not None
    assert captured["env"]["LC_ALL"] == "C"


def test_macos_stale_lock_recovers_with_mocked_ps(tmp_path, monkeypatch):
    # Simulate macOS where /proc/<pid>/stat does not exist so _process_start_time
    # falls back to _process_start_time_ps.
    lock_path = tmp_path / ".pedacito" / "run.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stale_ts = _dt.datetime(2026, 1, 1, 8, 0, 0).timestamp()
    lock_path.write_text(
        json.dumps({
            "version": 2,
            "pid": 999999,
            "start_time": stale_ts,
            "owner_token": "old-token",
            "session_id": "ses-old",
            "mode": "exclusive",
            "created_at": stale_ts,
        }),
        encoding="utf-8",
    )

    seen_envs = []

    def fake_ps(cmd, **kwargs):
        seen_envs.append(kwargs.get("env") or {})
        # Current process at that PID started much later -> PID reuse!
        return types.SimpleNamespace(
            returncode=0,
            stdout="Sat Dec 12 10:00:00 2026\n",
            stderr="",
        )

    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setattr(workspace, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(subprocess, "run", fake_ps)

    # On Windows, workspace._process_start_time checks os.name == "nt" before
    # falling through to /proc and ps. Proxy workspace.os so this test always
    # exercises the macOS ps fallback without altering global os.name for Path.
    class _PosixOsProxy:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(workspace, "os", _PosixOsProxy())

    orig_read_text = Path.read_text

    def no_proc_stat(self, *args, **kwargs):
        if self.as_posix().startswith("/proc/"):
            raise FileNotFoundError(str(self))
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", no_proc_stat)

    mgr = workspace.ProjectLockManager()
    owner = mgr.acquire(tmp_path, session_id="ses-new")
    try:
        assert owner.session_id == "ses-new"
        assert any(env.get("LC_ALL") == "C" for env in seen_envs)
        on_disk = json.loads(lock_path.read_text(encoding="utf-8"))
        assert on_disk["session_id"] == "ses-new"
        assert on_disk["pid"] == os.getpid()
    finally:
        mgr.release(tmp_path, owner)


# ---------------------------------------------------------------------------
# 2. Windows .cmd/.bat shim wrapping under CreateProcessAsUserW (W051)
# ---------------------------------------------------------------------------

def test_command_line_wraps_cmd_and_bat_preserving_spaces_and_boundaries():
    argv = [
        r"C:\Program Files\Build Tools\run build.cmd",
        "arg with spaces",
        "plain",
        "a&b",
        "",
    ]
    cmdline = sandbox_win._command_line(argv, env={"COMSPEC": r"C:\Windows\System32\cmd.exe"})
    assert cmdline.startswith(r'C:\Windows\System32\cmd.exe /d /v:off /s /c "')
    assert cmdline.endswith('"')
    # Strip the outer quotes cmd.exe /s /c removes (Rule 2) and inspect inner command.
    inner = cmdline[len(r'C:\Windows\System32\cmd.exe /d /v:off /s /c "'):-1]
    assert inner == (
        r'"C:\Program Files\Build Tools\run build.cmd" '
        r'"arg with spaces" plain "a&b" ""'
    )

    bat_cmdline = sandbox_win._command_line(
        [r"D:\My Scripts\CHECK.BAT", "--flag=1"],
        env={"ComSpec": r"C:\My Cmd\cmd.exe"},
    )
    assert bat_cmdline.startswith(r'"C:\My Cmd\cmd.exe" /d /v:off /s /c "')
    assert r'"D:\My Scripts\CHECK.BAT"' in bat_cmdline


def test_command_line_leaves_non_batch_executables_unwrapped():
    argv = ["python.exe", "-c", "print('a b')"]
    assert sandbox_win._command_line(argv) == subprocess.list2cmdline(argv)


def test_command_line_rejects_batbadbut_injection_vectors():
    """Every cmd.exe breakout vector (CVE-2024-24576) is fail-closed."""
    for argv in (
        [r"C:\tools\run.cmd", 'a"&calc.exe&"'],
        [r"C:\tools\run.cmd", 'foo bar"&calc.exe&"'],
        [r"C:\tools\run.cmd", 'a"b', "&calc.exe"],     # cross-arg quote toggle
        [r"C:\dir&calc\run.cmd", 'x" & whoami'],
        [r"C:\tools\run.cmd", "%COMSPEC%"],
        [r"C:\tools\run.cmd", "safe\ncalc.exe"],        # raw newline
        [r"C:\tools\run.cmd", "safe\r\ncalc.exe"],      # raw CRLF
        [r"C:\tools\run.cmd", "nul\x00byte"],           # embedded NUL
    ):
        with pytest.raises(ValueError):
            sandbox_win._command_line(
                argv, env={"COMSPEC": r"C:\Windows\System32\cmd.exe"})


def test_quote_cmd_arg_rejects_quote_percent_and_control_chars():
    for bad in ('a"b', "%COMSPEC%", "100%sure", "a\rb", "a\nb", "a\x00b"):
        with pytest.raises(ValueError):
            sandbox_win._quote_cmd_arg(bad)


def test_command_line_disables_delayed_expansion_and_quotes_bang():
    cmdline = sandbox_win._command_line(
        [r"C:\tools\run.cmd", "!PATH!"],
        env={"COMSPEC": r"C:\Windows\System32\cmd.exe"})
    # `/v:off` disables `!VAR!` expansion; `!PATH!` stays inside the surrounding
    # double quotes and is passed literally, never expanded.
    assert "/v:off" in cmdline
    assert '"!PATH!"' in cmdline


def test_command_line_metacharacters_stay_inside_quotes():
    # `&`, `|`, `<`, `>`, `(`, `)`, `^`, `;`, `=` and spaces are safe only when
    # wrapped in quotes; none may leak unquoted to cmd.exe.
    cmdline = sandbox_win._command_line(
        [r"C:\tools\run.cmd", "a&b|c<d>e(f)g^h;i=j k"],
        env={"COMSPEC": r"C:\Windows\System32\cmd.exe"})
    assert '/v:off' in cmdline
    assert '"a&b|c<d>e(f)g^h;i=j k"' in cmdline


def test_spawn_child_wraps_cmd_shim_and_preserves_cwd(tmp_path, monkeypatch):
    captured = {}

    class _FakeKernel32:
        def CreateJobObjectW(self, *a):
            return 11

        def SetInformationJobObject(self, *a):
            return True

        def GetCurrentProcess(self, *a):
            return 22

        def CloseHandle(self, *a):
            return True

        def LocalFree(self, *a):
            return None

        def AssignProcessToJobObject(self, *a):
            return True

        def ResumeThread(self, *a):
            return 0

        def TerminateProcess(self, *a):
            return True

        def TerminateJobObject(self, *a):
            return True

        def CreateProcessAsUserW(
            self, token, app_name, cmd_buf, proc_attrs, thread_attrs,
            inherit, flags, env_buf, cwd, si, pi,
        ):
            captured["app_name"] = app_name
            captured["cmdline"] = cmd_buf.value
            captured["cwd"] = cwd
            pi._obj.hProcess = 33
            pi._obj.hThread = 44
            return True

    class _FakeAdvapi32:
        def OpenProcessToken(self, *a):
            return True

        def CreateRestrictedToken(self, *a):
            return True

        def ConvertStringSidToSidW(self, _sid, out):
            out._obj.value = 55
            return True

        def SetTokenInformation(self, *a):
            return True

    proj = tmp_path / "proj with spaces"
    proj.mkdir()
    monkeypatch.setattr(sandbox_win, "os", types.SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(sandbox_win, "_label_low_integrity", lambda p: [])
    monkeypatch.setattr(sandbox_win, "_make_pipe", lambda **k: (101, 102))
    monkeypatch.setattr(sandbox_win, "_kernel32", lambda: _FakeKernel32())
    monkeypatch.setattr(sandbox_win, "_advapi32", lambda: _FakeAdvapi32())
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)

    child = sandbox_win._spawn_child(
        [r"C:\Program Files\Nodejs\npm.cmd", "test", "hello world"],
        cwd=proj,
        env={"COMSPEC": r"C:\Windows\System32\cmd.exe", "FOO": "bar"},
        stdin_text=None,
    )
    child.close()

    assert captured["app_name"] is None
    assert captured["cwd"] == str(proj)
    assert captured["cmdline"] == (
        r'C:\Windows\System32\cmd.exe /d /v:off /s /c '
        r'""C:\Program Files\Nodejs\npm.cmd" test "hello world""'
    )


# ---------------------------------------------------------------------------
# 3. UTF-16LE/BE (with BOM), mixed EOLs, and normcase cache keying (W015/W052)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("encoding", "bom_bytes"),
    [
        ("utf-16-le", b"\xff\xfe"),
        ("utf-16-be", b"\xfe\xff"),
        ("utf-8", b"\xef\xbb\xbf"),
    ],
)
def test_utf16_and_utf8_bom_with_mixed_eol_roundtrip(tmp_path, encoding, bom_bytes):
    # Mix \r\n and \n in the same file, including minority \r\n or minority \n.
    raw_text = "header=alpha\r\ntarget=old\nfooter=omega\r\ntrailing=end\n"
    p = tmp_path / f"resource_{encoding}.txt"
    p.write_bytes(bom_bytes + raw_text.encode(encoding))

    text, style = fileio.read(p, errors="strict")
    assert text == "header=alpha\ntarget=old\nfooter=omega\ntrailing=end\n"
    assert style.bom is True
    assert style.encoding == encoding

    updated = text.replace("target=old", "target=nuevo")
    fileio.write(p, updated, style)

    raw_after = p.read_bytes()
    assert raw_after.startswith(bom_bytes)
    decoded_after = raw_after[len(bom_bytes):].decode(encoding)
    assert decoded_after == "header=alpha\r\ntarget=nuevo\nfooter=omega\r\ntrailing=end\n"


def test_utf8_majority_lf_with_minority_crlf_normalises_and_preserves(tmp_path):
    p = tmp_path / "mixed.txt"
    original_bytes = b"l1\nl2\nl3\r\nl4\nl5\n"
    p.write_bytes(original_bytes)

    text, style = fileio.read(p, errors="strict")
    assert "\r" not in text
    assert text == "l1\nl2\nl3\nl4\nl5\n"

    fileio.write(p, text.replace("l2", "L2"), style)
    assert p.read_bytes() == b"l1\nL2\nl3\r\nl4\nl5\n"


def test_edits_apply_preserves_utf16le_bom_and_mixed_eols_w015(tmp_path):
    p = tmp_path / "strings.rc"
    raw_text = "TITLE=\"Hello\"\r\nSUB=\"World\"\nOK=\"Yes\"\r\n"
    p.write_bytes(b"\xff\xfe" + raw_text.encode("utf-16-le"))

    reply = (
        "--- FILE: strings.rc\n"
        "<<<<<<< SEARCH\n"
        "SUB=\"World\"\n"
        "=======\n"
        "SUB=\"Mundo\"\n"
        ">>>>>>> REPLACE\n"
    )
    results = edits.apply_edits(tmp_path, edits.parse_edits(reply), backup=False)
    assert results and results[0].ok

    raw_after = p.read_bytes()
    assert raw_after.startswith(b"\xff\xfe")
    assert raw_after[2:].decode("utf-16-le") == "TITLE=\"Hello\"\r\nSUB=\"Mundo\"\nOK=\"Yes\"\r\n"


def test_read_lines_cached_distinguishes_case_sensitive_files_w052(tmp_path, monkeypatch):
    fileio._LINE_CACHE.clear()
    fileio._LINE_CACHE_BYTES = 0

    upper = tmp_path / "Foo.txt"
    lower = tmp_path / "foo.txt"
    upper.write_bytes(b"UPPER\n")
    lower.write_bytes(b"LOWER\n")

    # Even if a volume/normcase helper folds case, distinct inodes must never
    # merge Foo.txt and foo.txt in the cache (W052).
    if upper.stat().st_ino != lower.stat().st_ino:
        monkeypatch.setattr(fileio.os.path, "normcase", lambda s: s.lower())
        assert fileio.read_lines_cached(upper) == ["UPPER", ""]
        assert fileio.read_lines_cached(lower) == ["LOWER", ""]


def test_read_lines_cached_uses_normcase_on_windows_style_paths(tmp_path, monkeypatch):
    fileio._LINE_CACHE.clear()
    fileio._LINE_CACHE_BYTES = 0

    target = tmp_path / "Sample.txt"
    target.write_bytes(b"alpha\nbeta\n")

    monkeypatch.setattr(
        fileio.os.path,
        "normcase",
        lambda s: s.replace("/", "\\").lower(),
    )
    first = fileio.read_lines_cached(target)
    alias = Path(str(target).upper())
    if alias.exists() and alias.stat().st_ino == target.stat().st_ino:
        second = fileio.read_lines_cached(alias)
        assert second is first


# ---------------------------------------------------------------------------
# 4. Git worktree `carry_over` with Unicode filenames and CRLF
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")
def test_worktree_carry_over_preserves_unicode_filenames_and_crlf(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root, check=True)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=root, check=True)

    tracked = root / "src" / "café_résumé.txt"
    tracked.parent.mkdir(parents=True)
    tracked.write_bytes(b"line1\r\nline2\r\nline3\r\n")
    subprocess.run(["git", "add", "src/café_résumé.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)

    # Dirty tracked file (CRLF preserved) + dirty untracked Unicode files (at
    # root and inside an untracked Unicode subdir, CRLF preserved) + tracked binary.
    bin_file = root / "src" / "ícono.bin"
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01\x02")
    subprocess.run(["git", "add", "src/ícono.bin"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "add bin"], cwd=root, check=True)

    tracked.write_bytes(b"line1\r\nline2-edited\r\nline3\r\n")
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff\xfe\xfd")
    untracked_root = root / "日本語_nota.md"
    untracked_root.write_bytes(b"# Hola\r\n\r\nCuerpo\r\n")
    untracked_nested = root / "carpeta_ñ" / "archivo_ü.txt"
    untracked_nested.parent.mkdir(parents=True)
    untracked_nested.write_bytes(b"uno\r\ndos\r\n")

    dirty = worktree.dirty_files(root)
    assert "src/café_résumé.txt" in dirty
    assert "src/ícono.bin" in dirty
    assert "日本語_nota.md" in dirty

    handle = worktree.create_session_worktree(
        root, "uni-crlf", session_id="ses_uc1", dirty_policy="carry_over"
    )
    try:
        assert (handle.path / "src" / "café_résumé.txt").read_bytes() == (
            b"line1\r\nline2-edited\r\nline3\r\n"
        )
        assert (handle.path / "src" / "ícono.bin").read_bytes() == (
            b"\x89PNG\r\n\x1a\n\x00\xff\xfe\xfd"
        )
        assert (handle.path / "日本語_nota.md").read_bytes() == b"# Hola\r\n\r\nCuerpo\r\n"
        assert (handle.path / "carpeta_ñ" / "archivo_ü.txt").read_bytes() == b"uno\r\ndos\r\n"
    finally:
        worktree.remove_session_worktree(handle, force=True, delete_branch=True)

    wt_path = worktree.create(root, "legacy-uni", dirty_policy="carry_over")
    try:
        assert (wt_path / "src" / "café_résumé.txt").read_bytes() == (
            b"line1\r\nline2-edited\r\nline3\r\n"
        )
        assert (wt_path / "日本語_nota.md").read_bytes() == b"# Hola\r\n\r\nCuerpo\r\n"
    finally:
        worktree.remove(root, "legacy-uni", force=True)


# ---------------------------------------------------------------------------
# 5. MLX-LM / vLLM `load_cmd` / `unload_cmd` lifecycle hooks
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["vllm", "mlx-lm"])
def test_single_daemon_executes_configured_load_and_unload_cmds(tmp_path, kind):
    load_marker = tmp_path / f"{kind}_load.txt"
    unload_marker = tmp_path / f"{kind}_unload.txt"
    cfg = Config()
    cfg.profile_probe_on_load = False
    cfg.profiles = {
        "local": {
            "provider": kind,
            "base_url": "http://127.0.0.1:8011/v1",
            "model": "demo/model-7b",
            "load_cmd": (
                f"{sys.executable} -c "
                f"\"from pathlib import Path; Path(r'{load_marker}').write_text('{{model}}', encoding='utf-8')\""
            ),
            "unload_cmd": (
                f"{sys.executable} -c "
                f"\"from pathlib import Path; Path(r'{unload_marker}').write_text('{{model}}', encoding='utf-8')\""
            ),
        }
    }
    cfg.active_profile = "local"
    cfg.base_url = "http://127.0.0.1:8011/v1"
    cfg.model = "demo/model-7b"

    load_res = servers.load_server_model("local", "demo/model-7b", cfg)
    assert load_res["ok"] is True
    assert load_res["method"] == "command load_cmd"
    assert load_marker.read_text(encoding="utf-8") == "demo/model-7b"

    unload_res = servers.unload_server_model("local", "demo/model-7b", cfg)
    assert unload_res["ok"] is True
    assert unload_res["method"] == "command unload_cmd"
    assert unload_marker.read_text(encoding="utf-8") == "demo/model-7b"


@pytest.mark.parametrize("kind", ["vllm", "mlx-lm"])
def test_single_daemon_failed_hook_returns_ok_false(kind):
    server = {
        "name": kind,
        "kind": kind,
        "base_url": "http://127.0.0.1:8012/v1",
        "load_cmd": f"{sys.executable} -c \"import sys; sys.exit(2)\"",
        "unload_cmd": f"{sys.executable} -c \"import sys; sys.exit(3)\"",
    }
    load_res = servers.load_server_model(server, "demo-model")
    assert load_res["ok"] is False
    assert "load_cmd failed" in load_res["detail"]

    unload_res = servers.unload_server_model(server, "demo-model")
    assert unload_res["ok"] is False
    assert "unload_cmd failed" in unload_res["detail"]
