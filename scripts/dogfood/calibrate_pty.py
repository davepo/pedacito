"""Calibrate one real /models interaction against a pip-installed local wheel.

python scripts/dogfood/calibrate_pty.py /path/to/venv/bin/python /path/to/pedacito.whl
Add --expect-model wrong to exercise the first-failure path.
"""
from __future__ import annotations

import argparse
import codecs
import errno
import hashlib
import json
import os
import pty
import re
import select
import subprocess
import tempfile
import time
from pathlib import Path

from tui_driver import VT100Screen, _echo_enabled, _set_winsize

PROBE = """
import importlib.metadata, json, pathlib, pedacito, sys
dist = importlib.metadata.distribution("pedacito")
origin = pathlib.Path(pedacito.__file__).resolve()
if origin != dist.locate_file("pedacito/__init__.py").resolve() or not origin.is_relative_to(sys.prefix):
    raise SystemExit(f"unexpected module origin: {origin}")
info = json.loads(dist.read_text("direct_url.json") or "{}")
print(json.dumps(dict(origin=str(origin), version=dist.version,
    sha256=info.get("archive_info", {}).get("hashes", {}).get("sha256"))))
"""


def interact(python, project, env, expected, report):
    master, slave = pty.openpty()
    screen = VT100Screen(24, 100)
    decoder = codecs.getincrementaldecoder("utf8")("replace")
    proc = None

    def wait_for(stage, pattern, timeout):
        report["stage"] = stage
        start = time.monotonic()
        deadline = start + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                raise TimeoutError(f"missing {pattern!r} after {timeout}s")
            data = os.read(master, 8192)
            if not data:
                raise EOFError("PTY closed")
            screen.feed(decoder.decode(data))
            match = re.search(pattern, screen.render())
            if match:
                report[stage + "_ms"] = round(1000 * (time.monotonic() - start), 2)
                return match

    try:
        _set_winsize(slave, 24, 100)
        proc = subprocess.Popen(
            [python, "-I", "-m", "pedacito", "tui", str(project)],
            cwd=project, env=env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        slave = None
        wait_for("prompt", r"pdc tui \(alpha\) >", 15)
        os.write(master, b"/models\r")
        match = wait_for("models", r"Active model: (\S+) \(profile alpha\)", 5)
        report["observed"] = match[0]
        if match[1] != expected:
            raise ValueError(f"expected model {expected!r}, got {match[1]!r}")
        report["stage"] = "quit"
        os.write(master, b"/quit\r")
        # Full-screen redraws can fill the PTY and block the child before exit.
        deadline = time.monotonic() + 5
        while (remaining := deadline - time.monotonic()) > 0:
            if not select.select([master], [], [], remaining)[0]:
                break
            try:
                data = os.read(master, 8192)
            except OSError as exc:
                if exc.errno != errno.EIO:  # Linux signals slave closure with EIO.
                    raise
                break
            if not data:
                break
            screen.feed(decoder.decode(data))
        report["returncode"] = proc.wait(timeout=max(0, deadline - time.monotonic()))
        report["echo_restored"] = _echo_enabled(master)
        if proc.returncode or not report["echo_restored"]:
            raise RuntimeError("unclean terminal exit")
    except Exception:
        report["frame"] = screen.render().strip()
        raise
    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        if slave is not None:
            os.close(slave)
        os.close(master)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("python", type=Path)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--expect-model", default="alpha-model")
    args = parser.parse_args()
    start = time.monotonic()
    report = {"stage": "identity", "ok": False}
    try:
        with tempfile.TemporaryDirectory(dir="/tmp/opencode", prefix="pty-") as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            env = dict(HOME=tmp, PATH=os.defpath, TERM="xterm-256color",
                       PEDACITO_CHECK_FOR_UPDATES="0")
            for name in ("CONFIG", "STATE", "CACHE", "DATA"):
                env[f"XDG_{name}_HOME"] = str(root / name)
            config = root / "CONFIG/pedacito/config.toml"
            config.parent.mkdir(parents=True)
            config.write_text(
                'default_profile = "alpha"\n[profiles.alpha]\n'
                'model = "alpha-model"\nbase_url = "http://127.0.0.1:1/v1"\n',
                encoding="utf8",
            )
            python = args.python.absolute()
            probe = subprocess.run([python, "-I", "-c", PROBE], env=env, cwd=project,
                                   capture_output=True, text=True, timeout=10)
            if probe.returncode:
                raise RuntimeError(probe.stderr.strip())
            report["identity"] = json.loads(probe.stdout)
            if report["identity"]["sha256"] != hashlib.sha256(args.wheel.read_bytes()).hexdigest():
                raise ValueError("installed archive hash differs from supplied wheel")
            interact(python, project, env, args.expect_model, report)
            report.update(ok=True, stage="complete")
    except Exception as exc:
        report["error"] = str(exc)
    report["elapsed_ms"] = round(1000 * (time.monotonic() - start), 2)
    print(json.dumps(report))
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
