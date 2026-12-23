"""Regression: local scaffolding repeated an entire generated test indefinitely."""
from types import SimpleNamespace

from pedacito.llm.streaming import _StreamLoopGuard, _repeat_run


def _body(number):
    return f"def test_case_{number}():\n" + "".join(
        f"    assert record[{n}] == {n}\n" for n in range(65)
    )


def test_long_test_body_stops_before_another_full_window(capsys):
    body = _body(0)
    stream = "opening prose\n" * 10 + body * 12
    client = SimpleNamespace()
    guard = _StreamLoopGuard()
    for i in range(0, len(stream), 17):
        if guard.feed(client, stream[i:i + 17]):
            break
    else:
        raise AssertionError("long exact loop was never stopped")
    assert 3 * len(body) <= i + 17 < 14000
    assert client.stream_truncated and client.stream_repetition
    assert client._nudge_presence
    assert "repeating the same text" in capsys.readouterr().err


def test_varied_tests_and_two_copies_are_not_loops():
    assert _repeat_run(_body(0) * 2) == (0, 0)
    guard = _StreamLoopGuard()
    stream = "".join(_body(n) for n in range(20))
    assert not any(guard.feed(SimpleNamespace(), stream[i:i + 31])
                   for i in range(0, len(stream), 31))


def test_short_loop_is_still_detected_after_long_varied_prefix():
    prefix = "".join(_body(n) for n in range(12))
    assert _repeat_run(prefix + ("start:" + "x" * 195) * 21)[0] == 201
