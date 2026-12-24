"""WP-9316 (Slice 16A): Control & steering APIs.

Covers the serialized, idempotent control-command plane added to
``pedacito.steering`` and its wiring into the campaign journal, the daemon
session control surface and the GUI jobs/control API.

The contract under test:

* idempotent commands are serialised against root/attempt/revision and answered
  with one of ``accepted`` / ``pending_boundary`` / ``applied`` / ``rejected`` /
  ``superseded``;
* ``steer`` takes effect at the next safe step, ``queue_next`` never mutates an
  in-flight turn, ``pause`` finishes or safely aborts the current atomic
  operation, ``resume`` revalidates authority/revision/deadline/budget, and
  ``cancel`` fences late workers and prevents queued work from starting;
* drafts are preserved separately from executable requests;
* duplicate acknowledgments, out-of-order clients, disconnects, Stop during
  inference/commit, stale resume and cancellation with queued work all behave.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign_journal as cjournal  # noqa: E402
from pedacito import daemon, steering  # noqa: E402
from pedacito.steering import (  # noqa: E402
    ControlCommand,
    ControlPlane,
    ControlResult,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _cmd(kind, command_id="", **kw):
    return ControlCommand(kind=kind, command_id=command_id, **kw)


def _plane(**kw):
    kw.setdefault("root_task_id", "root-x")
    kw.setdefault("attempt_id", 1)
    kw.setdefault("revision", 1)
    return ControlPlane(**kw)


def _wait_until(pred, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


# --------------------------------------------------------------------------- #
# 1. result vocabulary and per-kind semantics
# --------------------------------------------------------------------------- #

def test_result_vocabulary_is_closed():
    assert steering.CONTROL_RESULTS == (
        "accepted", "pending_boundary", "applied", "rejected", "superseded")
    assert steering.CONTROL_COMMAND_KINDS == (
        "steer", "queue_next", "pause", "resume", "cancel")
    # an unknown status coerces to rejected
    assert ControlResult("bogus", "c1").status == "rejected"


def test_unknown_kind_is_rejected():
    plane = _plane()
    res = plane.submit(_cmd("teleport", command_id="c1"))
    assert res.status == "rejected"
    assert "unknown command kind" in res.detail


def test_steer_at_safe_step_is_applied_and_delivered():
    plane = _plane()
    # default plane is idle and at a safe step
    res = plane.submit(_cmd("steer", "s1", payload={"note": "look at sync.py"}))
    assert res.status == "applied"
    assert res.applied_at is not None
    assert plane.take_steering() == ["look at sync.py"]
    # the outbox drains once
    assert plane.take_steering() == []


def test_steer_in_flight_waits_for_next_safe_step():
    plane = _plane()
    plane.begin_atomic()
    res = plane.submit(_cmd("steer", "s1", payload={"note": "redirect"}))
    assert res.status == "pending_boundary"
    assert plane.take_steering() == []          # not delivered yet
    plane.notify_safe_step()                     # a step boundary lands
    assert res.status == "pending_boundary"      # the stored result is stable
    assert plane.result("s1").status == "applied"  # ... but it has now applied
    assert plane.take_steering() == ["redirect"]


def test_queue_next_never_mutates_the_in_flight_turn():
    plane = _plane()
    in_flight_turn = ["step-1", "step-2"]        # the running turn, owned by us
    plane.begin_atomic()
    res = plane.submit(_cmd("queue_next", "q1", payload={"text": "next task"}))
    assert res.status == "accepted"
    # the in-flight turn is untouched ...
    assert in_flight_turn == ["step-1", "step-2"]
    # ... and the queued item waits in the plane's own buffer
    assert plane.take_next_queued()[0]["text"] == "next task"
    plane.end_atomic()
    # still no mutation of the (now settled) turn
    assert in_flight_turn == ["step-1", "step-2"]


def test_queue_next_when_idle_is_applied():
    plane = _plane()
    res = plane.submit(_cmd("queue_next", "q1", payload={"text": "t"}))
    assert res.status == "applied"
    assert plane.take_next_queued()[0]["text"] == "t"


def test_pause_when_idle_is_applied():
    plane = _plane()
    res = plane.submit(_cmd("pause", "p1"))
    assert res.status == "applied"
    assert plane.paused is True


def test_pause_during_atomic_operation_is_pending_boundary():
    plane = _plane()
    plane.begin_atomic()                          # an edit/commit is running
    res = plane.submit(_cmd("pause", "p1"))
    assert res.status == "pending_boundary"
    assert plane.paused is False                  # not yet
    plane.end_atomic()                            # the atomic op settles
    assert plane.paused is True                   # ... now the pause lands
    assert plane.result("p1").status == "applied"


def test_resume_requires_paused_state():
    plane = _plane()
    res = plane.submit(_cmd("resume", "r1"))
    assert res.status == "rejected"
    assert "not paused" in res.detail


def test_resume_revalidates_authority():
    plane = _plane(authority=lambda: False)
    plane.submit(_cmd("pause", "p1"))
    res = plane.submit(_cmd("resume", "r1"))
    assert res.status == "rejected"
    assert "authority" in res.detail


def test_resume_revalidates_budget():
    plane = _plane(budget_ok=lambda: False)
    plane.submit(_cmd("pause", "p1"))
    res = plane.submit(_cmd("resume", "r1"))
    assert res.status == "rejected"
    assert "budget" in res.detail


def test_resume_revalidates_deadline():
    plane = _plane(deadline=1.0, clock=lambda: 100.0)  # deadline long past
    plane.submit(_cmd("pause", "p1"))
    res = plane.submit(_cmd("resume", "r1"))
    assert res.status == "rejected"
    assert "deadline" in res.detail


def test_resume_revalidates_revision():
    plane = _plane(revision=5)
    plane.submit(_cmd("pause", "p1", revision=5))
    # the workspace moved on before the resume arrived
    plane.set_identity(revision=7)
    res = plane.submit(_cmd("resume", "r1", revision=5))
    assert res.status == "rejected"
    assert "stale revision" in res.detail


def test_resume_when_valid_is_applied():
    plane = _plane(revision=5, authority=lambda: True, budget_ok=lambda: True)
    plane.submit(_cmd("pause", "p1", revision=5))
    res = plane.submit(_cmd("resume", "r1", revision=5))
    assert res.status == "applied"
    assert plane.paused is False


def test_cancel_is_applied_and_fences():
    plane = _plane()
    res = plane.submit(_cmd("cancel", "c1"))
    assert res.status == "applied"
    assert plane.fenced is True
    assert plane.cancelled is True


def test_all_five_results_are_reachable():
    # applied: steer at a safe step
    p = _plane()
    assert p.submit(_cmd("steer", "a", payload={"note": "n"})).status == "applied"
    # pending_boundary: steer in flight
    p.begin_atomic()
    assert p.submit(_cmd("steer", "b", payload={"note": "n"})).status == \
        "pending_boundary"
    # accepted: queue_next in flight
    assert p.submit(_cmd("queue_next", "c", payload={"text": "t"})).status == \
        "accepted"
    p.end_atomic()
    # rejected: resume when not paused
    assert p.submit(_cmd("resume", "d")).status == "rejected"
    # superseded: a stale steer after the identity moved on
    p.set_identity(attempt_id=2)
    assert p.submit(_cmd("steer", "e", attempt_id=1,
                         payload={"note": "n"})).status == "superseded"


# --------------------------------------------------------------------------- #
# 2. idempotency, ordering, drafts
# --------------------------------------------------------------------------- #

def test_duplicate_ack_returns_stored_result_without_reapplying():
    plane = _plane()
    first = plane.submit(_cmd("steer", "s1", payload={"note": "hello"}))
    assert first.status == "applied"
    # a retry with the same command_id + payload is a duplicate ack
    again = plane.submit(_cmd("steer", "s1", payload={"note": "hello"}))
    assert again.status == "applied"
    assert again.command_id == "s1"
    # the note was delivered exactly once
    assert plane.take_steering() == ["hello"]
    assert plane.take_steering() == []
    # only one command is recorded
    assert [c["command_id"] for c in plane.snapshot()["commands"]] == ["s1"]


def test_idempotency_key_reuse_with_different_payload_is_rejected():
    plane = _plane()
    plane.submit(_cmd("steer", "s1", payload={"note": "first"}))
    clash = plane.submit(_cmd("steer", "s1", payload={"note": "second"}))
    assert clash.status == "rejected"
    assert "reused" in clash.detail
    # the original command's result is untouched
    assert plane.result("s1").status == "applied"


def test_out_of_order_client_is_superseded():
    plane = _plane(revision=10)
    # a client that lagged behind submits a steer for an older revision
    res = plane.submit(_cmd("steer", "s1", revision=4, payload={"note": "old"}))
    assert res.status == "superseded"
    # cancel is unconditional even against a stale identity
    res2 = plane.submit(_cmd("cancel", "c1", revision=1))
    assert res2.status == "applied"


def test_stale_attempt_is_superseded():
    plane = _plane(attempt_id=3)
    res = plane.submit(_cmd("pause", "p1", attempt_id=1))
    assert res.status == "superseded"


def test_newer_steer_supersedes_pending_steer():
    plane = _plane()
    plane.begin_atomic()
    old = plane.submit(_cmd("steer", "s1", payload={"note": "old"}))
    assert old.status == "pending_boundary"
    new = plane.submit(_cmd("steer", "s2", payload={"note": "new"}))
    assert new.status == "pending_boundary"
    # the older pending steer is now superseded
    assert plane.result("s1").status == "superseded"
    assert plane.result("s1").superseded_by == "s2"
    plane.end_atomic()
    # only the newest steer is delivered
    assert plane.take_steering() == ["new"]


def test_rejected_resume_does_not_destroy_pending_pause():
    """G1/F5: a resume that is rejected must leave a pending pause intact."""
    plane = _plane()
    plane.begin_atomic()
    plane.submit(_cmd("pause", "p1"))             # pending (atomic in flight)
    assert plane.result("p1").status == "pending_boundary"
    # the plane is not paused yet, so a resume has nothing to resume and is
    # rejected ...
    res = plane.submit(_cmd("resume", "r1"))
    assert res.status == "rejected"
    # ... and the rejection must NOT destroy the pending_boundary pause
    assert plane.result("p1").status == "pending_boundary"
    plane.end_atomic()
    assert plane.paused is True                   # the pause still lands
    assert plane.result("p1").status == "applied"


def test_accepted_resume_supersedes_pending_pause():
    """G1/F5: only an accepted resume replaces a pending pause."""
    plane = _plane()
    plane.submit(_cmd("pause", "p1"))             # applied: paused
    assert plane.paused is True
    plane.begin_atomic()
    pending = plane.submit(_cmd("pause", "p2"))   # pending (atomic in flight)
    assert pending.status == "pending_boundary"
    res = plane.submit(_cmd("resume", "r1"))      # valid: accepted
    assert res.status == "applied"
    assert plane.paused is False
    # the accepted resume supersedes the pending pause ...
    assert plane.result("p2").status == "superseded"
    assert plane.result("p2").superseded_by == "r1"
    plane.end_atomic()
    # ... so the settled boundary does not re-pause the run
    assert plane.paused is False


def test_drafts_are_preserved_separately():
    plane = _plane()
    draft = plane.save_draft(_cmd("steer", "d1", payload={"note": "later"}))
    assert draft.status == "accepted"
    assert "draft" in draft.detail
    # a draft is NOT in the executable log and never applied on its own
    assert plane.result("d1") is None
    assert [c["command_id"] for c in plane.snapshot()["commands"]] == []
    assert [d["command_id"] for d in plane.list_drafts()] == ["d1"]
    # promoting runs it
    res = plane.promote("d1")
    assert res.status == "applied"
    assert plane.take_steering() == ["later"]
    assert plane.list_drafts() == []


def test_submit_with_draft_flag_routes_to_draft_store():
    plane = _plane()
    res = plane.submit(_cmd("cancel", "c1", draft=True))
    assert res.status == "accepted"
    assert "draft" in res.detail
    # the run is NOT fenced by a draft
    assert plane.fenced is False
    assert plane.list_drafts()[0]["command_id"] == "c1"


def test_discard_draft():
    plane = _plane()
    plane.save_draft(_cmd("pause", "d1"))
    assert plane.discard_draft("d1") is True
    assert plane.discard_draft("d1") is False
    assert plane.promote("d1").status == "rejected"


# --------------------------------------------------------------------------- #
# 3. requirement-5 scenarios
# --------------------------------------------------------------------------- #

def test_duplicate_acknowledgments():
    """Two clients send the same command_id: one effect, one stable answer."""
    applied = []
    plane = _plane(on_apply=lambda cmd: applied.append(cmd.command_id))
    r1 = plane.submit(_cmd("cancel", "shared-id"))
    r2 = plane.submit(_cmd("cancel", "shared-id"))
    assert r1.status == r2.status == "applied"
    assert applied.count("shared-id") == 1        # applied once, acked twice


def test_out_of_order_clients():
    """A lagging client's command is superseded, a current one lands."""
    plane = _plane(revision=8)
    lagging = plane.submit(_cmd("queue_next", "slow", revision=2,
                                payload={"text": "stale"}))
    current = plane.submit(_cmd("queue_next", "fast", revision=8,
                                payload={"text": "fresh"}))
    assert lagging.status == "superseded"
    assert current.status == "applied"
    assert plane.take_next_queued()[0]["text"] == "fresh"


def test_disconnect_then_reconnect_retrieves_result():
    """A command survives a client disconnect; the result is retrievable."""
    plane = _plane()
    sent = plane.submit(_cmd("steer", "s1", payload={"note": "mid-flight"}))
    assert sent.status == "applied"
    # the client "disconnects" before reading, then reconnects and asks again
    reconnected = plane.result("s1")
    assert reconnected is not None
    assert reconnected.status == "applied"
    # re-submitting after reconnect is a duplicate ack, not a second steer
    again = plane.submit(_cmd("steer", "s1", payload={"note": "mid-flight"}))
    assert again.status == "applied"
    assert plane.take_steering() == ["mid-flight"]   # delivered once


def test_stop_during_inference_is_pending_boundary():
    """Pause while the model is inferring: the turn finishes, then pauses."""
    plane = _plane()
    plane.begin_atomic()                           # inference running
    res = plane.submit(_cmd("pause", "p1"))
    assert res.status == "pending_boundary"
    assert plane.paused is False                   # the turn is not cut short
    plane.end_atomic()                             # inference settles
    assert plane.paused is True                    # ... then the pause lands
    assert plane.result("p1").status == "applied"


def test_stop_during_commit_fences_without_cutting_the_commit():
    """Cancel during a commit: applied immediately, the commit is fenced."""
    plane = _plane()
    plane.begin_atomic()                           # a WAL/commit is running
    res = plane.submit(_cmd("cancel", "c1"))
    assert res.status == "applied"                 # cancel never waits
    assert plane.fenced is True
    # the in-flight commit still settles, but late work is fenced
    plane.end_atomic()
    assert plane.take_next_queued() == []
    assert plane.take_steering() == []


def test_stale_resume_is_rejected():
    """A resume that names a superseded revision is refused."""
    plane = _plane(revision=3)
    plane.submit(_cmd("pause", "p1", revision=3))
    assert plane.paused is True
    plane.set_identity(revision=4)                 # workspace advanced
    res = plane.submit(_cmd("resume", "r1", revision=3))
    assert res.status == "rejected"
    assert "stale revision" in res.detail
    assert plane.paused is True                    # still paused, not resumed


def test_cancellation_with_queued_work():
    """Cancel fences queued work so it never silently starts."""
    plane = _plane()
    plane.begin_atomic()
    queued = plane.submit(_cmd("queue_next", "q1", payload={"text": "task-b"}))
    assert queued.status == "accepted"             # queued after the turn
    cancel = plane.submit(_cmd("cancel", "c1"))
    assert cancel.status == "applied"
    plane.end_atomic()
    # the queued work is fenced and never starts
    assert plane.take_next_queued() == []
    # a fresh queue_next after the cancel is refused
    late = plane.submit(_cmd("queue_next", "q2", payload={"text": "task-c"}))
    assert late.status == "rejected"


def test_cancel_supersedes_pending_commands():
    plane = _plane()
    plane.begin_atomic()
    plane.submit(_cmd("steer", "s1", payload={"note": "n"}))
    plane.submit(_cmd("pause", "p1"))
    assert plane.result("s1").status == "pending_boundary"
    assert plane.result("p1").status == "pending_boundary"
    plane.submit(_cmd("cancel", "c1"))
    assert plane.result("s1").status == "superseded"
    assert plane.result("p1").status == "superseded"
    assert plane.result("s1").superseded_by == "c1"


# --------------------------------------------------------------------------- #
# 4. campaign journal persistence
# --------------------------------------------------------------------------- #

def test_control_commands_are_durable(tmp_path):
    journal = cjournal.CampaignJournal(tmp_path, "camp9316")
    journal.root_task.root_task_id = "camp9316"
    journal.root_task.attempt_id = 1
    journal.root_task.workspace_revision = 2
    plane = cjournal.control_plane_for_journal(journal)
    res = plane.submit(_cmd("steer", "s1", attempt_id=1, revision=2,
                            payload={"note": "go west"}))
    assert res.status == "applied"
    journal.save()

    reloaded = cjournal.load_campaign_journal(tmp_path, "camp9316")
    log = reloaded.control_log()
    assert len(log) == 1
    assert log[0]["command"]["command_id"] == "s1"
    assert log[0]["result"]["status"] == "applied"
    assert reloaded.get_control_result("s1")["status"] == "applied"


def test_duplicate_ack_survives_restart(tmp_path):
    journal = cjournal.CampaignJournal(tmp_path, "camp-restart")
    journal.root_task.attempt_id = 1
    journal.root_task.workspace_revision = 1
    plane = cjournal.control_plane_for_journal(journal)
    plane.submit(_cmd("cancel", "c1", attempt_id=1, revision=1))
    journal.save()

    # a fresh process reloads the journal and replays the same command_id
    reloaded = cjournal.load_campaign_journal(tmp_path, "camp-restart")
    plane2 = cjournal.control_plane_for_journal(reloaded)
    again = plane2.submit(_cmd("cancel", "c1", attempt_id=1, revision=1))
    assert again.status == "applied"               # duplicate ack
    assert again.command_id == "c1"
    # the replay did not append a second record
    assert len(reloaded.control_log()) == 1


def test_superseded_result_is_persisted(tmp_path):
    journal = cjournal.CampaignJournal(tmp_path, "camp-super")
    journal.root_task.attempt_id = 1
    journal.root_task.workspace_revision = 5
    plane = cjournal.control_plane_for_journal(journal)
    plane.begin_atomic()
    plane.submit(_cmd("steer", "s1", attempt_id=1, revision=5,
                      payload={"note": "old"}))
    plane.submit(_cmd("steer", "s2", attempt_id=1, revision=5,
                      payload={"note": "new"}))
    journal.save()
    reloaded = cjournal.load_campaign_journal(tmp_path, "camp-super")
    assert reloaded.get_control_result("s1")["status"] == "superseded"
    assert reloaded.get_control_result("s1")["superseded_by"] == "s2"
    assert reloaded.get_control_result("s2")["status"] == "pending_boundary"


def test_legacy_journal_without_control_loads(tmp_path):
    """An old journal JSON with no `control` key still loads."""
    camp_dir = tmp_path / ".pedacito" / "campaigns"
    camp_dir.mkdir(parents=True)
    (camp_dir / "legacy.json").write_text(json.dumps({
        "schema_version": 1,
        "campaign_id": "legacy",
        "status": "pending",
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
        "plan": {},
        "wp_records": {},
        "ledger": {},
        "takeover_wp_id": "",
        "root_task": {},
    }), encoding="utf-8")
    loaded = cjournal.load_campaign_journal(tmp_path, "legacy")
    assert loaded.control == {}
    assert loaded.control_log() == []


# --------------------------------------------------------------------------- #
# 5. daemon /v1/sessions/<id>/control
# --------------------------------------------------------------------------- #

def _request(info, method, path, body=None, *, token=None, timeout=4.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Pedacito-Token"] = token
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data, headers=headers,
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload


@pytest.fixture
def daemon_server(tmp_path):
    srv = daemon.DaemonServer(state_dir=tmp_path / "state")
    info = srv.start()
    yield srv, info
    srv.stop()


def _make_session(info, srv, root, *, runner=None):
    if runner is not None:
        srv._runner = runner
    code, created = _request(info, "POST", "/v1/sessions", {"root": str(root)},
                             token=info["token"])
    assert code == 201, created
    return created["session_id"]


def test_daemon_control_steer_is_applied(daemon_server, tmp_path):
    srv, info = daemon_server
    root = tmp_path / "ctl"
    root.mkdir()
    sid = _make_session(info, srv, root)
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control",
                          {"kind": "steer", "command_id": "s1",
                           "payload": {"note": "focus on tests"}},
                          token=info["token"])
    assert code == 200
    assert body["ok"] is True
    assert body["status"] == "applied"
    # the note reached the control plane's delivery outbox at the safe step
    ws = srv.get_session(sid)
    assert ws.control.take_steering() == ["focus on tests"]


def test_daemon_control_duplicate_ack(daemon_server, tmp_path):
    srv, info = daemon_server
    root = tmp_path / "ctl-dup"
    root.mkdir()
    sid = _make_session(info, srv, root)
    code1, body1 = _request(info, "POST", f"/v1/sessions/{sid}/control",
                            {"kind": "steer", "command_id": "s1",
                             "payload": {"note": "n"}}, token=info["token"])
    code2, body2 = _request(info, "POST", f"/v1/sessions/{sid}/control",
                            {"kind": "steer", "command_id": "s1",
                             "payload": {"note": "n"}}, token=info["token"])
    assert code1 == 200 and code2 == 200
    assert body1["status"] == body2["status"] == "applied"
    assert body1["command_id"] == body2["command_id"] == "s1"


def test_daemon_control_unknown_kind_is_400(daemon_server, tmp_path):
    srv, info = daemon_server
    root = tmp_path / "ctl-bad"
    root.mkdir()
    sid = _make_session(info, srv, root)
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control",
                          {"kind": "launch-missiles"}, token=info["token"])
    assert code == 400
    assert body["ok"] is False


def test_daemon_control_cancel_fences_and_stops(daemon_server, tmp_path):
    srv, info = daemon_server
    root = tmp_path / "ctl-cancel"
    root.mkdir()
    sid = _make_session(info, srv, root)
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control",
                          {"kind": "cancel", "command_id": "c1"},
                          token=info["token"])
    assert code == 200
    assert body["status"] == "applied"
    ws = srv.get_session(sid)
    assert ws.control.fenced is True
    # queued work will not start
    assert ws.control.take_next_queued() == []


def test_daemon_control_queue_next_lands_in_prompt_queue(daemon_server,
                                                         tmp_path):
    srv, info = daemon_server
    root = tmp_path / "ctl-queue"
    root.mkdir()
    sid = _make_session(info, srv, root)
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control",
                          {"kind": "queue_next", "command_id": "q1",
                           "payload": {"text": "follow-up task"}},
                          token=info["token"])
    assert code == 200
    assert body["status"] in ("applied", "accepted")
    code, qbody = _request(info, "GET", f"/v1/sessions/{sid}/queue",
                           token=info["token"])
    assert code == 200
    assert any(item["text"] == "follow-up task" for item in qbody["queue"])


def test_daemon_control_stale_command_is_superseded(daemon_server, tmp_path):
    srv, info = daemon_server
    root = tmp_path / "ctl-stale"
    root.mkdir()
    sid = _make_session(info, srv, root)
    ws = srv.get_session(sid)
    ws.ensure_control().set_identity(attempt_id=4, revision=9)
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control",
                          {"kind": "steer", "command_id": "s1",
                           "attempt_id": 1, "revision": 2,
                           "payload": {"note": "old"}}, token=info["token"])
    assert code == 409
    assert body["status"] == "superseded"


def test_daemon_control_snapshot(daemon_server, tmp_path):
    srv, info = daemon_server
    root = tmp_path / "ctl-snap"
    root.mkdir()
    sid = _make_session(info, srv, root)
    _request(info, "POST", f"/v1/sessions/{sid}/control",
             {"kind": "steer", "command_id": "s1", "payload": {"note": "n"}},
             token=info["token"])
    code, body = _request(info, "GET", f"/v1/sessions/{sid}/control",
                          token=info["token"])
    assert code == 200
    cmds = body["control"]["commands"]
    assert any(c["command_id"] == "s1" for c in cmds)


def test_daemon_control_stop_during_inference(daemon_server, tmp_path):
    """Pause while a run is in flight returns pending_boundary, then applies."""
    srv, info = daemon_server
    root = tmp_path / "ctl-inflight"
    root.mkdir()
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, task, apply_):
        started.set()
        release.wait(5)
        return {"reply": "done"}

    sid = _make_session(info, srv, root, runner=runner)
    ws = srv.get_session(sid)
    # mark the plane's atomic operation in flight (the worker is running)
    ws.ensure_control().begin_atomic()
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control",
                          {"kind": "pause", "command_id": "p1"},
                          token=info["token"])
    assert code == 200
    assert body["status"] == "pending_boundary"
    assert ws.control.paused is False
    # the run settles; the pause lands at the boundary
    ws.ensure_control().end_atomic()
    assert ws.control.paused is True
    release.set()


# --------------------------------------------------------------------------- #
# 6. GUI /api/control
# --------------------------------------------------------------------------- #

from test_gui import gui as _shared_gui  # noqa: F401, E402  (shared fixture)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def test_gui_control_steer_is_applied(gui):
    status, body = gui.post("/api/control", {
        "kind": "steer", "command_id": "g-s1", "payload": {"note": "go left"}})
    assert status == 200
    assert body["ok"] is True
    assert body["status"] == "applied"
    # the control plane delivered the note at the safe step
    from pedacito.gui import core
    st = core.REGISTRY.get(core.STATE.session_id)
    assert st.ensure_control().take_steering() == ["go left"]


def test_gui_control_duplicate_ack(gui):
    body1 = {"kind": "steer", "command_id": "g-dup",
             "payload": {"note": "n"}}
    status1, r1 = gui.post("/api/control", body1)
    status2, r2 = gui.post("/api/control", body1)
    assert status1 == 200 and status2 == 200
    assert r1["status"] == r2["status"] == "applied"
    assert r1["command_id"] == r2["command_id"] == "g-dup"


def test_gui_control_unknown_kind_is_400(gui):
    status, body = gui.post("/api/control", {"kind": "nope"})
    assert status == 400
    assert body["ok"] is False


def test_gui_control_cancel_fences(gui):
    from pedacito.gui import core
    status, body = gui.post("/api/control", {
        "kind": "cancel", "command_id": "g-c1"})
    assert status == 200
    assert body["status"] == "applied"
    st = core.REGISTRY.get(core.STATE.session_id)
    assert st.ensure_control().fenced is True
    # queued work will not start after the fence
    assert st.ensure_control().take_next_queued() == []


def test_gui_control_queue_next_is_queued(gui):
    status, body = gui.post("/api/control", {
        "kind": "queue_next", "command_id": "g-q1",
        "payload": {"text": "later task"}})
    assert status == 200
    assert body["status"] in ("applied", "accepted")
    from pedacito.gui import core
    st = core.REGISTRY.get(core.STATE.session_id)
    queued = st.ensure_control().take_next_queued()
    assert any(item.get("text") == "later task" for item in queued)


def test_gui_control_snapshot(gui):
    gui.post("/api/control", {"kind": "steer", "command_id": "g-snap",
                              "payload": {"note": "n"}})
    status, body = gui.post("/api/control/snapshot", {})
    assert status == 200
    cmds = body["control"]["commands"]
    assert any(c["command_id"] == "g-snap" for c in cmds)


# --------------------------------------------------------------------------- #
# 7. Gate G1 regression (F2, F3, F5, F6, F7, F8)
# --------------------------------------------------------------------------- #

# -- F2: side effects only on a fresh, non-duplicate application -------------

def test_g1f2_daemon_draft_never_triggers_side_effects(daemon_server,
                                                       tmp_path):
    srv, info = daemon_server
    root = tmp_path / "g1f2-draft"
    root.mkdir()
    sid = _make_session(info, srv, root)
    ws = srv.get_session(sid)
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control",
                          {"kind": "queue_next", "command_id": "d-q1",
                           "draft": True,
                           "payload": {"text": "queued later"}},
                          token=info["token"])
    assert code == 200
    assert body["status"] == "accepted"
    # a draft is stored, never executed: nothing was queued ...
    assert ws.list_prompt_queue() == []
    assert [d["command_id"] for d in ws.control.list_drafts()] == ["d-q1"]
    # ... and a draft steer never reaches the steering inbox either
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control",
                          {"kind": "steer", "command_id": "d-s1",
                           "draft": True, "payload": {"note": "n"}},
                          token=info["token"])
    assert code == 200
    assert ws.steering_inbox.qsize() == 0


def test_g1f2_daemon_duplicate_does_not_repeat_side_effects(daemon_server,
                                                             tmp_path):
    srv, info = daemon_server
    root = tmp_path / "g1f2-dup"
    root.mkdir()
    sid = _make_session(info, srv, root)
    ws = srv.get_session(sid)
    body = {"kind": "queue_next", "command_id": "q-dup",
            "payload": {"text": "once"}}
    code1, r1 = _request(info, "POST", f"/v1/sessions/{sid}/control",
                         body, token=info["token"])
    code2, r2 = _request(info, "POST", f"/v1/sessions/{sid}/control",
                         body, token=info["token"])
    assert code1 == 200 and code2 == 200
    assert r1["status"] == r2["status"] == "applied"
    # the duplicate ack did not queue the prompt a second time
    queue = ws.list_prompt_queue()
    assert sum(1 for item in queue if item["text"] == "once") == 1


def test_g1f2_gui_draft_never_triggers_side_effects(gui):
    status, body = gui.post("/api/control", {
        "kind": "queue_next", "command_id": "g-draft-q", "draft": True,
        "payload": {"text": "queued later"}})
    assert status == 200
    assert body["status"] == "accepted"
    from pedacito.gui import core
    st = core.REGISTRY.get(core.STATE.session_id)
    # a draft is stored, never executed
    assert st.list_prompt_queue() == []
    assert [d["command_id"] for d in st.ensure_control().list_drafts()] \
        == ["g-draft-q"]


def test_g1f2_gui_duplicate_does_not_repeat_side_effects(gui):
    body = {"kind": "queue_next", "command_id": "g-dup-q",
            "payload": {"text": "once"}}
    status1, r1 = gui.post("/api/control", body)
    status2, r2 = gui.post("/api/control", body)
    assert status1 == 200 and status2 == 200
    assert r1["status"] == r2["status"]
    from pedacito.gui import core
    st = core.REGISTRY.get(core.STATE.session_id)
    queue = st.list_prompt_queue()
    assert sum(1 for item in queue if item["text"] == "once") == 1


# -- F3: seed_history restores state; journal plane inherits versions --------

def test_g1f3_seed_history_restores_applied_state():
    plane = _plane()
    # an applied pause restores the paused state ...
    plane.seed_history(_cmd("pause", "p1"),
                       ControlResult("applied", "p1", kind="pause"))
    assert plane.paused is True
    # ... and an applied resume clears it
    plane.seed_history(_cmd("resume", "r1"),
                       ControlResult("applied", "r1", kind="resume"))
    assert plane.paused is False
    # an applied cancel fences the plane for good
    plane.seed_history(_cmd("cancel", "c1"),
                       ControlResult("applied", "c1", kind="cancel"))
    assert plane.cancelled is True
    assert plane.fenced is True
    # a late command is refused, not applied
    late = plane.submit(_cmd("steer", "s-late", payload={"note": "n"}))
    assert late.status == "rejected"


def test_g1f3_seed_history_ignores_unapplied_state_entries():
    plane = _plane()
    plane.seed_history(_cmd("pause", "p1"),
                       ControlResult("pending_boundary", "p1", kind="pause"))
    assert plane.paused is False
    plane.seed_history(_cmd("cancel", "c1"),
                       ControlResult("rejected", "c1", kind="cancel"))
    assert plane.cancelled is False
    assert plane.fenced is False


def test_g1f3_journal_plane_inherits_plan_and_criteria_versions(tmp_path):
    journal = cjournal.CampaignJournal(tmp_path, "camp-ver")
    journal.update_criteria(["must pass tests"], note="v1")
    journal.update_criteria(["must pass tests", "retries"], note="v2")
    journal.record_plan_version({"campaign_id": "camp-ver", "goal": "g"},
                                note="initial")
    journal.record_plan_version({"campaign_id": "camp-ver", "goal": "g2"},
                                note="revise")
    assert journal.plan_version == 2
    assert journal.criteria_version == 2
    plane = cjournal.control_plane_for_journal(journal)
    snap = plane.snapshot()
    assert snap["plan_version"] == 2
    assert snap["criteria_version"] == 2
    # approvals registered on the plane carry the journal's versions
    item = plane.request_approval({"id": "ap1", "action": "apply"})
    assert item["plan_version"] == 2
    assert item["criteria_version"] == 2


def test_g1f3_journal_restart_restores_cancel_fence(tmp_path):
    journal = cjournal.CampaignJournal(tmp_path, "camp-fence")
    journal.root_task.attempt_id = 1
    journal.root_task.workspace_revision = 1
    plane = cjournal.control_plane_for_journal(journal)
    res = plane.submit(_cmd("cancel", "c1", attempt_id=1, revision=1))
    assert res.status == "applied"
    journal.save()

    # a fresh process reloads the journal: the applied cancel is re-seeded and
    # the plane comes back fenced ...
    reloaded = cjournal.load_campaign_journal(tmp_path, "camp-fence")
    plane2 = cjournal.control_plane_for_journal(reloaded)
    assert plane2.cancelled is True
    assert plane2.fenced is True
    # ... late work is refused ...
    late = plane2.submit(_cmd("queue_next", "q1", attempt_id=1, revision=1,
                              payload={"text": "late"}))
    assert late.status == "rejected"
    # ... while the duplicate ack still returns the stored result
    again = plane2.submit(_cmd("cancel", "c1", attempt_id=1, revision=1))
    assert again.status == "applied"


# -- F5: retry enforces budget and deadline ----------------------------------

def test_g1f5_retry_enforces_budget_and_deadline():
    plane = _plane(budget_ok=lambda: False)
    res = plane.retry("r1", model="m1", strategy="direct")
    assert res.status == "rejected"
    assert "budget" in res.detail
    assert plane.attempts == []
    assert plane.attempt_id == 1

    plane2 = _plane(deadline=1.0, clock=lambda: 100.0)  # deadline long past
    res2 = plane2.retry("r2", model="m1", strategy="direct")
    assert res2.status == "rejected"
    assert "deadline" in res2.detail
    assert plane2.attempts == []
    assert plane2.attempt_id == 1


# -- F6: the flush transition is persisted ------------------------------------

def test_g1f6_flush_persists_applied_transitions():
    persisted: list[tuple[str, str]] = []
    plane = _plane(persist=lambda cmd, res: persisted.append(
        (cmd.command_id, res.status)))
    plane.begin_atomic()
    plane.submit(_cmd("steer", "s1", payload={"note": "n"}))
    plane.submit(_cmd("pause", "p1"))
    before = dict(persisted)
    assert before["s1"] == "pending_boundary"
    assert before["p1"] == "pending_boundary"
    plane.end_atomic()
    # the pending -> applied transitions reach the durable log too
    last = dict(persisted)
    assert last["s1"] == "applied"
    assert last["p1"] == "applied"
    # the transitions really took effect
    assert plane.take_steering() == ["n"]
    assert plane.paused is True


# -- F7: an unknown-kind draft is rejected, not crashed on ---------------------

def test_g1f7_draft_unknown_kind_is_rejected_not_crash():
    plane = _plane()
    res = plane.save_draft(_cmd("teleport", "d1"))
    assert res.status == "rejected"
    assert "unknown command kind" in res.detail
    assert plane.list_drafts() == []
    # the same holds through submit(draft=True)
    res2 = plane.submit(_cmd("teleport", "d2", draft=True))
    assert res2.status == "rejected"
    assert "unknown command kind" in res2.detail
    assert plane.list_drafts() == []


# -- F8: hunk revisions are fenced like every other drain ---------------------

def test_g1f8_take_hunk_revisions_delivers_when_not_fenced():
    plane = _plane()
    res = plane.revise_hunk("h1", revised="x=2", file="a.py")
    assert res.status == "applied"
    out = plane.take_hunk_revisions()
    assert len(out) == 1
    assert out[0]["hunk_id"] == "h1"
    assert plane.take_hunk_revisions() == []


def test_g1f8_take_hunk_revisions_fenced_after_cancel():
    plane = _plane()
    plane.revise_hunk("h1", revised="x=2", file="a.py")
    cancel = plane.submit(_cmd("cancel", "c1"))
    assert cancel.status == "applied"
    # a fenced/cancelled plane delivers no hunk revisions ...
    assert plane.take_hunk_revisions() == []
    # ... while the append-only history stays intact
    assert len(plane.hunk_revisions("h1")) == 1

# --------------------------------------------------------------------------- #
# R03: consumed != delivered != applied for GUI/two-phase steering
# --------------------------------------------------------------------------- #

def test_r03_steer_survives_edit_commit_and_reaches_run_and_transcript(
        gui, tmp_path):  # noqa: F811
    """A steer queued during an active two-phase run must not be flipped to
    ``applied`` by a non-model boundary (an edit commit / job end) and then
    lost: it stays pending through the commit, reaches the next model call,
    is published in the transcript, and an undelivered note is retired as
    superseded rather than claimed applied."""
    import queue
    import types

    from pedacito import index as index_mod
    from pedacito.agent import Agent
    from pedacito.config import Config
    from pedacito.edits import Edit, apply_edits_atomic
    from pedacito.gui import core, jobs

    root = tmp_path / "r03-steer"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg = Config()
    cfg.log_sessions = False
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root)

    plane = steering.ControlPlane(root_task_id="r03")
    plane.start_turn()                                  # active run, in flight
    inbox = steering.ControlInbox(plane, queue.Queue(), threading.Event())
    cfg._steer = inbox

    note = "also create s4.txt"
    queued = plane.submit(_cmd("steer", "r03-1", payload={"note": note}))
    assert queued.status == "pending_boundary"           # consumed/queued only

    # The edit commit calls ControlInbox.checkpoint() twice (finishing=True).
    # That non-model boundary must leave the steer pending, not mark it applied.
    apply_edits_atomic(root, [Edit("app.py", "x = 1", "x = 2")], cfg=cfg)
    assert (root / "app.py").read_text(encoding="utf-8") == "x = 2\n"
    assert plane.result("r03-1").status == "pending_boundary"
    assert plane.take_steering() == []                   # not delivered yet

    seen_prompts: list[str] = []
    events: list[tuple[str, dict]] = []

    class _Client:
        stream_truncated = False
        step_truncated = False
        truncated_field = ""
        last_finish_reason = ""
        last_reasoning_chars = 0

        def estimate_tokens(self, text):
            return max(1, len(str(text)) // 4)

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            seen_prompts.append("\n".join(
                str(m.get("content", "")) for m in messages))
            return "No changes needed."

        def chat_json(self, messages, schema, max_tokens=0, **kw):
            return {"action": "done", "file": "", "pattern": "", "symbol": "",
                    "start": 0, "end": 0, "content": "", "command": "",
                    "to": "", "reasoning": "done"}

    agent = Agent(idx, _Client(), cfg)
    agent.events = types.SimpleNamespace(
        emit=lambda kind, **fields: events.append((kind, dict(fields))))
    agent.answer("do the thing", "source")

    # Delivered to the next model call, only now marked applied.
    assert any(note in prompt for prompt in seen_prompts)
    assert plane.result("r03-1").status == "applied"
    assert steering.drain(cfg._steer) == []
    steer_events = [f for kind, f in events if kind == "steer"]
    assert steer_events and steer_events[-1].get("note") == note

    # GUI transcript publication: the delivered steer event lands as a
    # delivered user/steer transcript message.
    job = core.Job(1, "task", "steering")
    core.STATE.job = job
    try:
        feed = jobs._Feed(None, job)
        feed.event("steer", steer_events[-1])
        rows = [m for m in core.STATE.messages
                if m.get("role") == "user" and m.get("kind") == "steer"]
        assert rows and rows[-1]["text"] == note
        assert rows[-1].get("delivered") is True
    finally:
        core.STATE.job = None

    # A steer that never reaches a safe step is not claimed as applied.
    late_plane = steering.ControlPlane(root_task_id="r03-late")
    late_plane.start_turn()
    late = late_plane.submit(_cmd("steer", "r03-late",
                                  payload={"note": "after the run"}))
    assert late.status == "pending_boundary"
    assert late_plane.finish_turn() == ["after the run"]
    assert late_plane.result("r03-late").status == "superseded"
    assert late_plane.take_steering() == []
