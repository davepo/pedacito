"""RP-03: two-phase gather-mutation completion honesty + receipt version.

Round 5 (`R5-093-NEW-01`): a real small model finished a `two_phase` task
entirely through gather tools (`write` + a green `run_test`) and answered in
prose with no edit blocks. The tracker never credited the pure
test/verification clause, so the result carried `unaccepted: ["R3"]`,
`_ask_task_ok` returned False, and the CLI printed `ERROR: NOTHING APPLIED`
and exited 1 even though `settled` was True.

Negative controls preserve the partial-file and zero-apply gates.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, cli, events, index as index_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402


class StubClient:
    """Minimal scripted client for the real CLI ask pipeline."""

    def __init__(self, cfg, steps, replies):
        self.cfg = cfg
        self.steps = list(steps)
        self.replies = list(replies)
        self.on_call = None
        self.on_start = None
        self.site = ""
        self.fewshot: list = []
        self.chars_per_token = 0.0
        self.truncated_field = ""
        self.stream_truncated = False
        self.step_truncated = False
        self.partial_text = ""
        self.actions = 0
        self.calls = 0
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "reasoning_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "seconds": 0.0, "cost": 0.0}

    def check(self, warn: bool = True):
        return ""

    def warmup(self):
        return None

    def cancel(self):
        return None

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        step = self.steps.pop(0) if self.steps else {"action": "done"}
        self._record("gather")
        return {"reasoning": "r", **step}

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        self._record("answer")
        return reply

    def _record(self, site: str) -> None:
        self.calls += 1
        rec = {"site": site, "prompt_tokens": 100, "completion_tokens": 20,
               "total_tokens": 120, "reasoning_tokens": 0, "cached_tokens": 0,
               "cache_write_tokens": 0, "seconds": 0.25, "tok_per_sec": 80.0,
               "cost": 0.0, "model": self.cfg.model,
               "provider": "stub-provider", "finish": "stop"}
        events.note_call(rec)
        if self.on_call is not None:
            self.on_call(rec)
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += rec["prompt_tokens"]
        self.stats["completion_tokens"] += rec["completion_tokens"]
        self.stats["total_tokens"] += rec["total_tokens"]
        self.stats["seconds"] += rec["seconds"]


def _setup_project(tmp_path, files):
    proj = tmp_path / "proj"
    proj.mkdir()
    for rel, text in files.items():
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg_file = tmp_path / "user.toml"
    cfg_file.write_text(
        "vram_gb = 8\n"
        "refresh_summaries = 0\n"
        "log_sessions = false\n"
        "show_telemetry = false\n"
        "allow_shell = true\n"
        "allow_write = true\n"
        "verify_tests = true\n"
        "incremental_edit_loop = false\n"
        "backup = false\n",
        encoding="utf-8",
    )
    return proj, cfg_file


def _run_ask(project, cfg_file, monkeypatch, task, steps, replies, *extra):
    monkeypatch.setenv("PEDACITO_VRAM_GB", "8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_file.parent / "xdg"))
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "stub-model"
    cfg.refresh_summaries = 0
    cfg.log_sessions = False
    cfg.show_telemetry = False
    idx = index_mod.build([str(project)], cfg, client=None, summarise=False,
                          root=project)
    holder: list = []

    def make_client(run_cfg):
        client = StubClient(run_cfg, steps, replies)
        holder.append(client)
        return client

    monkeypatch.setattr(cli, "LLMClient", make_client)
    monkeypatch.setattr(cli, "_get_index", lambda *a, **k: idx)
    code = cli.main([
        "ask", str(project), "-t", task,
        "--config", str(cfg_file), "--model", "stub-model",
        "--url", "http://127.0.0.1:9/v1",
        "--execution-mode", "two_phase", "--apply", *extra,
    ])
    return code, holder


def test_gather_writes_green_test_prose_answer_is_landed(
        tmp_path, monkeypatch, capsys):
    task = (
        "1. Create palindrome.py with is_palindrome.\n"
        "2. Create test_palindrome.py with tests.\n"
        "3. Run pytest to verify all tests pass."
    )
    proj, cfg_file = _setup_project(tmp_path, {})
    steps = [
        {"action": "write", "file": "palindrome.py",
         "content": "def is_palindrome(s):\n    return s == s[::-1]\n"},
        {"action": "write", "file": "test_palindrome.py",
         "content": ("from palindrome import is_palindrome\n\n"
                     "def test_ok():\n"
                     "    assert is_palindrome('aba')\n")},
        {"action": "run_test", "target": "test_palindrome.py"},
        {"action": "done"},
    ]
    seen: dict = {}
    real = cli.loop.run_task

    def spy(*a, **k):
        tr = real(*a, **k)
        seen["tr"] = tr
        return tr

    monkeypatch.setattr(cli.loop, "run_task", spy)
    code, _holder = _run_ask(
        proj, cfg_file, monkeypatch, task, steps,
        ["Created palindrome.py and test_palindrome.py; tests pass."],
    )
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "NOTHING APPLIED" not in err
    tr = seen["tr"]
    assert tr.settled is True
    assert tr.applied is False
    assert tr.changed == ["palindrome.py", "test_palindrome.py"]
    assert tr.tests_ok is True
    assert tr.unaccepted == []
    args = SimpleNamespace(apply=True, review=False, no_review=False)
    cfg = Config()
    assert cli._ask_task_ok(args, cfg, tr, None, False) is True
    assert "palindrome" in (proj / "palindrome.py").read_text(encoding="utf-8")
    assert (proj / "test_palindrome.py").is_file()


def test_partial_two_file_gather_keeps_unedited_clause_unaccepted_strict_fails(
        tmp_path, monkeypatch, capsys):
    task = ("Update a.py to set counter = 1. "
            "Also update b.py to set counter = 2.")
    proj, cfg_file = _setup_project(
        tmp_path, {"a.py": "counter = 0\n", "b.py": "counter = 0\n"})
    steps = [
        {"action": "write", "file": "a.py", "content": "counter = 1\n"},
        {"action": "done"},
    ]
    seen: dict = {}
    real = cli.loop.run_task

    def spy(*a, **k):
        tr = real(*a, **k)
        seen["tr"] = tr
        return tr

    monkeypatch.setattr(cli.loop, "run_task", spy)
    code, _holder = _run_ask(
        proj, cfg_file, monkeypatch, task, steps,
        ["Updated a.py; b.py was left as is."], "--strict",
    )
    _out, err = capsys.readouterr()
    assert code == 1, err
    tr = seen["tr"]
    assert tr.unaccepted == ["R2"]
    assert "b.py" in tr.clause_texts["R2"]
    assert "R2" in err
    assert (proj / "a.py").read_text(encoding="utf-8") == "counter = 1\n"
    assert (proj / "b.py").read_text(encoding="utf-8") == "counter = 0\n"


def test_zero_gather_mutations_and_no_edits_still_nothing_applied(
        tmp_path, monkeypatch, capsys):
    task = "Update a.py to add A = 1."
    proj, cfg_file = _setup_project(tmp_path, {"a.py": "A = 0\n"})
    steps = [{"action": "done"}]
    code, _holder = _run_ask(
        proj, cfg_file, monkeypatch, task, steps,
        ["I would update a.py later."],
    )
    _out, err = capsys.readouterr()
    assert code == 1, err
    assert "NOTHING APPLIED" in err
    assert (proj / "a.py").read_text(encoding="utf-8") == "A = 0\n"


def test_billing_rate_version_is_v093():
    assert billing.RATE_VERSION == "v0.9.3"
