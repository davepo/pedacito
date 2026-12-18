"""WP-9508 slice 08b: runtime propagation and isolation for instance identity.

Exercises the same checkout under two named instances: private config/state,
project caches/journals/budgets, daemon endpoint authentication, keyring
namespaces, persisted external grants, child-process environment propagation,
RPC/ACP/SDK identity handshakes, fail-closed mismatches, and the shared
machine-managed policy ceiling.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import (
    acp,
    billing,
    campaign_journal,
    daemon,
    index,
    index_store,
    instance_paths,
    instances,
    journal,
    mcp_oauth,
    policy,
    rpc,
    safety,
    scheduler,
    secrets_store,
    security,
    team_policy,
)
from pedacito.sdk import PedacitoClient, build_argv
from pedacito.sdk.types import RpcError

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_identity():
    instances.reset_instance_identity()
    yield
    instances.reset_instance_identity()


def _freeze(root: Path, name: str):
    instances.reset_instance_identity()
    return instances.freeze_instance(name, instances_dir=root, env={})


def _checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    return repo


def _install_fake_keyring(monkeypatch):
    store: dict[tuple[str, str], str] = {}

    class PasswordDeleteError(Exception):
        pass

    fake = SimpleNamespace(
        errors=SimpleNamespace(PasswordDeleteError=PasswordDeleteError),
        get_password=lambda svc, acc: store.get((svc, acc)),
        set_password=lambda svc, acc, val: store.__setitem__((svc, acc), val),
        delete_password=lambda svc, acc: store.pop((svc, acc), None),
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)
    with secrets_store._cache_lock:
        secrets_store._cache.clear()
    return store


# ----------------------------------------------------- project state isolation
def test_same_checkout_isolates_project_state_journals_and_billing(tmp_path):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    instances.create_instance("two", instances_dir=root)
    repo = _checkout(tmp_path)

    ident_one = _freeze(root, "one")
    assert index.state_dir(repo) == ident_one.project_state_dir(repo)
    assert index_store._db_path(repo) == (
        ident_one.project_state_dir(repo) / index_store.INDEX_DB_FILE)
    j_one = journal.TaskJournal(repo, "task")
    j_one.append("task_start")
    j_one.close()
    c_one = campaign_journal.CampaignJournal(repo, "camp-one")
    c_one.save()
    c_one_path = c_one.path
    ledger_one = billing.create_task_ledger(
        "shared-task-id", workspace_root=repo)
    assert ident_one.project_state_dir(repo) in j_one.path.parents
    assert ident_one.project_state_dir(repo) in c_one_path.parents
    assert (ident_one.project_state_dir(repo) / "campaigns"
            / "camp-one.json").is_file()
    assert ident_one.project_state_dir(repo) in ledger_one.ledger_path.parents
    state_one = ident_one.state_dir
    assert index.state_dir(repo).is_relative_to(repo / ".pedacito")

    ident_two = _freeze(root, "two")
    assert index.state_dir(repo) == ident_two.project_state_dir(repo)
    assert index.state_dir(repo) != ident_one.project_state_dir(repo)
    j_two = journal.TaskJournal(repo, "task")
    j_two.append("task_start")
    j_two.close()
    assert j_two.path.parent != j_one.path.parent
    assert journal.read_journal(j_two.path)
    assert not list((ident_two.project_state_dir(repo)
                     / "journal").glob(j_one.path.name))
    with pytest.raises(campaign_journal.CampaignJournalError):
        campaign_journal.load_campaign_journal(repo, "camp-one")
    c_two = campaign_journal.CampaignJournal(repo, "camp-one")
    assert c_two.path != c_one_path
    assert c_two.path.is_relative_to(ident_two.project_state_dir(repo))
    ledger_two = billing.create_task_ledger(
        "shared-task-id", workspace_root=repo)
    assert ledger_two.ledger_path != ledger_one.ledger_path
    assert ledger_two.ledger_path.is_relative_to(
        ident_two.project_state_dir(repo))
    # The two named instances keep their own private state directories too.
    assert ident_two.state_dir != state_one
    # The checkout's legacy personal state was never used by either instance.
    assert not (repo / ".pedacito" / "journal").exists()


def test_personal_identity_keeps_legacy_project_paths(tmp_path):
    repo = _checkout(tmp_path)
    ident = instances.freeze_instance(None, env={})
    assert ident.is_personal
    assert index.state_dir(repo) == repo / ".pedacito"
    assert index_store._db_path(repo) == repo / ".pedacito" / "index.db"
    j = journal.TaskJournal(repo, "personal-task")
    assert j.path == repo / ".pedacito" / "journal" / f"{j.wal_id}.jsonl"
    ledger = billing.create_task_ledger("personal", workspace_root=repo)
    assert ledger.ledger_path == repo / ".pedacito" / "billing" / "personal.json"


# ----------------------------------------------------- keyring namespaces
def test_keyring_namespaces_isolated_and_cross_instance_fails_closed(
        tmp_path, monkeypatch):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    instances.create_instance("two", instances_dir=root)
    store = _install_fake_keyring(monkeypatch)

    _freeze(root, "one")
    assert secrets_store.active_keyring_service() == "pedacito.instance.one"
    secrets_store.store_named_credential("cred", "secret-one")
    assert store[("pedacito.instance.one", "credential:cred")] == "secret-one"
    assert secrets_store.resolve_named_credential("cred") == "secret-one"
    assert secrets_store.parse_keyring_ref("keyring:acct") == (
        "pedacito.instance.one", "acct")
    assert secrets_store.resolve_keyring_ref("keyring:acct") == ""
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.parse_keyring_ref("keyring:pedacito/acct")
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.parse_keyring_ref(
            "keyring:pedacito.instance.two/acct")
    # Non-instance pedacito services are outside this instance's namespace.
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.parse_keyring_ref("keyring:pedacito-mcp-oauth/tok")
    assert secrets_store.parse_keyring_ref(
        "keyring:pedacito.instance.one-mcp-oauth/tok") == (
            "pedacito.instance.one-mcp-oauth", "tok")

    _freeze(root, "two")
    assert secrets_store.active_keyring_service() == "pedacito.instance.two"
    assert secrets_store.resolve_named_credential("cred") == ""
    secrets_store.store_named_credential("cred", "secret-two")
    assert store[("pedacito.instance.two", "credential:cred")] == "secret-two"
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.parse_keyring_ref(
            "keyring:pedacito.instance.one/credential:cred")

    instances.reset_instance_identity()
    assert secrets_store.active_keyring_service() == "pedacito"
    assert secrets_store.resolve_named_credential("cred") == ""
    secrets_store.store_named_credential("cred", "secret-personal")
    assert store[("pedacito", "credential:cred")] == "secret-personal"
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.parse_keyring_ref("keyring:pedacito.instance.one/cred")


def test_mcp_oauth_tokens_use_active_instance_namespace(
        tmp_path, monkeypatch):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    store = _install_fake_keyring(monkeypatch)
    _freeze(root, "one")
    assert mcp_oauth.active_service() == "pedacito.instance.one-mcp-oauth"
    tokens = mcp_oauth.TokenStore()
    tok = mcp_oauth.OAuthToken(access_token="one-token",
                               expires_at=9999999999.0)
    tokens.save("server", tok)
    assert ("pedacito.instance.one-mcp-oauth", "server") in store
    loaded = tokens.load("server")
    assert loaded is not None and loaded.access_token == "one-token"
    tokens.delete("server")
    assert ("pedacito.instance.one-mcp-oauth", "server") not in store

    instances.reset_instance_identity()
    assert mcp_oauth.active_service() == "pedacito-mcp-oauth"


# ----------------------------------------------------- grants isolation
def test_persisted_external_grants_are_per_instance(tmp_path):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    instances.create_instance("two", instances_dir=root)
    repo = _checkout(tmp_path)
    ext_one = tmp_path / "ext-one"
    ext_two = tmp_path / "ext-two"
    ext_one.mkdir()
    ext_two.mkdir()

    ident_one = _freeze(root, "one")
    security.save_trusted_external_root(repo, ext_one)
    security.save_trusted_external_write_root(repo, ext_one)
    assert security.load_trusted_external_roots(repo) == (ext_one.resolve(),)
    assert security.load_trusted_external_write_roots(repo) == (
        ext_one.resolve(),)
    assert (ident_one.state_dir / "external_read_roots.json").is_file()
    assert (ident_one.state_dir / "external_write_roots.json").is_file()
    assert not (repo / ".pedacito" / "external_read_roots.json").exists()

    ident_two = _freeze(root, "two")
    assert security.load_trusted_external_roots(repo) == ()
    assert security.load_trusted_external_write_roots(repo) == ()
    security.save_trusted_external_root(repo, ext_two)
    security.save_trusted_external_write_root(repo, ext_two)
    assert (ident_two.state_dir / "external_read_roots.json").is_file()
    assert security.load_trusted_external_roots(repo) == (ext_two.resolve(),)

    _freeze(root, "one")
    assert security.load_trusted_external_roots(repo) == (ext_one.resolve(),)
    assert security.load_trusted_external_write_roots(repo) == (
        ext_one.resolve(),)


# ----------------------------------------------------- daemon endpoint auth
def _health(url: str, token: str) -> tuple[int, dict]:
    return daemon._requester(url, token, "GET", "/v1/health", None, 3.0)


def test_daemon_discovery_and_endpoint_auth_are_instance_scoped(tmp_path):
    root = tmp_path / "instances"
    one = instances.create_instance("one", instances_dir=root)
    two = instances.create_instance("two", instances_dir=root)

    _freeze(root, "one")
    srv1 = daemon.DaemonServer(state_dir=one.identity.state_dir)
    info1 = srv1.start()
    try:
        assert info1["instance"]["name"] == "one"
        assert info1["instance"]["keyring_service"] == (
            "pedacito.instance.one")
        assert (one.identity.state_dir / "daemon.json").is_file()
        assert daemon.read_daemon_info(one.identity.state_dir)["token"] == (
            info1["token"])
        assert _health(info1["url"], info1["token"])[0] == 200
        status, payload = _health(info1["url"], "wrong-token")
        assert status == 401 and payload["error"] == "unauthorized"
    finally:
        srv1.stop()

    _freeze(root, "two")
    srv2 = daemon.DaemonServer(state_dir=two.identity.state_dir)
    info2 = srv2.start()
    try:
        assert info2["instance"]["name"] == "two"
        assert info2["token"] != info1["token"]
        assert (two.identity.state_dir / "daemon.json").is_file()
        assert not (one.identity.state_dir / "daemon.json").exists()
        assert _health(info2["url"], info2["token"])[0] == 200
        status, _payload = _health(info2["url"], info1["token"])
        assert status == 401
        health = daemon.daemon_status(two.identity.state_dir)
        assert health["running"] is True
        assert health["health"]["instance"]["name"] == "two"
    finally:
        srv2.stop()

    # A discovery file copied from instance one into instance two's state dir
    # is refused fail-closed under instance two (never falls back).
    mismatched = tmp_path / "mismatch-state"
    mismatched.mkdir()
    (mismatched / daemon.DISCOVERY_FILENAME).write_text(json.dumps({
        "protocol_version": daemon.DAEMON_PROTOCOL_VERSION,
        "pid": os.getpid(),
        "start_time": daemon.workspace._process_start_time(os.getpid()),
        "url": "http://127.0.0.1:9",
        "token": "stale",
        "instance": {"name": "one", "kind": "named"},
    }), encoding="utf-8")
    assert daemon.read_daemon_info(mismatched) is None
    assert daemon.daemon_request(
        "GET", "/v1/health", state_dir=mismatched) == (
            0, {"error": "daemon not running"})
    _freeze(root, "one")
    assert daemon.read_daemon_info(mismatched)["token"] == "stale"


# ----------------------------------------------------- RPC / ACP / SDK
def test_rpc_acp_identity_and_mismatch_fail_closed(tmp_path):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    instances.create_instance("two", instances_dir=root)
    _freeze(root, "one")

    server = rpc.RpcServer(
        run=lambda *a, **k: None, explain=lambda q: q,
        status=lambda: {"model": "fake"}, switch=lambda r, k: r,
        output=rpc.RpcOut(io.StringIO(), lambda: None))
    hello = server.dispatch({"id": 1, "method": "hello", "params": {}})
    assert hello["ok"]
    assert hello["result"]["instance"]["name"] == "one"
    assert hello["result"]["instance"]["keyring_service"] == (
        "pedacito.instance.one")
    status = server.dispatch({"id": 2, "method": "status", "params": {}})
    assert status["ok"]
    assert status["result"]["instance"]["name"] == "one"
    mismatch = server.dispatch({
        "id": 3, "method": "status", "params": {"instance": "two"}})
    assert mismatch["ok"] is False
    assert "instance mismatch" in mismatch["error"]

    bridge = acp.AcpServer(
        server, project_root=tmp_path, input_stream=io.StringIO(),
        output_stream=io.StringIO())
    init = bridge._initialize({"protocolVersion": 1})
    assert init["agentCapabilities"]["experimental"]["pedacito"][
        "instance"]["name"] == "one"
    assert init["_meta"]["instanceName"] == "one"
    with pytest.raises(acp.AcpError) as exc:
        bridge._initialize({"instance": "two"})
    assert exc.value.code == -32002
    with pytest.raises(acp.AcpError):
        bridge._session_new({"cwd": str(tmp_path), "instance": "two"})


def test_sdk_propagates_identity_and_rejects_mismatch(tmp_path):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    instances.create_instance("two", instances_dir=root)
    ident = _freeze(root, "one")
    repo = _checkout(tmp_path)

    argv = build_argv(repo, python_exe="py")
    assert "--instance" in argv
    assert argv[argv.index("--instance") + 1] == "one"
    with pytest.raises(instances.InstanceSelectionError):
        build_argv(repo, instance="two")
    with pytest.raises(instances.InstanceSelectionError):
        PedacitoClient(repo, instance="two")

    client = PedacitoClient(repo, instance="one")
    env = client._spawn_env()
    assert env[instances.ENV_INSTANCE] == "one"
    assert env[instances.ENV_INSTANCES_DIR] == str(root)
    assert env[instances.ENV_INSTANCES_DIR] == str(ident.instances_dir)
    client._verify_hello_instance({"instance": {"name": "one"}})
    with pytest.raises(RpcError, match="instance mismatch"):
        client._verify_hello_instance({"instance": {"name": "two"}})
    with pytest.raises(RpcError, match="instance mismatch"):
        client._verify_hello_instance({})

    # A non-matching inherited env selection fails closed instead of guessing.
    with pytest.raises(instances.InstanceSelectionError):
        instance_paths.apply_identity_env(
            {instances.ENV_INSTANCE: "two"}, identity=ident)


# ----------------------------------------------------- child execution
def test_child_execution_environment_propagates_and_fails_closed(
        tmp_path, monkeypatch):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    ident = _freeze(root, "one")
    monkeypatch.setenv(instances.ENV_INSTANCE, "one")
    monkeypatch.setenv(instances.ENV_INSTANCES_DIR, str(root))
    env = safety.child_env()
    assert env[instances.ENV_INSTANCE] == "one"
    assert env[instances.ENV_INSTANCES_DIR] == str(root)
    probe = ("from pedacito import instances\n"
             "print(instances.get_instance_identity().name)\n")
    done = subprocess.run(
        [sys.executable, "-c", probe], cwd=str(REPO_ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "one"
    assert ident.keyring_service == "pedacito.instance.one"

    # Scheduler child commands also carry the selected identity overlay.
    res = scheduler.run_command(
        [sys.executable, "-c", probe], timeout=30.0)
    assert res["returncode"] == 0, res["stderr"]
    assert res["stdout"].strip().splitlines()[-1] == "one"

    # A conflicting inherited selection is refused, not silently overridden.
    with pytest.raises(instance_paths.InstanceMismatchError):
        safety.child_env(base={instances.ENV_INSTANCE: "two",
                               instances.ENV_INSTANCES_DIR: str(root)})


# ----------------------------------------------------- shared managed ceiling
def test_cli_flag_propagates_to_daemon_endpoint_and_state(tmp_path):
    root = tmp_path / "instances"
    one = instances.create_instance("one", instances_dir=root)
    instances.create_instance("two", instances_dir=root)
    _freeze(root, "one")
    server = daemon.DaemonServer(state_dir=one.identity.state_dir)
    info = server.start()
    try:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("PEDACITO_")}
        env["PYTHONPATH"] = str(REPO_ROOT)
        env[instances.ENV_INSTANCES_DIR] = str(root)
        for name, running in (("one", True), ("two", False)):
            done = subprocess.run(
                [sys.executable, "-m", "pedacito", "--instance", name,
                 "daemon", "status", "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
                timeout=60, check=False)
            assert done.returncode == 0, done.stderr
            payload = json.loads(done.stdout)
            assert payload["running"] is running
            if running:
                assert payload["health"]["instance"]["name"] == "one"
                assert payload["health"]["protocol_version"] == (
                    daemon.DAEMON_PROTOCOL_VERSION)
                assert info["token"] not in json.dumps(payload)
    finally:
        server.stop()


def test_managed_policy_ceiling_is_shared_across_instances(
        tmp_path, monkeypatch):
    root = tmp_path / "instances"
    instances.create_instance("one", instances_dir=root)
    instances.create_instance("two", instances_dir=root)
    managed = tmp_path / "managed_policy.toml"
    managed.write_text(
        'permission_mode = "workspace-write"\n'
        "[capabilities]\nallow_shell = false\n"
        "[budget]\nmax_cost_usd = 1.0\n", encoding="utf-8")
    monkeypatch.setattr(team_policy, "system_managed_policy_path",
                        lambda: tmp_path / "no-system-policy.toml")
    monkeypatch.setenv("PEDACITO_MANAGED_POLICY", str(managed))
    repo = _checkout(tmp_path)
    ledger = SimpleNamespace(spent_cost_usd=2.0, spent_tokens=0,
                             spent_steps=0)

    for name in ("one", "two"):
        ident = _freeze(root, name)
        assert ident.state_dir != ident.config_dir
        assert team_policy.managed_policy_path() == managed
        assert team_policy.load_managed_policy()["budget"][
            "max_cost_usd"] == 1.0
        cfg = SimpleNamespace(
            permission_mode="danger", approval_policy="danger",
            sandbox=False, sandbox_strict=False)
        engine = policy.PolicyEngine(
            cfg, root=repo, policy_doc={}, budget_ledger=ledger)
        assert engine.evaluate("run", "python -V").decision == "deny"
        budget_decision = engine.evaluate("write", "app.py")
        assert budget_decision.decision == "deny"
        assert budget_decision.matched_rule == (
            "managed_policy:budget.max_cost_usd")
        assert not str(managed).startswith(str(ident.root))
