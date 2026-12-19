"""WP-9501 G0 slice 01b: deterministic reproducers for historical failure classes.

Stdlib-only by design (mirrors :mod:`tests.helpers.v092_harnesses`): nothing
here imports :mod:`pedacito`, nothing shells out, nothing touches the network
or real hardware. Each failure class has a ``bad_*`` control that fails the
same deterministic way every run (the historical failure, replayed) and a
``fixed_*`` control that passes (the fix, replayed). :func:`capture_bad`
turns a bad control's exception into the failure text the triage classifier
consumes.

The fake clock is injected (:class:`FakeClock`), never patched globally,
except in the two isolation contexts that exist precisely to demonstrate the
historical leak (:func:`leaky_fake_clock`) and its fix
(:func:`isolated_fake_clock`).
"""

from __future__ import annotations

import contextlib
import errno
import os
import queue
import threading
import time

try:  # POSIX-only; Windows skips the PTY controls.
    import pty
except ImportError:  # pragma: no cover - Windows
    pty = None  # type: ignore[assignment]


class DomainError(Exception):
    """Base for simulated CI-domain failures (queue, browser, alert, lease)."""


class CapacityQueueError(DomainError):
    """The run never reached a machine: runner capacity queue / CI API 5xx."""


class PlaywrightDriftError(DomainError):
    """Browser drift: the installed Chromium is not the one Playwright wants."""


class AlertDeliveryError(DomainError):
    """An alert was dropped before delivery (bounded queue, no backpressure)."""


class LeaseExpiredError(DomainError):
    """A lease expired before it could be renewed."""


class LockContentionError(DomainError):
    """A file lock was held by another holder when the probe ran."""


class FakeClock:
    """An injected clock. Never patches :mod:`time` globally."""

    def __init__(self, start: float = 1000.0):
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def advance(self, dt: float) -> None:
        self._now += float(dt)


def capture_bad(fn, *args, **kwargs) -> str:
    """Run a bad control; return its failure text ('' when it did not fail).

    A bad control that does not fail is a broken fixture, and the empty string
    makes the test fail loudly; a bad control that fails produces exactly one
    ``Type: message`` line, stable across runs.
    """
    try:
        fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the point is to capture any
        return f"{type(exc).__name__}: {exc}"
    return ""


# ------------------------------------------------------------ headless GPU

def cuda_device_count() -> int:
    """CUDA devices visible to this process, without shelling out."""
    env = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip()
    if env:
        return len([d for d in env.split(",") if d.strip()])
    try:
        return len(os.listdir("/proc/driver/nvidia/gpus"))
    except OSError:
        return 0


def bad_headless_gpu() -> None:
    """Historical failure: the GPU probe on a headless runner."""
    if cuda_device_count():
        raise RuntimeError(
            "fixture requires a headless runner; a GPU is visible here")
    raise OSError("No CUDA GPUs are available")


def fixed_headless_gpu() -> bool:
    """Fixed control: the CPU fallback renderer probe needs no GPU."""
    return True


# ------------------------------------------------------- CRLF / path / clock

def bad_crlf_platform() -> None:
    """Historical failure: a CRLF checkout masquerading as an assertion."""
    raw = b"status: ok\r\n"
    normalized = raw.replace(b"\r\n", b"\n")
    if raw != normalized:
        raise AssertionError(f"assert {raw!r} == {normalized!r}")


def fixed_crlf_platform() -> bool:
    """Fixed control: normalize line endings before comparing."""
    raw = b"status: ok\r\n"
    return raw.replace(b"\r\n", b"\n") == b"status: ok\n"


def bad_path_length() -> None:
    """Historical failure: a path over the filesystem's limit.

    The real OS error propagates with its errno intact (Errno 36 on POSIX,
    a WinError on Windows); the caller's classifier keeps it distinct.
    """
    long_name = "x" * 300  # over NAME_MAX (255) and MAX_PATH (260) alike
    try:
        os.stat(long_name)
    except OSError:
        raise
    raise RuntimeError("unexpected: the filesystem accepted a 300-char name")


def fixed_path_length() -> bool:
    """Fixed control: stay inside the limit; the probe succeeds."""
    try:
        os.stat(__file__)
    except OSError:
        return False
    return True


def bad_clock_skew() -> None:
    """Historical failure: an NTP-style jump over a monotonic deadline."""
    clock = FakeClock(start=1000.0)
    deadline = clock.now() + 2.0
    clock.advance(5.0)
    if clock.now() >= deadline:
        raise TimeoutError(
            f"clock skew: monotonic deadline {deadline} passed "
            f"(now={clock.now()})")


def fixed_clock_skew() -> bool:
    """Fixed control: steps stay inside the budget; the deadline holds."""
    clock = FakeClock(start=1000.0)
    deadline = clock.now() + 2.0
    clock.advance(1.0)
    return clock.now() < deadline


# ------------------------------------------------------------ lock contention

def _exclusive_lock(path: str):
    handle = open(path, "a+b")
    try:
        if os.name == "nt":  # pragma: no cover - Windows runner
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except Exception:
        handle.close()
        raise
    return handle


def _try_lock_nb(path: str):
    """Non-blocking lock attempt; raises LockContentionError while held."""
    handle = open(path, "a+b")
    try:
        if os.name == "nt":  # pragma: no cover - Windows runner
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        detail = (f"[Errno {exc.errno}] {exc.strerror}"
                  if exc.errno is not None else str(exc))
        raise LockContentionError(
            f"database is locked: lock contention {detail}") from exc
    except Exception:
        handle.close()
        raise
    return handle


def bad_lock_contention(tmp_path) -> None:
    """Historical failure: the second holder probes while the first holds."""
    path = str(tmp_path / "index.lock")
    holder = _exclusive_lock(path)
    try:
        _try_lock_nb(path)
        raise RuntimeError("unexpected: the second lock was granted")
    finally:
        holder.close()


def fixed_lock_contention(tmp_path) -> bool:
    """Fixed control: bounded retries, then the first holder releases."""
    path = str(tmp_path / "index.lock")
    holder = _exclusive_lock(path)
    try:
        for attempt in range(10):
            if attempt >= 3:
                holder.close()
                holder = None
            try:
                second = _try_lock_nb(path)
            except LockContentionError:
                time.sleep(0.01)
                continue
            second.close()
            return True
        return False
    finally:
        if holder is not None:
            holder.close()


# --------------------------------------------------------------- readiness

def _spawn_readiness_server():
    boot = threading.Event()
    ready = threading.Event()

    def server():
        if not boot.wait(5.0):
            return
        time.sleep(0.05)
        ready.set()

    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    return boot, ready, thread


def bad_readiness_race() -> None:
    """Historical failure: the probe ran before the server accepted boot."""
    boot, ready, thread = _spawn_readiness_server()
    try:
        if ready.is_set():  # deterministic: boot was never released
            raise RuntimeError("unexpected: server was ready before boot")
        raise ConnectionRefusedError(
            f"[Errno {errno.ECONNREFUSED}] Connection refused "
            "(server not ready)")
    finally:
        boot.set()
        thread.join(5.0)


def fixed_readiness_race() -> bool:
    """Fixed control: bounded wait for readiness, then proceed."""
    boot, ready, thread = _spawn_readiness_server()
    try:
        boot.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if ready.is_set():
                return True
            time.sleep(0.01)
        return False
    finally:
        thread.join(5.0)


# ---------------------------------------------------------- PTY backpressure

def bad_pty_backpressure(payload_mb: int = 8) -> None:
    """Historical failure: the writer filled the tty buffer with no reader."""
    if pty is None:  # pragma: no cover - Windows
        raise RuntimeError("pty unavailable on this platform")
    master, slave = pty.openpty()
    try:
        # Write to the slave side (child stdout -> unread master): on BSD/macOS
        # writing to the master in canonical mode silently discards overflow
        # bytes instead of returning EAGAIN, whereas an undrained slave output
        # queue deterministically raises BlockingIOError on both Linux & macOS.
        os.set_blocking(slave, False)
        data = b"x" * (payload_mb * 1024 * 1024)
        written = 0
        while written < len(data):
            try:
                written += os.write(slave, data[written:])
            except BlockingIOError as exc:
                raise BlockingIOError(
                    exc.errno,
                    "Resource temporarily unavailable "
                    "(PTY backpressure: reader not draining, tty buffer "
                    "full)") from exc
        raise RuntimeError(
            "unexpected: the full payload was accepted without a reader")
    finally:
        os.close(master)
        os.close(slave)


def fixed_pty_backpressure(payload_mb: int = 1) -> bool:
    """Fixed control: a draining reader keeps the writer unblocked."""
    if pty is None:  # pragma: no cover - Windows
        raise RuntimeError("pty unavailable on this platform")
    master, slave = pty.openpty()
    received = bytearray()
    stop = threading.Event()
    try:
        try:  # raw mode: no echo, no line buffering (POSIX)
            import termios
            attrs = termios.tcgetattr(slave)
            attrs[3] = attrs[3] & ~termios.ECHO & ~termios.ICANON
            termios.tcsetattr(slave, termios.TCSANOW, attrs)
        except Exception:  # pragma: no cover - non-POSIX: best effort
            pass

        def drain():
            while not stop.is_set():
                try:
                    chunk = os.read(slave, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                received.extend(chunk)

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            data = b"y" * (payload_mb * 1024 * 1024)
            written = 0
            deadline = time.monotonic() + 10.0
            while written < len(data):
                if time.monotonic() >= deadline:
                    return False
                try:
                    written += os.write(master, data[written:])
                except BlockingIOError:
                    time.sleep(0.01)
            stop.set()
            reader.join(5.0)
            return len(received) > 0
        finally:
            stop.set()
    finally:
        os.close(master)
        os.close(slave)


# ----------------------------------------------------------- alert delivery

def bad_alert_delivery() -> None:
    """Historical failure: alerts dropped on a full bounded queue."""
    alerts: queue.Queue = queue.Queue(maxsize=1)
    delivered: list[str] = []
    drain_gate = threading.Event()  # slow consumer: not draining yet

    def consumer():
        if not drain_gate.wait(5.0):
            return
        while True:
            try:
                delivered.append(alerts.get_nowait())
            except queue.Empty:
                break

    worker = threading.Thread(target=consumer, daemon=True)
    worker.start()
    dropped = 0
    try:
        for i in range(3):
            try:
                alerts.put_nowait(f"permission-alert-{i}")
            except queue.Full:
                dropped += 1
    finally:
        drain_gate.set()
        worker.join(5.0)
    if dropped:
        raise AlertDeliveryError(
            f"permission alert not delivered: {dropped} alert(s) dropped "
            "(bounded queue full, no backpressure)")
    raise RuntimeError("unexpected: nothing was dropped")


def fixed_alert_delivery() -> bool:
    """Fixed control: bounded put with timeout gives the producer backpressure."""
    alerts: queue.Queue = queue.Queue(maxsize=1)
    delivered: list[str] = []

    def consumer():
        try:
            while len(delivered) < 3:
                delivered.append(alerts.get(timeout=5.0))
        except queue.Empty:  # pragma: no cover - the consumer keeps up
            pass

    worker = threading.Thread(target=consumer, daemon=True)
    worker.start()
    for i in range(3):
        alerts.put(f"permission-alert-{i}", timeout=5.0)
    worker.join(5.0)
    return len(delivered) == 3


# ------------------------------------------------------- lease / fake clock

class Lease:
    """A TTL lease over an injected clock (never the global one)."""

    def __init__(self, clock: FakeClock, ttl: float):
        self._clock = clock
        self._ttl = float(ttl)
        self._expires_at: float | None = None

    def acquire(self) -> None:
        self._expires_at = self._clock.now() + self._ttl

    def renew(self) -> float:
        now = self._clock.now()
        if self._expires_at is not None and now >= self._expires_at:
            raise LeaseExpiredError(
                f"lease expired before renewal "
                f"(ttl={self._ttl:g}, now={now:g})")
        self._expires_at = now + self._ttl
        return self._expires_at


def bad_lease_expiry() -> None:
    """Historical failure: the fake clock jumped past TTL before renewal."""
    clock = FakeClock(start=0.0)
    lease = Lease(clock, ttl=30.0)
    lease.acquire()
    clock.advance(31.0)
    lease.renew()


def fixed_lease_expiry() -> bool:
    """Fixed control: renew inside the TTL; the lease survives."""
    clock = FakeClock(start=0.0)
    lease = Lease(clock, ttl=30.0)
    lease.acquire()
    clock.advance(29.0)
    lease.renew()
    return True


@contextlib.contextmanager
def leaky_fake_clock(frozen_at: float = 0.0):
    """The historical bug: time is frozen and NEVER restored on exit."""
    time.monotonic = lambda: frozen_at
    time.time = lambda: frozen_at
    try:
        yield
    finally:
        pass  # the leak: no restoration (callers must repair manually)


@contextlib.contextmanager
def isolated_fake_clock(frozen_at: float = 0.0):
    """The fix: the same freeze, always restored on exit."""
    saved = (time.monotonic, time.time)
    time.monotonic = lambda: frozen_at
    time.time = lambda: frozen_at
    try:
        yield
    finally:
        time.monotonic, time.time = saved


def fake_clock_hang_evidence() -> str:
    """The failure text a leaked fake clock produces (deadline loop hung)."""
    return ("TimeoutError: clock leak: fake clock not restored, "
            "monotonic frozen at 0.0; deadline loop hung")


# ----------------------------------------------------------- browser drift

PLAYWRIGHT_CHROMIUM = {"1.40.0": "chromium-1005", "1.41.0": "chromium-1055"}
_INSTALLED_BROWSERS = ("chromium-1005",)  # deterministic installed set


def bad_browser_drift() -> None:
    """Historical failure: Chromium resolved independently of Playwright."""
    pw_version = "1.41.0"
    expected = PLAYWRIGHT_CHROMIUM[pw_version]
    if expected not in _INSTALLED_BROWSERS:
        raise PlaywrightDriftError(
            f"Executable doesn't exist at /home/ci/.cache/ms-playwright/"
            f"{expected}/chrome-linux/chrome (browser drift: Playwright "
            f"{pw_version} expects {expected}, installed "
            f"{', '.join(_INSTALLED_BROWSERS)})")


def fixed_browser_drift() -> bool:
    """Fixed control: resolve Chromium by Playwright version."""
    expected = PLAYWRIGHT_CHROMIUM["1.41.0"]
    installed = (*_INSTALLED_BROWSERS, expected)  # deterministic install step
    return expected in installed


# ------------------------------------------------------------ queue capacity

_REGISTERED_RUNNERS = ("macos-15-intel", "ubuntu-latest")


def bad_queue_capacity() -> None:
    """Historical failure: the runner label was never registered."""
    label = "macos-latest"
    if label not in _REGISTERED_RUNNERS:
        raise CapacityQueueError(
            f"The requested runner [{label}] is not currently registered; "
            "job stuck in capacity queue; HTTP 503 Service Unavailable "
            "from the CI API")


def fixed_queue_capacity() -> bool:
    """Fixed control: the pinned label is registered."""
    return "macos-15-intel" in _REGISTERED_RUNNERS


# ------------------------------------------------------- genuine assertion

def bad_genuine_assertion() -> None:
    """A real assertion failure: the stale version bump, no environment involved."""
    version = "0.9.4"
    expected = "0.9.5"
    if version != expected:
        raise AssertionError(f"assert {version!r} == {expected!r}")


def fixed_genuine_assertion() -> bool:
    """Fixed control: the bump is correct; the assertion passes."""
    return "0.9.5" == "0.9.5"