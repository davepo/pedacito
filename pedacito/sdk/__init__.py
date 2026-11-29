"""Pedacito Python SDK: sync and asyncio clients over the JSONL-RPC session.

Usage
-----
    from pedacito.sdk import PedacitoClient, PermissionRequest

    def decide(request: PermissionRequest) -> str:
        return "allow_once" if request.category == "read" else "deny"

    with PedacitoClient(".", on_permission=decide) as client:
        print(client.status()["profile"])
        result = client.ask("where is login handled?")
        print(result.reply)

The clients wrap ``python -m pedacito rpc`` (argv-only, ``shell=False``) and
keep one warm index/session for the whole ``with`` block. Importing this
package has no side effects: no subprocess starts until ``start()`` (or
entering the context manager) is called.
"""

from __future__ import annotations

from .client import (
    DEFAULT_TIMEOUT,
    MAX_LINE,
    PROTOCOL_VERSION,
    AsyncPedacitoClient,
    PedacitoClient,
    build_argv,
    check_protocol,
)
from .types import (
    AskResult,
    PedacitoError,
    PermissionRequest,
    ProtocolMismatchError,
    RpcClosedError,
    RpcError,
    RpcEvent,
    RpcTimeoutError,
)

__all__ = [
    "AskResult",
    "AsyncPedacitoClient",
    "DEFAULT_TIMEOUT",
    "MAX_LINE",
    "PROTOCOL_VERSION",
    "PedacitoClient",
    "PedacitoError",
    "PermissionRequest",
    "ProtocolMismatchError",
    "RpcClosedError",
    "RpcError",
    "RpcEvent",
    "RpcTimeoutError",
    "build_argv",
    "check_protocol",
]
