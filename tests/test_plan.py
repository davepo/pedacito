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


def test_prose_mention_of_ssh_home_path_downgrades_to_warning(tmp_path):
    plan_path = _write_plan(tmp_path, [
        "Check ~/.ssh permissions and document any findings in NOTES.md",
    ])

    issues, _impact = plan.check_plan(tmp_path, plan_path, None)

    warnings = [i for i in issues
                if i.code == "path_escape" and i.severity == plan.WARNING]
    assert warnings, issues
    assert "non-repository/runtime" in warnings[0].message
    assert not [i for i in issues
                if i.code == "path_escape" and i.severity == plan.ERROR]
    assert plan.check_plan_exit_code(issues) == 0


def test_prose_mention_of_config_home_path_is_non_blocking(tmp_path):
    plan_path = _write_plan(tmp_path, [
        "Inspect ~/.config/pedacito and note how settings are loaded",
    ])

    issues, _impact = plan.check_plan(tmp_path, plan_path, None)

    warnings = [i for i in issues
                if i.code == "path_escape" and i.severity == plan.WARNING]
    assert warnings, issues
    assert not [i for i in issues
                if i.code == "path_escape" and i.severity == plan.ERROR]
    assert plan.check_plan_exit_code(issues) == 0


def test_prose_mention_of_other_home_runtime_paths_is_non_blocking(tmp_path):
    for mention in ("~/.ssh/config", "~/.aws/credentials",
                    "~/.local/share/pedacito/state.json"):
        mentions, escapes = plan._mentions_in(
            tmp_path, f"Check {mention} while reviewing the setup")
        assert not mentions
        assert escapes and all(i.code == "path_escape"
                               and i.severity == plan.WARNING
                               for i in escapes), (mention, escapes)


def test_explicit_write_intent_to_sensitive_home_path_still_errors(tmp_path):
    plan_path = _write_plan(tmp_path, ["Update ~/.ssh/config"])
    issues, _impact = plan.check_plan(tmp_path, plan_path, None)
    assert any(i.code == "path_escape" and i.severity == plan.ERROR
               for i in issues), issues
    assert plan.check_plan_exit_code(issues) == 1


def test_parent_traversal_to_etc_passwd_is_still_an_error(tmp_path):
    plan_path = _write_plan(tmp_path, ["Update ../../etc/passwd"])
    issues, _impact = plan.check_plan(tmp_path, plan_path, None)
    assert any(i.code == "path_escape" and i.severity == plan.ERROR
               for i in issues), issues
    assert plan.check_plan_exit_code(issues) == 1
