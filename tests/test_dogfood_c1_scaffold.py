"""F-01 (v0.8.6 dogfood): `pdc new` scaffold regressions.

Four failures in one dogfooding run:
1. the interface pass wrote a JS `export` line into `index.html` (and could
   write it into CSS/Markdown/JSON too);
2. a Node project's test stubs used `Deno.test` / Deno std imports even though
   `package.json` declared `node --test` and `"type": "module"`;
3. the model's incomplete `package.json` stub replaced the complete starter
   manifest, losing `version`, `description` and `private`;
4. the planner cap dropped `README.md` even though the spec explicitly named
   it, and the run reported it as an "unusable entry".

These tests are deterministic: they exercise the scaffold helpers directly,
with no model server and no network.
"""

from __future__ import annotations

import json

from pedacito import config, index as index_mod, scaffold


class _ReplyClient:
    """Returns queued interface replies; empty once the queue is exhausted."""

    def __init__(self, replies=None):
        self.replies = list(replies or [])

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        return self.replies.pop(0) if self.replies else {"files": []}

    def chat(self, messages, **kw):
        return ""


def _cfg() -> config.Config:
    cfg = config.Config()
    cfg.backup = False
    cfg.log_sessions = False
    cfg.log_events = False
    return cfg


def _plan(paths, spec="a demo project") -> scaffold.Plan:
    return scaffold.Plan(
        "demo", "a demo",
        [scaffold.PlannedFile(path, "purpose") for path in paths],
        spec=scaffold.Spec(spec))


# ---------------------------------------------------------------- issue 1 ----
def test_interface_drops_js_module_stubs_for_non_js_files(tmp_path):
    plan = _plan(["index.html", "styles.css", "README.md", "package.json",
                  "src/app.js"])
    client = _ReplyClient([{"files": [
        {"path": "index.html",
         "code": "export { createAudioContext } from './audio.js';\n"},
        {"path": "styles.css",
         "code": "import theme from './theme.js';\nexport default theme;\n"},
        {"path": "README.md",
         "code": "export const docs = 'readme';\n"},
        {"path": "package.json",
         "code": '{"name": "demo", "type": "module", '
                 '"scripts": {"test": "node --test"}}\n'},
        {"path": "src/app.js",
         "code": "export function createApp() {\n"
                 "  throw new Error('not implemented');\n}\n"},
    ]}])

    stubs = scaffold.build_interface(plan, client, _cfg(), verbose=False)

    assert set(stubs) == {"src/app.js"}
    scaffold.apply_skeleton(tmp_path, plan, verbose=False, stubs=stubs)
    html = (tmp_path / "index.html").read_text(encoding="utf-8")
    css = (tmp_path / "styles.css").read_text(encoding="utf-8")
    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert html.lstrip().startswith("<!DOCTYPE html>")
    assert "export" not in html and "createAudioContext" not in html
    assert "export" not in css and "import theme" not in css
    assert "export const docs" not in readme


def test_apply_skeleton_rejects_an_export_stub_for_html_directly(tmp_path):
    """Defence in depth: a caller that passes a bad stub straight to
    apply_skeleton still gets the deterministic document shell."""
    plan = _plan(["index.html"])
    scaffold.apply_skeleton(
        tmp_path, plan, verbose=False,
        stubs={"index.html": "export { x } from './x.js';\n"})
    html = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert html.lstrip().startswith("<!DOCTYPE html>")
    assert "export" not in html


def test_stub_language_error_flags_js_module_syntax_in_non_js_files():
    why = scaffold._stub_language_error(
        "index.html", "export { x } from './x.js';\n")
    assert why and "JavaScript module syntax" in why
    assert scaffold._stub_language_error(
        "styles.css", "import x from './x.js';\n")
    assert scaffold._stub_language_error(
        "notes.md", "export default 1;\n")
    # A real HTML document, even with an inline module script later, is fine.
    assert scaffold._stub_language_error(
        "index.html",
        '<!DOCTYPE html>\n<script type="module">import x from "./x.js";'
        "</script>\n") is None


# ---------------------------------------------------------------- issue 2 ----
def test_node_test_stubs_use_node_test_and_node_assert(tmp_path):
    plan = _plan(["src/app.js", "tests/app.test.js", "package.json"],
                 spec="a Node web app")
    deno_stub = (
        'import { assertEquals } from '
        '"https://deno.land/std@0.200.0/testing/asserts.ts";\n'
        'import { createApp } from "../src/app.js";\n\n'
        'Deno.test("creates the app", () => {\n'
        '  assertEquals(typeof createApp, "function");\n'
        "});\n")
    client = _ReplyClient([{"files": [
        {"path": "src/app.js",
         "code": "export function createApp() {\n"
                 "  throw new Error('not implemented');\n}\n"},
        {"path": "tests/app.test.js", "code": deno_stub},
    ]}])

    stubs = scaffold.build_interface(plan, client, _cfg(), verbose=False)

    stub = stubs["tests/app.test.js"]
    assert "node:test" in stub
    assert "node:assert/strict" in stub
    assert "Deno" not in stub
    assert "deno.land" not in stub
    assert 'test("creates the app"' in stub
    assert "assert.strictEqual(typeof createApp" in stub


def test_build_pass_rewrites_deno_test_output_for_a_node_project(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "app.js").write_text(
        "export function createApp() { return {}; }\n", encoding="utf-8")
    (tmp_path / "tests" / "app.test.js").write_text(
        "// tests stub\n", encoding="utf-8")
    plan = _plan(["src/app.js", "tests/app.test.js"], spec="a Node web app")
    idx = index_mod.Index(tmp_path, [])
    reply = (
        "--- FILE: tests/app.test.js\n"
        "<<<<<<< SEARCH\n// tests stub\n=======\n"
        'import { assertEquals } from '
        '"https://deno.land/std@0.200.0/testing/asserts.ts";\n'
        'Deno.test("creates the app", () => {\n'
        "  assertEquals(typeof 1, \"number\");\n"
        "});\n"
        ">>>>>>> REPLACE\n")

    class _Client:
        def __init__(self):
            self.prompts = []

        def chat(self, messages, **kw):
            self.prompts.append(messages[-1]["content"])
            return reply

    client = _Client()
    scaffold.build_pass(client, _cfg(), idx, plan, plan.tests[0], [],
                        verbose=False)
    text = (tmp_path / "tests" / "app.test.js").read_text(encoding="utf-8")
    assert "import { test } from 'node:test';" in text
    assert "import assert from 'node:assert/strict';" in text
    assert "Deno" not in text and "deno.land" not in text
    assert 'test("creates the app"' in text
    # The prompt itself names the Node runner so the first attempt is right.
    assert "Node.js test" in client.prompts[0]
    assert "Deno.test" in client.prompts[0]


def test_deno_project_is_not_rewritten_to_node():
    plan = _plan(["deno.json", "tests/app.test.ts"], spec="a Deno app")
    assert scaffold._is_node_js_project(plan) is False
    code = ('import { assertEquals } from "jsr:@std/assert";\n'
            'Deno.test("x", () => { assertEquals(1, 1); });\n')
    assert scaffold._normalise_node_test_code(
        "tests/app.test.ts", code, node=False) == code


# ---------------------------------------------------------------- issue 3 ----
def test_starter_package_json_is_complete_and_model_stub_cannot_replace_it(
        tmp_path):
    plan = _plan(["package.json", "src/app.js"])
    client = _ReplyClient([{"files": [
        {"path": "package.json",
         "code": '{"name": "demo", "type": "module", '
                 '"scripts": {"test": "node --test"}}\n'},
        {"path": "src/app.js",
         "code": "export function createApp() { return {}; }\n"},
    ]}])

    stubs = scaffold.build_interface(plan, client, _cfg(), verbose=False)
    assert "package.json" not in stubs

    scaffold.apply_skeleton(tmp_path, plan, verbose=False, stubs=stubs)
    manifest = json.loads((tmp_path / "package.json").read_text(
        encoding="utf-8"))
    assert manifest["name"] == "demo"
    assert manifest["version"] == "0.1.0"
    assert manifest["description"]
    assert manifest["private"] is True
    assert manifest["type"] == "module"
    assert manifest["scripts"]["test"] == "node --test"


def test_validate_package_json_flags_a_missing_version():
    issues = scaffold._validate_package_json(
        '{"name": "demo", "description": "a demo", '
        '"scripts": {"test": "node --test"}}\n')
    assert any('"version"' in issue for issue in issues)
    assert scaffold._validate_package_json(
        scaffold.starter_package_json("demo", "a demo")) == []


# ---------------------------------------------------------------- issue 4 ----
def test_explicit_readme_survives_a_full_planner_cap(tmp_path):
    cfg = _cfg()
    cfg.max_new_files = 4
    spec = scaffold.Spec(
        "Create exactly these files: a.py b.py c.py d.py README.md")
    client = _ReplyClient([{
        "project_name": "demo",
        "summary": "a demo",
        "files": [{"path": p, "purpose": "module"}
                  for p in ("a.py", "b.py", "c.py", "d.py")],
    }])

    plan = scaffold.build_plan(spec, client, cfg, tmp_path, verbose=False)

    paths = [f.path for f in plan.files]
    assert "README.md" in paths
    # The four explicit source files are still there too.
    assert {"a.py", "b.py", "c.py", "d.py"} <= set(paths)


def test_explicit_readme_is_not_truncated_when_the_planner_includes_it(
        tmp_path):
    cfg = _cfg()
    cfg.max_new_files = 4
    spec = scaffold.Spec(
        "Create exactly these files: a.py b.py c.py d.py README.md")
    client = _ReplyClient([{
        "project_name": "demo",
        "summary": "a demo",
        "files": [{"path": p, "purpose": "module"}
                  for p in ("a.py", "b.py", "c.py", "d.py", "README.md")],
    }])

    plan = scaffold.build_plan(spec, client, cfg, tmp_path, verbose=False)

    assert [f.path for f in plan.files][-1] == "README.md"
