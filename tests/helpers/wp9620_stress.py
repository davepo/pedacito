"""WP-9620 bounded-wait and isolation helpers for portability stress tests."""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable


class WaitTimeout(AssertionError):
    """A bounded wait failed; the message carries timeout diagnostics."""


def bounded_wait(predicate: Callable[[], bool], *, timeout: float,
                 label: str, diagnostics: Callable[[], str] | None = None,
                 interval: float = 0.02) -> None:
    """Poll ``predicate`` until true or raise a diagnostic WaitTimeout."""
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except Exception:  # noqa: BLE001 - keep waiting until deadline
            pass
        time.sleep(interval)
    detail = ""
    if diagnostics is not None:
        try:
            detail = "\n" + str(diagnostics())
        except Exception as exc:  # noqa: BLE001
            detail = f"\n<diagnostics failed: {type(exc).__name__}: {exc}>"
    raise WaitTimeout(
        f"bounded wait timed out after {timeout:.1f}s: {label}{detail}")


def fresh_env(root: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    """A child environment with fresh HOME/XDG/APPDATA/LOCALAPPDATA/TEMP."""
    home = root / "home"
    xdg_config = root / "xdg-config"
    xdg_state = root / "xdg-state"
    xdg_cache = root / "xdg-cache"
    appdata = root / "appdata"
    localappdata = root / "localappdata"
    temp = root / "temp"
    for directory in (home, xdg_config, xdg_state, xdg_cache,
                      appdata, localappdata, temp):
        directory.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_STATE_HOME": str(xdg_state),
        "XDG_CACHE_HOME": str(xdg_cache),
        "APPDATA": str(appdata),
        "LOCALAPPDATA": str(localappdata),
        "TEMP": str(temp),
        "TMP": str(temp),
        "TMPDIR": str(temp),
        "PEDACITO_CHECK_FOR_UPDATES": "false",
        "PEDACITO_AUTO_REFRESH_MODEL_CATALOG": "false",
    })
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def live_thread_names() -> set[str]:
    return {t.name for t in threading.enumerate() if t.is_alive()}


@contextmanager
def no_leaked_threads(label: str, *, allow: set[str] | None = None):
    """Fail if a test leaves a newly created live thread behind."""
    before = {t.ident for t in threading.enumerate() if t.is_alive()}
    try:
        yield
    finally:
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            leaked = [
                t for t in threading.enumerate()
                if t.is_alive() and t.ident not in before
                and (allow is None or t.name not in allow)
            ]
            if not leaked:
                break
            time.sleep(0.01)
        else:
            leaked = [
                t for t in threading.enumerate()
                if t.is_alive() and t.ident not in before
                and (allow is None or t.name not in allow)
            ]
        assert not leaked, (
            f"{label}: leaked threads "
            + ", ".join(f"{t.name!r}" for t in leaked))


def _process_socket_inodes() -> set[str]:
    inodes: set[str] = set()
    try:
        entries = list(Path("/proc/self/fd").iterdir())
    except OSError:
        return inodes
    for entry in entries:
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            inodes.add(target[len("socket:["):-1])
    return inodes


def tcp_listening_ports() -> set[int]:
    """Listening TCP ports held by THIS process (Linux /proc); empty elsewhere."""
    result: set[int] = set()
    inodes = _process_socket_inodes()
    if not inodes:
        return result
    for path in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 10 or parts[3] != "0A":  # TCP_LISTEN
                continue
            if parts[9] not in inodes:
                continue
            local = parts[1]
            if ":" in local:
                try:
                    result.add(int(local.rsplit(":", 1)[1], 16))
                except ValueError:
                    pass
    return result


@contextmanager
def stable_process_state(label: str):
    """Detect leaked imports, environment keys, threads and listening ports."""
    import sys
    env_before = dict(os.environ)
    modules_before = set(sys.modules)
    ports_before = tcp_listening_ports()
    with no_leaked_threads(label):
        try:
            yield
        finally:
            after_env = dict(os.environ)
            assert after_env == env_before, (
                f"{label}: environment leaked changes: "
                + ", ".join(sorted(set(after_env) ^ set(env_before))))
            leaked_modules = sorted(set(sys.modules) - modules_before)
            # Lazy product imports are normal; leaking test modules across a
            # boundary (or importing another test module mid-operation) is
            # order-dependent state and fails loudly.
            leaked_test_modules = [
                m for m in leaked_modules
                if m == "tests" or m.startswith("tests.")
                and not m.startswith("tests.helpers")
            ]
            assert not leaked_test_modules, (
                f"{label}: test modules imported mid-operation: "
                + ", ".join(leaked_test_modules))
            leaked_ports = tcp_listening_ports() - ports_before
            assert not leaked_ports, (
                f"{label}: listening ports leaked: {sorted(leaked_ports)}")
