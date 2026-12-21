"""ACC-1: streamed incremental usage deltas must be merged, not dropped."""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pedacito import billing  # noqa: E402
from pedacito.llm import LLMClient  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from tests._v096_r07_helpers import _hosted_cfg  # noqa: E402


class _DeltaUsageHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return None

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        common = {
            "id": "chatcmpl-delta", "object": "chat.completion.chunk",
            "created": 1700000000, "model": "gpt-mock",
        }
        frames = [
            {**common, "choices": [{
                "index": 0, "delta": {"content": "stream delta ok"},
                "finish_reason": "stop"}]},
            {**common, "choices": [], "usage": {
                "prompt_tokens": 1000, "completion_tokens": 0,
                "total_tokens": 1000,
                "prompt_tokens_details": {"cached_tokens": 400},
                "completion_tokens_details": {"reasoning_tokens": 80}}},
            {**common, "choices": [], "usage": {
                "prompt_tokens": 0, "completion_tokens": 200,
                "total_tokens": 200,
                "completion_tokens_details": {"reasoning_tokens": 80}}},
        ]
        for frame in frames:
            self.wfile.write(
                b"data: " + json.dumps(frame).encode("utf-8") + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


def test_acc1_stream_delta_usage_is_merged_once(tmp_path):
    srv = LocalHTTPServer(("127.0.0.1", 0), _DeltaUsageHandler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{srv.server_port}/v1"
        cfg = _hosted_cfg(base_url, tmp_path=tmp_path)
        ledger_path = tmp_path / "ledger.json"
        ledger = billing.BillingLedger(
            ledger_path, root_task_id="acc1", max_cost_usd=5.0, strict=False)
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            out = client.chat(
                [{"role": "user", "content": "marker"}], 200, stream=True)
        assert out == "stream delta ok"
        receipt = ledger.export_receipt()
        totals = receipt["totals"]
        assert totals["settled_attempts"] == 1
        assert abs(totals["metered_api_usd"] - 0.003) < 1e-9
        entry = [e for e in receipt["entries"]
                 if e["status"] == "settled"][-1]
        assert entry["prompt_tokens"] == 1000
        assert entry["completion_tokens"] == 200
        assert entry["fresh_input_tokens"] == 600
        assert entry["cached_tokens"] == 400
        assert entry["reasoning_tokens"] == 80
        assert entry["provider_total_tokens"] == 1200
        assert entry["actual_usd"] == pytest.approx(0.003, abs=1e-12)
    finally:
        srv.shutdown()
        srv.server_close()


