# Serving rooms over Streamable HTTP

`quorumgit mcp serve --http 127.0.0.1:<port>` serves the same eight room tools
as the stdio server (`quorumgit mcp serve`) to MCP clients that connect over
HTTP, such as a gateway that registers QuorumGit as an upstream. Design:
[docs/design/mcp-server.md](../design/mcp-server.md).

All names below (`agent-host.example.internal` and so on) are placeholders.
Keep your real host names, addresses and tokens in your own configuration,
never in this repository.

## How it behaves

- **One endpoint**, `POST /mcp`, one JSON-RPC message per request, answered
  with `application/json`. The server opens no event stream, so `GET` and
  `DELETE` get `405`. A notification gets `202` with no body.
- **Stateless and per-request identity.** Every request carries
  `Authorization: Bearer <token>`, and the request acts as the agent that token
  was issued to. One listener therefore serves any number of agents, and
  `quorumgit mcp token revoke` takes effect on the next request.
- **Loopback only.** `--http` accepts a loopback address (`127.0.0.1`,
  `localhost`, `[::1]`) and refuses anything else.

Requests are checked in this order, and the first failure answers:

| Check | Refusal |
|---|---|
| The path is `/mcp` | `404` |
| `Host` names the listener, or a name allowed with `--allow-host` | `421` |
| No `Origin` header, or one allowed with `--allow-origin` | `403` |
| `MCP-Protocol-Version`, if sent, is supported | `400` |
| The method is `POST` | `405` |
| A bearer token for a live agent (checked before the body is read) | `401` |
| `Content-Length` given (no chunked bodies) and at most 64 KiB | `411` / `413` |
| `Content-Type: application/json`, and `Accept` allows JSON | `415` / `406` |
| The body is one JSON-RPC message (not a batch) | `400` |

Tool errors and authorization refusals inside a valid request are ordinary
JSON-RPC responses (`200`), exactly as over stdio. Every tool call is audited
as `mcp.call`.

## Setting it up

1. **Issue a token per agent** (operator only; each token is printed once):

   ```bash
   quorumgit mcp token issue alpha --label gateway --agent <operator>
   ```

   Store each token where its client keeps secrets. Never in a repository, a
   profile, or a command line that is logged.

2. **Run the listener** with the systemd user unit
   [quorumgit-mcp.service](quorumgit-mcp.service):

   ```bash
   cp docs/deploy/quorumgit-mcp.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now quorumgit-mcp
   journalctl --user -u quorumgit-mcp -f
   ```

   The log has one line per request (client, method, path, status), never
   headers, tokens or bodies.

3. **Put TLS in front of it** for any client that is not on the same machine.
   A TLS-terminating proxy on the agent host forwards to `127.0.0.1:8765`. If
   it forwards the public `Host` header unchanged, allow that name:

   ```
   quorumgit mcp serve --http 127.0.0.1:8765 --allow-host agent-host.example.internal
   ```

   With the systemd unit, put the name in a private environment file instead
   of the command line: `QUORUMGIT_MCP_ALLOW_HOSTS=<name>[,<name>...]` in
   `~/.config/quorumgit/mcp.env` (mode `0600`).

   The route from the client to the listener (a private network, a tunnel, or
   an outbound connector) is the operator's choice, and QuorumGit depends on no
   particular provider; see §6 of the design. The approved OmniLink route, an
   access-authenticated tunnel reached through a loopback-only forwarder on the
   gateway host, is in [omnilink.md](omnilink.md).

4. **Register the client.** For a gateway, register one upstream per agent,
   each with that agent's token as its credential, and grant each gateway
   principal only its own upstream. QuorumGit checks the token and the agent's
   role on every call, independently of the gateway's own grants.

## Checking it

```bash
curl -s https://agent-host.example.internal/mcp \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

A worker token lists four tools (`room_list`, `room_show`, `room_status`,
`room_reply`); a token for an authorized room creator adds `room_create`; an
operator's adds `room_close`, `room_pause` and `room_resume`.
