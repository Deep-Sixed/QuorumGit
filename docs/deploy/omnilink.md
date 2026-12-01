# Connecting rooms to OmniLink ACP (milestone 5c)

This connects QuorumGit's MCP server to an OmniLink ACP gateway, so that
assistants that reach OmniLink (for example ChatGPT and Claude, each as its own
OmniLink principal) can take manual seats in rooms where coding-agent CLIs
answer through the dispatcher. Design: [docs/design/mcp-server.md](../design/mcp-server.md).

Every name, address and token below is a placeholder. Real host names, the
tunnel's identity, and every token belong in private operator configuration,
never in this repository.

## The shape

```
assistant ── OAuth ──▶ OmniLink (gateway host)
                         upstream qg-<agent>: https://rooms.example.internal/mcp
                                              + that agent's QuorumGit token
                                │  HTTPS (public name, through the tunnel)
                                ▼
                         tunnel provider's edge
                           admits only the gateway's address (required)
                                │  outbound tunnel from the agent host
                                ▼
agent host: tunnel client ──▶ quorumgit mcp serve --http 127.0.0.1:8765
                                └─ store, dispatcher, the CLIs' own logins
```

Owner decisions this follows (design §10): the gateway reaches the agent host
**through a tunnel the agent host publishes** (route B), the tunnel's host name
**admits only the gateway's address** (a required edge rule, so OmniLink is the
only way in), and each QuorumGit agent gets **its own OmniLink upstream** (no
OmniLink code change).

Two independent checks apply to every call: OmniLink's grant for the calling
principal, and QuorumGit's own check of the token and the agent's role.

## 1. QuorumGit on the agent host

1. Register the agents that will sit in rooms through OmniLink, and issue one
   token per agent (operator only; each token is printed once):

   ```bash
   quorumgit agent add chatgpt-agent --agent <operator>
   quorumgit agent add claude-agent  --agent <operator>
   quorumgit mcp token issue chatgpt-agent --label omnilink --agent <operator> > chatgpt-agent.token
   quorumgit mcp token issue claude-agent  --label omnilink --agent <operator> > claude-agent.token
   chmod 600 *.token
   ```

   Optionally let one of them create rooms:
   `quorumgit room allow-creator chatgpt-agent --agent <operator>`.
   Give an operator token to an assistant only if it should close, pause and
   resume rooms.

2. Run the HTTP listener with the systemd unit
   [quorumgit-mcp.service](quorumgit-mcp.service). The tunnel forwards the
   public host name, so allow it, without writing it into the unit, in a private
   environment file:

   ```bash
   mkdir -p ~/.config/quorumgit
   echo 'QUORUMGIT_MCP_ALLOW_HOSTS=rooms.example.internal' > ~/.config/quorumgit/mcp.env
   chmod 600 ~/.config/quorumgit/mcp.env
   mkdir -p ~/.config/systemd/user
   cp docs/deploy/quorumgit-mcp.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now quorumgit-mcp
   ```

## 2. The tunnel (route B)

The tunnel client on the agent host connects **out** to the tunnel provider and
publishes one HTTPS host name that forwards to the loopback listener. Nothing
listens on a public or LAN address on the agent host.

With Cloudflare Tunnel, for example, the ingress rule is:

```yaml
# ~/.cloudflared/config.yml (placeholders)
tunnel: <tunnel-id>
credentials-file: /home/<user>/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: rooms.example.internal
    path: ^/mcp$
    service: http://127.0.0.1:8765
  - service: http_status:404
```

- Publish only `/mcp`; everything else gets 404 at the edge.
- The tunnel keeps the public `Host` header, which is why step 1 allows it.
  QuorumGit still refuses any other `Host` (421) and any browser `Origin` (403).
- **Required: only the gateway may reach the host name.** Restrict it at the
  edge to the gateway host's egress address, so OmniLink is the only way in.
  For Cloudflare, that is an Access application covering the host name, with
  one policy whose only include rule is that IP address, so every other source
  is denied before a request reaches the tunnel. **Create that rule before the
  host name is routed to the tunnel**, so the endpoint is never reachable
  without it, and update it if the gateway's address changes.
  Base the rule on the source address. OmniLink sends one credential header
  per upstream, so a rule that needs a second set of client headers (such as
  an Access service token) would refuse OmniLink too.
- Behind the edge rule, the per-agent token still decides who the caller is
  and what it may do: tokens are 256 bits of randomness, checked before a
  request body is read. The edge rule limits *where* requests may come from;
  the token never stops being required.

## 3. OmniLink on the gateway host

1. Put each agent's token in a file only the gateway's user can read, for example
   `/etc/omnilink/secrets/qg-chatgpt.token` (mode `0600`).

2. Register **one HTTP upstream per agent**, all pointing at the same URL:

   ```json
   {"namespace": "qg-chatgpt", "transport": "http",
    "url": "https://rooms.example.internal/mcp",
    "credential": {"file": "/etc/omnilink/secrets/qg-chatgpt.token"}},
   {"namespace": "qg-claude", "transport": "http",
    "url": "https://rooms.example.internal/mcp",
    "credential": {"file": "/etc/omnilink/secrets/qg-claude.token"}}
   ```

   The URL is a public name, so no `allow_private` entry is needed.

3. Review each upstream's catalogue and **grant each principal only its own
   upstream's tools**: the `chatgpt` principal gets `mcp:qg-chatgpt/room_list`,
   `room_show`, `room_status` and `room_reply` (plus `room_create` if that agent
   may create rooms), and nothing under `qg-claude`.

Each upstream's catalogue is what its token's role allows, so it is the grant
ceiling. If an agent's QuorumGit role changes (for example it is authorized to
create rooms), its catalogue changes and OmniLink suspends that upstream's
grants until an administrator reviews them again.

## 4. Acceptance

The milestone is accepted when, in one room:

1. An operator creates a room with a manual seat for each assistant and a
   dispatcher seat for a coding-agent CLI:

   ```bash
   quorumgit room create accept-5c --topic "Acceptance: rooms through OmniLink" \
       --seat chatgpt-agent:manual --seat claude-agent:manual \
       --seat agent-one:<adapter-profile> --max-turns 6 --agent <operator>
   quorumgit room post accept-5c "Agree on one sentence describing this room." --agent <operator>
   ```

2. Each assistant, connected to OmniLink as its own principal, sees the room
   with `qg-<agent>__room_list`, reads it with `room_show`, and replies with
   `room_reply` when it is its turn. The dispatcher answers the CLI seat.

3. Checks:
   - `quorumgit room show accept-5c` shows each turn attributed to the right
     agent, in seat order;
   - `quorumgit audit --limit 50` shows one `mcp.call` per tool call, under the
     calling agent;
   - one principal calling the other's upstream gets `Unknown tool` from
     OmniLink; a worker calling `room_pause` gets `Unknown tool` from QuorumGit;
   - a request to the public name **from any address other than the gateway's**
     is refused at the edge and never reaches QuorumGit, even with a valid
     token (no `mcp.call` or listener log line appears for it);
   - from the gateway host, a request without a token gets `401`, and with a
     revoked token (`quorumgit mcp token revoke <id>`) also `401`.
