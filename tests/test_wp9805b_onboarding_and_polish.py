"""WP-9805 Part B (slice 9C): targeted regressions for CLI onboarding,
narrow-viewport GUI/Desktop polish, cross-platform file atomicity and the
7-locale status-copy contract.

Plan 09 (WP-9805 Part B) defects guarded here:

* ``pdc doctor`` must fail fast and crisply (nonzero + ``FAIL`` verdict) on a
  dead configured endpoint, scan the standard local runtime ports
  (11434/1234/8080/8000) and suggest a reachable local server -- bounded, with
  no real network in the test.
* ``pdc config --init`` must not ship the dead ``google/gemma-3-27b`` sample
  and must explain ``vram_gb`` instead of throwing an unexplained mandatory
  error.
* Piped / non-interactive ``pdc config --setup`` must pick the fit-scored
  model over a huge first-listed 27B, must not leak the commented example
  block into the first ``[profiles.*]`` table, and must stay quiet about
  fresh-config overflow warnings.
* 780x380 GUI invariants: composer chip rows wrap (no clipping behind Send /
  horizontal overflow) and the conversation-search placeholder is not
  truncated; source-level assertions only (no browser needed).
* Desktop/status copy: the ambiguous empty-state copy ("Context — left —" /
  "Idle unknown") is gone and the clear replacement status copy ships in all
  7 locales with full key parity; the WP-9805B retry fixes are pinned too
  (raw lowercase "idle" engine phase normalized to localized copy, fresh
  session's "unknown"/zero cost chip hidden).
* Composer wrap gating: the 780x380 chip-row wrap is gated on narrow AND
  short viewports so tall narrow windows keep the single-row layout.
* ``tests/_win_lock_sim.py`` (WinError 32 sharing-violation simulation) works
  as documented, including the ``fileio`` atomic-write retry integration.
  Transient-hold injection (``fail_once``) is POSIX-only -- real Windows
  enforces the lock in the kernel (WinError 5/32) until the handle closes --
  so Windows coverage is the persistent hold/fail-closed case, the
  release-after-close recovery, and a forced-``os.name`` guard that the
  Windows installer branch stays a no-op.

Network is never touched: every probe goes through monkeypatched seams
(``urllib.request.urlopen``, ``socket.create_connection``,
``pedacito.discovery.discover_servers``, ``cmd_tools.LLMClient``).
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path, PosixPath
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# The helper lives beside this file (tests/ is not a package).
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _win_lock_sim  # noqa: E402  (module handle for the Windows-branch test)
from _win_lock_sim import (  # noqa: F401,E402
    WINERROR_SHARING_VIOLATION,
    WINDOWS_REPLACE_BLOCK_WINERRORS,
    held_paths,
    is_simulated,
    open_handle,
    win_lock_sim,  # pytest fixture: imported so this module can use it
    win_sharing_violation,
)

from pedacito import config as config_mod  # noqa: E402
from pedacito import config_editor, discovery, fileio, setup_wizard  # noqa: E402
from pedacito.config import templates as templates_mod  # noqa: E402
from pedacito.cli import cmd_tools, parser as parser_mod  # noqa: E402
from pedacito.llm.errors import LLMError  # noqa: E402

STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES = ROOT / "pedacito" / "locales"
LOCALE_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

# The v0.9.7 AAR dead placeholder and the ambiguous empty-state copy.
DEAD_MODEL = "google/gemma-3-27b"
AMBIGUOUS_COPY = re.compile(
    r"idle\s+unknown|context\s*[—–-]\s*left", re.IGNORECASE)

# A server listing whose FIRST entry is the huge model (the v0.9.7 defect:
# piped setup silently took ids[0]).
LISTED_MODELS = [DEAD_MODEL, "qwen2.5-coder:7b", "qwen2.5-coder:3b"]


# --------------------------------------------------------------- helpers --

def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _css_files() -> list[Path]:
    return [STATIC / "app.css", *sorted((STATIC / "styles").glob("*.css"))]


def _load_locale(code: str) -> dict:
    return json.loads(_read(LOCALES / f"{code}.json"))


def _iter_locale_strings(catalog: dict):
    for key, value in catalog.items():
        if isinstance(value, dict):
            for sub_key, sub in _iter_locale_strings(value):
                yield f"{key}.{sub_key}", sub
        else:
            yield key, str(value)


def _first_profile_section(text: str) -> list[str]:
    """Lines of the first ``[profiles.*]`` table, up to the next real header."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.startswith("[profiles.")), None)
    assert start is not None, "no [profiles.*] table found"
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("["):
            end = i
            break
    return lines[start:end]


def _commented_example_headers(text: str) -> list[str]:
    """Commented-out ``[profiles.name]`` table header lines (the 47-line
    example-block leak signature).  Prose comments that merely mention
    ``[profiles.*]`` mid-sentence are not leaks and do not match."""
    pattern = re.compile(r"^\s*#\s*\[profiles\.[^\]]+\]\s*$")
    return [line for line in text.splitlines() if pattern.match(line)]


def _doctor_ns(tmp_path: Path, *, doctor: bool = True, check: bool = True):
    """The argument namespace `pdc doctor` maps onto (`config --doctor`)."""
    return SimpleNamespace(
        cmd="config", keys=False, bundle=None, fix=False, json=False,
        upgrade=False, reference=False, init=False, force=False,
        path=None, config=None, resolved=False, check=check, doctor=doctor,
        root=str(tmp_path), paths=[str(tmp_path)], profile=None,
        dry_run=False, non_interactive=False, setup=False, lang=None)


def _write_dead_endpoint_cfg(tmp_path: Path) -> Path:
    cfgfile = tmp_path / "user-config.toml"
    cfgfile.write_text(
        "[profiles.dead]\n"
        'base_url = "http://127.0.0.1:1234/v1"\n'
        'model = "qwen2.5-coder:7b"\n'
        "vram_gb = 8\n",
        encoding="utf-8")
    return cfgfile


def _load_cfg(tmp_path: Path) -> object:
    return config_mod.load(explicit=_write_dead_endpoint_cfg(tmp_path),
                           require_hardware=False, warn_budgets=False)


# ============================================= tests/_win_lock_sim.py =====

def _held_key_in(path: Path) -> bool:
    return os.path.realpath(str(path)) in held_paths()


def _assert_replace_blocked(excinfo) -> None:
    """Assert a replace was blocked by the file lock, portably.

    The POSIX injection raises exactly WinError 32; real Windows raises 5
    (ERROR_ACCESS_DENIED) or 32 (ERROR_SHARING_VIOLATION) depending on how
    the holder opened the file -- both are retryable by fileio.
    """
    winerror = getattr(excinfo.value, "winerror", None)
    if is_simulated():
        assert winerror == WINERROR_SHARING_VIOLATION
    else:
        assert winerror in WINDOWS_REPLACE_BLOCK_WINERRORS


# Transient-hold simulations inject WinError 32 via a fake os.replace; on real
# Windows the installer is intentionally a no-op and an OS handle stays held
# until it is closed, so fail_once cannot model "cleared before the retry".
_SIM_ONLY = pytest.mark.skipif(
    not is_simulated(),
    reason="POSIX-only WinError 32 injection; real Windows locks stay held "
           "until the handle closes")


def test_win_lock_sim_blocks_replace_while_destination_held(
        tmp_path, monkeypatch):
    dst = tmp_path / "state.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "state.json.tmp"
    src.write_text("new", encoding="utf-8")

    with win_sharing_violation(monkeypatch):
        with open_handle(dst):
            # Held bookkeeping is registered on every platform.
            assert _held_key_in(dst)
            with pytest.raises(PermissionError) as excinfo:
                os.replace(src, dst)
        _assert_replace_blocked(excinfo)
        # Still blocked while the handle stays open.
        with open_handle(dst):
            with pytest.raises(PermissionError) as excinfo2:
                os.replace(src, dst)
        _assert_replace_blocked(excinfo2)
    # The real os.replace is back in place after the context (POSIX: the fake
    # is gone; Windows: it was never patched -- the closed handle released it).
    os.replace(src, dst)
    assert dst.read_text(encoding="utf-8") == "new"


def test_win_lock_sim_blocks_replace_while_source_held(tmp_path, monkeypatch):
    dst = tmp_path / "dst.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "src.tmp"
    src.write_text("new", encoding="utf-8")
    with win_sharing_violation(monkeypatch):
        with open_handle(src):
            with pytest.raises(PermissionError) as excinfo:
                os.replace(src, dst)
        _assert_replace_blocked(excinfo)
    # Unheld paths replace normally even inside the simulation.
    os.replace(src, dst)
    assert dst.read_text(encoding="utf-8") == "new"


@_SIM_ONLY
def test_win_lock_sim_fail_once_models_transient_hold(tmp_path, monkeypatch):
    dst = tmp_path / "state.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "state.json.tmp"
    src.write_text("new", encoding="utf-8")

    with win_sharing_violation(monkeypatch, fail_once=True) as sim:
        with open_handle(dst):
            with pytest.raises(PermissionError) as excinfo:
                os.replace(src, dst)          # first attempt: WinError 32
            _assert_replace_blocked(excinfo)
            assert sim.blocked == 1 and sim.fired
            os.replace(src, dst)              # transient hold cleared
        assert dst.read_text(encoding="utf-8") == "new"


def test_win_lock_sim_releases_when_handle_closed(tmp_path, monkeypatch):
    # Cross-platform transient recovery: closing the handle releases the lock
    # (on Windows this IS the transient case -- the OS handle cannot be
    # "cleared" while it stays open).
    dst = tmp_path / "state.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "state.json.tmp"
    src.write_text("new", encoding="utf-8")
    with win_sharing_violation(monkeypatch):
        handle = open_handle(dst)
        handle.__enter__()
        with pytest.raises(PermissionError) as excinfo:
            os.replace(src, dst)
        _assert_replace_blocked(excinfo)
        handle.__exit__(None, None, None)     # lock released mid-test
        os.replace(src, dst)
        assert dst.read_text(encoding="utf-8") == "new"


@_SIM_ONLY
def test_win_lock_sim_fixture_installs_simulator(tmp_path, win_lock_sim):  # noqa: F811
    dst = tmp_path / "state.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "state.json.tmp"
    src.write_text("new", encoding="utf-8")
    with win_lock_sim(fail_once=True):
        with open_handle(dst):
            with pytest.raises(PermissionError):
                os.replace(src, dst)
            os.replace(src, dst)
    assert dst.read_text(encoding="utf-8") == "new"


def test_win_lock_sim_windows_branch_is_noop_injection(tmp_path, monkeypatch):
    """Static-branch guard for the real Windows path, exercisable on Linux:
    with ``os.name`` forced to 'nt' the installer must NOT patch
    os.replace/os.rename (the kernel enforces the lock there), while
    open_handle must still bookkeep held paths so the portable assertions in
    the tests above hold on Windows too."""
    dst = tmp_path / "state.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "state.json.tmp"
    src.write_text("new", encoding="utf-8")
    real_replace, real_rename = os.replace, os.rename
    real_os_name = os.name
    monkeypatch.setattr(os, "name", "nt")
    if real_os_name != "nt":
        # Simulating Windows on POSIX: pathlib picks the WindowsPath/PosixPath
        # flavor from os.name at call time (3.12+), so pin the helper's Path
        # to PosixPath -- a WindowsPath cannot be instantiated (or opened) on
        # this host.  On real Windows the helper's Path must stay WindowsPath.
        monkeypatch.setattr(_win_lock_sim, "Path", PosixPath)
    assert not is_simulated()
    with win_sharing_violation(monkeypatch) as sim:
        assert os.replace is real_replace, \
            "Windows branch must not patch os.replace"
        assert os.rename is real_rename, \
            "Windows branch must not patch os.rename"
        assert sim.blocked == 0 and not sim.fired
        with open_handle(dst):
            assert _held_key_in(dst), \
                "held bookkeeping must happen on every platform"
    assert os.replace is real_replace
    assert os.rename is real_rename


def test_win_lock_sim_never_leaks_the_fake_into_teardown(tmp_path, monkeypatch):
    """Regression (Windows CI shard): on POSIX the installer must register
    the fake via monkeypatch such that the recorded undo value is the REAL
    os.replace -- assigning the fake first and registering afterwards records
    the FAKE as the old value, so monkeypatch teardown "restores" it and
    leaks the simulation into later tests on the same worker.  On real
    Windows the installer is a documented no-op: nothing is patched, the
    controller stays inert, and teardown must still leave the real functions
    in place."""
    real_replace = os.replace
    real_rename = os.rename
    with win_sharing_violation(monkeypatch) as sim:
        if is_simulated():
            assert os.replace is not real_replace, \
                "POSIX simulation did not install the fake os.replace"
            assert os.rename is not real_rename, \
                "POSIX simulation did not install the fake os.rename"
        else:
            assert os.replace is real_replace, \
                "Windows branch must not patch os.replace"
            assert os.rename is real_rename, \
                "Windows branch must not patch os.rename"
            assert sim.blocked == 0 and not sim.fired, \
                "Windows-branch controller must stay inert"
    assert os.replace is real_replace
    assert os.rename is real_rename
    # Simulate monkeypatch teardown (which runs after the test body): it must
    # restore the real functions, not the fake.
    monkeypatch.undo()
    assert os.replace is real_replace, \
        "monkeypatch teardown restored the fake os.replace (leak)"
    assert os.rename is real_rename, \
        "monkeypatch teardown restored the fake os.rename (leak)"


@pytest.mark.skipif(os.name == "nt",
                    reason="POSIX-only: documents why the sim is needed")
def test_win_lock_sim_posix_divergence_without_sim(tmp_path):
    # On plain POSIX os.replace succeeds while a handle is open; that is
    # exactly the divergence the simulation exists to paper over on Linux CI.
    dst = tmp_path / "state.json"
    dst.write_text("old", encoding="utf-8")
    src = tmp_path / "state.json.tmp"
    src.write_text("new", encoding="utf-8")
    assert is_simulated()
    with open_handle(dst):
        os.replace(src, dst)                  # real POSIX behavior: lands
    assert dst.read_text(encoding="utf-8") == "new"


@_SIM_ONLY
def test_win_lock_sim_fileio_atomic_write_retries_transient_violation(
        tmp_path, monkeypatch):
    # Integration: fileio.write_bytes (tmp + os.replace with a bounded
    # Windows retry) survives a one-shot WinError 32 on the destination.
    # POSIX-only: on Windows the OS handle cannot be "cleared" mid-write, so
    # the transient recovery there is the release-after-close case above.
    dst = tmp_path / "state.json"
    dst.write_text("old", encoding="utf-8")
    with win_sharing_violation(monkeypatch, fail_once=True):
        with open_handle(dst):
            fileio.write_bytes(dst, b"new")
    assert dst.read_bytes() == b"new"


def test_win_lock_sim_fileio_write_fails_when_hold_is_persistent(
        tmp_path, monkeypatch):
    # A persistent hold must NOT silently succeed: the bounded retry exhausts
    # and the sharing violation propagates (fail-closed).  Cross-platform:
    # injected WinError 32 on POSIX, real WinError 5/32 on Windows.
    dst = tmp_path / "state.json"
    dst.write_text("old", encoding="utf-8")
    with win_sharing_violation(monkeypatch):
        with open_handle(dst):
            with pytest.raises(PermissionError) as excinfo:
                fileio.write_bytes(dst, b"new")
        _assert_replace_blocked(excinfo)
    assert dst.read_bytes() == b"old"


# ======================================================== pdc doctor ======

def test_doctor_dead_endpoint_fails_fast_with_verdict_and_server_suggestion(
        tmp_path, monkeypatch, capsys):
    """`pdc doctor` on a dead configured endpoint: bounded probe, crisp FAIL
    (nonzero), standard-port scan and a suggestion for a reachable server."""
    cfg = _load_cfg(tmp_path)
    probe_timeouts: list[float | None] = []

    def _fake_urlopen(req, timeout=None, **kwargs):
        probe_timeouts.append(timeout)
        raise urllib.error.URLError(
            ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    discovered: list[dict] = []

    def _fake_discover(**kwargs):
        discovered.append(kwargs)
        return [("Lemonade", "http://127.0.0.1:11434/v1", ["lemond-model"])]

    monkeypatch.setattr(discovery, "discover_servers", _fake_discover)

    started = time.monotonic()
    rc = cmd_tools._cmd_config(_doctor_ns(tmp_path), cfg)
    elapsed = time.monotonic() - started
    captured = capsys.readouterr()

    assert rc == 1, "dead endpoint must exit nonzero"
    assert "FAIL" in captured.err, "crisp FAIL verdict missing"
    assert "1234" in captured.err, "dead configured endpoint must be named"
    assert "11434" in captured.err, "reachable local server must be suggested"
    assert "pdc setup" in captured.err, "suggested next command missing"
    assert elapsed < 10.0, f"doctor hung/slow: {elapsed:.1f}s"
    # The probe itself is bounded (never the 600s model timeout).
    assert probe_timeouts and all(
        t is not None and 0 < float(t) <= 5.0 for t in probe_timeouts)
    # The scan covers the standard local runtime ports.
    assert discovered, "local-server scan did not run"
    ports = set(discovered[0].get("ports") or ())
    assert {11434, 1234, 8080, 8000} <= ports


def test_doctor_blackholed_endpoint_bounded_timeout_and_full_port_scan(
        tmp_path, monkeypatch, capsys):
    """A blackholed (silent) endpoint must still produce a bounded FAIL and
    a scan report over every standard port -- no real hosts involved."""

    def _blackhole_connect(address, timeout=None, source_address=None):
        limit = 30.0 if timeout is None else float(timeout)
        time.sleep(min(limit, 30.0))
        raise TimeoutError("simulated blackholed endpoint")

    monkeypatch.setattr(socket, "create_connection", _blackhole_connect)

    cfg = _load_cfg(tmp_path)
    started = time.monotonic()
    rc = cmd_tools._cmd_config(_doctor_ns(tmp_path), cfg)
    elapsed = time.monotonic() - started
    captured = capsys.readouterr()

    assert rc == 1
    assert "FAIL" in captured.err
    assert "timed out" in captured.err.lower() or "bounded" in captured.err
    # Nothing answered anywhere: the guide must name every scanned port.
    for port in (11434, 1234, 8080, 8000):
        assert str(port) in captured.err, f"port {port} not reported"
    assert elapsed < 15.0, f"bounded probe/scan exceeded: {elapsed:.1f}s"


def test_doctor_test_client_fail_path_suggests_discovered_server(
        tmp_path, monkeypatch, capsys):
    """The documented test-client seam: an injected dead-endpoint LLMClient
    still yields FAIL + the discovered-server guide under `doctor`."""

    class _DeadClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def check(self, warn=True):
            raise LLMError("Connection refused (simulated dead endpoint)")

    monkeypatch.setattr(cmd_tools, "LLMClient", _DeadClient)
    monkeypatch.setattr(discovery, "discover_servers",
                        lambda **kwargs: [
                            ("Ollama", "http://127.0.0.1:11434/v1",
                             ["qwen2.5-coder:7b"])])

    rc = cmd_tools._cmd_config(_doctor_ns(tmp_path), _load_cfg(tmp_path))
    captured = capsys.readouterr()
    assert rc == 1
    assert "FAIL" in captured.err
    assert "11434" in captured.err
    assert "Next:" in captured.err


def test_doctor_help_clarifies_check_vs_doctor(capsys):
    """`pdc doctor --help` must distinguish itself from `config --check`."""
    parser = parser_mod.build_parser()
    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(["doctor", "--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    assert "config --check" in text, "doctor help must name config --check"
    assert "config --doctor" in text or "pdc doctor" in text, \
        "doctor help must state the alias relationship"


def test_config_help_distinguishes_check_and_doctor(capsys):
    parser = parser_mod.build_parser()
    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(["config", "--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    assert "--check" in text and "--doctor" in text
    # --doctor is documented as the bounded probe + local-port scan.
    assert "11434" in text, "doctor help must mention the scanned ports"


# ================================================== pdc config --init =====

def test_config_init_starter_drops_dead_placeholder_and_explains_vram(
        tmp_path, capsys):
    target = tmp_path / "config.toml"
    rc = cmd_tools._cmd_config(
        SimpleNamespace(init=True, path=str(target), force=False), None)
    assert rc == 0, "config --init must not throw an unexplained error"
    text = _read(target)
    assert DEAD_MODEL not in text, "dead gemma-3-27b placeholder still ships"
    captured = capsys.readouterr()
    assert "vram_gb" in captured.err, "vram_gb guidance missing"
    # An explicit placeholder (or a setup-detected model) replaces the dead id.
    assert "REPLACE_WITH_MODEL_ID" in text or "config --setup" in text
    assert "REPLACE_WITH_MODEL_ID" in captured.err or "setup" in captured.err
    # The fresh starter is loadable: no unexplained mandatory-field error.
    cfg = config_mod.load(explicit=target, require_hardware=False,
                          warn_budgets=False)
    assert cfg is not None
    # The template itself explains what vram_gb is.
    assert "vram_gb" in text


def test_config_init_refuses_silent_clobber_without_force(tmp_path, capsys):
    target = tmp_path / "config.toml"
    target.write_text("[universal]\n", encoding="utf-8")
    rc = cmd_tools._cmd_config(
        SimpleNamespace(init=True, path=str(target), force=False), None)
    assert rc == 2, "init over an existing file must fail cleanly, not clobber"
    assert "already exists" in capsys.readouterr().err
    assert _read(target) == "[universal]\n"


# ========================================= piped / non-interactive setup ==

def _run_piped_setup(tmp_path, monkeypatch, capsys):
    """`echo "" | pdc config --setup` equivalent: every prompt takes its
    default; the running-server listing leads with the huge 27B."""
    monkeypatch.setattr(config_mod, "discover_servers",
                        lambda *args, **kwargs: [
                            ("Ollama", "http://127.0.0.1:11434/v1",
                             list(LISTED_MODELS))])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    target = tmp_path / "config.toml"
    path = templates_mod.interactive_setup(target, force=True)
    return path, capsys.readouterr()


def test_piped_setup_prefers_fit_scored_model_over_first_listed_27b(
        tmp_path, monkeypatch, capsys):
    path, captured = _run_piped_setup(tmp_path, monkeypatch, capsys)
    cfg = config_mod.load(explicit=path, require_hardware=False,
                          warn_budgets=False)
    chosen = str(cfg.model)
    assert chosen and chosen != DEAD_MODEL, \
        "piped setup still silently picks the huge first-listed 27B"
    assert not re.search(r"(?:27|30|32|35|70|1[0-9]{2})b", chosen,
                         re.IGNORECASE), \
        f"piped setup picked a huge model: {chosen}"
    # The chosen model must actually fit the (default 8 GB) VRAM budget.
    info = setup_wizard.model_fit_info(chosen, vram_gb=8)
    assert info["fits"] is True, f"chosen model does not fit: {info}"
    # VRAM guidance is part of the piped flow output.
    assert "vram_gb" in captured.out


def test_piped_setup_config_has_no_example_comment_leak(
        tmp_path, monkeypatch, capsys):
    path, captured = _run_piped_setup(tmp_path, monkeypatch, capsys)
    text = _read(path)
    # No commented example-profile tables anywhere in the fresh config.
    assert not _commented_example_headers(text), \
        "example profile comments leaked into the fresh config"
    # The first [profiles.*] table is compact (the 47-line leak is gone).
    section = _first_profile_section(text)
    comments = [line for line in section if line.strip().startswith("#")]
    assert len(comments) <= 6, \
        f"{len(comments)} comment lines inside the first profile table"
    # No noisy fresh-config overflow warnings.
    combined = (captured.out + captured.err).lower()
    assert "overflow" not in combined, "fresh-config overflow warning leaked"


def test_starter_config_text_first_profile_table_is_clean():
    text, name = config_editor.starter_config_text(
        "http://localhost:1234/v1", "qwen2.5-coder:7b",
        tier="small", vram_gb=8)
    assert name
    assert not _commented_example_headers(text)
    section = _first_profile_section(text)
    comments = [line for line in section if line.strip().startswith("#")]
    assert len(comments) <= 6
    assert f"[profiles.{name}]" in text


def test_pick_fit_model_never_picks_huge_first_listed_27b():
    for vram in (4.0, 8.0):
        chosen = setup_wizard.pick_fit_model(list(LISTED_MODELS), vram_gb=vram)
        assert chosen != DEAD_MODEL, \
            f"pick_fit_model picked the huge first-listed 27B at {vram} GB"
        info = setup_wizard.model_fit_info(chosen, vram_gb=vram)
        assert info["fits"] is True, \
            f"pick_fit_model chose a model that does not fit: {info}"


def test_pick_fit_model_sizes_ollama_colon_ids():
    # Ollama-style "name:7b" ids must carry a size for fit scoring; otherwise
    # every colon-id listing falls back to ordering and the 27B wins again.
    for model_id, params in (("qwen2.5-coder:7b", 7.0),
                             ("qwen2.5-coder:3b", 3.0)):
        info = setup_wizard.model_fit_info(model_id, vram_gb=8)
        assert info["total_params_b"] == pytest.approx(params, rel=0.35), \
            f"{model_id} size not parsed: {info}"
    small = setup_wizard.model_fit_info("qwen2.5-coder:3b", vram_gb=8)
    big = setup_wizard.model_fit_info("qwen2.5-coder:7b", vram_gb=8)
    assert small["required_gb"] < big["required_gb"]


def test_model_fit_info_parses_colon_moe_ids_and_unsized_tags():
    # MoE colon ids carry both numbers: qwen3:30b-a3b -> 30B total / 3B active.
    moe = setup_wizard.model_fit_info("qwen3:30b-a3b", vram_gb=8)
    assert moe["total_params_b"] == pytest.approx(30.0)
    assert moe["active_params_b"] == pytest.approx(3.0)
    assert moe["is_moe"] is True
    # 30B weights (~17.25 GB with headroom) cannot fit an 8 GB card.
    assert moe["fits"] is False
    # An unsized tag ("name:latest") stays unknown -- fits=None, never a guess.
    unsized = setup_wizard.model_fit_info("some-model:latest", vram_gb=8)
    assert unsized["total_params_b"] == 0.0
    assert unsized["fits"] is None
    # A sized, fitting model beats an unsized ":latest" id regardless of order.
    assert setup_wizard.pick_fit_model(
        ["some-model:latest", "qwen2.5-coder:7b"], vram_gb=8) == \
        "qwen2.5-coder:7b"
    # All-unsized listings keep their original relative order; empty is "".
    assert setup_wizard.pick_fit_model(
        ["alpha:latest", "beta:latest"], vram_gb=8) == "alpha:latest"
    assert setup_wizard.pick_fit_model([], vram_gb=8) == ""


def test_run_setup_noninteractive_uses_fit_scored_recommendation(
        tmp_path, monkeypatch, capsys):
    """The `pdc setup` wizard's non-interactive path must honor the same
    fit-scored choice when a running server lists the 27B first."""
    hw = setup_wizard.HardwareProbe(
        os_name="linux", arch="x86_64", ram_gb=16.0, vram_gb=8.0,
        vram_source="test-fixture", disk_free_gb=100.0,
        runtimes=("ollama",),
        running_servers=({
            "label": "Ollama", "runtime": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
            "models": list(LISTED_MODELS)},))
    monkeypatch.setattr(setup_wizard, "probe_hardware", lambda **k: hw)
    monkeypatch.setattr(setup_wizard, "detect_installed_models", lambda: ())
    monkeypatch.setattr(setup_wizard, "_calibrate_and_smoke",
                        lambda **k: ({"ok": True, "skipped": True},
                                     {"ok": True, "skipped": True}))
    cfg_path = tmp_path / "config.toml"
    res = setup_wizard.run_setup(
        non_interactive=True, yes=True, manual=True, skip_smoke=True,
        practice=False, config_path=cfg_path, root=tmp_path)
    captured = capsys.readouterr()
    assert res.get("ok") is True, res.get("error")
    chosen = str((res.get("selected") or {}).get("model") or "")
    assert chosen and chosen != DEAD_MODEL, \
        f"non-interactive setup picked the huge first-listed model: {chosen}"
    assert cfg_path.exists()
    text = _read(cfg_path)
    assert not _commented_example_headers(text)
    assert "overflow" not in (captured.out + captured.err).lower()


# ======================================= narrow-viewport CSS/JS invariants

def _media_blocks(text: str):
    """Yield (condition, body) for every top-level ``@media`` block."""
    out = []
    idx = 0
    while True:
        i = text.find("@media", idx)
        if i < 0:
            return out
        j = text.find("{", i)
        if j < 0:
            return out
        cond = text[i + len("@media"):j].strip()
        depth = 0
        k = j
        while k < len(text):
            if text[k] == "{":
                depth += 1
            elif text[k] == "}":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        out.append((cond, text[j + 1:k]))
        idx = k + 1


def _media_matches(cond: str, width: int, height: int) -> bool:
    """Whether a media condition can hold at the given viewport."""
    matched = False
    for branch in cond.split(","):
        atoms = re.findall(
            r"\b(min|max)-(width|height)\s*:\s*([0-9.]+)px", branch)
        if not atoms:
            continue  # non-viewport feature (prefers-*, display-mode, ...)
        branch_ok = True
        for kind, dim, value in atoms:
            num = float(value)
            if kind == "max":
                ok = width <= num if dim == "width" else height <= num
            else:
                ok = width >= num if dim == "width" else height >= num
            if not ok:
                branch_ok = False
                break
        matched = matched or branch_ok
    return matched


def _matching_css_bodies(width: int = 780, height: int = 380):
    for css_file in _css_files():
        for cond, body in _media_blocks(_read(css_file)):
            if _media_matches(cond, width, height):
                yield css_file.name, cond, body


def test_composer_chip_row_wraps_at_780x380():
    """At 780x380 the composer chip row must wrap instead of clipping the
    right-edge chips (Subagents) behind Send or overflowing horizontally."""
    matches = [
        (name, cond) for name, cond, body in _matching_css_bodies()
        if re.search(r"#composerBtns|\.composer-tools", body)
        and re.search(r"flex-wrap\s*:\s*wrap", body)
    ]
    assert matches, ("no media rule re-enables composer chip wrapping that "
                     "matches a 780x380 viewport")


def test_composer_wrap_is_gated_to_narrow_and_short_viewports():
    """The 780x380 wrap must be gated on BOTH width and short height so a
    tall narrow window keeps the WP-9316 single-row scroll layout."""
    wrap_rules = []
    for name, cond, body in _matching_css_bodies(780, 380):
        if re.search(r"#composerBtns|\.composer-tools", body) and \
                re.search(r"flex-wrap\s*:\s*wrap", body):
            wrap_rules.append((name, cond))
    assert wrap_rules
    for name, cond in wrap_rules:
        atoms = re.findall(r"\b(min|max)-(width|height)\s*:", cond)
        dims = {dim for _, dim in atoms}
        assert {"width", "height"} <= dims, \
            f"{name}: wrap rule {cond!r} is not gated on width AND height"
    # A tall narrow window (780x1000) must NOT pick up any composer wrap ...
    tall_narrow = [
        (name, cond) for name, cond, body in _matching_css_bodies(780, 1000)
        if re.search(r"#composerBtns|\.composer-tools", body)
        and re.search(r"flex-wrap\s*:\s*wrap", body)
    ]
    assert not tall_narrow, \
        f"tall narrow viewport wraps the composer: {tall_narrow}"
    # ... it keeps the single-row (nowrap) compact layout instead.
    single_row = [
        (name, cond) for name, cond, body in _matching_css_bodies(780, 1000)
        if re.search(r"#composerBtns|\.composer-tools", body)
        and re.search(r"flex-wrap\s*:\s*nowrap", body)
    ]
    assert single_row, "tall narrow viewport lost its single-row composer rule"


def test_welcome_container_bounded_at_short_height():
    """The Desktop/welcome screen must not waste its tight 380px height on
    container padding (top-clipped welcome bullets, r4-desktop.png)."""
    matches = [
        (name, cond) for name, cond, body in _matching_css_bodies()
        if ".hello" in body and re.search(r"padding", body)
    ]
    assert matches, "no short-height media rule bounds the welcome container"


def test_search_placeholder_not_truncated_at_narrow_viewport():
    # Every locale ships a short narrow-viewport placeholder ...
    for code in LOCALE_CODES:
        catalog = _load_locale(code)
        long_ph = str(catalog.get("gui.search.placeholder") or "")
        short_ph = str(catalog.get("gui.search.placeholder_short") or "")
        assert long_ph.strip(), f"{code}: gui.search.placeholder missing"
        assert short_ph.strip(), f"{code}: gui.search.placeholder_short missing"
        assert len(short_ph) <= len(long_ph), \
            f"{code}: short placeholder is not shorter"
    # ... and the GUI picks it exactly when the viewport is narrow.
    app_js = _read(STATIC / "app.js")
    assert "gui.search.placeholder_short" in app_js
    assert "isNarrow" in app_js
    # 780px counts as narrow.
    workspace_js = _read(STATIC / "views" / "workspace.js")
    match = re.search(r"narrowBreakpoint\s*:\s*(\d+)", workspace_js)
    assert match and int(match.group(1)) >= 780, \
        "780px must be treated as a narrow viewport"
    # The search input can shrink instead of forcing horizontal overflow.
    css_all = "\n".join(_read(f) for f in _css_files())
    assert re.search(r"\.in-thread-search\s*\{[^}]*min-width\s*:\s*0",
                     css_all), \
        "conversation search input must be allowed to shrink"


# ==================================== Desktop/status copy + 7-locale parity

def test_no_ambiguous_empty_state_status_copy_in_locales():
    for code in LOCALE_CODES:
        for key, value in _iter_locale_strings(_load_locale(code)):
            assert not AMBIGUOUS_COPY.search(value), \
                f"{code}:{key} carries ambiguous copy {value!r}"


def test_clear_status_copy_present_in_all_seven_locales():
    for code in LOCALE_CODES:
        catalog = _load_locale(code)
        idle = str(catalog.get("gui.phase.idle_ready") or "")
        ready = str(catalog.get("gui.tele.context_ready") or "")
        assert idle.strip(), f"{code}: gui.phase.idle_ready missing"
        assert ready.strip(), f"{code}: gui.tele.context_ready missing"
    en = _load_locale("en")
    assert "ready" in en["gui.phase.idle_ready"].lower()
    assert en["gui.phase.idle_ready"].strip().startswith("Idle")


def test_telemetry_bar_uses_clear_status_contract():
    plan_js = _read(STATIC / "views" / "plan.js")
    # The empty-state readouts go through the new localized keys instead of
    # the "Context — left" / "Idle unknown" composition.
    assert "gui.tele.context_ready" in plan_js
    assert "gui.phase.idle_ready" in plan_js
    # "left" is only appended once there IS a context to be left of.
    assert re.search(r"hasCtx\s*\?", plan_js) or "context_ready" in plan_js


def test_telemetry_bar_normalizes_raw_idle_phase():
    """WP-9805B retry: core.py always supplies an engine phase ("idle" on a
    fresh session), so a truthy raw lowercase "idle" must never print as
    English jargon -- it maps to the localized "Idle · ready" (footer) and
    "Idle" (Activity pane), while real phases keep their contract text."""
    plan_js = _read(STATIC / "views" / "plan.js")
    # The raw phase is lower-cased once and filtered against 'idle' before
    # it can reach the rendered status text (both job and idle branches).
    assert re.search(r"enginePhase\s*!==\s*'idle'", plan_js), \
        "raw 'idle' engine phase is not filtered before rendering"
    assert "gui.phase.idle_ready" in plan_js, \
        "idle footer status does not use the localized idle_ready key"
    # The Activity pane localizes the bare 'idle' phase too ...
    assert re.search(r"phase\s*===\s*'idle'", plan_js), \
        "Activity pane does not localize the raw 'idle' phase"
    assert re.search(r"'gui\.phase\.idle'", plan_js), \
        "Activity pane idle label does not use gui.phase.idle"
    # ... while the CSS class keeps the raw contract phase (layout hook).
    assert re.search(r"class=\$\{'phase '\s*\+\s*phase\}", plan_js), \
        "phase CSS class no longer keys on the raw engine phase"


def test_telemetry_bar_hides_fresh_session_unknown_cost_chip():
    """WP-9805B retry: a fresh client always carries the legacy placeholder
    pair (session_cost_usd 0.0 + session_cost_display "unknown"), so none of
    those alone is usage data -- the footer cost chip must stay hidden until
    real usage/cost evidence exists."""
    plan_js = _read(STATIC / "views" / "plan.js")
    # "unknown" display and zero legacy amount are excluded from usage data ...
    assert "session_cost_display" in plan_js
    assert re.search(r"!==\s*'unknown'", plan_js), \
        "bare 'unknown' cost display counts as usage data"
    assert re.search(r"Number\(s\.session_cost_usd\)\s*!==\s*0", plan_js), \
        "zero legacy cost amount counts as usage data"
    # ... and the chip only renders when the gated text is non-empty.
    assert re.search(r"footerSpend\s*\?", plan_js) and \
        re.search(r"tele-cost[\s\S]{0,200}?:\s*null", plan_js), \
        "footer cost chip is not conditionally rendered"


def test_locale_parity_for_modified_and_new_status_keys():
    catalogs = {code: _load_locale(code) for code in LOCALE_CODES}
    en_keys = set(catalogs["en"])
    for code in LOCALE_CODES:
        missing = en_keys - set(catalogs[code])
        extra = set(catalogs[code]) - en_keys
        assert not missing and not extra, \
            f"{code} key-set drift: missing={sorted(missing)} extra={sorted(extra)}"
    new_keys = ("gui.phase.idle_ready", "gui.tele.context_ready",
                "gui.search.placeholder_short")
    for key in new_keys:
        ref = re.findall(r"\{(\w+)\}", catalogs["en"][key])
        for code in LOCALE_CODES:
            value = catalogs[code][key]
            assert isinstance(value, str) and value.strip(), \
                f"{code}:{key} empty"
            assert re.findall(r"\{(\w+)\}", value) == ref, \
                f"{code}:{key} placeholder drift"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_gui_static_js_passes_node_syntax_check():
    files = sorted(STATIC.glob("*.js")) + sorted((STATIC / "views").glob("*.js"))
    assert files, "no static JS found"
    for js in files:
        proc = subprocess.run(["node", "--check", str(js)],
                              capture_output=True, encoding="utf-8",
                              errors="replace", timeout=60)
        assert proc.returncode == 0, \
            f"{js.name} fails node --check: {proc.stderr[:400]}"