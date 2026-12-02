#!/usr/bin/env python3
"""Container entry point for reproducible Pedacito benchmark runs.

This file is intentionally stdlib-only. It forwards its arguments to the
installed ``pedacito bench`` CLI with an argv list (never a shell), a scrubbed
child environment from :func:`pedacito.safety.child_env`, and a hard timeout.
It never uploads anything; artifacts stay under ``$PEDC_BENCH_OUT`` (``/results``
in the image) for the caller to copy.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def _load_child_env() -> dict[str, str]:
    """Use the harness's environment scrubber; fall back to a minimal env."""
    root = Path(__file__).resolve().parents[1]
    if (root / "pedacito").is_dir():
        sys.path.insert(0, str(root))
    try:
        from pedacito import safety  # type: ignore
    except Exception:
        keep = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP",
                "LANG", "LC_ALL")
        return {key: os.environ[key] for key in keep if key in os.environ}
    return safety.child_env(extra={"PEDC_BENCH_IN_CONTAINER": "1"})


def _parse(argv: list[str]) -> tuple[list[str], Path, int]:
    parser = argparse.ArgumentParser(
        description="Run the Pedacito benchmark suite in a reproducible "
                    "container and leave its report under --out-dir.")
    parser.add_argument("bench_args", nargs=argparse.REMAINDER,
                        help="arguments passed to `pedacito bench` "
                             "(default: all --json --strict)")
    parser.add_argument("--out-dir", default=os.environ.get(
        "PEDC_BENCH_OUT", "/results"), metavar="DIR",
        help="benchmarks output root (default: $PEDC_BENCH_OUT or /results)")
    parser.add_argument("--timeout", type=int, default=7200, metavar="SEC",
                        help="hard wall-clock limit (default 7200)")
    parser.add_argument("--python", default=sys.executable, metavar="EXE",
                        help="Python interpreter used inside the image")
    known, rest = parser.parse_known_args(argv)
    return [*known.bench_args, *rest], Path(known.out_dir).expanduser(), \
        max(1, known.timeout)


def _command(python: str, out_dir: Path, extra: list[str]) -> list[str]:
    command = [python, "-m", "pedacito.cli", "bench"]
    if not extra:
        return [*command, "all", "--json", "--strict", "--dir",
                str(out_dir)]
    command.extend(extra)
    first = extra[0]
    needs_dir = first not in ("submit", "compare") and not any(
        item == "--scorecard" or item.startswith("--scorecard=")
        for item in extra)
    if needs_dir and "--dir" not in extra and "--out-dir" not in extra:
        command.extend(["--dir", str(out_dir)])
    return command


def main(argv: list[str] | None = None) -> int:
    extra, out_dir, timeout = _parse(list(sys.argv[1:] if argv is None else argv))
    out_dir.mkdir(parents=True, exist_ok=True)
    command = _command(sys.executable, out_dir, extra)
    env = _load_child_env()
    env["PEDC_BENCH_OUT"] = str(out_dir)
    print("+ " + " ".join(command), file=sys.stderr, flush=True)
    try:
        completed = subprocess.run(
            command, cwd=str(out_dir), env=env, shell=False, check=False,
            timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"benchmark timed out after {timeout}s", file=sys.stderr)
        return 124
    except FileNotFoundError as exc:
        print(f"cannot start benchmark: {exc}", file=sys.stderr)
        return 127
    print(f"artifacts: {out_dir}", file=sys.stderr)
    return int(completed.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
