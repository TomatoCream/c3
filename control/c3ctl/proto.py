"""Control-plane wire format: one JSON object per line over TCP."""

from __future__ import annotations

import json
import socket
from typing import Any

DEFAULT_PORT = 7000


class Conn:
    """A JSON-lines connection. Every request gets exactly one reply."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.rfile = sock.makefile("r", encoding="utf-8", newline="\n")
        self.wfile = sock.makefile("w", encoding="utf-8", newline="\n")

    @classmethod
    def connect(cls, host: str, port: int, timeout: float = 5.0) -> "Conn":
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(None)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return cls(sock)

    def send(self, obj: dict[str, Any]) -> None:
        self.wfile.write(json.dumps(obj, separators=(",", ":")) + "\n")
        self.wfile.flush()

    def recv(self) -> dict[str, Any] | None:
        line = self.rfile.readline()
        if not line:
            return None
        return json.loads(line)

    def call(self, cmd: str, **kwargs: Any) -> dict[str, Any]:
        """Sends a command and waits for its reply; raises if the agent reports an error."""
        self.send({"cmd": cmd, **kwargs})
        reply = self.recv()
        if reply is None:
            raise ConnectionError(f"agent closed the connection during {cmd!r}")
        if not reply.get("ok", False):
            raise AgentError(cmd, reply.get("error", "unknown error"))
        return reply

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class AgentError(RuntimeError):
    def __init__(self, cmd: str, message: str):
        super().__init__(f"{cmd}: {message}")
        self.cmd = cmd
        self.message = message
