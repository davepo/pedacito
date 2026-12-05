"""WP-8012 / DF-020: OS-username redaction guards in the debug-report redactor.

`DOMAIN\\user` and `user=<name>` must scrub to `<USER>`, while system paths
such as `/usr/bin` and `/dev/null` must never be corrupted by the username
scrubber.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy  # noqa: E402


def test_scrub_usernames_domain_and_equals_without_path_corruption(monkeypatch):
    monkeypatch.setattr(autopsy, "_usernames", lambda: ("alice",))
    stats: dict[str, int] = {}
    out = autopsy._scrub_usernames(
        r"DOMAIN\alice user=alice /usr/bin /dev/null alice", stats)
    assert r"DOMAIN\<USER>" in out
    assert "user=<USER>" in out
    assert "/usr/bin" in out
    assert "/dev/null" in out
    # three standalone occurrences: DOMAIN\alice, user=alice, trailing alice.
    assert stats.get("usernames", 0) == 3


def test_scrub_usernames_never_corrupts_usr_bin_or_dev_null(monkeypatch):
    # Even when the OS account names collide with path words, system paths are
    # never corrupted: the `/` boundary suppresses every match.
    monkeypatch.setattr(autopsy, "_usernames",
                        lambda: ("usr", "bin", "dev", "null"))
    out = autopsy._scrub_usernames("/usr/bin /dev/null", {})
    assert out == "/usr/bin /dev/null"


def test_scrub_usernames_never_corrupts_larger_tokens(monkeypatch):
    # A name that is part of a larger token (`<name>-helper`, `<name>.txt`)
    # is never scrubbed: `-` and `.` are boundaries that suppress the match.
    monkeypatch.setattr(autopsy, "_usernames", lambda: ("alice",))
    out = autopsy._scrub_usernames("alice-helper alice.txt alice", {})
    assert "alice-helper" in out
    assert "alice.txt" in out
    assert "<USER>" in out
