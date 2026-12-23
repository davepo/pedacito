"""WP-9319 release-integrity workflow and promotion tests.

Covers the Option 1A exact-byte promotion slice:
* release.yml static invariants (no README mutation, owner-supplied expected
  commit/digests, CI-green gate, tagged-commit changelog, isolated-wheel SBOM
  venv, no --clobber / skip-existing:true, approval environment, action pins);
* mutated release.yml is rejected by both ci_preflight.validate_workflows
  ("validate-ci") and pre_push_check.detect_workflow_drift ("inventory");
* rehearsal covers wheel-assets, manifest-verify and release-hygiene;
* release tag pushes validate tag <-> pyproject/__init__/CHANGELOG.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import ci_preflight  # noqa: E402
import pre_push_check as ppc  # noqa: E402

RELEASE = REPO / ".github" / "workflows" / "release.yml"
CI = REPO / ".github" / "workflows" / "ci.yml"


def _release_text() -> str:
    return RELEASE.read_text(encoding="utf-8")


def _validation_root(tmp_path: Path, release_text: str) -> Path:
    root = tmp_path / "repo"
    wf = root / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(CI.read_text(encoding="utf-8"),
                               encoding="utf-8")
    (wf / "release.yml").write_text(release_text, encoding="utf-8")
    tests = root / "tests"
    tests.mkdir()
    for rel in ci_preflight.SERIAL_ONLY_TESTS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(
            "def test_placeholder():\n    assert True\n", encoding="utf-8")
    for name in ("test_alpha.py", "test_beta.py", "test_gamma.py",
                 "test_delta.py"):
        (tests / name).write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8")
    return root


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    return proc.stdout.strip()


def _tag_repo(tmp_path: Path, py_version: str = "0.9.6",
              init_version: str = "0.9.6",
              changelog_version: str = "0.9.6") -> Path:
    root = tmp_path / "tagrepo"
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "wp9319@example.com")
    _git(root, "config", "user.name", "WP-9319 Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "pedacito"\nversion = "{py_version}"\n',
        encoding="utf-8")
    pkg = root / "pedacito"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        f'__version__ = "{init_version}"\n', encoding="utf-8")
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## v{changelog_version} — 2026-12-20\n\n- notes\n",
        encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "release fixture")
    return root


def test_release_workflow_static_integrity_invariants():
    text = _release_text()
    assert "readme.write_text" not in text
    assert "_rewrite_html_img" not in text and "_rewrite_md_img" not in text
    for token in (
        "expected_commit", "expected_wheel_sha256", "expected_sdist_sha256",
        "build_run_id", "approve_publication", "release-publication",
        "evidence_validator.py manifest verify", "--workflow ci.yml",
        "conclusion", "headSha", "hashlib.sha256", "git rev-parse",
        "--immutable", "SOURCE_DATE_EPOCH",
        "git show \"${COMMIT}:CHANGELOG.md\"",
        "skip-existing: false",
    ):
        assert token in text, token
    assert "--clobber" not in text
    assert "gh release upload" not in text
    # SBOM generation runs from an isolated venv containing the wheel and
    # never invokes the build-tooling environment's cyclonedx-py.
    assert "python -m venv .sbom-venv" in text
    assert ".sbom-venv/bin/python -m pip install dist/*.whl" in text
    assert ".sbom-venv/bin/cyclonedx-py environment" in text
    assert "pip install build twine cyclonedx-py" not in text
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("cyclonedx-py environment"):
            pytest.fail(f"SBOM must not run in build-tools env: {line}")
    # Third-party refs are not mutable branches.
    assert "pypa/gh-action-pypi-publish@release/v1" not in text
    assert "sigstore/gh-action-sigstore-python@v3.5.0" in text
    # Trusted validator is checked out from main, release notes from COMMIT.
    assert "ref: main" in text
    data = ci_preflight.load_workflow(RELEASE)
    jobs = data["jobs"]
    assert jobs["publish"]["environment"] == "release-publication"
    assert "workflow_dispatch" in str(jobs["publish"]["if"])
    assert "approve" in str(jobs["publish"]["if"])


def test_validate_ci_and_inventory_pass_on_repository():
    report = ci_preflight.validate_workflows(REPO)
    assert report["ok"], report["errors"]
    assert ".github/workflows/release.yml" in report["files"]
    drift = ppc.detect_workflow_drift(REPO)
    assert drift["ok"], drift
    assert ".github/workflows/release.yml" in (
        ppc.EXPECTED_WORKFLOW_INVENTORY.get("additional_workflows", {}))


def _mutations():
    original = _release_text()
    publish_if = (
        "    if: github.event_name == 'workflow_dispatch' && "
        "inputs.approve_publication == 'approve'")
    return {
        "tag_push_publish": original.replace(
            publish_if,
            "    if: (github.event_name == 'workflow_dispatch' && "
            "inputs.approve_publication == 'approve') || "
            "startsWith(github.ref, 'refs/tags/')", 1),
        "missing_environment": original.replace(
            "    environment: release-publication\n",
            "    environment: staging\n", 1),
        "missing_validator_verify": original.replace(
            "python scripts/evidence_validator.py manifest verify",
            "python -c \"print('skipped verify')\""),
        "clobber": original.replace(
            "gh release create \"$TAG\"",
            "gh release create \"$TAG\" --clobber", 1),
        "skip_existing_true": original.replace(
            "skip-existing: false", "skip-existing: true", 1),
        "missing_approval_condition": original.replace(
            publish_if,
            "    if: github.event_name == 'workflow_dispatch'", 1),
        "mutable_action_branch": original.replace(
            "actions/checkout@v6", "actions/checkout@main", 1),
        "default_branch_changelog": original.replace(
            "git show \"${COMMIT}:CHANGELOG.md\" > tagged-changelog.md",
            "cp CHANGELOG.md tagged-changelog.md", 1),
        "sbom_build_env": original.replace(
            ".sbom-venv/bin/cyclonedx-py environment",
            "cyclonedx-py environment"),
        "missing_digest_input": original.replace(
            "      expected_sdist_sha256:\n", "      unused_digest:\n", 1),
        "untrusted_validator_checkout": original.replace(
            "          ref: main\n", "          ref: release\n", 1),
    }


@pytest.mark.parametrize("name", list(_mutations()))
def test_mutated_release_workflow_blocked_by_validate_ci_and_inventory(
        tmp_path, name):
    mutated = _mutations()[name]
    assert mutated != _release_text(), f"mutation {name} did not change file"
    root = _validation_root(tmp_path, mutated)
    report = ci_preflight.validate_workflows(root)
    assert report["ok"] is False, name
    assert any("release.yml" in error for error in report["errors"]), \
        report["errors"]
    drift = ppc.detect_workflow_drift(root)
    assert drift["ok"] is False, name
    assert any("release.yml" in error for error in drift["errors"]), drift


def test_inventory_cli_blocks_mutated_release_workflow(tmp_path):
    mutated = _mutations()["clobber"]
    root = _validation_root(tmp_path, mutated)
    proc = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "pre_push_check.py"),
         "inventory", "--root", str(root), "--json"],
        capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert proc.returncode == 1, proc.stdout + proc.stderr


def test_rehearsal_items_include_wheel_manifest_and_hygiene():
    by_id = {item["id"]: item for item in ppc.RELEASE_REHEARSAL_ITEMS}
    assert {"wheel-assets", "manifest-verify", "release-hygiene"} <= set(by_id)
    wheel_argv = " ".join(by_id["wheel-assets"]["argv"])
    assert "ci_preflight.py wheel" in wheel_argv
    assert "--dist dist" in wheel_argv
    manifest_argv = " ".join(by_id["manifest-verify"]["argv"])
    assert "evidence_validator.py manifest verify" in manifest_argv
    assert "--manifest dist/artifact-manifest.json" in manifest_argv
    assert "--immutable" in by_id["manifest-verify"]["record_argv"]
    hygiene_argv = " ".join(by_id["release-hygiene"]["argv"])
    assert "tests/test_release_hygiene.py" in hygiene_argv


def test_tag_push_version_contract_allows_match_and_blocks_mismatch(
        tmp_path):
    repo = _tag_repo(tmp_path)
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v0.9.6", commit)
    _git(repo, "tag", "v0.9.5", commit)
    options = ppc.CheckOptions(work_dir=tmp_path / "work", skip_candidate=True)

    good = ppc.RefUpdate("refs/tags/v0.9.6", commit, "refs/tags/v0.9.6",
                         "0" * 40, remote_name="origin")
    allowed = ppc.check_refs(repo, [good], options)
    assert allowed["verdict"] == "allow", allowed["refs"][0].get("causes")

    bad = ppc.RefUpdate("refs/tags/v0.9.5", commit, "refs/tags/v0.9.5",
                        "0" * 40, remote_name="origin")
    blocked = ppc.check_refs(repo, [bad], ppc.CheckOptions(
        work_dir=tmp_path / "mismatch", skip_candidate=True))
    assert blocked["verdict"] == "block"
    causes = {cause["cause"]: cause for cause in blocked["refs"][0]["causes"]}
    assert "release-tag-mismatch" in causes
    assert "v0.9.5" in causes["release-tag-mismatch"]["message"]


def test_tag_validation_checks_pyproject_init_and_changelog(tmp_path):
    good = _tag_repo(tmp_path / "good")
    assert ppc.validate_tag_version(good, "v0.9.6") == []
    # Non-canonical PEP 440 tags/placeholders are rejected.
    assert ppc.validate_tag_version(good, "v0.9.6-rc1")
    assert ppc.validate_tag_version(good, "vPENDING")
    # pyproject != __init__.
    drift = _tag_repo(tmp_path / "drift", py_version="0.9.6",
                      init_version="0.9.5")
    errors = ppc.validate_tag_version(drift, "v0.9.6")
    assert any("__version__" in error for error in errors)
    # Missing CHANGELOG heading.
    no_notes = _tag_repo(tmp_path / "nonotes",
                         changelog_version="0.9.5")
    errors = ppc.validate_tag_version(no_notes, "v0.9.6")
    assert any("CHANGELOG.md" in error for error in errors)
