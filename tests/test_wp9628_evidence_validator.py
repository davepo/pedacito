"""WP-9628: release artifact integrity + dogfooding/qualification evidence
reconciliation.

Covers:
* artifact integrity manifest record/verify (hash freeze, substituted wheel,
  independent sdist validation, published-hash verification);
* deterministic evidence reconciliation: omitted rounds, missing unattended
  days (Day A/B), duplicate IDs, old evidence, changed report bytes, wrong
  profile, mismatched commit, missing CI shard, distribution mismatch;
* mandatory proof is never converted to PASS (verdicts stay INCOMPLETE);
* exceptions tracked with owners;
* disposable promotion dry runs: valid promotion, refusal before
  publication (unauthorized / changed bytes / incomplete plan / remote
  destination) and recovery;
* the v0.9.5 closeout READINESS.md as an evidence-gap fixture (read-only;
  different hashes alone do not establish a product defect).

Stdlib-only; no network access.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import evidence_validator as ev  # noqa: E402

VALIDATOR = REPO / "scripts" / "evidence_validator.py"
V095_READINESS = Path(
    "/mnt/hdd/projects/reference/v095-runs/run-001/release/READINESS.md")

COMMIT = "ab12cd34ef56ab78cd12ef34ab56cd78ef901234"
BASE_JOBS = ("preflight", "quality-gates", "browser-layout")
BASE_ROUNDS = [f"R{i:02d}" for i in range(1, 16)]
BASE_DAYS = ["DayA", "DayB"]


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    return ev.sha256_file(Path(path))


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return path


def _write_sdist(path: Path, version: str = "0.9.6", pkginfo: bool = True) -> None:
    with tarfile.open(path, "w:gz") as archive:
        if pkginfo:
            data = (
                f"Metadata-Version: 2.1\nName: pedacito\nVersion: {version}\n"
            ).encode("utf-8")
            info = tarfile.TarInfo("pedacito-0.9.6/PKG-INFO")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        data = b"\"\"\"pedacito package.\"\"\"\n"
        info = tarfile.TarInfo("pedacito-0.9.6/pedacito/__init__.py")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))


def _make_dist(tmp_path: Path) -> dict:
    """Synthetic once-built distribution directory (wheel + sdist + SBOM)."""
    dist = tmp_path / "dist"
    dist.mkdir()
    wheel = dist / "pedacito-0.9.6-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "pedacito-0.9.6.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: pedacito\nVersion: 0.9.6\n")
        archive.writestr("pedacito/__init__.py", "VERSION = '0.9.6'\n")
    sdist = dist / "pedacito-0.9.6.tar.gz"
    _write_sdist(sdist)
    sbom = dist / "sbom.cyclonedx.json"
    sbom.write_text('{"bomFormat": "CycloneDX", "serialNumber": "urn:uuid:1"}',
                    encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "pedacito"\nversion = "0.9.6"\n', encoding="utf-8")
    return {
        "dir": dist,
        "repo": repo,
        "wheel": wheel,
        "sdist": sdist,
        "sbom": sbom,
        "wheel_sha": _sha_file(wheel),
        "sdist_sha": _sha_file(sdist),
    }


def _base_manifest(dist: dict) -> dict:
    return ev.build_manifest(
        dist["dir"], COMMIT, repo=dist["repo"], release="v0.9.6",
        built_at="2026-12-18T00:00:00+00:00")


def _base_plan(wheel_sha: str, sdist_sha: str, **overrides) -> dict:
    plan = {
        "schema": ev.PLAN_SCHEMA_ID,
        "release": "v0.9.6",
        "candidate_commit": COMMIT,
        "frozen_documents": [],
        "expected_rounds": list(BASE_ROUNDS),
        "unattended_days": list(BASE_DAYS),
        "required_ci_jobs": list(BASE_JOBS),
        "expected_profile": "local-first",
        "approved_distribution": {
            "wheel_sha256": wheel_sha,
            "sdist_sha256": sdist_sha,
        },
        "qualified_wheel_sha256": wheel_sha,
        "required_stages": [
            "local_readiness", "remote_ci", "qualification", "approval"],
        "require_cleanup": True,
        "evidence_freeze_after": None,
        "exceptions": [],
    }
    plan.update(overrides)
    return plan


def _base_observed(wheel_sha: str, sdist_sha: str, **overrides) -> dict:
    records = [
        {"id": rid, "kind": "round", "verdict": "PASS"} for rid in BASE_ROUNDS
    ]
    records += [
        {"id": day, "kind": "unattended_day", "verdict": "PASS"}
        for day in BASE_DAYS
    ]
    observed = {
        "schema": ev.OBSERVED_SCHEMA_ID,
        "candidate_commit": COMMIT,
        "profile": "local-first",
        "distribution_sha256": {"wheel": wheel_sha, "sdist": sdist_sha},
        "records": records,
        "ci_jobs": [{"name": job, "status": "success"} for job in BASE_JOBS],
        "cleanup": {"completed": True, "timestamp": "2026-12-18T00:00:00Z"},
        "approval": {"present": True, "owner": "release-owner",
                     "at": "2026-12-18T00:00:00Z"},
    }
    observed.update(overrides)
    return observed


def _codes(report: dict) -> set[str]:
    return {f["code"] for f in report["findings"]}


def _findings_with(report: dict, code: str) -> list[dict]:
    return [f for f in report["findings"] if f["code"] == code]


def _approval() -> dict:
    return {"present": True, "owner": "release-owner",
            "at": "2026-12-18T00:00:00Z", "scope": "promotion"}


def _run_cli(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(VALIDATOR), *args],
        capture_output=True, text=True, timeout=timeout, cwd=str(REPO))


# ---------------------------------------------------------------------------
# 1. Release artifact integrity manifest
# ---------------------------------------------------------------------------

def test_manifest_record_and_verify_roundtrip(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    assert manifest["schema"] == ev.MANIFEST_SCHEMA_ID
    assert manifest["commit"] == COMMIT
    assert manifest["storage"]["immutable"] is True
    assert manifest["metadata_freeze"]["pyproject.toml"] == _sha_file(
        dist["repo"] / "pyproject.toml")
    kinds = {a["kind"] for a in manifest["artifacts"]}
    assert {"wheel", "sdist", "sbom"} <= kinds
    wheel_entry = next(a for a in manifest["artifacts"] if a["kind"] == "wheel")
    assert wheel_entry["sha256"] == dist["wheel_sha"]
    assert wheel_entry["sbom_refs"], "wheel must carry SBOM refs"

    report = ev.verify_manifest(manifest, dist["dir"])
    assert report["verdict"] == ev.VERDICT_PASS
    assert report["sdist_check"]["passed"] is True


def test_manifest_verify_detects_substituted_wheel(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    dist["wheel"].write_bytes(dist["wheel"].read_bytes() + b"tampered")
    report = ev.verify_manifest(manifest, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    findings = _findings_with(report, "substituted_wheel")
    assert findings and findings[0]["stage"] == "local_readiness"
    assert "substitut" in findings[0]["message"].lower()


def test_manifest_verify_detects_missing_artifact(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    dist["sdist"].unlink()
    report = ev.verify_manifest(manifest, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "artifact_missing" in _codes(report)


def test_manifest_verify_independent_sdist_validation(tmp_path):
    dist = _make_dist(tmp_path)
    # Rebuild the sdist without PKG-INFO and re-record: hashes match, but the
    # independent sdist validation must still fail.
    _write_sdist(dist["sdist"], pkginfo=False)
    manifest = _base_manifest(dist)
    report = ev.verify_manifest(manifest, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "sdist_validation_failed" in _codes(report)
    assert report["sdist_check"]["passed"] is False


def test_manifest_verify_published_hashes(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)

    ok = ev.verify_manifest(
        manifest, dist["dir"],
        published={"wheel": dist["wheel_sha"], "sdist": dist["sdist_sha"]})
    assert ok["verdict"] == ev.VERDICT_PASS

    bad = ev.verify_manifest(
        manifest, dist["dir"],
        published={"wheel": _sha_bytes(b"something else"),
                   "sdist": dist["sdist_sha"]})
    assert bad["verdict"] == ev.VERDICT_FAIL
    findings = _findings_with(bad, "substituted_wheel")
    assert findings and findings[0]["stage"] == "post_publication"

    missing = ev.verify_manifest(manifest, dist["dir"], published={})
    assert "published_hash_missing" in _codes(missing)
    assert missing["verdict"] == ev.VERDICT_INCOMPLETE


# ---------------------------------------------------------------------------
# 2. Evidence reconciliation: deterministic gap detection
# ---------------------------------------------------------------------------

def test_evidence_valid_set_passes(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_PASS
    assert report["stage_verdicts"]["qualification"] == ev.VERDICT_PASS


def test_missing_mandatory_proof_is_never_pass(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"], records=[])
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_INCOMPLETE
    assert report["verdict"] != ev.VERDICT_PASS
    assert report["stage_verdicts"]["qualification"] == ev.VERDICT_INCOMPLETE
    missing = _findings_with(report, "missing_round")
    assert len(missing) == len(BASE_ROUNDS)


def test_omitted_round_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["records"] = [
        r for r in observed["records"] if r["id"] != "R07"]
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_INCOMPLETE
    findings = _findings_with(report, "missing_round")
    assert [f["ref"] for f in findings] == ["R07"]


def test_missing_unattended_days_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["records"] = [
        r for r in observed["records"]
        if r["kind"] != "unattended_day"]
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_INCOMPLETE
    refs = sorted(f["ref"] for f in _findings_with(
        report, "missing_unattended_day"))
    assert refs == ["DayA", "DayB"]


def test_duplicate_ids_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["records"].append(
        {"id": "R05", "kind": "round", "verdict": "PASS"})
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    findings = _findings_with(report, "duplicate_id")
    assert [f["ref"] for f in findings] == ["R05"]


def test_old_evidence_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"],
                      evidence_freeze_after="2026-06-01T00:00:00Z")
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["records"][0]["timestamp"] = "2026-05-01T00:00:00Z"
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_INCOMPLETE
    findings = _findings_with(report, "stale_evidence")
    assert findings and findings[0]["ref"] == "R01"


def test_evidence_bound_to_superseded_commit_is_stale(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["records"][1]["commit"] = "0" * 40
    report = ev.validate_evidence(plan, observed)
    assert "stale_evidence" in _codes(report)
    stale = _findings_with(report, "stale_evidence")
    assert stale[0]["ref"] == "R02"


def test_changed_report_bytes_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])

    evidence_dir = tmp_path / "evidence"
    (evidence_dir / "R01").mkdir(parents=True)
    report_file = evidence_dir / "R01" / "report.md"
    report_file.write_text("round R01 verdict PASS", encoding="utf-8")
    sealed_sum = _sha_file(report_file)
    observed["sealed_sums"] = {"R01/report.md": sealed_sum}
    observed["records"][0]["evidence_file"] = "R01/report.md"
    observed["records"][0]["evidence_sha256"] = sealed_sum
    (evidence_dir / "SHA256SUMS").write_text(
        f"{sealed_sum}  R01/report.md\n", encoding="utf-8")

    clean = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert clean["verdict"] == ev.VERDICT_PASS

    report_file.write_text("round R01 verdict PASS (edited)",
                           encoding="utf-8")
    report = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert report["verdict"] == ev.VERDICT_FAIL
    changed = _findings_with(report, "changed_report_bytes")
    assert changed and changed[0]["ref"] == "R01/report.md"


def test_record_claiming_unsealed_hash_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    report_file = evidence_dir / "R01" / "report.md"
    report_file.parent.mkdir()
    report_file.write_text("original", encoding="utf-8")
    observed["sealed_sums"] = {"R01/report.md": _sha_file(report_file)}
    observed["records"][0]["evidence_file"] = "R01/report.md"
    observed["records"][0]["evidence_sha256"] = _sha_bytes(b"different claim")
    report = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert "changed_report_bytes" in _codes(report)


def test_wrong_profile_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"],
                              profile="hosted-frontier")
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "wrong_profile" in _codes(report)


def test_mismatched_commit_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"],
                              candidate_commit="f" * 40)
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "mismatched_commit" in _codes(report)


def test_missing_ci_shard_detected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["ci_jobs"] = [
        {"name": "preflight", "status": "success"},
        {"name": "quality-gates", "status": "failure"},
    ]
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    shard = _findings_with(report, "missing_ci_shard")
    assert [f["ref"] for f in shard] == ["browser-layout"]
    assert shard[0]["stage"] == "remote_ci"
    not_green = _findings_with(report, "ci_job_not_green")
    assert [f["ref"] for f in not_green] == ["quality-gates"]


def test_substituted_wheel_in_observed_distribution(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["distribution_sha256"]["wheel"] = _sha_bytes(b"fake wheel")
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    mismatch = _findings_with(report, "distribution_hash_mismatch")
    assert mismatch and "substitution" in mismatch[0]["message"].lower()


def test_frozen_document_hash_enforced(tmp_path):
    dist = _make_dist(tmp_path)
    doc = tmp_path / "15-round-plan.md"
    doc.write_text("# frozen plan document\n", encoding="utf-8")
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"],
                      frozen_documents=[{"path": "15-round-plan.md",
                                         "sha256": _sha_file(doc)}])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])

    clean = ev.validate_evidence(plan, observed, frozen_base=tmp_path)
    assert clean["verdict"] == ev.VERDICT_PASS

    doc.write_text("# altered plan document\n", encoding="utf-8")
    report = ev.validate_evidence(plan, observed, frozen_base=tmp_path)
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "frozen_document_mismatch" in _codes(report)


def test_cleanup_and_approval_required(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"],
                              cleanup={"completed": False},
                              approval={"present": False})
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_INCOMPLETE
    assert "cleanup_missing" in _codes(report)
    approval = _findings_with(report, "approval_missing")
    assert approval and approval[0]["stage"] == "approval"


def test_post_publication_stage_distinct(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"],
                      required_stages=[
                          "local_readiness", "remote_ci", "qualification",
                          "approval", "post_publication"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    report = ev.validate_evidence(plan, observed)
    assert "post_publication_unverified" in _codes(report)
    assert report["stage_verdicts"]["post_publication"] == ev.VERDICT_INCOMPLETE

    verified = ev.validate_evidence(
        plan, observed,
        published={"wheel": dist["wheel_sha"], "sdist": dist["sdist_sha"]})
    assert verified["verdict"] == ev.VERDICT_PASS
    assert verified["stage_verdicts"]["post_publication"] == ev.VERDICT_PASS


def test_exceptions_tracked_with_owners(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["records"] = [
        r for r in observed["records"] if r["id"] != "R13"]
    plan["exceptions"] = [{
        "id": "R13", "owner": "release-owner", "status": "deferred",
        "reason": "human participant cohort scheduled separately"}]

    deferred = ev.validate_evidence(plan, observed)
    # A deferred exception is tracked but does NOT waive missing proof.
    assert deferred["verdict"] == ev.VERDICT_INCOMPLETE
    assert "missing_round" in _codes(deferred)
    assert "tracked_exception" in _codes(deferred)

    plan["exceptions"][0]["status"] = "accepted"
    accepted = ev.validate_evidence(plan, observed)
    assert accepted["verdict"] == ev.VERDICT_PASS_WITH_EXCEPTIONS
    missing_r13 = [f for f in _findings_with(accepted, "missing_round")
                   if f["ref"] == "R13"]
    assert missing_r13 == []
    tracked = _findings_with(accepted, "tracked_exception")
    assert tracked and tracked[0]["ref"] == "R13"


# ---------------------------------------------------------------------------
# 3. Disposable promotion dry runs
# ---------------------------------------------------------------------------

def test_promotion_dry_run_valid_succeeds(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    report = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval())
    assert report["verdict"] == ev.VERDICT_PASS
    assert dest.is_dir()
    for name in report["promoted"]:
        assert (dest / name).is_file()
    entry = next(a for a in manifest["artifacts"] if a["kind"] == "wheel")
    assert _sha_file(dest / entry["name"]) == entry["sha256"]
    assert (dest / "SHA256SUMS").is_file()
    assert (dest / "artifact-manifest.json").is_file()
    # Staging leftovers must be cleaned up.
    assert not list(dest.parent.glob(".wp9628-staging-*"))


def test_promotion_refuses_unauthorized_publication(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    report = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=None)
    assert report["verdict"] == "REFUSED"
    assert report["code"] == "unauthorized_publication"
    assert report["destination_untouched"] is True
    assert not dest.exists()

    bogus = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed,
        approval={"present": False, "owner": ""})
    assert bogus["code"] == "unauthorized_publication"
    assert not dest.exists()


def test_promotion_refuses_changed_bytes(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    dist["wheel"].write_bytes(dist["wheel"].read_bytes() + b"x")
    report = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval())
    assert report["verdict"] == "REFUSED"
    assert report["code"] == "byte_mismatch"
    assert not dest.exists()


def test_promotion_refuses_incomplete_plan(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["records"] = [
        r for r in observed["records"] if r["id"] != "R15"]
    dest = tmp_path / "promoted"

    report = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval())
    assert report["verdict"] == "REFUSED"
    assert report["code"] == "incomplete_plan"
    assert not dest.exists()


def test_promotion_refuses_remote_destination(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])

    for remote in ("https://pypi.org/manage/", "pypi:upload", "git+ssh://x"):
        report = ev.promote_dry_run(
            manifest, dist["dir"], remote, plan, observed,
            approval=_approval())
        assert report["verdict"] == "REFUSED"
        assert report["code"] == "invalid_destination"


def test_promotion_refuses_destination_inside_dist(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    report = ev.promote_dry_run(
        manifest, dist["dir"], dist["dir"] / "promoted", plan, observed,
        approval=_approval())
    assert report["code"] == "invalid_destination"


def test_promotion_recovery_after_refusal(tmp_path):
    dist = _make_dist(tmp_path)
    original_wheel = dist["wheel"].read_bytes()
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    # Refusal first: changed bytes leave the destination untouched.
    dist["wheel"].write_bytes(original_wheel + b"drift")
    refused = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval())
    assert refused["verdict"] == "REFUSED"
    assert not dest.exists()

    # Recovery: restore the exact verified bytes, then promote successfully.
    dist["wheel"].write_bytes(original_wheel)
    recovered = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval())
    assert recovered["verdict"] == ev.VERDICT_PASS
    assert (dest / "pedacito-0.9.6-py3-none-any.whl").is_file()


def test_promotion_recover_cleans_leftover_staging(tmp_path):
    dest = tmp_path / "promoted"
    dest.mkdir()
    (dest / "partial.bin").write_text("moved before interruption",
                                      encoding="utf-8")
    staging = tmp_path / ".wp9628-staging-4242"
    staging.mkdir()
    (staging / "transaction.json").write_text(json.dumps({
        "dest": str(dest), "moved": ["partial.bin"], "created_dest": True,
    }), encoding="utf-8")

    report = ev.promote_recover(staging)
    assert report["rolled_back"] == ["partial.bin"]
    assert not (dest / "partial.bin").exists()
    assert not staging.exists()


# ---------------------------------------------------------------------------
# 4. v0.9.5 closeout evidence-gap fixture (read-only reference file)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not V095_READINESS.is_file(),
                    reason="v0.9.5 closeout fixture not present on this host")
def test_v095_closeout_is_an_evidence_gap_fixture():
    before = _sha_file(V095_READINESS)
    text = V095_READINESS.read_text(encoding="utf-8")

    wheel_m = re.search(
        r"pedacito-0\.9\.5-py3-none-any\.whl`\s*\(`([0-9a-f]{64})`\)", text)
    sdist_m = re.search(
        r"pedacito-0\.9\.5\.tar\.gz`\s*\(`([0-9a-f]{64})`\)", text)
    qualified_m = re.search(
        r"Qualified Wheel Reference:?\*{0,2}\s*`([0-9a-f]{64})`", text)
    assert wheel_m and sdist_m and qualified_m, "fixture layout changed"
    published_wheel, published_sdist = wheel_m.group(1), sdist_m.group(1)
    qualified_wheel = qualified_m.group(1)

    round_line = next(
        line for line in text.splitlines()
        if "post-fix re-verification rounds" in line)
    observed_round_ids = re.findall(r"\bR\d{2}\b", round_line)
    assert len(observed_round_ids) == 9, "fixture round claims changed"

    plan = _base_plan(published_wheel, published_sdist,
                      candidate_commit=(
                          "6f707d0de241378efed377e8c25acd8d8de604e3"),
                      qualified_wheel_sha256=qualified_wheel,
                      required_ci_jobs=[], require_cleanup=False)
    observed = _base_observed(published_wheel, published_sdist,
                              candidate_commit=plan["candidate_commit"],
                              records=[
                                  {"id": rid, "kind": "round",
                                   "verdict": "PASS"}
                                  for rid in observed_round_ids],
                              ci_jobs=[],
                              approval={"present": True,
                                        "owner": "fixture",
                                        "at": "2026-12-19T00:00:00Z"})

    report = ev.validate_evidence(plan, observed)

    # Gap 1: duplicate round IDs (R05 claimed in both the F and A scopes).
    duplicate = _findings_with(report, "duplicate_id")
    assert [f["ref"] for f in duplicate] == ["R05"]

    # Gap 2: unattended Day A/B workdays are missing (deferred in closeout).
    day_refs = sorted(f["ref"] for f in _findings_with(
        report, "missing_unattended_day"))
    assert day_refs == ["DayA", "DayB"]

    # Gap 3: rounds without observed evidence, including deferred R13.
    missing_rounds = {f["ref"] for f in _findings_with(report, "missing_round")}
    expected_missing = set(plan["expected_rounds"]) - set(observed_round_ids)
    assert missing_rounds == expected_missing
    assert "R13" in missing_rounds

    # Gap 4: qualified wheel hash differs from the published wheel hash.
    reconciliation = _findings_with(
        report, "qualification_reconciliation_required")
    assert reconciliation
    assert "do not establish a product defect" in reconciliation[0]["message"]

    # The closeout must never reconcile as a clean PASS.
    assert report["verdict"] in (ev.VERDICT_FAIL, ev.VERDICT_INCOMPLETE)

    # The fixture is read-only: hashes alone must not be reported as a defect.
    assert _sha_file(V095_READINESS) == before


# ---------------------------------------------------------------------------
# 5. CLI end-to-end
# ---------------------------------------------------------------------------

def test_cli_record_verify_and_promote(tmp_path):
    dist = _make_dist(tmp_path)
    original_wheel = dist["wheel"].read_bytes()
    manifest_path = _write_json(tmp_path / "manifest.json",
                                _base_manifest(dist))

    result = _run_cli("manifest", "verify", "--manifest", str(manifest_path),
                      "--dist", str(dist["dir"]))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS" in result.stdout

    dist["wheel"].write_bytes(dist["wheel"].read_bytes() + b"drift")
    result = _run_cli("manifest", "verify", "--manifest", str(manifest_path),
                      "--dist", str(dist["dir"]))
    assert result.returncode == 1
    assert "substituted_wheel" in result.stdout

    # Restore the exact verified bytes for the promotion rehearsal.
    dist["wheel"].write_bytes(original_wheel)
    result = _run_cli(
        "promote", "dry-run",
        "--manifest", str(manifest_path),
        "--dist", str(dist["dir"]),
        "--dest", str(tmp_path / "promoted"),
        "--plan", str(_write_json(
            tmp_path / "plan.json",
            _base_plan(dist["wheel_sha"], dist["sdist_sha"]))),
        "--observed", str(_write_json(
            tmp_path / "observed.json",
            _base_observed(dist["wheel_sha"], dist["sdist_sha"]))),
        "--approval", str(_write_json(
            tmp_path / "approval.json", _approval())))
    assert result.returncode == 0, result.stdout + result.stderr

    result = _run_cli(
        "promote", "dry-run",
        "--manifest", str(manifest_path),
        "--dist", str(dist["dir"]),
        "--dest", str(tmp_path / "promoted2"),
        "--plan", str(_write_json(
            tmp_path / "plan.json",
            _base_plan(dist["wheel_sha"], dist["sdist_sha"]))),
        "--observed", str(_write_json(
            tmp_path / "observed.json",
            _base_observed(dist["wheel_sha"], dist["sdist_sha"]))),
        "--approval", str(_write_json(
            tmp_path / "no-approval.json", {"present": False})))
    assert result.returncode == 1
    assert "unauthorized_publication" in result.stdout


def test_cli_evidence_validate_exit_codes(tmp_path):
    dist = _make_dist(tmp_path)
    plan_path = _write_json(tmp_path / "plan.json",
                            _base_plan(dist["wheel_sha"], dist["sdist_sha"]))
    observed_path = _write_json(
        tmp_path / "observed.json",
        _base_observed(dist["wheel_sha"], dist["sdist_sha"]))

    result = _run_cli("evidence", "validate", "--plan", str(plan_path),
                      "--observed", str(observed_path))
    assert result.returncode == 0, result.stdout + result.stderr

    observed_path = _write_json(
        tmp_path / "observed.json",
        _base_observed(dist["wheel_sha"], dist["sdist_sha"], records=[]))
    result = _run_cli("evidence", "validate", "--plan", str(plan_path),
                      "--observed", str(observed_path))
    assert result.returncode == 1
    assert "INCOMPLETE" in result.stdout