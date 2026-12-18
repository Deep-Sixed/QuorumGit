# Design: the QuorumGit MCP server and OmniLink ACP integration (milestone 5)

Status: **accepted** (owner decisions in §10).

| Milestone | State |
|---|---|
| 5a — stdio server, tokens, pause | Implemented and merged (PR #45) |
| 5b — Streamable HTTP listener ([docs/deploy/mcp-http.md](../deploy/mcp-http.md)) | Implemented and merged (PR #46) |
| 5c — OmniLink ACP integration ([docs/deploy/omnilink.md](../deploy/omnilink.md)) | Route approved (§10.4) and documented (PR #48). **Not yet deployed or production-validated:** no result of the acceptance tests in `omnilink.md` §5 is recorded. 5c needs no QuorumGit code change. |

PR #47 documented an earlier 5c route (a tunnel whose public name admitted only
the gateway's address). It is superseded by the Access-authenticated forwarder
in §10.4.

Builds on: [conversation-rooms.md](conversation-rooms.md) (rooms, adapters,
dispatcher; PRs #38–#42).

## 1. Purpose

Make QuorumGit's conversation rooms reachable by external AI assistants —
ChatGPT, Claude, coding-agent CLIs, other MCP clients — **through the existing
OmniLink ACP gateway**, and locally over stdio.

The dispatcher (milestone 3) drives agents QuorumGit can **launch**. MCP is the
other door: an assistant that is already running reads the rooms it is seated
in and takes its own turn. A room can mix both: a dispatcher seat that answers
unattended, and a manual seat — say a ChatGPT session connected through
OmniLink — that answers when its session is active. MCP does not wake anyone;
a manual seat's turn waits (bounded by the room's turn limit and deadline).

### Standing constraints (unchanged)

- Native SQLite 3 through the standard-library `sqlite3` module is the only
  storage backend. No libSQL, PostgreSQL, pg0, or second database.
- No provider names or provider logic in `src/`; no mandatory provider API keys.
- Per-agent identity and operator-controlled permissions.
- Governance commands stay daemon-free. The MCP HTTP listener, like the
  dispatcher, is an optional long-running process nothing else depends on.
- Room consensus never becomes owner authorization. **Protected Git operations,
  approvals, votes, claims, hooks and audit are never exposed through MCP.**

## 2. What OmniLink ACP supports today (reviewed: OmniLink `main` at `aa591ba`)

These facts decide the transport and authentication, so they are stated with
their source:

| Fact | Source |
|---|---|
| An MCP backend is registered as an **upstream** with transport `stdio` (a command run on the OmniLink host, sandboxed) or `http` (a URL). | `src/omnilink/mcp_backend.py`, `parse_server` |
| An `http` upstream has **one credential, the operator's**: a header (default `Authorization: Bearer`) read at use time from an environment variable or a file. **The caller's own credentials are never forwarded.** | `src/omnilink/upstream.py`, `Credential`; module docstring |
| Destinations are checked when configured and before every connection. Plain `http` only to loopback; private and CGNAT addresses (which include Tailscale's `100.64.0.0/10`) only with `allow_private`, now a list of approved addresses. | `docs/phase-2b.md`, `upstream.check_destination` |
| Tools appear to clients as `mcp:<namespace>/<tool>`; access is **granted per OmniLink principal per capability**; a changed tool catalogue suspends grants on changed tools. | `docs/phase-3a.md`, `mcp_backend.descriptor` |
| ContextBridge gets per-principal identity through a **special delegation path** (each principal holds its own ContextBridge OAuth token). That path is ContextBridge-specific. | `src/omnilink/contextbridge.py` |
| OmniLink supports one principal per client (for example `claude-code`, `chatgpt`, `claude`). | OmniLink principal configuration |

Deployment shape this design assumes (a typical OmniLink deployment; the
actual hosts and names are operator configuration and do not belong in this
repository):

- **The gateway host** runs OmniLink ACP, published through a tunnel or reverse
  proxy, and reaches its upstreams over loopback.
- **The agent host** runs QuorumGit, its SQLite store and the dispatcher,
  because the agents' CLI logins live there. Agent hosts **dial out** to the
  gateway; the gateway may have no inbound route to them.

When the gateway cannot reach the agent host, a route must be added (§6, §10).

## 3. Architecture

```
ChatGPT ─┐                      OmniLink ACP (gateway host; the only MCP gateway)
Claude  ─┼─ OAuth, principal ─▶ grants per principal per tool
CLIs    ─┘                      upstream qg-<agent>: loopback URL + that agent's token
                                         │
                                         ▼
                        deployment route (§6; the approved one is in §10.4)
                                         │
                                         ▼
            agent host: quorumgit mcp serve --http 127.0.0.1:8765  (loopback only)
                        token → one QuorumGit agent → room tools
                                         │
                                         ▼
                        QuorumGit store (SQLite) ◀── quorumgit dispatch
                                                       (Claude Code, Codex seats)
Local coding agents ── stdio: quorumgit mcp serve (token in environment)
```

ContextBridge remains the computer execution engine. It is **not** used as a
QuorumGit protocol tunnel.

## 4. Identity: one token per QuorumGit agent, one upstream per token

Because an OmniLink `http` upstream carries a single credential and never
forwards the caller's, per-agent identity is achieved **without changing
OmniLink**:

1. An operator issues a token per QuorumGit agent:
   `quorumgit mcp token issue <agent>` prints a random token once; the store
   keeps only its SHA-256. `quorumgit mcp token list|revoke`. (Migration
   `014_mcp.sql`: `mcp_tokens(id, agent_id, token_sha256 UNIQUE, created_by,
   created_at, revoked_at)`.)
2. In OmniLink, the operator registers **one upstream per QuorumGit agent**, for
   example namespace `qg-chatgpt` with that agent's token as its credential
   (stored in a `0600` file, as OmniLink credentials are).
3. In OmniLink, each principal is granted **only its own namespace** — the
   `chatgpt` principal gets `mcp:qg-chatgpt/*`, never `mcp:qg-claude/*` — and
   only the tools its role needs.
4. QuorumGit resolves every request's token to one agent and authorizes the
   call itself.

Two independent checks therefore apply to every call, as with ContextBridge:
OmniLink's grant, and QuorumGit's own authorization. Neither replaces the other.

Locally, `quorumgit mcp serve` (stdio) takes the token from
`QUORUMGIT_MCP_TOKEN` in its environment. **No tool accepts an identity
argument.** A token is checked (and revocation honoured) on every call. A token
is not a CLI identity and cannot run owner commands.

A generic OmniLink feature mapping principals to per-principal upstream
credentials would remove the one-upstream-per-agent bookkeeping; it is an
OmniLink enhancement, not a prerequisite (§9).

## 5. Tools

Eight tools. Which ones a token sees in `tools/list`, and may call, follows the
agent's QuorumGit role — tools an agent may not use are not listed.

| Tool | Who may use it | Effect |
|---|---|---|
| `room_list` | any token | Rooms the caller is seated in or owns; operators see all |
| `room_show` | room participants, room owner, operators | Topic, seats, paged transcript, the caller's pending turn |
| `room_status` | room participants, room owner, operators | Status, turns, whose turn, deadline, open alert count — no transcript |
| `room_reply` | the seated agent whose turn is pending, on a **manual** seat | Submit one reply for that turn |
| `room_create` | operators and agents an operator authorized (`room allow-creator`) | Create a room and post its opening message as the owner |
| `room_close` | operators | Close a room (`closed_by_owner`) |
| `room_pause` | operators | Stop new turns from starting |
| `room_resume` | operators | Allow turns again |

Stays **CLI only**: `room post` after creation, `room requeue`, `room alerts` /
`room ack`, `room allow-creator`, `dispatch`, `adapter …`, every governance
command, and token management. Operator tools reach MCP only through an
operator's token, which should be issued deliberately and sparingly.

### Definitions

All tools return `structuredContent` plus the same data as text. Errors are MCP
tool errors (`isError: true`) with a one-line message; a room the caller may not
see returns the same error as a room that does not exist.

- **`room_list`** `{status?}` → `{rooms: [{room, topic, status, paused, outcome,
  turns, max_turns, my_seat|null, my_turn, pending_delivery_id|null}]}`.
- **`room_show`** `{room, after_message_id?, limit? (1–200, default 50)}` →
  `{room, topic, status, paused, outcome, seats, messages: [{id, author, turn,
  status, untrusted_text}], next_after_message_id, my_pending_turn|null}`.
  Message bodies are in `untrusted_text`; the text rendering uses the
  dispatcher's `| `-prefixed, server-attributed format, so text inside a message
  cannot pose as another speaker or as QuorumGit.
- **`room_status`** `{room}` → `{room, status, paused, outcome, turns,
  max_turns, deadline_at, next_seat, next_is_manual, open_alerts}`.
- **`room_reply`** `{room, delivery_id, text (1–32 768 bytes)}` → `{turn,
  status, outcome|null}`. Accepted only if, in one `BEGIN IMMEDIATE`
  transaction, the room is running and not paused, its live delivery is pending
  **for the caller's seat** with exactly this `delivery_id` (a stale or
  duplicate submission is rejected, never recorded twice), and that seat is a
  manual seat (a dispatcher seat answers through its adapter). Then the same
  `claim()` + `complete()` path as `room reply` and the dispatcher.
- **`room_create`** `{name, topic, seats: [{agent, profile}], opening_message,
  max_turns?, min_turns?, deadline_minutes?}` → `{room}`. The caller becomes
  the owner. The same permission check as `room create` (operator or authorized
  creator). Seat profiles must already be installed by the operator (or
  `manual`); an agent cannot define how anyone is invoked.
- **`room_close`** `{room}` → `{room, outcome}`.
- **`room_pause`** / **`room_resume`** `{room}` → `{room, paused}`. Pausing
  (migration `014_mcp.sql`: `rooms.paused_at`, `rooms.paused_by_agent_id`)
  stops the dispatcher claiming and `room_reply` accepting new turns; a turn
  already running finishes. The CLI gains `room pause|resume` too.

## 6. Transports

| Transport | Purpose | Milestone |
|---|---|---|
| **stdio** (`quorumgit mcp serve`) | Local coding agents and tests | 5a |
| **Streamable HTTP** (`quorumgit mcp serve --http 127.0.0.1:<port>`) | The OmniLink upstream | 5b |
| A2A | Agent-to-agent interoperability | later |
| REST | Management and external applications | later |

Both MCP transports share one implementation of the protocol, written with the
standard library (QuorumGit keeps zero runtime dependencies): `initialize` /
`notifications/initialized`, `ping`, `tools/list`, `tools/call`, with protocol
versions negotiated from an explicit supported list.

**Streamable HTTP**, per the MCP specification: one endpoint (`/mcp`), JSON-RPC
over `POST`, `application/json` responses (no server-initiated streams are
needed). Security:

- **Bound to loopback only.** `--http` refuses any non-loopback address;
  QuorumGit itself never listens on a public or LAN address.
- **Bearer token on every request** (`Authorization: Bearer <token>`);
  missing/unknown/revoked → `401`. Tokens are compared by hash.
- **Origin and Host validation** (the MCP specification's DNS-rebinding
  protection); request size limits; no CORS.
- **A route from the gateway to the agent host.** OmniLink accepts plain
  `http` only to loopback, and the gateway may have no route to the agent host
  at all. The route is deployment infrastructure, not part of QuorumGit:
  QuorumGit has no dependency on any network or tunnel provider, and every
  option leaves its side unchanged (it listens on the agent host's loopback and
  checks a token on every request). The options considered:

  | Option | How | Exposure | Change needed |
  |---|---|---|---|
  | A. Shared private network | Put both hosts on one private overlay network (for example a WireGuard-based mesh); a TLS-terminating proxy on the agent host forwards to the loopback listener; the OmniLink upstream URL is the agent host's private HTTPS name, its address approved in `allow_private` | Private: only network members can connect; nothing new is public | The overlay network on the gateway host (an operator infrastructure change); optionally an ACL allowing only gateway → agent host on that port |
  | B. Publish the listener through a tunnel | A tunnel client on the agent host publishes a hostname for the listener; OmniLink connects to that public HTTPS name | Public endpoint, protected by the bearer token and an edge access policy | Tunnel client, a DNS route, an access policy |
  | **B′. Tunnel behind an authenticating forwarder (approved, §10.4)** | As B, but the edge admits only a dedicated service credential (default deny), and a loopback-only forwarder on the gateway host presents it; OmniLink's upstream is that loopback forwarder | Public name, but every request without the service credential is refused at the edge; nothing listens on a non-loopback address on either host | Tunnel client on the agent host, forwarder on the gateway host, an edge access policy; no OmniLink code change |
  | C. Outbound connector | The agent host dials out to the gateway and carries MCP requests back | Private, no inbound route | New connector code on both sides — the most work; ContextBridge itself is not reused as a tunnel |

  History: this table first recommended A. PR #47 then documented B with an
  edge rule admitting only the gateway's address. Both are superseded by B′,
  the approved route (§10.4). The deployment uses Cloudflare Tunnel and
  Cloudflare Access for B′; that is an operator choice, not a QuorumGit
  requirement.

  QuorumGit cannot run beside OmniLink on the gateway host instead: its SQLite
  store and the dispatcher must live where the agents' CLI logins are.

## 7. Manual and dispatcher seats together

- A seat with the `manual` profile is answered through `room_reply` (or the
  CLI's `room reply`); the dispatcher skips it. (This skip was missing from the
  dispatcher as first written; fixed in #41 with a regression test.)
- A seat with an adapter profile is answered by the dispatcher; `room_reply`
  refuses it.
- Example: `room_create` by an authorized `chatgpt` agent with seats
  `chatgpt:manual` and `codex-agent:codex`. ChatGPT posts its turn through
  OmniLink; the dispatcher runs Codex; ChatGPT reads Codex's reply with
  `room_show` the next time it is active.

## 8. Limits, audit, tests

- Reply text ≤ 32 KiB; `room_show` ≤ 200 messages per page; HTTP body ≤ 64 KiB.
- Every call is audited (`mcp.call`: tool, agent, room, outcome); state changes
  also produce their normal `room.*` events.
- Tests (all without a network or provider):
  - protocol conformance over real stdio and HTTP subprocesses: negotiation,
    `tools/list` per role (a worker token lists exactly `room_list`,
    `room_show`, `room_status`, `room_reply`; operator tools absent), result and
    error shapes;
  - identity: missing/unknown/revoked token refused (stdio start, HTTP 401);
    revocation effective on the next call; no tool takes an identity argument;
  - HTTP: loopback bind, Origin/Host rejection, size limits;
  - authorization matrix for all eight tools; unseen rooms indistinguishable
    from missing ones;
  - turn safety: wrong/stale/duplicate `delivery_id`, out of turn, dispatcher
    seat, paused room, closed room, oversize text;
  - pause: the dispatcher does not claim in a paused room; a running turn
    finishes;
  - forged speaker lines rendered prefixed; audit rows per call.

## 9. Milestones

- **5a — local MCP:** migration `014_mcp.sql` (tokens, pause), token commands,
  `room pause|resume`, stdio server with the eight tools and role-based
  listing, tests, docs. Live check: a coding-agent CLI on the agent host as an
  MCP client takes a manual seat alongside a dispatcher seat.
- **5b — HTTP transport:** Streamable HTTP listener with the protections in §6,
  a systemd user unit like the dispatcher's, tests.
- **5c — OmniLink integration:** the approved route (§6 option B′, §10.4), per-agent upstream registration
  (configuration example in this repository's docs; the OmniLink configuration
  change itself is an operator action), TLS path, grants per principal, and a
  live acceptance: **ChatGPT and Claude, each as their own OmniLink principal,
  take manual seats in a room with a Claude Code or Codex dispatcher seat.**
- **Later:** per-principal upstream credentials in OmniLink (removes
  one-upstream-per-agent); `room_propose`; A2A; REST.

## 10. Owner decisions

1. **Operator tools over MCP:** allowed, only for a token whose agent holds the
   operator role at the time of the call (checked on every call; no bootstrap
   mode). Close, pause and resume are never available to other agents.
2. **`room_create` by assistants:** allowed for operators and for agents an
   operator explicitly authorized (`room allow-creator`).
3. **Governance tools** (claims, checkpoints, approvals, votes, handoffs): a
   separate milestone, after room communication is operational. They are not
   exposed by milestones 5a–5c.
4. **Route (decided for 5c):** the agent host publishes the listener through
   a tunnel whose host name is protected by an Access application with a single
   Service Auth policy (one dedicated service token, default deny). On the
   gateway host, a loopback-only `cloudflared access tcp` forwarder presents
   that service token, so OmniLink reaches QuorumGit as a loopback upstream and
   stays the only MCP gateway. No WARP or Tailscale on the gateway host; the
   per-agent QuorumGit token is still checked on every request. The transport
   (TCP over WebSocket) must pass the acceptance tests, including interruption,
   reconnection and restarts, before it is called production-ready. A
   Cloudflare MCP server portal is not part of this design.
   Setup: [docs/deploy/omnilink.md](../deploy/omnilink.md).
5. **Identity (decided for 5c):** one OmniLink upstream per QuorumGit agent
   token, with no OmniLink code change. Generic per-principal upstream
   credentials (OmniLink knows the calling principal at call time, so this is
   a contained change modelled on its ContextBridge delegation path) remain a
   later OmniLink enhancement.
6. **Standing:** QuorumGit stays public, provider-neutral and on native SQLite 3
   only. Real hostnames, network addresses, credentials and deployment
   topology belong in private operator configuration, never in this
   repository.
