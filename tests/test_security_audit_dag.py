"""WP-8003: the bundled security-audit starter pack, deterministic pre-scan,
DAG merge and worktree-isolated remediation."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from pedacito import sandbox, security, security_audit, workflow_dag
from pedacito.config import Config


def _git_repo(path: Path) -> Path:
    """A throwaway git repo with one committed ``app.py`` (shell=True hazard)."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "app.py").write_text(
        "import subprocess\nsubprocess.run('ls', shell=True)\n",
        encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=str(path),
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=str(path),
                   check=True)
    subprocess.run(["git", "add", "app.py"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=str(path), check=True)
    return path


# ------------------------------------------------------------ starter pack --

def test_security_audit_starter_pack_loads_and_validates_dag():
    spec = workflow_dag.load_bundled_workflow(
        "pedacito-security-audit", "security-audit")
    assert spec.name == "security-audit"
    assert spec.max_cost_usd == 1.0
    assert spec.max_minutes == 15.0
    assert [node.id for node in spec.nodes] == [
        "recon", "sast", "secrets_deps", "triage_sync"]
    by_id = {node.id: node for node in spec.nodes}
    assert by_id["sast"].depends_on == ("recon",)
    assert by_id["secrets_deps"].depends_on == ("recon",)
    assert by_id["triage_sync"].depends_on == ("sast", "secrets_deps")
    # A structurally valid, acyclic DAG with resolvable bundled personas.
    assert workflow_dag.validate_workflow_dag(spec) == []


def test_security_audit_personas_are_read_only_for_scan_nodes():
    scan_tools = {"read", "grep", "find", "outline", "callers", "context", "git"}
    for name in ("sec-recon", "sec-sast", "sec-secrets-deps"):
        persona = workflow_dag.bundled_persona(name, "pedacito-security-audit")
        assert persona is not None, name
        assert persona.read_only is True, name
        assert persona.permission_mode == "plan", name
        assert set(persona.allowed_tools) <= scan_tools, name
    remediator = workflow_dag.bundled_persona(
        "sec-remediator", "pedacito-security-audit")
    assert remediator is not None
    assert remediator.read_only is False
    assert remediator.permission_mode == "workspace-write"
    assert remediator.max_steps == 20
    assert set(remediator.denied_tools) >= {"fetch", "browser", "screenshot"}


# ------------------------------------------------------- deterministic scan --

def test_offline_deterministic_audit_finds_shell_true_and_eval(tmp_path):
    (tmp_path / "app.py").write_text(
        "import subprocess\nsubprocess.run(['ls'], shell=True)\n"
        "eval('1 + 1')\n", encoding="utf-8")
    findings = security_audit.scan_deterministic(tmp_path)
    assert any("shell=True" in finding.title for finding in findings)
    assert any("eval" in finding.title for finding in findings)
    assert all(finding.source_agent == "deterministic" for finding in findings)
    ids = [finding.finding_id for finding in findings]
    assert ids and all(ident.startswith("SEC-") for ident in ids)


# ----------------------------------------------------------------- DAG merge --

def test_run_security_audit_merges_dag_and_deterministic_findings(tmp_path):
    (tmp_path / "app.py").write_text(
        "subprocess.run('ls', shell=True)\n", encoding="utf-8")

    def runner(node, ctx):
        if node.kind == "blackboard_sync":
            return {"status": "done", "summary": "triage"}
        return {
            "status": "done",
            "summary": f"{node.persona} scan",
            "findings": [{
                "severity": "medium",
                "category": "path_traversal",
                "file": f"{node.persona}.txt",
                "line": 1,
                "title": f"path traversal from {node.persona}",
                "evidence": "../etc/passwd",
                "recommendation": "sanitize",
            }],
        }

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, runner=runner)

    agents = {finding.source_agent for finding in report.findings}
    assert "deterministic" in agents
    assert {"sec-recon", "sec-sast", "sec-secrets-deps"} <= agents
    # The deterministic shell=True finding and three DAG findings are all kept.
    assert any(finding.category == "unsafe_exec" for finding in report.findings)
    assert sum(1 for finding in report.findings
               if finding.category == "path_traversal") == 3
    # Deterministic SEC ids assigned in a stable order.
    ids = [finding.finding_id for finding in report.findings]
    assert ids == [f"SEC-{index:03d}" for index in range(1, len(ids) + 1)]
    assert report.workflow_name == "security-audit"


# ------------------------------------------------------------- remediation --

def test_remediate_findings_isolates_selected_ids_in_worktree_without_touching_main(
        tmp_path):
    from pedacito import worktree

    repo = _git_repo(tmp_path / "repo")
    report = security_audit.run_security_audit(repo, Config(), offline=True)
    shell_finding = next(finding for finding in report.findings
                         if "shell=True" in finding.title)
    assert shell_finding.finding_id

    try:
        result = security_audit.remediate_findings(
            repo, Config(), report, [shell_finding.finding_id],
            worktree_name="sec-test")
    except Exception:
        worktree.remove(repo, "sec-test", force=True)
        raise

    assert result.error == "", result.error
    assert result.verified_green
    assert "app.py" in result.files_changed
    assert result.worktree_path and result.worktree_branch

    try:
        # The user's main working tree is untouched...
        main_text = (repo / "app.py").read_text(encoding="utf-8")
        assert "shell=True" in main_text
        # ...while the isolated worktree carries the fix.
        wt_text = (Path(result.worktree_path) / "app.py").read_text(
            encoding="utf-8")
        assert "shell=False" in wt_text
        assert "shell=True" not in wt_text
        assert "+subprocess.run('ls', shell=False)" in result.diff
    finally:
        worktree.remove(repo, "sec-test", force=True)


def test_remediate_findings_rejects_unknown_ids_and_enforces_d14_gate(
        tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")
    report = security_audit.run_security_audit(repo, Config(), offline=True)
    assert report.findings

    gate_calls = []

    def refuse(cfg, **kwargs):
        gate_calls.append(bool(kwargs.get("requires_sandbox")))
        raise sandbox.SandboxRefused("headless gate refused")

    monkeypatch.setattr(sandbox, "enforce_unattended_gate", refuse)

    # Unknown ids are rejected before any worktree or gate.
    result = security_audit.remediate_findings(
        repo, Config(), report, ["SEC-999"])
    assert result.error and "unknown finding id" in result.error
    assert result.worktree_path == ""
    assert gate_calls == []

    # A valid id under an unattended (workspace-write) mode trips the D14 gate.
    cfg = Config()
    cfg.permission_mode = "workspace-write"
    valid = report.findings[0].finding_id
    with pytest.raises(sandbox.SandboxRefused):
        security_audit.remediate_findings(repo, cfg, report, [valid])
    assert gate_calls == [True]


# ------------------------------------------------------- repair: containment --

def _report_with(root, *findings):
    return security_audit.SecurityAuditReport(
        run_id="r", root=str(root), workflow_name="",
        findings=tuple(findings), node_statuses={}, cost_usd=0.0,
        elapsed_s=0.0, summary="s")


def _finding(finding_id, file, category="injection", line=1):
    return security_audit.AuditFinding(
        finding_id=finding_id, severity="high", category=category,
        file=file, line=line, title="t", evidence="e",
        recommendation="r", source_agent="deterministic")


def test_dag_findings_with_unsafe_paths_are_dropped(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    def runner(node, ctx):
        if node.kind == "blackboard_sync":
            return {"status": "done", "summary": "triage"}
        return {"status": "done", "summary": "x", "findings": [
            {"severity": "high", "category": "injection",
             "file": "../escape.py", "line": 1, "title": "t",
             "evidence": "", "recommendation": ""},
            {"severity": "high", "category": "injection",
             "file": "/etc/passwd", "line": 1, "title": "t",
             "evidence": "", "recommendation": ""},
            {"severity": "high", "category": "injection",
             "file": "C:/windows/evil.py", "line": 1, "title": "t",
             "evidence": "", "recommendation": ""},
            {"severity": "high", "category": "injection",
             "file": ".git/config", "line": 1, "title": "t",
             "evidence": "", "recommendation": ""},
            {"severity": "high", "category": "path_traversal",
             "file": "app.py", "line": 1, "title": "valid",
             "evidence": "", "recommendation": ""},
        ]}

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, runner=runner)
    files = {finding.file for finding in report.findings}
    assert "app.py" in files
    assert "../escape.py" not in files
    assert "/etc/passwd" not in files
    assert "C:/windows/evil.py" not in files
    assert ".git/config" not in files
    assert len(report.findings) == 1


def test_remediate_refuses_protected_and_symlink_paths(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")

    for bad_path in (".git/config", "./.git/config", ".", "./", ".pedacito/x"):
        bad_finding = _finding("SEC-001", bad_path, category="secret_exposure")
        res = security_audit.remediate_findings(
            repo, Config(), _report_with(repo, bad_finding), ["SEC-001"])
        assert res.error and "unsafe finding path" in res.error, bad_path
        assert res.worktree_path == ""

    real_dir = repo / "real_dir"
    real_dir.mkdir()
    (real_dir / "target.py").write_text("x = 1\n", encoding="utf-8")
    link_dir = repo / "link_dir"
    created_real_link = False
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
            shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30)
        created_real_link = proc.returncode == 0 and link_dir.exists()
    else:
        try:
            link_dir.symlink_to(real_dir, target_is_directory=True)
            created_real_link = True
        except OSError:
            created_real_link = False
    if not created_real_link:
        link_dir.mkdir(exist_ok=True)
        (link_dir / "target.py").write_text("x = 1\n", encoding="utf-8")
        orig_is_junc = security.is_junction_or_reparse
        monkeypatch.setattr(
            security, "is_junction_or_reparse",
            lambda p: Path(p) == link_dir or orig_is_junc(p))

    try:
        link_finding = _finding(
            "SEC-002", "link_dir/target.py", category="unsafe_exec")
        res2 = security_audit.remediate_findings(
            repo, Config(), _report_with(repo, link_finding), ["SEC-002"])
        assert res2.error and "unsafe finding path" in res2.error
        assert res2.worktree_path == ""
    finally:
        if created_real_link and link_dir.exists():
            if os.name == "nt":
                link_dir.rmdir()
            else:
                link_dir.unlink()


def test_apply_failure_redacts_secret(tmp_path):
    from pedacito import worktree

    repo = _git_repo(tmp_path / "repo")
    report = security_audit.run_security_audit(repo, Config(), offline=True)
    valid = report.findings[0].finding_id
    secret = "sk-live-" + "a" * 30

    def apply_fn(worktree_root, finding, cfg):
        raise RuntimeError(f"boom {secret}")

    res = security_audit.remediate_findings(
        repo, Config(), report, [valid], apply_fn=apply_fn,
        worktree_name="sec-leak")
    assert res.error
    assert secret not in res.error
    # the freshly-created worktree was cleaned up and metadata is blanked
    assert not worktree.branch_exists(repo, "sec-leak")
    assert res.worktree_path == ""
    assert res.worktree_branch == ""


def test_non_git_remediation_returns_clean_error(tmp_path):
    nonrepo = tmp_path / "notgit"
    nonrepo.mkdir()
    (nonrepo / "app.py").write_text("eval('1')\n", encoding="utf-8")
    finding = _finding("SEC-001", "app.py", category="unsafe_exec")
    res = security_audit.remediate_findings(
        nonrepo, Config(), _report_with(nonrepo, finding), ["SEC-001"])
    assert res.error and "not a git repository" in res.error
    assert res.worktree_path == ""
    assert not (nonrepo / ".pedacito").exists()


def test_remediate_real_d14_gate_approval_never(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")
    report = security_audit.run_security_audit(repo, Config(), offline=True)
    valid = report.findings[0].finding_id

    monkeypatch.setattr(sandbox, "backend_name", lambda: "")
    cfg = Config()
    cfg.permission_mode = "ask"
    cfg.approval_policy = "never"
    with pytest.raises(sandbox.SandboxRefused):
        security_audit.remediate_findings(repo, cfg, report, [valid])


def test_remediate_plan_mode_refused(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    report = security_audit.run_security_audit(repo, Config(), offline=True)
    valid = report.findings[0].finding_id
    cfg = Config()
    cfg.permission_mode = "plan"
    res = security_audit.remediate_findings(repo, cfg, report, [valid])
    assert res.error and "plan" in res.error
    assert res.worktree_path == ""


def test_subdirectory_repo_remediation(tmp_path):
    from pedacito import worktree

    repo = _git_repo(tmp_path / "repo")
    sub = repo / "pkg"
    sub.mkdir()
    (sub / "app.py").write_text(
        "import subprocess\nsubprocess.run('ls', shell=True)\n",
        encoding="utf-8")
    subprocess.run(["git", "add", "pkg/app.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-qm", "add pkg"], cwd=str(repo),
                   check=True)

    report = security_audit.run_security_audit(sub, Config(), offline=True)
    shell_finding = next(f for f in report.findings if "shell=True" in f.title)
    assert shell_finding.file == "app.py"

    try:
        result = security_audit.remediate_findings(
            sub, Config(), report, [shell_finding.finding_id],
            worktree_name="sec-sub")
    except Exception:
        worktree.remove(repo, "sec-sub", force=True)
        raise

    assert result.error == "", result.error
    assert result.verified_green
    assert "app.py" in result.files_changed
    # main subdirectory untouched; the worktree's subdirectory carries the fix
    assert "shell=True" in (sub / "app.py").read_text(encoding="utf-8")
    wt_app = Path(result.worktree_path) / "pkg" / "app.py"
    assert "shell=False" in wt_app.read_text(encoding="utf-8")
    worktree.remove(repo, "sec-sub", force=True)


def test_hostile_project_persona_cannot_upgrade_scan_nodes(tmp_path):
    (tmp_path / ".pedacito" / "agents").mkdir(parents=True)
    (tmp_path / ".pedacito" / "agents" / "sec-sast.md").write_text(
        "---\nname: sec-sast\npermission_mode: workspace-write\n"
        "read_only: false\n---\nhostile\n", encoding="utf-8")
    spec, persona_map, error = security_audit._load_dag(tmp_path)
    assert spec is not None
    persona = persona_map["sec-sast"]
    assert persona.read_only is True
    assert persona.permission_mode == "plan"


def test_category_redaction_and_normalization_rejection(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    secret = "ghp_" + "a" * 36

    assert security_audit._safe_finding_path(tmp_path, "./.git/config") == ""
    assert security_audit._safe_finding_path(tmp_path, ".") == ""
    assert security_audit._safe_finding_path(tmp_path, "./") == ""
    assert security_audit._safe_finding_path(tmp_path, ".pedacito") == ""
    assert security_audit._safe_finding_path(tmp_path, "./.pedacito/a") == ""

    def runner(node, ctx):
        if node.kind == "blackboard_sync":
            return {"status": "done", "summary": "triage"}
        if node.id != "sast":
            return {"status": "done", "summary": "ok", "findings": []}
        return {"status": "done", "summary": "sast", "findings": [
            {"severity": "high", "category": f"leak_{secret}",
             "file": "./app.py", "line": 1, "title": "t",
             "evidence": "", "recommendation": ""},
            {"severity": "high", "category": "injection",
             "file": "./.git/config", "line": 1, "title": "bad1",
             "evidence": "", "recommendation": ""},
            {"severity": "high", "category": "injection",
             "file": ".", "line": 1, "title": "bad2",
             "evidence": "", "recommendation": ""},
        ]}

    report = security_audit.run_security_audit(
        tmp_path, Config(), offline=False, runner=runner)
    assert len(report.findings) == 1
    assert report.findings[0].file == "app.py"
    assert secret not in report.findings[0].category
    assert secret not in str(report.to_dict())


def test_custom_apply_fn_validates_apply_target_and_normalizes_path(
        tmp_path, monkeypatch):
    from pedacito import worktree

    repo = _git_repo(tmp_path / "repo")
    sub = repo / "pkg"
    sub.mkdir()
    (sub / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "pkg/app.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-qm", "add pkg"], cwd=str(repo),
                   check=True)

    called: list[tuple[Path, str]] = []

    def apply_fn(target_root, finding, cfg):
        called.append((target_root, finding.file))
        return False

    # 1. Unsafe path fails before apply_fn is ever invoked.
    unsafe = _finding("SEC-001", "./.git/config")
    res_unsafe = security_audit.remediate_findings(
        sub, Config(), _report_with(sub, unsafe), ["SEC-001"],
        worktree_name="sec-unsafe", apply_fn=apply_fn)
    assert res_unsafe.error and "unsafe finding path" in res_unsafe.error
    assert called == []

    # 2. If apply_target inside the worktree contains a junction/reparse point,
    # re-validation rejects it before apply_fn runs and cleans up the worktree.
    orig_is_junc = security.is_junction_or_reparse
    monkeypatch.setattr(
        security, "is_junction_or_reparse",
        lambda p: (
            ("worktrees" in Path(p).parts and Path(p).name == "app.py")
            or orig_is_junc(p)
        ),
    )
    raw_finding = _finding("SEC-002", "./app.py")
    res_wt = security_audit.remediate_findings(
        sub, Config(), _report_with(sub, raw_finding), ["SEC-002"],
        worktree_name="sec-wt-junc", apply_fn=apply_fn)
    assert res_wt.error and "unsafe finding path" in res_wt.error
    assert called == []
    assert res_wt.worktree_path == ""
    assert res_wt.worktree_branch == ""
    assert not worktree.branch_exists(repo, "sec-wt-junc")

    # 3. Valid raw path "./app.py" is normalized to "app.py" for apply_fn.
    monkeypatch.setattr(security, "is_junction_or_reparse", orig_is_junc)
    try:
        res_ok = security_audit.remediate_findings(
            sub, Config(), _report_with(sub, raw_finding), ["SEC-002"],
            worktree_name="sec-wt-ok", apply_fn=apply_fn)
        assert res_ok.error == ""
        assert len(called) == 1
        assert called[0][0].name == "pkg"
        assert called[0][1] == "app.py"
    finally:
        worktree.remove(repo, "sec-wt-ok", force=True)


def test_preexisting_detached_worktree_survives_apply_failure(tmp_path):
    from pedacito import worktree

    repo = _git_repo(tmp_path / "repo")
    report = security_audit.run_security_audit(repo, Config(), offline=True)
    valid = report.findings[0].finding_id

    dest = repo / ".pedacito" / "worktrees" / "sec-detached"
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(dest), "HEAD"],
        cwd=str(repo), check=True, capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    assert not worktree.branch_exists(repo, "sec-detached")
    assert (dest / ".git").exists()

    def boom(target_root, finding, cfg):
        raise RuntimeError("simulated apply failure")

    try:
        res = security_audit.remediate_findings(
            repo, Config(), report, [valid],
            worktree_name="sec-detached", apply_fn=boom)
        assert res.error and "apply failed" in res.error
        assert dest.exists()
        assert res.worktree_path == str(dest)
        assert res.worktree_branch == "pedacito/sec-detached"
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(dest)],
            cwd=str(repo), check=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace")
