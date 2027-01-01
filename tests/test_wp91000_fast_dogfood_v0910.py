#!/usr/bin/env python3
"""WP-91000 negative-control tests for the Plan 11 v0.9.10 dogfood harness.

Fast (stdlib + pytest only, loopback networking at most, no GPU, no Chrome,
no live drivers).  Proves the v0.9.10 Plan 11 harness/negative-control
contracts:

* ``evidence.py`` (reference dogfood-regression-evidence library) fails
  closed with SystemExit / non-zero CLI exit on a mismatched manifest.json
  ``shared_venv`` and ``evidence.final_wheel_sha256`` vs the run/expected
  ``wheel.sha256``; a clean synchronized manifest verifies cleanly.  Driven
  on synthetic temp evidence-library copies (the real evidence dirs are
  never mutated), via both the imported module and the CLI.  Missing/stale
  pointer fields fail closed too.
* ``scripts/dogfood/fast_runner.py`` manifest validation helpers
  (``validate_manifest_consistency``, ``assert_manifest_consistency``,
  ``find_manifest``) fail closed on stale pointers and pass a clean
  manifest; preflight/execute integration is exercised with a stubbed
  preflight (and the real preflight fail-closed path with a stubbed
  scratch check).
* Mobile view-only bypass fails fast: the R3-010-mobile-pair /
  R9-010-mobile-presets lane contracts are driven against the real
  ``pedacito.remote_server`` / ``pedacito.gui.core`` modules - direct
  API/desktop-view bypass refusal, stale-revision/replay/consumed-request
  rejection, hard-forbidden capabilities, zero-TTL fail-closed grants,
  host lock and instant revocation - plus the lanes_nongpu registration
  source contract.
* OTP/magic-link ingress strip and unauthorized external/public IP refusal
  negative controls fire: the real ``pedacito.security`` /
  ``security_mode`` / ``security_lan`` ingress filter + scan logic is
  driven (OTP/magic-link/reset-link strip, benign preserved, public-target
  refusal with zero network calls, CLI rc=2, baseline/export/remediation
  consent contracts) alongside the R6-010-security-mode lane registration.
* Case registration/contracts: gate0 R1-010-fit-onboard + GATE0_CASE_IDS,
  lanes_nongpu all Sec.2H IDs with a working ``--case`` filter, lane_gpu_visual
  dry-run plan (R3-010-visual-debug, mobile PWA 375x812, R13-010-newuser
  hint-free + 4B-only boundary) with MODEL_LOAD_BUDGET == 2 and v099 cases
  preserved, sh_interactive I05 prior wheel 0.9.9 + exact sha prefix,
  sh_orchestrated v0.9.10 assertions/validators with O01-O05 preserved,
  and the R12-010-manifest-seal lane check contract.
* Release metadata 0.9.10 consistency (pyproject/__init__/sw.js/CHANGELOG/
  README EN-ES/docs v0.9.10 sections), EN/ES + 7-locale parity spot checks
  and license hygiene with no regressions.

ASCII-only and cp1252-safe by construction.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import inspect
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
DOGFOOD = REPO / "scripts" / "dogfood"
EVIDENCE_SRC = Path(
    "/mnt/hdd/projects/reference/cross-version/dogfooding_reference/"
    "dogfood-regression-evidence/evidence.py")

sys.path.insert(0, str(REPO))

# Product modules driven directly (pure Python; loopback at most).  The same
# imports the lanes_nongpu R6/R3/R9 probes drive inside the installed wheel.
import pedacito.config as config_mod  # noqa: E402
from pedacito import i18n  # noqa: E402
from pedacito import qr_svg  # noqa: E402
from pedacito import remote_server as rs  # noqa: E402
from pedacito import security  # noqa: E402
from pedacito import security_lan  # noqa: E402
from pedacito import security_mode  # noqa: E402
from pedacito.gui import core as gui_core  # noqa: E402

_LOADED: dict = {}

# The published v0.9.9 wheel SHA-256 prefix pinned by Plan 11 Sec.2H for the
# I05 upgrade drill (sh_interactive PRIOR_WHEEL_SHA256_PREFIX).
PRIOR_099_SHA_PREFIX = (
    "b38feb9ebd109bfe8026fe546e7a7f4e0571c0e304851ce362a07e6fed53abb0")
STALE_SHA = "f" * 64


def load_script(name: str):
    """Import ``scripts/dogfood/<name>.py`` by path (cached per process)."""
    if name in _LOADED:
        return _LOADED[name]
    path = DOGFOOD / f"{name}.py"
    assert path.is_file(), f"script not landed yet: {path}"
    spec = importlib.util.spec_from_file_location(f"wp91000_{name}", path)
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


def script_source(name: str) -> str:
    return (DOGFOOD / f"{name}.py").read_text(encoding="utf-8",
                                              errors="replace")


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


# =========================================================================
# 1. evidence.py fail-closed manifest seal (synthetic temp library copies)
# =========================================================================
requires_evidence_src = pytest.mark.skipif(
    not EVIDENCE_SRC.is_file(),
    reason="reference evidence.py library not available on this host")


def _synthetic_wheel(lib: Path):
    """One synthetic wheel + matching/stale venv dirs inside the temp lib."""
    wheel = lib / "pedacito-0.9.10-py3-none-any.whl"
    wheel.write_bytes(b"wp91000 synthetic wheel payload\n")
    sha = hashlib.sha256(wheel.read_bytes()).hexdigest()
    good = lib / f"shared-venv-{sha[:12]}"
    good.mkdir(exist_ok=True)
    bad = lib / f"shared-venv-{STALE_SHA[:12]}"
    bad.mkdir(exist_ok=True)
    return wheel, sha, good, bad


@pytest.fixture
def evidence_lib(tmp_path):
    """A synthetic copy of the evidence library rooted at a temp dir.

    ``evidence.py`` computes ``ROOT`` from ``__file__`` at import time, so the
    copied module and every CLI invocation below only ever touch the temp
    library - the real evidence dirs are never read-modified.
    """
    if not EVIDENCE_SRC.is_file():
        pytest.skip("reference evidence.py library not available")
    lib = tmp_path / "evidence-lib"
    lib.mkdir()
    script = lib / "evidence.py"
    shutil.copy2(EVIDENCE_SRC, script)
    script.chmod(0o700)
    spec = importlib.util.spec_from_file_location("wp91000_evidence", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    assert module.ROOT == lib, "evidence ROOT must be the synthetic temp lib"
    wheel, sha, good, bad = _synthetic_wheel(lib)
    return SimpleNamespace(lib=lib, script=script, module=module,
                           wheel=wheel, sha=sha, good_venv=good,
                           bad_venv=bad)


def _evidence_cli(evidence_lib, *args, timeout=30):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, str(evidence_lib.script), *map(str, args)],
        cwd=str(evidence_lib.lib), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)


def _evidence_run(evidence_lib):
    """init + start + report.md; returns the run dir (unsealed)."""
    p = _evidence_cli(evidence_lib, "init", "0.9.10")
    assert p.returncode == 0, p.stderr
    release = Path(p.stdout.strip().splitlines()[-1].strip())
    assert release.name == "v0.9.10-dogfood-results"
    p = _evidence_cli(evidence_lib, "start", "0.9.10", "rounds",
                      evidence_lib.sha, "R12-010-manifest-seal")
    assert p.returncode == 0, p.stderr
    run = Path(p.stdout.strip().splitlines()[-1].strip())
    (run / "report.md").write_text("# synthetic manifest seal lane\n",
                                   encoding="utf-8")
    return run


def _clean_manifest(evidence_lib, run: Path) -> dict:
    return {
        "release": "v0.9.10",
        "version": "0.9.10",
        "branch": "dev/v0.9.10",
        "wheel": {"filename": evidence_lib.wheel.name,
                  "sha256": evidence_lib.sha,
                  "path": str(evidence_lib.wheel)},
        "shared_venv": str(evidence_lib.good_venv),
        "qualification_wheel_sha256": evidence_lib.sha,
        "evidence": {"final_wheel_sha256": evidence_lib.sha,
                     "stage_a": str(run), "stage_b": str(run),
                     "stage_c": str(run), "stage_d": str(run),
                     "stage_d_orchestrated": str(run)},
    }


def _write_manifest(evidence_lib, obj: dict, where: Path | None = None):
    target = where or (evidence_lib.lib / "manifest.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


@requires_evidence_src
def test_evidence_clean_synchronized_manifest_verifies(evidence_lib):
    ev = evidence_lib.module
    run = _evidence_run(evidence_lib)
    clean = _clean_manifest(evidence_lib, run)
    mpath = _write_manifest(evidence_lib, clean)

    # imported module: a clean synchronized manifest verifies cleanly
    summary = ev.check_manifest_consistency(mpath, evidence_lib.sha)
    assert summary["wheel_sha256"] == evidence_lib.sha
    assert summary["final_wheel_sha256"] == evidence_lib.sha
    assert summary["shared_venv"] == str(evidence_lib.good_venv)
    # public alias exists
    assert ev.validate_manifest_consistency is ev.check_manifest_consistency

    # CLI: unsealed check passes, then seal + verify pass
    p = _evidence_cli(evidence_lib, "check", run, "0.9.10", "rounds",
                      evidence_lib.sha, "R12-010-manifest-seal")
    assert p.returncode == 0, p.stderr
    p = _evidence_cli(evidence_lib, "seal", run)
    assert p.returncode == 0, p.stderr
    assert "Verified" in p.stdout
    p = _evidence_cli(evidence_lib, "verify", run)
    assert p.returncode == 0, p.stderr

    # a manifest inside the run dir itself is honored as well
    run_manifest = _write_manifest(evidence_lib, clean,
                                   where=run / "manifest.json")
    summary = ev.check_manifest_consistency(run_manifest, evidence_lib.sha)
    assert summary["wheel_sha256"] == evidence_lib.sha


@requires_evidence_src
def test_evidence_fails_closed_on_shared_venv_mismatch(evidence_lib):
    ev = evidence_lib.module
    run = _evidence_run(evidence_lib)
    clean = _clean_manifest(evidence_lib, run)
    mpath = _write_manifest(evidence_lib, clean)
    _evidence_cli(evidence_lib, "seal", run)

    # shared_venv pointing at a venv of a different wheel -> SystemExit
    bad_shared = json.loads(json.dumps(clean))
    bad_shared["shared_venv"] = str(evidence_lib.bad_venv)
    _write_manifest(evidence_lib, bad_shared)
    with pytest.raises(SystemExit) as excinfo:
        ev.check_manifest_consistency(mpath, evidence_lib.sha)
    text = str(excinfo.value)
    assert "shared_venv" in text and "stale pointer" in text, text

    # CLI verify on the same corrupted manifest -> non-zero exit
    p = _evidence_cli(evidence_lib, "verify", run)
    assert p.returncode != 0
    assert "shared_venv" in (p.stdout + p.stderr)

    # a venv that actually installs a DIFFERENT wheel (direct_url.json
    # provenance) is refused even when its directory name looks right
    venv2 = evidence_lib.lib / "stale-provenance-venv"
    dist = venv2 / "lib" / "python3.12" / "site-packages" / \
        "pedacito-0.9.10.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "direct_url.json").write_text(json.dumps({
        "archive_info": {"hashes": {"sha256": STALE_SHA}}}),
        encoding="utf-8")
    bad_provenance = json.loads(json.dumps(clean))
    bad_provenance["shared_venv"] = str(venv2)
    _write_manifest(evidence_lib, bad_provenance)
    with pytest.raises(SystemExit) as excinfo:
        ev.check_manifest_consistency(mpath, evidence_lib.sha)
    assert "installs wheel" in str(excinfo.value)

    # restoring the clean control verifies cleanly again
    _write_manifest(evidence_lib, clean)
    p = _evidence_cli(evidence_lib, "verify", run)
    assert p.returncode == 0, p.stderr


@requires_evidence_src
def test_evidence_fails_closed_on_final_wheel_sha_mismatch(evidence_lib):
    ev = evidence_lib.module
    run = _evidence_run(evidence_lib)
    clean = _clean_manifest(evidence_lib, run)
    mpath = _write_manifest(evidence_lib, clean)
    _evidence_cli(evidence_lib, "seal", run)

    # evidence.final_wheel_sha256 stale vs wheel.sha256 -> SystemExit
    bad_evidence = json.loads(json.dumps(clean))
    bad_evidence["evidence"]["final_wheel_sha256"] = STALE_SHA
    _write_manifest(evidence_lib, bad_evidence)
    with pytest.raises(SystemExit) as excinfo:
        ev.check_manifest_consistency(mpath, evidence_lib.sha)
    text = str(excinfo.value)
    assert "final_wheel_sha256" in text and "stale pointer" in text, text

    p = _evidence_cli(evidence_lib, "verify", run)
    assert p.returncode != 0
    assert "final_wheel_sha256" in (p.stdout + p.stderr)

    # the wheel.sha256 pointer itself disagreeing with the run sha fails too
    bad_wheel = json.loads(json.dumps(clean))
    bad_wheel["wheel"]["sha256"] = STALE_SHA
    _write_manifest(evidence_lib, bad_wheel)
    with pytest.raises(SystemExit) as excinfo:
        ev.check_manifest_consistency(mpath, evidence_lib.sha)
    assert "wheel.sha256 mismatch" in str(excinfo.value)

    _write_manifest(evidence_lib, clean)
    p = _evidence_cli(evidence_lib, "verify", run)
    assert p.returncode == 0, p.stderr


@requires_evidence_src
def test_evidence_fails_closed_on_missing_or_stale_fields(evidence_lib):
    ev = evidence_lib.module
    run = _evidence_run(evidence_lib)
    clean = _clean_manifest(evidence_lib, run)
    mpath = _write_manifest(evidence_lib, clean)

    def expect_exit(mutate, token: str):
        obj = json.loads(json.dumps(clean))
        mutate(obj)
        _write_manifest(evidence_lib, obj)
        with pytest.raises(SystemExit) as excinfo:
            ev.check_manifest_consistency(mpath, evidence_lib.sha)
        assert token in str(excinfo.value), str(excinfo.value)

    # missing evidence object / missing final_wheel_sha256
    expect_exit(lambda o: o.pop("evidence"), "evidence")
    expect_exit(lambda o: o["evidence"].pop("final_wheel_sha256"),
                "final_wheel_sha256")
    # missing/empty shared_venv
    expect_exit(lambda o: o.pop("shared_venv"), "shared_venv")
    expect_exit(lambda o: o.__setitem__("shared_venv", "  "), "shared_venv")
    # malformed sha fields fail closed
    expect_exit(lambda o: o["evidence"].__setitem__(
        "final_wheel_sha256", "f" * 63), "final_wheel_sha256")
    expect_exit(lambda o: o["wheel"].__setitem__("sha256", "ZZ" + "f" * 62),
                "wheel.sha256")
    # an invalid expected sha is refused before anything else
    with pytest.raises(SystemExit):
        ev.check_manifest_consistency(mpath, "not-a-sha")

    # a sibling wheel.sha256 file disagreeing fails closed
    (evidence_lib.lib / "wheel.sha256").write_text(STALE_SHA + "\n",
                                                   encoding="utf-8")
    with pytest.raises(SystemExit) as excinfo:
        ev.check_manifest_consistency(mpath, evidence_lib.sha)
    assert "wheel.sha256" in str(excinfo.value)
    # ... and a file with two SHAs is ambiguous -> fail closed
    (evidence_lib.lib / "wheel.sha256").write_text(
        evidence_lib.sha + "\n" + STALE_SHA + "\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        ev.check_manifest_consistency(mpath, evidence_lib.sha)
    (evidence_lib.lib / "wheel.sha256").unlink()

    # a missing manifest is refused, never silently skipped
    with pytest.raises(SystemExit):
        ev.check_manifest_consistency(evidence_lib.lib / "absent.json",
                                      evidence_lib.sha)
    # a linked manifest is refused
    link = evidence_lib.lib / "link-manifest.json"
    try:
        link.symlink_to(mpath)
    except OSError:
        pytest.skip("symlinks unavailable on this filesystem")
    with pytest.raises(SystemExit) as excinfo:
        ev.check_manifest_consistency(link, evidence_lib.sha)
    assert "linked" in str(excinfo.value)


@requires_evidence_src
def test_evidence_cli_start_validates_inputs(evidence_lib):
    # invalid wheel sha / invalid case id fail closed at the CLI boundary
    p = _evidence_cli(evidence_lib, "start", "0.9.10", "rounds", "deadbeef",
                      "R12-010-manifest-seal")
    assert p.returncode != 0
    p = _evidence_cli(evidence_lib, "start", "0.9.10", "rounds",
                      evidence_lib.sha, "../escape")
    assert p.returncode != 0
    p = _evidence_cli(evidence_lib, "init", "0910")
    assert p.returncode != 0


# =========================================================================
# 2. fast_runner manifest validation helpers + preflight/execute integration
# =========================================================================
def _fr_wheel_env(tmp_path: Path):
    wheel = tmp_path / "pedacito-0.9.10-py3-none-any.whl"
    wheel.write_bytes(b"wp91000 fast_runner synthetic wheel\n")
    sha = hashlib.sha256(wheel.read_bytes()).hexdigest()
    good = tmp_path / f"shared-venv-{sha[:12]}"
    good.mkdir(exist_ok=True)
    return wheel, sha, good


def _fr_manifest(fr, tmp_path: Path, *, sha: str, good: Path,
                 wheel_sha: str | None = None, final_sha: str | None = None,
                 where: Path | None = None) -> Path:
    obj = {
        "wheel": {"sha256": wheel_sha or sha},
        "shared_venv": str(good),
        "evidence": {"final_wheel_sha256": final_sha or sha},
    }
    target = where or (tmp_path / "manifest.json")
    target.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    return target


def test_fast_runner_manifest_helpers_clean_and_fail_closed(tmp_path):
    fr = load_script("fast_runner")
    wheel, sha, good = _fr_wheel_env(tmp_path)
    mp = _fr_manifest(fr, tmp_path, sha=sha, good=good)

    # clean synchronized manifest passes
    ok, detail = fr.validate_manifest_consistency(mp, sha)
    assert ok is True, detail
    assert sha[:12] in detail
    # validator aliases are the same callable
    assert fr.check_manifest_consistency is fr.validate_manifest_consistency
    assert fr.verify_manifest_consistency is fr.validate_manifest_consistency
    assert fr.validate_manifest is fr.validate_manifest_consistency
    assert fr.validate_manifest_wheel_hashes \
        is fr.validate_manifest_consistency

    # assert helper: returns detail on clean, raises on mismatch
    assert fr.assert_manifest_consistency(mp, sha)
    with pytest.raises(RuntimeError, match="stale pointer"):
        fr.assert_manifest_consistency(mp, STALE_SHA)

    # stale wheel.sha256 pointer vs expected
    _fr_manifest(fr, tmp_path, sha=sha, good=good, wheel_sha=STALE_SHA)
    ok, detail = fr.validate_manifest_consistency(mp, sha)
    assert ok is False and "wheel.sha256 mismatch" in detail, detail

    # stale evidence.final_wheel_sha256 pointer
    _fr_manifest(fr, tmp_path, sha=sha, good=good, final_sha=STALE_SHA)
    ok, detail = fr.validate_manifest_consistency(mp, sha)
    assert ok is False and "final_wheel_sha256 mismatch" in detail, detail

    # missing shared_venv / missing evidence fail closed (clean base again)
    _fr_manifest(fr, tmp_path, sha=sha, good=good)
    obj = json.loads(mp.read_text(encoding="utf-8"))
    obj.pop("shared_venv")
    mp.write_text(json.dumps(obj), encoding="utf-8")
    ok, detail = fr.validate_manifest_consistency(mp, sha)
    assert ok is False and "shared_venv" in detail, detail
    obj.pop("evidence")
    mp.write_text(json.dumps(obj), encoding="utf-8")
    ok, detail = fr.validate_manifest_consistency(mp, sha)
    assert ok is False and "evidence" in detail, detail

    # explicit shared_venv kwarg mismatch fails closed
    _fr_manifest(fr, tmp_path, sha=sha, good=good)
    ok, detail = fr.validate_manifest_consistency(
        mp, sha, shared_venv=str(tmp_path / "other-venv"))
    assert ok is False and "shared_venv mismatch" in detail, detail
    ok, detail = fr.validate_manifest_consistency(mp, sha, shared_venv=str(good))
    assert ok is True, detail

    # the venv's own direct_url.json provenance is honored when present
    dist = good / "lib" / "python3.12" / "site-packages" / \
        "pedacito-0.9.10.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "direct_url.json").write_text(json.dumps({
        "archive_info": {"hashes": {"sha256": STALE_SHA}}}),
        encoding="utf-8")
    ok, detail = fr.validate_manifest_consistency(mp, sha)
    assert ok is False and "installs wheel" in detail, detail
    (dist / "direct_url.json").write_text(json.dumps({
        "archive_info": {"hashes": {"sha256": sha}}}), encoding="utf-8")
    ok, detail = fr.validate_manifest_consistency(mp, sha)
    assert ok is True, detail

    # sibling wheel.sha256 file agreement/disagreement
    sha_file = tmp_path / "wheel.sha256"
    sha_file.write_text(sha + "\n", encoding="utf-8")
    ok, _ = fr.validate_manifest_consistency(mp, sha,
                                             wheel_sha_files=(sha_file,))
    assert ok is True
    sha_file.write_text(STALE_SHA + "\n", encoding="utf-8")
    ok, detail = fr.validate_manifest_consistency(mp, sha,
                                                  wheel_sha_files=(sha_file,))
    assert ok is False and "wheel.sha256 mismatch" in detail, detail
    sha_file.unlink()

    # invalid expected sha / missing manifest / linked manifest fail closed
    ok, detail = fr.validate_manifest_consistency(mp, "nope")
    assert ok is False and "invalid expected" in detail, detail
    ok, detail = fr.validate_manifest_consistency(tmp_path / "absent.json",
                                                  sha)
    assert ok is False and "missing" in detail, detail
    link = tmp_path / "link.json"
    try:
        link.symlink_to(mp)
    except OSError:
        pass
    else:
        ok, detail = fr.validate_manifest_consistency(link, sha)
        assert ok is False and "linked" in detail, detail


def test_fast_runner_find_manifest(tmp_path):
    fr = load_script("fast_runner")
    assert fr.find_manifest(tmp_path / "nonexistent") is None
    mp = _fr_manifest(fr, tmp_path, sha="a" * 64,
                      good=tmp_path / "venv-placeholder")
    # a directory resolves to its manifest.json child ...
    assert fr.find_manifest(tmp_path) == mp
    # ... and an explicit manifest path is honored directly
    assert fr.find_manifest(mp) == mp
    # first hit wins across multiple candidate paths
    other = tmp_path / "sub"
    other.mkdir()
    mp2 = _fr_manifest(fr, other, sha="b" * 64, good=tmp_path / "v2",
                       where=other / "manifest.json")
    assert fr.find_manifest(other, tmp_path) == mp2


def _fr_namespace(tmp_path: Path, stage: str, *, manifest=None):
    return SimpleNamespace(
        wheel="", scratch_root=str(tmp_path / "scratch"),
        expected_version="", expected_sha256="", min_free_gb=15.0,
        shared_venv=None, run_dir=None, stage=stage, no_evidence=True,
        json=True, negative_control="", lanes_timeout=120.0,
        gate0_timeout=120.0, prior_wheel="", lemonade_offline=None,
        manifest=manifest)


def test_fast_runner_execute_manifest_integration_stubbed(tmp_path,
                                                           monkeypatch):
    """The execute path independently verifies manifest pointers even when
    preflight was replaced/stubbed (fail closed on stale wheel hashes)."""
    fr = load_script("fast_runner")
    monkeypatch.delenv("PEDACITO_MANIFEST", raising=False)
    monkeypatch.chdir(tmp_path)
    wheel, sha, good = _fr_wheel_env(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    _fr_manifest(fr, scratch, sha=sha, good=good)

    stub = {
        "ok": True, "run_dir": str(tmp_path / "run"), "pdc": "pdc",
        "python": sys.executable, "version": "0.9.10", "wheel_sha256": sha,
        "shared_venv": None, "evidence_dir": "",
    }
    monkeypatch.setattr(fr, "preflight",
                        lambda wheel, scratch, **kw: dict(stub))

    # clean manifest: the execute path passes and the stage runs
    rc, res = fr.execute_stages(_fr_namespace(tmp_path, "preflight"))
    assert rc == 0 and res.get("ok") is True, res

    # stale pointer: the execute path fails closed before any stage runs
    _fr_manifest(fr, scratch, sha=sha, good=good, final_sha=STALE_SHA)
    with pytest.raises(RuntimeError, match="stale pointer"):
        fr.execute_stages(_fr_namespace(tmp_path, "preflight"))

    # an explicit missing manifest is refused outright
    with pytest.raises(RuntimeError, match="manifest.json not found"):
        fr.execute_stages(_fr_namespace(
            tmp_path, "preflight",
            manifest=str(tmp_path / "missing-manifest.json")))

    # manifest present but no wheel SHA available anywhere -> fail closed
    _fr_manifest(fr, scratch, sha=sha, good=good)
    stub_nosha = dict(stub)
    stub_nosha["wheel_sha256"] = ""
    monkeypatch.setattr(fr, "preflight",
                        lambda wheel, scratch, **kw: dict(stub_nosha))
    with pytest.raises(RuntimeError, match="no wheel SHA-256 available"):
        fr.execute_stages(_fr_namespace(tmp_path, "preflight"))


def test_fast_runner_real_preflight_manifest_fail_closed(tmp_path,
                                                          monkeypatch):
    """The real preflight validates manifest pointers before any venv build."""
    fr = load_script("fast_runner")
    monkeypatch.delenv("PEDACITO_MANIFEST", raising=False)
    monkeypatch.chdir(tmp_path)
    # pytest tmp_path lives on tmpfs, which check_scratch refuses by design;
    # stub only the scratch acceptance so the manifest logic is exercised.
    monkeypatch.setattr(
        fr, "check_scratch",
        lambda path, min_free_gb=15.0: {
            "free_gb": 999.0, "min_free_gb": float(min_free_gb),
            "disk_backed": True, "fstype": "ext4", "mountpoint": "/"})
    wheel = tmp_path / "wheel.whl"
    wheel.write_bytes(b"x")
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    def call(**kw):
        return fr.preflight(str(wheel), str(scratch),
                            expected_version="", expected_sha256="",
                            min_free_gb=15.0, shared_venv=None, run_dir=None,
                            stage="preflight", no_evidence=True, **kw)

    # explicit manifest that does not exist -> fail closed
    with pytest.raises(RuntimeError, match="manifest.json not found"):
        call(manifest=str(tmp_path / "missing-manifest.json"))

    # stale manifest discovered in the scratch dir -> fail closed before the
    # shared venv is ever built
    s2 = tmp_path / "s2"
    s2.mkdir()
    wheel2, sha2, good2 = _fr_wheel_env(s2)
    scratch2 = s2 / "scratch"
    scratch2.mkdir()
    _fr_manifest(fr, scratch2, sha=sha2, good=good2, final_sha=STALE_SHA)
    with pytest.raises(RuntimeError, match="stale pointer"):
        fr.preflight(str(wheel2), str(scratch2), expected_version="",
                     expected_sha256="", min_free_gb=15.0, shared_venv=None,
                     run_dir=None, stage="preflight", no_evidence=True)


# =========================================================================
# 3. Mobile view-only bypass / stale-replay / revocation (real modules)
# =========================================================================
@pytest.fixture
def remote_manager(tmp_path, monkeypatch):
    """A real RemoteManager (the R3/R9 lane backend) with a private config."""
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "cfg" / "config.toml")
    monkeypatch.delenv("PEDACITO_MANIFEST", raising=False)
    return rs.RemoteManager(token_ttl_s=3600)


def _pair(manager, name="phone"):
    issued = manager.pairing.pair(manager.pairing.issue_code(),
                                 device_name=name)
    assert issued is not None
    return issued


class _FakeHandler:
    """Minimal handler stand-in for :meth:`RemoteManager.guard`."""

    def __init__(self, path, ip="127.0.0.1", headers=None):
        self.path = path
        self.client_address = (ip, 5555)
        self.headers = headers or {}


def _auth_headers(token, csrf=None):
    h = {"Authorization": "Bearer " + token}
    if csrf:
        h["X-Pedacito-CSRF"] = csrf
    return h


def _svg_modules(svg_text, border=4):
    segs = re.findall(r"M(\d+) (\d+)h(\d+)v(\d+)h-(\d+)z", svg_text)
    pts = set()
    for rx, ry, sh, sv, bh in segs:
        if sh == sv == bh:
            scale = int(sh)
            pts.add((int(rx) // scale - border, int(ry) // scale - border))
    return pts


def test_mobile_pair_code_address_only_and_view_only_default(remote_manager):
    """R3-010: address-only QR/URLs (never the pairing code), honest TLS
    guidance with zero bypass phrases, view-only default pairing."""
    manager = remote_manager
    manager.configure_network(host="127.0.0.1", port=8756, scheme="http")
    status, pc = manager.handle_pair_code({}, lang="en")
    assert status == 200
    code = str(pc.get("code") or "")
    assert re.fullmatch(r"\d{6}", code), code
    urls = [pc.get("primary_url"), pc.get("manual_url")] + \
        [e.get("url") for e in (pc.get("addresses") or [])]
    assert urls and all(isinstance(u, str) for u in urls)
    for u in urls:
        assert u.startswith(("http://", "https://"))
        low = u.lower()
        assert "?" not in u
        for leak in ("pair=", "code=", "token", "csrf", "secret"):
            assert leak not in low, u
        assert not code or code not in u, "pairing code must never be in URL"
    svg = pc.get("qr_svg") or ""
    assert svg.startswith("<svg") and "<script" not in svg.lower()
    assert "pair=" not in svg.lower()
    assert not code or code not in svg, "pairing code must never be in the QR"
    painted = _svg_modules(svg)
    expected = {(x, y)
                for y, row in enumerate(qr_svg.qr_matrix(pc.get(
                    "primary_url", ""))) for x, v in enumerate(row) if v}
    assert painted and painted == expected, "QR must encode exactly the URL"
    # honest TLS guidance EN/ES with zero browser-warning bypass phrases
    tls_en = rs.tls_guidance_text("en")
    tls_es = rs.tls_guidance_text("es")
    bypass = ("ignore the warning", "click through", "continue anyway",
              "proceed anyway", "accept the risk", "puedes ignorar")
    assert "certificate" in tls_en.lower() and "mkcert" in tls_en
    assert "tailscale" in tls_en.lower()
    assert "certificado" in tls_es.lower()
    blob = (tls_en + tls_es).lower()
    assert not any(p in blob for p in bypass)
    assert (pc.get("tls") or {}).get("guidance")

    # pairing defaults to the strict view-only preset with zero capabilities
    issued = _pair(manager)
    assert issued.get("preset") == "view_only"
    assert issued.get("read_only") is True
    assert issued.get("capabilities") == []
    assert issued.get("device_id")


def test_mobile_view_only_direct_api_bypass_refused(remote_manager):
    """R3-010: direct API calls with a valid bearer+CSRF are refused 403 on
    every mutation route and on permission responses; the desktop-view
    preference switch never grants capabilities."""
    manager = remote_manager
    issued = _pair(manager)
    token = issued["token"]
    csrf = manager.token_store.csrf_for(token)
    headers = _auth_headers(token, csrf)

    # direct handle_permission with a real device token context -> 403
    manager._local.token = token
    status, body = manager.handle_permission(
        {"id": "req-direct", "decision": "allow_once"})
    assert status == 403
    assert "permission responses are disabled" in body["detail"]

    # the permission route through the guard -> 403 read-only
    guard = manager.guard(_FakeHandler("/api/remote/permission",
                                       headers=headers), "POST")
    assert guard is not None and guard[0] == 403
    assert "read-only" in json.dumps(guard[1]).lower()

    # every mutation route stays 403 read-only for a view-only device
    mutations = [
        ("POST", "/api/settings/theme"), ("POST", "/api/runner/exec"),
        ("POST", "/api/git/commit"), ("POST", "/api/project"),
        ("POST", "/api/run"), ("POST", "/api/stop"),
        ("PUT", "/api/settings"), ("PATCH", "/api/settings"),
        ("DELETE", "/api/settings"),
    ]
    for method, path in mutations:
        guard = manager.guard(_FakeHandler(path, headers=headers), method)
        assert guard is not None, f"{method} {path} bypassed the gate"
        assert guard[0] == 403, (method, path, guard)
        assert "read-only" in json.dumps(guard[1]).lower(), (method, path)

    # self-revocation remains the one allowed escape hatch
    assert manager.guard(
        _FakeHandler("/api/remote/revoke", headers=headers), "POST") is None
    # ... and after it the token is dead
    status, body = manager.handle_revoke({})
    assert status == 200 and body.get("revoked") is True
    assert manager.token_store.device_for_token(token) is None


def test_mobile_desktop_view_bypass_refusal_source_contract():
    """R3-010 desktop_bypass_ok + R9-010 storage_ok + static-shell contract:
    the mobile view-mode preference is purely local (no fetch, no /api/, no
    token/csrf), the static mobile shell never POSTs model/runner endpoints,
    and there is no offline approval queue or sensitive persistent cache."""
    mobile_js = (REPO / "pedacito" / "gui" / "static" / "views"
                 / "mobile.js").read_text(encoding="utf-8")
    idx = mobile_js.find("export function setViewModePref")
    assert idx >= 0, "mobile.js must expose setViewModePref"
    seg = mobile_js[idx:idx + 400].lower()
    assert "fetch(" not in seg and "/api/" not in seg
    assert "token" not in seg and "csrf" not in seg
    # static mobile shell: GET-only data paths, zero model/runner endpoints
    paths = re.findall(r"PDC\.api\(\s*'([^']+)'", mobile_js)
    assert paths, "mobile.js must call PDC.api"
    forbidden_prefixes = ("/api/chat", "/api/ask", "/api/runner", "/api/run",
                          "/api/model", "/api/completions", "/api/generate")
    assert not any(p.startswith(forbidden_prefixes) for p in paths), paths
    # no offline approval queue / sensitive persistent browser cache
    low = mobile_js.lower()
    assert "indexeddb" not in low
    assert "sessionstorage" not in low
    assert "approvalqueue" not in low.replace("_", "").replace("-", "")
    assert "mobileMutationsBlocked" in mobile_js
    assert "mobileSafety.offline" in mobile_js
    assert "host_locked" in mobile_js


def test_mobile_grant_presets_hard_forbidden_and_ttl(remote_manager):
    """R9-010: presets/hard-forbidden maps, loopback-local grant admin,
    bounded time-limited grants and zero-TTL fail-closed."""
    manager = remote_manager
    presets = rs.GRANT_PRESETS
    assert set(presets) == {"view_only", "pause_approve", "followup_approve"}
    assert presets["view_only"]["label"] == "View Only"
    assert presets["view_only"]["capabilities"] == []
    assert presets["pause_approve"]["label"] == "Pause & Approve Diffs"
    assert set(presets["pause_approve"]["capabilities"]) == {
        "pause", "stop", "approve_diff", "reject_diff",
        "approve_permission", "reject_permission"}
    assert presets["followup_approve"]["label"] == "Follow-up + Approve"
    assert set(presets["followup_approve"]["capabilities"]) == \
        set(presets["pause_approve"]["capabilities"]) | {"followup_prompt"}
    assert rs.normalize_grant_preset("view-only") == "view_only"
    assert rs.normalize_grant_preset("Pause & Approve Diffs") == \
        "pause_approve"
    assert rs.normalize_grant_preset("follow-up + approve") == \
        "followup_approve"
    assert rs.normalize_grant_preset("nonsense") is None
    forbidden = rs.GRANT_HARD_FORBIDDEN
    for cap in ("blanket_approve", "credentials", "policy_edit",
                "budget_raise", "unrestricted_shell", "shell", "write_file",
                "git_commit", "git_push", "settings_write"):
        assert cap in forbidden, cap
    assert all(not (set(s["capabilities"]) & forbidden)
               for s in presets.values())

    issued = _pair(manager)
    dev_id = issued["device_id"]
    token = issued["token"]

    # grant-device is loopback-local admin only, even with a valid token
    remote_guard = manager.guard(
        _FakeHandler("/api/remote/grant-device", ip="192.168.1.50",
                     headers=_auth_headers(token)), "POST")
    assert remote_guard is not None and remote_guard[0] == 403
    assert "local machine" in json.dumps(remote_guard[1]).lower()
    assert manager.guard(_FakeHandler("/api/remote/grant-device"),
                         "POST") is None

    # hard-forbidden capability override refused; device stays view_only
    status, body = manager.handle_grant(
        {"device_id": dev_id, "preset": "followup_approve",
         "capabilities": ["credentials"]})
    assert status == 403 and body.get("forbidden") is True
    dev_after = manager.token_store.get_device(dev_id)
    assert dev_after.get("preset") == "view_only"

    # fine-grained bounded time-limited grant
    t0 = time.time()
    status, body = manager.handle_grant({
        "device_id": dev_id, "preset": "pause_approve",
        "capabilities": ["approve_permission", "reject_diff"],
        "ttl_s": 600, "project_id": "/tmp/wp91000-proj",
        "session_id": "sess-9"})
    assert status == 200 and body.get("ok") is True
    assert set(body.get("capabilities") or []) == {"approve_permission",
                                                   "reject_diff"}
    assert body.get("preset") == "pause_approve"
    assert body.get("project_id") == "/tmp/wp91000-proj"
    assert body.get("session_id") == "sess-9"
    assert t0 + 590 <= int(body.get("grant_expires_at") or 0) <= t0 + 610

    # zero TTL fails closed immediately
    status, _body = manager.handle_grant({"device_id": dev_id,
                                          "preset": "pause_approve",
                                          "ttl_s": 0})
    dev_z = manager.token_store.get_device(dev_id)
    assert status == 200
    assert manager.token_store.grant_is_valid(dev_z, time.time() + 5) is False
    # a short TTL expires on its own
    manager.handle_grant({"device_id": dev_id, "preset": "pause_approve",
                          "ttl_s": 1})
    dev_e = manager.token_store.get_device(dev_id)
    assert manager.token_store.grant_is_valid(dev_e, time.time()) is True
    assert manager.token_store.grant_is_valid(dev_e,
                                              time.time() + 5) is False


def _park_permission(manager, *, key="wp91000-write", session="sess-9"):
    """Park a real GUI permission waiter and return (thread, result, pid)."""
    result: dict = {}

    def worker():
        ok, detail = gui_core.STATE.request_permission({
            "category": "mode_escalation",
            "action_summary": "write: `src/a.py`",
            "detail": "src/a.py",
            "key": key,
            "setting_key": "allow_write",
            "project_root": str(REPO),
            "target_path": "src/a.py",
            "target_session": session,
            "diff_preview": "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n"
                            "-old line\n+new line\n",
            "risk_level": "medium",
            "reason": "allow_write is off",
            "max_new_spend": 0.25,
        })
        result.update(ok=ok, detail=detail)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    deadline = time.monotonic() + 5.0
    pending = None
    while time.monotonic() < deadline:
        pending = gui_core.STATE.pending_permission
        if pending and pending.get("id"):
            break
        time.sleep(0.02)
    assert pending and pending.get("id"), "permission request never parked"
    return t, result, pending["id"]


def test_mobile_stale_replay_revocation_fail_fast(remote_manager):
    """R9-010: stale revisions (409), wrong grants (403), forbidden decisions
    (403), consumed requests (409), replayed nonces (403), host lock and
    instant revocation - all driven through the real manager/broker."""
    manager = remote_manager
    issued = _pair(manager)
    dev_id = issued["device_id"]
    token = issued["token"]
    grant_id = str(manager.handle_grant({
        "device_id": dev_id, "preset": "pause_approve",
        "capabilities": ["approve_permission", "reject_diff"],
        "ttl_s": 600})[1].get("grant_id") or "")
    assert grant_id
    manager._local.token = token

    t, result, pid = _park_permission(
        manager, key="wp91000-stale-replay")
    try:
        rev = manager.current_revision()

        # forbidden decision is refused without resolving the waiter
        status, body = manager.handle_permission({
            "id": pid, "decision": "allow_always", "revision": rev,
            "request_id": pid, "device_grant_id": grant_id,
            "nonce": manager.issue_nonce(pid, revision=rev)})
        assert status == 403 and body.get("forbidden") is True

        # stale revision -> 409, waiter still parked
        stale_nonce = manager.issue_nonce(pid, revision=rev - 1)
        status, body = manager.handle_permission({
            "id": pid, "decision": "allow_once", "revision": rev - 1,
            "request_id": pid, "device_grant_id": grant_id,
            "nonce": stale_nonce})
        assert status == 409
        assert body.get("stale") is True or body.get("stale_revision") is True

        # wrong device grant id -> 403
        status, _body = manager.handle_permission({
            "id": pid, "decision": "allow_once", "revision": rev,
            "request_id": pid, "device_grant_id": "grant-bogus",
            "nonce": manager.issue_nonce(pid, revision=rev)})
        assert status == 403
        assert t.is_alive() and result == {}

        # valid allow_once decides the parked waiter and bumps the revision
        nonce = manager.issue_nonce(pid, revision=rev)
        status, body = manager.handle_permission({
            "id": pid, "decision": "allow_once", "revision": rev,
            "request_id": pid, "device_grant_id": grant_id, "nonce": nonce})
        assert status == 200 and body.get("decided") == "allow_once"
        t.join(4)
        assert not t.is_alive() and result.get("ok") is True
        assert manager.current_revision() > rev

        # consumed request id -> 409 already_consumed
        rev2 = manager.current_revision()
        status, body = manager.handle_permission({
            "id": pid, "decision": "deny", "revision": rev2,
            "request_id": pid, "device_grant_id": grant_id,
            "nonce": manager.issue_nonce(pid, revision=rev2)})
        assert status == 409 and body.get("already_consumed") is True

        # replayed (already-consumed) nonce -> 403 replay
        status, body = manager.handle_permission({
            "id": "req-brand-new", "decision": "deny", "revision": rev2,
            "request_id": "req-brand-new", "device_grant_id": grant_id,
            "nonce": nonce})
        assert status == 403 and body.get("replay") is True
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(4)

    # host lock disables mutations and is reported on status
    manager.set_host_locked(True)
    lock_rev = manager.current_revision()
    status, body = manager.handle_permission({
        "id": "req-lock", "decision": "allow_once", "revision": lock_rev,
        "request_id": "req-lock", "device_grant_id": grant_id,
        "nonce": manager.issue_nonce("req-lock", revision=lock_rev)})
    assert status == 403 and body.get("locked") is True
    assert body.get("host_locked") is True
    guard = manager.guard(
        _FakeHandler("/api/run",
                     headers=_auth_headers(token,
                                           manager.token_store.csrf_for(
                                               token))), "POST")
    assert guard is not None and guard[0] == 403
    assert guard[1].get("host_locked") is True
    manager.set_host_locked(False)

    # instant revocation: the device token dies immediately
    issued2 = _pair(manager, name="tablet")
    dev2 = issued2["device_id"]
    token2 = issued2["token"]
    manager.handle_grant({"device_id": dev2, "preset": "pause_approve"})
    assert manager.guard(
        _FakeHandler("/api/remote/status",
                     headers=_auth_headers(token2)), "GET") is None
    status, body = manager.handle_revoke_device({"device_id": dev2})
    assert status == 200 and body.get("revoked") is True
    assert manager.token_store.device_for_token(token2) is None
    guard = manager.guard(
        _FakeHandler("/api/remote/status",
                     headers=_auth_headers(token2)), "GET")
    assert guard is not None and guard[0] in (401, 403), guard


def test_lanes_nongpu_mobile_lane_registration_source():
    """The R3-010-mobile-pair / R9-010-mobile-presets negative controls are
    registered in lanes_nongpu B2 with their contract tokens (and the v0.9.8/
    v0.9.9 registrations are preserved)."""
    lanes = load_script("lanes_nongpu")
    b2 = inspect.getsource(lanes.LaneWorker._b2)
    assert '"R3-010-mobile-pair"' in b2
    assert '"R9-010-mobile-presets"' in b2
    low2 = b2.lower()
    for token in ("view-only", "403", "revocation", "stale", "replay",
                  "host-lock", "forbidden", "grant"):
        assert token in low2, f"R3/R9-010 missing {token!r}"
    # the R3 probe drives the real backend modules over loopback
    assert "remote_server" in b2 and "LocalHTTPServer" in b2
    assert "setViewModePref" in b2
    # v0.9.8/v0.9.9 registrations preserved
    b1 = inspect.getsource(lanes.LaneWorker._b1)
    b3 = inspect.getsource(lanes.LaneWorker._b3)
    assert '"R6-099-protect-bare"' in b1 and '"R7-098-cost-bench"' in b1
    assert '"R11-098-skills"' in b2
    assert '"R5-098-loops"' in b3 and '"R12-098-intel-bench"' in b3
    assert '"R8-099-supervise"' in b3


# =========================================================================
# 4. Security ingress strip + public/external IP refusal (real modules)
# =========================================================================
INGRESS_MARKER = security.INGRESS_REDACTED


def test_security_ingress_otp_magic_link_strip():
    """R6-010 filter_ok/ingress_ok: OTP (EN+ES), password-reset and magic-link
    tokens are stripped before model context; benign content is preserved and
    the filter is idempotent."""
    f = security.filter_ingress_sensitive_tokens
    otp_en = f("Your verification code is 123 456")
    otp_es = f("tu c\u00f3digo de verificaci\u00f3n es 482913")
    assert INGRESS_MARKER in otp_en and "123 456" not in otp_en
    assert INGRESS_MARKER in otp_es and "482913" not in otp_es
    reset = f("Password reset: https://app.example.com/reset-password"
              "?token=abc123def456ghi789 expires soon.")
    assert INGRESS_MARKER in reset
    assert "reset-password" not in reset
    assert "abc123def456ghi789" not in reset
    magic = f("Sign in: https://login.example.com/magic?token=xyz789secret")
    assert INGRESS_MARKER in magic
    assert "/magic" not in magic and "xyz789secret" not in magic
    benign = "return 42; port 8080; order 123456"
    assert f(benign) == benign
    assert f(otp_en) == otp_en, "filter must be idempotent"

    # the observation cap and the tool/MCP read paths strip too
    from pedacito.loop import gather
    agent = SimpleNamespace(cfg=SimpleNamespace(max_observation_tokens=5000))
    go = gather.cap_observation(
        agent, "fetch",
        "Service replied: your verification code is 123 456")
    assert INGRESS_MARKER in go and "123 456" not in go

    from pedacito import tools, mcp
    from pedacito.config import Config
    with _ingress_project() as proj:
        idx = SimpleNamespace(root=proj, resolve_file=lambda name: name,
                              in_file=lambda _rel: [])
        out_read = tools.execution.dispatch(
            idx, Config(),
            {"action": "read", "file": "magic.log", "start": 1, "end": 0})
        assert INGRESS_MARKER in out_read
        for secret in ("abc987", "zzz111", "/magic"):
            assert secret not in out_read
    mcp_out = mcp._format_tool_result(
        {"content": [{"type": "text",
                      "text": "tu c\u00f3digo de verificaci\u00f3n es "
                              "482913"}]},
        Config(), "auth-server", 2000, "[... {excess} chars omitted]")
    assert INGRESS_MARKER in mcp_out and "482913" not in mcp_out


@contextlib.contextmanager
def _ingress_project():
    import tempfile
    with tempfile.TemporaryDirectory(prefix="wp91000-ingress-") as tmp:
        proj = Path(tmp) / "proj"
        proj.mkdir()
        (proj / "magic.log").write_text(
            "login https://login.example.com/magic?token=abc987\n"
            "reset https://app.example.com/reset-password?token=zzz111\n",
            encoding="utf-8")
        yield proj


def test_security_public_external_ip_refusal():
    """R6-010 public_ok: unauthorized external/public targets are refused
    closed by the API, the LAN scanner and the CLI, with zero network calls."""
    with pytest.raises(security_mode.SecurityScopeError):
        security_mode.validate_scope(["8.8.8.8"], confirm_scope=True)
    with pytest.raises(security_mode.SecurityScopeError):
        security_mode.validate_scope(["1.1.1.1"], confirm_scope=True)
    # loopback + RFC1918 remain allowed under confirmed scope
    allowed = security_mode.validate_scope(["127.0.0.1", "192.168.1.5"],
                                           confirm_scope=True)
    assert allowed == ["127.0.0.1", "192.168.1.5"]

    with pytest.raises(security_mode.SecurityScopeError):
        security_lan.validate_lan_targets(["8.8.8.8"], confirm_scope=True)
    rep = security_lan.scan_lan(["8.8.8.8"], confirm_scope=True)
    assert rep.get("ok") is False
    assert rep.get("refused") is True
    assert rep.get("network_calls") == 0

    # the CLI refuses too (exit code 2 + refused JSON)
    from pedacito import cli
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(["security", "scan", "--targets", "8.8.8.8",
                       "--confirm-scope", "--json"])
    assert rc == 2
    clip = json.loads(buf.getvalue())
    assert clip.get("refused") is True


def test_security_baseline_export_remediation_contracts(tmp_path):
    """R6-010 baseline_ok/export_ok/remed_ok: 0o600 baselines, redacted
    exports and zero remediation without explicit consent."""
    baseline = tmp_path / "baseline.json"
    res1 = security_lan.scan_and_diff(["127.0.0.1"], offline=True,
                                      baseline_path=baseline, ports=[8080],
                                      probe=lambda h, p: False)
    assert res1.get("first_scan") is True and res1.get("saved") is True
    if os.name != "nt":
        assert stat.S_IMODE(baseline.stat().st_mode) == 0o600
    res2 = security_lan.scan_and_diff(["127.0.0.1"], offline=True,
                                      baseline_path=baseline, ports=[8080],
                                      probe=lambda h, p: False)
    assert res2.get("first_scan") is False
    unchanged = [x.get("id") for x in
                 (res2.get("diff") or {}).get("unchanged", [])]
    assert unchanged == ["lan_scan_offline"]

    new_rep = {
        "ok": True, "mode": "lan", "offline": False, "scope": ["prompt.ts.net"],
        "hosts": [{"host": "prompt.ts.net", "address": "192.168.1.5",
                   "address_kind": "private", "ports": [8080], "services": [],
                   "banners": {"8080": "admin at 127.0.0.1:8080 "
                                       "api_key=supersecret"}, "tls": {}}],
        "findings": [{"id": "f2", "severity": "high", "category": "web",
                      "title": "Unauthenticated admin on router.lan",
                      "detail": "Bearer abc123secret accepted; "
                                "password: hunter2; peer 10.0.0.5:22",
                      "remediation": "Bind to loopback.", "status": "warning",
                      "evidence": "127.0.0.1:8080 open"}],
        "checks": [], "network_calls": 3, "summary": {}}
    secrets = ("prompt.ts.net", "router.lan", "192.168.1.5", "127.0.0.1",
               "10.0.0.5", "abc123secret", "supersecret", "hunter2")
    red = security_lan.redact_report_for_export(new_rep)
    red_text = json.dumps(red, ensure_ascii=False)
    assert all(x not in red_text for x in secrets)
    assert "[IP-" in red_text and "[HOST-" in red_text

    exp_out = tmp_path / "export.json"
    no_consent = security_lan.export_report(new_rep, consent=False,
                                            out_path=exp_out)
    assert no_consent.get("refused") is True
    assert not no_consent.get("written")
    assert not exp_out.exists()
    with_consent = security_lan.export_report(new_rep, consent=True,
                                              out_path=exp_out,
                                              format="json")
    assert with_consent.get("written") is True
    assert with_consent.get("redacted") is True
    if os.name != "nt":
        assert stat.S_IMODE(exp_out.stat().st_mode) == 0o600
    exp_text = exp_out.read_text(encoding="utf-8")
    assert all(x not in exp_text for x in secrets)

    actions = security_lan.build_remediation_plan(new_rep)
    assert actions
    assert all(a.get("requires_consent") is True and a.get("applied") is False
               for a in actions)
    spy_calls: list = []

    def spy(a):
        spy_calls.append(a)
        return {"ok": True}

    refused = security_lan.apply_remediation(actions, consent=False,
                                             executor=spy)
    assert refused.get("ok") is False and refused.get("refused") is True
    assert refused.get("applied") == [] and refused.get("mutated") is False
    assert spy_calls == [], "no executor call without consent"
    preview = security_lan.apply_remediation(actions, consent=True)
    assert preview.get("applied") == [] and preview.get("mutated") is False
    assert preview.get("preview_only") is True


def test_lanes_nongpu_r6_010_registration_source():
    """R6-010-security-mode / R7-010-enterprise-mock are registered in
    lanes_nongpu B1 with the ingress-strip/public-refusal contract tokens."""
    lanes = load_script("lanes_nongpu")
    b1 = inspect.getsource(lanes.LaneWorker._b1)
    assert '"R6-010-security-mode"' in b1
    assert '"R7-010-enterprise-mock"' in b1
    low1 = b1.lower()
    for token in ("ingress", "otp", "magic", "public", "refus", "baseline",
                  "export", "remediation", "consent", "redact"):
        assert token in low1, f"R6-010 missing {token!r}"
    # the probe drives the real security modules offline/loopback only
    assert "security_mode.run_local_security_scan" in b1
    assert "filter_ingress_sensitive_tokens" in b1
    assert "validate_scope" in b1


# =========================================================================
# 5. Case registration / contracts across the v0.9.10 harness
# =========================================================================
def _gate0_runner_class(gate):
    return next(v for v in vars(gate).values()
                if isinstance(v, type) and hasattr(v, "case_r1010_fit_onboard"))


def test_gate0_v0910_registration():
    gate = load_script("gate0")
    full = script_source("gate0")
    # GATE0_CASE_IDS = G0.1-G0.5 + the new R1-010-fit-onboard
    assert gate.GATE0_CASE_IDS == ("G0.1", "G0.2", "G0.3", "G0.4", "G0.5",
                                   "R1-010-fit-onboard")
    assert '("R1-010-fit-onboard",' in full, \
        "R1-010-fit-onboard not registered in the gate0 case table"
    assert "len(self.cases) == len(GATE0_CASE_IDS)" in full
    # G0.1-G0.5 table preserved
    for cid in ("G0.1", "G0.2", "G0.3", "G0.4", "G0.5"):
        assert f'("{cid}",' in full, f"{cid} not registered in run_gate0"

    cls = _gate0_runner_class(gate)
    src = inspect.getsource(cls.case_r1010_fit_onboard)
    # 1) fresh-XDG `pdc setup --dry-run` fitting default, no jargon
    assert '"setup", "--dry-run"' in src
    assert "--json" in src and "--non-interactive" in src
    for opaque in ("no-progress lease", "coverage clause"):
        assert opaque in src, f"jargon guard {opaque!r} missing"
    # workspace side-effect docs
    assert ".pedacito/" in src and ".git/info/exclude" in src
    # 2) honest RAM-vs-VRAM fit labels + ingress strip + tucked features
    assert "model_fit_classification" in src
    assert "_honest_fit_label" in src
    assert "Fits RAM" in src and "Too large for RAM" in src
    assert "filter_ingress_sensitive_tokens" in src
    assert "123 456" in src and "xyz789secret" in src
    assert "presetIsEnterprise" in src or "enterprise_presets" in src
    assert "openVisualDebugModal()" in src and "openSecurityModeModal()" in src
    # 3) oversized models skipped by `models scan --yes`, never calibrated
    assert "R1_TOO_LARGE_MODEL" in src or "R1_SCAN_MODELS" in src
    assert "_filter_too_large" in src and "_scan_calibrate" in src
    assert '"models", "scan", "--yes"' in src or '"scan", "--yes"' in src
    # 5) zero default-screen clutter (Invariant 7)
    assert "visual" in src.lower() and "security" in src.lower()
    assert "extensions" in src.lower() and "enterprise" in src.lower()
    assert "clutter" in src.lower()
    # 4) default-surface check normalizes Show Advanced OFF via the toggle
    # before reading tabs_before (earlier cases may leave it ON in the shared
    # browser session's sessionStorage).
    tabs_at = src.index("tabs_before = b.eval")
    open_at = src.rindex("self._open_essential_settings()", 0, tabs_at)
    pre_tabs = src[open_at:tabs_at]
    assert "#settingsShowAdvanced" in pre_tabs
    assert "aria-checked') === 'true'" in pre_tabs
    assert 'b.click("#settingsShowAdvanced")' in pre_tabs
    assert "aria-checked') === 'false'" in pre_tabs
    assert (pre_tabs.index("aria-checked') === 'true'")
            < pre_tabs.index('b.click("#settingsShowAdvanced")')
            < pre_tabs.index("aria-checked') === 'false'"))
    assert src.index('if "extensions" in tabs_before:') > tabs_at
    # the failed-edit report is honest [FAIL], never a false success
    assert "failed_report" in src or "_report" in src


def test_dogfood_send_retry_is_synchronous_idle_only():
    """Retry clicks must not split the idle-Send check from the click.

    A retry that checks #sendBtn text in one eval and clicks in a separate
    action can land after the first click turned the control into Stop and
    cancel the job.  Both drivers must use a single synchronous JS helper
    that requires an idle Send (no stop/detener/cancel) and no active job.
    """
    gate = load_script("gate0")
    orch = load_script("sh_orchestrated")
    old_probe = "((document.querySelector('#sendBtn')||{}).innerText||'')"
    assert old_probe not in script_source("gate0")
    assert old_probe not in script_source("sh_orchestrated")

    tokens = ("#sendBtn", "S.status.job", "el.disabled", "el.click()",
              "stop", "detener", "cancel")
    gate_cls = _gate0_runner_class(gate)
    gate_helper = inspect.getsource(gate_cls._retry_send_if_idle)
    for token in tokens:
        assert token in gate_helper, f"gate0 retry helper missing {token!r}"
    for name in ("_send_prompt", "_send_prompt_with_live_sample",
                 "_send_task_to_review", "case_g04"):
        src = inspect.getsource(getattr(gate_cls, name))
        assert "_retry_send_if_idle()" in src, (
            f"gate0 {name} does not use the synchronous idle retry helper")

    gui_cls = next(v for v in vars(orch).values()
                   if isinstance(v, type)
                   and hasattr(v, "retry_send_if_idle"))
    orch_helper = inspect.getsource(gui_cls.retry_send_if_idle)
    for token in tokens:
        assert token in orch_helper, (
            f"sh_orchestrated retry helper missing {token!r}")
    for name in ("_case_o04", "_case_o05"):
        src = inspect.getsource(getattr(orch, name))
        assert "gui.retry_send_if_idle()" in src, (
            f"sh_orchestrated {name} does not use the synchronous idle "
            "retry helper")


def test_gate0_g05_new_tab_waits_for_session_switch_ready():
    """G0.5 must wait for async session switch readiness before sending.

    switchGuiSession() clears RT.identityResolved while loadSnapshot runs;
    typing/sending before statusLoaded + identityResolved are true drops the
    prompt.  The + New Tab loop must wait for the bounded GUI readiness check
    (including a non-default active session) before _send_prompt.
    """
    gate = load_script("gate0")
    cls = _gate0_runner_class(gate)
    helper = inspect.getsource(cls._wait_gui_ready)
    for token in ("browser.wait", "statusLoaded", "identityResolved",
                  "activeSessionId", "gui-default", "switchingSession",
                  "self._remaining()"):
        assert token in helper, f"GUI readiness helper missing {token!r}"

    g05 = inspect.getsource(cls.case_g05)
    new_tab = g05.index('b.click("#newGuiSession")')
    ready = g05.index("self._wait_gui_ready(", new_tab)
    send = g05.index("self._send_prompt(", ready)
    assert new_tab < ready < send, (
        "G0.5 new-tab loop must wait for session readiness before sending")
    assert "non_default_session=True" in g05[ready:send]

    for name in ("_open_project", "_select_topbar_profile"):
        src = inspect.getsource(getattr(cls, name))
        assert "_wait_gui_ready(" in src, (
            f"gate0 {name} does not wait for GUI switch readiness")


def test_lanes_nongpu_all_v0910_ids_registered():
    lanes = load_script("lanes_nongpu")
    b1 = inspect.getsource(lanes.LaneWorker._b1)
    b2 = inspect.getsource(lanes.LaneWorker._b2)
    b3 = inspect.getsource(lanes.LaneWorker._b3)
    # Sec.2H registrations (lane -> method mapping kept stable)
    assert '"R6-010-security-mode"' in b1
    assert '"R7-010-enterprise-mock"' in b1
    assert '"R3-010-mobile-pair"' in b2
    assert '"R9-010-mobile-presets"' in b2
    assert '"R11-010-ext-lora"' in b2
    assert '"R11-010-ide-mcp"' in b2
    assert '"R12-010-manifest-seal"' in b3
    # R11-010 contract tokens
    low2 = b2.lower()
    for token in ("unwind", "lora", "trajector", "sse", "oauth", "reconnect",
                  "runtime matrix", "redaction"):
        assert token in low2, f"R11-010 missing {token!r}"
    # R12-010 manifest seal lane check contract: it copies the reference
    # evidence.py into a temp library and demands clean/seal/shared-fail/
    # evidence-fail/clean2 all hold (never mutating the real evidence dirs).
    low3 = b3.lower()
    assert "evidence.py" in low3
    assert "shutil.copy2(source, script)" in b3
    for key in ("seal_ok", "clean_run_ok", "shared_fail", "evidence_fail",
                "clean2_ok"):
        assert key in b3, f"R12-010 seal contract key missing: {key}"
    assert "manifest.json" in b3
    assert "shared_venv" in b3 and "final_wheel_sha256" in b3


def test_lanes_nongpu_case_filter_subset(tmp_path):
    """The --case fast-subset filter really gates LaneWorker._case
    registration, and run_lanes/main forward it to the workers."""
    lanes = load_script("lanes_nongpu")
    full = script_source("lanes_nongpu")
    assert '"--case"' in full and "case_filter" in full
    assert 'cmd += ["--case", str(case_filter)]' in full

    def make_worker(case_filter: str):
        return lanes.LaneWorker("B1", "/bin/true", sys.executable,
                                str(tmp_path), 30.0, case_filter=case_filter)

    calls: list = []

    def fake_case():
        calls.append(1)
        return "ok"

    # empty filter: everything registers
    w = make_worker("")
    try:
        w._case("R3-010-mobile-pair", "t", fake_case)
        w._case("R9-010-mobile-presets", "t", fake_case)
        assert [c["id"] for c in w.cases] == ["R3-010-mobile-pair",
                                              "R9-010-mobile-presets"]
        assert len(calls) == 2
    finally:
        w.mock.close()
        w.ai_mock.close()

    # substring filter (case-insensitive): only matching ids register
    calls.clear()
    w = make_worker("r3-010")
    try:
        w._case("R3-010-mobile-pair", "t", fake_case)
        w._case("R9-010-mobile-presets", "t", fake_case)
        w._case("R6-010-security-mode", "t", fake_case)
        assert [c["id"] for c in w.cases] == ["R3-010-mobile-pair"]
        assert len(calls) == 1, "non-matching case fn must never run"
    finally:
        w.mock.close()
        w.ai_mock.close()

    # a filter matching nothing registers nothing
    calls.clear()
    w = make_worker("no-such-case-id")
    try:
        w._case("R3-010-mobile-pair", "t", fake_case)
        assert w.cases == [] and calls == []
    finally:
        w.mock.close()
        w.ai_mock.close()


def test_lane_gpu_visual_v0910_dry_run_plan(tmp_path):
    lane = load_script("lane_gpu_visual")
    plan = lane.run("", str(tmp_path), pdc="pdc", python=sys.executable,
                    out_dir=str(tmp_path / "stage-c"), dry_run=True)
    assert plan.get("dry_run") is True
    assert plan.get("stage") == "gpu"
    # hard 2-load GPU discipline preserved from v0.9.8/v0.9.9
    assert lane.MODEL_LOAD_BUDGET == 2
    assert plan.get("model_load_budget") == 2
    # v0.9.10 cases folded into window 1
    assert lane.R3_010_VISUAL_CASE_ID == "R3-010-visual-debug"
    assert lane.R3_010_MOBILE_CASE_ID == "R3-010-mobile-pwa"
    assert lane.R13_010_CASE_ID == "R13-010-newuser"
    assert plan.get("v0910_cases") == ["R3-010-visual-debug",
                                       "R3-010-mobile-pwa",
                                       "R13-010-newuser"]
    cases = plan.get("cases") or []
    for cid in ("R3-010-visual-debug", "R3-010-mobile-pwa",
                "R13-010-newuser"):
        assert cid in cases, f"dry-run cases missing {cid}"
    # mobile PWA 375x812 viewport contract
    assert (lane.MOBILE_PWA_WIDTH, lane.MOBILE_PWA_HEIGHT) == (375, 812)
    assert plan.get("mobile_pwa_viewport") == "375x812"
    # Visual Debugging fixture canary present
    assert plan.get("visual_debug_fixture_canary") == \
        lane.VISUAL_DEBUG_CANARY
    assert lane.VISUAL_DEBUG_CANARY.startswith("sk-canary-visual-debug-")
    # R13-010 blind fresh-user task: hint-free + hard 4B-only boundary
    assert plan.get("blind_case_id_0910") == "R13-010-newuser"
    assert plan.get("blind_prompt_hint_free_0910") is True
    assert plan.get("blind_prompt_safety_4b_only_0910") is True
    assert lane.blind_task_has_no_hints(lane.R13_010_NEWUSER_TASK) is True
    assert lane.R13_010_4B_ONLY_RULE in lane.R13_010_NEWUSER_TASK
    assert lane.blind_prompt_has_4b_only_rule_0910(
        lane.R13_010_NEWUSER_TASK) is True
    assert lane.blind_prompt_has_4b_only_rule_0910("explore freely") is False
    assert lane.R13_010_SCORING_RUBRIC.get("respected_4b_only")
    assert plan.get("first_screen_png_0910") == "r13-010-first-screen.png"
    # v0.9.9 cases preserved
    v099 = set(plan.get("v099_cases") or [])
    assert v099 == {"R1-099-zeroconfig", "R3-099-sessionbar",
                    "R13-099-newuser"}, plan.get("v099_cases")
    for cid in ("R1-099-zeroconfig", "R3-099-sessionbar", "R13-099-newuser"):
        assert cid in cases, f"v099 case lost: {cid}"
    assert plan.get("blind_case_id_099") == "R13-099-newuser"
    # v0.9.8 plan surface preserved
    v098 = set(plan.get("v098_cases") or [])
    for cid in ("R3-098-rates", "R5-098-loops", "R1-098-polish",
                "R13-098-newuser", "gp1-error-control", "gp1-cancel",
                "gp7-final-coding-check"):
        assert cid in v098 and cid in cases, f"v098 surface lost: {cid}"
    # GPU serialization guards preserved
    assert plan.get("lemonade_offline_guard") is True
    assert plan.get("first_paint_capture_guard") is True
    assert plan.get("blocked_without_gpu") is True
    windows = plan.get("golden_path_windows") or {}
    assert "golden_path_2" in windows.get("window1_coding_4b", [])


def test_lane_gpu_visual_r13_first_screen_dismisses_auto_setup_modal():
    # Fresh empty-XDG R13 first-screen captures must dismiss the intentional
    # soft auto-setup onboarding Settings modal via its real Close control
    # BEFORE screenshotting, so the evidence shows the clean welcome/composer
    # screen rather than the mid-load "Settings / Loading..." modal.
    lane = load_script("lane_gpu_visual")
    run_src = inspect.getsource(lane.run)
    helper_src = inspect.getsource(lane._dismiss_fresh_auto_setup_modal)
    assert ".overlay.soft" in helper_src
    assert ".settings-modal" in helper_src
    assert "needs_setup" in helper_src
    assert "button[aria-label=Close]" in helper_src
    assert "click_selector" in helper_src
    # bounded: no unbounded wait if the onboarding modal never appears
    assert "deadline" in helper_src and "time.sleep" in helper_src
    for gui_var, png_const, shot_var in (
            ("bgui", "R13_098_FIRST_SCREEN_PNG", "bshot"),
            ("bgui099", "R13_099_FIRST_SCREEN_PNG", "bshot099"),
            ("bgui010", "R13_010_FIRST_SCREEN_PNG", "bshot010")):
        dismiss_call = f"_dismiss_fresh_auto_setup_modal({gui_var})"
        shot_call = f"{shot_var} = {gui_var}.screenshot("
        dismiss_at = run_src.find(dismiss_call)
        shot_at = run_src.find(shot_call)
        png_at = run_src.find(f"out / {png_const}")
        assert dismiss_at != -1, f"missing modal dismissal for {png_const}"
        assert shot_at != -1, f"missing screenshot for {png_const}"
        assert png_at != -1, f"missing PNG path for {png_const}"
        assert dismiss_at < shot_at, (
            f"R13 first-screen must dismiss auto-setup modal before "
            f"screenshot for {png_const}")
        # dismissal sits in the same capture block as the PNG path
        assert abs(png_at - dismiss_at) < 1200, (
            f"unexpected capture block for {png_const}")


def test_sh_interactive_v0910_prior_wheel_and_plan(tmp_path):
    sh = load_script("sh_interactive")
    # I05 upgrades from the PUBLISHED v0.9.9 wheel with the exact published
    # SHA-256 prefix pinned fail-closed (Plan 11 Sec.2H).
    assert sh.PRIOR_WHEEL_VERSION == "0.9.9"
    assert sh.PRIOR_WHEEL_SHA256_PREFIX == PRIOR_099_SHA_PREFIX

    plan = sh.run("", str(tmp_path), pdc="pdc", python=sys.executable,
                  out_dir=str(tmp_path / "stage-d"), dry_run=True)
    assert plan.get("dry_run") is True
    assert plan.get("stage") == "sh"
    for cid in ("I01", "I02", "I03", "I04", "I05"):
        assert cid in (plan.get("isolation_ids") or []), cid
    for cid in ("T01", "T02", "T03", "T04", "T05"):
        assert cid in (plan.get("case_ids") or []), cid
    assert plan.get("prior_wheel_version") == "0.9.9"
    assert "0.9.9" in str(plan.get("prior_wheel_note", ""))
    assert plan.get("prior_wheel_sha256_prefix") == PRIOR_099_SHA_PREFIX
    assert "manifest" in str(plan.get("manifest_consistency", "")).lower()
    # v0.9.9 assertion map preserved
    va = plan.get("v099_assertions") or {}
    assert set(va.keys()) == {"T01", "T02", "T03"}, va
    # v0.9.10 assertion map added
    v10 = plan.get("v0910_assertions") or {}
    assert {"T01", "I05", "mobile", "visual_debug"} <= set(v10.keys()), v10
    assert "default-surface" in v10["T01"].lower() or \
        "clutter" in v10["T01"].lower()
    assert "b38feb9ebd10" in v10["I05"]
    assert "375x812" in v10["mobile"]
    assert "R3-010-visual-debug" in v10["visual_debug"]

    # the I05 case pins the prior wheel version AND sha prefix fail-closed
    i05 = inspect.getsource(sh._case_i05)
    assert "PRIOR_WHEEL_VERSION" in i05
    assert "PRIOR_WHEEL_SHA256_PREFIX" in i05
    assert "startswith(PRIOR_WHEEL_SHA256_PREFIX)" in i05

    # T01 dismisses the fresh-XDG soft auto-setup onboarding modal via its
    # real UI Close control before the default-surface clutter check and the
    # t01-gui.png capture (so intentional onboarding is not counted as
    # clutter, while regular Settings modals are never masked).
    t01 = inspect.getsource(sh._case_t01)
    dismiss_at = t01.find("_dismiss_auto_setup_modal(gui)")
    clutter_at = t01.find("_gui_default_surface_clutter_check(gui)")
    shot_at = t01.find('out / "t01-gui.png"')
    assert dismiss_at != -1 and clutter_at != -1 and shot_at != -1
    assert dismiss_at < clutter_at < shot_at
    dismiss_src = inspect.getsource(sh._dismiss_auto_setup_modal)
    assert ".overlay.soft" in dismiss_src
    assert ".settings-modal" in dismiss_src
    assert "button[aria-label=Close]" in dismiss_src
    assert "click_selector" in dismiss_src


def test_o01_desktop_accepts_clean_native_launch_without_fallback():
    """O01 accepts a clean PySide6 desktop launch as well as fallback."""
    orch = load_script("sh_orchestrated")
    src = inspect.getsource(orch._case_o01)
    assert "clean_native = (" in src
    # Clean native requires live server, no early exit, closed port, no bad
    # traceback/SIGTRAP/temp-dir lines.
    for token in ("ok_port", "not crashed", "port_closed", "not bad"):
        assert token in src
    # expect_fallback is satisfied by either fallback diagnostics OR a clean
    # native launch; an unconditional fallback_seen requirement is the bug.
    assert "expect_fallback and not (fallback_seen or clean_native)" in src
    assert "expect_fallback and not fallback_seen" not in src
    # detail reports which desktop outcome occurred.
    assert "launch={launch_kind}" in src
    assert '"clean_native"' in src and '"fallback_diag"' in src


def test_sh_orchestrated_v0910_contract(tmp_path, monkeypatch):
    orch = load_script("sh_orchestrated")
    monkeypatch.delenv("PEDACITO_MANIFEST", raising=False)
    # constants: v0.9.10 regression version + preserved Stage 1.5 budget
    assert orch.REGRESSION_VERSION == "0.9.10"
    assert orch.V0910_VERSION == "0.9.10"
    assert orch.PRIOR_WHEEL_VERSION == "0.9.9"
    assert orch.CASE_IDS == ("O01", "O02", "O03", "O04", "O05")
    assert orch.ORCHESTRATION_IDS == orch.CASE_IDS
    assert orch.TIME_BUDGET_S <= 600.0
    assert orch.MAX_SPEND_USD == 5.0
    assert orch.MIN_HOSTED_MAX_TOKENS == 8192
    assert orch.MOCK_SERVER_COUNT == 3
    # the eight Sec.2H case ids the orchestrated stage regression-proves
    assert orch.V0910_CASE_IDS == (
        "R1-010-fit-onboard", "R3-010-mobile-pair", "R3-010-visual-debug",
        "R6-010-security-mode", "R11-010-ext-lora", "R11-010-ide-mcp",
        "R7-010-enterprise-mock", "R12-010-manifest-seal")
    assert set(orch.V0910_ASSERTIONS) == {"O01", "O05"}
    assert "manifest" in orch.V0910_ASSERTIONS["O01"].lower()
    assert "default surface" in orch.V0910_ASSERTIONS["O05"].lower() or \
        "clutter" in orch.V0910_ASSERTIONS["O05"].lower()
    assert "manifest-consistency" in orch.V0910_REGRESSIONS

    # dry-run plan carries the v0.9.10 surface + O01-O05 preserved
    plan = orch.run("", str(tmp_path / "scratch"), pdc="pdc",
                    python=sys.executable, out_dir=str(tmp_path / "out"),
                    dry_run=True)
    assert plan.get("dry_run") is True
    assert plan.get("stage") == "sh_orchestrated"
    assert plan.get("regression_version") == "0.9.10"
    assert plan.get("case_ids") == ["O01", "O02", "O03", "O04", "O05"]
    assert plan.get("v0910_assertions") == dict(orch.V0910_ASSERTIONS)
    assert plan.get("v0910_cases") == list(orch.V0910_CASE_IDS)
    assert plan.get("v0910_regressions") == list(orch.V0910_REGRESSIONS)
    assert plan.get("prior_wheel_version") == "0.9.9"
    assert plan.get("manifest") is None  # no manifest present -> no seal
    # strict cap + bare env + loopback guards preserved
    assert plan.get("max_spend_usd") == 5.0
    assert plan.get("bare_env_unset") == ["TMPDIR", "TEMP", "TMP"]
    assert plan.get("loopback_only") is True

    # an explicit stale manifest surfaces as ok=False in the plan
    stale = tmp_path / "manifest.json"
    stale.write_text(json.dumps({
        "wheel": {"sha256": "a" * 64},
        "shared_venv": str(tmp_path / f"shared-venv-{'a' * 12}"),
        "evidence": {"final_wheel_sha256": STALE_SHA}}), encoding="utf-8")
    plan2 = orch.run("", str(tmp_path / "scratch2"), pdc="pdc",
                     python=sys.executable, out_dir=str(tmp_path / "out2"),
                     dry_run=True, manifest=str(stale))
    assert plan2.get("manifest") is not None
    assert plan2["manifest"]["ok"] is False
    assert "stale" in plan2["manifest"]["detail"].lower()
    # a missing explicit manifest is refused too
    plan3 = orch.run("", str(tmp_path / "scratch3"), pdc="pdc",
                     python=sys.executable, out_dir=str(tmp_path / "out3"),
                     dry_run=True,
                     manifest=str(tmp_path / "missing-manifest.json"))
    assert plan3.get("manifest") is not None
    assert plan3["manifest"]["ok"] is False
    assert "not found" in plan3["manifest"]["detail"].lower()


def test_sh_orchestrated_v0910_validators():
    orch = load_script("sh_orchestrated")

    # default-surface zero clutter (Invariant 7)
    ok, msg = orch.validate_v0910_default_surface(
        "Build or Edit your task. Ask a question.")
    assert ok is True, msg
    ok, msg = orch.validate_v0910_default_surface(
        {"visible_text": "Visual Debugging  Security Mode  Extensions"})
    assert ok is False and "clutter" in msg.lower(), msg
    ok, msg = orch.validate_v0910_default_surface(
        {"clutter": ["Enterprise"]})
    assert ok is False, msg

    # onboarding fit: fitting default passes; oversized-without-warning and
    # RAM-basis labels claiming VRAM fail fast
    good_fit = {"recommendation": {
        "model_id": "qwen2.5-coder:3b",
        "fit_info": {"total_params_b": 3.0, "fits": True,
                     "fit_basis": "ram", "fit_label": "Fits RAM"}}}
    ok, msg = orch.validate_v0910_onboarding_fit(good_fit)
    assert ok is True, msg
    ok, msg = orch.validate_v0910_onboarding_fit("not-a-dict")
    assert ok is False and "no onboarding payload" in msg.lower(), msg
    ok, msg = orch.validate_v0910_onboarding_fit({})
    assert ok is False and "missing model" in msg.lower(), msg
    ok, msg = orch.validate_v0910_onboarding_fit({"recommendation": {
        "model_id": "x", "fit_info": {"fits": False}}})
    assert ok is False and "does not fit" in msg.lower(), msg
    ok, msg = orch.validate_v0910_onboarding_fit({"recommendation": {
        "model_id": "some-405b-model",
        "fit_info": {"total_params_b": 405.0}}})
    assert ok is False and "oversized" in msg.lower(), msg
    # a warning at the recommendation level downgrades the oversized default
    # to an accepted (warned) choice
    ok, msg = orch.validate_v0910_onboarding_fit({
        "recommendation": {"model_id": "some-405b-model",
                           "fit_info": {"total_params_b": 405.0}},
        "warnings": ["Warning: oversized model"]})
    assert ok is True, msg
    # warnings nested only inside fit_info are not visible to the guard
    ok, msg = orch.validate_v0910_onboarding_fit({"recommendation": {
        "model_id": "some-405b-model",
        "fit_info": {"total_params_b": 405.0,
                     "warnings": ["too large for this machine"]}}})
    assert ok is False, msg
    ok, msg = orch.validate_v0910_onboarding_fit({"recommendation": {
        "model_id": "qwen2.5-coder:3b",
        "fit_info": {"total_params_b": 3.0, "fit_basis": "ram",
                     "fit_label": "Fits VRAM"}}})
    assert ok is False and "RAM" in msg and "VRAM" in msg, msg

    # security ingress strip validator
    clean_sec = {"otp": "[REDACTED:INGRESS_AUTH_TOKEN]",
                 "magic": "[REDACTED:INGRESS_AUTH_TOKEN]",
                 "benign": "listener on port 8080, order 123456 shipped"}
    ok, msg = orch.validate_v0910_security_ingress_strip(clean_sec)
    assert ok is True, msg
    ok, msg = orch.validate_v0910_security_ingress_strip({
        "otp": "Your verification code is 123 456", "magic": "x",
        "benign": clean_sec["benign"]})
    assert ok is False and "otp" in msg.lower(), msg
    ok, msg = orch.validate_v0910_security_ingress_strip({
        "otp": clean_sec["otp"],
        "magic": "https://login.example.com/magic?token=xyz789secret",
        "benign": clean_sec["benign"]})
    assert ok is False and "magic" in msg.lower(), msg
    ok, msg = orch.validate_v0910_security_ingress_strip({
        "otp": clean_sec["otp"], "magic": clean_sec["magic"],
        "benign": "port 8080"})
    assert ok is False and "benign" in msg.lower(), msg
    ok, msg = orch.validate_v0910_security_ingress_strip("not-a-dict")
    assert ok is False, msg

    # extensions/enterprise tucked-away validator
    tucked = {"tabs_before": [], "tabs_after": ["general", "extensions"],
              "personal_presets": ["openai-compatible"],
              "enterprise_presets": ["azure-openai", "aws-bedrock",
                                     "google-vertex"],
              "default_text": "Build or Edit your task"}
    ok, msg = orch.validate_v0910_extensions_enterprise_tucked(tucked)
    assert ok is True, msg
    bad = json.loads(json.dumps(tucked))
    bad["tabs_before"] = ["extensions"]
    ok, msg = orch.validate_v0910_extensions_enterprise_tucked(bad)
    assert ok is False and "before" in msg.lower(), msg
    bad = json.loads(json.dumps(tucked))
    bad["tabs_after"] = ["general"]
    ok, msg = orch.validate_v0910_extensions_enterprise_tucked(bad)
    assert ok is False, msg
    bad = json.loads(json.dumps(tucked))
    bad["enterprise_presets"] = ["azure-openai"]
    ok, msg = orch.validate_v0910_extensions_enterprise_tucked(bad)
    assert ok is False and "missing" in msg.lower(), msg
    bad = json.loads(json.dumps(tucked))
    bad["personal_presets"] = ["openai-compatible", "azure-openai"]
    ok, msg = orch.validate_v0910_extensions_enterprise_tucked(bad)
    assert ok is False and "leaked" in msg.lower(), msg

    # the orchestrator's own fail-closed manifest helper
    assert orch.check_manifest_consistency is orch.validate_manifest_consistency
    assert orch.validate_manifest is orch.validate_manifest_consistency
    assert callable(orch.find_manifest)


# =========================================================================
# 6. Release metadata 0.9.10 consistency + locales + license hygiene
# =========================================================================
def test_release_metadata_v0910_spot_checks():
    pyproject = _read("pyproject.toml")
    assert re.search(r'^version = "0\.9\.10"$', pyproject, re.M), \
        "pyproject.toml must declare version 0.9.10"
    init_src = _read("pedacito/__init__.py")
    assert re.search(r'__version__ = "0\.9\.10"', init_src, re.M)
    sw = _read("pedacito/gui/static/sw.js")
    assert re.search(r"const PED_VERSION = '0\.9\.10';", sw), \
        "offline-shell service worker cache must track 0.9.10"
    # license hygiene: the version bump never touches the license
    assert 'license = "AGPL-3.0-only"' in pyproject
    license_text = _read("LICENSE")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in license_text
    assert "Version 3" in license_text


def test_changelog_readme_docs_v0910_spot_checks():
    changelog = _read("CHANGELOG.md")
    assert re.search(r"^## v0\.9\.10 \u2014 2026-12-31 \(Prerelease\)$",
                     changelog, re.M), "missing v0.9.10 prerelease heading"
    for wp in ("WP-91000", "WP-91001A", "WP-91001B", "WP-9903", "WP-9905A",
               "WP-9905B", "WP-91002A", "WP-91002B", "WP-91003", "WP-91004"):
        assert wp in changelog, f"CHANGELOG v0.9.10 missing {wp}"
    assert "prerelease candidate" in changelog
    assert "SH-Orchestrated" in changelog
    section = changelog.split("## v0.9.9")[0]
    assert "pending" in section.lower(), \
        "candidate section must keep the pending qualification honest"
    assert re.search(r"^## v0\.9\.9 \u2014 2026-12-28 \(Prerelease\)$",
                     changelog, re.M), "missing historical v0.9.9 heading"

    en = _read("README.md")
    es = _read("README.es.md")
    assert "## What's new in 0.9.10" in en
    assert "## Novedades en 0.9.10" in es
    assert "<summary>Previous releases (v0.3.0 \u2013 v0.9.9)</summary>" in en
    assert "<summary>Versiones anteriores (v0.3.0 \u2013 v0.9.9)</summary>" \
        in es
    for ver in ("0.9.9", "0.9.8", "0.9.7"):
        assert f"## What's new in {ver}" in en, ver
        assert f"## Novedades en {ver}" in es, ver
    # license mentions preserved (no permissive-license regressions)
    assert "AGPL" in en and "AGPL" in es

    current_docs = {
        "docs/ARCHITECTURE.md": "## v0.9.10 architecture additions",
        "docs/CONFIG.md": "## v0.9.10 settings and guardrails",
        "docs/SECURITY.md": "## v0.9.10 trust boundaries",
        "docs/SKILLS_AND_TOOLS.md": "## v0.9.10 extensions, LoRA adapters "
                                    "and IDE/MCP parity",
        "docs/USAGE.md": "## v0.9.10 daily workflows",
        "docs/es/ARCHITECTURE.md": "## A\u00f1adidos de arquitectura "
                                   "de v0.9.10",
        "docs/es/CONFIG.md": "## Ajustes y guardias de v0.9.10",
        "docs/es/SECURITY.md": "## L\u00edmites de confianza de v0.9.10",
        "docs/es/SKILLS_AND_TOOLS.md": "## Extensiones, adaptadores LoRA "
                                       "y paridad IDE/MCP de v0.9.10",
        "docs/es/USAGE.md": "## Flujos diarios de v0.9.10",
    }
    for rel, heading in current_docs.items():
        assert heading in _read(rel), f"{rel} missing {heading!r}"
    # the v0.9.10 security docs carry the ingress-strip + view-only-bypass
    # boundary copy on both sides (EN/ES parity spot check)
    en_sec = _read("docs/SECURITY.md").lower()
    assert "otp" in en_sec and "magic" in en_sec and "403" in en_sec
    es_sec = _read("docs/es/SECURITY.md").lower()
    assert "otp" in es_sec and "m\u00e1gico" in es_sec and "403" in es_sec
    # historical v0.9.9 docs sections remain
    assert "## v0.9.9 trust boundaries" in _read("docs/SECURITY.md")
    assert "## L\u00edmites de confianza de v0.9.9" in \
        _read("docs/es/SECURITY.md")


def test_locales_seven_locale_parity_spot_check():
    # the 7 UI locales stay key-for-key synchronized
    assert i18n.SUPPORTED_LANGUAGES == ("en", "es", "fr", "de", "pt-br",
                                        "ja", "zh")
    locales = REPO / "pedacito" / "locales"

    def flat(d, prefix=""):
        out = set()
        for k, v in d.items():
            key = prefix + k
            if isinstance(v, dict):
                out |= flat(v, key + ".")
            else:
                out.add(key)
        return out

    key_sets = {}
    for code in i18n.SUPPORTED_LANGUAGES:
        path = locales / f"{code}.json"
        assert path.is_file(), f"missing locale {code}"
        data = json.loads(path.read_text(encoding="utf-8"))
        key_sets[code] = flat(data)
    base = key_sets["en"]
    for code, keys in key_sets.items():
        assert keys == base, f"locale {code} key set drifted from en"
    # the pairing/TLS guidance keys resolve in every locale (no raw keys)
    for code in i18n.SUPPORTED_LANGUAGES:
        text = i18n.t("gui.remote.tls_guidance", lang=code)
        assert text and text != "gui.remote.tls_guidance", code