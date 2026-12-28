"""WP-9902 Part B (Slice 6C): Unified Project Inbox, attention-preserving
supervision and isolated attempt comparison — integration & regression tests.

Covers (Plan 06):
1. **Unified Project Inbox** — ``inbox.snapshot`` aggregates blocked work,
   pending approvals, active agents/sessions, worktrees, notes, spend and
   results inside the existing folder hierarchy; the compact/lazy invariant
   (no full diff/log/event blobs, detail pointers only); requirement grouping
   (requirement_id, verification_evidence, unresolved_claims, reversible
   hunks); locating a failed requirement and revising one hunk from a SECOND
   client using durable state only (append-only revision); resume returning a
   zero-side-effect descriptor; the GUI routes with redaction; and the
   Invariant 7 static check (ProjectInboxPanel inside SessionsSidebar, no
   second topbar).
2. **Silence by Default** — ``supervision.notification_category`` /
   ``classify_notification`` / ``should_notify`` and ``notify.dispatch``
   suppress routine progress (no gui/desktop/bell/webhook) and emit only
   actionable results, blocking judgment calls and hard stops; the scheduler
   ``_finalize`` path stays silent for observed/busy outcomes.
3. **Observe mode — zero side effects** — ``watcher.watch_once`` and
   ``scheduler.run_due`` default to observe (proposed trigger durably logged,
   runner NOT called, no project file / git state / lock / worktree side
   effect); ``promote_trigger`` then active execution works; the supervision
   store never mutates the project; GUI supervision routes (status, promote
   alias with confirm, generic action route).
4. **Chain of Recall** — compact summary + lazy pointer structure; full
   diff/log/events load strictly on the detail request; TUI/GUI static checks
   that no surface fetches full detail eagerly.
5. **Attempt compare** — combined maximum spend ceiling previewed BEFORE
   dispatch; loopback isolated attempts keep separate cost/test results /
   interventions and never modify the project root; winner selection preserves
   attempts/history/budget boundaries; verified integrate (apply=False) never
   touches the root; apply with a user-edit conflict preserves the user edits;
   the alias GUI routes work and reject bad input honestly (including the
   confirmed+ceiling_ack gate on BOTH dispatch surfaces); CLI
   ``compare preview --json`` / ``inbox locate --json`` / ``supervision
   status --json`` smoke.
6. **Side-by-side UI/static checks** — attemptComparePanel mounted inside
   openGitDialog (Power Options drawer), collapsed by default, combined
   ceiling acknowledged before dispatch; and 7-locale parity for every new
   gui.inbox / gui.compare / tui.inbox key referenced by the source.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (attempt_compare, inbox, memory, notify, review,  # noqa: E402
                      scheduler, session_store, supervision, watcher)
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

PAD = "".join(f"# pad {i}\n" for i in range(10))
SECRETReplacement = "a = 99  # token=sk-proj-abc123456789"
RAW_SECRET = "sk-proj-abc123456789"


# ------------------------------------------------------------------ helpers --
@pytest.fixture
def cfg():
    c = Config()
    c.log_events = False
    c.log_sessions = False
    return c


def _fd(rel: str, before: str, after: str, clauses=()) -> review.FileDiff:
    rows, added, removed, hunks = review.build_diff(before, after)
    return review.FileDiff(rel, rows, added, removed, review._sha(before),
                           after, "edit", hunks=hunks, before_text=before,
                           clauses=tuple(clauses))


def _stage_durable(root: Path, session_id: str, *, task: str,
                   diffs: list) -> tuple[review.ReviewQueue, review.StagedReview]:
    """Stage one durable staged review; the queue is closed by the caller so
    the review only lives in durable state (the 'second client' posture)."""
    queue = review.ReviewQueue(session_id, root=root, durable=True)
    staged = queue.stage(task=task, diffs=diffs, writer=lambda: (True, "ok"))
    return queue, staged


def _fingerprint(root: Path) -> dict[str, str]:
    """Project-file fingerprint (dot/state dirs skipped) for 0-mutation checks."""
    return attempt_compare._fingerprint_tree(root)


def _observe_store() -> Path:
    return supervision.observe_store_path()


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)


@pytest.fixture
def gui_root(tmp_path, monkeypatch):
    """Open ``tmp_path`` as the GUI project and keep daemon/live rows empty."""
    core.STATE.root = tmp_path
    monkeypatch.setattr(gui_server, "_daemon_sessions", lambda: [])
    yield tmp_path
    core.STATE.root = None


def _get(path: str, query=None):
    return gui_server.GET_ROUTES[path](query or {}, None)


def _post(path: str, body=None):
    return gui_server.POST_ROUTES[path]({}, body or {})


# ===========================================================================
# 1. Unified Project Inbox
# ===========================================================================
def test_inbox_snapshot_aggregates_every_category_inside_folder_hierarchy(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    sid = "ses_wp9902b_docs"
    with session_store.SessionStore(root) as store:
        store.create_session(session_id=sid, title="Docs work",
                             mode="chat")
        store.set_folder(sid, "docs")
        store.set_worktree(sid, str(tmp_path / "wt-demo"), status="active")
        store.append_turn(sid, "user", "please land R1")
        store.save_root_task(sid, session_store.RootTaskRecord(
            root_task_id=f"root_{sid}",
            objective="land R1/R2/R3",
            failing_checks=[{"summary": "R1 tests still fail",
                             "unresolved": True}],
            pending_approvals=[{"summary": "approve deploy R3",
                                "approval_id": "ap1"}],
            objective_evidence={"R2": {"status": "passed",
                                       "summary": "R2 verified"}},
            receipts=[{"receipt_id": "rec1", "summary": "landed feature"}],
            spend={"cost_usd": 0.12},
            met_objectives=["R2"]))
    queue, staged = _stage_durable(
        root, "ses_wp9902b_rev", task="fix R1",
        diffs=[_fd("a.py", "x = 1\n", "x = 2\n", clauses=("R1",))])
    queue.close()
    memory.remember(root, "deploy window note: Fridays only",
                    category="notes", scope="project")
    billing = root / ".pedacito" / "billing"
    billing.mkdir(parents=True, exist_ok=True)
    (billing / "ledger.json").write_text(json.dumps(
        {"entries": [{"cost_usd": 0.25, "note": "run"}]}), encoding="utf-8")

    snap = inbox.snapshot(
        root,
        live_sessions=[
            {"session_id": "ses_live_1", "state": "running",
             "task": "agent working"},
            {"session_id": "ses_live_2", "state": "error",
             "task": "agent blew up"},
        ])

    counts = snap["counts"]
    assert counts["blocked"] >= 2          # failing check + errored agent
    assert counts["approvals"] >= 2        # durable review + root-task approval
    assert counts["agents"] >= 2
    assert counts["sessions"] >= 1
    assert counts["worktrees"] >= 1
    assert counts["notes"] >= 1
    assert counts["spend"] >= 2            # billing ledger + root-task spend
    assert counts["results"] >= 1          # receipt
    assert snap["side_effects"] == 0
    assert snap["lazy"] is True
    assert snap["chain_of_recall"] == {
        "compact": True, "lazy": True, "detail_endpoint": "/api/inbox/detail"}
    # Every aggregated card carries a lazy detail pointer (Chain of Recall).
    assert snap["items"]
    for card in snap["items"]:
        ptr = card.get("detail_ref") or {}
        assert ptr.get("endpoint") == "/api/inbox/detail", card.get("item_id")
        assert ptr.get("lazy") is True

    # The existing WP-9705 folder hierarchy carries the cards (no new topbar).
    folders = snap["hierarchy"]["folders"]
    assert "docs" in folders
    docs = next(g for g in snap["groups"] if g["key"] == "docs")
    kinds = {item.get("kind") for item in docs["items"]}
    assert {"session", "approval"} <= kinds
    # Folder filter narrows to the same hierarchy.
    filtered = inbox.snapshot(root, folder="docs")
    assert filtered["folder"] == "docs"
    assert all(str(c.get("folder") or "") == "docs" for c in filtered["items"])
    assert staged.review_id.startswith("rev_")


def test_inbox_snapshot_is_compact_and_lazy_never_embeds_blobs(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("before\n", encoding="utf-8")
    filler = "FILLER-LINE-0123456789\n" * 400
    big_after = "after\n" + filler
    queue, staged = _stage_durable(
        root, "ses_wp9902b_big", task="big diff",
        diffs=[_fd("a.py", "before\n", big_after, clauses=("R9",))])
    queue.close()

    snap = inbox.snapshot(root)
    blob = json.dumps(snap, ensure_ascii=False)
    # Compact/lazy invariant: no full file text, no unified diff, no log rows.
    assert "FILLER-LINE" not in blob
    assert '"before_text"' not in blob
    assert '"after_text"' not in blob
    assert '"diff":' not in blob
    assert "@@ -" not in blob
    assert '"logs"' not in blob and '"event_trace"' not in blob
    # Detail pointers are present instead.
    assert snap["categories"]["approvals"]["items"][0]["detail_ref"][
        "endpoint"] == "/api/inbox/detail"

    # The explicit lazy detail request is the ONLY place the full diff loads.
    det = inbox.detail(root, review_id=staged.review_id)
    assert det["ok"] is True and det["loaded"] is True
    assert det["side_effects"] == 0
    assert "@@ -" in det["diff"]
    assert "FILLER-LINE" in det["files"][0]["after_text"]
    missing = inbox.detail(root, review_id="rev_nope_1")
    assert missing["ok"] is False and missing["loaded"] is False


def test_inbox_requirement_grouping_evidence_claims_reversible_hunks(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    sid = "ses_wp9902b_req"
    before = "a = 1\n" + PAD + "b = 2\n"
    after = "a = 10\n" + PAD + "b = 20\n"
    with session_store.SessionStore(root) as store:
        store.create_session(session_id=sid, title="req work", mode="chat")
        store.save_root_task(sid, session_store.RootTaskRecord(
            failing_checks=[{"summary": "R1 unit tests fail",
                             "unresolved": True}],
            objective_evidence={"R2": {"status": "passed",
                                       "summary": "R2 ok"}}))
    queue, staged = _stage_durable(
        root, "ses_wp9902b_req2", task="two requirements",
        diffs=[_fd("a.py", before, after, clauses=("R1",)),
               _fd("b.py", "x\n", "y\n", clauses=("R2",))])
    queue.close()

    snap = inbox.snapshot(root)
    reqs = {r["requirement_id"]: r for r in snap["requirements"]}
    assert set(reqs) >= {"R1", "R2"}

    r1 = reqs["R1"]
    assert r1["status"] == "failed"
    assert r1["failed"] is True
    # Two independently reversible hunks (a= and b= change groups).
    assert len(r1["hunks"]) == 2
    assert all(h["reversible"] is True for h in r1["hunks"])
    assert all("R1" in h["requirement_ids"] for h in r1["hunks"])
    assert all(h["detail_ref"]["endpoint"] == "/api/inbox/detail"
               for h in r1["hunks"])
    assert r1["diffs"]
    # Verification evidence + unresolved claims come from the root task.
    assert r1["verification_evidence"]
    assert any("R1" in str(e.get("summary", ""))
               for e in r1["verification_evidence"])
    assert r1["unresolved_claims"]
    assert any(c.get("status") == "unresolved" for c in r1["unresolved_claims"])

    r2 = reqs["R2"]
    assert r2["status"] == "verified"
    assert r2["verified"] is True


def test_inbox_locate_failed_requirement_from_second_client_durable_only(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    before = "a = 1\n" + PAD + "b = 2\n"
    after = "a = 10\n" + PAD + "b = 20\n"
    queue, staged = _stage_durable(
        root, "ses_wp9902b_loc", task="locate me",
        diffs=[_fd("a.py", before, after, clauses=("R1",))])
    queue.close()

    # Second client: NO live queue, NO live sessions — durable state only.
    res = inbox.locate(root, requirement_id="R1")
    assert res["ok"] is True and res["found"] is True
    kinds = {m["kind"] for m in res["matches"]}
    assert "requirement" in kinds and "hunk" in kinds
    assert res["requirement_id"] == "R1"
    assert res["review_id"] == staged.review_id
    assert res["hunk_ids"]
    assert res["detail_ref"]["endpoint"] == "/api/inbox/detail"
    # The requirement detail loads the full diff on request.
    det = inbox.detail(root, requirement_id="R1")
    assert det["ok"] is True
    assert det["requirement_id"] == "R1"
    assert det["review_details"]
    assert "@@ -" in det["review_details"][0]["diff"]
    # Locate by review id also resolves from durable state.
    by_review = inbox.locate(root, review_id=staged.review_id)
    assert by_review["found"] is True
    # Unknown requirement degrades honestly.
    missing = inbox.locate(root, requirement_id="R77")
    assert missing["found"] is False


def test_inbox_revise_one_hunk_append_only_durable_visible_to_second_client(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    sid = "ses_wp9902b_rev"
    before = "a = 1\n" + PAD + "b = 2\n"
    after = "a = 10\n" + PAD + "b = 20\n"
    queue, staged = _stage_durable(
        root, sid, task="revise hunk",
        diffs=[_fd("a.py", before, after, clauses=("R1",))])
    queue.close()
    rid = staged.review_id

    # Second client revises exactly one hunk through durable state only.
    res = inbox.revise_hunk(root, rid, rel="a.py", hunk_index=0,
                            replacement="a = 99\n", requirement_id="R1")
    assert res["ok"] is True
    assert res["revision"] == 2 and res["previous_revision"] == 1
    assert res["file"] == "a.py" and res["hunk_index"] == 0
    assert res["side_effects"] == 0
    assert res["hunk_revision"] and res["hunk_revision"]["ok"] is True

    with session_store.SessionStore(root, read_only=True) as store:
        # Append-only durable revision history: rev 1 superseded, rev 2 live.
        rows = store.list_staged_reviews(sid, include_superseded=True)
        by_rev = {int(r["revision"]): r for r in rows}
        assert set(by_rev) >= {1, 2}
        assert by_rev[1]["status"] == "superseded"
        assert by_rev[2]["status"] == "pending"
        assert by_rev[2]["record"]["files"][0]["after_text"].startswith(
            "a = 99\n")
        assert "b = 20" in by_rev[2]["record"]["files"][0]["after_text"]
        # Per-hunk durable revision record (requirement evidence).
        hunk_rows = store.hunk_revisions()
        assert len(hunk_rows) == 1
        assert hunk_rows[0]["requirement_id"] == "R1"
        assert hunk_rows[0]["file"] == "a.py"
        assert hunk_rows[0]["after"] == "a = 99\n"
        assert hunk_rows[0]["status"] == "revised"

    # A second client (durable snapshot) sees the new revision + evidence.
    snap = inbox.snapshot(root)
    card = next(c for c in snap["approvals"] if c["review_id"] == rid)
    assert card["revision"] == 2
    req = next(r for r in snap["requirements"] if r["requirement_id"] == "R1")
    assert any(h.get("source") == "hunk_revision" for h in req["hunks"])

    # Full detail on request reflects the revision.
    det = inbox.detail(root, review_id=rid)
    assert det["revision"] == 2
    assert "a = 99" in det["files"][0]["after_text"]
    assert len(det["revisions"]) == 2

    # Regression: revising AGAIN resolves the LATEST pending revision — the
    # durable scan must never fall back to the first (superseded) row, which
    # would otherwise refuse the second revision as "already superseded".
    res2 = inbox.revise_hunk(root, rid, rel="a.py", hunk_index=1,
                             replacement="b = 21\n", requirement_id="R1")
    assert res2["ok"] is True
    assert res2["revision"] == 3 and res2["previous_revision"] == 2
    with session_store.SessionStore(root, read_only=True) as store2:
        rows = store2.list_staged_reviews(sid, include_superseded=True)
        assert [int(r["revision"]) for r in rows] == [1, 2, 3]
        assert rows[-1]["status"] == "pending"
        assert rows[-1]["record"]["files"][0]["after_text"].endswith(
            "b = 21\n")

    # Revising an unknown review or a missing hunk fails honestly.
    bad = inbox.revise_hunk(root, "rev_missing_1", replacement="x")
    assert bad["ok"] is False and bad["error_code"] == "not_found"
    oob = inbox.revise_hunk(root, rid, rel="a.py", hunk_index=9,
                            replacement="x")
    assert oob["ok"] is False


def test_inbox_resume_returns_descriptor_with_zero_side_effects(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    sid = "ses_wp9902b_res"
    with session_store.SessionStore(root) as store:
        store.create_session(session_id=sid, title="resume me", mode="chat")
    queue, staged = _stage_durable(
        root, sid, task="pending review",
        diffs=[_fd("a.py", "x = 1\n", "x = 2\n", clauses=("R1",))])
    queue.close()
    before = _fingerprint(root)

    res = inbox.resume(root, session_id=sid)
    assert res["ok"] is True
    assert res["resumed"] is False          # descriptor only, never executes
    assert res["rearmed"] is True
    assert res["side_effects"] == 0
    assert res["mode"] == supervision.OBSERVE_MODE
    desc = res["resume_descriptor"]
    assert desc["resume_token"]
    assert len(desc["resume_token"]) == 16
    assert desc["session_id"] == sid
    assert staged.review_id in res["pending_review_ids"]
    assert res["next_steps"]
    # Nothing in the project changed.
    assert _fingerprint(root) == before
    # Resume with no resumable target degrades honestly.
    empty = inbox.resume(tmp_path / ("nowhere-here-" + sid))
    assert empty["ok"] is False and empty["side_effects"] == 0


# ------------------------------------------------------- GUI inbox routes ----
def test_inbox_gui_routes_snapshot_detail_locate_revise_resume(tmp_path,
                                                               gui_root):
    root = gui_root
    sid = "ses_wp9902b_gui"
    with session_store.SessionStore(root) as store:
        store.create_session(session_id=sid, title="gui inbox", mode="chat")
    queue, staged = _stage_durable(
        root, "ses_wp9902b_gui2", task="gui review",
        diffs=[_fd("a.py", "a = 1\n", "a = 2\n", clauses=("R1",))])
    queue.close()
    rid = staged.review_id

    code, body = _get("/api/inbox")
    assert code == 200 and body["ok"] is True
    assert body["lazy"] is True and body["side_effects"] == 0
    assert body["counts"]["approvals"] >= 1

    code, body = _get("/api/inbox/detail", {"review_id": rid})
    assert code == 200 and body["ok"] is True
    assert "@@ -" in body["diff"]
    assert body["side_effects"] == 0

    code, body = _post("/api/inbox/requirement/locate",
                       {"requirement_id": "R1"})
    assert code == 200 and body["found"] is True

    # Revise through the route with a secret-shaped replacement: the response
    # is redacted even though the durable record keeps the review content.
    code, body = _post("/api/inbox/hunk/revise", {
        "review_id": rid, "rel": "a.py", "hunk_index": 0,
        "replacement": SECRETReplacement})
    assert code == 200 and body["ok"] is True
    assert body["revision"] == 2
    dumped = json.dumps(body, ensure_ascii=False)
    assert RAW_SECRET not in dumped
    assert "sk-proj-" not in dumped

    code, body = _post("/api/inbox/resume", {"session_id": sid})
    assert code == 200 and body["ok"] is True and body["side_effects"] == 0

    # Bad input is refused honestly.
    code, body = _post("/api/inbox/requirement/locate", {})
    assert code == 400 and body["ok"] is False
    code, body = _post("/api/inbox/hunk/revise", {"rel": "a.py"})
    assert code == 400  # review_id required
    code, body = _post("/api/inbox/hunk/revise",
                       {"review_id": "rev_nope", "replacement": "x"})
    assert code == 404
    code, body = _get("/api/inbox/detail", {"review_id": "rev_nope"})
    assert code == 404 and body["ok"] is False


def test_inbox_gui_route_without_project_returns_empty_snapshot(gui_root,
                                                                monkeypatch):
    core.STATE.root = None
    code, body = _get("/api/inbox")
    assert code == 200 and body["ok"] is True
    assert body["total"] == 0 and body["lazy"] is True
    code, body = _get("/api/inbox/detail", {"id": "R1"})
    assert code == 200 and body["ok"] is False


def test_invariant7_project_inbox_inside_sidebar_never_a_second_topbar():
    src = (STATIC / "views" / "sessions.js").read_text(encoding="utf-8")
    start = src.index("function SessionsSidebar(")
    tail = src[start:]
    assert "<${ProjectInboxPanel} />" in tail[:8000], \
        "ProjectInboxPanel must render inside the existing SessionsSidebar"
    # The inbox panel itself adds no topbar chrome (Invariant 7).
    panel_start = src.index("function ProjectInboxPanel(")
    panel_end = src.index("\nfunction ", panel_start + 10)
    panel = src[panel_start:panel_end]
    assert 'class="inbox-panel"' in panel
    assert "topbar" not in panel.lower()
    # CSS: the WP-9902 inbox block defines sidebar-section styles only
    # (comments aside, no topbar rule is introduced).
    css = (STATIC / "styles" / "components.css").read_text(encoding="utf-8")
    assert ".inbox-panel" in css and ".cmp-panel" in css
    inbox_css = css[css.index("/* WP-9902: unified Project Inbox"):
                    css.index("/* WP-9902: side-by-side")]
    inbox_css_rules = re.sub(r"/\*.*?\*/", "", inbox_css, flags=re.S)
    assert "topbar" not in inbox_css_rules.lower()


# ===========================================================================
# 2. Silence by Default
# ===========================================================================
def test_notification_classification_silence_by_default():
    nc = supervision.notification_category
    # Routine progress stays silent.
    for event in ("progress", "heartbeat", "tick", "started", "poll",
                  "observed", "status", "log", "queued"):
        assert nc(event) == supervision.ROUTINE_PROGRESS, event
    # Only the three attention categories may notify.
    assert nc("done") == supervision.ACTIONABLE_RESULT
    assert nc("complete") == supervision.ACTIONABLE_RESULT
    assert nc("permission") == supervision.BLOCKING_JUDGMENT
    assert nc("approval") == supervision.BLOCKING_JUDGMENT
    assert nc("failed") == supervision.HARD_STOP
    assert nc("budget") == supervision.HARD_STOP
    # Unknown events are silent unless they explicitly declare themselves.
    assert nc("weird-unknown-event") == supervision.ROUTINE_PROGRESS
    assert nc("weird", {"actionable": True}) == supervision.ACTIONABLE_RESULT
    # Payload overrides.
    assert nc("done", {"routine": True}) == supervision.ROUTINE_PROGRESS
    assert nc("whatever", {"blocking": True}) == supervision.BLOCKING_JUDGMENT
    assert nc("whatever", {"hard_stop": True}) == supervision.HARD_STOP
    assert nc("whatever", {"fatal": True}) == supervision.HARD_STOP
    assert nc("whatever", {"status": "failed"}) == supervision.HARD_STOP

    cls = supervision.classify_notification("progress")
    assert cls["category"] == supervision.ROUTINE_PROGRESS
    assert cls["suppressed"] is True and cls["notify"] is False
    assert cls["actionable"] is False
    cls2 = supervision.classify_notification("done")
    assert cls2["notify"] is True and cls2["suppressed"] is False

    assert supervision.should_notify("progress") is False
    assert supervision.should_notify("done") is True
    assert supervision.should_notify("permission") is True
    assert supervision.should_notify("failed") is True
    assert supervision.should_notify("budget") is True
    # notify.py shares the exact same policy.
    assert notify.should_notify("progress") is False
    assert notify.should_notify("done") is True
    assert notify.notification_category("failed") == supervision.HARD_STOP
    assert supervision.SILENCE_BY_DEFAULT is True


def test_notify_dispatch_suppresses_routine_emits_only_attention(cfg):
    cfg.notify_desktop = False
    cfg.notify_bell = False
    cfg.notify_gui = True
    cfg.notify_webhook_url = ""
    seen: list[dict] = []

    def sink(payload):
        seen.append(payload)

    # Routine progress never reaches ANY channel (gui/desktop/bell/webhook).
    for event in ("progress", "observed", "status", "started", "heartbeat"):
        out = notify.dispatch(cfg, notify.make_notification(event, "chatter"),
                              gui_sink=sink)
        assert set(out.values()) == {"skipped"}, (event, out)
    assert seen == []

    # Actionable result / blocking judgment / hard stop DO emit.
    for event in ("done", "permission", "failed", "budget"):
        seen.clear()
        out = notify.dispatch(cfg, notify.make_notification(event, ""),
                              gui_sink=sink)
        assert out["gui"] == "sent", (event, out)
        assert len(seen) == 1 and seen[0]["event"] == event
        assert out["desktop"] == "skipped" and out["bell"] == "skipped"
        assert out["webhook"] == "skipped"


def test_scheduler_finalize_stays_silent_for_observed_and_busy(tmp_path,
                                                               cfg,
                                                               monkeypatch):
    cfg.notify_desktop = False
    cfg.notify_bell = False
    cfg.notify_gui = True
    cfg.notify_webhook_url = ""
    dispatched: list[str] = []
    real_dispatch = notify.dispatch

    def spy(c, note, **kw):
        dispatched.append(note.event)
        return real_dispatch(c, note, **kw)

    monkeypatch.setattr(scheduler.notify, "dispatch", spy)
    # An observed (routine) trigger outcome never notifies.
    outcome = scheduler._finalize(cfg, tmp_path, {
        "event": "observed", "error": "", "cost_usd": 0.0}, "ses_x")
    assert outcome["notify"]
    assert set(outcome["notify"].values()) == {"skipped"}
    # A busy project is likewise silent (not an attention category).
    outcome = scheduler._finalize(cfg, tmp_path, {
        "event": "busy", "error": "", "cost_usd": 0.0}, "ses_x")
    assert set(outcome["notify"].values()) == {"skipped"}
    assert "observed" in dispatched and "busy" in dispatched


# ===========================================================================
# 3. Observe mode — zero side effects
# ===========================================================================
def test_supervision_observe_store_lives_outside_the_project(tmp_path):
    from pedacito import config as config_mod
    state_dir = Path(config_mod.USER_STATE_DIR)
    store = _observe_store()
    assert store == state_dir / "supervision" / "observe.json"
    assert not store.is_relative_to(tmp_path)


def test_watcher_watch_once_defaults_to_observe_zero_side_effects(tmp_path,
                                                                  cfg):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    before = _fingerprint(root)
    calls: list[str] = []

    def runner(workdir, task, c, **kw):
        calls.append(task)
        return {"ok": True, "output": "", "cost_usd": 0.0}

    rule = watcher.WatchRule("w", str(root), ("*.py",), (), "run tests")
    seq = iter([{"a.py": (1, 1)}, {"a.py": (2, 2)}])
    out = watcher.watch_once(rule, cfg, runner=runner,
                             _sleep=lambda s: None,
                             _snapshot=lambda *a, **k: next(seq))
    assert out["fired"] is True
    assert out["mode"] == supervision.OBSERVE_MODE
    outcome = out["outcome"]
    assert outcome["observed"] is True
    assert outcome["side_effects"] == 0
    assert outcome["cost_usd"] == 0.0
    assert outcome["worktree"] is None
    assert calls == []                       # runner NOT called
    # Zero project mutations: no files, no .pedacito, nothing else.
    assert _fingerprint(root) == before
    assert not (root / ".pedacito").exists()
    # The proposed trigger is durably logged in the (isolated) user state.
    rows = supervision.observe_log()
    assert len(rows) == 1
    row = rows[0]
    assert row["trigger_id"] == "watcher:w"
    assert row["trigger_kind"] == "watcher"
    assert row["side_effects"] == 0
    assert row["executed"] is False
    assert "run tests" in row["proposed_action"] or "run tests" in row["task"]
    assert _observe_store().is_file()


def test_watcher_observe_leaves_git_state_untouched(tmp_path, cfg):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    root = tmp_path / "repo"
    root.mkdir()
    _init_git_repo(root)
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    # A dirty user edit is exactly what observe mode must never stash/carry.
    (root / "a.txt").write_text("user edit\n", encoding="utf-8")
    worktrees_before = _git(root, "worktree", "list", "--porcelain").stdout
    stashes_before = _git(root, "stash", "list").stdout

    def runner(workdir, task, c, **kw):
        raise AssertionError("observe mode must never run the task")

    rule = watcher.WatchRule("w", str(root), ("*.txt",), (), "handle edit")
    seq = iter([{"a.txt": (1, 1)}, {"a.txt": (2, 2)}])
    out = watcher.watch_once(rule, cfg, runner=runner,
                             _sleep=lambda s: None,
                             _snapshot=lambda *a, **k: next(seq))
    assert out["mode"] == supervision.OBSERVE_MODE
    assert out["outcome"]["side_effects"] == 0
    # Git state untouched: no stash, no new worktree, dirty edit preserved.
    assert _git(root, "stash", "list").stdout == stashes_before
    assert _git(root, "worktree", "list", "--porcelain").stdout == \
        worktrees_before
    assert (root / "a.txt").read_text(encoding="utf-8") == "user edit\n"
    status = _git(root, "status", "--porcelain")
    assert "a.txt" in status.stdout          # still dirty, uncommitted
    rows = supervision.observe_log(trigger_kind="watcher")
    assert rows and rows[0]["side_effects"] == 0


def test_scheduler_run_due_defaults_to_observe_then_promotes_to_active(
        tmp_path, cfg, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    before = _fingerprint(root)
    spec = scheduler.ScheduleSpec("s1", "* * * * *", str(root), "task text")
    calls: list[str] = []

    def runner(workdir, task, c, **kw):
        calls.append(task)
        return {"ok": True, "output": "ok", "cost_usd": 0.01}

    # Default (no explicit trigger_mode): observe — log only, zero effects.
    out = scheduler.run_due(spec, cfg, datetime(2026, 1, 1, 12, 0),
                            runner=runner)
    assert out["observed"] is True
    assert out["mode"] == supervision.OBSERVE_MODE
    assert out["side_effects"] == 0
    assert out["cost_usd"] == 0.0
    assert out["worktree"] is None
    assert out["notify"] == {}
    assert calls == []
    assert _fingerprint(root) == before
    assert not (root / ".pedacito").exists()   # no lock, no state dir
    rows = supervision.observe_log(trigger_kind="scheduler")
    assert rows and rows[0]["trigger_id"] == "scheduler:s1"

    # Owner promotion flips exactly this trigger to active execution.
    promoted = supervision.promote_trigger("scheduler:s1", kind="scheduler",
                                           by="owner")
    assert promoted["ok"] is True and promoted["mode"] == supervision.ACTIVE_MODE
    assert supervision.trigger_mode("scheduler:s1",
                                    kind="scheduler") == supervision.ACTIVE_MODE

    monkeypatch.setattr(scheduler.sandbox, "enforce_unattended_gate",
                        lambda *a, **k: None)
    cfg.notify_desktop = False
    cfg.notify_bell = False
    cfg.notify_gui = False
    cfg.notify_webhook_url = ""
    out2 = scheduler.run_due(spec, cfg, datetime(2026, 1, 1, 12, 0),
                             runner=runner)
    assert out2["ok"] is True
    assert out2["event"] == "done"
    assert calls == ["task text"]              # runner ran once, active
    # Explicit on-demand observe still works after promotion.
    out3 = scheduler.run_due(spec, cfg, datetime(2026, 1, 1, 12, 0),
                             runner=runner, trigger_mode="observe")
    assert out3["observed"] is True
    assert calls == ["task text"]              # observe never re-runs


def test_supervision_store_never_mutates_the_project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    before = _fingerprint(root)
    supervision.record_observe("watcher:w1", trigger_kind="watcher",
                               project=root, task="t",
                               proposed_action="run t")
    supervision.record_observe("scheduler:s1", trigger_kind="scheduler",
                               project=root, task="t2")
    status = supervision.supervision_status(root=root)
    assert status["ok"] is True
    assert status["side_effects"] == 0
    assert status["silence_by_default"] is True
    assert status["suppressed_categories"] == [supervision.ROUTINE_PROGRESS]
    assert status["notify_categories"] == [supervision.ACTIONABLE_RESULT,
                                           supervision.BLOCKING_JUDGMENT,
                                           supervision.HARD_STOP]
    assert status["observe_count"] == 2
    assert supervision.trigger_mode("watcher:w1", kind="watch") == \
        supervision.OBSERVE_MODE
    assert _fingerprint(root) == before
    assert not (root / ".pedacito").exists()


def test_supervision_gui_routes_status_promote_observe(gui_root, monkeypatch):
    from pedacito import config as config_mod
    state = gui_root / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)

    code, body = _get("/api/supervision/status")
    assert code == 200 and body["ok"] is True
    assert body["default_mode"] == supervision.OBSERVE_MODE
    assert body["mode"] == supervision.OBSERVE_MODE
    assert body["observe_mode_default"] is True
    assert body["silence_by_default"] is True
    assert body["supervision"]["default_mode"] == supervision.OBSERVE_MODE

    # One logged proposal shows up in the log routes.
    supervision.record_observe("watcher:w1", trigger_kind="watcher",
                               task="t", proposed_action="run t")
    code, body = _get("/api/supervision/log")
    assert code == 200 and body["count"] == 1
    assert body["records"][0]["trigger_id"] == "watcher:w1"

    # The promote alias refuses a blanket promotion without confirm ...
    code, body = _post("/api/supervision/promote", {})
    assert code == 400 and body["ok"] is False
    # ... and accepts the explicit confirmation.
    code, body = _post("/api/supervision/promote", {"confirm": True})
    assert code == 200 and body["ok"] is True
    assert body["supervision"]["default_mode"] == supervision.ACTIVE_MODE
    code, body = _get("/api/supervision/status")
    assert body["default_mode"] == supervision.ACTIVE_MODE

    # A specific trigger promotes on its own.
    code, body = _post("/api/supervision",
                       {"action": "promote", "trigger_id": "watcher:w9",
                        "kind": "watch"})
    assert code == 200 and body["ok"] is True
    assert supervision.trigger_mode("watcher:w9", kind="watch") == \
        supervision.ACTIVE_MODE

    # Demote back to observe through the generic mode action.
    code, body = _post("/api/supervision",
                       {"action": "mode", "trigger_id": "*",
                        "mode": supervision.OBSERVE_MODE})
    assert code == 200 and body["ok"] is True
    code, body = _get("/api/supervision/status")
    assert body["default_mode"] == supervision.OBSERVE_MODE

    # Observe-log + status through the generic GET, unknown action refused.
    code, body = _get("/api/supervision", {"action": "log"})
    assert code == 200 and body["count"] >= 1
    code, body = _post("/api/supervision", {"action": "nope"})
    assert code == 400 and body["ok"] is False
    code, body = _post("/api/supervision",
                       {"action": "promote"})
    assert code == 400  # trigger_id required


# ===========================================================================
# 4. Chain of Recall
# ===========================================================================
def test_chain_of_recall_compact_summary_with_lazy_pointers():
    summary = supervision.chain_of_recall("S" * 500, kind="approval",
                                          item_id="approval:ses:rev")
    assert summary["compact"] is True and summary["lazy"] is True
    assert len(summary["summary"]) <= 200
    ref = summary["detail_ref"]
    assert ref["lazy"] is True and ref["loaded"] is False
    assert ref["kind"] == "approval"
    assert summary["pointers"]["detail"] is ref
    ptr = supervision.make_pointer("log", "ses:log",
                                   hint="load on demand")
    assert ptr["lazy"] is True and ptr["loaded"] is False
    assert supervision.compact_summary("x", kind="k")["compact"] is True


def test_chain_of_recall_detail_loads_full_trace_only_on_request(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    sid = "ses_wp9902b_cor"
    with session_store.SessionStore(root) as store:
        store.create_session(session_id=sid, title="cor", mode="chat")
        store.append_turn(sid, "user", "turn one")
        store.append_turn(sid, "assistant", "turn two")
    queue, staged = _stage_durable(
        root, "ses_wp9902b_cor2", task="recall",
        diffs=[_fd("a.py", "x = 1\n", "x = 2\n", clauses=("R1",))])
    queue.close()

    snap_blob = json.dumps(inbox.snapshot(root), ensure_ascii=False)
    assert "turn one" not in snap_blob          # no eager turn/event blobs
    det = inbox.detail(root, item_id=f"session:{sid}")
    assert det["ok"] is True
    assert det["side_effects"] == 0
    assert any(t["content"] == "turn one" for t in det["turns"])
    assert det["pointers"]["detail"]["lazy"] is True


def test_gui_and_tui_fetch_full_detail_lazily_never_eagerly():
    sessions_js = (STATIC / "views" / "sessions.js").read_text(encoding="utf-8")
    # loadInbox fetches ONLY the compact snapshot ...
    load_inbox = sessions_js[sessions_js.index("function loadInbox("):
                             sessions_js.index("function toggleInboxPanel(")]
    assert "'/api/inbox'" in load_inbox
    assert "/api/inbox/detail" not in load_inbox
    # ... the full detail loads strictly on card expand, once per card.
    toggle = sessions_js[sessions_js.index("function toggleInboxCard("):
                         sessions_js.index("function loadInboxDetail(")]
    assert "loadInboxDetail(entry)" in toggle
    detail_fn = sessions_js[sessions_js.index("function loadInboxDetail("):
                            sessions_js.index("function inboxPost(")]
    assert "'/api/inbox/detail'" in detail_fn
    # Commands.py: the summary renders snapshot cards; detail is its own
    # explicit lazy command.
    cmds = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    summary_fn = cmds[cmds.index("def _inbox_summary_command("):
                      cmds.index("def _inbox_detail_command(")]
    assert "_inbox_collect" in summary_fn
    assert "detail(" not in summary_fn
    detail_cmd = cmds[cmds.index("def _inbox_detail_command("):
                      cmds.index("def _inbox_locate_command(")]
    assert '"detail"' in detail_cmd or "detail" in detail_cmd
    assert "/inbox detail" in cmds   # the lazy command is documented/registered


# ===========================================================================
# 5. Attempt compare
# ===========================================================================
def test_preview_shows_combined_maximum_spend_ceiling_before_dispatch(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    prev = attempt_compare.preview_attempts(
        root, 2, task="t", max_cost_per_attempt=0.30)
    assert prev["ok"] is True and prev["preview"] is True
    assert prev["dispatched"] is False and prev["side_effects"] == 0
    assert prev["attempt_count"] == 2
    assert prev["combined_max_spend_usd"] == pytest.approx(0.60)
    assert prev["max_spend"] == pytest.approx(0.60)
    assert prev["combined_max_spend"] == pytest.approx(0.60)
    assert prev["per_attempt"] == pytest.approx(0.30)
    assert prev["currency"] == "USD"
    assert prev["within_budget"] is True
    # A combined cap below the worst-case sum refuses BEFORE any dispatch.
    capped = attempt_compare.preview_attempts(
        root, 2, task="t", max_cost_per_attempt=0.30, max_combined_usd=0.50)
    assert capped["refused"] is True
    assert capped["within_budget"] is False
    assert "ceiling" in capped["detail"]
    # run_compare refuses the same way and records nothing.
    out = attempt_compare.run_compare(
        root, 2, task="t", max_cost_per_attempt=0.30, max_combined_usd=0.50)
    assert out["ok"] is False and out["refused"] is True
    assert out["dispatched"] is False and out["side_effects"] == 0
    assert attempt_compare.list_comparisons(root) == []


def test_loopback_attempts_are_isolated_with_separate_cost_tests_interventions(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    before = _fingerprint(root)
    attempts = [
        {"id": "alpha", "changes": {"out.txt": "AAA"}, "cost_usd": 0.01,
         "tests": {"passed": True, "summary": "alpha ok"}, "interventions": 0},
        {"id": "beta", "changes": {"out.txt": "BBB"}, "cost_usd": 0.02,
         "fail": True, "interventions": 2},
    ]
    out = attempt_compare.run_compare(root, attempts, task="compare",
                                      max_cost_per_attempt=0.50)
    assert out["ok"] is True
    cid = out["compare_id"]
    assert out["run_id"] == cid          # GUI drawer field resolution
    rows = {a["attempt_id"]: a for a in out["attempts"]}
    assert set(rows) == {"alpha", "beta"}
    alpha, beta = rows["alpha"], rows["beta"]
    assert alpha["ok"] is True and alpha["status"] == "ok"
    assert alpha["cost_usd"] == pytest.approx(0.01)
    assert alpha["test_results"]["passed"] is True
    assert alpha["interventions"] == 0
    assert beta["ok"] is False and beta["status"] == "failed"
    assert beta["cost_usd"] == pytest.approx(0.02)
    assert beta["interventions"] == 2
    assert beta["test_results"]["passed"] is False
    assert out["combined_cost_usd"] == pytest.approx(0.03)
    assert out["combined_max_spend_usd"] == pytest.approx(1.00)
    # Side-by-side columns exist for every attempt.
    assert {r["attempt_id"] for r in out["side_by_side"]} == {"alpha", "beta"}
    # Isolation: every attempt ran in its own boundary, root untouched.
    assert all(a["isolation"]["isolated"] is True for a in out["attempts"])
    assert out["side_effects"]["project_root_modified"] is False
    assert _fingerprint(root) == before
    assert not (root / "out.txt").exists()
    # Durable history keeps the pre-dispatch preview + budget boundaries.
    rec = attempt_compare.load_comparison(root, cid)
    assert rec["preview_before_dispatch"]["combined_max_spend_usd"] == \
        pytest.approx(1.00)
    assert rec["budget_boundaries"][0]["preserved"] is True
    assert rec["selected_attempt_id"] == ""


def test_select_winner_preserves_attempts_history_and_budget(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    before = _fingerprint(root)
    attempts = [{"id": "a1", "changes": {"f1.txt": "1"}, "cost_usd": 0.01},
                {"id": "a2", "changes": {"f2.txt": "2"}, "cost_usd": 0.02}]
    out = attempt_compare.run_compare(root, attempts, task="t")
    cid = out["compare_id"]

    sel = attempt_compare.select_winner(root, cid, "a1", note="first pick")
    assert sel["ok"] is True
    assert sel["selected_attempt_id"] == "a1"
    assert len(sel["selection_history"]) == 1
    assert sel["selection_history"][0]["previous_attempt_id"] == ""
    assert len(sel["attempts"]) == 2          # both attempts kept
    assert sel["combined_max_spend_usd"] == pytest.approx(out[
        "combined_max_spend_usd"])
    # Re-selecting keeps the full selection history (append-only).
    sel2 = attempt_compare.select_winner(root, cid, "a2")
    assert sel2["selected_attempt_id"] == "a2"
    assert len(sel2["selection_history"]) == 2
    assert sel2["selection_history"][1]["previous_attempt_id"] == "a1"
    assert len(sel2["attempts"]) == 2
    rec = attempt_compare.load_comparison(root, cid)
    assert rec["status"] == "selected"
    assert rec["budget_boundaries"][0]["preserved"] is True
    assert _fingerprint(root) == before       # selection never touches root

    # Bad input is refused honestly.
    bad = attempt_compare.select_winner(root, "cmp_missing", "a1")
    assert bad["ok"] is False
    bad2 = attempt_compare.select_winner(root, cid, "nope")
    assert bad2["ok"] is False and "unknown attempt" in bad2["detail"]


def test_verified_integrate_never_modifies_root_without_apply(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    before = _fingerprint(root)
    attempts = [{"id": "alpha", "changes": {"out.txt": "AAA"},
                 "tests": {"passed": True}, "cost_usd": 0.01},
                {"id": "beta", "changes": {"out.txt": "BBB"},
                 "tests": {"passed": False}, "cost_usd": 0.02}]
    out = attempt_compare.run_compare(root, attempts, task="t")
    cid = out["compare_id"]

    res = attempt_compare.integrate(root, cid, "alpha", apply=False,
                                    verify=True)
    assert res["ok"] is True
    assert res["status"] == "verified"
    assert res["applied"] is False
    assert res["verified"] is True
    assert res["history_preserved"] is True
    assert res["budget_boundaries_preserved"] is True
    assert _fingerprint(root) == before
    assert not (root / "out.txt").exists()
    rec = attempt_compare.load_comparison(root, cid)
    assert len(rec["integration_requests"]) == 1
    assert rec["integration_requests"][0]["status"] == "verified"
    # Both attempts and the selection state survive the integration request.
    assert len(rec["attempts"]) == 2

    # A FAILED attempt cannot pass verification — honest refusal, root intact.
    bad = attempt_compare.integrate(root, cid, "beta", apply=False,
                                    verify=True)
    assert bad["ok"] is False
    assert bad["status"] == "verification_failed"
    assert bad["applied"] is False
    assert _fingerprint(root) == before


def test_integrate_apply_with_user_edit_conflict_preserves_user_edits(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    attempts = [{"id": "alpha", "changes": {"out.txt": "AAA"},
                 "tests": {"passed": True}, "cost_usd": 0.01}]
    out = attempt_compare.run_compare(root, attempts, task="t")
    cid = out["compare_id"]

    # The user edits the same path after the attempt ran.
    (root / "out.txt").write_text("USER EDIT\n", encoding="utf-8")
    res = attempt_compare.integrate(root, cid, "alpha", apply=True,
                                    verify=True)
    assert res["ok"] is False
    assert res["status"] == "conflict"
    assert res["applied"] is False
    assert "out.txt" in res["conflicts"]
    # User edits are preserved byte-for-byte; history grows append-only.
    assert (root / "out.txt").read_text(encoding="utf-8") == "USER EDIT\n"
    rec = attempt_compare.load_comparison(root, cid)
    assert len(rec["integration_requests"]) == 1
    assert rec["integration_requests"][0]["status"] == "conflict"
    assert len(rec["attempts"]) == 1
    assert rec["selected_attempt_id"] == ""

    # Without a conflicting user edit the same apply integrates cleanly.
    (root / "out.txt").unlink()
    out2 = attempt_compare.run_compare(root, attempts, task="t")
    cid2 = out2["compare_id"]
    res2 = attempt_compare.integrate(root, cid2, "alpha", apply=True,
                                     verify=True)
    assert res2["ok"] is True
    assert res2["status"] == "applied"
    assert res2["applied"] is True
    assert (root / "out.txt").read_text(encoding="utf-8") == "AAA"
    rec2 = attempt_compare.load_comparison(root, cid2)
    assert rec2["status"] == "integrated"
    assert len(rec2["attempts"]) == 1
    assert len(rec2["integration_requests"]) == 1
    assert rec2["budget_boundaries"][0]["preserved"] is True


def test_attempt_compare_gui_routes_preview_dispatch_select_integrate_status(
        gui_root):
    root = gui_root
    # Preview: combined ceiling before anything dispatches.
    code, body = _post("/api/attempt-compare/preview",
                       {"prompt": "t", "attempts": 2,
                        "max_cost_per_attempt": 0.25})
    assert code == 200 and body["ok"] is True
    assert body["combined_max_spend_usd"] == pytest.approx(0.50)
    assert body["max_spend"] == pytest.approx(0.50)
    assert body["dispatched"] is False

    # Dispatch refuses without the acknowledged ceiling ...
    code, body = _post("/api/attempt-compare/dispatch",
                       {"prompt": "t", "attempts": 2})
    assert code == 400 and body["ok"] is False
    assert "acknowledged" in body["detail"]
    code, body = _post("/api/attempt-compare/dispatch",
                       {"prompt": "t", "attempts": 2, "confirmed": True})
    assert code == 400  # ceiling_ack still missing
    # ... and the generic action route enforces the SAME gate (no bypass).
    code, body = _post("/api/attempt-compare",
                       {"action": "run", "prompt": "t", "attempts": 2})
    assert code == 400 and body["ok"] is False
    code, body = _post("/api/attempt-compare",
                       {"action": "dispatch", "prompt": "t", "attempts": 2,
                        "confirmed": True, "ceiling_ack": True})
    # With both flags the generic route dispatches too.
    assert code == 200 and body["ok"] is True
    cid_generic = body["compare_id"]
    assert body["run_id"] == cid_generic

    # Acknowledged dispatch on the dedicated route runs isolated attempts.
    before = _fingerprint(root)
    code, body = _post("/api/attempt-compare/dispatch", {
        "prompt": "t", "attempts": 2, "confirmed": True, "ceiling_ack": True,
        "max_cost_per_attempt": 0.25})
    assert code == 200 and body["ok"] is True
    cid = body["compare_id"]
    assert body["run_id"] == cid
    assert len(body["attempts"]) == 2
    assert _fingerprint(root) == before       # attempts stay isolated

    # Select keeps history; missing/unknown input is refused honestly.
    code, body = _post("/api/attempt-compare/select",
                       {"compare_id": cid, "attempt_id": "attempt-1"})
    assert code == 200 and body["ok"] is True
    assert body["selected_attempt_id"] == "attempt-1"
    assert len(body["attempts"]) == 2
    code, body = _post("/api/attempt-compare/select", {"compare_id": cid})
    assert code == 400 and body["ok"] is False
    code, body = _post("/api/attempt-compare/select",
                       {"compare_id": "cmp_nope", "attempt_id": "attempt-1"})
    assert code == 404 and body["ok"] is False

    # Verified integrate (apply defaults false) never touches the root.
    code, body = _post("/api/attempt-compare/integrate",
                       {"compare_id": cid, "attempt_id": "attempt-1",
                        "verified": True})
    assert code == 200 and body["ok"] is True
    assert body["applied"] is False
    assert body["status"] in ("verified", "unverified")
    assert _fingerprint(root) == before
    code, body = _post("/api/attempt-compare/integrate", {})
    assert code == 400 and body["ok"] is False

    # Status: one record by run_id, honest 404 for unknown ids, history list.
    code, body = _get("/api/attempt-compare/status", {"run_id": cid})
    assert code == 200 and body["ok"] is True
    assert body["run_id"] == cid
    assert body["compare_id"] == cid
    assert len(body["attempts"]) == 2
    code, body = _get("/api/attempt-compare/status", {"run_id": "cmp_nope"})
    assert code == 404 and body["ok"] is False
    code, body = _get("/api/attempt-compare")
    assert code == 200 and body["ok"] is True
    ids = {r["compare_id"] for r in body["comparisons"]}
    assert cid in ids and cid_generic in ids

    # Unknown generic action is refused.
    code, body = _post("/api/attempt-compare", {"action": "nope"})
    assert code == 400 and body["ok"] is False


def test_attempt_compare_dispatch_refuses_over_ceiling(gui_root):
    code, body = _post("/api/attempt-compare/dispatch", {
        "prompt": "t", "attempts": 2, "confirmed": True, "ceiling_ack": True,
        "max_cost_per_attempt": 0.30, "max_combined_usd": 0.50})
    assert code == 409 and body["ok"] is False
    assert body["refused"] is True
    assert attempt_compare.list_comparisons(gui_root) == []


def _cli_json(capsys) -> dict:
    """The single JSON object a `--json` CLI command printed."""
    out = capsys.readouterr().out
    try:
        return json.loads(out)
    except ValueError:
        pass
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    raise AssertionError(f"no JSON in CLI output: {out!r}")


def test_cli_inbox_compare_supervision_json_smoke(tmp_path, capsys):
    from pedacito.cli import dispatch as cli_dispatch
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    queue, staged = _stage_durable(
        root, "ses_wp9902b_cli", task="cli review",
        diffs=[_fd("a.py", "x = 1\n", "x = 2\n", clauses=("R1",))])
    queue.close()

    # compare preview --json: combined ceiling before dispatch.
    rc = cli_dispatch.main(["compare", "preview", "--root", str(root),
                            "--count", "2", "--max-cost", "0.10", "--json"])
    assert rc == 0
    payload = _cli_json(capsys)
    assert payload["ok"] is True and payload["preview"] is True
    assert payload["combined_max_spend_usd"] == pytest.approx(0.20)
    assert payload["dispatched"] is False

    # compare preview over a combined cap refuses honestly (exit 1).
    rc = cli_dispatch.main(["compare", "preview", "--root", str(root),
                            "--count", "2", "--max-cost", "0.10",
                            "--max-combined", "0.15", "--json"])
    assert rc == 1
    payload = _cli_json(capsys)
    assert payload["refused"] is True and payload["within_budget"] is False

    # inbox locate --json finds the failed requirement from durable state.
    rc = cli_dispatch.main(["inbox", "locate", "R1", "--root", str(root),
                            "--json"])
    assert rc == 0
    payload = _cli_json(capsys)
    assert payload["ok"] is True and payload["found"] is True
    assert payload["requirement_id"] == "R1"
    assert payload["hunk_ids"]

    # inbox list --json renders the compact snapshot.
    rc = cli_dispatch.main(["inbox", "list", "--root", str(root), "--json"])
    assert rc == 0
    payload = _cli_json(capsys)
    assert payload["ok"] is True and payload["lazy"] is True
    assert payload["counts"]["approvals"] >= 1

    # supervision status --json: observe is the default.
    rc = cli_dispatch.main(["supervision", "status", "--root", str(root),
                            "--json"])
    assert rc == 0
    payload = _cli_json(capsys)
    assert payload["ok"] is True
    assert payload["default_mode"] == supervision.OBSERVE_MODE
    assert payload["side_effects"] == 0


# ===========================================================================
# 6. Side-by-side UI/static checks + 7-locale parity
# ===========================================================================
def test_attempt_compare_panel_mounted_in_git_dialog_collapsed_with_ack():
    src = (STATIC / "views" / "review.js").read_text(encoding="utf-8")
    # Mounted inside the Git / Power Options drawer (openGitDialog), after the
    # Issue-to-PR panel — never on the default screen.
    dialog_start = src.index("function openGitDialog(")
    dialog_end = src.index("function openCheckpointsDialog(")
    dialog = src[dialog_start:dialog_end]
    assert "body.appendChild(attemptComparePanel());" in dialog
    assert src.count("attemptComparePanel()") == 2   # def + single mount
    # Collapsed by default: <details> starts closed and loads on open only.
    state_block = src[src.index("const compareState = {"):
                      src.index("function compareField(")]
    assert "open: false" in state_block
    panel = src[src.index("function attemptComparePanel("):
                src.index("function openGitDialog(")]
    assert "h('details', { class: 'cmp-panel' })" in panel
    assert "box.open = !!compareState.open;" in panel
    assert "if (box.open && !compareState.loaded && !compareState.busy)" \
        in panel
    # Combined ceiling is previewed and ACKNOWLEDGED before dispatch.
    assert "gui.compare.ceiling" in panel
    assert "gui.compare.ack" in panel
    assert "disabled: !compareState.ceilingAck || compareState.busy" in panel
    assert "confirmed: true, ceiling_ack: true" in panel
    # The dispatch request only goes out after the ack gate.
    assert "'/api/attempt-compare/preview'" in panel
    assert "'/api/attempt-compare/dispatch'" in panel
    assert panel.index("'/api/attempt-compare/preview'") < \
        panel.index("'/api/attempt-compare/dispatch'")
    # Winner selection + verified integration routes are wired.
    assert "'/api/attempt-compare/select'" in panel
    assert "'/api/attempt-compare/integrate'" in panel
    assert "'/api/attempt-compare/status?run_id='" in panel


def _catalog(code: str) -> dict:
    data = json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))
    assert isinstance(data, dict), code
    return data


_NEW_KEY_RE = re.compile(
    r"['\"]((?:gui\.inbox|gui\.compare|tui\.inbox)\.[A-Za-z0-9_]+)['\"]")


def _referenced_new_keys() -> dict[str, set[str]]:
    keys = {"gui.inbox": set(), "gui.compare": set(), "tui.inbox": set()}
    for rel in ("views/sessions.js", "views/review.js"):
        src = (STATIC / rel).read_text(encoding="utf-8")
        for key in _NEW_KEY_RE.findall(src):
            keys[".".join(key.split(".")[:2])].add(key)
    tui_src = (ROOT / "pedacito" / "tui" / "commands.py").read_text(
        encoding="utf-8")
    for key in _NEW_KEY_RE.findall(tui_src):
        keys[".".join(key.split(".")[:2])].add(key)
    return keys


_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def test_wp9902b_new_keys_exist_in_all_seven_locales():
    referenced = _referenced_new_keys()
    # The exact inventory the plan mandates (collected from source).
    assert len(referenced["gui.inbox"]) == 41
    assert len(referenced["gui.compare"]) == 24
    assert len(referenced["tui.inbox"]) == 44
    all_keys = sorted(set().union(*referenced.values()))
    assert len(all_keys) == 109
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en = catalogs["en"]
    missing: list[tuple[str, str]] = []
    for key in all_keys:
        for code in UI_CODES:
            val = catalogs[code].get(key)
            if not (isinstance(val, str) and val.strip()):
                missing.append((key, code))
    assert not missing, f"missing locale strings: {missing[:12]}"
    # Placeholder names match English per key (a11y/i18n suite rule).
    mismatched = [
        (key, sorted(set(_PLACEHOLDER.findall(en[key]))),
         sorted(set(_PLACEHOLDER.findall(catalogs[code][key]))))
        for key in all_keys
        for code in UI_CODES
        if set(_PLACEHOLDER.findall(en[key]))
        != set(_PLACEHOLDER.findall(catalogs[code][key]))
    ]
    assert not mismatched, mismatched
    # i18n.t resolves every key in every language (never falls back to raw).
    from pedacito import i18n
    for key in all_keys:
        for code in UI_CODES:
            out = i18n.t(key, lang=code)
            assert out != key and out.strip(), (key, code)


def test_locale_catalogs_keep_identical_key_sets_after_wp9902b():
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en = catalogs["en"]
    assert len(en) >= 3179
    for code in UI_CODES[1:]:
        assert set(catalogs[code]) == set(en), {
            "missing": sorted(set(en) - set(catalogs[code]))[:10],
            "extra": sorted(set(catalogs[code]) - set(en))[:10],
        }


def test_run_id_alias_keeps_gui_field_resolution_working(tmp_path):
    """Regression: review.js resolves the run id via run_id/id/comparison_id;
    the backend responses must carry run_id or select/integrate would send an
    empty run id (400)."""
    root = tmp_path / "proj"
    root.mkdir()
    out = attempt_compare.run_compare(
        root, [{"id": "x1", "changes": {"f.txt": "1"}, "cost_usd": 0.01}],
        task="t")
    assert out["run_id"] == out["compare_id"]
    status = attempt_compare.compare_status(root, out["compare_id"])
    assert status["run_id"] == out["compare_id"]
    sel = attempt_compare.select_winner(root, out["compare_id"], "x1")
    assert sel["ok"] is True
    assert sel["record"]["compare_id"] == out["compare_id"]