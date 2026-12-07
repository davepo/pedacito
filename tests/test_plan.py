"""v0.8.4 dogfood regressions for `pedacito/plan.py` (CLI-08).

A plan bullet that writes a slash-separated prose pair (`ctx.save()`/`restore()`,
`foo()/bar()`, `read/write`) used to be read as an absolute path `/restore`; the
extractor then reported `path escapes the project root` and stopped execution.
Only genuine path tokens may be validated as file targets.
"""

from pedacito import plan


def _write_plan(root, lines):
    path = root / "PLAN.md"
    path.write_text("\n".join(f"- [ ] {line}" for line in lines) + "\n",
                    encoding="utf-8")
    return path


def test_slash_separated_method_prose_is_not_a_path(tmp_path):
    mentions, escapes = plan._mentions_in(
        tmp_path, "Wire ctx.save()/restore() into controller.py")
    assert escapes == []
    assert [m.rel for m in mentions] == ["controller.py"]


def test_spaced_slash_prose_is_not_a_path(tmp_path):
    _mentions, escapes = plan._mentions_in(
        tmp_path, "call save() / restore() around each write")
    assert escapes == []


def test_identifier_slash_pair_is_not_a_path(tmp_path):
    _mentions, escapes = plan._mentions_in(
        tmp_path, "keep read/write in sync")
    assert escapes == []


def test_check_plan_does_not_block_on_method_slash_prose(tmp_path):
    (tmp_path / "controller.py").write_text(
        "def save(x):\n    return x\n", encoding="utf-8")
    plan_path = _write_plan(tmp_path, [
        "Update controller.py: wire ctx.save()/restore() on every request",
        "Call foo()/bar() and keep read/write helpers aligned",
    ])

    issues, _impact = plan.check_plan(tmp_path, plan_path, None)

    assert not [i for i in issues if i.code == "path_escape"], issues


def test_real_escaping_path_is_still_rejected(tmp_path):
    _mentions, escapes = plan._mentions_in(
        tmp_path, "Update ../outside.py")
    assert [i.code for i in escapes] == ["path_escape"]

    plan_path = _write_plan(tmp_path, ["Update ../outside.py"])
    issues, _impact = plan.check_plan(tmp_path, plan_path, None)
    assert any(i.code == "path_escape" for i in issues)


def test_contained_path_is_still_a_target(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.js").write_text("export const a = 1;\n",
                                             encoding="utf-8")
    plan_path = _write_plan(tmp_path, ["Update src/app.js"])
    issues, impact = plan.check_plan(tmp_path, plan_path, None)
    assert not [i for i in issues if i.code == "path_escape"], issues
    assert "src/app.js" in impact.files
