"""WP-5203: `pdc export --include-artifacts` embeds scrubbed review artifacts."""
from __future__ import annotations

import base64
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import artifacts, export, review, sessions  # noqa: E402

SECRET = "ghp_1a2B3c4D5e6F7g8H9i0J1k2L3m4N5o6P7q8R"
CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
LOG = f"""# 20260101-120000

**Task:** add login with token {SECRET}

## Lookups

- read `app.py`

## Response

Done.

## Edits

- applied `app.py`: changed login
"""


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("def login():\n    return True\n", encoding="utf-8")
    log_dir = sessions.session_dir(root)
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "20260101-120000.md").write_text(LOG, encoding="utf-8")
    diff = review.FileDiff(rel="app.py", rows=[], added=2, removed=1, sha="",
                           after_text="", message="", hunks=[])
    artifacts.save_artifact(root, artifacts.build_diff_heatmap([diff]))
    artifacts.save_artifact(root, artifacts.sanitize_artifact(
        "html", "Notes", "<p>see <b>this</b></p><script>alert('x')</script>",
        artifact_id="html-notes"))
    artifacts.save_artifact(root, artifacts.sanitize_artifact(
        "html", "Leak", f"<p>{SECRET}</p>", artifact_id="html-leak"))
    return root


def _svg_payloads(html_text: str) -> list[str]:
    found = re.findall(r'src="data:image/svg\+xml;base64,([^"]+)"', html_text)
    return [base64.b64decode(item).decode("utf-8") for item in found]


def test_default_html_export_has_no_artifacts_and_the_strict_csp(project):
    body, _meta = export.export_session(project, "last", fmt="html")
    assert "Review artifacts" not in body
    assert "data:image/svg+xml" not in body
    assert CSP in body


def test_html_export_embeds_svg_as_data_images_and_escapes_html(project):
    body, meta = export.export_session(project, "last", fmt="html",
                                       include_artifacts=True)
    assert "<h2>Review artifacts</h2>" in body
    svgs = _svg_payloads(body)
    assert svgs and all("<svg" in svg for svg in svgs)
    assert any("Diff heatmap" in svg for svg in svgs)
    assert "<script>alert" not in body, "an HTML artifact is escaped, never run"
    assert "&lt;script&gt;alert" in body
    assert CSP in body
    assert "<script" not in body.lower()
    assert SECRET not in body
    assert meta["format"] == "html"


def test_embedded_artifacts_are_redacted(project):
    body, _meta = export.export_session(project, "last", fmt="html",
                                        include_artifacts=True)
    assert SECRET not in body
    for svg in _svg_payloads(body):
        assert SECRET not in svg


def test_json_export_lists_scrubbed_artifacts(project):
    body, _meta = export.export_session(project, "last", fmt="json",
                                        include_artifacts=True)
    doc = json.loads(body)
    kinds = sorted(item["kind"] for item in doc["artifacts"])
    assert kinds == ["diff_heatmap", "html", "html"]
    assert all(item["artifact_id"] for item in doc["artifacts"])
    assert SECRET not in body


def test_json_export_without_the_flag_keeps_its_shape(project):
    body, _meta = export.export_session(project, "last", fmt="json")
    assert "artifacts" not in json.loads(body)


def test_markdown_export_refuses_the_artifacts_flag(project):
    with pytest.raises(export.ExportError, match="html or json"):
        export.export_session(project, "last", fmt="md", include_artifacts=True)


def test_export_with_no_saved_artifacts_says_none(tmp_path):
    root = tmp_path / "bare"
    root.mkdir()
    log_dir = sessions.session_dir(root)
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "20260101-120000.md").write_text(LOG, encoding="utf-8")
    body, _meta = export.export_session(root, "last", fmt="html",
                                        include_artifacts=True)
    assert "<p class=\"muted\">none</p>" in body


def test_html_panels_scale_svg_by_css_and_keep_csp_bounds(project):
    body, _meta = export.export_session(project, "last", fmt="html",
                                        include_artifacts=True)
    assert "img{max-width:100%" in body.replace(" ", "") or "max-width: 100%" in body
    assert "<iframe" not in body and "<object" not in body
