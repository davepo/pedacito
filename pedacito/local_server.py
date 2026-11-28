"""A local ``ThreadingHTTPServer`` that does not perform reverse DNS.

``http.server.HTTPServer.server_bind()`` sets ``server_name`` with
``socket.getfqdn(host)``.  For a loopback bind that reverse lookup is pure
overhead, and on macOS (mDNS) it can block for tens of seconds -- long enough
for the review page and tests that wait for a server to start to time out.
We already know the bind address, so use it directly.
"""

from __future__ import annotations

import socket
import socketserver
from http.server import ThreadingHTTPServer

# Ephemeral ports in Chromium's restricted port list that trigger
# net::ERR_UNSAFE_PORT when Windows/OS allocates them for port=0 binds.
_BROWSER_UNSAFE_PORTS = frozenset({
    6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080,
})


class LocalHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound without a reverse-DNS lookup."""

    daemon_threads = True

    def server_bind(self) -> None:
        requested_port = self.server_address[1]
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        if requested_port == 0 and port in _BROWSER_UNSAFE_PORTS:
            held: list[socket.socket] = []
            try:
                for _ in range(8):
                    held.append(self.socket)
                    self.socket = socket.socket(
                        self.address_family, self.socket_type)
                    self.server_address = (host, 0)
                    socketserver.TCPServer.server_bind(self)
                    host, port = self.server_address[:2]
                    if port not in _BROWSER_UNSAFE_PORTS:
                        break
            finally:
                for sock in held:
                    try:
                        sock.close()
                    except OSError:
                        pass
        self.server_name = host
        self.server_port = port
