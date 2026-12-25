"""Dogfood v0.9.0 repair batch 4 — TUI fixes.

Covers:
- B-38 / H5-36: Ctrl+P/Ctrl+L never cycles a local session onto a hosted or
  image-only profile while `auto_route_allow_hosted` is off, plus the
  `[HOSTED]` header badge.
- B-39: `/ignore list` prints a readable scope report (rules, totals, tree),
  never a Python list repr and never a false "0 file(s)".
- H5-37: piped multi-command headless stdin is drained FIFO, `/quit` last.
- B-41 / H5-39: duplicate `step`/`tool_call` deliveries keep one activity
  line and one card per tool invocation in a turn.
- H5-41: `/quit` sets the quit flag immediately and exits fast.
"""
from __future__ import annotations

import io
import time

from pedacito import select as select_mod
from pedacito.config import Config
from pedacito.tui import TuiSession
from pedacito.tui.commands import CommandsMixin

LOCAL_A = "http://127.0.0.1:11434/v1"
LOCAL_B = "http://127.0.0.1:11434/v1"
HOSTED = "https://api.deepseek.com/v1"


def _cfg(**overrides) -> Config:
    cfg = Config(check_for_updates=False)
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _session(tmp_path, cfg=None, *, stdin="") -> TuiSession:
    return TuiSession(
        tmp_path,
        cfg or _cfg(),
        headless=True,
        stdin=io.StringIO(stdin),
        stdout=io.StringIO(),
        width=100,
        height=30,
    )


def _text(session) -> str:
    return "\n".join(line for _kind, line in session.transcript)


class _CycleHost(CommandsMixin):
    """Minimal host for `_cycle_profile` selection tests."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._task_running = False
        self._busy = False
        self._dirty = False
        self.messages: list[tuple[str, str]] = []
        self.switched: list[str] = []

    def _append(self, text, kind):
        self.messages.append((text, kind))

    def _profiles(self, name):
        self.switched.append(name)


# --------------------------------------------------------------------------- #
# B-38 / H5-36 — Ctrl+P local-only cycle + [HOSTED] badge
# --------------------------------------------------------------------------- #
def test_ctrl_p_cycle_skips_hosted_and_image_profiles():
    cfg = _cfg(
        profiles={
            "local-a": {"model": "qwen3-8b", "base_url": LOCAL_A},
            "hosted-b": {"model": "deepseek-chat", "base_url": HOSTED},
            "image-c": {"model": "qwen-image-2512", "base_url": LOCAL_B},
            "local-d": {"model": "qwen3-14b", "base_url": LOCAL_B},
        },
        active_profile="local-a",
        auto_route_allow_hosted=False,
        # A local provider label must not make the remote profile look local.
        provider="lemonade",
    )
    host = _CycleHost(cfg)
    assert host._profile_is_local("hosted-b") is False
    assert host._profile_is_local("local-a") is True
    assert host._profile_is_image("image-c") is True
    host._cycle_profile(+1)
    assert host.switched == ["local-d"]
    host._cycle_profile(-1)
    assert host.switched == ["local-d", "local-d"]
    assert "hosted-b" not in host.switched
    assert "image-c" not in host.switched


def test_ctrl_p_cycle_truncates_when_hosted_heavy_pool_is_local(monkeypatch):
    cfg = _cfg(
        profiles={
            "local-a": {"model": "qwen3-8b", "base_url": LOCAL_A},
            "hosted-b": {"model": "deepseek-chat", "base_url": HOSTED},
        },
        active_profile="local-a",
        auto_route_allow_hosted=False,
    )
    host = _CycleHost(cfg)
    host._cycle_profile(+1)
    assert host.switched == ["local-a"]


def test_ctrl_p_cycle_allows_hosted_only_when_explicitly_enabled():
    cfg = _cfg(
        profiles={
            "local-a": {"model": "qwen3-8b", "base_url": LOCAL_A},
            "hosted-b": {"model": "deepseek-chat", "base_url": HOSTED},
        },
        active_profile="local-a",
        auto_route_allow_hosted=True,
    )
    host = _CycleHost(cfg)
    host._cycle_profile(+1)
    assert host.switched == ["hosted-b"]


def test_ctrl_p_cycle_treats_empty_profile_url_as_local():
    class Dummy(CommandsMixin):
        def __init__(self):
            self.cfg = type("C", (), {
                "profiles": {"small": {}, "large": {}},
                "active_profile": "small",
            })()
            self._busy = False
            self.messages = []
            self.switched = []

        def _append(self, text, kind):
            self.messages.append((text, kind))

        def _profiles(self, name):
            self.switched.append(name)

    host = Dummy()
    host._cycle_profile(+1)
    assert host.switched == ["large"]


def test_explicit_profile_command_still_switches_to_hosted(tmp_path):
    cfg = _cfg(
        model="qwen3-8b",
        profiles={
            "local-a": {"model": "qwen3-8b", "base_url": LOCAL_A},
            "hosted-b": {"model": "deepseek-chat", "base_url": HOSTED},
        },
        active_profile="local-a",
        auto_route_allow_hosted=False,
    )
    session = _session(tmp_path, cfg)
    try:
        session.handle_line("/profile hosted-b")
        assert session.cfg.active_profile == "hosted-b"
        assert "[HOSTED]" in session._calibration_badge()
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# WP-9701 — user-initiated profile switches are marked explicit
# --------------------------------------------------------------------------- #
def test_profile_switch_marks_explicit_selection_before_client_bind(tmp_path):
    """`/profile <name>` must mark the derived cfg as an explicit user
    selection (before the LLMClient binds), so model_policy_mode="balanced"
    can never silently substitute another profile. Internal role/scout
    derivations never route through `_profiles` and stay unmarked."""
    from pedacito import model_policy as mp

    cfg = _cfg(
        model="qwen3-8b",
        model_policy_mode="balanced",
        profiles={
            "local-a": {"model": "qwen3-8b", "base_url": LOCAL_A},
            "local-d": {"model": "qwen3-14b", "base_url": LOCAL_B},
        },
        active_profile="local-a",
    )
    session = _session(tmp_path, cfg)
    try:
        session.handle_line("/profile local-d")
        assert session.cfg.active_profile == "local-d"
        assert mp.explicit_profile_selection(session.cfg) == "local-d"
        # The bound client shares the marked cfg (marked BEFORE bind).
        assert mp.explicit_profile_selection(
            getattr(session.client, "cfg", None)) == "local-d"
    finally:
        session.close()


def test_ctrl_p_cycle_marks_explicit_selection(tmp_path):
    """Ctrl+P/Ctrl+L cycling is user-initiated too: the cycled-to profile is
    an explicit selection on the resulting cfg."""
    from pedacito import model_policy as mp

    cfg = _cfg(
        model="qwen3-8b",
        model_policy_mode="balanced",
        profiles={
            "local-a": {"model": "qwen3-8b", "base_url": LOCAL_A},
            "local-d": {"model": "qwen3-14b", "base_url": LOCAL_B},
        },
        active_profile="local-a",
        auto_route_allow_hosted=False,
    )
    session = _session(tmp_path, cfg)
    try:
        session._cycle_profile(+1)
        assert session.cfg.active_profile == "local-d"
        assert mp.explicit_profile_selection(session.cfg) == "local-d"
    finally:
        session.close()


def test_header_shows_explicit_control_even_with_policy_mode(tmp_path):
    """An explicit profile selection is authoritative over model_policy_mode:
    the header shows the explicit-profile label (never the dynamic-routing
    warning) while the marker is set; removing the marker flips to dynamic."""
    from pedacito import model_policy as mp

    def _header(cfg):
        session = _session(tmp_path, cfg)
        try:
            return "\n".join(session.header_lines(200))
        finally:
            session.close()

    cfg = _cfg(
        model="qwen3-8b",
        model_policy_mode="balanced",
        profiles={"local-a": {"model": "qwen3-8b", "base_url": LOCAL_A}},
        active_profile="local-a",
    )
    mp.mark_explicit_profile_selection(cfg, "local-a")
    header = _header(cfg)
    assert "Explicit profile" in header
    assert "Dynamic routing" not in header

    cfg2 = _cfg(
        model="qwen3-8b",
        model_policy_mode="balanced",
        profiles={"local-a": {"model": "qwen3-8b", "base_url": LOCAL_A}},
        active_profile="local-a",
    )
    header2 = _header(cfg2)
    assert "Dynamic routing: balanced" in header2
    assert "Explicit profile" not in header2


def test_header_shows_hosted_badge_for_active_hosted_profile(tmp_path):
    cfg = _cfg(
        model="deepseek-chat",
        profiles={"cloud": {"model": "deepseek-chat", "base_url": HOSTED}},
        active_profile="cloud",
        provider="lemonade",
    )
    session = _session(tmp_path, cfg)
    try:
        assert "[HOSTED]" in session._calibration_badge()
        header = "\n".join(session.header_lines(120))
        assert "[HOSTED]" in header
    finally:
        session.close()


def test_header_has_no_hosted_badge_for_local_profile(tmp_path):
    cfg = _cfg(
        model="qwen3-8b",
        profiles={"local-a": {"model": "qwen3-8b", "base_url": LOCAL_A}},
        active_profile="local-a",
    )
    session = _session(tmp_path, cfg)
    try:
        assert "[HOSTED]" not in session._calibration_badge()
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# B-39 — /ignore list readable formatting
# --------------------------------------------------------------------------- #
def test_ignore_list_prints_readable_scope_report(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")
    (tmp_path / "debug.log").write_text("noise\n", encoding="utf-8")
    (tmp_path / ".pedacitoignore").write_text(
        "# comment\n*.log\nbuild/\n", encoding="utf-8")
    expected = select_mod.index_scope_tree(tmp_path, max_depth=3)
    totals = expected["totals"]
    session = _session(tmp_path)
    try:
        session.handle_line("/ignore list")
        text = _text(session)
    finally:
        session.close()
    assert "Index scope for" in text
    assert ".pedacitoignore rules:" in text
    assert "*.log" in text and "build/" in text
    assert (f"{totals['included_files']}/{totals['files']} file(s) "
            f"indexable") in text
    assert f"~{totals['tokens']:,} tokens" in text
    assert "[ ] ./" in text
    assert "debug.log" not in text          # ignored file content is pruned
    # The old bug printed the Python list repr and a false 0-file root.
    assert "['" not in text
    assert "(root) (0 file(s))" not in text


# --------------------------------------------------------------------------- #
# H5-37 — piped multi-command headless stdin
# --------------------------------------------------------------------------- #
def test_headless_piped_cr_commands_run_in_fifo_order(tmp_path):
    out = io.StringIO()
    session = TuiSession(
        tmp_path,
        _cfg(),
        headless=True,
        stdin=io.StringIO("/status\r/checkpoints\r/quit\r"),
        stdout=out,
        screen_reader=True,
    )
    assert session.run() == 0
    text = out.getvalue()
    assert "Pedacito TUI telemetry" in text
    assert "No checkpoints yet" in text
    assert "Goodbye" in text
    assert text.index("Pedacito TUI telemetry") < text.index("No checkpoints yet")
    assert text.index("No checkpoints yet") < text.index("Goodbye")


def test_headless_piped_mixed_line_endings_run_every_line(tmp_path):
    out = io.StringIO()
    session = TuiSession(
        tmp_path,
        _cfg(),
        headless=True,
        stdin=io.StringIO("status\r\n/checkpoints\n/btw 2+2\r/quit\n"),
        stdout=out,
        screen_reader=True,
    )
    assert session.run() == 0
    text = out.getvalue()
    # Bare "status" is plain chat text in the composer; the point is that every
    # later slash command still runs instead of being swallowed by the first
    # read.
    assert "No checkpoints yet" in text
    assert "[BTW] question: 2+2" in text
    assert "Goodbye" in text


def test_headless_quit_mid_batch_reports_unrun_lines(tmp_path):
    out = io.StringIO()
    session = TuiSession(
        tmp_path,
        _cfg(),
        headless=True,
        stdin=io.StringIO("/quit\r/status\r"),
        stdout=out,
        screen_reader=True,
    )
    assert session.run() == 0
    text = out.getvalue()
    assert "Goodbye" in text
    assert "not run (session ended before it could start): /status" in text


def test_readline_splits_a_single_pipe_chunk(tmp_path):
    session = TuiSession(
        tmp_path,
        _cfg(),
        headless=True,
        stdin=io.StringIO("one\rtwo\rthree"),
        stdout=io.StringIO(),
    )
    try:
        assert session._readline() == "one"
        assert session._readline() == "two"
        assert session._readline() == "three"
        assert session._readline() is None
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# B-41 / H5-39 — one activity entry per tool invocation
# --------------------------------------------------------------------------- #
def test_duplicate_tool_call_and_step_entries_are_deduplicated(tmp_path):
    session = _session(tmp_path)
    try:
        call = {"name": "read", "args": {"file": "README.md"},
                "id": "call_1", "turn": 1}
        session._apply_event("tool_call", dict(call))
        session._apply_event("tool_call", dict(call))     # duplicate delivery
        assert len(session.tool_cards) == 1
        step = {"action": "read", "detail": "README.md", "turn": 1,
                "obs_chars": 12}
        session._apply_event("step", dict(step))
        assert len(session.tool_cards) == 1
        assert sum("read" in line for line in session.activity) == 1
        session._apply_event("tool_result", {
            "id": "call_1", "name": "read", "ok": True, "preview": "body"})
        session._apply_event("tool_result", {
            "id": "call_1", "name": "read", "ok": True, "preview": "body"})
        assert len(session.tool_cards) == 1
        assert session.tool_cards[0]["output"] == "body"
    finally:
        session.close()


def test_step_and_tool_call_for_the_same_ranged_read_are_deduplicated(tmp_path):
    session = _session(tmp_path)
    try:
        session._apply_event("step", {
            "action": "read", "detail": "a.py L1-40", "turn": 1,
            "obs_chars": 200})
        session._apply_event("tool_call", {
            "name": "read",
            "args": {"file": "a.py", "start_line": 1, "end_line": 40},
            "id": "call_1", "turn": 1})
        assert len(session.tool_cards) == 1
        session._apply_event("tool_result", {
            "id": "call_1", "name": "read", "ok": True, "preview": "src"})
        assert len(session.tool_cards) == 1
        assert session.tool_cards[0]["output"] == "src"
    finally:
        session.close()


def test_same_tool_call_in_a_new_turn_is_a_new_entry(tmp_path):
    session = _session(tmp_path)
    try:
        session._apply_event("tool_call", {
            "name": "read", "args": {"file": "README.md"},
            "id": "call_1", "turn": 1})
        session._apply_event("tool_call", {
            "name": "read", "args": {"file": "README.md"},
            "id": "call_2", "turn": 2})
        assert len(session.tool_cards) == 2
        assert sum("read" in line for line in session.activity) == 2
    finally:
        session.close()


def test_distinct_tool_calls_in_one_turn_are_not_deduplicated(tmp_path):
    session = _session(tmp_path)
    try:
        session._apply_event("tool_call", {
            "name": "read", "args": {"file": "a.py"},
            "id": "call_1", "turn": 1})
        session._apply_event("tool_call", {
            "name": "read", "args": {"file": "b.py"},
            "id": "call_2", "turn": 1})
        assert len(session.tool_cards) == 2
    finally:
        session.close()


def test_distinct_read_ranges_on_one_file_are_not_deduplicated(tmp_path):
    session = _session(tmp_path)
    try:
        session._apply_event("tool_call", {
            "name": "read", "args": {"file": "a.py", "start_line": 1,
                                     "end_line": 40},
            "id": "call_1", "turn": 1})
        session._apply_event("tool_call", {
            "name": "read", "args": {"file": "a.py", "start_line": 80,
                                     "end_line": 120},
            "id": "call_2", "turn": 1})
        assert len(session.tool_cards) == 2
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# H5-41 — /quit is immediate
# --------------------------------------------------------------------------- #
def test_quit_sets_flag_and_cancels_worker_without_waiting(tmp_path):
    session = _session(tmp_path)
    cancelled = []
    try:
        session._task_running = True
        session._cancel_task = lambda: cancelled.append(True)
        assert session.handle_line("/quit") is False
        assert session._quit is True
        assert session._quitting is True
        assert cancelled == [True]
    finally:
        session.close()


def test_headless_quit_exits_quickly(tmp_path):
    out = io.StringIO()
    session = TuiSession(tmp_path, _cfg(), headless=True,
                         stdin=io.StringIO("/quit\n"), stdout=out)
    started = time.monotonic()
    assert session.run() == 0
    assert time.monotonic() - started < 0.5
    assert "Goodbye" in out.getvalue()


def test_finish_task_skips_slow_on_done_while_quitting(tmp_path):
    session = _session(tmp_path)
    called = []
    try:
        session._quitting = True
        session._task_on_done = lambda holder: called.append(True)
        session._finish_task({"result": None, "error": None})
        assert called == []
    finally:
        session.close()
