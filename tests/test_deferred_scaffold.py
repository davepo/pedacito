"""D-02 deferred polish: source stubs and the full scaffold repair budget.

C4-M1: `pdc new` treated a 1-line or comment-only JS/TS/HTML/CSS file as
"already complete" (only docs had a stub rule), so `build_pass` / the
skip_complete writing pass never asked the model to implement it.

C2-B5: when a generated test suite failed in a JS/TS project, the post-build
repair loop printed `repairing, 1/2` and stopped, because `_fix_from_output`
only carried Python sources (an empty source map returned 0) and
`verify_and_fix` gave up the moment one attempt produced nothing. It now
carries frontend sources and spends the full configured repair rounds.

Deterministic: no model server, no network.
"""

from __future__ import annotations

import types

import pytest

from pedacito import config, scaffold


class _Scripted:
    """Records prompts and returns queued replies."""

    def __init__(self, replies=("",)):
        self.replies = list(replies)
        self.chat_calls: list[list[dict]] = []

    def chat(self, messages, max_tokens=0, stream=False, **kw):
        self.chat_calls.append([dict(m) for m in messages])
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def _cfg() -> config.Config:
    cfg = config.Config()
    cfg.backup = False
    cfg.log_sessions = False
    cfg.log_events = False
    return cfg


def _edit(file: str, search: str, replace: str) -> str:
    return (f"--- FILE: {file}\n<<<<<<< SEARCH\n{search}\n=======\n{replace}\n"
            ">>>>>>> REPLACE\n")


# ------------------------------------------------------- C4-M1: source stubs --
def test_source_stubs_are_never_already_complete():
    cases = [
        # comment-only files in every supported language
        ("app.js", "// implement me\n"),
        ("app.js", "/* implement me */\n"),
        ("app.ts", "// implement me\n"),
        ("app.py", "# implement me\n"),
        ("app.html", "<!-- implement me -->\n"),
        ("app.css", "/* implement me */\n"),
        # Python placeholder bodies
        ("app.py", "pass\n"),
        ("app.py", "def main():\n    pass\n"),
        ("app.py", "class App:\n    pass\n"),
        # empty JS/TS declarations with no logic
        ("app.js", "function main() {}\n"),
        ("app.js", "export function main() {}\n"),
        ("app.js", "function main() {\n}\n"),
        ("app.js", "class App {}\n"),
        ("app.js", "const main = () => {};\n"),
        ("app.js", "export default () => {};\n"),
        ("app.js", "const main = function () {};\n"),
        ("app.js", "export default function App() {}\n"),
        ("app.ts", "export function main(): void {}\n"),
        ("app.ts", "interface App {}\n"),
        ("app.ts", "export class App extends Base {}\n"),
        # empty HTML shells and CSS rules
        ("app.html", "<!DOCTYPE html>\n<html></html>\n"),
        ("app.html", "<!DOCTYPE html><html><head><title>x</title></head>"
                     "<body></body></html>\n"),
        ("app.css", "body {}\n"),
        ("app.css", "/* theme */\nbody {\n}\n"),
    ]
    for rel, text in cases:
        assert not scaffold._is_complete_non_stub_file(rel, text), (rel, text)
        assert not scaffold._stub_is_implemented(rel, "", text), (rel, text)


@pytest.mark.parametrize("rel,text", [
    ("app.js", "export function add(a, b) { return a + b; }\n"),
    ("app.js", "export const VERSION = '1.0';\n"),
    ("app.js", "// app.js\nfunction go() { return 1; }\n"),
    ("app.ts", "export class App { run() { return 1; } }\n"),
    ("app.ts", "interface Cfg { name: string; }\n"),
    ("app.py", "def main():\n    return 0\n"),
    ("app.html", "<!DOCTYPE html><body><div id='app'></div></body>\n"),
    ("app.html", "<!DOCTYPE html><body>Hello there</body>\n"),
    ("app.html", "<!DOCTYPE html>\n<html>\n<body><p>hi</p></body>\n"
                 "</html>\n"),
    ("app.css", "body { color: red; }\n"),
])
def test_real_source_is_still_complete(rel, text):
    assert scaffold._is_complete_non_stub_file(rel, text), text
    assert scaffold._stub_is_implemented(rel, "", text), text


def test_build_project_does_not_skip_a_one_line_js_stub(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.js").write_text("function main() {}\n", encoding="utf-8")
    plan = scaffold.Plan(
        "demo", "a tiny demo project",
        [scaffold.PlannedFile("app.js", "entry point")],
        spec=scaffold.Spec("a tiny demo project"),
    )
    idx = scaffold.skeleton_index(root, plan, _cfg())
    real = "export function main() { return 1; }\n"
    client = _Scripted([_edit("app.js", "function main() {}", real)])

    summary = scaffold.build_project(client, _cfg(), idx, plan, verbose=False,
                                     skip_complete=True)

    assert "app.js" not in summary["noop"]
    assert "app.js" in summary["done"]
    assert summary["failed"] == []
    assert (root / "app.js").read_text(encoding="utf-8").rstrip("\n") == \
        real.rstrip("\n")


def test_plan_tasks_keeps_a_one_line_js_stub(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.js").write_text("// implement me\n", encoding="utf-8")
    plan = scaffold.Plan(
        "demo", "a tiny demo project",
        [scaffold.PlannedFile("app.js", "entry point")],
        spec=scaffold.Spec("a tiny demo project"),
    )
    idx = scaffold.skeleton_index(root, plan, _cfg())

    tasks = scaffold.plan_tasks(plan, idx=idx)

    assert any("app.js" in task for task in tasks), tasks


# ------------------------------------------ C2-B5: full repair attempt budget --
def test_verify_and_fix_spends_both_repair_attempts(tmp_path, monkeypatch):
    from pedacito import loop

    calls = {"check": 0, "fix": 0}

    def fake_verify(root, cmd, cfg=None):
        calls["check"] += 1
        ok = calls["check"] >= 3
        return ok, ("" if ok else "AssertionError: boom")

    def fake_fix(*args, **kwargs):
        calls["fix"] += 1
        # The first repair produces no usable block; the second fixes it.
        return 0 if calls["fix"] == 1 else 1

    monkeypatch.setattr(loop, "run_verify", fake_verify)
    monkeypatch.setattr(loop, "missing_modules", lambda out, root=None: [])
    monkeypatch.setattr(scaffold, "_fix_from_output", fake_fix)

    idx = types.SimpleNamespace(root=tmp_path)
    ok, out = scaffold.verify_and_fix(
        None, _cfg(), idx, ["app.js"], "demo", None,
        explicit_cmd="npm test", rounds=2, smoke=False, verbose=False)

    assert ok is True
    assert out == ""
    assert calls == {"check": 3, "fix": 2}, calls


def test_verify_and_fix_does_not_bail_after_one_empty_repair(
        tmp_path, monkeypatch):
    from pedacito import loop

    fixes = []
    monkeypatch.setattr(loop, "run_verify",
                        lambda root, cmd, cfg=None: (False, "AssertionError: boom"))
    monkeypatch.setattr(loop, "missing_modules", lambda out, root=None: [])
    monkeypatch.setattr(scaffold, "_fix_from_output",
                        lambda *a, **k: fixes.append(1) or 0)

    idx = types.SimpleNamespace(root=tmp_path)
    ok, out = scaffold.verify_and_fix(
        None, _cfg(), idx, ["app.js"], "demo", None,
        explicit_cmd="npm test", rounds=2, smoke=False, verbose=False)

    assert ok is False and "boom" in out
    assert len(fixes) == 2, "both configured repair attempts must run"


def test_fix_web_contracts_retries_a_reply_without_blocks(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "index.html").write_text(
        "<!DOCTYPE html><body><div id='app'></div></body>\n", encoding="utf-8")
    (root / "main.js").write_text("let x = 1;\n", encoding="utf-8")
    plan = scaffold.Plan(
        "demo", "a tiny demo project",
        [scaffold.PlannedFile("index.html", "page"),
         scaffold.PlannedFile("main.js", "script")],
        spec=scaffold.Spec("a tiny demo project"),
    )
    idx = scaffold.skeleton_index(root, plan, _cfg())
    errors = [["main.js imports ./util.js which does not exist"], []]
    monkeypatch.setattr(scaffold, "web_contract_errors",
                        lambda _root: list(errors.pop(0)))
    client = _Scripted(["no edits available",
                        _edit("main.js", "let x = 1;", "let x = 2;")])

    fixed, remaining = scaffold.fix_web_contracts(
        client, _cfg(), idx, plan, None, verbose=False, rounds=2)

    # The first attempt carried no block; the second round still ran.
    assert len(client.chat_calls) == 2
    assert fixed == 1
    assert remaining == []


def test_repair_prompt_carries_frontend_sources(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.js").write_text("export function add(a, b) { return a - b; }\n",
                                 encoding="utf-8")
    (root / "index.html").write_text(
        "<!DOCTYPE html><body><div id='sum'></div></body>\n", encoding="utf-8")
    plan = scaffold.Plan(
        "demo", "a tiny demo project",
        [scaffold.PlannedFile("app.js", "entry point"),
         scaffold.PlannedFile("index.html", "page")],
        spec=scaffold.Spec("a tiny demo project"),
    )
    idx = scaffold.skeleton_index(root, plan, _cfg())
    client = _Scripted([_edit("app.js", "return a - b;", "return a + b;")])

    fixed = scaffold._fix_from_output(
        client, _cfg(), idx, ["app.js", "index.html"], "demo", None,
        "npm test", "AssertionError: 2 !== 3", verbose=False)

    assert fixed == 1
    user = client.chat_calls[0][1]["content"]
    assert "### app.js" in user and "```javascript" in user
    assert "### index.html" in user and "```html" in user
    assert (root / "app.js").read_text(encoding="utf-8") == (
        "export function add(a, b) { return a + b; }\n")
