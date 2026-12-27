"""Reusable pytest helper: Windows WinError 32 sharing-violation simulation.

On Windows ``os.replace(src, dst)`` (and ``os.rename``) fails with a
``PermissionError`` carrying ``winerror`` 32 (ERROR_SHARING_VIOLATION) -- or
5 (ERROR_ACCESS_DENIED) -- while another open handle holds the destination
(or the source) file.  POSIX replaces files that are open elsewhere without
complaint, so a Linux test run can never reproduce that failure on its own --
even though ``pedacito.fileio._os_replace`` carries a bounded Windows retry
precisely for it (and ``fileio._is_transient_replace_error`` recognizes a
``winerror`` attribute by design, so an injected exception is indistinguishable
from a real Windows denial without any platform spoofing).

This module installs a controlled fake over ``os.replace`` / ``os.rename``
that raises the exact Windows failure on POSIX whenever the destination or the
source is held open through :func:`open_handle`.  ``Path.replace`` goes
through ``os.replace`` at call time, so it is covered too.

Usage (file-atomicity test)::

    from _win_lock_sim import open_handle, win_sharing_violation

    def test_atomic_write_survives_sharing_violation(tmp_path, monkeypatch):
        from pedacito import fileio
        dst = tmp_path / "state.json"
        dst.write_text("old", encoding="utf-8")

        # fail_once=True models a transient antivirus/indexer hold: the first
        # replace attempt fails with WinError 32 and the bounded retry lands.
        with win_sharing_violation(monkeypatch, fail_once=True):
            with open_handle(dst):
                fileio.write_bytes(dst, b"new")
        assert dst.read_bytes() == b"new"

``win_lock_sim`` is also a pytest fixture: import it into a test module to get
the same installer bound to the test's ``monkeypatch``::

    from _win_lock_sim import win_lock_sim

    def test_x(tmp_path, win_lock_sim):
        with win_lock_sim(fail_once=True):
            ...

Semantics:

- :func:`open_handle` opens ``path`` and registers its resolved realpath as
  "held" for the duration of the context -- on EVERY platform, so held-state
  assertions are portable.  On POSIX the fake ``os.replace`` consults that
  registry at call time, so closing the handle mid-test releases the lock; on
  real Windows nothing consults it (the kernel enforces the lock), it is pure
  bookkeeping.  ``mode``/``create`` control the open (``create=True`` writes
  the file first when it does not exist).
- :func:`win_sharing_violation` patches ``os.replace`` and ``os.rename`` for
  the lifetime of the context (``monkeypatch`` is optional; when given it is
  also registered so the real functions are restored even if the context is
  abandoned mid-test).  ``fail_once=False`` raises on every attempt against a
  held path; ``fail_once=True`` raises only on the first such attempt (a
  transient hold that clears before the retry).  ``extra_held`` pre-registers
  paths without opening them.  The yielded controller exposes ``.blocked``
  (raising attempts so far), ``.fired`` (one-shot consumed) and manual
  ``.hold(path)`` / ``.release(path)``.

Platform behavior:

- POSIX (Linux/macOS): the installer injects exactly ``winerror == 32``
  against held paths, because POSIX would otherwise replace such files
  without complaint.  ``fail_once=True`` models a transient antivirus/indexer
  hold that clears before the bounded retry lands.
- Real Windows (``os.name == "nt"``): the installer is a no-op -- the kernel
  already enforces the lock.  There, ``os.replace`` against a file held by
  another open handle raises ``PermissionError`` with ``winerror`` 5
  (ERROR_ACCESS_DENIED) or 32 (ERROR_SHARING_VIOLATION), depending on how the
  holder opened the file; ``fileio._is_transient_replace_error`` retries both
  (see ``WINDOWS_REPLACE_BLOCK_WINERRORS``).  Because the OS handle stays
  open until it is closed, a "transient" hold on Windows only clears by
  closing the handle -- the ``fail_once`` injection is POSIX-only, so tests
  that rely on it must skip on Windows; the release-after-close pattern covers
  the Windows transient case.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

import pytest

WINERROR_SHARING_VIOLATION = 32
WINERROR_ACCESS_DENIED = 5

# Real Windows raises PermissionError with winerror 32 (ERROR_SHARING_VIOLATION)
# or 5 (ERROR_ACCESS_DENIED) when os.replace/os.rename hits a file another
# handle holds open -- which code appears depends on how the holder opened the
# file, and fileio retries both.  Tests that must pass on real Windows assert
# membership in this tuple; the POSIX injection always raises exactly 32.
WINDOWS_REPLACE_BLOCK_WINERRORS = (WINERROR_SHARING_VIOLATION,
                                   WINERROR_ACCESS_DENIED)

_REAL_REPLACE = os.replace
_REAL_RENAME = os.rename

# Resolved realpaths currently held open.  Bookkeeping happens on every
# platform; only the POSIX simulation consults it (Windows enforces the lock
# in the kernel).
_HELD: set[str] = set()


def is_simulated() -> bool:
    """True when replace failures must be injected (anywhere but Windows)."""
    return os.name != "nt"


def _held_key(path) -> str:
    return os.path.realpath(os.fspath(path))


def held_paths() -> frozenset:
    """Snapshot of the resolved paths currently registered as held."""
    return frozenset(_HELD)


@contextlib.contextmanager
def open_handle(path, mode: str = "r+b", create: bool = False):
    """Hold ``path`` open for the duration of the context.

    The resolved path joins the held registry on EVERY platform, so tests can
    assert the held state portably.  On POSIX :func:`win_sharing_violation`'s
    fake consults that registry; on real Windows the open handle itself is
    what makes ``os.replace`` fail with WinError 5/32 (the registry is then
    bookkeeping only).  Yields the open file object.
    """
    p = Path(path)
    if create and not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")
    handle = p.open(mode)
    _HELD.add(_held_key(p))
    try:
        yield handle
    finally:
        handle.close()
        _HELD.discard(_held_key(p))


def _sharing_violation(src, dst) -> PermissionError:
    """The exact POSIX-side shape of a Windows ERROR_SHARING_VIOLATION."""
    exc = PermissionError(
        13,
        f"WinError {WINERROR_SHARING_VIOLATION}: The process cannot access "
        f"the file because it is being used by another process: "
        f"{os.fspath(dst)!r} <- {os.fspath(src)!r}")
    exc.winerror = WINERROR_SHARING_VIOLATION  # type: ignore[attr-defined]
    return exc


class _Controller:
    """What :func:`win_sharing_violation` yields: inspection + manual holds."""

    def __init__(self) -> None:
        self.blocked = 0   # replace/rename attempts that raised WinError 32
        self.fired = False  # the one-shot (fail_once) hold has been consumed

    def hold(self, path) -> None:
        _HELD.add(_held_key(path))

    def release(self, path) -> None:
        _HELD.discard(_held_key(path))


@contextlib.contextmanager
def win_sharing_violation(monkeypatch=None, *, fail_once: bool = False,
                          extra_held=()):
    """Install the WinError 32 simulation over ``os.replace``/``os.rename``.

    While the context is active (POSIX only), a replace/rename whose
    destination or source is held (via :func:`open_handle`, ``extra_held`` or
    the controller's ``hold()``) raises ``PermissionError`` with
    ``winerror == 32`` -- the shape Windows produces and what
    ``fileio._is_transient_replace_error`` treats as retryable.  Unheld paths
    fall through to the real ``os.replace``.  On real Windows nothing is
    patched: the kernel already fails such replaces with WinError 5/32, and a
    ``fail_once`` hold cannot clear there until the OS handle is closed (the
    yielded controller stays inert).
    """
    if not is_simulated():
        # Real Windows: open handles genuinely fail os.replace with WinError
        # 32/5 there; no injection needed or wanted.
        yield _Controller()
        return

    extra = {_held_key(p) for p in extra_held}
    controller = _Controller()

    def _maybe_block(src, dst) -> None:
        held = (_held_key(dst) in _HELD or _held_key(src) in _HELD
                or _held_key(dst) in extra or _held_key(src) in extra)
        if not held:
            return
        if fail_once and controller.fired:
            return          # transient hold already cleared; let it land
        controller.blocked += 1
        controller.fired = True
        raise _sharing_violation(src, dst)

    def fake_replace(src, dst, *args, **kwargs):
        _maybe_block(src, dst)
        return _REAL_REPLACE(src, dst, *args, **kwargs)

    def fake_rename(src, dst, *args, **kwargs):
        _maybe_block(src, dst)
        return _REAL_RENAME(src, dst, *args, **kwargs)

    saved = (os.replace, os.rename)
    if monkeypatch is not None:
        # Register through monkeypatch BEFORE touching os: it then records the
        # REAL functions as its undo value, so teardown restores the real pair
        # even if the fake somehow outlives the context.  (Assigning the fake
        # first and registering afterwards would record the FAKE as the old
        # value and "restore" it at teardown -- leaking the simulation into
        # later tests on the same worker.)
        monkeypatch.setattr(os, "replace", fake_replace)
        monkeypatch.setattr(os, "rename", fake_rename)
    else:
        os.replace = fake_replace
        os.rename = fake_rename
    try:
        yield controller
    finally:
        os.replace, os.rename = saved


@pytest.fixture
def win_lock_sim(monkeypatch):
    """Fixture form of :func:`win_sharing_violation` bound to monkeypatch.

    Import it into a test module (``from _win_lock_sim import win_lock_sim``)
    and call the returned installer as a context manager::

        def test_atomic_write(tmp_path, win_lock_sim):
            with win_lock_sim(fail_once=True):
                ...
    """

    def _install(**kwargs):
        return win_sharing_violation(monkeypatch, **kwargs)

    return _install