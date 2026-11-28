"""v0.4.2 dogfood regression tests for Batch 2 (BUG-002/003/005/009/011).

Each test reproduces one dogfood bug at the deterministic, no-browser /
no-network level:

* BUG-002 -- domcheck accepted a blank page as green;
* BUG-003 -- webcheck never flagged an entry script that defines ``init()``
  (or ``main()``/``boot()``) and never calls it;
* BUG-005 -- ``codemod add_import`` placed ``from __future__ import ...``
  after regular imports (a SyntaxError);
* BUG-009 -- Pedacito-run pytest left ``pytest-of-<user>`` in the project
  and indexed/checkpointed it;
* BUG-011 -- ``pdc autopsy --last`` reported "no typed evidence" for real
  runs (cancelled, edit-failed, ...).
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy, checkpoints, codemod, domcheck, events, select  # noqa: E402
from pedacito import testsel, webcheck  # noqa: E402
from pedacito.codemod import CodemodRequest  # noqa: E402


# ---------------------------------------------------------------------------
# BUG-002: domcheck must never pass a blank page as green
# ---------------------------------------------------------------------------

def _snap(elements=(), controls=(), text_len=0, module_scripts=(),
          body_children=0):
    return {"elements": list(elements), "controls": list(controls),
            "text_len": text_len, "module_scripts": list(module_scripts),
            "body_children": body_children}


def test_blank_page_is_an_empty_visible_surface():
    # The exact dogfood shape: text_len 0, controls [], module_scripts [].
    assert domcheck._empty_visible_surface(
        _snap(elements=[{"tag": "div", "id": "app", "classes": ""}],
              controls=[], text_len=0, module_scripts=[])) is True
    assert domcheck._empty_visible_surface(_snap()) is True


def test_visible_surface_is_not_empty_for_text_controls_or_media():
    assert domcheck._empty_visible_surface(_snap(text_len=1)) is False
    assert domcheck._empty_visible_surface(
        _snap(controls=[{"tag": "button", "id": "go", "classes": ""}])) is False
    for tag in ("canvas", "svg", "img", "video", "audio"):
        assert domcheck._empty_visible_surface(
            _snap(elements=[{"tag": tag, "id": "", "classes": ""}])) is False, tag


# ---------------------------------------------------------------------------
# BUG-003: webcheck flags an entry script that never calls init/main/boot
# ---------------------------------------------------------------------------

def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_entry_script_defining_uncalled_init_is_flagged(tmp_path):
    _w(tmp_path, "index.html", '<script src="app.js"></script>\n')
    _w(tmp_path, "app.js",
        'function init() {\n  document.body.textContent = "hi";\n}\n')
    found = webcheck.run(tmp_path)
    assert any(f.rel == "app.js" and "never called" in f.message
               for f in found), [str(f) for f in found]


def test_entry_script_that_calls_init_is_clean(tmp_path):
    _w(tmp_path, "index.html", '<script src="app.js"></script>\n')
    _w(tmp_path, "app.js",
        'function init() { document.body.textContent = "hi"; }\ninit();\n')
    found = webcheck.run(tmp_path)
    assert not any("never called" in f.message for f in found)


def test_entry_script_that_binds_init_to_a_listener_is_clean(tmp_path):
    _w(tmp_path, "index.html", '<script src="app.js"></script>\n')
    _w(tmp_path, "app.js",
        'function init() {}\n'
        'document.addEventListener("DOMContentLoaded", init);\n')
    found = webcheck.run(tmp_path)
    assert not any("never called" in f.message for f in found)


def test_exported_init_is_not_flagged(tmp_path):
    _w(tmp_path, "index.html", '<script type="module" src="app.js"></script>\n')
    _w(tmp_path, "app.js", 'export function init() {}\n')
    found = webcheck.run(tmp_path)
    assert not any("never called" in f.message for f in found)


def test_test_file_init_is_not_flagged(tmp_path):
    _w(tmp_path, "index.html", '<script src="app.test.js"></script>\n')
    _w(tmp_path, "app.test.js",
        'function init() {}\nmodule.exports = { init };\n')
    found = webcheck.run(tmp_path)
    assert not any("never called" in f.message for f in found)


def test_unreferenced_js_init_is_not_an_entry_script(tmp_path):
    # A JS file no HTML page loads is not an entry script: leave it alone.
    _w(tmp_path, "helper.js", 'function init() {}\n')
    found = webcheck.run(tmp_path)
    assert not any("never called" in f.message for f in found)


# ---------------------------------------------------------------------------
# BUG-005: `from __future__ import ...` goes before regular imports
# ---------------------------------------------------------------------------

def _req(recipe, file="app.py", symbol="", **options):
    return CodemodRequest(recipe, file, symbol, options)


def test_future_import_is_inserted_before_regular_imports(tmp_path):
    src = 'import os\n\n\ndef f():\n    return os.name\n'
    (tmp_path / "app.py").write_text(src, encoding="utf-8")
    res = codemod.preview(tmp_path, _req("add_import", module="__future__",
                                         name="annotations"))
    assert res.ok, res.error
    assert res.changed == ("app.py",)
    diff = res.diffs["app.py"]
    assert "+from __future__ import annotations" in diff
    # In the unified diff the added future-import line must precede the
    # unchanged ` import os` context line (i.e. the future import goes first).
    plus = next(ln for ln in diff.splitlines()
                if ln.startswith("+from __future__ import annotations"))
    context_os = next(ln for ln in diff.splitlines() if ln == " import os")
    assert diff.index(plus) < diff.index(context_os)


def test_future_import_apply_parses_and_precedes_imports(tmp_path):
    (tmp_path / "app.py").write_text('"""Doc."""\nimport os\n', encoding="utf-8")
    res = codemod.apply(tmp_path, _req("add_import", module="__future__",
                                       name="annotations"))
    assert res.ok, res.error
    text = (tmp_path / "app.py").read_text(encoding="utf-8")
    assert text.index("from __future__ import annotations") < text.index("import os")
    ast.parse(text)


def test_future_import_after_existing_future_import(tmp_path):
    src = 'from __future__ import division\nimport os\n'
    (tmp_path / "app.py").write_text(src, encoding="utf-8")
    res = codemod.apply(tmp_path, _req("add_import", module="__future__",
                                       name="annotations"))
    assert res.ok, res.error
    text = (tmp_path / "app.py").read_text(encoding="utf-8")
    assert text.index("from __future__ import annotations") < text.index("import os")
    assert "from __future__ import division" in text
    ast.parse(text)


# ---------------------------------------------------------------------------
# BUG-009: pytest temp hygiene -- private basetemp + `pytest-of-*` ignores
# ---------------------------------------------------------------------------

def test_pytest_command_detection():
    assert testsel._is_pytest_command("python -m pytest -q") is True
    assert testsel._is_pytest_command("pytest -q tests/test_x.py") is True
    assert testsel._is_pytest_command("py.test") is True
    assert testsel._is_pytest_command(".venv/Scripts/pytest.exe -q") is True
    assert testsel._is_pytest_command("npm test") is False
    assert testsel._is_pytest_command("node --test") is False
    assert testsel._is_pytest_command("cargo test") is False


def test_pytest_temp_args_move_basetemp_out_of_the_project():
    args = testsel._pytest_temp_args("/tmp/pdc-pytest-abc")
    assert args == ["--basetemp=/tmp/pdc-pytest-abc",
                    "-o", "tmp_path_retention_policy=none"]


def test_pytest_temp_env_points_child_temp_away():
    env = testsel._pytest_temp_env("/tmp/pdc-pytest-abc")
    assert env == {"TMPDIR": "/tmp/pdc-pytest-abc",
                   "TMP": "/tmp/pdc-pytest-abc",
                   "TEMP": "/tmp/pdc-pytest-abc"}


def test_index_ignore_excludes_pytest_of(tmp_path):
    matcher = select.Matcher.from_files(tmp_path)
    assert matcher.excluded("pytest-of-davep/test_x0/foo.py") is True
    assert matcher.prunable_dir("pytest-of-davep") is True
    assert matcher.excluded("src/app.py") is False


def test_checkpoints_exclude_pytest_of():
    assert checkpoints._excluded_dir("pytest-of-davep") is True
    assert checkpoints._excluded_dir("pytest-of-someone-else") is True
    assert checkpoints._excluded_dir(".git") is True
    assert checkpoints._excluded_dir("src") is False


def test_checkpoint_walk_skips_pytest_of_dirs(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    junk = tmp_path / "pytest-of-davep"
    junk.mkdir()
    (junk / "foo.py").write_text("y = 2\n", encoding="utf-8")
    files = checkpoints.iter_workspace_files(tmp_path)
    rels = [rel for rel, _p in files]
    assert "src/app.py" in rels
    assert not any(rel.startswith("pytest-of-") for rel in rels)


# ---------------------------------------------------------------------------
# BUG-011: autopsy classifies real runs (cancelled, edit_failed, ...)
# ---------------------------------------------------------------------------

def _write_log(root, records, name="20260101-000000-1.jsonl"):
    d = root / ".pedacito" / events.EVENT_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _ev(kind, seq, **fields):
    return {"t": float(seq), "kind": kind, "session_id": "s1",
            "seq": seq, **fields}


def test_typed_category_maps_real_run_kinds():
    assert autopsy.typed_category(
        {"kind": "run_cancelled", "stage": "gather"}) == "cancelled"
    assert autopsy.typed_category(
        {"kind": "gate_error", "gate": "static"}) == "edit_failed"
    assert autopsy.typed_category(
        {"kind": "finish", "ok": False, "stop_reason": "cancelled"}) == "cancelled"
    assert autopsy.typed_category(
        {"kind": "finish", "ok": False, "error": "cancelled"}) == "cancelled"
    assert autopsy.typed_category({"kind": "finish", "ok": False}) == "edit_failed"
    assert autopsy.typed_category({"kind": "finish", "ok": True}) == ""


def test_cancelled_run_autopsies_as_cancelled(tmp_path):
    _write_log(tmp_path, [_ev("run_cancelled", 1, stage="gather")])
    result = autopsy.autopsy(tmp_path, "last")
    assert result.category == "cancelled"
    assert result.next_steps == ("rerun_to_completion",)


def test_edit_failed_run_autopsies_as_edit_failed(tmp_path):
    _write_log(tmp_path, [_ev("gate_error", 1, gate="static", file="a.py"),
                          _ev("exit", 2, code=1)])
    result = autopsy.autopsy(tmp_path, "last")
    assert result.category == "edit_failed"
    assert result.evidence[0]["file"] == "a.py"
    assert result.incomplete is False


def test_cancelled_and_edit_failed_have_locale_text():
    en = json.loads(
        (Path(__file__).resolve().parents[1] / "pedacito" / "locales"
         / "en.json").read_text(encoding="utf-8"))
    es = json.loads(
        (Path(__file__).resolve().parents[1] / "pedacito" / "locales"
         / "es.json").read_text(encoding="utf-8"))
    for key in ("autopsy.category.cancelled", "autopsy.category.edit_failed",
                "autopsy.next.rerun_to_completion",
                "autopsy.next.fix_gate_errors_then_retry"):
        assert key in en and key in es, key


def test_autopsy_classifies_real_run_events_policy_truncation_and_cancel(tmp_path):
    assert autopsy.typed_category(
        {"kind": "gate_error", "gate": "policy", "file": "nope.py"}) == "permission_denial"
    assert autopsy.typed_category(
        {"kind": "permission_decision", "decision": "deny"}) == "permission_denial"
    assert autopsy.typed_category(
        {"kind": "call", "finish": "length"}) == "truncation"
    assert autopsy.typed_category(
        {"kind": "task", "edits_failed": 1}) == "edit_failed"
    assert autopsy.typed_category(
        {"kind": "prompt_error", "error": "boom"}) == "edit_failed"
    assert autopsy.typed_category(
        {"kind": "session_cancelled", "reason": "user cancel"}) == "cancelled"
    assert autopsy.typed_category(
        {"kind": "session_cancelled", "reason": "daemon shutdown"}) == ""

    _write_log(tmp_path, [
        _ev("call", 1, finish="length"),
        _ev("gate_error", 2, gate="policy", obs_code="permission_denial", file="nope.py"),
        _ev("exit", 3, code=1),
    ])
    res = autopsy.autopsy(tmp_path, "last")
    assert res.category == "permission_denial"
    assert res.incomplete is False
