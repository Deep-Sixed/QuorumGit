"""Streamable HTTP transport for the MCP server (docs/design/mcp-server.md, 5b).

One endpoint, ``POST /mcp``, carrying one JSON-RPC message per request and
answering with ``application/json`` (the server never opens an event stream,
so ``GET`` and ``DELETE`` are refused with 405). The protocol itself is
``mcp.Server``, shared with the stdio transport.

The server is stateless: every request names its own agent with
``Authorization: Bearer <token>``, so one listener can serve several agents
(for example one gateway upstream per agent), and revocation applies to the
next request. Security, in the order it is checked:

- It listens on a loopback address only, never on a LAN or public address.
  Remote clients reach it through a TLS-terminating proxy the operator runs.
- ``Host`` must name the listener (or a name the operator allowed for that
  proxy), and a browser ``Origin`` is refused unless the operator allowed it:
  the MCP specification's protection against DNS rebinding.
- A missing, unknown or revoked token gets ``401`` before the body is read.
- Bodies are limited in size, must declare their length, and must be JSON.

Standard library only.
"""

from __future__ import annotations

import ipaddress
import json
import os
import signal
import socket
import sys
import threading
from collections.abc import Iterable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import mcp, store
from .config import Config
from .registry import RegistryError

ENDPOINT = "/mcp"
# Extra Host names (comma-separated), for a unit file that keeps the proxy's
# real host name in a private environment file rather than on its command line.
ALLOW_HOST_ENV = "QUORUMGIT_MCP_ALLOW_HOSTS"
MAX_BODY_BYTES = 64 * 1024
REQUEST_TIMEOUT_SECONDS = 30
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


class HttpConfigError(mcp.McpError):
    """The listener's address or allow-lists are unacceptable."""


def parse_listen(value: str) -> tuple[str, int]:
    """``HOST:PORT`` (``[::1]:PORT`` for IPv6), restricted to loopback."""
    host, sep, port_text = value.rpartition(":")
    if not sep or not port_text.isdigit():
        raise HttpConfigError(f"--http expects HOST:PORT, got {value!r}.")
    port = int(port_text)
    if port > 65535:
        raise HttpConfigError(f"Port {port} is out of range.")
    host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if host == "localhost":
        host = "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise HttpConfigError(
            f"--http needs a loopback IP address such as 127.0.0.1, got {host!r}."
        ) from None
    if not address.is_loopback:
        raise HttpConfigError(
            f"Refusing to listen on {host}: the MCP server listens on loopback "
            "only. Put a TLS-terminating proxy in front of it for remote clients."
        )
    return host, port


def _host_names(host: str, port: int, extra: Iterable[str]) -> set[str]:
    names = {f"{host}:{port}", f"localhost:{port}", f"127.0.0.1:{port}",
             f"[::1]:{port}"}
    if ":" in host:
        names.add(f"[{host}]:{port}")
    for item in extra:
        item = item.strip().lower()
        if not item or any(c in item for c in "/ \t@"):
            raise HttpConfigError(f"Invalid --allow-host value {item!r}.")
        names.add(item)
    return {n.lower() for n in names}


def hosts_from_env(value: str | None) -> list[str]:
    """``QUORUMGIT_MCP_ALLOW_HOSTS``: comma-separated names, blanks ignored."""
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _origins(extra: Iterable[str]) -> set[str]:
    origins = set()
    for item in extra:
        item = item.strip().rstrip("/").lower()
        if not item.startswith(("http://", "https://")) or item.count("/") != 2:
            raise HttpConfigError(
                f"Invalid --allow-origin value {item!r}: expected scheme://host[:port]."
            )
        origins.add(item)
    return origins


class McpHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    # A second server must never silently share the port. On POSIX,
    # SO_REUSEADDR only lets a restart bind past old TIME_WAIT connections; a
    # live listener still refuses a second one. On Windows it would allow
    # sharing, so it stays off there. SO_REUSEPORT allows sharing: never set.
    allow_reuse_address = os.name == "posix"
    allow_reuse_port = False

    def __init__(self, cfg: Config, host: str, port: int, *,
                 allowed_hosts: Iterable[str] = (),
                 allowed_origins: Iterable[str] = ()) -> None:
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), _Handler)
        self.cfg = cfg
        actual_port = self.server_address[1]
        self.allowed_hosts = _host_names(host, actual_port, allowed_hosts)
        self.allowed_origins = _origins(allowed_origins)

    @property
    def port(self) -> int:
        return self.server_address[1]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "quorumgit-mcp"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_SECONDS

    @property
    def _srv(self) -> McpHttpServer:
        assert isinstance(self.server, McpHttpServer)
        return self.server

    # ------------------------------------------------------------ responses

    def _send(self, status: int, body: dict | None = None, *,
              headers: dict[str, str] | None = None) -> None:
        payload = b"" if body is None else json.dumps(
            body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        for name, value in {**_SECURITY_HEADERS, **(headers or {})}.items():
            self.send_header(name, value)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _refuse(self, status: HTTPStatus, message: str, *,
                headers: dict[str, str] | None = None) -> None:
        # Don't keep a connection whose request body may be unread.
        self.close_connection = True
        self._send(status, mcp._error(None, mcp.INVALID_REQUEST, message),
                   headers={"Connection": "close", **(headers or {})})

    def log_message(self, format: str, *args: Any) -> None:
        # One line per request: method, path, status. Never headers or bodies.
        sys.stderr.write(f"quorumgit mcp http: {self.address_string()} "
                         f"{format % args}\n")

    # -------------------------------------------------------------- methods

    def do_GET(self) -> None:
        self._not_allowed()

    def do_DELETE(self) -> None:
        self._not_allowed()

    def do_PUT(self) -> None:
        self._not_allowed()

    def do_OPTIONS(self) -> None:
        # No CORS: a browser preflight is refused.
        self._not_allowed()

    def _not_allowed(self) -> None:
        if not self._checked_target():
            return
        self._refuse(HTTPStatus.METHOD_NOT_ALLOWED,
                     "Only POST is supported; this server opens no event stream.",
                     headers={"Allow": "POST"})

    def do_POST(self) -> None:
        if not self._checked_target():
            return
        token = self._bearer()
        if token is None:
            return
        body = self._body()
        if body is None:
            return
        try:
            message = json.loads(body)
        except ValueError:
            self._send(HTTPStatus.BAD_REQUEST,
                       mcp._error(None, mcp.PARSE_ERROR, "Invalid JSON."))
            return
        if isinstance(message, list):
            self._send(HTTPStatus.BAD_REQUEST,
                       mcp._error(None, mcp.INVALID_REQUEST,
                                  "Batches are not supported."))
            return
        reply = mcp.Server(self._srv.cfg, token).handle(message)
        if reply is None:
            # A notification or a response: accepted, nothing to return.
            self._send(HTTPStatus.ACCEPTED)
            return
        error = reply.get("error")
        if error is not None and error.get("code") == mcp.UNAUTHORIZED:
            # Revoked between the header check and the call.
            self._send(HTTPStatus.UNAUTHORIZED, reply,
                       headers={"WWW-Authenticate": 'Bearer realm="quorumgit"'})
            return
        self._send(HTTPStatus.OK, reply)

    # --------------------------------------------------------------- checks

    def _checked_target(self) -> bool:
        """Path, Host and Origin. False (with a response sent) if refused."""
        path = self.path.split("?", 1)[0]
        if path != ENDPOINT:
            self._refuse(HTTPStatus.NOT_FOUND, f"Not found; the endpoint is {ENDPOINT}.")
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self._srv.allowed_hosts:
            self._refuse(HTTPStatus.MISDIRECTED_REQUEST,
                         "Host is not one this server answers to.")
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin.rstrip("/").lower() not in (
            self._srv.allowed_origins
        ):
            self._refuse(HTTPStatus.FORBIDDEN, "Origin not allowed.")
            return False
        version = self.headers.get("MCP-Protocol-Version")
        if version is not None and version not in mcp.SUPPORTED_PROTOCOL_VERSIONS:
            self._refuse(HTTPStatus.BAD_REQUEST,
                         f"Unsupported MCP-Protocol-Version {version!r}.")
            return False
        return True

    def _bearer(self) -> str | None:
        """The request's token if it names a live agent; else 401 and None."""
        header = self.headers.get("Authorization") or ""
        scheme, _, token = header.partition(" ")
        token = token.strip()
        challenge = {"WWW-Authenticate": 'Bearer realm="quorumgit"'}
        if scheme.lower() != "bearer" or not token:
            self._refuse(HTTPStatus.UNAUTHORIZED, "A bearer token is required.",
                         headers=challenge)
            return None
        try:
            with store.session(self._srv.cfg) as conn:
                mcp.resolve_token(conn, token)
        except (mcp.McpError, RegistryError):
            self._refuse(HTTPStatus.UNAUTHORIZED, "The token is unknown or revoked.",
                         headers=challenge)
            return None
        return token

    def _body(self) -> bytes | None:
        if self.headers.get("Transfer-Encoding"):
            self._refuse(HTTPStatus.LENGTH_REQUIRED,
                         "Chunked bodies are not supported; send Content-Length.")
            return None
        length_text = self.headers.get("Content-Length")
        if length_text is None or not length_text.strip().isdigit():
            self._refuse(HTTPStatus.LENGTH_REQUIRED, "Content-Length is required.")
            return None
        length = int(length_text)
        if length > MAX_BODY_BYTES:
            self._refuse(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                         f"Request body is larger than {MAX_BODY_BYTES} bytes.")
            return None
        content_type = (self.headers.get("Content-Type") or "").split(";")[0]
        if content_type.strip().lower() != "application/json":
            self._refuse(HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                         "Content-Type must be application/json.")
            return None
        accept = (self.headers.get("Accept") or "*/*").lower()
        if not any(a in accept for a in ("application/json", "*/*", "application/*")):
            self._refuse(HTTPStatus.NOT_ACCEPTABLE,
                         "This server answers with application/json.")
            return None
        return self.rfile.read(length)


def serve_http(cfg: Config, listen: str, *, allowed_hosts: Iterable[str] = (),
               allowed_origins: Iterable[str] = (),
               ready: threading.Event | None = None,
               server_box: list | None = None) -> int:
    """Serve until SIGTERM or Ctrl-C. Requests in progress finish first."""
    host, port = parse_listen(listen)
    store.verify_contract(cfg)  # fail loudly at start, not on the first request
    server = McpHttpServer(cfg, host, port, allowed_hosts=allowed_hosts,
                           allowed_origins=allowed_origins)
    if server_box is not None:
        server_box.append(server)
    shown = f"[{host}]" if ":" in host else host
    print(f"quorumgit mcp: serving rooms over HTTP at http://{shown}:{server.port}"
          f"{ENDPOINT} (each request authenticates with its own token)",
          file=sys.stderr, flush=True)

    def stop(signum: int, frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, stop)
    try:
        if ready is not None:
            ready.set()
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
    print("quorumgit mcp: HTTP server stopped", file=sys.stderr, flush=True)
    return 0
