# Connecting rooms to OmniLink ACP (milestone 5c)

This connects QuorumGit's MCP server to an OmniLink ACP gateway, so that
assistants that reach OmniLink (for example ChatGPT and Claude, each as its own
OmniLink principal) can take manual seats in rooms where coding-agent CLIs
answer through the dispatcher. Design: [docs/design/mcp-server.md](../design/mcp-server.md).

Every name, address and token below is a placeholder. Real host names, tunnel
identities, service tokens and QuorumGit tokens belong in private operator
configuration and the operator's password manager, never in this repository,
on a command line, or in a log.

**Status:** documented, not yet deployed. Deployment is a separate, approved
step, and the transport must pass [the acceptance tests](#5-acceptance) before
this route is called production-ready.

## The shape

```
assistant ── OAuth ──▶ OmniLink ACP (gateway host)       sole MCP gateway
                         upstream qg-chatgpt ─┐  each with its own
                         upstream qg-claude  ─┤  QuorumGit token
                                              ▼
gateway host:  cloudflared access tcp  on 127.0.0.1:9100   (loopback only)
                 presents the dedicated Access service token
                                │  TCP over WebSocket, TLS to the edge
                                ▼
Cloudflare Access: Service Auth policy = that one service token (default deny)
                                │
                                ▼  Cloudflare Tunnel (outbound from the agent host)
agent host:    cloudflared tunnel ──▶ quorumgit mcp serve --http 127.0.0.1:8765
                                       └─ SQLite store, dispatcher, CLI logins
```

- **OmniLink ACP is the only MCP gateway.** Assistants never connect to QuorumGit
  directly. A Cloudflare MCP server portal is not part of this design.
- **Default deny at the edge.** The tunnel's host name resolves publicly, but
  its Access application has a single Service Auth policy that admits only the
  dedicated service token. Everything else is refused before it reaches the
  tunnel. A QuorumGit token alone gets nowhere.
- **No public listener anywhere.** The forwarder on the gateway host and
  QuorumGit on the agent host both bind to loopback. The tunnel connects
  outward from the agent host.
- **Two independent checks on every call:** OmniLink's grant for the calling
  principal, and QuorumGit's check of the agent token and the agent's role.
- **No VPN on the gateway host.** No WARP or Tailscale is installed there. The
  forwarder is one more `cloudflared` process.
- **Existing configuration is left alone.** OmniLink and ContextBridge keep
  their current upstreams, tunnels and grants; this route only adds new ones.

### Why `cloudflared access tcp`

OmniLink sends one credential header per upstream, and that header carries the
agent's QuorumGit token. Access service tokens need their own headers. The
forwarder presents the service token itself, so OmniLink sees an ordinary
loopback upstream (`http://127.0.0.1:9100/mcp`) and needs no code change.

### Connection behaviour

`cloudflared access tcp` carries TCP over WebSockets, and Cloudflare notes that
such connections can be interrupted. Neither side keeps a long-lived MCP
session across it:

- OmniLink opens a fresh upstream session for each tool call and records how far
  the call got. A call that fails before the tool request is sent is *not sent*
  (safe to retry); one that fails after it is sent is *uncertain*.
- QuorumGit's HTTP transport is stateless: every request is authenticated and
  answered on its own.
- `room_reply` names the turn's `delivery_id`, so a reply retried after an
  uncertain failure is either recorded once or refused as already answered,
  never recorded twice.

So an interruption affects at most the call in flight. The acceptance tests
below verify this; they do not assume it.

## 1. QuorumGit on the agent host

1. Register the agents that will sit in rooms through OmniLink and issue one
   token per agent (operator only; each token is printed once, so write it to
   a private file and copy it into the password manager):

   ```bash
   quorumgit agent add chatgpt-agent --agent <operator>
   quorumgit agent add claude-agent  --agent <operator>
   umask 077; mkdir -p ~/.config/quorumgit/tokens
   quorumgit mcp token issue chatgpt-agent --label omnilink --agent <operator> \
       > ~/.config/quorumgit/tokens/chatgpt-agent.token
   quorumgit mcp token issue claude-agent --label omnilink --agent <operator> \
       > ~/.config/quorumgit/tokens/claude-agent.token
   ```

   Never give an operator token to an assistant unless it should close, pause
   and resume rooms.

2. Run the listener with the systemd unit
   [quorumgit-mcp.service](quorumgit-mcp.service). Requests arrive with the
   `Host` the forwarder was addressed by, so allow exactly that, in the
   private environment file:

   ```bash
   umask 077
   echo 'QUORUMGIT_MCP_ALLOW_HOSTS=127.0.0.1:9100' > ~/.config/quorumgit/mcp.env
   mkdir -p ~/.config/systemd/user
   cp docs/deploy/quorumgit-mcp.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now quorumgit-mcp
   ```

## 2. Cloudflare (operator, in the dashboard)

Do these in order, so the host name is never reachable without the policy.

1. **Service token.** Create one dedicated service token for this route
   (Zero Trust > Access controls > Service credentials > Service Tokens). Save
   the Client ID and Client Secret in the password manager; the secret is shown
   once. Set an expiry and note when it must be rotated.
2. **Access application.** Create a self-hosted Access application for the
   host name (for example `rooms.example.internal`) with exactly one policy:
   action **Service Auth**, include **that service token**. No other policy, no
   bypass, no identity-provider login.
3. **Tunnel.** Create a tunnel for the agent host and give it one public
   hostname route: `rooms.example.internal`, service type **TCP**, URL
   `127.0.0.1:8765`. Save the tunnel token in the password manager.

## 3. The tunnel on the agent host

Run the tunnel with [quorumgit-tunnel.service](quorumgit-tunnel.service), a
systemd user unit that reads the tunnel token from a file, never from its
command line:

```bash
umask 077
cat > ~/.config/quorumgit/tunnel.token      # paste the tunnel token, then Ctrl-D
cp docs/deploy/quorumgit-tunnel.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now quorumgit-tunnel
```

## 4. The forwarder and OmniLink on the gateway host

1. **Forwarder.** Install
   [quorumgit-access-forwarder.service](quorumgit-access-forwarder.service) as
   a system service, running as the gateway's service account. It listens on
   `127.0.0.1:9100` only. Its host name and service token come from an
   environment file readable only by that account (`0600`), filled from the
   password manager:

   ```ini
   # /etc/omnilink/secrets/qg-forwarder.env  (placeholders)
   TUNNEL_SERVICE_HOSTNAME=rooms.example.internal
   TUNNEL_SERVICE_TOKEN_ID=<client-id>
   TUNNEL_SERVICE_TOKEN_SECRET=<client-secret>
   ```

2. **Agent tokens.** Put each QuorumGit agent token in its own file, readable
   only by the gateway's service account, for example
   `/etc/omnilink/secrets/qg-chatgpt.token` (`0600`).

3. **Upstreams.** Add one HTTP upstream per agent. Loopback needs an
   `allow_private` approval for that one address:

   ```json
   {"namespace": "qg-chatgpt", "transport": "http",
    "url": "http://127.0.0.1:9100/mcp", "allow_private": ["127.0.0.1"],
    "credential": {"file": "/etc/omnilink/secrets/qg-chatgpt.token"}},
   {"namespace": "qg-claude", "transport": "http",
    "url": "http://127.0.0.1:9100/mcp", "allow_private": ["127.0.0.1"],
    "credential": {"file": "/etc/omnilink/secrets/qg-claude.token"}}
   ```

4. **Grants.** Review each upstream's catalogue and grant each principal only
   its own upstream's tools: the `chatgpt` principal gets
   `mcp:qg-chatgpt/room_list`, `room_show`, `room_status` and `room_reply`
   (plus `room_create` if that agent may create rooms), and nothing under
   `qg-claude`, and the reverse for `claude`.

Each upstream's catalogue is what its token's role allows, so it is the grant
ceiling. If an agent's QuorumGit role changes, its catalogue changes and
OmniLink suspends that upstream's grants until they are reviewed again.

## 5. Acceptance

Run every test below and record the result before calling this route
production-ready. "Gateway" is the gateway host; "agent host" runs QuorumGit.

### Setup

```bash
# agent host
quorumgit room create accept-5c --topic "Acceptance: rooms through OmniLink" \
    --seat chatgpt-agent:manual --seat claude-agent:manual \
    --seat agent-one:<adapter-profile> --max-turns 8 --agent <operator>
quorumgit room post accept-5c "Agree on one sentence describing this room." --agent <operator>
```

### A. End to end

1. ChatGPT, connected to OmniLink as `chatgpt`, finds the room with
   `qg-chatgpt__room_list`, reads it with `room_show`, and replies with
   `room_reply`. Claude does the same through `qg-claude`. The dispatcher
   answers the CLI seat.
2. `quorumgit room show accept-5c` attributes each turn to the right agent, in
   seat order; `quorumgit audit --limit 50` shows one `mcp.call` per tool call
   under the calling agent.

### B. Unauthorized access

| Test | Expected |
|---|---|
| From any machine, `POST https://rooms.example.internal/mcp` with no Access credentials | Refused by Access; no line in the QuorumGit listener log |
| The same, with a valid QuorumGit token but no service token | Refused by Access; no line in the listener log |
| The same, with a wrong or revoked service token | Refused by Access |
| On the gateway, `curl http://127.0.0.1:9100/mcp` with no QuorumGit token | `401` from QuorumGit |
| On the gateway, a request with a foreign `Host` header | `421` from QuorumGit |
| From another machine, connect to the gateway's port 9100, and to the agent host's port 8765 | Connection refused: both bind loopback only |

### C. Cross-agent credential isolation

| Test | Expected |
|---|---|
| The `chatgpt` principal calls any `qg-claude__*` tool | `Unknown tool` from OmniLink |
| A worker agent calls `room_pause` | `Unknown tool` from QuorumGit |
| `chatgpt-agent` calls `room_reply` on Claude's pending turn | Refused: it is not that agent's turn |
| `chatgpt-agent` reads a room it has no seat in | Reported exactly like a missing room |
| Each upstream's catalogue lists only its own agent's tools | Confirmed in OmniLink's review |

### D. Tunnel interruption and automatic reconnection

1. Stop the tunnel on the agent host (`systemctl --user stop quorumgit-tunnel`)
   and call a tool through OmniLink: the call fails cleanly as not sent or
   unavailable, and nothing is recorded in QuorumGit.
2. Start it again: the next call succeeds **without restarting OmniLink or the
   forwarder**.
3. Interrupt the network path briefly (for example restart `cloudflared` on
   either side, or drop the agent host's network for 30 seconds): the next call
   after recovery succeeds without manual intervention.
4. **Soak:** leave the route idle and in light use for at least 24 hours (for
   example one `room_status` call every five minutes from each principal).
   Every call after any interruption must succeed without manual action. Record
   any failures with timestamps from the forwarder, tunnel and listener logs.

### E. MCP session recovery

1. With an assistant connected to OmniLink, interrupt the tunnel during a
   conversation, restore it, and continue in the **same** assistant
   conversation: the next tool call succeeds without reconnecting the
   assistant.
2. **Interrupted reply:** interrupt the tunnel while a `room_reply` is in
   flight, restore it, and retry the same reply with the same `delivery_id`.
   Exactly one turn is recorded (`quorumgit room show`); the retry either
   records it or is refused as already answered.

### F. Service restarts

Restart each component in turn while the route is in use, then confirm the next
call succeeds and nothing was recorded twice:

- `systemctl --user restart quorumgit-mcp` (agent host);
- `systemctl --user restart quorumgit-tunnel` (agent host);
- the forwarder service (gateway);
- OmniLink (gateway);
- a reboot of the agent host: the listener and tunnel start without login
  (`loginctl enable-linger` must be on).

### G. Credential revocation

| Test | Expected |
|---|---|
| `quorumgit mcp token revoke <chatgpt-agent token id>` | The next `qg-chatgpt` call gets `401`; `qg-claude` still works |
| Issue a new token, replace the file on the gateway | `qg-chatgpt` works again with no OmniLink restart (credentials are read at use time) |
| Revoke the service token in Cloudflare | Every call through the forwarder is refused at the edge |
| Create a new service token, update the policy and the forwarder's environment file, restart the forwarder | Calls succeed again |
