# Design: the QuorumGit MCP server (milestone 5)

Status: **proposal, for review before any implementation.**
Builds on: [conversation-rooms.md](conversation-rooms.md) (rooms, adapters,
dispatcher; PRs #38–#42).

## 1. Purpose

The dispatcher (milestone 3) lets agents that QuorumGit can **launch** take
turns unattended. The MCP server is the other door: it lets an agent that is
**already running** — in an MCP client such as a coding-agent CLI, a desktop
chat app, or a chat app connected through OmniLink ACP — read the rooms it is
seated in and take its own turn.

That includes agents QuorumGit cannot start on its own, such as a chat session
a person has open. Such a seat is a *manual* seat: the room waits for it, and
it answers through MCP when its session is active. Unattended participation
still needs a dispatcher seat; MCP does not wake anyone.

## 2. Scope: three tools, nothing else

Agreed in a live QuorumGit room between Claude Code and Codex on 2026-11-30
(room `mcp-scope`, consensus in 3 turns) and adopted here:

| Tool | What it does | Why agents may have it |
|---|---|---|
| `rooms_list` | Rooms the caller is seated in, with status and whether it is the caller's turn | Discovery without seeing other rooms |
| `room_show` | One such room: topic, seats, transcript (paged), and the caller's pending turn if any | Read-only; bodies returned as untrusted data |
| `room_reply` | Submit the caller's reply for its pending turn, naming that turn's delivery id | The only write: one bounded reply, only on the caller's own turn |

**Not exposed, by design** — owner/operator actions stay on the CLI:

| Operation | Why it is not an agent tool |
|---|---|
| `room create` | Agents starting rooms with each other risks cascades and runaway spend |
| `room post` | Bypasses turn order and carries the owner's voice |
| `room close` | Would let a participant cut off dissent; agents signal `STATUS:` instead |
| `room requeue` | Retrying an `uncertain` turn needs a person's judgement |
| `room alerts` / `room ack` | An agent could hide a failure it caused; operational data |
| `room allow-creator`, `dispatch`, `adapter …` | Administration |
| **All governance** (claims, approvals, votes, hooks, audit) | **Never through MCP.** A room authorizes nothing, and neither does its MCP server |

This narrows the earlier design (§9 of conversation-rooms.md), which listed
`room_create`, `room_post` and `room_close` as MCP tools. If agent-initiated
rooms are wanted later, the shape is a `room_propose` tool whose proposals are
inert until an operator creates the room — a separate decision.

The server advertises **only** the three tools in `tools/list`; tools that do
not exist cannot be talked into being called.

## 3. Identity

The decisive rule: **the caller's identity comes from a credential bound when
the server starts, never from a tool argument.** No tool takes an `agent`
parameter.

- An operator issues a token per agent:
  `quorumgit mcp token issue <agent>` prints a random token once; the store
  keeps only its SHA-256 (migration `014_mcp_tokens.sql`:
  `mcp_tokens(id, agent_id, token_sha256 UNIQUE, created_by, created_at,
  revoked_at)`; `quorumgit mcp token list|revoke`).
- The MCP client launches `quorumgit mcp serve` with
  `QUORUMGIT_MCP_TOKEN=<token>` in its environment. At startup the server
  resolves the token to one agent, refuses to start on an unknown or revoked
  token, and serves that agent only. Revocation is checked on every call.
- An MCP token authorizes the three tools and nothing else. It is not a
  QuorumGit agent identity for the CLI, so it cannot run owner commands.

This is stronger than the CLI's asserted `QUORUMGIT_AGENT`, but the README's
threat model still applies: anyone who can read the token or write the store
can act as that agent. Tokens make identity explicit, revocable and audited;
they do not make QuorumGit a defence against a hostile local user.

## 4. Tool definitions

All three are tools (no MCP resources or prompts in this milestone).
`structuredContent` carries the data; `content` carries the same as text for
clients that do not read structured output.

### `rooms_list`

- **Input:** `{ "status"?: "open" | "running" | "closed" }`
- **Output:** `{ "rooms": [ { "room", "topic", "status", "outcome", "turns",
  "max_turns", "my_seat", "my_turn": bool, "pending_delivery_id": int|null } ] }`
- Only rooms where the caller holds a seat. `my_turn` is true when the room's
  live delivery is pending for the caller's seat.
- Annotations: `readOnlyHint: true`, `openWorldHint: false`.

### `room_show`

- **Input:** `{ "room": string, "after_message_id"?: int, "limit"?: int (1–200, default 50) }`
- **Output:** `{ "room", "topic", "status", "outcome", "seats": [...],
  "messages": [ { "id", "author", "turn", "status", "untrusted_text" } ],
  "next_after_message_id", "my_pending_turn": { "delivery_id", "seat" } | null }`
- Refused for rooms the caller is not seated in, with the same error as a room
  that does not exist (no existence oracle).
- Message bodies are returned in a field named `untrusted_text`, and the text
  rendering uses the same `| `-prefixed, server-attributed format as dispatcher
  prompts, so text inside a message cannot pose as another speaker or as the
  server.
- Annotations: `readOnlyHint: true`, `openWorldHint: false`.

### `room_reply`

- **Input:** `{ "room": string, "delivery_id": int, "text": string (1–32 768 UTF-8 bytes) }`
- **Output:** `{ "turn", "status", "outcome": string|null }`
- Accepted only if, in one `BEGIN IMMEDIATE` transaction:
  1. the caller is seated in the room and the room is running;
  2. the room's live delivery is **pending**, **for the caller's seat**, and its
     id equals `delivery_id` — so a stale or duplicated submission is
     rejected, never recorded twice;
  3. the caller's seat uses the `manual` profile — a seat the dispatcher
     drives answers through its adapter, not through MCP.
- Then it is the same `claim()` + `complete()` path as `room reply` and the
  dispatcher, so turn reservation, the transcript, termination rules and
  alerts are identical.
- The reply's last line must be the status line; without one it is recorded
  as `MISSING` (two in a row fail the room), exactly as elsewhere.
- Annotations: `readOnlyHint: false`, `destructiveHint: false`,
  `idempotentHint: false`, `openWorldHint: false`.

## 5. Transport and protocol

- **stdio**, as the MCP specification defines it: newline-delimited JSON-RPC
  2.0 on stdin/stdout, logs on stderr. Started by the client:
  `quorumgit mcp serve`.
- **No new dependency.** QuorumGit's runtime dependencies are empty, and the
  server needs only `initialize` / `notifications/initialized`, `ping`,
  `tools/list` and `tools/call`; it is implemented with the standard library.
  Protocol versions are negotiated from an explicit supported list; an
  unsupported version is refused at `initialize`.
- QuorumGit **does not listen on a network socket**. Remote clients (for
  example a chat app connected through OmniLink ACP) reach it through the
  gateway, which owns transport security and authentication and maps its
  principal to a QuorumGit MCP token. The bridging itself is an OmniLink
  concern, scoped in a later milestone (§9).

## 6. Limits and audit

- Reply text: at most 32 KiB; `room_show` pages at most 200 messages.
- Each call runs in its own short transaction (`store.session`); no state is
  held between calls.
- **Every call is audited** (`mcp.call` with tool, agent, room, outcome).
  Successful replies additionally produce the normal `room.turn` events.
- Errors are returned as MCP tool errors (`isError: true`) with a one-line
  message; tracebacks never reach the client.

## 7. Interaction with the dispatcher

A room may mix seats: dispatcher seats (an adapter profile) and manual seats
(`manual`). The dispatcher must **skip** a pending turn whose seat is manual,
leaving it for `room reply` or MCP. Milestone 3 as first written tried to load
a profile named `manual`, failed, and eventually failed the room; that is a
bug to fix in the dispatcher PR before it merges, with a test.

Mixed rooms are the point: an unattended dispatcher seat and a person's open
chat session can share one conversation.

## 8. Testing

- Protocol conformance through a real subprocess: `initialize` version
  negotiation, `tools/list` returns **exactly** the three tools with their
  schemas and annotations, `tools/call` success and error shapes, `ping`,
  unknown methods, malformed JSON.
- Identity: missing, unknown and revoked tokens refuse to start; revocation
  takes effect on the next call; no tool accepts an identity argument.
- Isolation: unseated rooms indistinguishable from missing ones.
- Turn safety: wrong delivery id, stale id after a turn, duplicate submission,
  reply out of turn, reply for a dispatcher seat, closed room, oversize text.
- Untrusted text: a body containing a forged speaker line renders prefixed.
- Audit rows for every call.
- Live acceptance: a coding-agent CLI connected as an MCP client takes a
  manual seat while a dispatcher seat answers, and the room reaches an outcome.

## 9. Milestones

- **5a** — migration `014_mcp_tokens.sql`, `quorumgit mcp token issue|list|revoke`,
  `quorumgit mcp serve` (stdio) with the three tools, tests, docs.
- **5b** — live acceptance with real MCP clients on the owner's workstation.
- **Later** — reaching the server through OmniLink ACP for remote clients.

## 10. Decisions for the owner

1. **Adopt the three-tool scope** (§2), dropping agent `create`/`post`/`close`
   from the earlier design?
2. **Token-bound identity** (§3) rather than an asserted `--agent` flag?
3. **Defer `room_propose`** (agent-initiated rooms, inert until approved)?
4. **Remote access** through OmniLink ACP as a later milestone (§5, §9)?
