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
        built_at="2026-12-18T00:00:00+00:00", immutable=True)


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
        "approval": {
            "present": True, "owner": "release-owner",
            "at": "2026-12-18T00:00:00Z",
            "release": "v0.9.6",
            "candidate_commit": COMMIT,
            "wheel_sha256": wheel_sha,
            "sdist_sha256": sdist_sha,
            "approve_publication": "approve",
        },
    }
    observed.update(overrides)
    return observed


def _codes(report: dict) -> set[str]:
    return {f["code"] for f in report["findings"]}


def _findings_with(report: dict, code: str) -> list[dict]:
    return [f for f in report["findings"] if f["code"] == code]


def _approval(dist: dict) -> dict:
    return {
        "present": True, "owner": "release-owner",
        "at": "2026-12-18T00:00:00Z", "scope": "promotion",
        "release": "v0.9.6",
        "candidate_commit": COMMIT,
        "wheel_sha256": dist["wheel_sha"],
        "sdist_sha256": dist["sdist_sha"],
        "approve_publication": "approve",
    }


def _run_cli(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(VALIDATOR), *args],
        capture_output=True, text=True, encoding="utf-8", timeout=timeout, cwd=str(REPO))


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
    manifest = _base_manifest(dist)
    # Replace the sdist with one lacking PKG-INFO and update the manifest
    # hash/size so hashes still match: independent sdist validation must fail.
    _write_sdist(dist["sdist"], pkginfo=False)
    sdist_entry = next(
        a for a in manifest["artifacts"] if a["kind"] == "sdist")
    sdist_entry["sha256"] = _sha_file(dist["sdist"])
    sdist_entry["size"] = dist["sdist"].stat().st_size
    report = ev.verify_manifest(manifest, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "sdist_validation_failed" in _codes(report)
    assert report["sdist_check"]["passed"] is False

    # build_manifest itself rejects an sdist without PKG-INFO/version.
    with pytest.raises(ev.ValidatorError, match="release_version_mismatch"):
        _base_manifest(dist)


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
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist))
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
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist))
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
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist))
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
            approval=_approval(dist))
        assert report["verdict"] == "REFUSED"
        assert report["code"] == "invalid_destination"


def test_promotion_refuses_destination_inside_dist(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    report = ev.promote_dry_run(
        manifest, dist["dir"], dist["dir"] / "promoted", plan, observed,
        approval=_approval(dist))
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
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist))
    assert refused["verdict"] == "REFUSED"
    assert not dest.exists()

    # Recovery: restore the exact verified bytes, then promote successfully.
    dist["wheel"].write_bytes(original_wheel)
    recovered = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist))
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
                              approval={
                                  "present": True, "owner": "fixture",
                                  "at": "2026-12-19T00:00:00Z",
                                  "release": "v0.9.6",
                                  "candidate_commit":
                                      "6f707d0de241378efed377e8c25acd8d8de604e3",
                                  "wheel_sha256": published_wheel,
                                  "sdist_sha256": published_sdist})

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

# ---------------------------------------------------------------------------
# 6. REPAIR-1 regressions: manifest↔plan binding, verify gates, traversal,
#    silent-bypass fixes
# ---------------------------------------------------------------------------

def test_promotion_refuses_manifest_plan_commit_mismatch(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    manifest["commit"] = "f" * 40
    report = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist))
    assert report["verdict"] == "REFUSED"
    assert report["code"] == "manifest_plan_mismatch"
    assert _findings_with(report, "manifest_plan_commit_mismatch")
    assert not dest.exists()


def test_promotion_refuses_manifest_plan_wheel_mismatch(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    for artifact in manifest["artifacts"]:
        if artifact["kind"] == "wheel":
            artifact["sha256"] = "e" * 64
    report = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist))
    assert report["verdict"] == "REFUSED"
    assert report["code"] == "manifest_plan_mismatch"
    assert _findings_with(report, "manifest_plan_distribution_mismatch")
    assert not dest.exists()


def test_promotion_forwards_frozen_base_to_evidence(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    doc = tmp_path / "frozen-plan.md"
    doc.write_text("# frozen\n", encoding="utf-8")
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"],
                      frozen_documents=[{"path": "frozen-plan.md",
                                         "sha256": _sha_file(doc)}])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    # Without the frozen base, the document resolves against cwd and fails.
    refused = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist))
    assert refused["verdict"] == "REFUSED"
    assert "frozen_document_mismatch" in _codes(
        {"findings": refused["findings"]})

    ok = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed, approval=_approval(dist),
        frozen_base=tmp_path)
    assert ok["verdict"] == ev.VERDICT_PASS


def test_verify_requires_exactly_one_wheel_and_sdist(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)

    duplicated = json.loads(json.dumps(manifest))
    wheel = next(a for a in duplicated["artifacts"] if a["kind"] == "wheel")
    duplicated["artifacts"].append(json.loads(json.dumps(wheel)))
    report = ev.verify_manifest(duplicated, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert _findings_with(report, "artifact_count_invalid")

    emptied = json.loads(json.dumps(manifest))
    emptied["artifacts"] = []
    report = ev.verify_manifest(emptied, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert len(_findings_with(report, "artifact_count_invalid")) == 2


def test_verify_rejects_empty_commit_and_non_immutable_storage(tmp_path):
    dist = _make_dist(tmp_path)

    empty_commit = _base_manifest(dist)
    empty_commit["commit"] = ""
    report = ev.verify_manifest(empty_commit, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert _findings_with(report, "manifest_schema_invalid")

    mutable = _base_manifest(dist)
    mutable["storage"]["immutable"] = False
    report = ev.verify_manifest(mutable, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert _findings_with(report, "storage_not_immutable")


def test_verify_rejects_untracked_dist_files(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)

    clean = ev.verify_manifest(manifest, dist["dir"])
    assert clean["verdict"] == ev.VERDICT_PASS

    # The manifest file itself is an allowed extra...
    (dist["dir"] / "artifact-manifest.json").write_text("{}", encoding="utf-8")
    with_manifest = ev.verify_manifest(manifest, dist["dir"])
    assert with_manifest["verdict"] == ev.VERDICT_PASS

    # ...but any other untracked file (or subdirectory) is refused.
    (dist["dir"] / "stowaway.bin").write_bytes(b"x")
    report = ev.verify_manifest(manifest, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    untracked = _findings_with(report, "untracked_dist_file")
    assert [f["ref"] for f in untracked] == ["stowaway.bin"]
    (dist["dir"] / "stowaway.bin").unlink()
    (dist["dir"] / "artifact-manifest.json").unlink()


def test_verify_rejects_unsafe_artifact_names(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)

    for bad_name in ("../evil.whl", "sub/evil.whl", "/abs/evil.whl",
                     "a\\b.whl", ""):
        mutated = json.loads(json.dumps(manifest))
        mutated["artifacts"][0]["name"] = bad_name
        report = ev.verify_manifest(mutated, dist["dir"])
        assert report["verdict"] == ev.VERDICT_FAIL, bad_name
        assert _findings_with(report, "unsafe_artifact_name"), bad_name


def test_verify_rejects_symlink_artifact(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    outside = tmp_path / "outside.whl"
    outside.write_bytes(dist["wheel"].read_bytes())
    link = dist["dir"] / "link.whl"
    link.symlink_to(outside)
    for artifact in manifest["artifacts"]:
        if artifact["kind"] == "wheel":
            artifact["name"] = "link.whl"
    report = ev.verify_manifest(manifest, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert _findings_with(report, "unsafe_artifact_path")
    assert _findings_with(report, "untracked_dist_file")


def test_sealed_sums_traversal_rejected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    victim = tmp_path / "escape.md"
    victim.write_text("outside the evidence dir", encoding="utf-8")
    observed["sealed_sums"] = {"../escape.md": _sha_file(victim)}

    report = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert report["verdict"] == ev.VERDICT_FAIL
    unsafe = _findings_with(report, "unsafe_evidence_path")
    assert unsafe and unsafe[0]["ref"] == "../escape.md"
    assert victim.is_file(), "traversal target must never be touched"


def test_sha256sums_traversal_rejected(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    victim = tmp_path / "outside.txt"
    victim.write_text("do not read", encoding="utf-8")
    (evidence_dir / "SHA256SUMS").write_text(
        f"{_sha_file(victim)}  ../outside.txt\n", encoding="utf-8")

    report = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert report["verdict"] == ev.VERDICT_FAIL
    assert _findings_with(report, "unsafe_evidence_path")
    assert victim.is_file()


def test_promote_recover_never_unlinks_outside_dest(tmp_path):
    dest = tmp_path / "promoted"
    dest.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8")

    staging = tmp_path / ".wp9628-staging-1"
    staging.mkdir()
    (staging / "transaction.json").write_text(json.dumps({
        "dest": str(dest), "moved": ["../victim.txt"], "created_dest": False,
    }), encoding="utf-8")
    report = ev.promote_recover(staging)
    assert report["rolled_back"] == []
    assert report["skipped"] == ["../victim.txt"]
    assert victim.is_file(), "recover must never unlink outside dest"
    assert not staging.exists()

    # Transaction without an explicit dest: no file rollback at all.
    staging2 = tmp_path / ".wp9628-staging-2"
    staging2.mkdir()
    (staging2 / "transaction.json").write_text(json.dumps({
        "moved": ["anything.bin"],
    }), encoding="utf-8")
    report2 = ev.promote_recover(staging2)
    assert report2["rolled_back"] == []
    assert report2["note"]


def test_promote_disjointness_resolves_symlinked_dest(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    alias = tmp_path / "alias"
    alias.symlink_to(dist["dir"])

    report = ev.promote_dry_run(
        manifest, dist["dir"], alias, plan, observed, approval=_approval(dist))
    assert report["verdict"] == "REFUSED"
    assert report["code"] == "invalid_destination"


def test_missing_timestamp_with_freeze_is_incomplete(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"],
                      evidence_freeze_after="2026-06-01T00:00:00Z")
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    # No record carries a timestamp while a freeze window is configured.
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_INCOMPLETE
    missing_ts = _findings_with(report, "missing_evidence_timestamp")
    assert len(missing_ts) == len(observed["records"])


def test_sha256sums_checked_even_without_sealed_sums(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed.pop("sealed_sums", None)
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()

    # No SHA256SUMS at all -> incomplete, never pass.
    report = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert report["verdict"] == ev.VERDICT_INCOMPLETE
    assert "sha256sums_missing" in _codes(report)

    # SHA256SUMS present but the listed file is missing.
    (evidence_dir / "SHA256SUMS").write_text(
        f"{'0' * 64}  R01/report.md\n", encoding="utf-8")
    report = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "sealed_integrity_failed" in _codes(report)

    # SHA256SUMS present, file exists, bytes changed.
    report_file = evidence_dir / "R01" / "report.md"
    report_file.parent.mkdir()
    report_file.write_text("changed", encoding="utf-8")
    (evidence_dir / "SHA256SUMS").write_text(
        f"{_sha_bytes(b'original')}  R01/report.md\n", encoding="utf-8")
    report = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "changed_report_bytes" in _codes(report)

    # Matching bytes -> no integrity findings.
    (evidence_dir / "SHA256SUMS").write_text(
        f"{_sha_file(report_file)}  R01/report.md\n", encoding="utf-8")
    report = ev.validate_evidence(plan, observed, evidence_dir=evidence_dir)
    assert report["verdict"] == ev.VERDICT_PASS


def test_unassessed_stages_are_not_assessed_as_pass(tmp_path):
    dist = _make_dist(tmp_path)

    # Empty required_ci_jobs -> remote_ci NOT_ASSESSED (never PASS).
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"],
                      required_ci_jobs=[])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_PASS
    assert report["stage_verdicts"]["remote_ci"] == ev.VERDICT_NOT_ASSESSED

    # Approval omitted from required stages -> approval NOT_ASSESSED.
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"],
                      required_stages=["local_readiness", "remote_ci",
                                       "qualification"])
    report = ev.validate_evidence(plan, observed)
    assert report["stage_verdicts"]["approval"] == ev.VERDICT_NOT_ASSESSED

    # Early schema failure -> everything but the failing stage NOT_ASSESSED.
    broken_plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    del broken_plan["candidate_commit"]
    report = ev.validate_evidence(broken_plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    stages = report["stage_verdicts"]
    assert stages["local_readiness"] == ev.VERDICT_FAIL
    for stage in ("remote_ci", "qualification", "approval",
                  "post_publication"):
        assert stages[stage] == ev.VERDICT_NOT_ASSESSED, stage


def test_duplicate_ci_job_names_cannot_be_overwritten(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["ci_jobs"] = [
        {"name": "preflight", "status": "failure"},
        {"name": "preflight", "status": "success"},
        {"name": "quality-gates", "status": "success"},
        {"name": "browser-layout", "status": "success"},
    ]
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    duplicates = _findings_with(report, "duplicate_ci_job")
    assert [f["ref"] for f in duplicates] == ["preflight"]
    not_green = _findings_with(report, "ci_job_not_green")
    assert [f["ref"] for f in not_green] == ["preflight"]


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
            tmp_path / "approval.json", _approval(dist))))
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


# ---------------------------------------------------------------------------
# 7. WP-9319 RI-02 / RI-06 integrity negative controls
# ---------------------------------------------------------------------------

def test_manifest_build_rejects_tag_version_mismatch_and_placeholder(tmp_path):
    dist = _make_dist(tmp_path)
    # Wheel/sdist say 0.9.6, tag says v0.9.5 -> refused.
    with pytest.raises(ev.ValidatorError, match="release_version_mismatch"):
        ev.build_manifest(dist["dir"], COMMIT, repo=dist["repo"],
                          release="v0.9.5", immutable=True)
    # Non-canonical PEP 440 / placeholder tags are refused.
    for bad_tag in ("v0.9.6-foo", "v0.9.6-rc1", "vPENDING", "0.9.6"):
        with pytest.raises(ev.ValidatorError,
                           match="release_version_mismatch"):
            ev.build_manifest(dist["dir"], COMMIT, repo=dist["repo"],
                              release=bad_tag, immutable=True)
    # PENDING placeholder commit is not a strict 40-hex SHA.
    with pytest.raises(ev.ValidatorError, match="invalid_sha_format"):
        ev.build_manifest(dist["dir"], "PENDING-G6B-FREEZE:" + "a" * 24,
                          repo=dist["repo"], release="v0.9.6",
                          immutable=True)


def test_manifest_build_and_verify_reject_wheel_sdist_version_drift(tmp_path):
    dist = _make_dist(tmp_path)
    # Rebuild both artifacts at 0.9.5 but ask for tag v0.9.6 -> refused.
    with zipfile.ZipFile(dist["wheel"], "w") as archive:
        archive.writestr(
            "pedacito-0.9.5.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: pedacito\nVersion: 0.9.5\n")
        archive.writestr("pedacito/__init__.py", "VERSION = '0.9.5'\n")
    _write_sdist(dist["sdist"], version="0.9.5")
    with pytest.raises(ev.ValidatorError, match="release_version_mismatch"):
        ev.build_manifest(dist["dir"], COMMIT, repo=dist["repo"],
                          release="v0.9.6", immutable=True)

    # A valid manifest verified against a wheel whose METADATA version
    # drifted (same bytes/hash) is refused with release_version_mismatch.
    (tmp_path / "v2").mkdir()
    dist2 = _make_dist(tmp_path / "v2")
    manifest = _base_manifest(dist2)
    wheel_entry = next(
        a for a in manifest["artifacts"] if a["kind"] == "wheel")
    with zipfile.ZipFile(dist2["wheel"], "w") as archive:
        archive.writestr(
            "pedacito-0.9.6.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: pedacito\nVersion: 0.9.5\n")
        archive.writestr("pedacito/__init__.py", "VERSION = '0.9.5'\n")
    wheel_entry["sha256"] = _sha_file(dist2["wheel"])
    wheel_entry["size"] = dist2["wheel"].stat().st_size
    report = ev.verify_manifest(manifest, dist2["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "release_version_mismatch" in _codes(report)

    # Manifest release != f"v{version}".
    bad_manifest = json.loads(json.dumps(manifest))
    bad_manifest["release"] = "v0.9.5"
    report = ev.verify_manifest(bad_manifest, dist2["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "release_version_mismatch" in _codes(report)


def test_manifest_verify_checks_artifact_size(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    wheel_entry = next(
        a for a in manifest["artifacts"] if a["kind"] == "wheel")
    wheel_entry["size"] += 1
    report = ev.verify_manifest(manifest, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "artifact_size_mismatch" in _codes(report)


def test_manifest_storage_immutable_is_explicit_not_hardcoded(tmp_path):
    dist = _make_dist(tmp_path)
    mutable = ev.build_manifest(
        dist["dir"], COMMIT, repo=dist["repo"], release="v0.9.6",
        built_at="2026-12-18T00:00:00+00:00")
    assert mutable["storage"]["immutable"] is False
    report = ev.verify_manifest(mutable, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "storage_not_immutable" in _codes(report)

    # CLI record without --immutable fails verification; with it passes.
    manifest_path = tmp_path / "cli-manifest.json"
    result = _run_cli(
        "manifest", "record", "--dist", str(dist["dir"]),
        "--commit", COMMIT, "--release", "v0.9.6",
        "--repo", str(dist["repo"]), "--out", str(manifest_path))
    assert result.returncode == 0, result.stdout + result.stderr
    verify = _run_cli(
        "manifest", "verify", "--manifest", str(manifest_path),
        "--dist", str(dist["dir"]))
    assert verify.returncode == 1
    assert "storage_not_immutable" in verify.stdout
    result = _run_cli(
        "manifest", "record", "--dist", str(dist["dir"]),
        "--commit", COMMIT, "--release", "v0.9.6", "--immutable",
        "--repo", str(dist["repo"]), "--out", str(manifest_path))
    assert result.returncode == 0, result.stdout + result.stderr
    verify = _run_cli(
        "manifest", "verify", "--manifest", str(manifest_path),
        "--dist", str(dist["dir"]))
    assert verify.returncode == 0, verify.stdout + verify.stderr


def test_evidence_rejects_pending_placeholders(tmp_path):
    _make_dist(tmp_path)
    placeholder = "PENDING-G6B-FREEZE:" + "0" * 32
    plan = _base_plan(placeholder, placeholder,
                      candidate_commit=placeholder,
                      qualified_wheel_sha256=placeholder)
    observed = _base_observed(placeholder, placeholder,
                              candidate_commit=placeholder)
    observed["approval"] = {
        "present": True, "owner": "release-owner",
        "release": "v0.9.6",
        "candidate_commit": placeholder,
        "wheel_sha256": placeholder,
        "sdist_sha256": placeholder,
    }
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    invalid = _findings_with(report, "invalid_sha_format")
    assert len(invalid) >= 3
    assert report["verdict"] != ev.VERDICT_PASS


def test_missing_round_day_cleanup_approval_is_incomplete(tmp_path):
    dist = _make_dist(tmp_path)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"],
                              cleanup={"completed": False},
                              approval={"present": False})
    observed["records"] = [
        r for r in observed["records"]
        if r["id"] not in ("R07", "DayA", "DayB")]
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_INCOMPLETE
    codes = _codes(report)
    assert "missing_round" in codes
    assert "missing_unattended_day" in codes
    assert "cleanup_missing" in codes
    assert "approval_missing" in codes


def test_candidate_reconciliation_cannot_waive_qualified_wheel_mismatch(tmp_path):
    dist = _make_dist(tmp_path)
    other = _sha_bytes(b"a different wheel")
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"],
                      qualified_wheel_sha256=other)
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed["records"].append({
        "id": "RECON-1", "kind": "reconciliation", "verdict": "PASS",
    })
    report = ev.validate_evidence(plan, observed)
    assert report["verdict"] == ev.VERDICT_FAIL
    assert report["verdict"] != ev.VERDICT_PASS
    findings = _findings_with(
        report, "qualification_reconciliation_required")
    assert findings and all(f["severity"] == ev.SEV_FAIL for f in findings)

    manifest = _base_manifest(dist)
    dest = tmp_path / "promoted"
    refusal = ev.promote_dry_run(
        manifest, dist["dir"], dest, plan, observed,
        approval={**_approval(dist), "wheel_sha256": dist["wheel_sha"]})
    assert refusal["verdict"] == "REFUSED"
    assert not dest.exists()


def test_substituted_artifacts_with_regenerated_manifest_fail_closed(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    # Flip 1 byte in the wheel: the old approved manifest catches it.
    original_wheel = dist["wheel"].read_bytes()
    dist["wheel"].write_bytes(original_wheel + b"X")
    old_report = ev.verify_manifest(manifest, dist["dir"])
    assert old_report["verdict"] == ev.VERDICT_FAIL
    assert "substituted_wheel" in _codes(old_report)

    # Rebuild a valid but different wheel (same declared version) and
    # regenerate a self-consistent manifest.
    with zipfile.ZipFile(dist["wheel"], "w") as archive:
        archive.writestr(
            "pedacito-0.9.6.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: pedacito\nVersion: 0.9.6\n")
        archive.writestr("pedacito/__init__.py", "VERSION = '0.9.6'\n# changed\n")
    regen = _base_manifest(dist)
    assert regen["artifacts"] != manifest["artifacts"]

    # The self-consistent replacement manifest no longer matches the frozen
    # plan's approved hash and is refused before any write.
    refused = ev.promote_dry_run(
        regen, dist["dir"], dest, plan, observed,
        approval=_approval(dist))
    assert refused["verdict"] == "REFUSED"
    assert refused["code"] in ("manifest_plan_mismatch",
                               "unauthorized_publication")
    assert not dest.exists()

    # Same for a 1-byte sdist substitution with regenerated manifest.
    (tmp_path / "sdist-case").mkdir()
    dist2 = _make_dist(tmp_path / "sdist-case")
    manifest2 = _base_manifest(dist2)
    plan2 = _base_plan(dist2["wheel_sha"], dist2["sdist_sha"])
    observed2 = _base_observed(dist2["wheel_sha"], dist2["sdist_sha"])
    dist2["sdist"].write_bytes(dist2["sdist"].read_bytes() + b"X")
    old_sdist_report = ev.verify_manifest(manifest2, dist2["dir"])
    assert old_sdist_report["verdict"] == ev.VERDICT_FAIL
    assert "artifact_hash_mismatch" in _codes(old_sdist_report)
    # Rewrite a valid sdist with different bytes (same version).
    with tarfile.open(dist2["sdist"], "w:gz") as archive:
        pkginfo = (
            b"Metadata-Version: 2.1\nName: pedacito\nVersion: 0.9.6\n")
        info = tarfile.TarInfo("pedacito-0.9.6/PKG-INFO")
        info.size = len(pkginfo)
        archive.addfile(info, io.BytesIO(pkginfo))
        payload = b'"""changed package."""\n'
        info = tarfile.TarInfo("pedacito-0.9.6/pedacito/__init__.py")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    regen2 = _base_manifest(dist2)
    refused2 = ev.promote_dry_run(
        regen2, dist2["dir"], tmp_path / "promoted2", plan2, observed2,
        approval=_approval(dist2))
    assert refused2["verdict"] == "REFUSED"
    assert not (tmp_path / "promoted2").exists()
    assert manifest2["artifacts"] != regen2["artifacts"]


def test_promotion_refuses_stale_or_unbound_approval(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    plan = _base_plan(dist["wheel_sha"], dist["sdist_sha"])
    observed = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    dest = tmp_path / "promoted"

    good = _approval(dist)
    variants = [
        {**good, "candidate_commit": "f" * 40},
        {**good, "wheel_sha256": _sha_bytes(b"other wheel")},
        {**good, "sdist_sha256": _sha_bytes(b"other sdist")},
        {**good, "release": "v0.9.5"},
        {**good, "approve_publication": "deny"},
    ]
    for bad in variants:
        report = ev.promote_dry_run(
            manifest, dist["dir"], dest, plan, observed, approval=bad)
        assert report["verdict"] == "REFUSED"
        assert report["code"] == "unauthorized_publication"
        assert report["destination_untouched"] is True
        assert not dest.exists()

    # An observed approval bound to another commit fails evidence validation.
    observed_bad = _base_observed(dist["wheel_sha"], dist["sdist_sha"])
    observed_bad["approval"]["candidate_commit"] = "f" * 40
    report = ev.validate_evidence(plan, observed_bad)
    assert report["verdict"] == ev.VERDICT_FAIL
    assert "approval_binding_mismatch" in _codes(report)


# ---------------------------------------------------------------------------
# 8. R12-F2: manifest verify binds top-level and provenance commit identities
# ---------------------------------------------------------------------------

def test_manifest_verify_binds_commit_identity_fields(tmp_path):
    dist = _make_dist(tmp_path)
    manifest = _base_manifest(dist)
    assert ev.verify_manifest(manifest, dist["dir"])["verdict"] == \
        ev.VERDICT_PASS

    other_commit = "f" * 40

    # Top-level commit swapped to another valid SHA while provenance keeps
    # the original commit: must fail at verify level.
    top_swapped = json.loads(json.dumps(manifest))
    top_swapped["commit"] = other_commit
    report = ev.verify_manifest(top_swapped, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    mismatches = _findings_with(
        report, "manifest_provenance_commit_mismatch")
    assert {f["ref"] for f in mismatches} == {
        "pedacito-0.9.6-py3-none-any.whl", "pedacito-0.9.6.tar.gz"}

    # Per-artifact provenance commit swapped on one artifact: must fail.
    prov_swapped = json.loads(json.dumps(manifest))
    wheel_entry = next(
        a for a in prov_swapped["artifacts"] if a["kind"] == "wheel")
    wheel_entry["provenance"]["commit"] = other_commit
    report = ev.verify_manifest(prov_swapped, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    mismatches = _findings_with(
        report, "manifest_provenance_commit_mismatch")
    assert [f["ref"] for f in mismatches] == [
        "pedacito-0.9.6-py3-none-any.whl"]

    # Missing provenance identity on a built distribution: must fail.
    no_prov = json.loads(json.dumps(manifest))
    sdist_entry = next(
        a for a in no_prov["artifacts"] if a["kind"] == "sdist")
    del sdist_entry["provenance"]
    report = ev.verify_manifest(no_prov, dist["dir"])
    assert report["verdict"] == ev.VERDICT_FAIL
    missing = _findings_with(report, "manifest_provenance_missing")
    assert [f["ref"] for f in missing] == ["pedacito-0.9.6.tar.gz"]

    # Missing or malformed provenance commit: must fail.
    for bad_commit in (None, "JUNK", "a" * 39, "A" * 40):
        malformed = json.loads(json.dumps(manifest))
        wheel_entry = next(
            a for a in malformed["artifacts"] if a["kind"] == "wheel")
        if bad_commit is None:
            del wheel_entry["provenance"]["commit"]
        else:
            wheel_entry["provenance"]["commit"] = bad_commit
        report = ev.verify_manifest(malformed, dist["dir"])
        assert report["verdict"] == ev.VERDICT_FAIL, bad_commit

    # Missing/malformed top-level commit: must fail.
    for bad_top in (None, "JUNK", "PENDING-G6B-FREEZE:" + "a" * 24):
        mutated = json.loads(json.dumps(manifest))
        if bad_top is None:
            del mutated["commit"]
        else:
            mutated["commit"] = bad_top
        report = ev.verify_manifest(mutated, dist["dir"])
        assert report["verdict"] == ev.VERDICT_FAIL, bad_top

    # The CLI surfaces the failure with exit code 1.
    manifest_path = _write_json(tmp_path / "manifest-swapped.json", prov_swapped)
    result = _run_cli("manifest", "verify", "--manifest", str(manifest_path),
                      "--dist", str(dist["dir"]))
    assert result.returncode == 1
    assert "manifest_provenance_commit_mismatch" in result.stdout
