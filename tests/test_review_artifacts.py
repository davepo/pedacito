"""WP-5203: interactive review artifacts (sanitize, generate, persist, serve)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import artifacts, review  # noqa: E402
from pedacito.gui import core  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: E402,F401  (pytest re-export)

SECRET = "ghp_1a2B3c4D5e6F7g8H9i0J1k2L3m4N5o6P7q8R"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def gui(_shared_gui):  # noqa: F811  (re-export the fixture imported above)
    return _shared_gui


def _diff(rel, added, removed, hunks=()):
    return review.FileDiff(rel=rel, rows=[], added=added, removed=removed,
                           sha="", after_text="", message="", hunks=list(hunks))


def _hunk(index, a_start, added, removed):
    return review.Hunk(index=index, a_start=a_start, a_count=1, b_start=a_start,
                       b_count=1, added=added, removed=removed)


# --- ids ------------------------------------------------------------------

@pytest.mark.parametrize("good", ["diff_heatmap-1", "coverage.v2", "a-b_c.d"])
def test_valid_artifact_ids(good):
    assert artifacts.validate_artifact_id(good) == good


@pytest.mark.parametrize("bad", [
    "", "../escape", "a/b", "a\\b", "CON", "nul.txt", "com1", "lpt9.json",
    ".hidden", "trailing.", "x..y", "a b", "x" * 129, "name;rm",
])
def test_invalid_artifact_ids_are_refused(bad):
    with pytest.raises(ValueError):
        artifacts.validate_artifact_id(bad)


# --- sanitize ------------------------------------------------------------

RAW = (
    '<html><head><link rel="stylesheet" href="https://cdn.example.com/x.css">'
    '<style>@import url(https://x.example/a.css); p{background:url(https://y.example/b.png)}</style>'
    '<script src="https://cdn.example.com/x.js"></script>'
    '<iframe src="https://evil.example/frame"></iframe>'
    '</head><body><p>ok</p>'
    '<img src="https://tracker.example/p.png">'
    '<a href="https://docs.example/guide">docs</a>'
    '<svg><image href="https://z.example/i.png"/></svg>'
    f'<pre>token {SECRET}</pre></body></html>'
)


def test_sanitize_strips_external_resources_and_keeps_local_content():
    art = artifacts.sanitize_artifact("html", "Page", RAW)
    body = art.body
    for gone in ("cdn.example.com", "x.example", "y.example", "evil.example",
                 "tracker.example", "z.example", "<script", "<link", "<iframe",
                 "@import"):
        assert gone not in body, gone
    assert "<p>ok</p>" in body
    assert "docs.example" in body, "plain links are navigation, not subresources"
    assert SECRET not in body
    assert art.content_type == "text/html"


def test_sanitize_masks_secrets_and_keeps_title_clean():
    art = artifacts.sanitize_artifact("html", f"title {SECRET}\n", "<p>x</p>")
    assert SECRET not in art.title
    assert "\n" not in art.title


def test_sanitize_strips_unquoted_external_values():
    # Unquoted external http(s)/protocol-relative attribute values must be
    # blanked exactly like their quoted forms.
    raw = ('<img src=http://tracker.example/p.png>'
           '<svg><image href=https://z.example/i.png></svg>'
           '<video poster=//cdn.example/p.jpg></video>'
           '<p>ok</p>')
    art = artifacts.sanitize_artifact("html", "t", raw)
    body = art.body
    for gone in ("tracker.example", "z.example", "cdn.example"):
        assert gone not in body, gone
    assert "<p>ok</p>" in body


def test_save_artifact_re_sanitizes_direct_callers(tmp_path):
    # A caller that constructs a ReviewArtifact directly (bypassing
    # sanitize_artifact) must still not persist unsanitized HTML/SVG.
    root = tmp_path / "proj"
    root.mkdir()
    art = artifacts.ReviewArtifact(
        "html-x", "html", "t", "text/html",
        '<img src=http://tracker.example/p.png><p>ok</p>', 1.0)
    artifacts.save_artifact(root, art)
    stored = artifacts.load_artifact(root, "html-x")
    assert stored is not None
    assert "tracker.example" not in stored.body
    assert "<p>ok</p>" in stored.body


def test_svg_bodies_are_detected_and_typed():
    art = artifacts.sanitize_artifact(
        "diagram", "Arch", '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>')
    assert art.content_type == "image/svg+xml"


def test_bodies_are_capped_at_512_kib():
    big = "<svg>" + "<rect/>" * 120_000 + "</svg>"
    art = artifacts.sanitize_artifact("diagram", "Big", big)
    assert len(art.body.encode("utf-8")) <= artifacts.MAX_BODY_BYTES
    assert art.body.startswith("<svg>")
    assert "truncated to 512 KB" in art.body


def test_empty_bodies_and_unknown_kinds_are_refused():
    with pytest.raises(ValueError):
        artifacts.sanitize_artifact("html", "t", "   ")
    with pytest.raises(ValueError):
        artifacts.sanitize_artifact("script", "t", "<p>x</p>")
    with pytest.raises(ValueError):
        artifacts.sanitize_artifact("html", "t", "<p>x</p>", content_type="text/plain")


# --- generators ------------------------------------------------------------

def test_diff_heatmap_is_self_contained_svg_and_escapes_paths():
    diffs = [
        _diff("src/a<b>.py", 3, 1, [_hunk(0, 5, 3, 1)]),
        _diff("docs/x.md", 0, 2),
    ]
    art = artifacts.build_diff_heatmap(diffs, session_id="ses_1")
    assert art.kind == "diff_heatmap"
    assert art.content_type == "image/svg+xml"
    assert art.session_id == "ses_1"
    assert "a&lt;b&gt;.py" in art.body and "a<b>" not in art.body
    assert "+3" in art.body and "@ line 5" in art.body
    assert "<script" not in art.body and "http://www.w3.org" in art.body
    again = artifacts.build_diff_heatmap(diffs)
    assert again.body == art.body, "same diffs give the same artifact"


def test_empty_diff_heatmap_says_so():
    art = artifacts.build_diff_heatmap([])
    assert "No changes." in art.body


def test_coverage_visual_summarises_modules_and_percent_entries():
    data = {
        "modules": [
            {"name": "pedacito.a", "covered": 8, "total": 10},
            {"name": "pedacito.b", "percent": 50},
        ],
        "files": {"c.py": {"covered": 0, "total": 4}},
    }
    art = artifacts.build_coverage_visual(data)
    assert art.kind == "coverage"
    assert art.content_type == "image/svg+xml"
    overall = round(100 * (8 + 50 + 0) / (10 + 100 + 4), 1)
    assert f"Coverage: {overall}% overall (3 module(s))" in art.body
    assert "8/10 (80.0%)" in art.body
    assert "<script" not in art.body


@pytest.mark.parametrize("bad", [
    {},
    {"modules": [{"name": "x", "covered": 5, "total": 2}]},
    {"modules": [{"name": "x", "percent": 150}]},
    {"modules": [{"covered": 1, "total": 2}]},
    {"files": {"x": "half"}},
    "not a mapping",
])
def test_coverage_visual_rejects_bad_data(bad):
    with pytest.raises(ValueError):
        artifacts.build_coverage_visual(bad)


# --- persistence -----------------------------------------------------------

def test_save_list_load_and_prune_to_the_newest_thirty(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    for i in range(artifacts.KEEP + 2):
        art = artifacts.sanitize_artifact(
            "html", f"t{i}", f"<p>{i}</p>",
            artifact_id=f"html-{i:03d}", created_at=1000.0 + i)
        path = artifacts.save_artifact(root, art)
        assert path == root / ".pedacito" / "artifacts" / f"html-{i:03d}.json"
    listed = artifacts.list_artifacts(root)
    assert len(listed) == artifacts.KEEP
    assert listed[0].artifact_id == f"html-{artifacts.KEEP + 1:03d}"
    assert artifacts.load_artifact(root, "html-000") is None
    loaded = artifacts.load_artifact(root, f"html-{artifacts.KEEP + 1:03d}")
    assert loaded is not None and loaded.body == f"<p>{artifacts.KEEP + 1}</p>"


def test_stored_files_are_json_and_hold_no_secret(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    art = artifacts.sanitize_artifact("html", "p", f"<p>{SECRET}</p>",
                                      artifact_id="html-keep")
    artifacts.save_artifact(root, art)
    text = (root / ".pedacito" / "artifacts" / "html-keep.json").read_text(
        encoding="utf-8")
    payload = json.loads(text)
    assert payload["schema"] == artifacts.SCHEMA
    assert SECRET not in text


def test_save_refuses_traversal_and_unknown_kinds(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    bad_id = artifacts.ReviewArtifact("../escape", "html", "t", "text/html",
                                      "<p>x</p>", 1.0)
    with pytest.raises(ValueError):
        artifacts.save_artifact(root, bad_id)
    bad_kind = artifacts.ReviewArtifact("html-x", "script", "t", "text/html",
                                        "<p>x</p>", 1.0)
    with pytest.raises(ValueError):
        artifacts.save_artifact(root, bad_kind)
    assert artifacts.load_artifact(root, "../escape") is None
    assert artifacts.list_artifacts(root) == []


def test_tampered_or_foreign_files_are_skipped(tmp_path):
    root = tmp_path / "proj"
    store = root / ".pedacito" / "artifacts"
    store.mkdir(parents=True)
    artifacts.save_artifact(root, artifacts.sanitize_artifact(
        "html", "ok", "<p>ok</p>", artifact_id="html-good"))
    (store / "html-mismatch.json").write_text(json.dumps({
        "schema": artifacts.SCHEMA, "artifact_id": "other", "kind": "html",
        "title": "x", "content_type": "text/html", "body": "<p>x</p>",
        "created_at": 1.0}), encoding="utf-8")
    (store / "notes.json").write_text("{not json", encoding="utf-8")
    ids = [item.artifact_id for item in artifacts.list_artifacts(root)]
    assert ids == ["html-good"]


# --- GUI endpoints -----------------------------------------------------------

def _project_with_artifacts(tmp_path):
    root = tmp_path / "site"
    root.mkdir()
    artifacts.save_artifact(root, artifacts.build_diff_heatmap(
        [_diff("a.py", 2, 0)], session_id="ses_1"))
    artifacts.save_artifact(root, artifacts.sanitize_artifact(
        "html", "Notes", "<p>hi</p>", artifact_id="html-notes"))
    core.STATE.root = root
    return root


def test_list_endpoint_returns_metadata_without_bodies(gui, tmp_path):
    _project_with_artifacts(tmp_path)
    status, _hdrs, body = gui.req("GET", "/api/artifacts")
    assert status == 200
    payload = json.loads(body)
    assert payload["ok"] is True
    kinds = {item["kind"] for item in payload["artifacts"]}
    assert kinds == {"diff_heatmap", "html"}
    assert all("body" not in item for item in payload["artifacts"])


def test_view_endpoint_uses_the_opaque_origin_preview_csp(gui, tmp_path):
    root = _project_with_artifacts(tmp_path)
    status, hdrs, body = gui.req("GET", "/api/artifacts/html-notes/view")
    assert status == 200
    headers = {k.lower(): v for k, v in hdrs.items()}
    csp = headers["content-security-policy"]
    directives = [d.strip() for d in csp.split(";")]
    sandbox = [d for d in directives if d.startswith("sandbox")]
    assert sandbox and "allow-scripts" in sandbox[0]
    assert "allow-same-origin" not in sandbox[0]
    assert headers["content-type"].startswith("text/html")
    assert body == b"<p>hi</p>"
    assert "access-control-allow-origin" not in headers
    stored = artifacts.load_artifact(root, "html-notes")
    assert stored is not None


def test_view_endpoint_serves_svg_and_refuses_unknown_ids(gui, tmp_path):
    _project_with_artifacts(tmp_path)
    listed = json.loads(gui.req("GET", "/api/artifacts")[2])["artifacts"]
    svg_id = next(i["artifact_id"] for i in listed if i["kind"] == "diff_heatmap")
    status, hdrs, body = gui.req("GET", f"/api/artifacts/{svg_id}/view")
    assert status == 200
    assert {k.lower(): v for k, v in hdrs.items()}["content-type"].startswith(
        "image/svg+xml")
    assert b"Diff heatmap" in body
    assert gui.req("GET", "/api/artifacts/missing-1/view")[0] == 404
    assert gui.req("GET", "/api/artifacts/..%2Fsecret/view")[0] == 404


def test_artifact_frame_never_gets_same_origin():
    js = (ROOT / "pedacito" / "gui" / "static" / "views" / "artifacts.js").read_text(
        encoding="utf-8")
    tags = re.findall(r"<iframe\b[^>]*>", js, flags=re.S)
    assert len(tags) == 1, tags
    assert 'sandbox="allow-scripts"' in tags[0]
    assert "allow-same-origin" not in tags[0]


def test_review_pane_offers_the_artifacts_tab():
    review_js = (ROOT / "pedacito" / "gui" / "static" / "views" / "review.js").read_text(
        encoding="utf-8")
    assert "ArtifactsPane" in review_js and "ReviewPane" in review_js
    app_js = (ROOT / "pedacito" / "gui" / "static" / "app.js").read_text(encoding="utf-8")
    assert "<${ReviewPane} />" in app_js
    assert "reviewTab: 'diff'" in app_js
