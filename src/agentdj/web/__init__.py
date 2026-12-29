"""`agentdj web`: the now-playing page, and the few daemon methods it needs, over HTTP.

The page can skip songs and write to the agent, so requests are checked:

- On a loopback address the Host header has to name loopback, which stops a site that rebinds its
  DNS name to 127.0.0.1.
- On any other address a token is needed. The printed link carries it once; a cookie keeps it.
- A POST has to be JSON and, when a browser says where it comes from, from this page.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
import socket
import sys
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

from agentdj.api import ApiError, Client

FONTS = ("inter-latin-400.woff2", "inter-latin-500.woff2", "inter-latin-600.woff2")
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    **{f"/fonts/{f}": (f"fonts/{f}", "font/woff2") for f in FONTS},
}
METHODS = {"feedback", "skip", "pause", "queue", "requests", "volume"}
MAX_BODY = 16_384


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr: tuple[str, int], sock: str, token: str | None) -> None:
        self.address_family = socket.AF_INET6 if ":" in addr[0] else socket.AF_INET
        super().__init__(addr, Handler)
        self.sock_path, self.token = sock, token


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def reply(self, code: int, body: bytes, ctype: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, code: int, value: Any) -> None:
        self.reply(code, json.dumps(value, ensure_ascii=False).encode(), "application/json")

    def refuse(self, code: int, why: str) -> None:
        self.close_connection = True  # a body may be left unread
        self.reply_json(code, {"error": why})

    def allowed(self) -> bool:
        if self.server.token is None:
            return is_loopback(urlsplit(f"//{self.headers.get('Host', '')}").hostname or "")
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get("agentdj")
        return cookie is not None and secrets.compare_digest(cookie.value, self.server.token)

    def call(self, method: str, params: dict[str, Any]) -> None:
        c = Client(self.server.sock_path)
        try:
            self.reply_json(200, c.call(method, **params))
        except ApiError as e:
            down = "not reachable" in str(e) or "closed the connection" in str(e)
            self.reply_json(503 if down else 400, {"error": str(e)})
        finally:
            c.close()

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        given = parse_qs(url.query).get("token", [""])[0]
        if self.server.token and given and secrets.compare_digest(given.encode(), self.server.token.encode()):
            cookie = f"agentdj={self.server.token}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict"
            self.reply(303, b"", "text/plain", {"Location": "/", "Set-Cookie": cookie})
        elif not self.allowed():
            self.refuse(403, "open the link that `agentdj web` printed")
        elif url.path == "/api/status":
            self.call("status", {"n": 8})
        elif url.path in FILES:
            name, ctype = FILES[url.path]
            self.reply(200, resources.files(__name__).joinpath(name).read_bytes(), ctype)
        else:
            self.refuse(404, "not found")

    def do_POST(self) -> None:
        origin, method = self.headers.get("Origin"), self.path.removeprefix("/api/")
        length = self.headers.get("Content-Length", "")
        if not self.allowed():
            return self.refuse(403, "open the link that `agentdj web` printed")
        if origin and urlsplit(origin).netloc != self.headers.get("Host"):
            return self.refuse(403, "not from this page")
        if self.headers.get_content_type() != "application/json":
            return self.refuse(415, "send JSON")
        if method not in METHODS:
            return self.refuse(404, f"no method {method!r}")
        if not length.isdigit() or int(length) > MAX_BODY:
            return self.refuse(413, "too long")
        try:
            params = json.loads(self.rfile.read(int(length)) or b"{}")
        except ValueError:
            return self.refuse(400, "not JSON")
        if not isinstance(params, dict):
            return self.refuse(400, "send a JSON object")
        self.call(method, params)


def serve(sock: str, host: str, port: int) -> int:
    token = None if is_loopback(host) else secrets.token_urlsafe(18)
    try:
        srv = Server((host, port), sock, token)
    except OSError as e:
        print(f"agentdj: cannot listen on {host}:{port}: {e.strerror}", file=sys.stderr)
        return 1
    shown = socket.gethostname() if host in ("0.0.0.0", "::") else f"[{host}]" if ":" in host else host
    print(f"http://{shown}:{srv.server_port}/" + (f"?token={token}" if token else ""), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
