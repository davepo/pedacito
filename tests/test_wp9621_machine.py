"""WP-9621 workstream B machine/CLI acceptance fixtures.

Covers the owner-only session cutover machine surface: CLI (human/JSON/
preview/confirm/cancel/edit/disable/status/resume/stale/malformed/owner-only/
zero-inference), RPC/daemon-style dispatch with structured
``wp9621.error.v1``/pause responses and cross-client recovery, Python sync +
async SDK conformance against a loopback fake server, and descendant
lineage/policy-write denial.  Loopback/isolated fixtures only; no external
network, no paid probes, no model calls.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from pedacito import billing
from pedacito import rpc as rpc_mod
from pedacito import session_cutover as sc

_CONFIG_TOML = '''
tier = "hosted"

[profiles.astra]
base_url = "http://127.0.0.1:9/v1"
provider = "openai"
model = "astra-model"
api_key = "sk-astra-loopback-000000000000"
price_input_per_mtok = 1.0
price_output_per_mtok = 0.0
context_tokens = 400000

[profiles.neon]
base_url = "http://127.0.0.1:9/v1"
provider = "openai"
model = "neon-model"
api_key = "sk-neon-loopback-000000000000"
price_input_per_mtok = 2.0
price_output_per_mtok = 1.0
context_tokens = 400000

[profiles.flash]
base_url = "http://127.0.0.1:9/v1"
provider = "openai"
model = "flash-model"
api_key = "sk-flash-loopback-000000000000"
price_input_per_mtok = 0.5
price_output_per_mtok = 1.25
context_tokens = 400000
'''

_POLICY = {"schema": sc.POLICY_SCHEMA, "revision": 0, "enabled": True,
           "initial_route": "astra",
           "rules": [
               {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
                "threshold": 270000, "destination": "neon"},
               {"id": "spend", "metric": "settled_micro_usd", "operator": "gte",
                "threshold": 10000000, "mode": "settled",
                "destination": "flash"},
           ]}


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".pedacito.toml").write_text(_CONFIG_TOML, encoding="utf-8")
    billing.create_task_ledger("task_machine", workspace_root=root,
                               project_id="proj_machine")
    return root


def _cfg_for(root: Path):
    from pedacito.config.loader import load as load_config
    return load_config(root=root, explicit=root / ".pedacito.toml",
                       profile="astra", require_hardware=False,
                       warn_budgets=False)


def _rpc_server():
    return rpc_mod.RpcServer(run=lambda *a, **k: None,
                             explain=lambda q: "", status=lambda: {},
                             switch=lambda r, k: r)


# --------------------------------------------------------------------- CLI

class TestCliCutover:
    def _run(self, root, *extra):
        from pedacito.cli import dispatch
        return dispatch.main(["cutover", *extra, "--profile", "astra",
                              "--root", str(root)])

    def test_status_without_chain_is_legacy_zero_inference(self, tmp_path,
                                                             capsys):
        root = tmp_path / "empty"
        root.mkdir()
        (root / ".pedacito.toml").write_text(_CONFIG_TOML, encoding="utf-8")
        rc = self._run(root, "status", "--json")
        out = capsys.readouterr().out
        assert rc == 0
        payload = json.loads(out)
        assert payload["no_chain_enabled"] is True
        assert payload["inference_calls"] == 0

    def test_preview_save_confirm_cancel_edit_disable_resume(self, tmp_path,
                                                              capsys):
        root = _project(tmp_path)
        policy_json = json.dumps(_POLICY)
        # preview: valid, zero inference
        rc = self._run(root, "preview", "--policy", policy_json, "--json")
        assert rc == 0
        prev = json.loads(capsys.readouterr().out)
        assert prev["ok"] is True
        assert prev["inference_calls"] == 0
        assert {d["route"] for d in prev["destinations"]} == {
            "astra", "neon", "flash"}
        # save without --yes on a non-tty: consequences shown, nothing saved
        rc = self._run(root, "save", "--policy", policy_json, "--json")
        assert rc == 4
        pending = json.loads(capsys.readouterr().out)
        assert pending["needs_confirmation"] is True
        assert pending["state_changed"] is False
        # cancel discards the draft without touching state
        rc = self._run(root, "cancel", "--json")
        assert rc == 0
        cancelled = json.loads(capsys.readouterr().out)
        assert cancelled["cancelled"] is True
        assert cancelled["state_changed"] is False
        # explicit confirm via --yes
        rc = self._run(root, "save", "--policy", policy_json, "--json",
                       "--yes")
        assert rc == 0
        saved = json.loads(capsys.readouterr().out)
        assert saved["policy_revision"] == 1
        assert saved["stage"] == 0
        assert saved["active_route"] == "astra"
        # status reflects the saved chain
        rc = self._run(root, "status", "--json")
        assert rc == 0
        status = json.loads(capsys.readouterr().out)
        assert status["policy_enabled"] is True
        assert status["active_route"] == "astra"
        # owner edit without --yes on a non-tty: consequences shown, exit 4,
        # nothing mutated
        rc = self._run(root, "edit", "--policy", policy_json, "--json",
                       "--expected-revision", "1", "--stage", "1")
        assert rc == 4
        pending = json.loads(capsys.readouterr().out)
        assert pending["needs_confirmation"] is True
        assert pending["state_changed"] is False
        # owner edit with explicit resulting stage and --yes
        rc = self._run(root, "edit", "--policy", policy_json, "--json",
                       "--expected-revision", "1", "--stage", "1", "--yes")
        assert rc == 0
        edited = json.loads(capsys.readouterr().out)
        assert edited["policy_revision"] == 2
        assert edited["stage"] == 1
        assert edited["active_route"] == "neon"
        # disable without --yes gates (exit 4), state unchanged
        rc = self._run(root, "disable", "--json", "--expected-revision", "2")
        assert rc == 4
        pending = json.loads(capsys.readouterr().out)
        assert pending["needs_confirmation"] is True
        assert pending["state_changed"] is False
        # disable with --yes preserves history/liability/caps
        rc = self._run(root, "disable", "--json", "--expected-revision", "2",
                       "--yes")
        assert rc == 0
        disabled = json.loads(capsys.readouterr().out)
        assert disabled["enabled"] is False
        assert disabled["history_preserved"] is True
        assert disabled["liability_preserved"] is True
        # resume after disable is refused (structured error, exit 1)
        rc = self._run(root, "resume", "--json")
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert err["schema"] == sc.ERROR_SCHEMA
        assert "policy_disabled" in err["reasons"]

    def test_stale_revision_and_malformed_policy(self, tmp_path, capsys):
        root = _project(tmp_path)
        policy_json = json.dumps(_POLICY)
        rc = self._run(root, "save", "--policy", policy_json, "--json",
                       "--yes")
        assert rc == 0
        capsys.readouterr()
        # stale expected revision -> structured stale_decision, exit 1
        rc = self._run(root, "save", "--policy", policy_json, "--json",
                       "--yes", "--expected-revision", "0")
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert err["code"] == "stale_decision"
        assert err["details"]["current_revision"] == 1
        # malformed policy -> exit 2 with a clear message
        rc = self._run(root, "preview", "--policy", "{not json at all",
                       "--json")
        assert rc == 2
        assert "cutover:" in capsys.readouterr().err
        # invalid policy document -> preview reports errors, exit 1
        bad = json.dumps({"schema": sc.POLICY_SCHEMA, "revision": 0,
                          "enabled": True, "initial_route": "astra",
                          "rules": [{"id": "x", "metric": "bogus_metric",
                                     "operator": "gte", "threshold": 1,
                                     "destination": "neon"}]})
        rc = self._run(root, "preview", "--policy", bad, "--json")
        assert rc == 1
        prev = json.loads(capsys.readouterr().out)
        assert prev["ok"] is False
        assert prev["errors"][0]["schema"] == sc.ERROR_SCHEMA

    def test_owner_only_delegated_readonly_project_controlled(self, tmp_path,
                                                               capsys):
        root = _project(tmp_path)
        policy_json = json.dumps(_POLICY)
        for flag, code in (("--delegated", "delegated_not_owner"),
                           ("--read-only", "read_only"),
                           ("--project-controlled",
                            "project_controlled_not_owner")):
            rc = self._run(root, "save", "--policy", policy_json, "--json",
                           "--yes", flag)
            assert rc == 1
            err = json.loads(capsys.readouterr().out)
            assert err["schema"] == sc.ERROR_SCHEMA
            assert err["code"] == code
            # nothing was saved
            capsys.readouterr()
        rc = self._run(root, "status", "--json")
        assert rc == 0
        status = json.loads(capsys.readouterr().out)
        assert status["policy_enabled"] is False

    def test_zero_inference_status_and_preview(self, tmp_path, capsys,
                                               monkeypatch):
        root = _project(tmp_path)
        from pedacito import llm

        def _boom(*args, **kwargs):
            raise AssertionError("cutover viewing/preview must not "
                                 "construct a model client")

        monkeypatch.setattr(llm, "LLMClient", _boom)
        rc = self._run(root, "status", "--json")
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["inference_calls"] == 0
        rc = self._run(root, "preview", "--policy", json.dumps(_POLICY),
                       "--json")
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["inference_calls"] == 0

    def test_human_status_renders_stage_counters_and_caps(self, tmp_path,
                                                           capsys):
        root = _project(tmp_path)
        rc = self._run(root, "save", "--policy", json.dumps(_POLICY),
                       "--json", "--yes")
        assert rc == 0
        capsys.readouterr()
        rc = self._run(root, "status")
        assert rc == 0
        text = capsys.readouterr().out
        assert "stage" in text
        assert "settled_micro_usd" in text
        assert "Independent caps" in text
        assert "zero inference" in text

    def test_legacy_path_untouched_when_no_chain(self, tmp_path):
        # `cutover status` on a fresh project never creates ledger state and
        # leaves the normal dispatch path intact.
        from pedacito import instance_paths
        root = _project(tmp_path)
        bdir = instance_paths.project_state_dir(root) / "billing"
        before = sorted(p.name for p in bdir.glob("*"))
        rc = self._run(root, "status", "--json")
        assert rc == 0
        after = sorted(p.name for p in bdir.glob("*"))
        assert before == after


# --------------------------------------------------------------------- RPC

class TestRpcCutover:
    def test_full_cycle_and_structured_errors(self, tmp_path):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = server.dispatch({"id": 1, "method": "cutover_status",
                                 "params": {}})
            assert f["ok"] is True
            # the fixture project has a ledger but no chain yet
            assert f["result"]["policy"] is None
            assert f["result"]["policy_enabled"] is False
            f = server.dispatch({"id": 2, "method": "cutover_save",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 0}})
            assert f["ok"] is True
            assert f["result"]["policy_revision"] == 1
            f = server.dispatch({"id": 3, "method": "cutover_status",
                                 "params": {}})
            assert f["result"]["active_route"] == "astra"
            f = server.dispatch({"id": 4, "method": "cutover_save",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 0}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "stale_decision"
            assert f["cutover_error"]["details"]["current_revision"] == 1
            f = server.dispatch({"id": 5, "method": "cutover_edit",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 1,
                                            "resulting_stage": 1}})
            assert f["ok"] is True
            assert f["result"]["stage"] == 1
            assert f["result"]["active_route"] == "neon"
            f = server.dispatch({"id": 6, "method": "cutover_disable",
                                 "params": {"expected_revision": 2}})
            assert f["ok"] is True
            assert f["result"]["history_preserved"] is True
            f = server.dispatch({"id": 7, "method": "cutover_resume",
                                 "params": {}})
            assert f["ok"] is False
            assert "policy_disabled" in f["cutover_error"]["reasons"]
            f = server.dispatch({"id": 8, "method": "cutover_preview",
                                 "params": {"policy": _POLICY}})
            assert f["ok"] is True
            assert f["result"]["inference_calls"] == 0
            # existing methods keep working
            f = server.dispatch({"id": 9, "method": "hello", "params": {}})
            assert f["ok"] is True
            f = server.dispatch({"id": 10, "method": "nope", "params": {}})
            assert f["ok"] is False
            # the cutover wire is discoverable from the protocol description
            described = rpc_mod.describe()
            for m in ("cutover_status", "cutover_preview", "cutover_save",
                      "cutover_edit", "cutover_disable", "cutover_resume"):
                assert m in described["methods"]
        finally:
            rpc_mod.reset_run_context(token)

    def test_delegated_readonly_project_controlled_refused(self, tmp_path):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = server.dispatch({"id": 1, "method": "cutover_save",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 0,
                                            "delegated": True}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "delegated_not_owner"
            f = server.dispatch({"id": 2, "method": "cutover_status",
                                 "params": {"read_only": True}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "read_only"
            f = server.dispatch({"id": 3, "method": "cutover_status",
                                 "params": {"project_controlled": True}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "project_controlled_not_owner"
            # declared authority objects are honored, never downgraded
            f = server.dispatch({"id": 4, "method": "cutover_status",
                                 "params": {"authority": {"owner": True,
                                                          "delegated": True,
                                                          "actor": "worker"}}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "delegated_not_owner"
        finally:
            rpc_mod.reset_run_context(token)

    def test_descendant_lineage_env_is_delegated(self, tmp_path, monkeypatch):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        monkeypatch.setenv("PEDACITO_USAGE_ACTOR", "scheduler")
        monkeypatch.setenv("PEDACITO_USAGE_ROLE", "scheduled")
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = server.dispatch({"id": 1, "method": "cutover_save",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 0}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "delegated_not_owner"
        finally:
            rpc_mod.reset_run_context(token)

    def test_cross_client_recovery_same_state(self, tmp_path):
        # Two independent RPC server instances (simulating a reconnect from a
        # different client) see the same canonical stage/revision/ledger.
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        s1 = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = s1.dispatch({"id": 1, "method": "cutover_save",
                             "params": {"policy": _POLICY,
                                        "expected_revision": 0}})
            assert f["ok"] is True
            rev1 = f["result"]["policy_revision"]
        finally:
            rpc_mod.reset_run_context(token)
        s2 = _rpc_server()  # fresh client connection
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = s2.dispatch({"id": 1, "method": "cutover_status",
                             "params": {}})
            assert f["ok"] is True
            assert f["result"]["policy_revision"] == rev1
            assert f["result"]["active_route"] == "astra"
            # a stale client draft is rejected against the new revision
            f = s2.dispatch({"id": 2, "method": "cutover_save",
                             "params": {"policy": _POLICY,
                                        "expected_revision": 0}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "stale_decision"
        finally:
            rpc_mod.reset_run_context(token)


# --------------------------------------------------------------------- SDK

_FAKE_SERVER = r'''
import json, sys
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()
def resp(rid, method, result=None, error=None, cutover=None):
    frame = {"kind": "rpc_response", "id": rid, "method": method,
             "ok": error is None}
    if result is not None: frame["result"] = result
    if error is not None: frame["error"] = error
    if cutover is not None: frame["cutover_error"] = cutover
    emit(frame)
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    try: msg = json.loads(line)
    except ValueError: continue
    rid = msg.get("id"); method = str(msg.get("method") or "")
    if method == "hello":
        resp(rid, method, {"protocol_version": "0.5.2",
                           "capabilities": {"session_cutover": True},
                           "instance": {"name": "", "kind": "personal"}})
    elif method == "cutover_status":
        params = msg.get("params") or {}
        if params.get("delegated"):
            resp(rid, method, error="delegated", cutover={
                "schema": "wp9621.error.v1", "code": "delegated_not_owner",
                "message": "delegated workers cannot manage cutover policy",
                "reasons": [], "details": {}})
        elif params.get("read_only"):
            resp(rid, method, error="read-only", cutover={
                "schema": "wp9621.error.v1", "code": "read_only",
                "message": "read-only handle cannot inspect cutover state",
                "reasons": [], "details": {}})
        else:
            resp(rid, method, {"schema": "wp9621.status.v1",
                               "stage": 1, "policy_revision": 2,
                               "active_route": "neon", "inference_calls": 0})
    elif method == "cutover_save":
        params = msg.get("params") or {}
        if int(params.get("expected_revision", -1)) == 0:
            resp(rid, method, error="stale", cutover={
                "schema": "wp9621.error.v1", "code": "stale_decision",
                "message": "stale policy revision",
                "reasons": [], "details": {"current_revision": 1},
                "pause": {"resumable": True, "reason_code": "stale"}})
        else:
            resp(rid, method, {"ok": True, "policy_revision": 2})
    elif method == "cutover_resume":
        resp(rid, method, {"ok": False, "resumed": False, "paused": True,
                           "pending_pause": {"resumable": True,
                                             "message": "still paused"}})
    else:
        resp(rid, method, error=f"unknown {method}")
'''


def _fake_server_path(tmp_path: Path) -> Path:
    path = tmp_path / "fake_rpc_server.py"
    path.write_text(_FAKE_SERVER, encoding="utf-8")
    return path


class TestSdkCutover:
    def test_sync_client_conformance(self, tmp_path):
        from pedacito.sdk.client import PedacitoClient
        from pedacito.sdk.types import CutoverError
        fake = _fake_server_path(tmp_path)
        argv = [sys.executable, str(fake)]
        with PedacitoClient(".", argv=argv) as client:
            status = client.cutover_status()
            assert status["stage"] == 1
            assert status["active_route"] == "neon"
            saved = client.cutover_save(_POLICY, expected_revision=1)
            assert saved["policy_revision"] == 2
            with pytest.raises(CutoverError) as excinfo:
                client.cutover_save(_POLICY, expected_revision=0)
            err = excinfo.value
            assert err.stale is True
            assert err.code == "stale_decision"
            assert err.details["current_revision"] == 1
            assert err.pause == {"resumable": True, "reason_code": "stale"}
            with pytest.raises(CutoverError) as excinfo2:
                client.cutover_status(delegated=True)
            assert excinfo2.value.code == "delegated_not_owner"
            resumed = client.cutover_resume()
            assert resumed["paused"] is True
            assert resumed["pending_pause"]["resumable"] is True

    def test_async_client_conformance(self, tmp_path):
        from pedacito.sdk.client import AsyncPedacitoClient
        from pedacito.sdk.types import CutoverError
        fake = _fake_server_path(tmp_path)
        argv = [sys.executable, str(fake)]

        async def run():
            async with AsyncPedacitoClient(".", argv=argv) as client:
                status = await client.cutover_status()
                assert status["policy_revision"] == 2
                saved = await client.cutover_save(
                    _POLICY, expected_revision=1, explicit_stage=1)
                assert saved["ok"] is True
                with pytest.raises(CutoverError):
                    await client.cutover_save(_POLICY, expected_revision=0)
                with pytest.raises(CutoverError) as excinfo:
                    await client.cutover_status(read_only=True)
                assert excinfo.value.code == "read_only"
                return status

        asyncio.run(run())

    def test_readonly_project_controlled_postures_pass_through(self):
        from pedacito.sdk.client import _cutover_auth_params
        params = _cutover_auth_params(actor="worker-1", delegated=True,
                                      read_only=True,
                                      project_controlled=True)
        assert params == {"actor": "worker-1", "delegated": True,
                          "read_only": True, "project_controlled": True}
        assert _cutover_auth_params() == {}


# ------------------------------------------------------------------ lineage

class TestDescendantLineage:
    def _posture(self, cfg=None, env=None):
        delegated, reasons, ident = rpc_mod.cutover_lineage_posture(
            cfg, env=env)
        return delegated, reasons

    def test_subagent_style_cfg_is_delegated(self):
        from pedacito.config import Config
        cfg = Config()
        cfg._child_task_id = "child_1"
        cfg._parent_task_id = "task_root"
        cfg._usage_role = "subagent"
        cfg._usage_site = "subagent"
        delegated, reasons = self._posture(cfg, env={})
        assert delegated is True
        assert any(r.startswith("lineage_") for r in reasons)
        auth = rpc_mod.cutover_authority({}, cfg, "worker")
        assert auth["owner"] is False
        assert auth["delegated"] is True
        # The frozen core refuses every cutover operation for this posture.
        with pytest.raises(sc.CutoverAuthorizationError) as excinfo:
            sc.preview_policy(Config(), _POLICY, authority=auth)
        assert excinfo.value.code == "delegated_not_owner"

    def test_explicit_delegated_posture_flag(self):
        from pedacito.config import Config
        cfg = Config()
        cfg._cutover_delegated = True
        delegated, reasons = self._posture(cfg, env={})
        assert delegated is True
        assert "cutover_delegated_posture" in reasons

    def test_scheduler_env_markers_are_delegated(self):
        env = {"PEDACITO_USAGE_ACTOR": "scheduler",
               "PEDACITO_USAGE_ROLE": "scheduled",
               "PEDACITO_USAGE_SCHEDULED_TASK_ID": "sched_1"}
        delegated, reasons = self._posture(None, env=env)
        assert delegated is True
        assert "lineage_env:PEDACITO_USAGE_ACTOR" in reasons

    def test_owner_context_stays_owner(self):
        from pedacito.config import Config
        cfg = Config()
        cfg._root_task_id = "task_root"
        delegated, _reasons = self._posture(cfg, env={})
        assert delegated is False
        auth = rpc_mod.cutover_authority({"actor": "owner-cli"}, cfg,
                                         "instance-1")
        assert auth["owner"] is True
        assert auth["actor"] == "owner-cli"

    def test_fresh_child_ledger_inherits_no_chain(self, tmp_path):
        # A fresh descendant ledger has no routing section: no implicit
        # policy inheritance for fresh sessions.
        from pedacito import instance_paths
        root = _project(tmp_path)
        bdir = instance_paths.project_state_dir(root) / "billing"
        parent = billing.BillingLedger(next(bdir.glob("*.json")))
        sc.save_policy(parent, _cfg_for(root), _POLICY, expected_revision=0,
                       owner=True)
        child = billing.create_task_ledger(
            "task_child", workspace_root=root, project_id="proj_machine")
        status = sc.get_status(child, None, owner=True)
        assert status["policy"] is None
        assert status["policy_enabled"] is False

    def test_delegated_authority_refused_by_frozen_core(self, tmp_path):
        from pedacito import instance_paths
        root = _project(tmp_path)
        bdir = instance_paths.project_state_dir(root) / "billing"
        ledger = billing.BillingLedger(next(bdir.glob("*.json")))
        delegated = {"owner": True, "actor": "subagent-1", "delegated": True,
                     "project_controlled": False, "read_only": False}
        with pytest.raises(sc.CutoverAuthorizationError) as excinfo:
            sc.get_status(ledger, None, authority=delegated)
        assert excinfo.value.code == "delegated_not_owner"
        with pytest.raises(sc.CutoverAuthorizationError):
            sc.save_policy(ledger, _cfg_for(root), _POLICY,
                           expected_revision=0, authority=delegated)