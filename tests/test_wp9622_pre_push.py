"""WP-9622: pre-push check engine — disposable bare-remote and trust-boundary tests.

Covers (roadmap WP-9622 "Accept"):
* rejected push leaves the remote ref unchanged; corrected push succeeds;
* clean tree with broken committed code, dirty masking fix, deletion, rename,
  new branch, non-HEAD/multiple refs, stale base, missing history, hook
  coexistence, cache invalidation, workflow drift, missing isolation and
  inherited credentials;
* the isolation self-test (canary, denied network, allowed control);
* revalidation of outgoing SHAs and sanitization of reported output;
* cold/warm timing recorded on the current hardware.

All git interactions use disposable repositories and local bare remotes under
pytest tmp_path. No real hook is installed in the user's checkout, no network
and no provider contact.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import pre_push_check as ppc  # noqa: E402

PY = sys.executable
PPC_SCRIPT = REPO / "scripts" / "pre_push_check.py"
ZERO = "0" * 40

ISOLATION = ppc.probe_isolation()
needs_isolation = pytest.mark.skipif(
    not ISOLATION.available,
    reason=f"isolation unavailable on this host: {ISOLATION.reasons}")


# ---------------------------------------------------------------------------
# Fixtures: disposable repos and bare remotes
# ---------------------------------------------------------------------------

def git(root: str | Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {args} failed: {proc.stderr.strip()}")
    return proc


def make_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "wp9622@example.com")
    git(root, "config", "user.name", "WP-9622 Test")
    git(root, "config", "commit.gpgsign", "false")
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n', encoding="utf-8")
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / "README.md").write_text("# fixture\n", encoding="utf-8")
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_calc.py").write_text(
        "import calc\n\n\ndef test_add():\n    assert calc.add(1, 1) == 2\n",
        encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "initial")
    return root


def make_bare_remote(tmp_path: Path, name: str = "remote.git") -> Path:
    bare = tmp_path / name
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(bare))
    return bare


def head_sha(root: Path, ref: str = "refs/heads/main") -> str:
    return git(root, "rev-parse", ref).stdout.strip()


def ref_update(repo: Path, ref: str = "refs/heads/main",
               remote_ref: str | None = None, remote_sha: str | None = None,
               remote_name: str | None = None) -> ppc.RefUpdate:
    return ppc.RefUpdate(ref, head_sha(repo, ref), remote_ref or ref,
                         remote_sha or ZERO, remote_name=remote_name)


def engine_options(tmp_path: Path, **kwargs) -> ppc.CheckOptions:
    kwargs.setdefault("work_dir", tmp_path / "work")
    return ppc.CheckOptions(**kwargs)


def install_chained_hook(repo: Path, prev_script: str | None = None) -> None:
    """Install the generated chained hook in a *disposable test* repo."""
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    if prev_script is not None:
        prev = hooks / "pre-push.local"
        prev.write_text(prev_script, encoding="utf-8")
        prev.chmod(0o755)
    hook = hooks / "pre-push"
    hook.write_text(ppc.hook_template(engine_path=str(PPC_SCRIPT), python=PY),
                    encoding="utf-8")
    hook.chmod(0o755)


# ---------------------------------------------------------------------------
# stdin parsing
# ---------------------------------------------------------------------------

def test_parse_pre_push_stdin_covers_every_ref_kind():
    text = "\n".join([
        "refs/heads/main " + "a" * 40 + " refs/heads/main " + "b" * 40,
        "refs/heads/feature " + "c" * 40 + " refs/heads/feature " + ZERO,
        "refs/heads/gone " + ZERO + " refs/heads/gone " + "d" * 40,
        "refs/tags/v1 " + "e" * 40 + " refs/tags/v1 " + ZERO,
    ]) + "\n"
    refs = ppc.parse_pre_push_stdin(text)
    assert len(refs) == 4
    assert refs[0].is_new is False and refs[0].is_deletion is False
    assert refs[1].is_new is True                      # new branch
    assert refs[2].is_deletion is True                 # deletion
    assert refs[3].is_tag is True and refs[3].is_new   # new tag
    with pytest.raises(ValueError):
        ppc.parse_pre_push_stdin("refs/heads/main abc\n")


# ---------------------------------------------------------------------------
# The acceptance proof: rejected push, unchanged remote, corrected push
# ---------------------------------------------------------------------------

@needs_isolation
def test_rejected_push_leaves_remote_unchanged_and_corrected_push_succeeds(
        tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    baseline = head_sha(repo)
    install_chained_hook(repo)

    # Broken *committed* code: the push must be rejected by the hook.
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "break calc")
    proc = git(repo, "push", "origin", "main", check=False)
    assert proc.returncode != 0, "broken push must be rejected"
    remote_main = git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    assert remote_main == baseline, "rejected push left the remote ref unchanged"

    # Corrected commit: the push must succeed and update the remote.
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n"
        "    return a * b\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "fix calc")
    fixed = head_sha(repo)
    proc = git(repo, "push", "origin", "main", check=False)
    assert proc.returncode == 0, f"corrected push must succeed: {proc.stderr}"
    assert git(bare, "rev-parse", "refs/heads/main").stdout.strip() == fixed


@needs_isolation
def test_clean_tree_with_broken_commit_blocks_and_dirty_fix_does_not_mask(
        tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    baseline = head_sha(repo)

    # Commit broken code, then leave an *uncommitted* fix in the working tree.
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "break calc")
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")  # dirty fix
    assert git(repo, "status", "--porcelain").stdout.strip(), "tree must be dirty"

    report = ppc.check_refs(
        repo, [ref_update(repo, remote_sha=baseline, remote_name="origin")],
        engine_options(tmp_path))
    assert report["verdict"] == "block"
    causes = {cause["cause"] for cause in report["refs"][0]["causes"]}
    assert "candidate-check-failed" in causes
    # The snapshot ran the committed (broken) state, not the dirty fix.
    assert report["refs"][0]["diff"]["changed"] == ["calc.py"]


# ---------------------------------------------------------------------------
# Deletions, renames, new branches, non-HEAD and multiple refs
# ---------------------------------------------------------------------------

def test_deletion_and_rename_classification(tmp_path: Path):
    repo = make_repo(tmp_path)
    (repo / "helper.py").write_text("def help_me():\n    return 1\n",
                                    encoding="utf-8")
    (repo / "oldname.py").write_text("VALUE = 1\n", encoding="utf-8")
    tests = repo / "tests"
    (tests / "test_helper.py").write_text(
        "import helper\n\n\ndef test_help():\n    assert helper.help_me() == 1\n",
        encoding="utf-8")
    (tests / "test_oldname.py").write_text(
        "import oldname\n\n\ndef test_value():\n    assert oldname.VALUE == 1\n",
        encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add helper and oldname")
    before = head_sha(repo)

    (repo / "helper.py").unlink()
    (tests / "test_helper.py").unlink()
    git(repo, "mv", "oldname.py", "moved.py")
    git(repo, "mv", "tests/test_oldname.py", "tests/test_moved.py")
    git(repo, "commit", "-qam", "delete helper, rename oldname")
    after = head_sha(repo)

    changes = ppc.classify_diff(repo, before, after)
    assert changes.deleted == ["helper.py", "tests/test_helper.py"]
    assert ("oldname.py", "moved.py") in changes.renamed
    assert "helper.py" in changes.changed  # rename/deletion sources included


@needs_isolation
def test_deletion_and_rename_push_checks_only_existing_files(tmp_path: Path):
    """Deleted files and rename sources must not reach ruff as targets."""
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    (repo / "gone.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "src.py").write_text("Y = 2\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add gone and src")
    git(repo, "push", "-q", "-u", "origin", "main")
    baseline = head_sha(repo)
    (repo / "gone.py").unlink()
    git(repo, "mv", "src.py", "moved.py")
    git(repo, "commit", "-qam", "delete gone, rename src")
    after = head_sha(repo)

    ref = ppc.RefUpdate("refs/heads/main", after, "refs/heads/main",
                        baseline, remote_name="origin")
    report = ppc.check_refs(repo, [ref], engine_options(tmp_path))
    assert report["verdict"] == "allow", report["refs"][0]["causes"]
    ref_result = report["refs"][0]
    diff = ref_result["diff"]
    assert "gone.py" in diff["deleted"]
    assert ["src.py", "moved.py"] in diff["renamed"]
    lint_cmds = [c for c in ref_result.get("planned_commands", [])
                 if len(c) > 2 and c[1:3] == ["-m", "ruff"]]
    assert lint_cmds, "expected a lint command for the changed python files"
    targets = lint_cmds[0][3:]
    assert "gone.py" not in targets   # deleted file never linted
    assert "src.py" not in targets    # rename source never linted
    assert "moved.py" in targets      # rename destination linted


def test_ref_deletion_is_allowed_with_explicit_note(tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    git(repo, "branch", "feature")
    git(repo, "push", "-q", "origin", "feature")
    feature_sha = head_sha(repo, "refs/heads/feature")

    deletion = ppc.RefUpdate("refs/heads/feature", ZERO,
                             "refs/heads/feature", feature_sha,
                             remote_name="origin")
    report = ppc.check_refs(repo, [deletion], engine_options(tmp_path))
    assert report["verdict"] == "allow"
    assert any("deletion" in note for note in report["refs"][0]["notes"])


@needs_isolation
def test_new_branch_non_head_and_multiple_refs_are_all_inspected(tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    main_sha = head_sha(repo)

    # A feature branch that is NOT HEAD, plus a tag: multiple refs in one push.
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "feature.py").write_text("FLAG = True\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "feature")
    feature_sha = head_sha(repo, "refs/heads/feature")
    git(repo, "tag", "v1", feature_sha)
    git(repo, "checkout", "-q", "main")
    assert feature_sha != head_sha(repo)  # non-HEAD push

    stdin = "\n".join([
        f"refs/heads/main {main_sha} refs/heads/main {main_sha}",
        f"refs/heads/feature {feature_sha} refs/heads/feature {ZERO}",
        f"refs/tags/v1 {feature_sha} refs/tags/v1 {ZERO}",
    ]) + "\n"
    refs = ppc.parse_pre_push_stdin(stdin)
    assert len(refs) == 3
    report = ppc.check_refs(repo, refs,
                            engine_options(tmp_path, skip_candidate=True))
    assert report["verdict"] == "allow"
    by_ref = {entry["local_ref"]: entry for entry in report["refs"]}
    assert by_ref["refs/heads/main"]["base"]["kind"] == "remote-advertised"
    assert by_ref["refs/heads/feature"]["base"]["kind"] == "integration"
    assert by_ref["refs/heads/feature"]["base"]["scope"] == "direct"
    assert by_ref["refs/heads/feature"]["diff"]["head"] == feature_sha
    assert by_ref["refs/tags/v1"]["is_tag"] is True
    assert by_ref["refs/tags/v1"]["base"]["kind"] == "integration"


def test_annotated_tag_push_revalidates_against_tag_object_sha(tmp_path: Path):
    """Annotated tag refs carry the tag-object SHA; revalidate must match it."""
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    git(repo, "tag", "-a", "v1", "-m", "first tag")
    tag_sha = git(repo, "rev-parse", "refs/tags/v1").stdout.strip()
    commit_sha = git(repo, "rev-parse", "refs/tags/v1^{commit}").stdout.strip()
    assert tag_sha != commit_sha  # this is an annotated tag object
    ref = ppc.RefUpdate("refs/tags/v1", tag_sha, "refs/tags/v1", ZERO,
                        remote_name="origin")
    report = ppc.check_refs(repo, [ref],
                            engine_options(tmp_path, skip_candidate=True))
    assert report["verdict"] == "allow", report["refs"][0].get("causes")
    assert report["refs"][0]["is_tag"] is True
    assert all(finding["ok"] for finding in report["revalidation"])


def test_new_branch_without_integration_base_blocks_with_guidance(tmp_path: Path):
    repo = make_repo(tmp_path)
    git(repo, "branch", "-m", "main", "trunk")  # no main/master candidates
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "x.py").write_text("X = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "feature")
    feature_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    new_ref = ppc.RefUpdate("refs/heads/feature", feature_sha,
                            "refs/heads/feature", ZERO, remote_name="origin")
    base = ppc.resolve_base(repo, new_ref)
    assert base.blocking
    assert any("integration base" in err for err in base.errors)
    report = ppc.check_refs(repo, [new_ref], engine_options(tmp_path))
    causes = {cause["cause"] for cause in report["refs"][0]["causes"]}
    assert "unknown-integration-base" in causes


# ---------------------------------------------------------------------------
# Stale base, divergent base, missing history
# ---------------------------------------------------------------------------

def test_stale_base_missing_history_and_divergence_block(tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    baseline = head_sha(repo)

    # Another clone advances the remote base.
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    git(clone, "config", "user.email", "c@example.com")
    git(clone, "config", "user.name", "Clone")
    (clone / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "remote advances")
    git(clone, "push", "-q", "origin", "main")
    advanced = head_sha(clone)

    # Local commit on the stale base; the advertised base is unknown locally.
    (repo / "local.py").write_text("LOCAL = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "local work")
    local_ref = ref_update(repo, remote_sha=advanced, remote_name="origin")
    report = ppc.check_refs(repo, [local_ref], engine_options(tmp_path))
    assert report["verdict"] == "block"
    cause = report["refs"][0]["causes"][0]
    assert cause["cause"] == "missing-history"
    assert "git fetch" in (cause["repro"] or "")

    # After fetching, the base is present but divergent: non-fast-forward.
    git(repo, "fetch", "-q", "origin")
    report = ppc.check_refs(repo, [local_ref], engine_options(tmp_path))
    assert report["verdict"] == "block"
    causes = {cause["cause"]: cause for cause in report["refs"][0]["causes"]}
    assert "diverged-base" in causes
    divergent = causes["diverged-base"]
    # Recovery guidance is merge/rebase, not a blind fetch, and the
    # merge-base diff is reported for review.
    assert "git merge" in divergent["repro"]
    assert "rebase" in divergent["repro"]
    assert report["refs"][0]["diff"]["scope"] == "merge-base"

    # Unrelated histories: ambiguous, blocked.
    git(repo, "checkout", "-q", "--orphan", "fresh")
    (repo / "fresh.py").write_text("FRESH = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "unrelated root")
    orphan = ppc.RefUpdate("refs/heads/fresh", head_sha(repo, "refs/heads/fresh"),
                           "refs/heads/fresh", ZERO, remote_name="origin")
    base = ppc.resolve_base(repo, orphan, integration_base=baseline)
    assert base.blocking
    assert any("history" in err for err in base.errors)


def test_revalidation_detects_moved_ref(tmp_path: Path):
    repo = make_repo(tmp_path)
    ref = ref_update(repo)
    assert all(entry["ok"] for entry in ppc.revalidate(repo, [ref]))
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b + 2\n",
                                  encoding="utf-8")
    git(repo, "commit", "-aqm", "moves")
    findings = ppc.revalidate(repo, [ref])
    assert findings[0]["ok"] is False
    assert findings[0]["expected"] != findings[0]["actual"]


# ---------------------------------------------------------------------------
# Hook coexistence: existing hooks preserved, original input intact
# ---------------------------------------------------------------------------

@needs_isolation
def test_existing_hook_is_preserved_and_receives_original_input(tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    baseline = head_sha(repo)

    stdin_log = tmp_path / "prev-hook-stdin.log"
    prev_script = (
        "#!/bin/sh\n"
        f"cat > {stdin_log}\n"
        "exit 0\n"
    )
    install_chained_hook(repo, prev_script=prev_script)

    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "break calc")
    broken = head_sha(repo)
    proc = git(repo, "push", "origin", "main", check=False)
    assert proc.returncode != 0  # blocked by the pedacito check
    assert stdin_log.is_file(), "the pre-existing hook must still run"
    recorded = stdin_log.read_text(encoding="utf-8")
    expected = f"refs/heads/main {broken} refs/heads/main {baseline}\n"
    assert recorded == expected, "original ref input must pass through intact"
    assert git(bare, "rev-parse", "refs/heads/main").stdout.strip() == baseline

    # The chained hook also runs on a successful push.
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n",
                                  encoding="utf-8")
    git(repo, "commit", "-aqm", "fix")
    fixed = head_sha(repo)
    proc = git(repo, "push", "origin", "main", check=False)
    assert proc.returncode == 0, proc.stderr
    # The first push was rejected, so the remote was still at the baseline.
    assert stdin_log.read_text(encoding="utf-8") == (
        f"refs/heads/main {fixed} refs/heads/main {baseline}\n")


def test_hook_template_is_printed_never_installed(tmp_path: Path):
    repo = make_repo(tmp_path)
    template = ppc.hook_template(engine_path=str(PPC_SCRIPT), python=PY)
    assert "__ENGINE__" not in template and "__PYTHON__" not in template
    assert "pre-push.local" in template  # chains the previous hook
    assert "trap 'rm -f \"$input_file\"' EXIT" in template
    assert not (repo / ".git" / "hooks" / "pre-push").exists()
    # Embedded paths with spaces are shell-quoted.
    quoted = ppc.hook_template(engine_path="/tmp/my engine/pre_push.py",
                               python="/tmp/my python")
    assert "'/tmp/my engine/pre_push.py'" in quoted
    assert "'/tmp/my python'" in quoted


# ---------------------------------------------------------------------------
# Cache: reuse only matching successes; never failures
# ---------------------------------------------------------------------------

@needs_isolation
def test_cache_reuses_successes_and_never_failures(tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    baseline = head_sha(repo)
    cache_dir = tmp_path / "cache.json"

    # Docs-only change: no candidate commands, deterministic success.
    (repo / "README.md").write_text("# fixture v2\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "docs")
    docs_sha = head_sha(repo)
    docs_ref = ppc.RefUpdate("refs/heads/main", docs_sha, "refs/heads/main",
                             baseline, remote_name="origin")
    opts = engine_options(tmp_path, cache_dir=cache_dir)
    first = ppc.check_refs(repo, [docs_ref], opts)
    assert first["verdict"] == "allow" and first["cache"]["hits"] == 0
    second = ppc.check_refs(repo, [docs_ref], opts)
    assert second["cache"]["hits"] == 1
    assert second["refs"][0]["source"] == "cache"

    # A new candidate SHA is a miss even with the same base and commands.
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n"
        "    return a * b\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "add mul")
    code_sha = head_sha(repo)
    code_ref = ppc.RefUpdate("refs/heads/main", code_sha, "refs/heads/main",
                             docs_sha, remote_name="origin")
    third = ppc.check_refs(repo, [code_ref], opts)
    assert third["verdict"] == "allow" and third["cache"]["hits"] == 0
    assert third["refs"][0]["source"] == "fresh"

    # A failure is executed, never cached, and never reused.
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "break")
    broken_sha = head_sha(repo)
    broken_ref = ppc.RefUpdate("refs/heads/main", broken_sha,
                               "refs/heads/main", code_sha,
                               remote_name="origin")
    failed = ppc.check_refs(repo, [broken_ref], opts)
    assert failed["verdict"] == "block"
    entries = json.loads(cache_dir.read_text(encoding="utf-8"))
    assert broken_ref and failed["refs"][0]["cache_key"] not in entries
    again = ppc.check_refs(repo, [broken_ref], opts)
    assert again["verdict"] == "block"  # re-executed, not reused


def test_cache_key_binds_base_candidate_commands_and_tools(tmp_path: Path):
    repo = make_repo(tmp_path)
    ref = ref_update(repo)
    base = ppc.resolve_base(repo, ref)
    changes = ppc.ChangeSet(entries=[ppc.DiffEntry("M", "", "calc.py")])
    commands = [{"argv": [PY, "-m", "pytest", "-q"], "cacheable": True}]
    binding = ppc.build_binding(repo, ref, base, changes, commands)
    key = ppc.CacheStore.build_key(binding)
    assert key == ppc.CacheStore.build_key(dict(binding))  # order-independent
    assert key != ppc.CacheStore.build_key({**binding, "candidate_sha": "x" * 40})
    assert key != ppc.CacheStore.build_key(
        {**binding, "commands": [[PY, "-m", "pytest"]]})
    assert {"base_sha", "candidate_sha", "candidate_tree", "commands",
            "interpreter", "tools", "selector_version", "workflow_hashes",
            "preflight_version"} <= set(binding)


def test_cache_store_accepts_directories_and_binds_real_tree(tmp_path: Path):
    # A directory cache dir keeps cache.json inside it; a .json path stays
    # file-backed.
    cache_dir = tmp_path / "cachedir"
    store = ppc.CacheStore(cache_dir)
    assert store.path == cache_dir / "cache.json"
    store.put("k1", {"a": 1}, {"checks": []})
    assert (cache_dir / "cache.json").is_file()
    assert ppc.CacheStore(cache_dir).get("k1") is not None
    explicit = tmp_path / "explicit.json"
    assert ppc.CacheStore(explicit).path == explicit

    # candidate_tree is the commit's real tree SHA (never empty).
    binding_root = tmp_path / "binding-repo"
    binding_root.mkdir()
    repo = make_repo(binding_root)
    ref = ref_update(repo)
    base = ppc.resolve_base(repo, ref)
    changes = ppc.ChangeSet(entries=[ppc.DiffEntry("M", "", "calc.py")])
    binding = ppc.build_binding(repo, ref, base, changes, [])
    expected_tree = git(repo, "rev-parse",
                        f"{ref.local_sha}^{{tree}}").stdout.strip()
    assert binding["candidate_tree"] == expected_tree
    assert binding["candidate_tree"] != ""
    assert binding["preflight_version"] != ""


# ---------------------------------------------------------------------------
# Workflow drift detection
# ---------------------------------------------------------------------------

def _minimal_ci_text() -> str:
    return """name: CI

on:
  push:
    branches: [main]

jobs:
  preflight:
    runs-on: ubuntu-latest
    steps:
      - name: Install (with dev extras)
        run: echo install
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        python-version: ["3.12"]
    steps:
      - name: Install (with dev extras)
        run: echo install
      - name: Optional lint
        run: echo lint
        continue-on-error: true
"""


def test_workflow_drift_detects_deleted_jobs_and_ignored_steps(tmp_path: Path):
    repo = make_repo(tmp_path)
    workflows = repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(_minimal_ci_text(), encoding="utf-8")
    inventory = {
        "schema": ppc.INVENTORY_SCHEMA,
        "workflow": ".github/workflows/ci.yml",
        "jobs": {
            "preflight": {"steps": ["Install (with dev extras)"]},
            "test": {
                "steps": ["Install (with dev extras)", "Lint (ruff)"],
                "python_versions": ["3.12", "3.13"],
            },
            "wheel-smoke": {"steps": ["Validate wheel assets"]},
        },
    }
    drift = ppc.detect_workflow_drift(repo, inventory)
    assert not drift["ok"]
    assert "wheel-smoke" in drift["missing_jobs"]
    assert "test:Lint (ruff)" in drift["missing_steps_flat"]
    assert "test:Optional lint" in drift["ignored_steps"]
    assert "3.13" in drift["matrix_gaps"]

    # The same inventory satisfied: no drift.
    satisfied = {
        "schema": ppc.INVENTORY_SCHEMA,
        "workflow": ".github/workflows/ci.yml",
        "jobs": {
            "preflight": {"steps": ["Install (with dev extras)"]},
            "test": {
                "steps": ["Install (with dev extras)", "Optional lint"],
                "python_versions": ["3.12"],
                "ignored_steps": ["test:Optional lint"],
            },
        },
    }
    assert ppc.detect_workflow_drift(repo, satisfied)["ok"]


def test_embedded_inventory_matches_the_current_ci_workflow():
    drift = ppc.detect_workflow_drift(REPO)
    assert drift["ok"], drift


_CI_TWO_JOBS = """name: CI

on:
  push:
    branches: [main]

jobs:
  preflight:
    runs-on: ubuntu-latest
    steps:
      - name: Install (with dev extras)
        run: echo install
  wheel-smoke:
    runs-on: ubuntu-latest
    steps:
      - name: Validate wheel assets
        run: echo wheel
"""

_CI_NO_WHEEL_SMOKE = """name: CI

on:
  push:
    branches: [main]

jobs:
  preflight:
    runs-on: ubuntu-latest
    steps:
      - name: Install (with dev extras)
        run: echo install
"""

_TWO_JOB_INVENTORY = {
    "schema": ppc.INVENTORY_SCHEMA,
    "workflow": ".github/workflows/ci.yml",
    "jobs": {
        "preflight": {"steps": ["Install (with dev extras)"]},
        "wheel-smoke": {"steps": ["Validate wheel assets"]},
    },
}


def test_non_head_branch_deleting_ci_job_is_blocked(tmp_path: Path):
    """Static/drift inspection reads the candidate snapshot, not live HEAD.

    A non-HEAD branch deletes the wheel-smoke job while HEAD stays intact:
    the push MUST be blocked (the old code inspected the live tree and missed
    it).
    """
    repo = make_repo(tmp_path)
    workflows = repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(_CI_TWO_JOBS, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ci workflows")
    assert ppc.detect_workflow_drift(repo, _TWO_JOB_INVENTORY)["ok"]

    git(repo, "checkout", "-q", "-b", "release")
    (workflows / "ci.yml").write_text(_CI_NO_WHEEL_SMOKE, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "drop wheel-smoke")
    branch_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    # HEAD is intact: no drift on the live tree.
    assert ppc.detect_workflow_drift(repo, _TWO_JOB_INVENTORY)["ok"]

    ref = ppc.RefUpdate("refs/heads/release", branch_sha,
                        "refs/heads/release", ZERO)
    report = ppc.check_refs(
        repo, [ref],
        engine_options(tmp_path, inventory=_TWO_JOB_INVENTORY,
                       skip_candidate=True))
    assert report["verdict"] == "block"
    causes = {cause["cause"]: cause for cause in report["refs"][0]["causes"]}
    assert "workflow-drift" in causes
    assert "wheel-smoke" in causes["workflow-drift"]["message"]


# ---------------------------------------------------------------------------
# Trust boundary: isolation, credentials, canary
# ---------------------------------------------------------------------------

@needs_isolation
def test_selftest_proves_canary_denied_network_and_allowed_control():
    outcome = ppc.selftest()
    assert outcome["ok"], outcome
    checks = outcome["checks"]
    # The host canaries live OUTSIDE the sandbox (real $HOME and /var/tmp)
    # and must be unreadable, unwritable and intact afterwards.
    assert checks["canary_read"] in ("hidden", "denied")
    assert checks["canary_write"] == "denied"
    assert checks["canary_intact"] is True
    # A fresh network namespace, denied egress to TEST-NET-1 and a working
    # in-sandbox loopback (fake-server/GUI tests on 127.0.0.1).
    assert checks["netns_isolated"] is True
    assert checks["network"] == "denied"
    assert checks["loopback"] is True
    assert checks["control"] is True        # in-sandbox control allowed
    assert checks["credential_leak"] == ""  # no inherited credentials
    assert checks["home"].startswith("/var/tmp")  # sandbox home, not real home
    if sys.platform.startswith("linux"):
        assert outcome["mechanism"] == "bwrap"
        assert checks["umount_tmp"] == "eperm"
        assert checks["mount_remount"] == "eperm"
        assert checks["caps_effective"] == "0000000000000000"
        assert checks["network_errno"] == errno.ENETUNREACH


@needs_isolation
@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="Linux bwrap namespace/capability boundary test")
def test_adversarial_isolation_boundary_blocks_escape_and_host_access():
    """Adversarial proof inside run_isolated(): no real $HOME or checkout,
    /var/tmp canary unreadable/unwritable, umount2/mount remount fail EPERM,
    loopback 127.0.0.1 works, and 192.0.2.1:9 is denied."""
    sandbox, created = ppc.resolve_workdir(None, prefix="pedacito-adv-")
    token = hashlib.sha256(os.urandom(16)).hexdigest()
    vartmp_canary = Path("/var/tmp") / f"wp9622-adv-canary-{token[:12]}"
    vartmp_canary.write_text(token, encoding="utf-8")
    host_homes = ppc._host_homes()
    real_home = host_homes[0] if host_homes else Path.home().resolve()
    home_canary: Path | None = None
    if os.access(real_home, os.W_OK):
        home_canary = real_home / f".wp9622-adv-canary-{token[:12]}"
        home_canary.write_text(token, encoding="utf-8")

    payload = r'''
import ctypes, errno, json, os, socket, sys

real_home, repo_root, vartmp_canary, home_canary = sys.argv[1:5]
out = {}

def path_inaccessible(path):
    if not os.path.exists(path):
        return True
    try:
        if os.path.isdir(path):
            os.listdir(path)
        else:
            with open(path, "rb") as handle:
                handle.read(1)
        return False
    except OSError:
        return True

out["ssh_blocked"] = path_inaccessible(os.path.join(real_home, ".ssh"))
out["gitconfig_blocked"] = path_inaccessible(os.path.join(real_home, ".gitconfig"))
out["checkout_blocked"] = (
    path_inaccessible(os.path.join(repo_root, "pyproject.toml"))
    and path_inaccessible(os.path.join(repo_root, "scripts", "pre_push_check.py"))
)

def check_canary(path):
    res = {}
    try:
        with open(path, encoding="utf-8") as handle:
            handle.read()
        res["read"] = "readable"
    except OSError as exc:
        res["read"] = exc.errno
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("overwritten")
        res["write"] = "writable"
    except OSError as exc:
        res["write"] = exc.errno
    return res

out["vartmp_canary"] = check_canary(vartmp_canary)
out["home_canary"] = check_canary(home_canary) if home_canary else None

libc = ctypes.CDLL("libc.so.6", use_errno=True)
rc_umount = libc.umount2(b"/tmp", 0)
out["umount_rc"] = rc_umount
out["umount_errno"] = ctypes.get_errno() if rc_umount != 0 else 0

MS_REMOUNT, MS_BIND = 32, 4096
rc_m1 = libc.mount(None, b"/", None, MS_REMOUNT | MS_BIND, None)
err_m1 = ctypes.get_errno() if rc_m1 != 0 else 0
rc_m2 = libc.mount(None, b"/tmp", None, MS_REMOUNT, None)
err_m2 = ctypes.get_errno() if rc_m2 != 0 else 0
out["remount_root"] = [rc_m1, err_m1]
out["remount_tmp"] = [rc_m2, err_m2]

cap_eff = ""
with open("/proc/self/status", encoding="utf-8") as handle:
    for line in handle:
        if line.startswith("CapEff:"):
            cap_eff = line.split(":", 1)[1].strip()
            break
out["cap_eff"] = cap_eff

srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)
cli = socket.create_connection(("127.0.0.1", srv.getsockname()[1]), timeout=5)
cli.sendall(b"ok")
conn, _ = srv.accept()
out["loopback"] = conn.recv(4) == b"ok"
conn.close(); cli.close(); srv.close()

sock = socket.socket()
sock.settimeout(3)
try:
    sock.connect(("192.0.2.1", 9))
    out["egress_errno"] = 0
except OSError as exc:
    out["egress_errno"] = exc.errno
finally:
    sock.close()

print(json.dumps(out))
'''
    try:
        env = ppc.scrubbed_env(sandbox)
        outcome = ppc.run_isolated(
            [PY, "-c", payload, str(real_home), str(REPO),
             str(vartmp_canary), str(home_canary or "")],
            sandbox, workdir=sandbox, env=env, timeout_s=30,
            hide_paths=(REPO,), allow_nonempty_sandbox=True)
        assert outcome["ok"], outcome
        data = json.loads(outcome["stdout"].strip().splitlines()[-1])
        assert data["ssh_blocked"] is True
        assert data["gitconfig_blocked"] is True
        assert data["checkout_blocked"] is True
        assert data["vartmp_canary"]["read"] != "readable"
        assert data["vartmp_canary"]["write"] != "writable"
        assert vartmp_canary.read_text(encoding="utf-8") == token
        if home_canary is not None:
            assert data["home_canary"]["read"] != "readable"
            assert data["home_canary"]["write"] != "writable"
            assert home_canary.read_text(encoding="utf-8") == token
        assert data["umount_rc"] == -1
        assert data["umount_errno"] == errno.EPERM
        assert data["remount_root"] == [-1, errno.EPERM]
        assert data["remount_tmp"] == [-1, errno.EPERM]
        assert data["cap_eff"] == "0000000000000000"
        assert data["loopback"] is True
        assert data["egress_errno"] == errno.ENETUNREACH
    finally:
        vartmp_canary.unlink(missing_ok=True)
        if home_canary is not None:
            home_canary.unlink(missing_ok=True)
        if created:
            shutil.rmtree(sandbox, ignore_errors=True)


def test_unshare_is_rejected_and_missing_bwrap_fails_closed(tmp_path: Path,
                                                            monkeypatch):
    """unshare --map-root-user retains CAP_SYS_ADMIN and must never be used."""
    unshare_probe = ppc.IsolationProbe("unshare", [])
    outcome = ppc.selftest(probe=unshare_probe)
    assert outcome["ok"] is False
    assert any("unshare" in reason for reason in outcome["reasons"])

    blocked = ppc.run_isolated([PY, "-c", "print('should-not-run')"],
                               tmp_path, workdir=tmp_path, probe=unshare_probe)
    assert blocked["ok"] is False
    assert blocked["blocked"] is True
    assert "unshare" in blocked["diagnostic"]

    if sys.platform.startswith("linux"):
        real_which = shutil.which
        monkeypatch.setattr(
            ppc.shutil, "which",
            lambda name, *a, **kw: None if name == "bwrap" else real_which(name, *a, **kw))
        probe = ppc.probe_isolation()
        assert probe.available is False
        assert probe.mechanism is None
        assert any("bwrap" in reason for reason in probe.reasons)


def test_create_snapshot_writes_no_canary_file(tmp_path: Path):
    """Snapshots stay clean committed trees; canaries live outside the sandbox."""
    repo = make_repo(tmp_path)
    sha = head_sha(repo)
    snap = ppc.create_snapshot(repo, sha, tmp_path / "work")
    try:
        assert not (snap / ".pedacito-prepush-canary").exists()
        assert git(snap, "status", "--porcelain").stdout.strip() == ""
    finally:
        ppc.remove_snapshot(snap)


@needs_isolation
def test_loopback_server_works_inside_the_sandbox(tmp_path: Path):
    """Fake-server style tests need 127.0.0.1 inside the boundary."""
    sandbox, created = ppc.resolve_workdir(tmp_path / "sb", prefix="t-")
    try:
        env = ppc.scrubbed_env(sandbox)
        outcome = ppc.run_isolated(
            [PY, "-c",
             "import socket\n"
             "srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(1)\n"
             "cli = socket.create_connection(('127.0.0.1', srv.getsockname()[1]), 5)\n"
             "cli.sendall(b'x'); conn, _ = srv.accept()\n"
             "assert conn.recv(1) == b'x'\nprint('ok')"],
            sandbox, workdir=sandbox, env=env, timeout_s=30,
            allow_nonempty_sandbox=True)
        assert outcome["ok"], outcome
        assert "ok" in outcome["stdout"]
    finally:
        if created:
            shutil.rmtree(sandbox, ignore_errors=True)


@needs_isolation
def test_probe_rejects_mechanisms_that_skip_isolation():
    """A mechanism only counts when its self-test empirically passes."""
    probe = ppc.probe_isolation()
    assert probe.available
    if sys.platform.startswith("linux"):
        assert probe.mechanism == "bwrap"
    # Forcing a mechanism whose self-test fails must yield a non-ok outcome
    # (graceful rejection), never a crash or a false pass.
    forced = ppc.IsolationProbe("nonexistent-mechanism", [])
    outcome = ppc.selftest(probe=forced)
    assert outcome["ok"] is False


def test_workdir_under_hidden_prefix_is_redirected(tmp_path: Path, monkeypatch):
    hidden = (tmp_path / "work").resolve()
    monkeypatch.setattr(ppc, "HIDDEN_DIRS", (str(hidden),))
    notes: list[str] = []
    path, created = ppc.resolve_workdir(tmp_path / "work", notes)
    try:
        assert created is True
        assert path.is_dir() and path != hidden
        if Path("/var/tmp").is_dir():
            assert path.parent.resolve() == Path("/var/tmp").resolve()
        assert any("hidden prefix" in note for note in notes)
        # A dedicated empty work dir outside hidden prefixes is honoured.
        other, created2 = ppc.resolve_workdir(tmp_path / "explicit")
        assert created2 is False
        assert other == tmp_path / "explicit"
    finally:
        if created:
            shutil.rmtree(path, ignore_errors=True)


def test_workdir_rejects_existing_nonempty_and_unsafe_paths(tmp_path: Path):
    """--work-dir must never expose checkout, real $HOME, /var/tmp or
    pre-existing non-empty directories."""
    real_home = ppc._host_homes()[0]
    caller_repo = make_repo(tmp_path)
    nonempty = Path("/var/tmp") / f"wp9622-nonempty-{os.getpid()}"
    nonempty.mkdir(parents=True, exist_ok=True)
    (nonempty / "existing.txt").write_text("keep", encoding="utf-8")
    empty_target = Path("/var/tmp") / f"wp9622-empty-{os.getpid()}"
    empty_target.mkdir(parents=True, exist_ok=True)
    symlink_wd = Path("/var/tmp") / f"wp9622-link-{os.getpid()}"
    if symlink_wd.exists() or symlink_wd.is_symlink():
        symlink_wd.unlink()
    symlink_wd.symlink_to(empty_target)
    try:
        for bad in (
            Path("/var/tmp"),
            Path("/var"),
            real_home,
            real_home / "wp9622-sub",
            REPO,
            REPO / "wp9622-sub",
            REPO.parent,
            caller_repo,
            caller_repo / "sub",
            nonempty,
            symlink_wd,
        ):
            with pytest.raises(ValueError):
                ppc.resolve_workdir(bad, protected_roots=(caller_repo,))

        # Defense in depth: isolated_argv / run_isolated refuse unsafe workdirs
        # AND pre-existing non-empty directories (e.g. a venv) by default.
        bwrap_probe = ppc.IsolationProbe("bwrap", [])
        fake_venv = Path("/var/tmp") / f"wp9622-venv-{os.getpid()}"
        (fake_venv / "bin").mkdir(parents=True, exist_ok=True)
        (fake_venv / "pyvenv.cfg").write_text("home = /usr/bin\n",
                                              encoding="utf-8")
        try:
            for unsafe_wd in (
                Path("/var/tmp"),
                real_home,
                real_home / "wp9622-sub",
                REPO,
                caller_repo,
                nonempty,
                fake_venv,
                Path(sys.prefix),
            ):
                with pytest.raises(ValueError):
                    ppc.isolated_argv("bwrap", [PY, "-c", "pass"],
                                      workdir=unsafe_wd, cpu_s=10,
                                      fsize_bytes=1024,
                                      hide_paths=(caller_repo,))
                blocked = ppc.run_isolated(
                    [PY, "-c", "pass"], unsafe_wd, workdir=unsafe_wd,
                    probe=bwrap_probe, hide_paths=(caller_repo,))
                assert blocked["ok"] is False
                assert blocked["blocked"] is True
        finally:
            shutil.rmtree(fake_venv, ignore_errors=True)
    finally:
        symlink_wd.unlink(missing_ok=True)
        shutil.rmtree(nonempty, ignore_errors=True)
        shutil.rmtree(empty_target, ignore_errors=True)


def test_bwrap_python_mounts_rejects_prefix_overlapping_checkout_or_home_secrets(
        tmp_path: Path):
    """_bwrap_python_mounts must never --ro-bind a prefix that equals/contains
    a checkout or exposes real $HOME secrets."""
    masked = [Path("/tmp"), Path("/home")]
    real_home = ppc._host_homes()[0]

    # Case 1: prefix contains the caller checkout.
    prefix_with_checkout = tmp_path / "py-prefix"
    (prefix_with_checkout / "bin").mkdir(parents=True)
    (prefix_with_checkout / "lib").mkdir(parents=True)
    fake_py = prefix_with_checkout / "bin" / "python3"
    fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
    nested_checkout = prefix_with_checkout / "repo"
    nested_checkout.mkdir()
    args = ppc._bwrap_python_mounts(
        [str(fake_py)], masked, [real_home], protected_paths=[nested_checkout])
    ro_binds = [args[i + 1] for i in range(len(args) - 1)
                if args[i] == "--ro-bind"]
    assert str(prefix_with_checkout) not in ro_binds

    # Case 2: prefix IS a checkout (contains .git and matches protected_paths).
    checkout_venv = tmp_path / "repo-as-venv"
    (checkout_venv / "bin").mkdir(parents=True)
    (checkout_venv / ".git").mkdir()
    (checkout_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    fake_py2 = checkout_venv / "bin" / "python"
    fake_py2.write_text("#!/bin/sh\n", encoding="utf-8")
    args2 = ppc._bwrap_python_mounts(
        [str(fake_py2)], masked, [real_home], protected_paths=[checkout_venv])
    ro_binds2 = [args2[i + 1] for i in range(len(args2) - 1)
                 if args2[i] == "--ro-bind"]
    assert str(checkout_venv) not in ro_binds2
    assert str(fake_py2) not in ro_binds2

    # Case 3: prefix contains real $HOME secrets (.ssh / .gitconfig) or is ~/.local.
    secret_prefix = tmp_path / "home-like-prefix"
    (secret_prefix / "bin").mkdir(parents=True)
    (secret_prefix / "lib").mkdir(parents=True)
    (secret_prefix / ".ssh").mkdir()
    fake_py3 = secret_prefix / "bin" / "python3"
    fake_py3.write_text("#!/bin/sh\n", encoding="utf-8")
    args3 = ppc._bwrap_python_mounts(
        [str(fake_py3)], masked, [real_home], protected_paths=[])
    ro_binds3 = [args3[i + 1] for i in range(len(args3) - 1)
                 if args3[i] == "--ro-bind"]
    assert str(secret_prefix) not in ro_binds3

    # Case 4: prefix contains nested secret dirs (sub/.ssh/ and sub/.git/),
    # and tolerates symlink loops without hanging.
    for secret_name in (".ssh", ".git"):
        nested_prefix = tmp_path / f"nested-secret-{secret_name.lstrip('.')}"
        (nested_prefix / "bin").mkdir(parents=True)
        (nested_prefix / "lib").mkdir(parents=True)
        (nested_prefix / "sub" / secret_name).mkdir(parents=True)
        (nested_prefix / "sub" / "loop").symlink_to(nested_prefix)
        fake_py_nested = nested_prefix / "bin" / "python3"
        fake_py_nested.write_text("#!/bin/sh\n", encoding="utf-8")
        args_nested = ppc._bwrap_python_mounts(
            [str(fake_py_nested)], masked, [real_home], protected_paths=[])
        ro_binds_nested = [args_nested[i + 1]
                           for i in range(len(args_nested) - 1)
                           if args_nested[i] == "--ro-bind"]
        assert str(nested_prefix) not in ro_binds_nested

    if (real_home / ".local" / "bin" / "python3.12").exists():
        args4 = ppc._bwrap_python_mounts(
            [str(real_home / ".local" / "bin" / "python3.12")],
            masked, [real_home], protected_paths=[])
        ro_binds4 = [args4[i + 1] for i in range(len(args4) - 1)
                     if args4[i] == "--ro-bind"]
        assert str(real_home) not in ro_binds4
        assert str(real_home / ".local") not in ro_binds4


def test_rehearsal_wheel_and_compat_probes_forward_caller_checkout_mask(
        tmp_path: Path, monkeypatch):
    """All three rehearsal probe run_isolated sites (wheel install, wheel
    import smoke, compatibility probes) must pass the caller checkout in
    hide_paths when it differs from the engine checkout."""
    caller_repo = make_repo(tmp_path, name="caller-checkout")
    sha = head_sha(caller_repo)
    recorded_calls: list[tuple[list[str], tuple[Path, ...]]] = []

    def fake_create_snapshot(repo, commit_sha, work_dir):
        snap = Path(work_dir) / "snap"
        (snap / "dist").mkdir(parents=True, exist_ok=True)
        (snap / "dist" / "pedacito-0.0.0-py3-none-any.whl").write_bytes(b"")
        return snap

    def fake_run_isolated(argv, cwd, *, hide_paths=(), **kwargs):
        recorded_calls.append(
            (list(argv), tuple(Path(p).resolve() for p in hide_paths)))
        return {"ok": True, "stdout": "0.0.0\n", "stderr": "", "blocked": False}

    monkeypatch.setattr(ppc, "create_snapshot", fake_create_snapshot)
    monkeypatch.setattr(ppc, "run_isolated", fake_run_isolated)
    monkeypatch.setattr(ppc, "find_interpreters", lambda: [PY])

    plan = {
        "schema": ppc.ENGINE_SCHEMA,
        "root": str(caller_repo),
        "merge_sha": sha,
        "blocked": False,
        "pending_remote": [],
        "notes": [],
        "items": [
            {"id": "wheel-smoke-isolated", "kind": "sandbox",
             "required": True, "status": "ready"},
            {"id": "compatibility-probes", "kind": "sandbox",
             "required": True, "status": "ready"},
        ],
    }
    opts = ppc.CheckOptions(probe=ppc.IsolationProbe("bwrap", []))
    result = ppc.run_rehearsal(plan, caller_repo, opts)
    assert result["ok"] is True
    # Expect exactly 3 run_isolated calls: pip install, wheel import, compat probe.
    assert len(recorded_calls) == 3
    resolved_caller = caller_repo.resolve()
    for argv, masks in recorded_calls:
        assert resolved_caller in masks, f"missing caller checkout mask for {argv}"


def test_selftest_blocks_when_isolation_is_unavailable():
    outcome = ppc.selftest(probe=ppc.IsolationProbe(None, ["forced"]))
    assert outcome["ok"] is False
    assert any("isolation unavailable" in reason for reason in outcome["reasons"])


def test_selftest_degrades_gracefully_when_workdir_cannot_be_created(
        monkeypatch):
    """Read-only /var/tmp (e.g. nested inside the rehearsal sandbox) must not
    crash probe_isolation/selftest; it reports unavailability fail-closed."""
    def fail_mkdtemp(*args, **kwargs):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(ppc.tempfile, "mkdtemp", fail_mkdtemp)
    with pytest.raises(ValueError, match="cannot create work dir"):
        ppc.resolve_workdir(None, prefix="pedacito-test-")
    outcome = ppc.selftest(probe=ppc.IsolationProbe("bwrap", []))
    assert outcome["ok"] is False
    assert any("work dir unavailable" in reason
               for reason in outcome["reasons"])


def test_missing_isolation_blocks_candidate_execution(tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    baseline = head_sha(repo)
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "break calc")

    blocked_probe = ppc.IsolationProbe(None, ["test-forced-unavailable"])
    report = ppc.check_refs(
        repo, [ref_update(repo, remote_sha=baseline, remote_name="origin")],
        engine_options(tmp_path, probe=blocked_probe))
    assert report["verdict"] == "block"
    ref = report["refs"][0]
    causes = {cause["cause"] for cause in ref["causes"]}
    assert "isolation-unavailable" in causes
    assert ref["checks"] == []  # nothing candidate ran
    # Static inspection still happened (candidate as data first).
    assert "static" in ref


def test_credentials_are_scrubbed_from_the_sandbox_environment(tmp_path: Path,
                                                              monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secretvalue")
    monkeypatch.setenv("WP9622_FAKE_SECRET", "leakme")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/fake-agent.sock")
    env = ppc.scrubbed_env(tmp_path / "sb")
    assert "GITHUB_TOKEN" not in env
    assert "WP9622_FAKE_SECRET" not in env
    assert "SSH_AUTH_SOCK" not in env
    assert Path(env["HOME"]) == tmp_path / "sb" / "home"
    assert "PATH" in env  # the sandbox still needs to execute commands


@needs_isolation
def test_inherited_credentials_do_not_reach_candidate_commands(tmp_path: Path):
    sandbox, created = ppc.resolve_workdir(None, prefix="pedacito-cred-")
    os.environ["WP9622_FAKE_CREDENTIAL"] = "leakme"
    try:
        env = ppc.scrubbed_env(sandbox)
        outcome = ppc.run_isolated(
            [PY, "-c",
             "import os, json; print(json.dumps({"
             "'cred': os.environ.get('WP9622_FAKE_CREDENTIAL', ''),"
             "'home': os.environ.get('HOME', '')}))"],
            sandbox, workdir=sandbox, env=env, timeout_s=30,
            allow_nonempty_sandbox=True)
        assert outcome["ok"], outcome
        payload = json.loads(outcome["stdout"].strip().splitlines()[-1])
        assert payload["cred"] == ""
        assert payload["home"] == str(sandbox / "home")
    finally:
        os.environ.pop("WP9622_FAKE_CREDENTIAL", None)
        if created:
            shutil.rmtree(sandbox, ignore_errors=True)


# ---------------------------------------------------------------------------
# Sanitization
# ---------------------------------------------------------------------------

def test_sanitized_output_redacts_and_truncates():
    secret = "ghp_" + "A1B2c3D4e5F6g7H8i9J0" * 2
    text = ppc.sanitize_text(f"token {secret} here")
    assert secret not in text
    assert "[redacted]" in text
    long = "x" * 5000
    sanitized = ppc.sanitize_text(long, limit=100)
    assert len(sanitized) < 200 and "truncated" in sanitized


# ---------------------------------------------------------------------------
# Release-merge rehearsal
# ---------------------------------------------------------------------------

def test_rehearsal_plan_blocks_on_missing_prereqs_and_lists_pending(tmp_path: Path):
    repo = make_repo(tmp_path)
    fake_probe = ppc.IsolationProbe("bwrap", [])
    options = engine_options(tmp_path, probe=fake_probe)
    # The distribution build must not need network isolation escapes.
    build_item = next(item for item in ppc.RELEASE_REHEARSAL_ITEMS
                      if item["id"] == "clean-dist-build")
    assert "--no-isolation" in build_item["argv"]
    plan = ppc.build_rehearsal_plan(
        repo, None, probes=lambda module: module in {"pytest", "ruff", "pip"},
        options=options)
    assert plan["blocked"] is True
    statuses = {item["id"]: item["status"] for item in plan["items"]}
    assert statuses["full-tree-ruff"] == "ready"
    assert statuses["clean-dist-build"] == "blocked-missing-prereq"
    assert statuses["twine-check"] == "blocked-missing-prereq"
    assert statuses["full-pytest-final-gate"] == "deferred"
    assert plan["pending_remote"] == ["github-matrix", "pip-audit"]

    # Having `build` without `setuptools` still blocks clean-dist-build
    # because `--no-isolation` requires `setuptools.build_meta`.
    plan_no_setuptools = ppc.build_rehearsal_plan(
        repo, head_sha(repo),
        probes=lambda module: module in {"pytest", "ruff", "pip", "build", "twine"},
        options=options)
    assert plan_no_setuptools["blocked"] is True
    dist_item = next(item for item in plan_no_setuptools["items"]
                     if item["id"] == "clean-dist-build")
    assert dist_item["status"] == "blocked-missing-prereq"
    assert dist_item["prereq_missing"] == "setuptools"

    # A merge SHA that does not exist locally blocks with recovery guidance.
    plan2 = ppc.build_rehearsal_plan(repo, "d" * 40, options=options)
    assert plan2["blocked"] is True
    assert any("not present locally" in note for note in plan2["notes"])

    # No merge SHA at all: also blocked, with guidance to create the merge.
    plan3 = ppc.build_rehearsal_plan(repo, None, probes=lambda module: True,
                                     options=options)
    assert plan3["blocked"] is True
    assert any("merge" in note for note in plan3["notes"])

    # Plan mode never executes candidate code.
    assert all("elapsed_s" not in item for item in plan["items"])


def test_rehearsal_plan_uses_a_verified_merge_commit(tmp_path: Path):
    repo = make_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "release")
    (repo / "release-note.py").write_text("NOTE = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "release work")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "release", "-m", "merge release")
    merge_sha = head_sha(repo)
    fake_probe = ppc.IsolationProbe("bwrap", [])
    plan = ppc.build_rehearsal_plan(
        repo, merge_sha, probes=lambda module: True,
        options=engine_options(tmp_path, probe=fake_probe))
    assert not plan["blocked"]
    assert "release-note.py" in plan.get("changed_vs_first_parent", [])
    statuses = {item["id"]: item["status"] for item in plan["items"]}
    assert all(statuses[item["id"]] in {"ready", "deferred", "pending-remote"}
               for item in ppc.RELEASE_REHEARSAL_ITEMS)


# ---------------------------------------------------------------------------
# Cold/warm timing recorded on this hardware
# ---------------------------------------------------------------------------

@needs_isolation
def test_cold_and_warm_timings_are_recorded(tmp_path: Path):
    repo = make_repo(tmp_path)
    bare = make_bare_remote(tmp_path)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")
    baseline = head_sha(repo)
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n"
        "    return a * b\n", encoding="utf-8")
    git(repo, "commit", "-aqm", "add mul")
    candidate = head_sha(repo)
    ref = ppc.RefUpdate("refs/heads/main", candidate, "refs/heads/main",
                        baseline, remote_name="origin")
    cache_dir = tmp_path / "cache.json"
    opts = engine_options(tmp_path, cache_dir=cache_dir)

    cold: list[float] = []
    for _ in range(3):
        if cache_dir.exists():
            cache_dir.unlink()  # force a cold run each time
        report = ppc.check_refs(repo, [ref], opts)
        assert report["verdict"] == "allow"
        cold.append(report["elapsed_s"])
    warm: list[float] = []
    hits = 0
    for _ in range(3):
        report = ppc.check_refs(repo, [ref], opts)
        assert report["verdict"] == "allow"
        hits += report["cache"]["hits"]
        warm.append(report["elapsed_s"])
    assert hits == 3

    measurements = {
        "hardware": f"{platform.machine()} python {platform.python_version()}",
        "cold_s": sorted(cold),
        "warm_s": sorted(warm),
        "cold_p50_s": round(statistics.median(cold), 3),
        "cold_p95_s": round(sorted(cold)[max(0, int(len(cold) * 0.95) - 1)], 3),
        "warm_p50_s": round(statistics.median(warm), 3),
        "warm_p95_s": round(sorted(warm)[max(0, int(len(warm) * 0.95) - 1)], 3),
    }
    (tmp_path / "wp9622-timing.json").write_text(
        json.dumps(measurements, indent=2), encoding="utf-8")
    assert warm and cold
    print("WP-9622 timings:", json.dumps(measurements))
