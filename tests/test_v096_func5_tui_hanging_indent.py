"""FUNC-5 (R02-V1/V2): help soft-wrap continuations keep hanging indent."""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito.tui.commands import help_text  # noqa: E402
from test_wp9200f_tui_cleanliness import _headless_session  # noqa: E402

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _plain(row: str) -> str:
    return _ANSI.sub("", row).rstrip()


def test_help_soft_wrap_keeps_hanging_indent_beneath_description(tmp_path):
    session = _headless_session(tmp_path, width=78)
    try:
        for lang in ("en", "es"):
            lines = [_plain(row) for row in session._wrap_transcript_line(
                "system", help_text(lang), 70)]
            for cmd in ("/map", "/files", "/create-skill"):
                idx = next(i for i, line in enumerate(lines)
                           if line.strip().startswith(cmd))
                assert idx + 1 < len(lines), (lang, cmd)
                cont = lines[idx + 1]
                # Continuation lines align under the description column
                # (2-cell gutter + 28-char command/description layout).
                lead = len(cont) - len(cont.lstrip(" "))
                assert lead == 30, (lang, cmd, cont)
            expected = (("project|user]", "symbols")
                        if lang == "en" else
                        ("project|user]", "principales", "ocultos"))
            for needle in expected:
                row = next(line for line in lines
                           if line.strip().endswith(needle))
                assert len(row) - len(row.lstrip(" ")) == 30, (lang, needle)
            assert all(len(line) <= 70 for line in lines), lang
    finally:
        session.close()
