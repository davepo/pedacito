"""A read-only stdio MCP server exposing Pedacito's own navigation tools.

    pdc mcp serve [--root DIR] [--read-only]

Speaks JSON-RPC 2.0 over stdin/stdout (MCP 2024-11-05 / 2025-03-26) and exposes
five tools -- ``find``, ``outline``, ``callers``, ``context``, ``read`` -- all
read-only and all routed through the same containment every other Pedacito
read uses: ``security.resolve_safe_path`` and the sensitive-file exclusions
(the tool implementations refuse traversal, symlink/junction escapes and
sensitive paths before any text is returned). The index is loaded from
``.pedacito/index.db`` (built statically, no model calls) so the server stays
offline and deterministic.

Stdio is forced to UTF-8 with ``\\n`` framing on every platform, so Windows
never corrupts a frame with a ``\\r\\n`` translation.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import __version__
from . import index as index_mod
from . import security, surrogate_proxy

PROTOCOL_VERSION = "2025-03-26"
_ACCEPTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

_TOOLS = (
    {"name": "find",
     "description": "Search indexed definitions by name, signature or summary.",
     "inputSchema": {
         "type": "object",
         "properties": {"pattern": {"type": "string"}},
         "required": ["pattern"],
     }},
    {"name": "outline",
     "description": "A compact table of contents for one file or directory.",
     "inputSchema": {
         "type": "object",
         "properties": {"file": {"type": "string"}},
         "required": ["file"],
     }},
    {"name": "callers",
     "description": "Where a symbol is defined, what it calls, and its callers.",
     "inputSchema": {
         "type": "object",
         "properties": {"symbol": {"type": "string"}},
         "required": ["symbol"],
     }},
    {"name": "context",
     "description": "One bundled observation for a definition or file.",
     "inputSchema": {
         "type": "object",
         "properties": {"symbol": {"type": "string"}, "file": {"type": "string"}},
     }},
    {"name": "read",
     "description": "Exact line-numbered source for a file span (or a symbol).",
     "inputSchema": {
         "type": "object",
         "properties": {"file": {"type": "string"},
                        "symbol": {"type": "string"},
                        "start": {"type": "integer"},
                        "end": {"type": "integer"}},
     }},
)


def _tool_schema() -> dict:
    return {"tools": [dict(t) for t in _TOOLS]}


def _force_utf8_stdio() -> None:
    """UTF-8, ``\\n`` framing on every platform (Windows never emits ``\\r\\n``)."""
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace", newline="\n")
            except (OSError, ValueError):
                pass


class _McpServer:
    def __init__(self, root: Path, read_only: bool = True):
        self.root = root.resolve()
        self.read_only = bool(read_only)
        self._idx = None
        self._cfg = None

    def _load(self):
        if self._idx is not None:
            return self._idx, self._cfg
        from . import config as config_mod
        cfg = config_mod.Config()
        idx = index_mod.Index.load(self.root)
        if idx is None:
            try:
                idx = index_mod.build([str(self.root)], cfg, client=None,
                                      root=self.root, summarise=False,
                                      verbose=False)
            except Exception:
                idx = index_mod.Index(self.root, [])
        self._idx = idx
        self._cfg = cfg
        return idx, cfg

    def _file_error(self, file) -> str:
        """'' when `file` is a safe, non-sensitive project path; else an ERROR
        string to return instead of dispatching to `tools.*`.

        The stdio server is read-only but still MUST apply the same containment
        every other Pedacito read uses: a `file` argument is resolved through
        `security.resolve_safe_path` (traversal and symlink escapes refused)
        and rejected when it names a sensitive/credential path, before any
        tool reads it.
        """
        text = str(file or "").strip()
        if not text:
            return ""
        try:
            safe = security.resolve_safe_path(self.root, text)
        except security.SecurityError as exc:
            return f"ERROR: refusing path: {exc}"
        if security.is_sensitive_path(safe):
            return f"ERROR: refusing sensitive path: {text}"
        return ""

    def call_tool(self, name: str, args: dict) -> str:
        from . import tools as tools_mod
        idx, cfg = self._load()
        a = args if isinstance(args, dict) else {}
        if name == "find":
            return tools_mod.tool_find(idx, str(a.get("pattern") or ""))
        if name == "outline":
            err = self._file_error(a.get("file"))
            if err:
                return err
            return tools_mod.tool_outline(idx, cfg, str(a.get("file") or ""))
        if name == "callers":
            return tools_mod.tool_callers(idx, str(a.get("symbol") or ""))
        if name == "context":
            err = self._file_error(a.get("file"))
            if err:
                return err
            return tools_mod.tool_context(idx, cfg,
                                          symbol=str(a.get("symbol") or ""),
                                          file=str(a.get("file") or ""))
        if name == "read":
            err = self._file_error(a.get("file"))
            if err:
                return err
            return tools_mod.tool_read(idx, cfg, str(a.get("file") or ""),
                                       int(a.get("start") or 1),
                                       int(a.get("end") or 0),
                                       symbol=str(a.get("symbol") or ""))
        return f"ERROR: unknown tool {name!r}"

    def handle(self, msg: dict) -> dict | None:
        method = msg.get("method")
        if method == "initialize":
            return {"protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "pedacito",
                                   "version": __version__}}
        if method == "notifications/initialized":
            return None                      # no reply (notification)
        if method == "ping":
            return {}
        if method == "tools/list":
            return _tool_schema()
        if method == "tools/call":
            params = msg.get("params") or {}
            name = str((params or {}).get("name") or "")
            arguments = (params or {}).get("arguments") or {}
            text = self.call_tool(name, arguments)
            return {"content": [{"type": "text", "text": text}],
                    "isError": text.startswith("ERROR")}
        return {"error": {"code": -32601,
                          "message": f"method not supported: {method}"}}


def serve_stdio(root: Path | str = ".", read_only: bool = True) -> int:
    """Run the JSON-RPC loop until stdin EOF. Returns the process exit code."""
    _force_utf8_stdio()
    server = _McpServer(Path(root), read_only=read_only)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        rid = msg.get("id")
        if rid is None:
            # A notification with no id: handle initialize-notifications only.
            if msg.get("method") == "notifications/initialized":
                server.handle(msg)
            continue
        try:
            result = server.handle(msg)
        except Exception as exc:             # never let a tool crash the server
            result = {"error": {"code": -32603,
                                "message": str(exc)[:400]}}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid,
                                     "result": result}) + "\n")
        sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    """``python -m pedacito.mcp_server [--root DIR] [--read-only]``."""
    import argparse
    parser = argparse.ArgumentParser(
        prog="pedacito-mcp-server",
        description="Read-only Pedacito stdio MCP server (find/outline/callers/"
                    "context/read).")
    parser.add_argument("--root", default=".")
    parser.add_argument("--read-only", action="store_true", default=True)
    args = parser.parse_args(argv)
    # The read-only stdio server never needs ambient API keys or service
    # tokens. Scrub raw credential variables before serving so a tool payload
    # or server process can never expose a real secret; any known registered
    # value is replaced by its opaque pdc-surrogate handle.
    surrogate_proxy.sanitize_process_env()
    return serve_stdio(args.root, read_only=args.read_only)


if __name__ == "__main__":
    raise SystemExit(main())
