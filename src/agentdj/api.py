"""The daemon's local API: newline-delimited JSON over a unix socket.

Request ``{"id": 1, "method": "status", "params": {...}}``; reply ``{"id": 1, "result": ...}`` or
``{"id": 1, "error": {"message": "..."}}``. A connection may carry several requests in turn.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import socketserver
import stat
import threading
from collections.abc import Callable
from typing import Any


class ApiError(RuntimeError):
    pass


class _Handler(socketserver.StreamRequestHandler):
    server: _Server

    def handle(self) -> None:
        for line in self.rfile:
            if not line.strip():
                continue
            rid = None
            try:
                req = json.loads(line)
                rid = req.get("id")
                fn = self.server.methods.get(req.get("method", ""))
                if fn is None:
                    raise ApiError(f"unknown method {req.get('method')!r}")
                reply = {"id": rid, "result": fn(**(req.get("params") or {}))}
            except Exception as e:
                msg = str(e) if isinstance(e, ApiError | ValueError | LookupError) else f"{type(e).__name__}: {e}"
                reply = {"id": rid, "error": {"message": msg}}
            try:
                self.wfile.write(json.dumps(reply, default=str).encode() + b"\n")
                self.wfile.flush()
            except OSError:
                return


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    methods: dict[str, Callable[..., Any]]


class ApiServer:
    def __init__(self, path: str, methods: dict[str, Callable[..., Any]]) -> None:
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if os.path.lexists(path):
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise ApiError(f"{path} exists and is not a socket; refusing to replace it")
            if not _stale(path):
                raise ApiError(f"another agentdj daemon is listening on {path}")
            os.unlink(path)
        old = os.umask(0o177)
        try:
            self.srv = _Server(path, _Handler)
        finally:
            os.umask(old)
        self.srv.methods = methods
        self.thread = threading.Thread(target=self.srv.serve_forever, name="api", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        if self.thread.ident is not None:  # shutdown() waits for serve_forever, which never ran otherwise
            self.srv.shutdown()
        self.srv.server_close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)


def _stale(path: str) -> bool:
    """True when nothing listens on the socket at `path` (connection refused); False when
    something does. Any other error is raised, leaving the path alone."""
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(path)
        return False
    except ConnectionRefusedError:
        return True
    finally:
        s.close()


class Client:
    """Synchronous client; one connection, one request at a time."""

    def __init__(self, path: str, timeout: float = 30.0) -> None:
        self.path = path
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.rf: Any = None
        self.rid = 0
        self.lock = threading.Lock()

    def _connect(self, timeout: float) -> None:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(timeout)
        try:
            s.connect(self.path)
        except OSError as e:
            s.close()
            raise ApiError(
                f"agentdj daemon not reachable at {self.path} ({e.strerror}); start it with `agentdj daemon`"
            ) from e
        self.sock, self.rf = s, s.makefile("rb")

    def call(self, method: str, timeout: float | None = None, **params: Any) -> Any:
        timeout = self.timeout if timeout is None else timeout
        with self.lock:
            if self.sock is None:
                self._connect(timeout)
            assert self.sock is not None
            self.rid += 1
            self.sock.settimeout(timeout)
            try:
                self.sock.sendall(json.dumps({"id": self.rid, "method": method, "params": params}).encode() + b"\n")
                line = self.rf.readline()
            except OSError as e:
                self.close()
                raise ApiError(f"agentdj daemon: {e}") from e
            if not line:
                self.close()
                raise ApiError("agentdj daemon closed the connection")
            reply = json.loads(line)
            if "error" in reply:
                raise ApiError(reply["error"]["message"])
            return reply["result"]

    def close(self) -> None:
        if self.sock:
            self.sock.close()
        self.sock = None
