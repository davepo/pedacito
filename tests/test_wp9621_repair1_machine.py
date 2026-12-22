"""WP-9621 P0 Repair 1 (machine B) regression fixtures.

Covers the two machine-owned findings of the initial acceptance gate:

* ``WP9621-F08`` (High): ``rpc.cutover_authority`` must fail closed on an
  explicit ``owner: False`` declaration (declared authority object OR flat
  params), and the CLI ``--session`` / RPC ``session_id`` must resolve only
  the requested session's own canonical ledger/ref (validated
  ``SessionStore.load_cutover_ref`` + lineage matching, the same isolation
  semantics as GUI/TUI) so a fresh session never inherits another session's
  chain and foreign/sibling/unknown references are refused with structured
  ``wp9621.error.v1`` payloads.
* ``WP9621-F10`` (Medium, CLI part): ``edit``/``disable``/``resume`` must
  pass ``create=False`` and raise a structured stale/no-policy error when no
  ledger exists - never leaving an orphan ``.pedacito/billing`` file behind
  on a fresh root.

Loopback/isolated fixtures only; no external network, no paid probes, no
model calls.
"""
from __future__ import annotations

import json
from pathlib import Path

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


def _fresh_project(tmp_path: Path) -> Path:
    root = tmp_path / "fresh"
    root.mkdir()
    (root / ".pedacito.toml").write_text(_CONFIG_TOML, encoding="utf-8")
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


def _billing_files(root: Path) -> list:
    from pedacito import instance_paths
    bdir = instance_paths.project_state_dir(root) / "billing"
    if not bdir.is_dir():
        return []
    return sorted(p.name for p in bdir.glob("*.json"))


# ------------------------------------------------------- F08 authority (1)

class TestF08OwnerFalseFailsClosed:
    def test_declared_owner_false_is_ignored_never_upgraded(self):
        # The exact gate reproduction: {"authority": {"owner": False}}
        # returned owner True because declared.get("owner") is False was
        # ignored.  It must now fail closed.
        auth = rpc_mod.cutover_authority({"authority": {"owner": False}})
        assert auth["owner"] is False
        assert auth["delegated"] is False
        assert auth["read_only"] is False

    def test_params_owner_false_is_ignored_never_upgraded(self):
        auth = rpc_mod.cutover_authority({"owner": False})
        assert auth["owner"] is False

    def test_owner_true_still_respects_non_owner_postures(self):
        # An owner True declaration never downgrades delegated/read-only/
        # project-controlled postures (existing rejection preserved).
        auth = rpc_mod.cutover_authority(
            {"authority": {"owner": True, "delegated": True,
                           "actor": "worker"}})
        assert auth["owner"] is False
        assert auth["delegated"] is True
        auth = rpc_mod.cutover_authority({"owner": True, "read_only": True})
        assert auth["owner"] is False
        assert auth["read_only"] is True

    def test_plain_owner_context_stays_owner(self):
        auth = rpc_mod.cutover_authority({"actor": "owner-cli"}, None,
                                         "instance-1")
        assert auth["owner"] is True
        assert auth["actor"] == "owner-cli"

    def test_rpc_dispatch_refuses_owner_false_structured(self, tmp_path):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = server.dispatch({"id": 1, "method": "cutover_status",
                                 "params": {"authority": {"owner": False}}})
            assert f["ok"] is False
            assert f["cutover_error"]["schema"] == sc.ERROR_SCHEMA
            assert f["cutover_error"]["code"] == "owner_required"
            f = server.dispatch({"id": 2, "method": "cutover_save",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 0,
                                            "owner": False}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "owner_required"
            # nothing was saved anywhere
            assert _billing_files(root) == ["task_machine.json"]
        finally:
            rpc_mod.reset_run_context(token)

    def test_rpc_dispatch_keeps_posture_error_codes(self, tmp_path):
        # Regression: delegated/read-only/project-controlled keep their own
        # structured codes (never collapsed into owner_required).
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            for params, code in (
                ({"delegated": True}, "delegated_not_owner"),
                ({"read_only": True}, "read_only"),
                ({"project_controlled": True},
                 "project_controlled_not_owner"),
            ):
                f = server.dispatch({"id": 1, "method": "cutover_status",
                                     "params": params})
                assert f["ok"] is False
                assert f["cutover_error"]["code"] == code, params
        finally:
            rpc_mod.reset_run_context(token)


# ------------------------------------------------- F08 session isolation (2)

class TestF08SessionIsolationRpc:
    def _save(self, server, session_id, expected_revision=0):
        return server.dispatch({"id": 1, "method": "cutover_save",
                                "params": {"policy": _POLICY,
                                           "expected_revision":
                                               expected_revision,
                                           "session_id": session_id}})

    def test_fresh_session_never_inherits_another_chain(self, tmp_path):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = self._save(server, "sesA")
            assert f["ok"] is True
            assert f["result"]["policy_revision"] == 1
            assert "sesA.json" in _billing_files(root)
            # a fresh session reads no chain even though sesA's ledger is
            # the newest one in the billing directory
            f = server.dispatch({"id": 2, "method": "cutover_status",
                                "params": {"session_id": "sesB"}})
            assert f["ok"] is True
            assert f["result"]["no_chain_enabled"] is True
            assert f["result"]["session_id"] == "sesB"
            # the owning session still sees its chain
            f = server.dispatch({"id": 3, "method": "cutover_status",
                                "params": {"session_id": "sesA"}})
            assert f["ok"] is True
            assert f["result"]["policy_enabled"] is True
            assert f["result"]["active_route"] == "astra"
        finally:
            rpc_mod.reset_run_context(token)

    def test_explicit_session_mutates_only_its_own_ledger(self, tmp_path):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = self._save(server, "sesA")
            assert f["ok"] is True
            # sibling session mutations are refused, never landing on A
            before = _billing_files(root)
            f = server.dispatch({"id": 2, "method": "cutover_edit",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 1,
                                            "resulting_stage": 1,
                                            "session_id": "sesB"}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "stale_decision"
            assert f["cutover_error"]["details"]["no_ledger"] is True
            assert f["cutover_error"]["details"]["session_id"] == "sesB"
            f = server.dispatch({"id": 3, "method": "cutover_disable",
                                 "params": {"expected_revision": 1,
                                            "session_id": "sesB"}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "stale_decision"
            f = server.dispatch({"id": 4, "method": "cutover_resume",
                                 "params": {"session_id": "sesB"}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "stale_decision"
            assert _billing_files(root) == before  # no orphan files
            # the owning session edits its own ledger (lineage re-match)
            f = server.dispatch({"id": 5, "method": "cutover_edit",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 1,
                                            "resulting_stage": 1,
                                            "session_id": "sesA"}})
            assert f["ok"] is True
            assert f["result"]["policy_revision"] == 2
            assert f["result"]["stage"] == 1
            assert f["result"]["active_route"] == "neon"
            # a second session saves its own independent chain
            f = self._save(server, "sesB")
            assert f["ok"] is True
            assert f["result"]["policy_revision"] == 1  # fresh, not A's rev
            assert "sesB.json" in _billing_files(root)
            # A's chain is untouched by B's save
            f = server.dispatch({"id": 6, "method": "cutover_status",
                                "params": {"session_id": "sesA"}})
            assert f["result"]["policy_revision"] == 2
        finally:
            rpc_mod.reset_run_context(token)

    def test_session_alias_param_and_legacy_fallback(self, tmp_path):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = server.dispatch({"id": 1, "method": "cutover_save",
                                 "params": {"policy": _POLICY,
                                            "expected_revision": 0,
                                            "session": "sesAlias"}})
            assert f["ok"] is True
            f = server.dispatch({"id": 2, "method": "cutover_status",
                                "params": {"session": "sesAlias"}})
            assert f["ok"] is True
            assert f["result"]["session_id"] == "sesAlias"
            # no session param at all: legacy newest-ledger behavior remains
            f = server.dispatch({"id": 3, "method": "cutover_status",
                                "params": {}})
            assert f["ok"] is True
            assert f["result"]["policy_enabled"] is True
        finally:
            rpc_mod.reset_run_context(token)

    def test_invalid_session_id_is_structured_refusal(self, tmp_path):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = server.dispatch({"id": 1, "method": "cutover_status",
                                 "params": {"session_id": "../evil"}})
            assert f["ok"] is False
            assert f["cutover_error"]["code"] == "validation_failed"
            assert "invalid_session" in f["cutover_error"]["reasons"]
        finally:
            rpc_mod.reset_run_context(token)

    def test_foreign_and_sibling_refs_are_refused(self, tmp_path):
        from pedacito import session_store
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        bdir = rpc_mod._cutover_billing_dir(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = self._save(server, "sesA")
            assert f["ok"] is True
            with session_store.SessionStore(root) as store:
                store.create_session(session_id="sesForeign")
                assert store.save_cutover_ref("sesForeign", {
                    "ledger_path": "/etc/passwd", "session_id": "sesForeign"})
                store.create_session(session_id="sesSibling")
                assert store.save_cutover_ref("sesSibling", {
                    "ledger_path": str(bdir / "sesA.json"),
                    "session_id": "sesA"})  # ref claims another session
                store.create_session(session_id="sesLeak")
                assert store.save_cutover_ref("sesLeak", {
                    "ledger_path": str(bdir / "sesA.json"),
                    "session_id": "sesLeak"})  # valid ref, sibling ledger
            f = server.dispatch({"id": 2, "method": "cutover_status",
                                "params": {"session_id": "sesForeign"}})
            assert f["ok"] is False
            assert "ledger_ref_unauthorized" in f["cutover_error"]["reasons"]
            f = server.dispatch({"id": 3, "method": "cutover_status",
                                "params": {"session_id": "sesSibling"}})
            assert f["ok"] is False
            assert "session_ref_foreign" in f["cutover_error"]["reasons"]
            f = server.dispatch({"id": 4, "method": "cutover_status",
                                "params": {"session_id": "sesLeak"}})
            assert f["ok"] is False
            assert "ledger_ref_foreign" in f["cutover_error"]["reasons"]
        finally:
            rpc_mod.reset_run_context(token)

    def test_validated_ref_and_gui_named_ledger_resolve(self, tmp_path):
        from pedacito import session_store
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        server = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            # GUI/TUI-style ledger named cutover_<sid> + durable ref resolves
            gui_ledger = billing.create_task_ledger("cutover_sesGUI",
                                                    workspace_root=root)
            sc.save_policy(gui_ledger, cfg, _POLICY, expected_revision=0,
                           owner=True)
            with session_store.SessionStore(root) as store:
                store.create_session(session_id="sesGUI")
                assert store.save_cutover_ref("sesGUI", {
                    "ledger_path": str(gui_ledger.ledger_path),
                    "session_id": "sesGUI"})
            f = server.dispatch({"id": 1, "method": "cutover_status",
                                "params": {"session_id": "sesGUI"}})
            assert f["ok"] is True
            assert f["result"]["policy_enabled"] is True
            # a session whose lineage matches a ledger (no ref) resolves too
            f = server.dispatch({"id": 2, "method": "cutover_status",
                                "params": {"session_id": "sesA"}})
            assert f["ok"] is True
            assert f["result"]["no_chain_enabled"] is True  # nothing yet
            f = self._save(server, "sesA")
            assert f["ok"] is True
            f = server.dispatch({"id": 3, "method": "cutover_status",
                                "params": {"session_id": "sesA"}})
            assert f["ok"] is True
            assert f["result"]["policy_enabled"] is True
        finally:
            rpc_mod.reset_run_context(token)

    def test_cross_client_same_session_same_state(self, tmp_path):
        root = _project(tmp_path)
        cfg = _cfg_for(root)
        s1 = _rpc_server()
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = self._save(s1, "sesX")
            assert f["ok"] is True
            rev1 = f["result"]["policy_revision"]
        finally:
            rpc_mod.reset_run_context(token)
        s2 = _rpc_server()  # fresh client connection
        token = rpc_mod.bind_run_context(cfg=cfg, root=root)
        try:
            f = s2.dispatch({"id": 1, "method": "cutover_status",
                            "params": {"session_id": "sesX"}})
            assert f["ok"] is True
            assert f["result"]["policy_revision"] == rev1
            assert f["result"]["active_route"] == "astra"
        finally:
            rpc_mod.reset_run_context(token)


class TestF08SessionIsolationCli:
    def _run(self, root, *extra):
        from pedacito.cli import dispatch
        return dispatch.main(["cutover", *extra, "--profile", "astra",
                              "--root", str(root)])

    def test_cli_fresh_session_does_not_inherit(self, tmp_path, capsys):
        root = _project(tmp_path)
        policy_json = json.dumps(_POLICY)
        rc = self._run(root, "save", "--policy", policy_json, "--json",
                       "--yes", "--session", "sesA")
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["policy_revision"] == 1
        assert "sesA.json" in _billing_files(root)
        # fresh sibling session: structured no-chain, never A's chain
        rc = self._run(root, "status", "--json", "--session", "sesB")
        assert rc == 0
        status = json.loads(capsys.readouterr().out)
        assert status["no_chain_enabled"] is True
        assert status["session_id"] == "sesB"
        # sibling mutation: structured no-ledger refusal (exit 1)
        rc = self._run(root, "edit", "--policy", policy_json, "--json",
                       "--expected-revision", "1", "--stage", "1",
                       "--session", "sesB")
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert err["schema"] == sc.ERROR_SCHEMA
        assert err["code"] == "stale_decision"
        assert err["details"]["no_ledger"] is True
        assert err["details"]["session_id"] == "sesB"
        # the owning session keeps working on its own ledger
        rc = self._run(root, "status", "--json", "--session", "sesA")
        assert rc == 0
        status = json.loads(capsys.readouterr().out)
        assert status["policy_enabled"] is True
        assert status["active_route"] == "astra"

    def test_cli_explicit_session_save_edit_disable_resume(self, tmp_path,
                                                           capsys):
        root = _project(tmp_path)
        policy_json = json.dumps(_POLICY)
        rc = self._run(root, "save", "--policy", policy_json, "--json",
                       "--yes", "--session", "sesZ")
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["policy_revision"] == 1
        rc = self._run(root, "edit", "--policy", policy_json, "--json",
                       "--expected-revision", "1", "--stage", "1",
                       "--session", "sesZ", "--yes")
        assert rc == 0
        edited = json.loads(capsys.readouterr().out)
        assert edited["policy_revision"] == 2
        assert edited["stage"] == 1
        rc = self._run(root, "disable", "--json", "--expected-revision", "2",
                       "--session", "sesZ", "--yes")
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["enabled"] is False
        rc = self._run(root, "resume", "--json", "--session", "sesZ")
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert "policy_disabled" in err["reasons"]

    def test_cli_invalid_session_id_structured(self, tmp_path, capsys):
        root = _project(tmp_path)
        rc = self._run(root, "status", "--json", "--session", "bad/id")
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert err["code"] == "validation_failed"
        assert "invalid_session" in err["reasons"]


# ------------------------------------------------------- F10 no orphan file

class TestF10NoOrphanLedgerCli:
    def _run(self, root, *extra):
        from pedacito.cli import dispatch
        return dispatch.main(["cutover", *extra, "--profile", "astra",
                              "--root", str(root)])

    def test_fresh_root_edit_disable_resume_leave_no_orphan_file(self,
                                                                 tmp_path,
                                                                 capsys):
        # Regression for WP9621-F10: resume/edit/disable used to call
        # _cutover_ledger(..., mutate=True, create=True) unconditionally and
        # left an orphan .pedacito/billing/cutover_session.json behind.
        root = _fresh_project(tmp_path)
        policy_json = json.dumps(_POLICY)
        rc = self._run(root, "resume", "--json")
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert err["schema"] == sc.ERROR_SCHEMA
        assert err["code"] == "stale_decision"
        assert err["details"]["no_ledger"] is True
        assert _billing_files(root) == []
        rc = self._run(root, "edit", "--policy", policy_json, "--json",
                       "--expected-revision", "0", "--stage", "1")
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert err["details"]["no_ledger"] is True
        rc = self._run(root, "disable", "--json", "--expected-revision", "0")
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert err["details"]["no_ledger"] is True
        assert _billing_files(root) == []
        # status still reports the legacy no-chain state, creating nothing
        rc = self._run(root, "status", "--json")
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["no_chain_enabled"] is True
        assert _billing_files(root) == []

    def test_fresh_root_session_actions_leave_no_orphan_file(self, tmp_path,
                                                             capsys):
        root = _fresh_project(tmp_path)
        for action, extra in (
            ("resume", ("--session", "sesX")),
            ("disable", ("--expected-revision", "0", "--session", "sesX")),
            ("edit", ("--policy", json.dumps(_POLICY),
                      "--expected-revision", "0", "--stage", "1",
                      "--session", "sesX")),
        ):
            rc = self._run(root, action, "--json", *extra)
            assert rc == 1, action
            err = json.loads(capsys.readouterr().out)
            assert err["details"]["no_ledger"] is True, action
            assert err["details"]["session_id"] == "sesX", action
            assert _billing_files(root) == []
        # only save may create a ledger
        rc = self._run(root, "save", "--policy", json.dumps(_POLICY),
                       "--json", "--yes", "--session", "sesX")
        assert rc == 0
        assert _billing_files(root) == ["sesX.json"]


# ------------------------------------------------------------ SDK wiring

class TestF08SdkSessionParam:
    def test_python_sdk_auth_params_carry_session_id(self):
        from pedacito.sdk.client import _cutover_auth_params
        params = _cutover_auth_params(session_id="ses_abc",
                                      actor="owner-cli")
        assert params["session_id"] == "ses_abc"
        assert params["actor"] == "owner-cli"
        assert "delegated" not in params
        # omitted session keeps the legacy surface
        assert "session_id" not in _cutover_auth_params()

    def test_python_sdk_sync_methods_accept_session_id(self):
        # The sync client must build wire params that carry session_id;
        # end-to-end RPC conformance is covered by tests/test_wp9621_machine.
        from pedacito.sdk import client as sdk_client
        sent: dict = {}
        client = sdk_client.PedacitoClient.__new__(sdk_client.PedacitoClient)

        def _fake_request(method, params=None):
            sent["method"] = method
            sent["params"] = params
            return {"ok": True, "result": {"no_chain_enabled": True}}, {}

        client._request = _fake_request
        client.cutover_status(session_id="ses_sdk")
        assert sent["method"] == "cutover_status"
        assert sent["params"]["session_id"] == "ses_sdk"
        client.cutover_save({"schema": sc.POLICY_SCHEMA},
                            expected_revision=0, session_id="ses_sdk")
        assert sent["params"]["session_id"] == "ses_sdk"
        assert sent["params"]["expected_revision"] == 0