"""Streamable HTTP transport for the MCP server (milestone 5b).

A real listener on a loopback port and real HTTP requests (http.client, so
every header is under the test's control). No mocks.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading

import pytest

from quorumgit import audit, mcp, mcp_http, registry, rooms, store
from quorumgit.config import Config

OPERATOR = "http-operator"
GO = "STATUS: CONTINUE"


@pytest.fixture()
def env(tmp_path):
    cfg = Config(data_dir=tmp_path / "data", agent=None)
    store.migrate(cfg)
    conn = store.connect(cfg)
    registry.add_agent(conn, OPERATOR)
    registry.set_agent_role(conn, OPERATOR, "operator", actor=None)
    for name in ("alpha", "beta"):
        registry.add_agent(conn, name)
    rooms.create_room(conn, "r1", "Pick a storage engine", owner=OPERATOR,
                      seats=[("alpha", "manual"), ("beta", "manual")])
    rooms.post(conn, "r1", "SQLite or PostgreSQL?", author=OPERATOR)
    conn.commit()
    yield cfg, conn
    conn.close()
    store.destroy(cfg)


@pytest.fixture()
def server(env):
    cfg, _ = env
    srv = mcp_http.McpHttpServer(cfg, "127.0.0.1", 0,
                                 allowed_hosts=["agent.example.internal"],
                                 allowed_origins=["https://ui.example.internal"])
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1},
                              daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def _token(conn, agent: str) -> str:
    token = mcp.issue_token(conn, agent, actor=OPERATOR)
    conn.commit()
    return token


def _request(srv, method: str = "POST", path: str = "/mcp", *, body=None,
             token: str | None = None, headers: dict | None = None,
             raw: bytes | None = None) -> tuple[int, dict, dict | None]:
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    try:
        payload = raw if raw is not None else (
            None if body is None else json.dumps(body).encode())
        sent = {"Content-Type": "application/json",
                "Accept": "application/json, text/event-stream"}
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        sent.update(headers or {})
        sent = {k: v for k, v in sent.items() if v is not None}
        conn.request(method, path, body=payload, headers=sent)
        resp = conn.getresponse()
        data = resp.read()
        parsed = json.loads(data) if data else None
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, parsed
    finally:
        conn.close()


def _rpc(srv, token: str, method: str, params: dict | None = None, *, msg_id=1):
    return _request(srv, token=token, body={"jsonrpc": "2.0", "id": msg_id,
                                           "method": method, "params": params or {}})


def _call(srv, token: str, tool: str, **arguments):
    status, _, reply = _rpc(srv, token, "tools/call",
                            {"name": tool, "arguments": arguments})
    assert status == 200, reply
    assert reply is not None
    return reply


# -------------------------------------------------------------- listening


@pytest.mark.parametrize("listen", ["127.0.0.1:8765", "localhost:8765", "[::1]:8765"])
def test_loopback_addresses_are_accepted(listen):
    host, port = mcp_http.parse_listen(listen)
    assert port == 8765 and host in ("127.0.0.1", "::1")


@pytest.mark.parametrize("listen", ["0.0.0.0:8765", "192.168.1.10:8765", "[::]:8765",
                                    "10.0.0.5:80", "example.com:443"])
def test_non_loopback_addresses_are_refused(listen):
    with pytest.raises(mcp_http.HttpConfigError):
        mcp_http.parse_listen(listen)


@pytest.mark.parametrize("listen", ["8765", "127.0.0.1", "127.0.0.1:port",
                                    "127.0.0.1:70000"])
def test_malformed_listen_addresses_are_refused(listen):
    with pytest.raises(mcp_http.HttpConfigError):
        mcp_http.parse_listen(listen)


# --------------------------------------------------------------- protocol


def test_initialize_list_and_call_over_http(env, server):
    _, conn = env
    token = _token(conn, "alpha")
    status, headers, reply = _rpc(server, token, "initialize",
                                  {"protocolVersion": "2025-06-18"})
    assert status == 200 and headers["content-type"] == "application/json"
    assert headers["cache-control"] == "no-store"
    assert reply is not None
    assert reply["result"]["protocolVersion"] == "2025-06-18"
    status, _, listed = _rpc(server, token, "tools/list", msg_id=2)
    assert status == 200 and listed is not None
    assert {t["name"] for t in listed["result"]["tools"]} == set(mcp.WORKER_TOOLS)
    delivery = _call(server, token, "room_list")["result"]["structuredContent"][
        "rooms"][0]["pending_delivery_id"]
    done = _call(server, token, "room_reply", room="r1", delivery_id=delivery,
                 text=f"SQLite.\n{GO}")
    assert done["result"]["structuredContent"]["turn"] == 1


def test_a_notification_gets_202_and_no_body(env, server):
    _, conn = env
    status, _, reply = _request(server, token=_token(conn, "alpha"),
                                body={"jsonrpc": "2.0",
                                      "method": "notifications/initialized"})
    assert status == 202 and reply is None


def test_one_listener_serves_each_agent_as_itself(env, server):
    _, conn = env
    alpha, operator = _token(conn, "alpha"), _token(conn, OPERATOR)
    assert "room_pause" not in {
        t["name"] for t in _rpc(server, alpha, "tools/list")[2]["result"]["tools"]}  # type: ignore[index]
    assert "room_pause" in {
        t["name"] for t in _rpc(server, operator, "tools/list")[2]["result"]["tools"]}  # type: ignore[index]
    refused = _call(server, alpha, "room_pause", room="r1")
    assert refused["error"]["message"] == "Unknown tool: room_pause"
    paused = _call(server, operator, "room_pause", room="r1")
    assert paused["result"]["structuredContent"] == {"room": "r1", "paused": True}
    calls = [(e["agent"], e["detail"]["tool"])
             for e in audit.events(conn, limit=20) if e["event_type"] == "mcp.call"]
    assert (OPERATOR, "room_pause") in calls


def test_invalid_json_and_batches_are_400(env, server):
    _, conn = env
    token = _token(conn, "alpha")
    status, _, reply = _request(server, token=token, raw=b"{not json")
    assert status == 400 and reply is not None
    assert reply["error"]["code"] == mcp.PARSE_ERROR
    status, _, reply = _request(server, token=token, body=[{"jsonrpc": "2.0",
                                                           "id": 1, "method": "ping"}])
    assert status == 400 and reply is not None
    assert "Batches" in reply["error"]["message"]


# --------------------------------------------------------- authentication


def test_missing_malformed_unknown_and_revoked_tokens_get_401(env, server):
    _, conn = env
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "},
                    {"Authorization": "Bearer qgm_not-a-token"}):
        status, got, _ = _request(server, body=ping, headers=headers)
        assert status == 401, headers
        assert got["www-authenticate"].startswith("Bearer")
    token = _token(conn, "alpha")
    assert _request(server, body=ping, token=token)[0] == 200
    mcp.revoke_token(conn, mcp.list_tokens(conn)[-1]["id"], actor=OPERATOR)
    conn.commit()
    assert _request(server, body=ping, token=token)[0] == 401


def test_the_token_is_checked_before_the_body_is_read(env, server):
    """An unauthenticated client cannot make the server read a body at all.

    The request announces a large body but sends none. A server that read the
    body before checking the token would wait for it and the read below would
    time out; this one answers 401 from the headers alone.
    """
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as sock:
        sock.sendall(
            b"POST /mcp HTTP/1.1\r\n"
            + f"Host: 127.0.0.1:{server.port}\r\n".encode()
            + b"Content-Type: application/json\r\n"
            + f"Content-Length: {mcp_http.MAX_BODY_BYTES * 4}\r\n\r\n".encode()
        )
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == 401
        assert response.getheader("Connection") == "close"


def test_the_token_never_appears_in_responses(env, server):
    _, conn = env
    token = _token(conn, "alpha")
    for tool, args in (("room_list", {}), ("room_show", {"room": "r1"}),
                       ("room_status", {"room": "nope"})):
        assert token not in json.dumps(_call(server, token, tool, **args))


# ------------------------------------------------- DNS rebinding and CORS


def test_host_header_must_name_the_listener_or_an_allowed_name(env, server):
    _, conn = env
    token = _token(conn, "alpha")
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for host in (f"127.0.0.1:{server.port}", f"localhost:{server.port}",
                 "agent.example.internal"):
        assert _request(server, body=ping, token=token,
                        headers={"Host": host})[0] == 200, host
    for host in ("evil.example", f"evil.example:{server.port}", "127.0.0.1:1"):
        assert _request(server, body=ping, token=token,
                        headers={"Host": host})[0] == 421, host


def test_browser_origins_are_refused_unless_allowed(env, server):
    _, conn = env
    token = _token(conn, "alpha")
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    status, headers, _ = _request(server, body=ping, token=token,
                                  headers={"Origin": "https://evil.example"})
    assert status == 403
    assert "access-control-allow-origin" not in headers
    assert _request(server, body=ping, token=token,
                    headers={"Origin": "https://ui.example.internal"})[0] == 200
    # No CORS: a preflight is refused.
    assert _request(server, "OPTIONS", headers={
        "Origin": "https://ui.example.internal"})[0] == 405


# ------------------------------------------------------- request shape


def test_only_post_to_the_endpoint_is_served(env, server):
    _, conn = env
    token = _token(conn, "alpha")
    for method in ("GET", "DELETE", "PUT"):
        status, headers, _ = _request(server, method, token=token)
        assert status == 405 and headers["allow"] == "POST", method
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert _request(server, path="/other", body=ping, token=token)[0] == 404


def test_size_type_and_length_limits(env, server):
    _, conn = env
    token = _token(conn, "alpha")
    # Announce an oversized body without sending it: the server refuses from
    # the headers, without reading (or waiting for) the body.
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as sock:
        sock.sendall(
            b"POST /mcp HTTP/1.1\r\n"
            + f"Host: 127.0.0.1:{server.port}\r\n".encode()
            + f"Authorization: Bearer {token}\r\n".encode()
            + b"Content-Type: application/json\r\n"
            + f"Content-Length: {mcp_http.MAX_BODY_BYTES + 1}\r\n\r\n".encode()
        )
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == 413
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert _request(server, token=token, body=ping,
                    headers={"Content-Type": "text/plain"})[0] == 415
    assert _request(server, token=token, body=ping,
                    headers={"Accept": "text/html"})[0] == 406
    # http.client sends a chunked body when given an iterable without a length.
    conn_ = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    conn_.request("POST", "/mcp", body=iter([json.dumps(ping).encode()]),
                  headers={"Authorization": f"Bearer {token}",
                           "Content-Type": "application/json"},
                  encode_chunked=True)
    assert conn_.getresponse().status == 411
    conn_.close()


def test_an_unsupported_protocol_version_header_is_400(env, server):
    _, conn = env
    token = _token(conn, "alpha")
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert _request(server, token=token, body=ping,
                    headers={"MCP-Protocol-Version": "1999-01-01"})[0] == 400
    assert _request(server, token=token, body=ping,
                    headers={"MCP-Protocol-Version": "2025-06-18"})[0] == 200


def test_concurrent_replies_record_exactly_one_turn(env, server):
    """Several clients racing to answer the same turn: one wins, none duplicate."""
    _, conn = env
    token = _token(conn, "alpha")
    delivery = _call(server, token, "room_list")["result"]["structuredContent"][
        "rooms"][0]["pending_delivery_id"]
    results: list[bool] = []

    def reply(i: int) -> None:
        got = _call(server, token, "room_reply", room="r1", delivery_id=delivery,
                    text=f"attempt {i}\n{GO}")
        results.append(not got["result"]["isError"])

    threads = [threading.Thread(target=reply, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert results.count(True) == 1 and len(results) == 8
    turns = conn.execute(
        "SELECT count(*) FROM room_messages WHERE turn IS NOT NULL").fetchone()[0]
    assert turns == 1


# ------------------------------------------------------- the real command


def _cli_env(cfg: Config) -> dict:
    env = {**os.environ, "QUORUMGIT_DATA_DIR": str(cfg.data_dir)}
    env.pop("QUORUMGIT_AGENT", None)
    env.pop(mcp.TOKEN_ENV, None)
    return env


def test_cli_refuses_a_non_loopback_address(env):
    cfg, _ = env
    ran = subprocess.run([sys.executable, "-m", "quorumgit", "mcp", "serve",
                          "--http", "0.0.0.0:8765"], capture_output=True, text=True,
                         env=_cli_env(cfg), timeout=60, check=False)
    assert ran.returncode == 1 and "loopback only" in ran.stderr


@pytest.mark.skipif(os.name != "posix", reason="SIGTERM delivery is POSIX-only")
def test_cli_serves_http_and_stops_cleanly_on_sigterm(env):
    cfg, conn = env
    token = _token(conn, "alpha")
    proc = subprocess.Popen([sys.executable, "-m", "quorumgit", "mcp", "serve",
                             "--http", "127.0.0.1:0"], stderr=subprocess.PIPE,
                            text=True, env=_cli_env(cfg))
    try:
        assert proc.stderr is not None
        line = proc.stderr.readline()
        match = re.search(r"http://127\.0\.0\.1:(\d+)/mcp", line)
        assert match, line
        port = int(match.group(1))
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        client.request("POST", "/mcp", body=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        resp = client.getresponse()
        assert resp.status == 200
        assert len(json.loads(resp.read())["result"]["tools"]) == 4
        client.close()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
        assert "HTTP server stopped" in proc.stderr.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_allowed_hosts_from_the_environment_are_parsed():
    assert mcp_http.hosts_from_env(None) == []
    assert mcp_http.hosts_from_env(" , ") == []
    assert mcp_http.hosts_from_env("a.example.internal, b.example.internal:8443") == [
        "a.example.internal", "b.example.internal:8443"]


def test_cli_accepts_a_proxy_host_named_in_the_environment(env):
    """The unit file keeps the proxy's host name in a private environment file."""
    cfg, conn = env
    token = _token(conn, "alpha")
    proc = subprocess.Popen(
        [sys.executable, "-m", "quorumgit", "mcp", "serve", "--http", "127.0.0.1:0"],
        stderr=subprocess.PIPE, text=True,
        env={**_cli_env(cfg), mcp_http.ALLOW_HOST_ENV: "rooms.example.internal"})
    try:
        assert proc.stderr is not None
        match = re.search(r"http://127\.0\.0\.1:(\d+)/mcp", proc.stderr.readline())
        assert match
        port = int(match.group(1))
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        statuses = []
        for host in ("rooms.example.internal", "other.example.internal"):
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            client.request("POST", "/mcp", body=ping, headers={
                "Host": host, "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"})
            statuses.append(client.getresponse().status)
            client.close()
        assert statuses == [200, 421]
    finally:
        proc.terminate()
        proc.wait(timeout=15)


# ------------------------------------------------------------------ restarts


def test_a_second_live_server_cannot_share_the_port(env, server):
    cfg, _ = env
    with pytest.raises(OSError):
        mcp_http.McpHttpServer(cfg, "127.0.0.1", server.port)


@pytest.mark.skipif(os.name != "posix", reason="POSIX TIME_WAIT semantics")
def test_a_restart_binds_past_time_wait_connections(env):
    cfg, _ = env
    first = mcp_http.McpHttpServer(cfg, "127.0.0.1", 0)
    port = first.port
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    accepted, _addr = first.socket.accept()
    accepted.close()  # the server closes first, so its side holds TIME_WAIT
    assert client.recv(1) == b""
    client.close()
    first.server_close()
    second = mcp_http.McpHttpServer(cfg, "127.0.0.1", port)
    second.server_close()
