"""Protocol-level guards for the JSONL-RPC transport.

The 0.5.2 bump is strictly additive: every 0.4.0 envelope and method stays
identical, and the only new capability is ``sdk_conformance``. These tests pin
the version, the capability set, ``--describe`` and the hello/status frames so
the Python and JavaScript SDKs cannot drift from the server.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import rpc  # noqa: E402
from test_sprint5_rpc import Harness  # noqa: E402


def test_protocol_version_is_0_5_2():
    assert rpc.PROTOCOL_VERSION == "0.5.2"


def test_capabilities_are_additive_and_keep_every_0_4_0_key():
    for key in ("sessions", "event_seq_replay", "permission_session_keyed",
                "policy_engine"):
        assert rpc.CAPABILITIES.get(key) is True, key
    assert rpc.CAPABILITIES.get("sdk_conformance") is True


def test_describe_reports_the_same_version_and_capabilities():
    described = rpc.describe()
    assert described["protocol_version"] == rpc.PROTOCOL_VERSION
    assert described["capabilities"]["sdk_conformance"] is True
    assert "hello" in described["methods"]
    assert "ask" in described["methods"]


def test_hello_and_status_carry_the_version_and_capabilities():
    h = Harness()
    h.inp.feed({"id": 1, "method": "hello"})
    hello = h.respond(1)
    assert hello["ok"]
    assert hello["result"]["protocol_version"] == "0.5.2"
    assert hello["result"]["capabilities"]["sdk_conformance"] is True

    h.inp.feed({"id": 2, "method": "status"})
    status = h.respond(2)
    assert status["ok"]
    assert status["result"]["protocol_version"] == "0.5.2"
    assert status["result"]["busy"] is False
    h.stop()


def test_every_frame_on_stdout_is_parseable_jsonl():
    h = Harness()
    h.inp.feed({"id": 1, "method": "status"})
    h.inp.feed({"id": 2, "method": "not_a_method"})
    h.inp.feed_raw("{broken\n")
    assert h.respond(1)["ok"]
    assert not h.respond(2)["ok"]
    for line in h.buf.getvalue().splitlines():
        assert isinstance(json.loads(line), dict)
    h.stop()
