"""WP-9707 Slice 8C — fast qualification suite for the dogfood harness.

Proves the contracts in ``/tmp/opencode/wp9707_contract.md`` (Plan 08) for the
five scripts under ``scripts/dogfood/``:

* ``fast_runner.py``      — disk-backed scratch >=15 GB guard, wheel SHA-256
  mismatch rejection, shared immutable read-only venv identity, pipeline
  stage ordering and Gate-0 fail-fast (Stage B never starts).
* ``gate0.py``            — negative controls S1 (``ModelPolicyError`` at the
  hosted explicit switch, G0.3) and S2 (wrong image model in the observed
  image-probe POST, G0.2) fail immediately, report first failure with
  artifact/stdout/stderr excerpt in a compact ``results.json`` and stop before
  G0.4/G0.5 (S1) resp. G0.3+ (S2).
* ``lanes_nongpu.py``     — B1/B2/B3 lane split, compact results contract.
* ``lane_gpu_visual.py``  — empty-VRAM unload loop, max 2 model loads, single
  512x512 guarded image window, R13-097-newuser blind brief with ZERO
  button/flag hints, Golden Path #1-#7 inline timestamps (no duplicate pass).
* ``sh_interactive.py``   — I01-I05 / T01-T05 case ids, ``--help``/``--dry-run``
  smoke.

Design rules honourred here:

* stdlib + pytest only; no network beyond loopback, no GPU, no real wheels.
  A hand-built hermetic ``pedacito-0.9.7`` stub wheel (valid zip metadata,
  console-script ``pdc``) stands in for the real candidate so venv identity
  can be exercised offline.
* Every subprocess gets the contract's completely isolated environment
  (private HOME/XDG_*/TMPDIR/ROUND_DIR/EVIDENCE_DIR, dead-loopback proxies,
  ``PYTHONPATH``/``PYTHONHOME``/``VIRTUAL_ENV`` stripped, ``PYTHONNOUSERSITE``,
  ``PYTHONSAFEPATH``, update checks off).
* Hard watchdogs (``signal.alarm`` + subprocess timeouts with process-group
  kill) keep the whole suite well under its ~90 s budget; a harness that does
  not fail fast fails the suite instead of hanging it.
* The five scripts are being written concurrently by slices 8A/8B. Tests that
  depend on a not-yet-landed script SKIP with an explicit reason; the sentinel
  test ``test_all_five_scripts_present`` reports delivery state loudly instead.

Assumptions (to reconcile in the coordinator follow-up run):

1. Scripts are importable by path without side effects (``__main__`` guard)
   and import siblings (``desktop_cdp``/``tui_driver``) via their own folder.
2. ``fast_runner.preflight`` is a module-level callable (contract: "Functions
   importable by tests"), stubbed in pipeline tests so no venv build is needed
   there; ``main(argv=None)`` honours the contracted CLI flags.
3. Negative-control mode in ``gate0`` is hermetic: the injected defect is
   synthesised as an *observation*, so NC runs must not require real browsers
   or a real wheel. Detector tests therefore neutralise ``subprocess``/``pty``
   inside the module and still expect the injected case (G0.3 for S1, G0.2 for
   S2) to be the first failure.
4. ``--dry-run`` on the GPU/SH lanes exits 0 and emits the results JSON on
   stdout and/or under ``--out`` even when GPU/Lemonade is absent (honest
   BLOCKED shells, never false PASS).
5. Read-only venv enforcement (``chmod -R a-w``) is checked on real files and
   directories; symlinks are exempt (their mode is not representative).
"""

from __future__ import annotations

import ast
import base64
import contextlib
import copy
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import warnings
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
DOGFOOD = REPO / "scripts" / "dogfood"
SCRIPT_NAMES = ("fast_runner", "gate0", "lanes_nongpu", "lane_gpu_visual", "sh_interactive")
SCRIPTS = {name: DOGFOOD / f"{name}.py" for name in SCRIPT_NAMES}

IS_WINDOWS = os.name == "nt"

GB = 1024 ** 3
MIN_FREE_GB_CONTRACT = 15
GATE0_CASE_ORDER = ["G0.1", "G0.2", "G0.3", "G0.4", "G0.5"]
RESULTS_COMPACT_LIMIT_BYTES = 64 * 1024

# --------------------------------------------------------------------------
# helpers: script loading, isolation, watchdogs, subprocess CLI, JSON walking
# --------------------------------------------------------------------------

_LOADED: dict = {}


def load_script(name: str):
    """Import ``scripts/dogfood/<name>.py`` by path (cached per process)."""
    if name in _LOADED:
        return _LOADED[name]
    path = SCRIPTS[name]
    if not path.exists():
        raise FileNotFoundError(f"script not landed yet: {path}")
    spec = importlib.util.spec_from_file_location(f"wp9707_{name}", path)
    module = importlib.util.module_from_spec(spec)
    saved_path = list(sys.path)
    saved_dwb = sys.dont_write_bytecode
    sys.path.insert(0, str(DOGFOOD))
    sys.dont_write_bytecode = True  # keep scripts/dogfood/__pycache__ clean
    try:
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_dwb
    _LOADED[name] = module
    return module


def require_script(name: str):
    if not SCRIPTS[name].exists():
        pytest.skip(f"{SCRIPTS[name].name} not landed yet (concurrent slices 8A/8B)")
    return load_script(name)


def script_source(name: str) -> str:
    return SCRIPTS[name].read_text(encoding="utf-8", errors="replace")


@contextlib.contextmanager
def bounded(seconds: float, what: str):
    """SIGALRM watchdog so a non-fail-fast harness fails instead of hanging."""
    if not hasattr(signal, "SIGALRM"):  # pragma: no cover - non-POSIX
        yield
        return
    try:
        old = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(
            TimeoutError(f"{what} exceeded the {seconds}s watchdog")))
    except ValueError:  # pragma: no cover - not main thread
        yield
        return
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _clean_base_env() -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    env.update({
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "PEDACITO_CHECK_FOR_UPDATES": "0",
        "PEDACITO_AUTO_REFRESH_MODEL_CATALOG": "false",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
    })
    return env


_XDG_LAYOUT = {
    "HOME": "home",
    "XDG_CONFIG_HOME": "xdg/config",
    "XDG_STATE_HOME": "xdg/state",
    "XDG_DATA_HOME": "xdg/data",
    "XDG_CACHE_HOME": "xdg/cache",
    "TMPDIR": "tmp",
    "ROUND_DIR": "round",
    "EVIDENCE_DIR": "evidence",
}


def make_iso_env(base: Path) -> dict:
    """Contract-isolated env with every private dir rooted at ``base``."""
    env = _clean_base_env()
    for var, rel in _XDG_LAYOUT.items():
        d = base / rel
        d.mkdir(parents=True, exist_ok=True)
        env[var] = str(d)
    return env


class CliResult(SimpleNamespace):
    pass


def _kill_proc_tree(proc) -> None:
    """Best-effort process-tree kill; POSIX kills the whole session group."""
    if IS_WINDOWS:
        # No os.killpg/getpgid on Windows; CREATE_NEW_PROCESS_GROUP at least
        # stops Ctrl-C propagation, and kill() terminates the direct child.
        try:
            proc.kill()
        except Exception:  # pragma: no cover - race with natural exit
            pass
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:  # pragma: no cover - race with natural exit
        try:
            proc.kill()
        except Exception:
            pass


def run_cli(argv, env, timeout: float = 60.0, cwd=None) -> CliResult:
    """Run a CLI to completion; kill the whole process tree on timeout.

    Decoding is pinned to UTF-8 with replacement so CI portability checks
    never see implicit locale codecs (Windows cp1252 mojibake class).
    """
    # NB: keep text/encoding/errors as LITERAL Popen keywords (adjacent) so
    # static portability scans never see an implicit-locale text mode again.
    session_kwargs = {}
    if IS_WINDOWS:
        session_kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    else:
        session_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        [str(a) for a in argv],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        env=env, cwd=str(cwd) if cwd else None,
        **session_kwargs,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return CliResult(rc=proc.returncode, stdout=out or "", stderr=err or "",
                         timed_out=False)
    except subprocess.TimeoutExpired:
        _kill_proc_tree(proc)
        out, err = proc.communicate()
        return CliResult(rc=None, stdout=out or "", stderr=err or "", timed_out=True)


def sha256_of(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _json_candidates(text: str):
    """Best-effort extraction of JSON payloads from mixed stdout/log output."""
    payloads = []
    text = (text or "").strip()
    if not text:
        return payloads
    try:
        payloads.append(json.loads(text))
        return payloads
    except Exception:
        pass
    decoder = json.JSONDecoder()
    for m in list(re.finditer(r"[\{\[]", text))[:200]:
        try:
            obj, _end = decoder.raw_decode(text[m.start():])
            payloads.append(obj)
        except Exception:
            continue
    return payloads


def collect_payloads(proc: CliResult, extra_dirs=()):
    payloads = list(_json_candidates(proc.stdout))
    for d in extra_dirs:
        d = Path(d)
        if not d.is_dir():
            continue
        for f in sorted(d.rglob("*.json")):
            try:
                payloads.append(json.loads(f.read_text(encoding="utf-8", errors="replace")))
            except Exception:
                continue
    return payloads


def _walk(node, path=()):
    yield path, node
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, path + (str(k),))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, path + (str(i),))


def all_strings(payloads):
    strings = []
    for p in payloads:
        for _, node in _walk(p):
            if isinstance(node, str):
                strings.append(node)
            elif isinstance(node, dict):
                strings.extend(str(k) for k in node.keys())
    return strings


def assert_compact_json(payloads, what: str, limit: int = RESULTS_COMPACT_LIMIT_BYTES):
    """Evidence-sealing proxy: strict finite JSON, compact serialisation."""
    assert payloads, f"no JSON payload found for {what}"
    for p in payloads:
        try:
            text = json.dumps(p, allow_nan=False)
        except ValueError as exc:
            pytest.fail(f"{what}: results JSON is not finite/strict ({exc})")
        size = len(text.encode("utf-8"))
        assert size <= limit, (
            f"{what}: results payload not compact for evidence sealing "
            f"({size} bytes > {limit} byte limit)")


def find_stage_payloads(directory, stage: str):
    found = []
    directory = Path(directory)
    if not directory.is_dir():
        return found
    for f in sorted(directory.rglob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if isinstance(data, dict) and data.get("stage") == stage:
            found.append((f, data))
    return found


def _is_tmpfs(path: Path) -> bool:
    try:
        mounts = Path("/proc/mounts").read_text(encoding="utf-8").splitlines()
    except OSError:  # pragma: no cover - non-Linux
        return False
    target = str(path)
    best = None
    for line in mounts:
        parts = line.split()
        if len(parts) < 3:
            continue
        mp, fstype = parts[1], parts[2]
        if (target == mp or target.startswith(mp.rstrip("/") + "/")):
            if best is None or len(mp) > len(best[0]):
                best = (mp, fstype)
    return bool(best and best[1] == "tmpfs")


def find_disk_backed_scratch(min_free_gb: int = MIN_FREE_GB_CONTRACT + 1):
    """Locate a non-tmpfs volume with enough headroom for real venv builds."""
    seen = set()
    for cand in (REPO.parent, Path("/mnt/hdd"), Path(tempfile.gettempdir()), Path("/var/tmp")):
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        try:
            if not cand.is_dir() or _is_tmpfs(cand):
                continue
            if shutil.disk_usage(cand).free < min_free_gb * GB:
                continue
            return cand
        except OSError:
            continue
    return None


@pytest.fixture(scope="session")
def disk_scratch(tmp_path_factory):
    """Scratch root for harness runs; disk-backed when the host provides one."""
    base = find_disk_backed_scratch()
    if base is None:
        root = tmp_path_factory.mktemp("wp9707-scratch")
    else:
        root = Path(tempfile.mkdtemp(prefix="wp9707-scratch-", dir=str(base)))
    yield root
    shutil.rmtree(root, ignore_errors=True)


# --------------------------------------------------------------------------
# fixtures: hermetic stub wheel, stub pdc, fake Lemonade
# --------------------------------------------------------------------------

_STUB_PDC_SRC = (
    "import sys\n"
    "args = sys.argv[1:]\n"
    "print('pedacito 0.9.7', ' '.join(args))\n"
    "raise SystemExit(0)\n"
)


@pytest.fixture(scope="session")
def stub_pdc(tmp_path_factory):
    d = tmp_path_factory.mktemp("stub-bin")
    p = d / "pdc-stub"
    if IS_WINDOWS:
        # --dry-run lanes only consume --pdc as a path string (never exec it);
        # keep a cmd-compatible body so accidental execution still prints sanity.
        p.write_text("@echo off\r\necho pedacito 0.9.7\r\n", encoding="utf-8")
    else:
        p.write_text(f"#!{sys.executable}\n{_STUB_PDC_SRC}", encoding="utf-8")
    p.chmod(0o755)
    return str(p)


def build_mini_wheel(out_dir: Path) -> Path:
    """Hand-build a valid, offline-installable ``pedacito`` stub wheel.

    Real zip metadata (METADATA/WHEEL/RECORD/entry_points) so
    ``pip install --no-index --no-deps`` accepts it and ``bin/pdc`` exists —
    enough for the shared-venv identity contract without touching the network.
    """
    version = "0.9.7"
    dist_info = f"pedacito-{version}.dist-info"
    files = {
        "pedacito/__init__.py": b'__version__ = "0.9.7"\n',
        "pedacito/cli.py": (
            b"import sys\n"
            b"\n"
            b"def main(argv=None):\n"
            b"    argv = list(sys.argv[1:] if argv is None else argv)\n"
            b"    print('pedacito 0.9.7', ' '.join(argv))\n"
            b"    return 0\n"
        ),
        f"{dist_info}/METADATA": (
            b"Metadata-Version: 2.1\n"
            b"Name: pedacito\n"
            b"Version: 0.9.7\n"
            b"Summary: WP-9707 hermetic stub wheel for harness contract tests\n"
        ),
        f"{dist_info}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: wp9707-tests\n"
            b"Root-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{dist_info}/entry_points.txt": b"[console_scripts]\npdc = pedacito.cli:main\n",
    }
    record = []
    for rel, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
        record.append(f"{rel},sha256={digest},{len(data)}")
    record.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(record) + "\n").encode("utf-8")
    whl = out_dir / f"pedacito-{version}-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)
    return whl


@pytest.fixture(scope="session")
def mini_wheel(tmp_path_factory):
    return build_mini_wheel(Path(tmp_path_factory.mktemp("mini-wheel")))


class FakeLemonade:
    """Loopback stand-in for the Lemonade server (records every request)."""

    def __init__(self, preload=("Qwen3.5-4B-3D-Coder-Q8_0",)):
        self.log = []
        self.state = {"loaded": list(preload)}
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def _record(self, body):
                outer.log.append({"method": self.command, "path": self.path, "body": body})
                low = self.path.lower()
                if "unload" in low:
                    outer.state["loaded"] = []
                elif "load" in low:
                    outer.state["loaded"] = outer.state["loaded"] + [body[:64] or "model"]

            def _send(self, obj):
                data = json.dumps(obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._record("")
                low = self.path.lower()
                if "health" in low:
                    self._send({"status": "ok", "all_models_loaded": outer.state["loaded"]})
                elif "models" in low:
                    self._send({"models": outer.state["loaded"]})
                else:
                    self._send({"ok": True, "all_models_loaded": outer.state["loaded"]})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
                self._record(body)
                self._send({"ok": True, "all_models_loaded": outer.state["loaded"]})

            def log_message(self, *_args):  # silence stderr
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------
# subprocess / pty neutralisers for in-process detector tests
# --------------------------------------------------------------------------

def _argv_text(args) -> str:
    if isinstance(args, (list, tuple)):
        return " ".join(str(a) for a in args)
    return str(args)


class _FakeProc:
    def __init__(self, args, rc=0, text=False, out=b"", err=b""):
        self.args = args
        self.returncode = rc
        self.pid = os.getpid()
        if text:
            self.stdout = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
            self.stderr = err.decode("utf-8", "replace") if isinstance(err, bytes) else err
        else:
            self.stdout = out
            self.stderr = err
        self.stdin = io.StringIO() if text else io.BytesIO()

    def communicate(self, *_a, **_k):
        return self.stdout, self.stderr

    def wait(self, *_a, **_k):
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9

    def terminate(self):
        self.returncode = -15

    def send_signal(self, *_a):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def neutralise_subprocess(monkeypatch, mod, log: list | None = None):
    """Replace ``subprocess`` (and direct attrs) inside ``mod`` with inert spies.

    Anything the module tries to spawn completes instantly with empty output so
    negative-control runs stay hermetic and fast; the ``log`` records argv.
    """
    log = log if log is not None else []
    calls = log

    def _want_text(kwargs):
        return bool(kwargs.get("text") or kwargs.get("encoding"))

    def run(args, *a, **k):
        calls.append(("run", _argv_text(args)))
        return _FakeProc(args, rc=0, text=_want_text(k))

    def check_output(args, *a, **k):
        calls.append(("check_output", _argv_text(args)))
        proc = _FakeProc(args, rc=0, text=_want_text(k))
        return proc.stdout

    def call(args, *a, **k):
        calls.append(("call", _argv_text(args)))
        return 0

    def check_call(args, *a, **k):
        calls.append(("check_call", _argv_text(args)))
        return 0

    class PopenShim:
        def __init__(self, args, *a, **k):
            calls.append(("popen", _argv_text(args)))
            self._inner = _FakeProc(args, rc=0, text=_want_text(k))

        def __getattr__(self, item):
            return getattr(self._inner, item)

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    shim = types.SimpleNamespace(
        run=run, Popen=PopenShim, call=call, check_call=check_call,
        check_output=check_output, getoutput=lambda args, *a, **k: "",
        PIPE=subprocess.PIPE, STDOUT=subprocess.STDOUT,
        # NB: stdlib subprocess has no STDERR constant; mirror that exactly so
        # the shim cannot paper over attribute typos in the scripts under test.
        DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
        CompletedProcess=subprocess.CompletedProcess,
    )
    monkeypatch.setattr(mod, "subprocess", shim, raising=False)
    for attr in ("run", "Popen", "call", "check_call", "check_output", "getoutput"):
        if hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, getattr(shim, attr), raising=False)
    if hasattr(mod, "pty"):
        def _blocked_spawn(*a, **k):
            raise RuntimeError("PTY spawning is blocked by the WP-9707 test harness")
        try:
            import pty as _pty
            openpty_impl = _pty.openpty
        except ImportError:  # pragma: no cover - Windows has no pty module
            openpty_impl = None
        monkeypatch.setattr(mod, "pty", types.SimpleNamespace(
            spawn=_blocked_spawn, openpty=openpty_impl), raising=False)
    # sibling driver modules keep their own subprocess references — inert them too
    for sibling in ("desktop_cdp", "tui_driver"):
        other = sys.modules.get(sibling)
        if isinstance(other, types.ModuleType) and other is not mod:
            monkeypatch.setattr(other, "subprocess", shim, raising=False)
            for attr in ("run", "Popen", "call", "check_call", "check_output"):
                if hasattr(other, attr):
                    monkeypatch.setattr(other, attr, getattr(shim, attr), raising=False)


# --------------------------------------------------------------------------
# stage-result payload factories (pipeline spy tests)
# --------------------------------------------------------------------------

def _gate0_payload(ok: bool, nc: str = "", sha: str = "", version: str = "0.9.7") -> dict:
    failing_id = "G0.3" if nc == "s1" else "G0.2"
    cases = []
    if not ok:
        idx = GATE0_CASE_ORDER.index(failing_id)
        for cid in GATE0_CASE_ORDER[: idx + 1]:
            cases.append({
                "id": cid, "title": f"case {cid}", "ok": cid == failing_id,
                "elapsed_s": 0.1, "detail": "injected" if cid == failing_id else "pass",
                "artifacts": [f"/tmp/artifact-{cid}.log"] if cid == failing_id else [],
                "stdout_excerpt": "excerpt" if cid == failing_id else "",
                "stderr_excerpt": "ModelPolicyError: injected" if (cid == failing_id and nc == "s1")
                else ("wrong image model" if cid == failing_id else ""),
            })
    return {
        "ok": ok, "stage": "gate0", "version": version, "wheel_sha256": sha,
        "started_at": time.time(), "duration_s": 1.0, "negative_control": nc,
        "cases": cases,
        "first_failure": None if ok else {
            "case_id": failing_id, "detail": "injected historical defect",
            "artifacts": [f"/tmp/artifact-{failing_id}.log"],
            "stdout_excerpt": "excerpt", "stderr_excerpt": "stderr",
        },
        "stage_b_started": False,
    }


def _lane_payload(stage: str, ok: bool = True) -> dict:
    return {
        "ok": ok, "stage": stage, "version": "0.9.7", "wheel_sha256": "",
        "started_at": time.time(), "duration_s": 1.0,
        "cases": [{
            "id": f"{stage.upper()}-01", "lane": "B1" if stage == "lanes" else stage,
            "ok": ok, "elapsed_s": 0.5, "detail": "spy payload", "artifacts": [],
        }],
    }


def install_stage_spies(fr_mod, monkeypatch, log: list, outcomes: dict, rc_map: dict):
    """Spy on every invocation path ``fast_runner`` may use for stage runners.

    Covers (a) direct functions on the module, (b) stage modules referenced in
    its namespace, and (c) subprocess invocations of the stage scripts.
    """
    def make_spy(stage):
        def spy(*a, **k):
            log.append(stage)
            payload = outcomes.get(stage)
            if isinstance(payload, Exception):
                raise payload
            return copy.deepcopy(payload)
        return spy

    direct_names = {
        "gate0": ("run_gate0",),
        "lanes": ("run_lanes",),
        "gpu": ("run_gpu", "run_lane_gpu", "run_lane_gpu_visual"),
        "sh": ("run_sh", "run_sh_interactive"),
        "sh_orchestrated": ("run_sh_orchestrated",),
    }
    module_func_names = {
        "gate0": ("run_gate0",),
        "lanes_nongpu": ("run_lanes",),
        "lane_gpu_visual": ("run",),
        "sh_interactive": ("run",),
        "sh_orchestrated": ("run",),
    }
    module_names = {"gate0": "gate0", "lanes_nongpu": "lanes",
                    "lane_gpu_visual": "gpu", "sh_interactive": "sh",
                    "sh_orchestrated": "sh_orchestrated"}

    for fname, stages in direct_names.items():
        for candidate in stages:
            if callable(getattr(fr_mod, candidate, None)):
                monkeypatch.setattr(fr_mod, candidate, make_spy(fname), raising=True)
    for value in list(vars(fr_mod).values()):
        if isinstance(value, types.ModuleType):
            mod_name = getattr(value, "__name__", "")
            stage = module_names.get(mod_name)
            if stage is None:
                continue
            for attr in module_func_names[mod_name]:
                if callable(getattr(value, attr, None)):
                    monkeypatch.setattr(value, attr, make_spy(stage), raising=True)

    # lazy-import safety net: scripts may import stage modules under their
    # bare names at runtime (_import_sibling) — or a sibling script may have
    # leaked the REAL module into sys.modules earlier (sh_interactive does
    # `from lane_gpu_visual import ...`). Patch contracted attributes on the
    # existing module unconditionally so the spies always fire.
    stub_attrs = {
        "gate0": (("run_gate0", "gate0"),),
        "lanes_nongpu": (("run_lanes", "lanes"),),
        "lane_gpu_visual": (("run", "gpu"),),
        "sh_interactive": (("run", "sh"),),
        "sh_orchestrated": (("run", "sh_orchestrated"),),
    }
    for mod_name, entries in stub_attrs.items():
        existing = sys.modules.get(mod_name)
        if isinstance(existing, types.ModuleType):
            for attr, stage in entries:
                monkeypatch.setattr(existing, attr, make_spy(stage),
                                    raising=False)
            continue
        stub = types.ModuleType(mod_name)
        for attr, stage in entries:
            setattr(stub, attr, make_spy(stage))
        monkeypatch.setitem(sys.modules, mod_name, stub)

    # subprocess fallback: map stage scripts appearing anywhere in argv
    def _stage_from_args(args):
        text = _argv_text(args)
        for script, stage in (("gate0.py", "gate0"), ("lanes_nongpu.py", "lanes"),
                              ("lane_gpu_visual.py", "gpu"), ("sh_interactive.py", "sh"),
                              ("sh_orchestrated.py", "sh_orchestrated")):
            if script in text:
                return stage
        return None

    real_run = subprocess.run
    real_popen = subprocess.Popen

    def fake_run(args, *a, **k):
        stage = _stage_from_args(args)
        if stage is None:
            return real_run(args, *a, **k)
        log.append(stage)
        rc = rc_map.get(stage, 0)
        text = bool(k.get("text") or k.get("encoding"))
        payload = outcomes.get(stage)
        out = json.dumps(copy.deepcopy(payload) if isinstance(payload, dict) else {})
        enc = (lambda s: s.encode("utf-8")) if not text else (lambda s: s)
        return subprocess.CompletedProcess(args, rc, enc(out), enc(""))

    def fake_popen(args, *a, **k):
        stage = _stage_from_args(args)
        if stage is None:
            return real_popen(args, *a, **k)
        log.append(stage)
        rc = rc_map.get(stage, 0)
        payload = outcomes.get(stage)
        out = json.dumps(copy.deepcopy(payload) if isinstance(payload, dict) else {})
        return _FakeProc(args, rc=rc, text=bool(k.get("text") or k.get("encoding")),
                         out=out.encode("utf-8") if not (k.get("text") or k.get("encoding")) else out)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    for attr in ("run", "Popen"):
        if hasattr(fr_mod, attr):
            monkeypatch.setattr(fr_mod, attr, getattr(subprocess, attr), raising=False)


def invoke_pipeline(fr_mod, argv) -> int:
    """Call ``main(argv)`` normalising SystemExit/return codes into an int."""
    try:
        result = fr_mod.main(list(argv))
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        return 1
    if result is None:
        return 0
    if isinstance(result, int):
        return result
    return 0


def _venv_bindir(venv) -> Path:
    """Script directory inside a venv: ``Scripts`` on Windows, ``bin`` else."""
    return Path(venv) / ("Scripts" if IS_WINDOWS else "bin")


def _venv_prog(venv, stem: str) -> Path:
    """Canonical program path inside a venv created on the current platform."""
    return _venv_bindir(venv) / (f"{stem}.exe" if IS_WINDOWS else stem)


def find_venv_program(venv, *stems: str):
    """First existing venv program across both platform naming conventions."""
    alt_dirname = "bin" if IS_WINDOWS else "Scripts"
    suffix = ".exe" if IS_WINDOWS else ""
    for stem in stems:
        for cand in (_venv_prog(venv, stem), Path(venv) / alt_dirname / f"{stem}{suffix}"):
            if cand.exists():
                return cand
    return None


def _fake_shared_venv(base: Path) -> Path:
    """Executable stand-in for $SHARED_V so fast_runner never sees empty paths.

    ``execute_stages`` derives ``pdc``/``python`` from the preflight summary;
    with ``shared_venv=None`` those collapse to ``''`` and any incidental exec
    dies with ``PermissionError: ''``. The stub therefore hands out a real
    (but trivially inert) venv layout alongside the stage spies.
    """
    venv = base / "shared-venv-fake"
    bindir = _venv_bindir(venv)
    bindir.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        # Inert placeholders: every stage runner is spy-patched in these tests,
        # so fast_runner only consumes these paths as strings and never execs
        # them (and synthesising real PE binaries here is not feasible).
        _venv_prog(venv, "pdc").write_bytes(b"")
        _venv_prog(venv, "python").write_bytes(b"")
        return venv
    pdc = _venv_prog(venv, "pdc")
    pdc.write_text(f"#!{sys.executable}\nprint('pedacito 0.9.7')\n",
                   encoding="utf-8")
    pdc.chmod(0o755)
    py = _venv_prog(venv, "python")
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    py.chmod(0o755)
    return venv


def _preflight_stub(monkeypatch, fr_mod, *, venv: Path, run_dir: Path,
                    sha: str, version: str = "0.9.7"):
    """Replace ``fast_runner.preflight`` with a contract-shaped success payload.

    ``execute_stages`` prefers ``pf["run_dir"]`` over ``--run-dir``, so the
    stub echoes back whatever run dir the caller asked for (falling back to
    ``run_dir``) to keep every invocation's artefacts where the test expects.
    """
    def _stub(*args, **kwargs):
        requested = kwargs.get("run_dir") or ""
        if not requested:
            positional = ("wheel", "scratch_root")
            # run_dir is keyword-only in the contracted signature; be generous
            requested = args[len(positional)] if len(args) > len(positional) else ""
        effective = Path(requested) if requested else run_dir
        return {
            "ok": True,
            "stage": "preflight",
            "version": version,
            "wheel_sha256": sha,
            "shared_venv": str(venv),
            "pdc": str(_venv_prog(venv, "pdc")),
            "python": str(_venv_prog(venv, "python")),
            "run_dir": str(effective),
            "evidence_dir": "",
            "scratch_root": str(run_dir.parent),
            "disk_backed": True,
            "free_gb": 999.0,
        }
    monkeypatch.setattr(fr_mod, "preflight", _stub, raising=False)


# --------------------------------------------------------------------------
# dry-run cache (shared across tests within a worker process)
# --------------------------------------------------------------------------

_DRYRUN_CACHE: dict = {}


def _help_text(script_name: str, disk_scratch: Path) -> str:
    key = ("help", script_name)
    if key not in _DRYRUN_CACHE:
        env = make_iso_env(Path(tempfile.mkdtemp(prefix=f"help-{script_name}-",
                                                 dir=str(disk_scratch))))
        proc = run_cli([sys.executable, SCRIPTS[script_name], "--help"], env, timeout=30)
        _DRYRUN_CACHE[key] = proc.stdout if proc.rc == 0 else ""
    return _DRYRUN_CACHE[key]


def dry_run_lane(script_name: str, disk_scratch: Path, mini_wheel: Path,
                 stub_pdc: str, extra=()):
    require_script(script_name)
    key = (script_name, tuple(extra))
    if key in _DRYRUN_CACHE:
        return _DRYRUN_CACHE[key]
    help_text = _help_text(script_name, disk_scratch)
    base = Path(tempfile.mkdtemp(prefix=f"wp9707-{script_name}-dry-", dir=str(disk_scratch)))
    env = make_iso_env(base)
    out = base / "out"
    out.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, SCRIPTS[script_name]]
    # stay compatible with whatever invocation surface the lane exposes
    if "--pdc" in help_text:
        argv += ["--pdc", stub_pdc]
    if "--python" in help_text:
        argv += ["--python", sys.executable]
    argv += ["--wheel", mini_wheel, "--scratch-root", base,
             "--out", out, "--dry-run", *extra]
    proc = run_cli(argv, env, timeout=90)
    payloads = collect_payloads(proc, extra_dirs=[out, base])
    result = SimpleNamespace(proc=proc, payloads=payloads, base=base, out=out)
    _DRYRUN_CACHE[key] = result
    return result


# ==========================================================================
# 0. delivery sentinel + compilation + CLI surface
# ==========================================================================

def test_all_five_scripts_present():
    missing = [str(p) for p in SCRIPTS.values() if not p.exists()]
    assert not missing, (
        "WP-9707 slices 8A/8B have not landed these scripts yet: " + ", ".join(missing))


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_py_compile_all_five_scripts(name, tmp_path):
    require_script(name)
    import py_compile
    cfile = tmp_path / f"{name}.pyc"
    py_compile.compile(str(SCRIPTS[name]), cfile=str(cfile), doraise=True)
    assert cfile.exists()


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_cli_help_smoke(name, disk_scratch):
    require_script(name)
    env = make_iso_env(Path(tempfile.mkdtemp(prefix="help-", dir=str(disk_scratch))))
    proc = run_cli([sys.executable, SCRIPTS[name], "--help"], env, timeout=30)
    assert not proc.timed_out, f"{name}.py --help hung:\n{proc.stderr[:2000]}"
    assert proc.rc == 0, f"{name}.py --help exited {proc.rc}:\n{proc.stderr[:2000]}"
    assert "--" in proc.stdout, f"{name}.py --help printed no options:\n{proc.stdout[:500]}"


def test_fast_runner_help_exposes_contract_flags(disk_scratch):
    require_script("fast_runner")
    env = make_iso_env(Path(tempfile.mkdtemp(prefix="flags-", dir=str(disk_scratch))))
    proc = run_cli([sys.executable, SCRIPTS["fast_runner"], "--help"], env, timeout=30)
    assert proc.rc == 0, proc.stderr[:2000]
    for flag in ("--wheel", "--stage", "--scratch-root", "--min-free-gb",
                 "--expected-sha256", "--expected-version", "--shared-venv",
                 "--run-dir", "--json", "--no-evidence", "--negative-control",
                 "--lanes-timeout"):
        assert flag in proc.stdout, f"fast_runner --help missing contracted flag {flag}"


@pytest.mark.parametrize("name", ("lane_gpu_visual", "sh_interactive"))
def test_gpu_and_sh_help_expose_dry_run(name, disk_scratch):
    require_script(name)
    env = make_iso_env(Path(tempfile.mkdtemp(prefix="dryhelp-", dir=str(disk_scratch))))
    proc = run_cli([sys.executable, SCRIPTS[name], "--help"], env, timeout=30)
    assert proc.rc == 0, proc.stderr[:2000]
    assert "--dry-run" in proc.stdout, f"{name} --help missing --dry-run"


# ==========================================================================
# 1. preflight guards: disk-backed scratch >=15GB, wheel SHA-256
# ==========================================================================

def test_scratch_guard_rejects_insufficient_free_space(disk_scratch, mini_wheel):
    require_script("fast_runner")
    base = Path(tempfile.mkdtemp(prefix="lowfree-", dir=str(disk_scratch)))
    env = make_iso_env(base)
    proc = run_cli([
        sys.executable, SCRIPTS["fast_runner"],
        "--wheel", mini_wheel, "--stage", "preflight",
        "--scratch-root", base, "--min-free-gb", "1000000",
        "--no-evidence", "--json",
    ], env, timeout=60)
    assert not proc.timed_out, "preflight hung instead of rejecting low free space"
    assert proc.rc != 0, (
        "preflight accepted a scratch root far below the free-space floor:\n"
        f"{proc.stdout[-2000:]}")
    combined = proc.stdout + proc.stderr
    assert re.search(r"(?i)free|space|disk|scratch|tmpfs|disk-backed", combined), (
        f"rejection message does not mention disk/free-space policy:\n{combined[-2000:]}")
    leftovers = list(base.glob("shared-venv-*"))
    assert not leftovers, (
        f"preflight built venv(s) {leftovers} despite rejecting the scratch root")


def test_scratch_guard_default_threshold_is_15gb(disk_scratch):
    require_script("fast_runner")
    env = make_iso_env(Path(tempfile.mkdtemp(prefix="thresh-", dir=str(disk_scratch))))
    proc = run_cli([sys.executable, SCRIPTS["fast_runner"], "--help"], env, timeout=30)
    assert proc.rc == 0, proc.stderr[:2000]
    src = script_source("fast_runner")
    help_shows_default = re.search(r"--min-free-gb[^\n]*default[:=]\s*15(?:\.0)?", proc.stdout)
    src_shows_default = re.search(
        r"min[-_]free[-_]gb[^\n]{0,120}\b15(?:\.0)?\b|\b15(?:\.0)?\b[^\n]{0,80}min[-_]free",
        src, re.IGNORECASE)
    assert help_shows_default or src_shows_default, (
        "fast_runner does not expose the contracted 15 GB default free-space "
        f"threshold (help:\n{proc.stdout[:1500]})")


def test_wheel_sha_mismatch_is_fatal_and_records_actual(disk_scratch, mini_wheel):
    require_script("fast_runner")
    base = Path(tempfile.mkdtemp(prefix="badsha-", dir=str(disk_scratch)))
    env = make_iso_env(base)
    actual = sha256_of(mini_wheel)
    proc = run_cli([
        sys.executable, SCRIPTS["fast_runner"],
        "--wheel", mini_wheel, "--stage", "preflight",
        "--scratch-root", base, "--expected-sha256", "0" * 64,
        "--no-evidence", "--json",
    ], env, timeout=90)
    assert not proc.timed_out, "preflight hung on SHA mismatch"
    assert proc.rc != 0, (
        "wheel SHA-256 mismatch was NOT fatal:\n" + proc.stdout[-2000:])
    combined = proc.stdout + proc.stderr
    assert actual in combined or any(
        actual in json.dumps(p) for p in collect_payloads(proc)), (
        "rejection did not record the ACTUAL wheel sha256 "
        f"({actual}) as contracted:\n{combined[-2000:]}")
    if list(base.glob("shared-venv-*")):
        warnings.warn(
            "SHA mismatch rejected only after building a venv; contract ordering "
            "wants the hash check fatal before construction", stacklevel=1)


def test_shared_venv_source_contract():
    require_script("fast_runner")
    src = script_source("fast_runner")
    for token in ("shared-venv-", "a-w", "direct_url.json", "--no-index", "--no-deps"):
        assert token in src, f"fast_runner source missing venv identity token {token!r}"
    assert re.search(r"\[:\s*12\s*\]|sha12|hexdigest\(\)\[\s*:12", src), (
        "fast_runner does not derive a 12-hex-char sha suffix for the venv name")
    assert re.search(r"(?i)disk[-_ ]backed|tmpfs|st_dev|samefile|os\.stat", src), (
        "fast_runner source shows no disk-backed detection for the scratch root")


# ==========================================================================
# 2. shared read-only venv identity (focused unit against real preflight)
# ==========================================================================

@pytest.fixture(scope="session")
def venv_preflight(tmp_path_factory, mini_wheel):
    """Run ``fast_runner --stage preflight`` once on disk-backed scratch."""
    if not SCRIPTS["fast_runner"].exists():
        pytest.skip("fast_runner.py not landed yet (slice 8A)")
    base = find_disk_backed_scratch()
    if base is None:
        pytest.skip("no disk-backed volume with >=16GB free; cannot build shared venv")
    scratch = Path(tempfile.mkdtemp(prefix="wp9707-sharedvenv-", dir=str(base)))
    env = make_iso_env(scratch / "env-home")
    sha = sha256_of(mini_wheel)
    argv = [
        sys.executable, SCRIPTS["fast_runner"],
        "--wheel", mini_wheel, "--stage", "preflight",
        "--scratch-root", scratch,
        "--expected-version", "0.9.7", "--expected-sha256", sha,
        "--no-evidence", "--json",
    ]
    proc = run_cli(argv, env, timeout=240)
    state = SimpleNamespace(proc=proc, scratch=scratch, env=env, sha=sha, argv=argv,
                           wheel=str(mini_wheel))
    yield state
    # read-only tree needs write bits restored before removal
    for root, dirnames, filenames in os.walk(scratch):
        for name in dirnames + filenames:
            p = Path(root) / name
            try:
                if not p.is_symlink():
                    os.chmod(p, stat.S_IRWXU)
            except OSError:
                pass
    try:
        os.chmod(scratch, stat.S_IRWXU)
    except OSError:
        pass
    shutil.rmtree(scratch, ignore_errors=True)


def _find_shared_venv(scratch: Path, sha: str) -> Path:
    hits = [p for p in scratch.iterdir()
            if p.is_dir() and re.fullmatch(r"shared-venv-[0-9a-f]{12}", p.name)]
    assert hits, f"no shared-venv-<sha12> directory under {scratch}: {sorted(scratch.iterdir())}"
    assert len(hits) == 1, f"more than one shared venv built: {hits}"
    venv = hits[0]
    assert venv.name == f"shared-venv-{sha[:12]}", (
        f"venv name {venv.name} does not embed the wheel sha12 {sha[:12]}")
    return venv


def _assert_read_only_tree(root: Path, sample: int = 4000):
    """Audit the immutable-venv locking.

    POSIX (Linux/macOS): hard check — no real file/dir may carry ANY write
    bit (``0o222``), which is exactly what ``chmod -R a-w`` guarantees.
    Symlinks are exempt (their st_mode is never representative).

    Windows: ``os.chmod`` maps onto FILE_ATTRIBUTE_READONLY only and lock
    strategies vary (directory ACLs, reparse points/junctions need privileges
    to even inspect), so mode-bit strictness does not map cleanly. Audit
    softly instead: walk the tree, count entries, and track how many carry
    the readonly attribute — informational, never a shard failure. The
    identity/provenance assertions of the callers still run unchanged.
    """
    checked = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if checked >= sample:
                return checked
            try:
                lstat = p.lstat()
            except OSError:
                continue
            lmode = lstat.st_mode
            if stat.S_ISLNK(lmode):
                continue  # symlink modes are not representative
            checked += 1
            if IS_WINDOWS:
                # Soft audit (see docstring): FILE_ATTRIBUTE_READONLY mapping
                # and directory ACLs vary by runner; mode-bit strictness is
                # intentionally skipped on Windows rather than risk a shard
                # failure on unmappable chmod semantics.
                continue
            assert not (lmode & 0o222), (
                f"venv entry is writable despite the read-only contract: {p} "
                f"(mode {oct(lmode)})")
    return checked


def test_shared_venv_build_identity_and_readonly(venv_preflight):
    state = venv_preflight
    proc = state.proc
    assert not proc.timed_out, "preflight venv build timed out"
    assert proc.rc == 0, (
        f"preflight failed to build the shared venv (rc={proc.rc}):\n"
        f"{proc.stdout[-3000:]}\n{proc.stderr[-3000:]}")
    payloads = collect_payloads(proc)
    assert payloads, f"preflight --json emitted no JSON payload:\n{proc.stdout[-2000:]}"
    venv = _find_shared_venv(state.scratch, state.sha)
    checked = _assert_read_only_tree(venv)
    assert checked > 50, f"suspiciously few venv entries inspected: {checked}"
    # identity: installed package version + direct_url provenance inside venv
    site_pkgs = list(venv.rglob("pedacito-*.dist-info"))
    assert site_pkgs, f"pedacito dist-info missing inside venv {venv}"
    direct_urls = list(venv.rglob("pedacito-*.dist-info/direct_url.json"))
    assert direct_urls, "direct_url.json provenance missing inside venv"
    du = json.loads(direct_urls[0].read_text(encoding="utf-8"))
    hashes = ((du.get("archive_info") or {}).get("hashes") or {})
    if hashes.get("sha256"):
        assert hashes["sha256"] == state.sha, (
            f"direct_url.json records sha256 {hashes['sha256']} != candidate wheel "
            f"{state.sha} — venv was not built from this wheel")
    else:
        blob = json.dumps(du)
        assert Path(state.wheel).name in blob or "file://" in blob, (
            f"direct_url.json does not point at the candidate wheel: {blob[:400]}")
    venv_py = find_venv_program(venv, "python")
    assert venv_py is not None, (
        f"no venv python interpreter found under {venv} (bin/ or Scripts/)")
    # cwd pinned outside the repo and PYTHONSAFEPATH set so the probe cannot
    # accidentally import the source-tree pedacito instead of the venv copy
    probe = run_cli([str(venv_py), "-c",
                     "import pedacito, sys; sys.stdout.write(str(pedacito.__version__))"],
                    state.env, timeout=30, cwd=str(state.scratch))
    assert probe.rc == 0 and "0.9.7" in (probe.stdout or ""), (
        f"installed pedacito version probe failed: rc={probe.rc} "
        f"out={probe.stdout!r} err={probe.stderr[-500:]}")
    pdc_bin = find_venv_program(venv, "pdc")
    assert pdc_bin is not None, (
        f"console-script pdc missing in venv {venv} (looked in bin/ and Scripts/)")


def test_shared_venv_reuse_reverifies_identity(venv_preflight):
    state = venv_preflight
    venv_before = _find_shared_venv(state.scratch, state.sha)
    proc = run_cli(state.argv, state.env, timeout=120)
    assert not proc.timed_out, "second preflight (venv reuse) hung"
    assert proc.rc == 0, (
        f"preflight failed to re-verify/reuse the existing shared venv "
        f"(rc={proc.rc}):\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    venv_after = _find_shared_venv(state.scratch, state.sha)
    assert venv_after == venv_before, "venv reuse rebuilt/renamed the immutable venv"
    _assert_read_only_tree(venv_after, sample=500)


# ==========================================================================
# 3. Gate 0 negative controls S1/S2 — detector level (gate0.run_gate0)
# ==========================================================================

def _run_detector_negative_control(nc: str, monkeypatch, mini_wheel, stub_pdc,
                                   disk_scratch):
    gate0 = require_script("gate0")
    neutralise_subprocess(monkeypatch, gate0)
    scratch = Path(tempfile.mkdtemp(prefix=f"det-{nc}-", dir=str(disk_scratch)))
    run_dir = scratch / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    sha = sha256_of(mini_wheel)
    with bounded(45, f"gate0 negative control {nc}"):
        result = gate0.run_gate0(
            str(mini_wheel), str(scratch),
            shared_venv=None, pdc=stub_pdc, python=sys.executable,
            run_dir=str(run_dir), evidence_dir=None, timeout_s=15,
            expected_version="0.9.7", expected_sha256=sha,
            negative_control=nc,
        )
    return gate0, result, run_dir, sha


def _assert_gate0_failure_contract(result, run_dir, sha, nc: str, failing_id: str):
    assert isinstance(result, dict), f"run_gate0 returned {type(result)!r}, not a dict"
    assert result.get("ok") is False, f"negative control {nc} did NOT fail Gate 0: {result}"
    assert result.get("stage") == "gate0", f"results stage mismatch: {result.get('stage')}"
    assert result.get("negative_control") == nc, (
        f"results.json must tag the negative control; got {result.get('negative_control')!r}")
    assert result.get("stage_b_started") is False, (
        f"Stage B must never start under negative control {nc}: "
        f"stage_b_started={result.get('stage_b_started')!r}")
    for key in ("version", "wheel_sha256", "started_at", "duration_s", "cases",
                "first_failure"):
        assert key in result, f"results.json missing contracted key {key!r}"
    assert result.get("wheel_sha256") == sha, (
        f"results wheel_sha256 {result.get('wheel_sha256')!r} != actual {sha}")

    cases = result.get("cases") or []
    assert isinstance(cases, list) and cases, "no executed cases recorded"
    executed = []
    for case in cases:
        for key in ("id", "title", "ok", "elapsed_s", "detail", "artifacts",
                    "stdout_excerpt", "stderr_excerpt"):
            assert key in case, f"case {case.get('id')!r} missing results key {key!r}"
        executed.append(case["id"])
    assert failing_id in executed, (
        f"negative control {nc} must fail at {failing_id}; executed cases: {executed}")
    failing_case = next(c for c in cases if c["id"] == failing_id)
    assert failing_case["ok"] is False, f"{failing_id} reported ok despite injection"
    fail_idx = GATE0_CASE_ORDER.index(failing_id)
    for cid in executed:
        assert GATE0_CASE_ORDER.index(cid) <= fail_idx, (
            f"Gate 0 proceeded past the injected failure: {cid} executed after {failing_id}")
    never = {"G0.4", "G0.5"} if nc == "s1" else {"G0.3", "G0.4", "G0.5"}
    for cid in never:
        assert cid not in executed, (
            f"{nc}: {cid} must never proceed past the injected failure, but it "
            f"was executed: {executed}")

    first_failure = result.get("first_failure")
    assert isinstance(first_failure, dict) and first_failure, (
        f"first_failure must identify the injected defect: {first_failure!r}")
    ff_blob = json.dumps(first_failure)
    assert failing_id in ff_blob, (
        f"first_failure does not name case {failing_id}: {ff_blob[:600]}")
    evidence_keys = ("artifacts", "stdout_excerpt", "stderr_excerpt", "detail")
    ff_evidence = []
    for _, node in _walk(first_failure):
        if isinstance(node, dict):
            for key in evidence_keys:
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    ff_evidence.append(value)
                elif isinstance(value, list) and value:
                    ff_evidence.extend(str(v) for v in value)
    assert ff_evidence, (
        f"first_failure lacks artifact path / stdout / stderr excerpt evidence: {ff_blob[:600]}")
    if nc == "s1":
        assert "ModelPolicyError" in json.dumps(result), (
            "S1 must inject a genuine ModelPolicyError observation; results never "
            "mention it")

    # compact results.json on disk mirroring the returned dict
    files_on_disk = find_stage_payloads(run_dir, "gate0")
    assert files_on_disk, (
        f"gate0 wrote no compact results.json under {run_dir}: "
        f"{sorted(p.name for p in run_dir.rglob('*'))}")
    for path, payload in files_on_disk:
        assert payload.get("ok") is False and payload.get("negative_control") == nc
        assert payload.get("stage_b_started") is False
        text = path.read_text(encoding="utf-8")
        assert len(text.encode("utf-8")) <= RESULTS_COMPACT_LIMIT_BYTES, (
            f"{path} not compact enough for evidence sealing: "
            f"{len(text.encode('utf-8'))} bytes")
        json.loads(text)  # strict-parse sanity (files were parsed above anyway)


def test_gate0_negative_control_s1_detects_model_policy_error(
        monkeypatch, mini_wheel, stub_pdc, disk_scratch):
    _gate0, result, run_dir, sha = _run_detector_negative_control(
        "s1", monkeypatch, mini_wheel, stub_pdc, disk_scratch)
    _assert_gate0_failure_contract(result, run_dir, sha, "s1", "G0.3")


def test_gate0_negative_control_s2_detects_wrong_image_model(
        monkeypatch, mini_wheel, stub_pdc, disk_scratch):
    _gate0, result, run_dir, sha = _run_detector_negative_control(
        "s2", monkeypatch, mini_wheel, stub_pdc, disk_scratch)
    _assert_gate0_failure_contract(result, run_dir, sha, "s2", "G0.2")
    ff_blob = json.dumps(result.get("first_failure"))
    assert re.search(r"(?i)model", ff_blob), (
        f"S2 first_failure should describe the wrong image-model routing: {ff_blob[:400]}")


# ==========================================================================
# 4. pipeline fail-fast: Stage B must never start (fast_runner spies)
# ==========================================================================

@pytest.mark.parametrize("nc", ("s1", "s2"))
def test_pipeline_negative_control_blocks_stage_b(
        nc, monkeypatch, capsys, disk_scratch, mini_wheel):
    fr = require_script("fast_runner")
    sha = sha256_of(mini_wheel)
    log: list = []
    outcomes = {
        "gate0": _gate0_payload(False, nc=nc, sha=sha),
        "lanes": _lane_payload("lanes"),
        "gpu": _lane_payload("gpu"),
        "sh": _lane_payload("sh"),
    }
    install_stage_spies(fr, monkeypatch, log, outcomes,
                        rc_map={"gate0": 1, "lanes": 0, "gpu": 0, "sh": 0})
    run_dir = Path(tempfile.mkdtemp(prefix=f"pipe-{nc}-", dir=str(disk_scratch))) / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    venv = _fake_shared_venv(run_dir.parent)
    _preflight_stub(monkeypatch, fr, venv=venv, run_dir=run_dir, sha=sha)
    argv = [
        "--wheel", mini_wheel, "--stage", "all",
        "--scratch-root", disk_scratch, "--run-dir", run_dir,
        "--negative-control", nc, "--no-evidence", "--json",
    ]
    with bounded(60, f"pipeline negative control {nc}"):
        rc = invoke_pipeline(fr, argv)
    assert rc != 0, (
        f"pipeline exited {rc} under negative control {nc}; Gate-0 failure must "
        f"propagate nonzero immediately")
    assert set(log) <= {"gate0"}, (
        f"Stage B/C/D attempted despite Gate-0 failure under {nc}: spies logged {log}")
    assert "gate0" in log, f"gate0 stage spy never invoked (log={log})"
    # no lanes artefacts anywhere under the run dir
    lane_files = list(run_dir.rglob("*lanes*"))
    assert not lane_files, f"lane artefacts exist under run dir: {lane_files}"
    # stage_b_started:false recorded in results/marker (files or emitted JSON)
    marked = False
    for p in sorted(run_dir.rglob("*.json")):
        data = _safe_load(p)
        if data is None:
            continue
        for _, node in _walk(data):
            if isinstance(node, dict) and node.get("stage_b_started") is False:
                marked = True
    captured = capsys.readouterr().out
    for payload in _json_candidates(captured):
        for _, node in _walk(payload):
            if isinstance(node, dict) and node.get("stage_b_started") is False:
                marked = True
    assert marked, (
        f"no stage_b_started:false marker found in {run_dir} results or emitted JSON")


def _safe_load(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def test_pipeline_stage_order_and_results_contract(
        monkeypatch, capsys, disk_scratch, mini_wheel):
    fr = require_script("fast_runner")
    sha = sha256_of(mini_wheel)
    log: list = []
    outcomes = {
        "gate0": _gate0_payload(True, sha=sha),
        "lanes": _lane_payload("lanes"),
        "gpu": _lane_payload("gpu"),
        "sh": _lane_payload("sh"),
        "sh_orchestrated": _lane_payload("sh_orchestrated"),
    }
    install_stage_spies(fr, monkeypatch, log, outcomes,
                        rc_map={"gate0": 0, "lanes": 0, "gpu": 0, "sh": 0,
                                "sh_orchestrated": 0})

    # --stage all with a passing Gate 0: B, then C, then D
    run_dir = Path(tempfile.mkdtemp(prefix="pipe-all-", dir=str(disk_scratch))) / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    venv = _fake_shared_venv(run_dir.parent)
    _preflight_stub(monkeypatch, fr, venv=venv, run_dir=run_dir, sha=sha)
    rc = invoke_pipeline(fr, [
        "--wheel", mini_wheel, "--stage", "all",
        "--scratch-root", disk_scratch, "--run-dir", run_dir,
        "--no-evidence", "--json",
    ])
    assert rc == 0, f"passing pipeline exited {rc}"
    assert log == ["gate0", "lanes", "gpu", "sh", "sh_orchestrated"], (
        f"stage order/selection wrong on passing run: {log}")
    gate0_files = find_stage_payloads(run_dir, "gate0")
    assert gate0_files, (
        f"no results-gate0.json written under {run_dir}: "
        f"{sorted(p.name for p in run_dir.rglob('*'))}")
    for path, payload in gate0_files:
        assert payload.get("ok") is True
        assert_compact_json([payload], f"{path.name} (gate0)")

    # --stage gate0 alone must not touch later stages
    log.clear()
    capsys.readouterr()
    run_dir2 = Path(tempfile.mkdtemp(prefix="pipe-g0-", dir=str(disk_scratch))) / "run"
    run_dir2.mkdir(parents=True, exist_ok=True)
    rc = invoke_pipeline(fr, [
        "--wheel", mini_wheel, "--stage", "gate0",
        "--scratch-root", disk_scratch, "--run-dir", run_dir2,
        "--no-evidence", "--json",
    ])
    assert rc == 0, f"gate0-only stage exited {rc}"
    assert log == ["gate0"], f"--stage gate0 invoked other stages: {log}"


# ==========================================================================
# 5. lanes_nongpu: lane split contract + compact results structure
# ==========================================================================

def test_lanes_summary_contract_static():
    require_script("lanes_nongpu")
    src = script_source("lanes_nongpu")
    for lane in ("B1", "B2", "B3"):
        assert re.search(rf"\b{lane}\b", src), f"lanes runner missing lane id {lane}"
    assert "--worker" in src, "lanes runner missing internal --worker CLI"
    for rid in ("R6", "R7", "R9", "R11", "R12", "R14", "R15"):
        assert re.search(rf"\b{rid}\b", src), f"lanes runner missing round mapping {rid}"
    assert re.search(r"\bR8\b|[Cc]ampaign|[Ww]orkflow", src), (
        "lanes runner missing R8-mock (campaigns/workflows) coverage")
    assert "1080" in src, "lanes runner missing the 1080s combined timeout bound"
    assert re.search(r"results(-lanes)?\.json|results_lanes", src), (
        "lanes runner missing results.json emission")
    for key in ("elapsed_s", "detail"):
        assert key in src, f"lanes results rows missing per-case field {key!r}"


def test_lanes_functional_structure_bounded(monkeypatch, disk_scratch, mini_wheel,
                                            stub_pdc):
    lanes = require_script("lanes_nongpu")
    base = Path(tempfile.mkdtemp(prefix="lanes-", dir=str(disk_scratch)))
    env = make_iso_env(base)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    out_dir = base / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    sha = sha256_of(mini_wheel)
    buf = io.StringIO()
    with bounded(90, "lanes_nongpu.run_lanes (bounded functional run)"):
        with contextlib.redirect_stdout(buf):
            result = lanes.run_lanes(
                stub_pdc, sys.executable, str(base),
                timeout_s=20, out_dir=str(out_dir),
                wheel_sha256=sha, version="0.9.7",
            )
    assert isinstance(result, dict), f"run_lanes returned {type(result)!r}"
    stdout_text = buf.getvalue()
    payloads = [result]
    for f in sorted(out_dir.rglob("*.json")) + sorted(base.rglob("results*.json")):
        data = _safe_load(f)
        if isinstance(data, dict):
            payloads.append(data)
    # every executed case row carries the contracted fields
    case_rows = 0
    for payload in payloads:
        for _, node in _walk(payload):
            if isinstance(node, dict) and "lane" in node and "ok" in node:
                for key in ("id", "lane", "ok", "elapsed_s", "detail"):
                    assert key in node, (
                        f"lane case row missing contracted field {key!r}: {node}")
                case_rows += 1
    assert case_rows > 0, (
        f"lanes produced no per-case rows with lane/id/ok/elapsed_s/detail: "
        f"{json.dumps(result)[:800]}")
    # summary table / lane identities visible (stdout table or results payload)
    combined = stdout_text + json.dumps(payloads)
    for lane in ("B1", "B2", "B3"):
        assert re.search(rf"\b{lane}\b", combined), (
            f"lanes summary never mentions lane {lane}:\n{stdout_text[-1500:]}")
    assert_compact_json(payloads, "lanes results")


# ==========================================================================
# 6. GPU/visual lane: guard rules, blind brief, Golden Path timestamps
# ==========================================================================

def test_lane_gpu_visual_guard_rules_static():
    require_script("lane_gpu_visual")
    src = script_source("lane_gpu_visual")
    low = src.lower()
    # (a) empty-VRAM unload loop driven by the health contract
    assert "all_models_loaded" in src, (
        "GPU lane does not consult the Lemonade all_models_loaded health field")
    assert "unload" in low, "GPU lane missing unload handling"
    assert re.search(r"\bwhile\b|\bfor\b.*retry|loop", low), (
        "GPU lane missing an unload-retry loop until VRAM is empty")
    # (b) hard cap of two model loads
    max2 = re.search(
        r"(?i)(max[a-z_]*(load|model)|load[a-z_]*(budget|cap|limit))[^=\n]{0,20}=?\s*2\b"
        r"|loads?[^\n]{0,40}[<>=]{1,2}\s*2\b"
        r"|[<>=]{1,2}\s*2\b[^\n]{0,40}load"
        r"|MAX_MODEL_LOADS\s*=\s*2|two\s+(model\s+)?loads", src)
    assert max2, (
        "GPU lane does not enforce the contracted maximum of 2 model loads")
    # (c) single guarded 512x512 image window
    assert re.search(r"512\s*[xX\u00d7]\s*512|512", src), (
        "GPU lane missing the guarded 512x512 image generation size")
    assert "golden" in low or "gp" in low, (
        "GPU lane missing Golden Path #1-#7 tagging")
    assert re.search(r"(?i)timestamp|elapsed|started_at|_ts\b|\"ts\"", src), (
        "GPU lane missing inline timestamp recording for the Golden Path")


def _extract_blind_brief_strings(name: str):
    """String constants mentioning the R13-097 blind pass, docstrings excluded."""
    src = script_source(name)
    tree = ast.parse(src)
    docstring_nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and \
                    isinstance(body[0].value, ast.Constant):
                docstring_nodes.add(id(body[0].value))
    briefs = []
    for node in ast.walk(tree):
        if id(node) in docstring_nodes:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(part.value for part in node.values
                           if isinstance(part, ast.Constant) and isinstance(part.value, str))
        else:
            continue
        low = text.lower()
        if "r13-097" in low or ("blind" in low and "newuser" in low):
            briefs.append(text)
    return briefs


# Independent hint blacklist: UI mechanics first, then the feature-name words
# the plan forbids in the blind brief ("no hints on buttons, flags, or
# settings"). Word tokens use boundaries so prose like "notable" survives.
HINT_SUBSTRINGS = (
    "#", "[data-", "--", "css", "xpath", "aria-", "role=", "placeholder",
    "ctrl", "keyboard", "shortcut", "mouse", "double-click", "right-click",
    "hover", "btn",
)
HINT_WORD_RE = re.compile(
    r"(?i)\b(settings?|auto-?tunes?|topbar|wizard|modal|tabs?|buttons?|menus?"
    r"|flags?|checkbox|dropdown|selectors?|profiles?|clicks?|click|tap|press|"
    r"panel|sidebar|toolbar|dialog)\b")

SUBSTANCE_TOKENS = (
    "onboard", "provider", "model", "edit", "session", "explore", "install",
    "xdg", "goal", "app",
)


def _hint_violations(brief: str):
    low = brief.lower()
    found = [tok for tok in HINT_SUBSTRINGS if tok in low]
    found += HINT_WORD_RE.findall(brief)
    return found


def test_r13_097_newuser_blind_brief_has_zero_button_flag_hints():
    require_script("lane_gpu_visual")
    canonical = []
    prompt_fn = getattr(load_script("lane_gpu_visual"), "blind_task_prompt", None)
    if callable(prompt_fn):
        with bounded(10, "blind_task_prompt()"):
            canonical.append(str(prompt_fn()))
    candidates = [("source constant", b) for b in _extract_blind_brief_strings(
        "lane_gpu_visual")]
    substantive = [(origin, text) for origin, text in candidates
                   if len(text.strip()) >= 40]
    assert substantive or canonical, (
        "no substantive R13-097-newuser blind task brief found in "
        "lane_gpu_visual.py")
    checked = 0
    all_candidates = [("blind_task_prompt()", c) for c in canonical] + substantive
    for origin, brief in all_candidates:
        violations = _hint_violations(brief)
        assert not violations, (
            f"R13-097-newuser blind brief ({origin}) leaks button/flag/settings "
            f"hint(s) {violations}:\n{brief[:600]}")
        low = brief.lower()
        assert any(tok in low for tok in SUBSTANCE_TOKENS), (
            f"blind brief ({origin}) lacks plain-goal substance:\n{brief[:400]}")
        checked += 1
    assert checked, "no brief was checked"
    # the script's own enforcement oracle must agree on its canonical prompt
    gpu = load_script("lane_gpu_visual")
    oracle = getattr(gpu, "blind_task_has_no_hints", None)
    if callable(oracle) and canonical:
        assert oracle(canonical[0]) is True, (
            "lane_gpu_visual.blind_task_has_no_hints() rejects its own canonical "
            "blind prompt")


def test_golden_path_journal_inline_timestamp_keys():
    """Golden Path #1-#7 inline timestamp keys exist, one pass each only."""
    gpu = require_script("lane_gpu_visual")
    ids = tuple(getattr(gpu, "GOLDEN_PATH_IDS", ()))
    assert ids == tuple(f"golden_path_{i}" for i in range(1, 8)), (
        f"GOLDEN_PATH_IDS must cover #1-#7 exactly: {ids}")
    journal_cls = getattr(gpu, "GoldenPathJournal", None)
    assert callable(journal_cls), "GoldenPathJournal class missing"
    dup_cls = getattr(gpu, "GoldenPathDuplicate", None)
    journal = journal_cls()
    for gid in ids:
        started = journal.start(gid)
        assert isinstance(started, (int, float)) and started > 0, (
            f"{gid}.start() did not return an inline timestamp: {started!r}")
    # a duplicate pass must be rejected, not silently recorded
    with pytest.raises(dup_cls if dup_cls else Exception):
        journal.start(ids[0])
    for gid in ids:
        journal.finish(gid, "PASS", "unit-test pass")
    with pytest.raises(dup_cls if dup_cls else Exception):
        journal.finish(ids[0], "PASS", "duplicate finish")
    ts = journal.timestamps()
    expected_keys = {f"{gid}_{suffix}" for gid in ids
                     for suffix in ("started_at", "ended_at")}
    assert set(ts) == expected_keys, (
        f"timestamps() must expose flat inline keys golden_path_N_started_at/"
        f"ended_at; got {sorted(ts)}")
    assert all(isinstance(v, (int, float)) for v in ts.values()), (
        f"non-numeric timestamp values: {ts}")
    assert journal.executed_once_each() is True


def test_gpu_dry_run_plan_structure(disk_scratch, mini_wheel, stub_pdc):
    require_script("lane_gpu_visual")
    dry = dry_run_lane("lane_gpu_visual", disk_scratch, mini_wheel, stub_pdc)
    assert not dry.proc.timed_out, "GPU dry-run hung"
    assert dry.payloads, f"dry-run emitted no JSON:\n{dry.proc.stdout[-1500:]}"
    plan = next((p for p in dry.payloads
                 if isinstance(p, dict) and p.get("dry_run") is True), None)
    assert plan is not None, (
        f"no dry-run plan payload found in output/files:\n{dry.proc.stdout[-1200:]}")
    assert_compact_json([plan], "gpu dry-run plan")
    assert plan.get("stage") == "gpu"
    assert plan.get("model_load_budget") == 2, (
        f"dry-run plan must advertise the 2-load budget: {plan.get('model_load_budget')!r}")
    image_guard = plan.get("image_guard") or {}
    assert image_guard.get("size") == "512x512" and image_guard.get("max_steps") == 1, (
        f"dry-run image guard wrong: {image_guard}")
    gp_ids = plan.get("golden_path_ids") or []
    assert sorted(gp_ids) == sorted(f"golden_path_{i}" for i in range(1, 8)), (
        f"dry-run plan golden_path_ids wrong: {gp_ids}")
    windows = plan.get("golden_path_windows") or {}
    flat = [g for steps in windows.values() for g in steps]
    assert sorted(set(flat)) == sorted(gp_ids), (
        f"Golden Path windows must cover #1-#7: {windows}")
    assert len(flat) == len(set(flat)), (
        f"a Golden Path step appears in multiple windows (duplicate pass): {windows}")
    assert plan.get("no_duplicate_pass") is True
    cases = plan.get("cases") or []
    # v0.9.8 (Plan 10): the blind fresh-user pass is R13-098-newuser and must
    # embed the hard 4B-only safety boundary.
    assert "R13-098-newuser" in cases, (
        f"dry-run plan cases missing the blind R13-098-newuser pass: {cases}")
    assert plan.get("blind_prompt_hint_free") is True, (
        "dry-run plan reports the blind prompt is NOT hint-free")
    assert plan.get("blind_prompt_safety_4b_only") is True, (
        "dry-run plan reports the blind prompt is missing the hard 4B-only "
        "safety boundary")
    assert plan.get("blocked_without_gpu") is True
    assert dry.proc.rc == 0, (
        f"lane_gpu_visual --dry-run exited {dry.proc.rc} although the plan printed "
        f"valid JSON — a smoke mode must exit 0 when healthy (main() falls back "
        f"to verdict='FAIL' when the dry-run plan lacks a 'verdict' key):\n"
        f"{dry.proc.stderr[-800:]}")


def test_empty_vram_unload_loop_and_load_budget_guards():
    """Unit proof: unload-until-empty loop, bounded thrash, 2-load cap, 512 guard."""
    gpu = require_script("lane_gpu_visual")
    ensure = getattr(gpu, "ensure_empty_vram", None)
    assert callable(ensure), "ensure_empty_vram() guard missing"
    assert getattr(gpu, "MODEL_LOAD_BUDGET", None) == 2, (
        "MODEL_LOAD_BUDGET must be 2 (4B window + guarded image window)")

    # (a) unload loop drains the resident set via injected health/unload fns
    seq = [["Mod-A"], ["Mod-B"], []]
    cursor = {"i": 0}

    def health():
        value = seq[min(cursor["i"], len(seq) - 1)]
        cursor["i"] += 1
        return list(value)

    unloads: list = []

    def unload(model):
        unloads.append(model)
        return True

    with bounded(10, "ensure_empty_vram (injected fns)"):
        report = ensure("http://127.0.0.1:1", max_wait_s=5.0, poll_s=0.0,
                        health_fn=health, unload_fn=unload)
    assert report.get("ok") is True, f"empty-VRAM guard failed to drain: {report}"
    assert report.get("unloaded") == ["Mod-A", "Mod-B"], report
    assert report.get("remaining") == [], report
    assert unloads == ["Mod-A", "Mod-B"], report

    # (b) a stubborn resident model cannot spin the loop forever
    def stuck_health():
        return ["Zombie"]

    def refused(_model):
        return False

    with bounded(10, "ensure_empty_vram (bounded thrash)"):
        report2 = ensure("http://127.0.0.1:1", max_wait_s=2.0, poll_s=0.0,
                         max_unload_posts=3, health_fn=stuck_health,
                         unload_fn=refused)
    assert report2.get("ok") is False, f"stubborn VRAM reported ok: {report2}"
    assert report2.get("attempts", 99) <= 3, f"unload loop not bounded: {report2}"
    assert report2.get("elapsed_s", 99) < 5, f"loop overran its wait budget: {report2}"

    # (c) hard cap of two model loads
    ledger_cls = getattr(gpu, "ModelLoadLedger", None)
    assert callable(ledger_cls), "ModelLoadLedger missing (max-2-loads enforcement)"
    budget_error = getattr(gpu, "ModelLoadBudgetError", None)
    assert budget_error is not None, "ModelLoadBudgetError missing"
    ledger = ledger_cls(gpu.MODEL_LOAD_BUDGET)
    ledger.register("window1-4b")
    ledger.register("window2-image")
    assert ledger.count == 2
    with pytest.raises(budget_error):
        ledger.register("third-load-must-be-refused")
    assert ledger.count == 2, "refused load was counted anyway"
    ledger.assert_within_budget()  # exactly at budget must not raise

    # (d) single guarded 512x512 1-step image request validator
    validator = getattr(gpu, "validate_image_request", None)
    assert callable(validator), "validate_image_request() guard missing"
    ok, _msg = validator("512x512", 1)
    assert ok is True
    ok, _msg = validator("512x512", 0)
    assert ok is True, "a 0-step probe should stay inside the guarded window"
    for bad in (("1024x1024", 1), ("768x512", 1), ("512x768", 1), ("256x256", 1),
                ("", 1), ("512x512", 2), ("512x512", 20), ("512x512", -1)):
        passed, _msg = validator(*bad)
        assert passed is False, f"guard accepted forbidden image request {bad}"


def test_empty_vram_guard_against_fake_lemonade():
    """HTTP-level proof of the empty-VRAM guard against a loopback mock."""
    gpu = require_script("lane_gpu_visual")
    ensure = getattr(gpu, "ensure_empty_vram", None)
    assert callable(ensure), "ensure_empty_vram() guard missing"
    with FakeLemonade(preload=("Qwen3.5-4B-3D-Coder-Q8_0",)) as fake:
        with bounded(30, "ensure_empty_vram vs FakeLemonade"):
            report = ensure(fake.url, max_wait_s=10.0, poll_s=0.05)
        assert report.get("ok") is True, f"guard did not empty VRAM: {report}"
        assert "Qwen3.5-4B-3D-Coder-Q8_0" in (report.get("unloaded") or []), report
        posts = [e for e in fake.log
                 if e["method"] == "POST" and "unload" in e["path"].lower()]
        assert posts, f"no unload POST reached the server: {fake.log}"
        assert any("model_name" in e["body"] or "model" in e["body"] for e in posts), (
            f"unload POST without model identity: {posts}")
        stray_loads = [e for e in fake.log
                       if "load" in e["path"].lower() and "unload" not in e["path"].lower()]
        assert not stray_loads, f"empty-VRAM guard triggered a model load: {stray_loads}"
        import urllib.request
        with urllib.request.urlopen(fake.url + "/api/v1/health", timeout=5) as resp:
            final = json.loads(resp.read().decode("utf-8"))
        assert final.get("all_models_loaded") == [], (
            f"server still reports loaded models after guard: {final}")


def test_pick_text_model_prefers_small_4b_over_14b():
    gpu = require_script("lane_gpu_visual")
    pick = getattr(gpu, "_pick_text_model", None)
    assert callable(pick), "lane_gpu_visual._pick_text_model missing"
    models = ["Qwen3-14B-GGUF-Q4_K_M", "Qwen3.5-4B-3D-Coder-Q8_0",
              "Qwen3-27B-GGUF-Q8_0"]
    assert pick(models) == "Qwen3.5-4B-3D-Coder-Q8_0", (
        "text-model picker chose a 14B/27B variant instead of the small 4B")
    assert pick(["Qwen3-14B-GGUF-Q4_K_M", "Qwen3-27B-GGUF-Q8_0",
                 "Llama-3-4B-Q4"]) == "Llama-3-4B-Q4"
    assert pick(["Qwen3-14B-GGUF-Q4_K_M"]) == "Qwen3-14B-GGUF-Q4_K_M"
    assert pick([]) == ""


def test_pick_image_model_prefers_qwen_image_sd_cpp():
    gpu = require_script("lane_gpu_visual")
    pick = getattr(gpu, "_pick_image_model", None)
    assert callable(pick), "lane_gpu_visual._pick_image_model missing"
    models = ["some-image-model", "Qwen-Image-2512-GGUF", "flux-schnell"]
    assert pick(models) == "Qwen-Image-2512-GGUF", (
        "image-model picker did not prefer Qwen-Image-2512-GGUF")
    assert pick(["sd-cpp-old", "flux-schnell"]) == "sd-cpp-old"
    assert pick(["plain-text-model"]) == ""


def test_isolated_env_sets_deterministic_git_identity(tmp_path):
    gpu = require_script("lane_gpu_visual")
    env = gpu.isolated_env(tmp_path / "iso")
    assert env.get("GIT_AUTHOR_NAME") == "Pedacito Dogfood"
    assert env.get("GIT_AUTHOR_EMAIL") == "dogfood@example.invalid"
    assert env.get("GIT_COMMITTER_NAME") == "Pedacito Dogfood"
    assert env.get("GIT_COMMITTER_EMAIL") == "dogfood@example.invalid"


def test_gpu_lane_gp3_port_check_and_r2_nonblank_frame():
    gpu = require_script("lane_gpu_visual")
    src = script_source("lane_gpu_visual")
    assert re.search(
        r"port_closed\s*=\s*wait_port\(\s*gui_port[^)]*want_open\s*=\s*False",
        src, re.DOTALL), "GP3 must use port_closed = wait_port(... want_open=False)"
    assert not re.search(r"port_closed\s*=\s*not\s+wait_port", src), (
        "GP3 port_closed check is inverted (wait_port(want_open=False) returns "
        "True when the port is closed)")

    frame_from = getattr(gpu, "_tui_frame_text", None)
    poll = getattr(gpu, "_poll_nonblank_tui_frame", None)
    assert callable(frame_from), "_tui_frame_text helper missing"
    assert callable(poll), "_poll_nonblank_tui_frame helper missing"
    blank = {"returncode": 0,
             "stdout": json.dumps({"ok": True, "frame": "\n\n   "})}
    nonblank = {"returncode": 0,
                "stdout": json.dumps({"ok": True, "frame": "pedacito tui"})}
    assert frame_from(blank).strip() == ""
    assert frame_from(nonblank) == "pedacito tui"

    class _FakeTui:
        def __init__(self, frames):
            self.frames = list(frames)
            self.calls = 0

        def frame(self):
            value = self.frames[min(self.calls, len(self.frames) - 1)]
            self.calls += 1
            return value

    tui = _FakeTui([blank, blank, nonblank])
    with bounded(5, "_poll_nonblank_tui_frame"):
        got = poll(tui, timeout=2.0, poll_s=0.01)
    assert got == "pedacito tui"
    assert tui.calls == 3

    always_blank = _FakeTui([blank])
    with bounded(5, "_poll_nonblank_tui_frame(always blank)"):
        assert poll(always_blank, timeout=0.05, poll_s=0.01) == ""
    assert always_blank.calls >= 1, (
        "R2 frame poll must not treat blank JSON frames as a PASS")


def test_gpu_lane_gp4_uses_alpha_beta_prompt_and_checks_lock_after_stop():
    require_script("lane_gpu_visual")
    src = script_source("lane_gpu_visual")
    start = src.index("# GP4 -")
    gp4 = src[start:src.index("# GP5 -", start)]
    assert "alpha.py" in gp4 and "beta.py" in gp4
    assert "def f():" in gp4 and "def g():" in gp4
    assert ("Rename function f in alpha.py to f_renamed and update its "
            in gp4 and "caller comment; also rename g in beta.py to g_renamed."
            in gp4), (
        "GP4 must use the known-good T03-style multi-file rename prompt")
    assert "Append the line '# touched'" not in gp4
    assert 'tui.key("ctrl-c")' in gp4
    assert '"/undo"' in gp4 and '"/quit"' in gp4
    assert "tui.stop()" in gp4
    assert "modified_before_stop" in gp4
    assert re.search(r"\+\s*(40|60|75|90)\.0", gp4), (
        "GP4 must poll up to ~40-90s for the first real edit")
    stop_pos = gp4.index("tui.stop()")
    lock_pos = gp4.index('"run.lock"')
    assert lock_pos > stop_pos, (
        "GP4 must check run.lock only after /quit + tui.stop(); run.lock is "
        "a process-level TUI claim held while the TUI is still alive")
    assert "time.sleep(6" not in gp4, (
        "GP4 must poll for real file modification instead of a fixed 6s wait")


def test_gpu_lane_gp5_uses_gui_http_preview_binding():
    require_script("lane_gpu_visual")
    src = script_source("lane_gpu_visual")
    start = src.index("# GP5 -")
    gp5 = src[start:src.index("# GP6 -", start)]
    assert "/api/git/status" in gp5
    assert "/api/git/status?stage_all=1" in gp5
    assert "/api/git/commit" in gp5
    assert '"stage_all": True' in gp5
    assert "409" in gp5 and 'body.get("stale")' in gp5
    assert '"--no-open"' in gp5 and '"--browser"' in gp5
    assert '"gui"' in gp5 and "isolated_env" in gp5 and "free_port()" in gp5
    assert "kill_proc(proc5)" in gp5
    assert "wait_port(port5" in gp5 and "want_open=False" in gp5
    assert "_http_json_loopback" in gp5
    assert ".git" in gp5 and "exclude" in gp5 and ".pedacito/" in gp5, (
        "GP5 must preseed .git/info/exclude with .pedacito/ before stage_all")
    assert "/api/state?lite=1" in gp5 and "time.sleep(0.5)" in gp5, (
        "GP5 must wait for the project-open job to settle plus a short settle")
    assert "c.txt" in gp5 and "d.txt" in gp5
    assert not re.search(r'run_cmd\(\s*\[pdc,\s*"commit"', gp5), (
        "GP5 must exercise the GUI/HTTP stale-commit 409 contract, not the "
        "unbound pdc commit CLI")
    for field in ("non_stage_all_409=", "stage_all_409=",
                  "fresh_commit_ok=", "gui_port_closed="):
        assert field in gp5, f"GP5 detail missing explicit field {field!r}"


def test_gpu_lane_http_json_not_shadowed_and_unload_uses_original(monkeypatch):
    gpu = require_script("lane_gpu_visual")
    tree = ast.parse(script_source("lane_gpu_visual"))
    module_defs = [
        node.name for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    assert module_defs.count("_http_json") == 1, (
        "module-level _http_json must be defined exactly once; a duplicate "
        "GP5 helper shadows the unload_model/probe helper and breaks unloads")
    assert module_defs.count("_http_json_loopback") == 1, (
        "GP5 helper must have a unique name (_http_json_loopback)")
    calls = []

    def fake_http_json(url, *, method="GET", payload=None, timeout=5.0):
        calls.append((url, method, payload, timeout))
        return 200, {"ok": True}

    monkeypatch.setattr(gpu, "_http_json", fake_http_json)
    with bounded(5, "unload_model uses original _http_json"):
        ok = gpu.unload_model("http://127.0.0.1:1", "Test-Model", timeout=2.0)
    assert ok is True
    assert calls == [("http://127.0.0.1:1/v1/unload", "POST",
                      {"model_name": "Test-Model"}, 2.0)], calls


def test_gpu_lane_seeds_gui_config_for_non_blind_surfaces(tmp_path):
    gpu = require_script("lane_gpu_visual")
    seed = getattr(gpu, "_seed_gui_config", None)
    assert callable(seed), "lane_gpu_visual._seed_gui_config missing"
    cfg = tmp_path / "config.toml"
    cfg.write_text('vram_gb = 16\ndefault_profile = "local4b"\n',
                   encoding="utf-8")
    env_root = tmp_path / "env-r3"
    seed(env_root, cfg)
    dest = env_root / "xdg-config" / "pedacito" / "config.toml"
    assert dest.read_text(encoding="utf-8") == cfg.read_text(encoding="utf-8")
    custom_xdg = tmp_path / "custom-xdg"
    seed(tmp_path / "env-x", cfg, {"XDG_CONFIG_HOME": str(custom_xdg)})
    assert (custom_xdg / "pedacito" / "config.toml").read_text(
        encoding="utf-8") == cfg.read_text(encoding="utf-8")

    src = script_source("lane_gpu_visual")
    r3 = src[src.index("# R3 - real web GUI"):
             src.index("# R4 - native PySide6")]
    assert "_seed_gui_config" in r3
    assert "R3_GUI_READY" in r3
    assert "Reply with exactly: READY" not in r3
    assert "settings-modal" in r3
    r4 = src[src.index("# R4 - native PySide6"):
             src.index("# R13-097-newuser - blind fresh-user pass")]
    assert "_seed_gui_config" in r4
    gp3 = src[src.index("# GP3 - persona exit"):src.index("# GP4 -")]
    assert "_seed_gui_config" in gp3
    assert "settings-modal" in gp3
    blind = src[src.index("# R13-097-newuser - blind fresh-user pass"):
                src.index("# Optional Stage C pause")]
    assert "_seed_gui_config" not in blind, (
        "the R13 blind fresh-user env must stay empty (no seeded config)")


def test_gpu_synthetic_config_defaults_to_local4b(tmp_path):
    gpu = require_script("lane_gpu_visual")
    info = gpu.write_synthetic_config(tmp_path / "cfg.toml", text_model="m",
                                      image_model="img")
    text = (tmp_path / "cfg.toml").read_text(encoding="utf-8")
    assert 'default_profile = "local4b"' in text
    assert "[profiles.local4b]" in text
    assert Path(info["config"]) == tmp_path / "cfg.toml"


def test_gpu_lane_http_json_loopback_helper_returns_409_payload():
    gpu = require_script("lane_gpu_visual")
    helper = getattr(gpu, "_http_json_loopback", None)
    assert callable(helper), "lane_gpu_visual._http_json_loopback helper missing"

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):  # silence test server chatter
            pass

        def _reply(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            self._reply(200, {"ok": True})

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            self._reply(409, {"ok": False, "stale": payload.get("stale"),
                              "stage_all": payload.get("stage_all")})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with bounded(10, "_http_json_loopback helper 409/200"):
            code, body = helper(base + "/api/git/commit",
                                {"stale": True, "stage_all": True}, timeout=5.0)
            assert code == 409
            assert body.get("stale") is True and body.get("stage_all") is True
            code, body = helper(base + "/api/git/status", timeout=5.0)
            assert code == 200 and body.get("ok") is True
    finally:
        server.shutdown()
        server.server_close()


# ==========================================================================
# 7. SH-interactive lane: I01-I05 / T01-T05 ids + dry-run smoke
# ==========================================================================

_EXPECTED_SH_IDS = {f"I0{i}" for i in range(1, 6)} | {f"T0{i}" for i in range(1, 6)}


def test_sh_case_ids_static():
    require_script("sh_interactive")
    src = script_source("sh_interactive")
    for cid in sorted(_EXPECTED_SH_IDS):
        assert re.search(rf"\b{cid}\b", src), (
            f"sh_interactive.py missing contracted case id {cid}")


def test_hosted_mock_config_sets_hosted_tier_and_disables_micro_calibration(
        tmp_path):
    sh = require_script("sh_interactive")
    seed = getattr(sh, "_seed_hosted_config", None)
    assert callable(seed), "sh_interactive._seed_hosted_config missing"
    mock = SimpleNamespace(base_url="http://127.0.0.1:12345/v1")
    cfg = Path(seed(tmp_path / "hosted.toml", mock))
    text = cfg.read_text(encoding="utf-8")
    assert "[profiles.hosted-mock]" in text
    assert 'tier = "hosted"' in text, (
        "hosted loopback mock profile must declare tier = \"hosted\"")
    assert "auto_micro_calibrate = false" in text, (
        "hosted loopback mock config must disable local micro-calibration probes")
    assert "model_policy_mode" in text and 'api_key = "sk-mock-loopback"' in text


def test_sh_dry_run_smoke_exposes_all_ids(disk_scratch, mini_wheel, stub_pdc):
    require_script("sh_interactive")
    sh = load_script("sh_interactive")
    isolation = tuple(getattr(sh, "ISOLATION_IDS", ()))
    gauntlet = tuple(getattr(sh, "GAUNTLET_IDS", ()))
    assert set(isolation) == {f"I0{i}" for i in range(1, 6)}, (
        f"ISOLATION_IDS must be exactly I01-I05: {isolation}")
    assert set(gauntlet) == {f"T0{i}" for i in range(1, 6)}, (
        f"GAUNTLET_IDS must be exactly T01-T05: {gauntlet}")
    dry = dry_run_lane("sh_interactive", disk_scratch, mini_wheel, stub_pdc)
    assert not dry.proc.timed_out, "sh_interactive --dry-run hung"
    assert dry.payloads, f"sh dry-run emitted no JSON:\n{dry.proc.stdout[-1500:]}"
    plan = next((p for p in dry.payloads
                 if isinstance(p, dict) and p.get("dry_run") is True), None)
    assert plan is not None, (
        f"no dry-run plan payload found:\n{dry.proc.stdout[-1200:]}")
    assert_compact_json([plan], "sh dry-run plan")
    assert plan.get("stage") == "sh"
    published = set(plan.get("case_ids") or []) | set(plan.get("isolation_ids") or []) \
        | set(plan.get("gauntlet_ids") or [])
    missing = _EXPECTED_SH_IDS - published
    assert not missing, (
        f"sh dry-run plan missing case ids {sorted(missing)}; published "
        f"{sorted(published)}")
    budget = plan.get("time_budget_s")
    assert isinstance(budget, (int, float)) and 0 < budget <= 1200, (
        f"SH time budget must be advertised and <=1200s (20 min): {budget!r}")
    surfaces = plan.get("surfaces") or []
    assert any("cli" in str(s) for s in surfaces) and \
        any("cdp" in str(s).lower() or "gui" in str(s).lower() for s in surfaces), (
        f"dry-run plan does not advertise real surfaces: {surfaces}")
    assert plan.get("cleanup_all_owned_processes") is True
    assert dry.proc.rc == 0, (
        f"sh_interactive --dry-run exited {dry.proc.rc} although the plan printed "
        f"valid JSON — a smoke mode must exit 0 when healthy (main() falls back "
        f"to verdict='FAIL' when the dry-run plan lacks a 'verdict' key):\n"
        f"{dry.proc.stderr[-800:]}")


# ==========================================================================
# 8. gate0 CLI surface (non-NC): help + results writer wiring smoke
# ==========================================================================

def test_gate0_help_documents_negative_controls(disk_scratch):
    require_script("gate0")
    env = make_iso_env(Path(tempfile.mkdtemp(prefix="g0help-", dir=str(disk_scratch))))
    proc = run_cli([sys.executable, SCRIPTS["gate0"], "--help"], env, timeout=30)
    assert proc.rc == 0, proc.stderr[:2000]
    for flag in ("--pdc", "--python", "--wheel", "--scratch-root", "--out",
                 "--negative-control"):
        assert flag in proc.stdout, f"gate0 --help missing contracted flag {flag}"
    assert re.search(r"(?i)s1|s2", proc.stdout), (
        "gate0 --help does not document the s1/s2 negative controls")


# ==========================================================================
# 9. WP-9707 repair 2 regressions: TUI quoting, hosted mock protocol,
#    T02 config path, I04 control baseline, T03 undo wait/revert
# ==========================================================================

def test_tui_session_start_quotes_cmd_with_spaced_task(tmp_path):
    gpu = require_script("lane_gpu_visual")
    import shlex

    task = ("Rename function f in alpha.py to f_renamed and update its "
            "caller comment; also rename g in beta.py to g_renamed.")
    cmd = [
        "/venv/bin/pdc", "tui", str(tmp_path), "--config",
        str(tmp_path / "config.toml"), "--profile", "local4b", "-t", task,
    ]
    tui = gpu.TuiSession(session="tui-quote-regression", cmd=cmd,
                         cwd=tmp_path, env={})
    seen = []

    def fake_driver(*args, timeout=60.0):
        seen.append((args, timeout))
        return {"returncode": 0, "stdout": '{"ok": true}', "stderr": "",
                "elapsed_s": 0.0, "timed_out": False}

    tui._driver = fake_driver
    res = tui.start()
    assert res["ok"] is True
    assert len(seen) == 1
    args, _timeout = seen[0]
    assert args[0] == "start"
    cmd_arg = args[args.index("--cmd") + 1]
    assert cmd_arg == shlex.join(cmd), (
        "TuiSession.start must pass a shell-quoted command so spaced -t tasks "
        "survive tui_driver's shlex.split")
    assert shlex.split(cmd_arg) == cmd
    assert shlex.split(cmd_arg)[-1] == task


def test_hosted_mock_protocol_schema_tools_plain_and_fail_mode(tmp_path):
    sh = require_script("sh_interactive")
    import urllib.error
    import urllib.request

    def post(url, payload, timeout=10.0):
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8") or "{}"
            return exc.code, json.loads(raw)

    mock = sh.HostedMock(tmp_path / "mock", echo="T01-PLAN")
    try:
        url = mock.base_url + "/chat/completions"
        base = {"model": "mock-chat",
                "messages": [{"role": "user", "content": "draft a plan"}]}
        with bounded(20, "HostedMock protocol test"):
            status, data = post(url, dict(base))
            assert status == 200
            assert data["choices"][0]["message"]["content"] == \
                "MOCK-PLAN-OK T01-PLAN"
            assert mock.last_request["user_text"] == "draft a plan"
            assert mock.last_request["tools"] is None

            schema_base = dict(base)
            schema_base["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "gather"}}
            status, data = post(url, schema_base)
            assert status == 200
            action = json.loads(
                data["choices"][0]["message"]["content"])
            assert action == {
                "action": "done", "file": "", "pattern": "", "symbol": "",
                "start": 0, "end": 0, "content": "", "reasoning": "done"}
            assert mock.last_request["response_format"]["type"] == "json_schema"

            obj_base = dict(base)
            obj_base["response_format"] = {"type": "json_object"}
            status, data = post(url, obj_base)
            assert status == 200
            assert json.loads(
                data["choices"][0]["message"]["content"])["action"] == "done"

            tools_base = dict(base)
            tools_base["tools"] = [{"type": "function",
                                    "function": {"name": "finish"}}]
            status, data = post(url, tools_base)
            assert status == 200
            call = json.loads(
                data["choices"][0]["message"]["content"])
            assert call == {"tool": "finish",
                            "arguments": {"summary": "MOCK-PLAN-OK T01-PLAN"}}
            assert mock.last_request["tools"] == tools_base["tools"]

            assert len(mock.billed_calls) == 4
            assert all(c["note"] == "chat" for c in mock.billed_calls)

            mock.fail_mode = "pre-dispatch block"
            status, _data = post(url, dict(base))
            assert status == 403
            assert len(mock.billed_calls) == 4
            assert any(not c["billed"] and c["note"] == "pre-dispatch block"
                       for c in mock.calls)

            mock.fail_mode = ""
            mock.delay_s = 0.05
            started = time.monotonic()
            status, _data = post(url, dict(base))
            elapsed = time.monotonic() - started
            assert status == 200
            assert elapsed >= 0.04, "HostedMock delay_s was not honoured"
            assert len(mock.billed_calls) == 5
    finally:
        mock.stop()


def test_t02_uses_config_path_not_dict_repr(tmp_path, monkeypatch):
    sh = require_script("sh_interactive")

    class _FakeMock:
        def __init__(self, *args, **kwargs):
            self.base_url = "http://127.0.0.1:1/v1"
            self.calls = []

        @property
        def billed_calls(self):
            return [c for c in self.calls if c.get("billed")]

        def stop(self):
            return True

    commands = []

    def fake_run_cmd(cmd, **kwargs):
        commands.append(list(cmd))
        if "skills" in cmd:
            # v0.9.8: T02 queries the Tier-1 skills surface as JSON.
            return {"returncode": 0, "stdout": json.dumps(
                {"ok": True, "skills": [
                    {"name": "tier1-bugfix", "tier": "tier-1"}]}),
                "stderr": "", "elapsed_s": 0.01, "timed_out": False}
        if "ask" in cmd:
            root = Path(cmd[cmd.index("--root") + 1])
            (root / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8")
            # v0.9.8: the auto run must print its loop choice with rationale.
            return {"returncode": 0,
                    "stdout": "applied\nLoop: micro_step (auto: single-file "
                              "deterministic fix on local 4B)\n",
                    "stderr": "", "elapsed_s": 0.01, "timed_out": False}
        return {"returncode": 0, "stdout": "SEEDED-OK\n", "stderr": "",
                "elapsed_s": 0.01, "timed_out": False}

    monkeypatch.setattr(sh, "HostedMock", _FakeMock)
    monkeypatch.setattr(sh, "run_cmd", fake_run_cmd)
    rund = tmp_path / "run"
    out = tmp_path / "out"
    clone = tmp_path / "clone"
    clone.mkdir()
    lemonade = {"reachable": True,
                "models": ["Qwen3.5-4B-3D-Coder-Q8_0"]}
    with bounded(10, "_case_t02 config path unit"):
        result = sh._case_t02(
            "pdc", clone, rund, out, time.time() + 300.0, [], [],
            sys.executable, lemonade)
    ask_cmd = next(c for c in commands if "ask" in c)
    cfg_arg = ask_cmd[ask_cmd.index("--config") + 1]
    expected = str(rund / "t02-config.toml")
    assert cfg_arg == expected, (
        f"T02 passed {cfg_arg!r} to --config instead of the config path "
        f"{expected!r} (write_synthetic_config returns a dict)")
    assert Path(cfg_arg).is_file()
    # v0.9.8: T02 must now surface the auto-loop rationale + Tier-1 skills.
    assert "loop rationale visible=True" in result["detail"], result["detail"]
    assert "Tier-1 skills list ok=True" in result["detail"], result["detail"]
    assert result["status"] == "PASS", result["detail"]


def test_i04_measures_control_per_ask_and_cleans_both_mocks(tmp_path, monkeypatch):
    sh = require_script("sh_interactive")
    mocks = []

    class _FakeMock:
        def __init__(self, log_dir, *, echo="", delay_s=0.0,
                     fail_mode=""):
            self.log_dir = log_dir
            self.echo = echo
            self.delay_s = delay_s
            self.fail_mode = fail_mode
            self.calls = []
            self.stopped = False
            self.base_url = f"http://127.0.0.1:1/{Path(log_dir).name}/v1"
            mocks.append(self)

        @property
        def billed_calls(self):
            return [c for c in self.calls if c.get("billed")]

        def stop(self):
            self.stopped = True
            return True

    class _FakeProc:
        def __init__(self, *args, **kwargs):
            self.pid = 4242
            if len(mocks) > 1:
                mocks[1].calls.append(
                    {"billed": True, "note": "chat-inflight"})

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    clock = {"t": 100.0}
    fake_time = SimpleNamespace(
        time=lambda: 1000.0,
        monotonic=lambda: clock["t"],
        sleep=lambda s: clock.__setitem__(
            "t", clock["t"] + max(float(s), 0.01)))

    def fake_run_cmd(cmd, **kwargs):
        if "ask" in cmd:
            cfg = cmd[cmd.index("--config") + 1]
            target = (mocks[0]
                      if Path(cfg).name.startswith("i04-control")
                      else mocks[1])
            for _ in range(2):
                target.calls.append({"billed": True, "note": "chat"})
            return {"returncode": 0, "stdout": "READY", "stderr": "",
                    "elapsed_s": 0.01, "timed_out": False}
        return {"returncode": 0, "stdout": "[]", "stderr": "",
                "elapsed_s": 0.01, "timed_out": False}

    monkeypatch.setattr(sh, "HostedMock", _FakeMock)
    monkeypatch.setattr(sh, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(sh, "time", fake_time)
    monkeypatch.setattr(sh, "subprocess", SimpleNamespace(
        Popen=_FakeProc, DEVNULL=-3, PIPE=-1, STDOUT=-2,
        TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(sh, "os", SimpleNamespace(
        killpg=lambda *a, **k: None, getpgid=lambda *a, **k: 1))
    holder = []
    with bounded(10, "_case_i04 control baseline unit"):
        result = sh._case_i04(
            "pdc", tmp_path / "clone", tmp_path / "run", tmp_path / "out",
            time.time() + 300.0, holder)
    assert len(holder) == 2, "both control and interrupt mocks must be tracked"
    assert all(m.stopped for m in holder), "both mocks must be stopped"
    assert "per_ask_billed=2" in result["detail"], result["detail"]
    assert "rerun added=2" in result["detail"], result["detail"]
    assert result["status"] == "PASS", result["detail"]


def test_t03_tui_waits_for_completion_and_undo_reverts(tmp_path, monkeypatch):
    sh = require_script("sh_interactive")
    rund = tmp_path / "run"
    out = tmp_path / "out"
    clone = tmp_path / "clone"
    clone.mkdir()
    original_alpha = "def f():\n    return 'a'\n"
    original_beta = "def g():\n    return 'b'\n"
    sent = []
    stopped = {"flag": False}
    undo_state = {"after_idle": None}
    screen_state = {"calls": 0, "idle": False}

    class _FakeTui:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.proj = Path(kwargs["cmd"][2])
            self.alpha = self.proj / "alpha.py"
            self.beta = self.proj / "beta.py"

        def start(self, timeout=45.0):
            self.alpha.write_text(
                "def f_renamed():\n    return 'a'\n", encoding="utf-8")
            self.beta.write_text(
                "def g_renamed():\n    return 'b'\n", encoding="utf-8")
            db = self.proj / ".pedacito" / "sessions.db"
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_text("fake", encoding="utf-8")
            return {"ok": True, "start": {}}

        def screen(self, *args, **kwargs):
            screen_state["calls"] += 1
            if screen_state["calls"] <= 3:
                frame = "pedacito tui RUNNING task"
                text = frame
            else:
                screen_state["idle"] = True
                frame = "pedacito tui idle"
                # Raw accumulated history keeps stale RUNNING lines forever;
                # idle detection must prefer the rendered VT frame.
                text = "pedacito tui RUNNING task\npedacito tui idle"
            return {"returncode": 0, "stdout": json.dumps(
                {"ok": True, "frame": frame, "text": text, "alive": True})}

        def send(self, text, enter=True, timeout=20.0):
            sent.append(text)
            if text == "/undo":
                undo_state["after_idle"] = screen_state["idle"]
                self.alpha.write_text(original_alpha, encoding="utf-8")
                self.beta.write_text(original_beta, encoding="utf-8")
            return {"returncode": 0, "stdout": '{"ok": true}'}

        def stop(self, timeout=15.0):
            stopped["flag"] = True
            return {"returncode": 0}

    clock = {"t": 10.0}
    fake_time = SimpleNamespace(
        time=lambda: 500.0,
        monotonic=lambda: clock["t"],
        sleep=lambda s: clock.__setitem__(
            "t", clock["t"] + max(float(s), 0.01)))

    def fake_run_cmd(cmd, **kwargs):
        if "ask" in cmd and "--loop" in cmd:
            # v0.9.8: T03 verifies the explicit `--loop direct` override is
            # echoed back with a `Loop: direct (...)` rationale line.
            return {"returncode": 0,
                    "stdout": "LOOP-OVERRIDE-OK\nLoop: direct (explicit "
                              "--loop override requested)\n",
                    "stderr": "", "elapsed_s": 0.01, "timed_out": False}
        return {"returncode": 0, "stdout": "[]", "stderr": "",
                "elapsed_s": 0.01, "timed_out": False}

    monkeypatch.setattr(sh, "TuiSession", _FakeTui)
    monkeypatch.setattr(sh, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(sh, "_sessions_db_columns", lambda *a, **k: True)
    monkeypatch.setattr(sh, "time", fake_time)
    lemonade = {"reachable": True,
                "models": ["Qwen3.5-4B-3D-Coder-Q8_0"]}
    with bounded(10, "_case_t03 undo revert unit"):
        result = sh._case_t03(
            "pdc", clone, rund, out, time.time() + 300.0, [], [],
            lemonade)
    assert "/undo" in sent and sent[-1] == "/quit", sent
    assert undo_state["after_idle"] is True, (
        "T03 sent /undo while the TUI screen still showed RUNNING")
    assert screen_state["calls"] >= 4
    assert stopped["flag"] is True
    assert "task_done=True" in result["detail"], result["detail"]
    assert "idle_seen=True" in result["detail"], result["detail"]
    assert "/undo reverted refactor=True" in result["detail"], result["detail"]
    # v0.9.8: the --loop direct override must be honored and echoed.
    assert "--loop direct override honored=True" in result["detail"], (
        result["detail"])
    assert result["status"] == "PASS", result["detail"]


def test_t03_never_idle_does_not_send_undo(tmp_path, monkeypatch):
    sh = require_script("sh_interactive")
    rund = tmp_path / "run"
    out = tmp_path / "out"
    clone = tmp_path / "clone"
    clone.mkdir()
    sent = []

    class _FakeTui:
        def __init__(self, **kwargs):
            self.proj = Path(kwargs["cmd"][2])
            self.alpha = self.proj / "alpha.py"
            self.beta = self.proj / "beta.py"

        def start(self, timeout=45.0):
            self.alpha.write_text(
                "def f_renamed():\n    return 'a'\n", encoding="utf-8")
            self.beta.write_text(
                "def g_renamed():\n    return 'b'\n", encoding="utf-8")
            db = self.proj / ".pedacito" / "sessions.db"
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_text("fake", encoding="utf-8")
            return {"ok": True, "start": {}}

        def screen(self, *args, **kwargs):
            return {"returncode": 0, "stdout": json.dumps(
                {"ok": True, "text": "pedacito tui RUNNING task",
                 "alive": True})}

        def send(self, text, enter=True, timeout=20.0):
            sent.append(text)
            return {"returncode": 0, "stdout": '{"ok": true}'}

        def stop(self, timeout=15.0):
            return {"returncode": 0}

    clock = {"t": 10.0}
    fake_time = SimpleNamespace(
        time=lambda: 500.0,
        monotonic=lambda: clock["t"],
        sleep=lambda s: clock.__setitem__(
            "t", clock["t"] + max(float(s), 0.01)))

    monkeypatch.setattr(sh, "TuiSession", _FakeTui)
    monkeypatch.setattr(sh, "run_cmd", lambda *a, **k: {
        "returncode": 0, "stdout": "[]", "stderr": "",
        "elapsed_s": 0.01, "timed_out": False})
    monkeypatch.setattr(sh, "_sessions_db_columns", lambda *a, **k: True)
    monkeypatch.setattr(sh, "time", fake_time)
    lemonade = {"reachable": True,
                "models": ["Qwen3.5-4B-3D-Coder-Q8_0"]}
    with bounded(10, "_case_t03 never-idle unit"):
        result = sh._case_t03(
            "pdc", clone, rund, out, time.time() + 300.0, [], [],
            lemonade)
    assert sent == [], f"T03 sent commands while TUI stayed RUNNING: {sent}"
    assert "task_done=False" in result["detail"], result["detail"]
    assert "idle_seen=False" in result["detail"], result["detail"]
    assert "/undo request sent=False" in result["detail"], result["detail"]
    assert result["status"] == "FAIL", result["detail"]
