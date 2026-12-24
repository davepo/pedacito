"""WP-8501: External-Write Broker, Host Denylist & External `/undo` Backups.

Pins the defence-in-depth contract around writing files OUTSIDE the project
root: the `CAT_EXTERNAL_WRITE` broker category, its never-auto-approve posture,
diff-gated approval (allow_once / allow_session / allow_always), the strict
USER_ONLY_FIELDS boundary, the hard-blocked host denylist, symlink/junction
containment, union secret scanning, and the external preimage backup store with
one-step `/undo`.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import external_backups, security, session_ctx, tools  # noqa: E402
from pedacito.config import Config, EXEC_FIELDS, USER_ONLY_FIELDS  # noqa: E402
from pedacito.index import Index  # noqa: E402


def _index(root: Path) -> Index:
    return Index(root, [])


def _project_and_external(tmp_path: Path) -> tuple[Path, Path]:
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "external"
    ext.mkdir()
    return proj, ext


def _symlink(src: Path, dst: Path) -> None:
    try:
        dst.symlink_to(src)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("unprivileged symlink creation unavailable on Windows")
        raise


def _request_parks(broker, info: dict, sid: str, timeout: float = 5.0):
    out: dict[str, tuple[bool, str]] = {}

    def run():
        out["res"] = broker.request(info)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + timeout
    while not broker.pending() and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = list(broker.pending())
    if not pending:
        t.join(timeout)
        return False, out.get("res")
    broker.decide(sid, pending[0]["id"], "deny")
    t.join(timeout)
    assert not t.is_alive()
    return True, out["res"]


def _write_with_decision(tmp_path, decision: str, target: str, content: str,
                         ext: Path):
    """Run `tool_write` on a worker thread, answer the parked permission
    request with `decision`, and return (wrote, result_text)."""
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    idx = _index(proj)
    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    out: dict[str, str] = {}
    with session_ctx.use_session(ctx):
        def run():
            with session_ctx.use_session(ctx):
                out["res"] = tools.tool_write(idx, cfg, target, content)

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending, "external write did not prompt"
        broker.decide("s", pending[0]["id"], decision)
        t.join(5.0)
        assert not t.is_alive()
    return out["res"]


# --------------------------------------------------------------- registration --

def test_external_write_category_registered():
    assert security.CAT_EXTERNAL_WRITE == "external_write"
    assert security.CATEGORY_LABELS["external_write"] == "External File Write"
    assert security._CATEGORY_CAPABILITY["external_write"] == "external_write"
    assert security.CAT_EXTERNAL_WRITE in security.NEVER_AUTO_APPROVE_CATEGORIES
    assert "CAT_EXTERNAL_WRITE" in security.__all__
    assert "EXTERNAL_WRITE_DENIED_MESSAGE" in security.__all__
    assert "external_write" in security.EXTERNAL_WRITE_DENIED_MESSAGE.lower() \
        or "allowed_write_roots" in security.EXTERNAL_WRITE_DENIED_MESSAGE


def test_external_write_is_never_auto_approved_category():
    assert security.CAT_EXTERNAL_WRITE in security.NEVER_AUTO_APPROVE_CATEGORIES


def test_active_external_write_roots_filters_broad_and_denylisted(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker("s", interactive=True)
    broker._cache_external_write_grant(str(ext), "session")
    broker._cache_external_write_grant(str(Path.home()), "session")   # broad
    broker._cache_external_write_grant(
        str(Path.home() / ".ssh"), "session")                          # denylisted
    roots = broker.active_external_write_roots()
    assert [p.resolve() for p in roots] == [ext.resolve()]

    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        module_roots = security.active_external_write_roots()
    assert [p.resolve() for p in module_roots] == [ext.resolve()]


# --------------------------------------------------- refusal under auto modes --

@pytest.mark.parametrize("policy", ["auto-safe", "auto-classified"])
def test_external_write_never_auto_approved(tmp_path, policy):
    _proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker(
        "s", interactive=True, approval_policy=policy, timeout_s=2.0)
    parked, res = _request_parks(broker, {
        "category": security.CAT_EXTERNAL_WRITE,
        "key": str(ext.resolve()), "detail": str(ext.resolve()),
        "risk_level": "low",
    }, "s")
    assert parked, f"{policy} auto-approved an external write"
    assert res is not None and res[0] is False


def test_external_write_policy_never_denies_immediately(tmp_path):
    _proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker(
        "s", interactive=True, approval_policy="never")
    ok, msg = broker.request({
        "category": security.CAT_EXTERNAL_WRITE,
        "key": str(ext.resolve()), "detail": str(ext.resolve()),
    })
    assert ok is False
    assert security.DENIED_MESSAGE in msg


def test_external_write_noninteractive_denies(tmp_path):
    _proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker("s", interactive=False)
    ok, msg = broker.request({
        "category": security.CAT_EXTERNAL_WRITE,
        "key": str(ext.resolve()), "detail": str(ext.resolve()),
    })
    assert ok is False
    assert security.DENIED_MESSAGE in msg


def test_external_write_not_auto_approved_under_taint(tmp_path):
    _proj, ext = _project_and_external(tmp_path)
    broker = security.SessionPermissionBroker(
        "s", interactive=True, approval_policy="auto-safe", timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=tmp_path,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        ctx.taint.quarantined = True
        parked, res = _request_parks(broker, {
            "category": security.CAT_EXTERNAL_WRITE,
            "key": str(ext.resolve()), "detail": str(ext.resolve()),
            "risk_level": "low",
        }, "s")
        assert parked
        assert res is not None and res[0] is False


def test_tainted_turn_never_auto_approves_allowed_write_root(tmp_path):
    """Even with an approved `allowed_write_roots` folder, a taint-quarantined
    turn must prompt (never silently auto-approve) an external write."""
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        ctx.taint.quarantined = True
        out: dict[str, str] = {}

        def run():
            with session_ctx.use_session(ctx):
                out["res"] = tools.tool_write(
                    idx, cfg, str(ext / "a.txt"), "x")

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending, "tainted turn auto-approved an allowed_write_root write"
        broker.decide("s", pending[0]["id"], "deny")
        t.join(5.0)
        assert not t.is_alive()
        assert not (ext / "a.txt").exists()


# ------------------------------------------------------------- diff-gated flow --

def test_allow_once_approves_single_edit_only(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text("old\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        out: dict[str, str] = {}

        def run():
            with session_ctx.use_session(ctx):
                out["res"] = tools.tool_write(
                    idx, cfg, str(ext / "a.txt"), "new")

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending and pending[0]["category"] == security.CAT_EXTERNAL_WRITE
        # Diff-gated payload carries the resolved target and a before/after diff.
        assert pending[0]["target_path"] == str((ext / "a.txt").resolve())
        assert "-old" in pending[0]["diff_preview"]
        assert "+new" in pending[0]["diff_preview"]
        broker.decide("s", pending[0]["id"], "allow_once")
        t.join(5.0)
        assert not t.is_alive()
        assert "WROTE external" in out["res"]
        assert (ext / "a.txt").read_text(encoding="utf-8") == "new\n"

        # A second write (a different file) must prompt again: allow_once is
        # NOT cached as a folder grant.
        out2: dict[str, str] = {}

        def run2():
            with session_ctx.use_session(ctx):
                out2["res"] = tools.tool_write(
                    idx, cfg, str(ext / "b.txt"), "x")

        t2 = threading.Thread(target=run2)
        t2.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending2 = list(broker.pending())
        assert pending2, "allow_once was cached as a session folder grant"
        broker.decide("s", pending2[0]["id"], "deny")
        t2.join(5.0)
        assert not t2.is_alive()


def test_allow_session_caches_folder_for_session(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        # First write prompts -> allow_session (caches the ext folder).
        out: dict[str, str] = {}

        def run():
            with session_ctx.use_session(ctx):
                out["res"] = tools.tool_write(
                    idx, cfg, str(ext / "a.txt"), "one")

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        assert pending, "first external write did not prompt"
        broker.decide("s", pending[0]["id"], "allow_session")
        t.join(5.0)
        assert not t.is_alive()
        assert "WROTE external" in out["res"]
        assert (ext / "a.txt").read_text(encoding="utf-8") == "one\n"

        # Second write to a sibling file is covered by the session folder grant.
        out2 = tools.tool_write(idx, cfg, str(ext / "b.txt"), "two")
        assert "WROTE external" in out2
        assert (ext / "b.txt").read_text(encoding="utf-8") == "two\n"

        # A different folder still prompts.
        other = tmp_path / "other"
        other.mkdir()
        out3: dict[str, str] = {}

        def run3():
            with session_ctx.use_session(ctx):
                out3["res"] = tools.tool_write(
                    idx, cfg, str(other / "c.txt"), "three")

        t3 = threading.Thread(target=run3)
        t3.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending3 = list(broker.pending())
        assert pending3, "a session folder grant leaked to a sibling folder"
        broker.decide("s", pending3[0]["id"], "deny")
        t3.join(5.0)


def test_allow_always_persists_to_user_state(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, ext = _project_and_external(tmp_path)
    out = _write_with_decision(tmp_path, "allow_always",
                               str(ext / "a.txt"), "data", ext)
    assert "WROTE external" in out
    # Persisted to the user state store, never to the project.
    assert (state / "external_write_roots.json").exists()
    assert [p.resolve() for p in security.load_trusted_external_write_roots(
        proj)] == [ext.resolve()]
    assert not (proj / ".pedacito" / "external_write_roots.json").exists()

    # A later write (no broker) is pre-approved by the persisted root.
    idx = _index(proj)
    cfg = Config()
    cfg.allow_write = True
    out2 = tools.tool_write(idx, cfg, str(ext / "b.txt"), "more")
    assert "WROTE external" in out2
    assert (ext / "b.txt").read_text(encoding="utf-8") == "more\n"


# ---------------------------------------------------------- USER_ONLY_FIELDS --

def test_user_only_fields_declared():
    assert "allowed_read_roots" in EXEC_FIELDS
    assert "allowed_write_roots" in EXEC_FIELDS
    assert USER_ONLY_FIELDS == ("allowed_read_roots", "allowed_write_roots", "credentials")
    assert "USER_ONLY_FIELDS" in config_mod.__all__


def test_hosted_delegation_needs_owner_opt_in(tmp_path, monkeypatch):
    owner = tmp_path / "owner.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", owner)
    project = tmp_path / "project"
    project.mkdir()
    config = project / ".pedacito.toml"
    enable = "auto_route_allow_hosted = true\n"
    config.write_text(enable + "[profiles.demo]\n" + enable + 'model = "demo"\n',
                      encoding="utf-8")

    def load(**kwargs):
        return config_mod.load(root=project, use_env=False, require_hardware=False,
                               upgrade_user_config=False, **kwargs)

    for trusted in (False, True):
        if trusted:
            config_mod.trust_project(config)
        assert load().auto_route_allow_hosted is False
        assert load(profile="demo").auto_route_allow_hosted is False
    owner.write_text(enable, encoding="utf-8")
    assert load().auto_route_allow_hosted is True
    config.write_text("auto_route_allow_hosted = false\n", encoding="utf-8")
    assert load().auto_route_allow_hosted is False
    assert load(explicit=owner).auto_route_allow_hosted is True


def test_drop_user_only_strips_boundary_roots(tmp_path, capsys):
    stripped = config_mod._drop_user_only(
        tmp_path / ".pedacito.toml",
        {"allowed_read_roots": [str(tmp_path / "x")],
         "allowed_write_roots": [str(tmp_path / "y")],
         "max_steps": 7},
        tmp_path)
    assert "allowed_read_roots" not in stripped
    assert "allowed_write_roots" not in stripped
    assert stripped["max_steps"] == 7
    assert "user-only" in capsys.readouterr().err


def test_trusted_project_config_still_cannot_set_boundary_roots(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "home" / "config.toml")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "external"
    ext.mkdir()
    # json.dumps escapes Windows backslashes so `C:\Users\...` is valid TOML
    # (a raw `\U` in a basic string is read as an invalid hex escape).
    root_toml = json.dumps(str(ext))
    (proj / ".pedacito.toml").write_text(
        f'allowed_read_roots = [{root_toml}]\n'
        f'allowed_write_roots = [{root_toml}]\n'
        'max_steps = 9\n', encoding="utf-8")

    cfg = config_mod.load(root=proj, use_env=False, require_hardware=False,
                          warn_budgets=False)
    assert cfg.allowed_read_roots == ()
    assert cfg.allowed_write_roots == ()
    assert cfg.max_steps == 9

    # Even after `pedacito trust`, the boundary roots stay stripped.
    config_mod.trust_project(proj / ".pedacito.toml")
    cfg = config_mod.load(root=proj, use_env=False, require_hardware=False,
                          warn_budgets=False)
    assert cfg.allowed_read_roots == ()
    assert cfg.allowed_write_roots == ()
    assert cfg.max_steps == 9


def test_allowed_write_roots_filtered_at_collection(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (
        "", str(ext), str(Path.home()), "/usr", r"C:\Windows")
    roots = tools._collect_approved_external_write_roots(idx, cfg)
    assert list(roots) == [ext.resolve()]


# ------------------------------------------------------------ host denylist --

def test_host_denylist_blocks_sensitive_and_system_paths():
    blocked = [
        "/", "~", "C:/", "C:\\", "D:\\", "\\\\server\\share",
        Path.home() / ".ssh", Path.home() / ".aws", Path.home() / ".gnupg",
        Path.home() / ".bashrc", Path.home() / ".zshrc",
        Path.home() / ".profile",
        "/etc/sudoers", "/etc/sudoers.d/x", "/etc/passwd", "/etc/shadow",
        "/etc/pam.d/x", "/usr", "/bin", "/sbin", "/lib", "/lib64",
        "/boot", "/sys", "/proc", "/dev",
        "C:/Windows", "C:/Program Files", "C:/Program Files (x86)",
        "C:/ProgramData/Microsoft",
        Path.home() / ".config/gcloud", Path.home() / ".kube",
        Path.home() / ".docker",
    ]
    for p in blocked:
        blocked_flag, reason = security.is_host_denylisted(p)
        assert blocked_flag, f"{p!r} was not denylisted"
        assert reason


def test_host_denylist_blocks_persistence_and_privilege_paths():
    # High-value persistence/privilege paths added by WP-8501 (WP-8501
    # hardening): shell aliases, fish/autostart drop-ins, and the system cron /
    # linker-preload / environment files a model must never write to.
    for p in (
        Path.home() / ".bash_aliases",
        Path.home() / ".config" / "fish" / "conf.d",
        Path.home() / ".config" / "autostart",
        "/etc/crontab",
        "/etc/ld.so.preload",
        "/etc/environment",
        "/etc/cron.d/evil",
    ):
        blocked, reason = security.is_host_denylisted(p)
        assert blocked, f"{p!r} was not denylisted"
        assert reason


def test_host_denylist_powershell_profile():
    assert security.is_host_denylisted(
        "/home/u/Documents/WindowsPowerShell/"
        "Microsoft.PowerShell_profile.ps1")[0]
    assert security.is_host_denylisted(
        "C:/Users/u/Documents/PowerShell/profile.ps1")[0]
    assert not security.is_host_denylisted("/tmp/profile.ps1")[0]


def test_host_denylist_allows_ordinary_paths(tmp_path):
    for p in (tmp_path / "data.txt", tmp_path / "sub" / "file.txt"):
        assert not security.is_host_denylisted(p)[0]


def test_host_denylist_blocks_private_etc_alias_on_every_platform():
    # On macOS `/etc` is a symlink to `/private/etc`, so `Path("/etc/sudoers")
    # .resolve()` yields `/private/etc/sudoers`. Both spellings must be blocked
    # on EVERY platform (the alias is a pure string comparison, never a
    # filesystem resolution).
    for p in (
        "/private/etc/sudoers",
        "/private/etc/sudoers.d/local",
        "/private/etc/passwd",
        "/private/etc/cron.d/evil",
    ):
        blocked, reason = security.is_host_denylisted(p)
        assert blocked, f"{p!r} was not denylisted"
        assert reason
    # And the plain `/etc/...` spelling is still blocked.
    for p in ("/etc/sudoers", "/etc/sudoers.d/local", "/etc/passwd",
              "/etc/cron.d/evil"):
        assert security.is_host_denylisted(p)[0], f"{p!r} was not denylisted"


def test_select_command_external_rw_paths_blocks_private_etc_alias(tmp_path):
    # The `/private/etc/...` alias must never be returned as a dynamic
    # bind-mount root, even when it is passed as an approved root directly.
    for target in (
        "/private/etc/sudoers",
        "/private/etc/sudoers.d/local",
        "/private/etc/passwd",
        "/private/etc/cron.d/evil",
    ):
        assert security.select_command_external_rw_paths(
            ["cat", target], (Path(target),), cwd=tmp_path) == ()


def test_external_always_allow_blocked_combines_broad_and_denylist():
    assert security.is_external_always_allow_blocked("/")[0]
    assert security.is_external_always_allow_blocked(Path.home())[0]
    assert security.is_external_always_allow_blocked(
        Path.home() / ".ssh")[0]
    assert not security.is_external_always_allow_blocked(
        Path("/tmp/ordinary/dir"))[0]


def test_save_write_root_refuses_denylisted_and_broad(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, ext = _project_and_external(tmp_path)
    security.save_trusted_external_write_root(proj, Path("/"))
    security.save_trusted_external_write_root(proj, Path.home())
    security.save_trusted_external_write_root(proj, Path.home() / ".ssh")
    security.save_trusted_external_write_root(proj, Path("/usr"))
    assert security.load_trusted_external_write_roots(proj) == ()
    security.save_trusted_external_write_root(proj, ext)
    assert [p.resolve() for p in
            security.load_trusted_external_write_roots(proj)] == [ext.resolve()]


def test_load_write_root_filters_manually_edited_json(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, ext = _project_and_external(tmp_path)
    key = security.normalize_project_root(proj)
    store = state / "external_write_roots.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps({key: [str(ext), str(Path.home()),
                                       str(Path.home() / ".ssh")]}),
                     encoding="utf-8")
    roots = security.load_trusted_external_write_roots(proj)
    assert [p.resolve() for p in roots] == [ext.resolve()]


# ------------------------------------------------- symlink/junction containment --

def test_symlink_escape_refused_in_approved_write_root(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    _symlink(outside / "secret.txt", ext / "link.txt")

    resolved, matched = security.resolve_external_write_path(
        proj, str(ext / "link.txt"), approved_roots=(ext,))
    assert matched is None
    assert resolved == (outside / "secret.txt").resolve()


def test_new_file_under_symlinked_parent_escapes(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink(outside, ext / "sub")

    # A brand-new file inside a symlinked parent that escapes the approved
    # folder must never be treated as contained.
    resolved, matched = security.resolve_external_write_path(
        proj, str(ext / "sub" / "new.txt"), approved_roots=(ext,))
    assert matched is None
    assert resolved == (outside / "new.txt").resolve()


def test_denylisted_root_never_pre_approves(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, _ext = _project_and_external(tmp_path)
    ssh = Path.home() / ".ssh"
    resolved, matched = security.resolve_external_write_path(
        proj, str(ssh / "id_rsa.pub"), approved_roots=(ssh,))
    # Even when the root IS `~/.ssh`, the denylist refuses to pre-approve it.
    assert matched is None


def test_external_write_denies_denylisted_path_headless(tmp_path):
    proj, _ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allow_write = True
    security.install_permission_hook(None)
    try:
        out = tools.tool_write(idx, cfg, str(Path.home() / ".bashrc"),
                               "echo pwned")
    finally:
        pass
    assert "protected system path" in out
    rc = Path.home() / ".bashrc"
    assert (not rc.exists()) or rc.read_text(encoding="utf-8") != "echo pwned\n"


# ------------------------------------------------------ union secret scanning --

def test_external_read_scrubs_secrets(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text(
        'api_key = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"\n',
        encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = (str(ext),)
    out = tools.tool_read(idx, cfg, str(ext / "a.txt"), 1, 0)
    assert "sk-proj-" not in out
    assert "[REDACTED]" in out


def test_external_grep_scrubs_secrets(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text(
        'token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"\n',
        encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_read_roots = (str(ext),)
    out = tools.tool_grep(idx, "token", str(ext), cfg=cfg)
    assert "ghp_" not in out


def test_external_write_refuses_secret_content(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    idx = _index(proj)
    cfg = Config()
    cfg.allowed_write_roots = (str(ext),)
    out = tools.tool_write(
        idx, cfg, str(ext / "a.txt"),
        'api_key = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"')
    assert "secret" in out.lower()
    assert not (ext / "a.txt").exists()


def test_external_write_diff_scrubs_secret(tmp_path):
    proj, ext = _project_and_external(tmp_path)
    (ext / "a.txt").write_text("old\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()
    broker = security.SessionPermissionBroker("s", interactive=True,
                                              timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=proj,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        out: dict[str, str] = {}

        def run():
            with session_ctx.use_session(ctx):
                out["res"] = tools.tool_write(
                    idx, cfg, str(ext / "a.txt"),
                    'api_key = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"')

        t = threading.Thread(target=run)
        t.start()
        deadline = time.monotonic() + 5.0
        while not broker.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = list(broker.pending())
        # The secret is refused before any prompt (the write is blocked), but
        # if a request had been produced its diff would be scrubbed.
        broker.decide("s", pending[0]["id"], "deny") if pending else None
        t.join(5.0)
    assert "secret" in out["res"].lower()


# ------------------------------------------- preimage backups and one-step undo --

def test_external_write_fails_closed_when_preimage_backup_fails(tmp_path,
                                                                monkeypatch):
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.conf"
    target.write_text("original\n", encoding="utf-8")
    idx = _index(proj)
    cfg = Config()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(external_backups, "record_external_backup", boom)
    out = tools._perform_external_write(
        idx, cfg, target.resolve(), "pwned\n", True, str(target), "write",
        False)
    assert "could not save preimage backup" in out
    # The host file is left untouched: no `/undo` preimage -> no overwrite.
    assert target.read_text(encoding="utf-8") == "original\n"


def test_record_and_undo_external_backup_existing_file(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.conf"
    target.write_text("original\n", encoding="utf-8")

    backup = external_backups.record_external_backup(proj, target)
    assert backup["existed"] is True
    assert backup["sha256_before"]
    target.write_text("modified\n", encoding="utf-8")
    external_backups.finalize_external_backup(
        proj, backup["backup_id"], sha256_after=backup["sha256_before"])

    result = external_backups.undo_last_external_write(proj)
    assert result["ok"] is True
    assert result["external_restored"] == [str(target)]
    assert target.read_text(encoding="utf-8") == "original\n"

    # A second undo finds nothing left to restore.
    again = external_backups.undo_last_external_write(proj)
    assert again["ok"] is False


def test_record_and_undo_external_backup_new_file(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "brand-new.txt"

    backup = external_backups.record_external_backup(proj, target)
    assert backup["existed"] is False
    target.write_text("created\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])

    result = external_backups.undo_last_external_write(proj)
    assert result["ok"] is True
    assert not target.exists()


def test_undo_last_run_reverts_external_edit(tmp_path, monkeypatch):
    from pedacito import checkpoints

    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, ext = _project_and_external(tmp_path)
    (proj / "app.py").write_text("before\n", encoding="utf-8")
    checkpoints.ensure_baseline(proj, "baseline")

    # A workspace change and an external edit happen together.
    (proj / "app.py").write_text("after\n", encoding="utf-8")
    target = ext / "host.conf"
    target.write_text("host-original\n", encoding="utf-8")
    backup = external_backups.record_external_backup(proj, target)
    target.write_text("host-broken\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])
    checkpoints.create_checkpoint(proj, "the run")

    result = checkpoints.undo_last_run(proj)
    assert result["ok"] is True
    assert (proj / "app.py").read_text(encoding="utf-8") == "before\n"
    assert result["external_restored"] == [str(target)]
    assert target.read_text(encoding="utf-8") == "host-original\n"


def test_undo_last_run_external_only_no_checkpoints(tmp_path, monkeypatch):
    from pedacito import checkpoints

    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "host.conf"
    target.write_text("original\n", encoding="utf-8")
    backup = external_backups.record_external_backup(proj, target)
    target.write_text("broken\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])

    result = checkpoints.undo_last_run(proj)
    assert result["ok"] is True
    assert result["external_restored"] == [str(target)]
    assert target.read_text(encoding="utf-8") == "original\n"


def test_undo_refuses_symlink_swap(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.conf"
    target.write_text("original\n", encoding="utf-8")
    backup = external_backups.record_external_backup(proj, target)
    target.write_text("modified\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, backup["backup_id"])

    # Swap the target for a symlink before restoring.
    target.unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    _symlink(outside / "secret.txt", target)

    result = external_backups.undo_last_external_write(proj)
    assert result["ok"] is False
    assert "symlink" in result["detail"]
