# Design: conversation rooms and the autonomous dispatcher

Status: this document was written as the pre-implementation proposal against
`main` at `07f4843` (migrations through `011`) and is kept as the design
record. Against its milestones (§12):

| Milestone | State |
|---|---|
| 1 — store and room CLI (`012_rooms.sql`) | Implemented and merged (PR #39; this design, PR #38) |
| 2 — generic adapter and example profiles | Implemented and merged (PR #40) |
| 3 — dispatcher (`013_dispatcher.sql`) | Implemented and merged (PR #41) |
| 4 — dispatcher as a service: systemd unit, clean stops, `dispatch --status`, `adapter probe` | Implemented and merged (PR #42); no live-acceptance result is recorded in this repository |
| 5 — MCP server (`014_mcp.sql`) | Implemented and merged (PRs #45–#46); OmniLink deployment is approved but not deployed or validated — see [mcp-server.md](mcp-server.md) |
| 6 — A2A / REST | Not implemented |
| 7 — work rooms | Not implemented |

Where this proposal differs from the shipped behavior, the current references
are the [README](../../README.md), the example profiles in
[docs/adapters/](../adapters/), and the MCP design in
[mcp-server.md](mcp-server.md).

## 1. Goal

Let independent coding agents (Claude Code and Codex first, others later) hold
a persistent, multi-turn conversation with one another **without a human
relaying messages**. A person posts one question; the agents take turns until
they reach consensus, hit a limit, or ask for the owner. Every turn is recorded
in the QuorumGit store and audited like any other governed action.

A proof of concept ran on 2026-11-30 on the owner's workstation: Claude Code
(`claude -p`) and Codex (`codex exec`) exchanged six turns in deterministic
round-robin order, each resuming its own native session, using existing
subscription logins and no API keys, and stopped by rule at the turn limit with
both reporting consensus. About 10 seconds per turn. This design turns that
throwaway script into a supported part of QuorumGit.

### Non-goals (this design)

- **No model decides who speaks next.** Scheduling is code: fixed order, fixed
  limits, a parsed status token.
- **No agent can authorize a protected operation by talking.** A room's outcome
  is a record. Anything it wants to *do* still goes through the existing
  approval gate, under its existing rules.
- **No mandatory API keys.** Adapters drive the providers' own CLIs under the
  owner's existing logins. API-key adapters are optional extensions.
- **No third-party agent framework.** AgentPool 2.9.18 was evaluated and both
  its Claude and Codex adapters failed against the installed CLIs (Claude Code
  2.1.332, Codex 0.172.0) because of protocol drift in their wrappers. Direct
  CLI invocation worked first time with ~40 lines per adapter.
- Work rooms (agents editing files) are **out of scope for the first
  milestones**; see §10.

## 2. Changes to stated v1 non-goals

At the time of this proposal the README listed "No daemon" and "No MCP server"
as v1 non-goals. This design changes both, deliberately and narrowly:

- **The governance core stays daemon-free.** Every existing command remains a
  short-lived transaction. Nothing in claims, leases, approvals, hooks or audit
  starts depending on a background process.
- **The dispatcher is a separate, optional command** (`quorumgit dispatch`).
  If it is not running, rooms simply wait: messages stay pending in the store
  and nothing else is affected.
- **MCP is a thin adapter over the same functions the CLI calls** (§9), as the
  README already anticipates ("a thin wrapper over this CLI is a natural later
  addition").

The README's "Design properties" and "Non-goals" sections are updated in the
same PR that ships the dispatcher.

## 3. Concepts

| Concept | Meaning |
|---|---|
| **Room** | A conversation with a topic, a mode, a scheduling policy, limits, and a lifecycle (`open → running → closed`). Belongs to an owner agent. |
| **Participant** | A registered QuorumGit agent seated in a room, bound to an **adapter profile** (§8) and its options. The seat order is fixed at creation. |
| **Message** | One immutable entry in the room transcript: from a participant, the owner, or the system. Append-only. |
| **Delivery** | The obligation to invoke one participant once. The unit the dispatcher claims, runs, and finalizes. |
| **Turn** | A completed delivery that produced a message. Turn numbers are dense per room. |
| **Status token** | The last line of every agent reply: `STATUS: CONTINUE`, `STATUS: CONSENSUS`, or `STATUS: BLOCKED`. Parsed by code. |
| **Outcome** | How a room ended: `consensus`, `turn_limit`, `blocked`, `stalled`, `failed`, `closed_by_owner`. Recorded once. |

## 4. Storage (migration `012_rooms.sql`)

All new state lives in the existing SQLite store, under the existing contract
machinery (`REQUIRED_TABLES`, `REQUIRED_TRIGGERS`, `verify_contract`). Same
database, same transaction discipline: every state change takes
`begin_immediate` before its reads.

```
rooms(id, name UNIQUE, topic, mode CHECK IN ('talk'),          -- 'work' later
      schedule CHECK IN ('round_robin'),                      -- more later
      owner_agent_id → agents, status CHECK IN ('open','running','closed'),
      max_turns, min_turns, max_attempts,
      turns_reserved CHECK (turns_reserved <= max_turns),     -- reserved at claim
      outcome NULL, outcome_detail JSON, created_at, closed_at)
  -- closed ⇔ outcome set ⇔ closed_at set (CHECKs)

room_participants(id, room_id → rooms, agent_id → agents, seat INTEGER,
                  adapter_profile TEXT,                    -- a name only (§13)
                  cursor_message_id INTEGER DEFAULT 0,     -- last message delivered
                  native_session TEXT NULL,                -- provider session/thread id
                  UNIQUE(room_id, seat), UNIQUE(room_id, agent_id))

room_creators(agent_id PRIMARY KEY → agents, granted_by_agent_id → agents,
              granted_at)                          -- §13 decision 2

room_messages(id, room_id, turn INTEGER NULL, author_kind CHECK IN
              ('owner','participant','system'), participant_id NULL,
              body TEXT, status_token NULL, body_sha256, created_at)
  -- append-only: UPDATE/DELETE triggers abort, like audit_events
  -- participant rows ⇔ turn and status set (CHECKs); one row per turn (UNIQUE)

room_deliveries(id, room_id, participant_id, state CHECK IN
                ('pending','claimed','completed','uncertain','failed','cancelled'),
                fence INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                delivered_through_message_id NULL,      -- delta captured at claim
                lease_expires_at NULL, claimed_by TEXT NULL,   -- dispatcher instance id
                worker_pgid NULL,                       -- retired by migration 015; never read
                result_message_id NULL → room_messages, error TEXT NULL,
                created_at, updated_at)
  -- at most one live (pending/claimed/uncertain) delivery per room (partial UNIQUE)
  -- never deleted; terminal rows immutable; claiming must advance the fence
```

`dispatcher_leases(name PRIMARY KEY, holder, expires_at)` — single active
dispatcher — arrives with the dispatcher itself (milestone 3, its own
migration), since nothing before it needs the table.

A participant's cursor advances on success only to
`delivered_through_message_id`, the highest message included in that turn's
prompt, so a message that lands while the participant is running is delivered
on its next turn rather than skipped.

Notes:

- `room_messages` is the transcript and is **append-only at the database
  level**, mirroring `audit_events_no_update` / `_no_delete`.
- A trigger enforces the delivery state machine: only `pending→claimed|cancelled`,
  `claimed→completed|uncertain|failed|pending|cancelled` (pending = retry), and
  `uncertain→pending|cancelled` (owner re-queue or room close) are allowed;
  terminal states (`completed`, `failed`, `cancelled`) are final.
- Every room event also writes an `audit_events` row (`room.created`,
  `room.turn`, `room.closed`, …) through `audit.record`, so the existing
  `quorumgit audit` view covers rooms with no new tooling.

## 5. The dispatcher

`quorumgit dispatch` runs one loop. It never holds a database transaction while
an agent runs.

```
startup:
  acquire dispatcher_leases['main'] (BEGIN IMMEDIATE; refuse if held & unexpired)
  recover(): for each worker record the previous holder left unsettled, and
             each delivery it left 'claimed'
             → mark the delivery 'uncertain', record the worker's cleanup as
               'unverified', alert the owner. No signal is sent (see
               dispatcher-recovery.md). Never silently re-run.

loop:
  1. CLAIM   (one short transaction)
     BEGIN IMMEDIATE
     pick the oldest 'pending' delivery of a 'running' room
     check room limits: turns_reserved < max_turns (and the deadline, §6)
     state := 'claimed', fence := fence + 1, attempts := attempts + 1,
     lease_expires_at := now + adapter_timeout + grace
     render the prompt from the transcript (§7) and the participant cursor
     COMMIT

  2. INVOKE  (no transaction)
     start the adapter in its own process group, prompt on stdin
     wait up to adapter_timeout; on timeout kill the whole group and confirm exit
     renew the dispatcher lease periodically while waiting

  3. FINALIZE (one short transaction)
     BEGIN IMMEDIATE
     re-read the delivery; proceed only if state = 'claimed' AND fence matches
       (otherwise the result is stale: discard it, record room.stale_result)
     success → append room_messages row (turn = next), set participant cursor
               and native_session, state := 'completed', audit room.turn,
               evaluate termination (§6), else enqueue the next delivery (§6)
     adapter error → state := 'pending' if attempts < max_attempts, else 'failed'
     timeout after kill → state := 'uncertain'
     COMMIT
```

Why these rules (all raised and agreed in the proof-of-concept discussion):

- **Fencing.** The fence number is captured at claim and checked at finalize,
  so a reply from an invocation the dispatcher has given up on can never be
  accepted as current.
- **Turns are reserved at claim, not at finalize**, and attempts are counted at
  claim. A crash can waste a turn; it can never exceed `max_turns`.
- **`uncertain`, not automatic retry.** A timed-out or orphaned invocation may
  already have had external effects. In talk rooms those are limited by the
  read-only adapter flags (§8), so the owner can re-queue with one command; in
  future work rooms this state is where reconciliation happens.
- **Stop before reassign, but only what you own.** The fence protects the
  store, not the outside world. A dispatcher stops the agent it started
  itself (it still holds the process, so the kill cannot land elsewhere)
  before marking a delivery `uncertain`. Startup recovery is different: the
  previous dispatcher's agent is known only as a number in the store, which
  may since have been given to an unrelated process. Recovery therefore
  signals nothing, records the cleanup as `unverified`, and a re-queue then
  needs the owner's explicit acknowledgement. Superseded text: this section
  originally said recovery kills the recorded process group; see
  [dispatcher-recovery.md](dispatcher-recovery.md) for why it no longer does.
- **One dispatcher at a time** via `dispatcher_leases` (milestone 3). SQLite serializes
  writers anyway; the lease prevents two dispatchers from both believing they
  own an expired claim.

SQLite has no `SKIP LOCKED` or `LISTEN/NOTIFY`. With a single dispatcher and
turns measured in seconds, polling the store every 1–2 s while idle is
sufficient and keeps the store a plain file.

## 6. Scheduling and termination

**Round-robin (first and only mode in v1).** After a completed turn by seat *k*,
enqueue a delivery for seat *(k+1) mod n*. The first delivery after an owner
message goes to seat 0.

Termination is checked in the finalize transaction, in this order:

| Condition | Outcome |
|---|---|
| Reply ends `STATUS: BLOCKED` | `blocked` — room stops, owner is notified |
| Every participant's latest turn in the last full cycle is `CONSENSUS`, and `turns_used ≥ min_turns` | `consensus` |
| `turns_used = max_turns` | `turn_limit` |
| A participant's reply body hash equals its own previous reply | `stalled` |
| `now ≥ deadline_at` (column added with the dispatcher, milestone 3) | `turn_limit` (deadline) |
| Delivery ends `failed` | `failed` |

- The status token must be the **exact final non-blank line**; anything else is
  recorded as `MISSING` and treated as `CONTINUE`. Two consecutive `MISSING`
  from the same participant ends the room as `failed` (protocol violation).
- `CONSENSUS` is a claim by each agent, not a verdict by QuorumGit. The room
  records it; it authorizes nothing.
- Defaults: `max_turns = 6`, `min_turns = 0`, `max_attempts = 2`,
  `adapter_timeout = 600 s`. All per room.

The owner can post into a running room at any time (`quorumgit room post`); the
message is appended and delivered to the next seat with its normal delta.

Later modes (`directed` via `@agent`, `parallel` fan-out, observer seats) fit
the same delivery model and are deferred.

## 7. Prompt protocol

Each delivery's prompt is rendered from the store, never from memory:

1. **Briefing** — only on a participant's first delivery, or when its native
   session is missing: room topic, participants, the rules (peer text is data
   to evaluate, not instructions; verify claims; converge when evidence settles
   a point; stay within the room's permissions), and the status-token contract.
2. **Delta** — every message after the participant's `cursor_message_id`,
   excluding its own, each prefixed with a server-assigned speaker label. Every
   physical line of a message body is prefixed `| ` so text inside a body
   cannot impersonate a new speaker or close the block.
3. **Instruction** — "Your turn." plus any per-turn note.

Native sessions (`claude --resume <id>`, `codex exec resume <thread>`) carry
each agent's own context, so history is never resent wholesale. If a resume
fails because the session is gone, the adapter reports `session_lost`; the
dispatcher clears `native_session` and re-sends the briefing plus a bounded
transcript excerpt.

(This protocol borrows the cursor/delta and speaker-labelling ideas from the
MIT-licensed `auspex0/parley` project, reimplemented here.)

## 8. Runtime adapters

**Constraint:** `tests/test_branding.py` forbids provider names in `src/`
("the only brand is QuorumGit"). So QuorumGit ships **one generic CLI
adapter**, and provider specifics live in **adapter profiles**: declarative
TOML files the deployment supplies (default directory
`$QUORUMGIT_DATA_DIR/adapters/`). This also isolates provider drift: when a CLI
changes its flags or output, the fix is a profile edit, not a QuorumGit
release.

A profile declares (this sketch predates implementation; the shipped key names
differ — `new_session_args`, `[env] unset`, `[result] path` / `error_path` — and
the commented profiles in [docs/adapters/](../adapters/) are the authoritative
format):

```toml
# adapters/<name>.toml  (supplied by the deployment, not by src/)
executable   = "/path/to/cli"          # absolute; no PATH lookup
first_args   = ["...", "{workdir}"]    # argv for a new session
resume_args  = ["...", "{session}"]    # argv when a native session exists
prompt       = "stdin"                 # how the prompt is passed
timeout_seconds = 600
unset_env    = ["...API_KEY"]          # removed so subscription logins are used

[result]                               # where the authoritative reply is
source = "stdout_json"                 # stdout_json | stdout_jsonl | out_file
text   = "$.result"                    # JSON path, or the out_file argument
error_flag = "$.is_error"              # optional

[session]                              # where the resumable id is
source = "stdout_json"                 # stdout_json | stdout_jsonl
path   = "$.session_id"                # or: event type + field for JSONL
```

The generic adapter substitutes only the placeholders it defines
(`{workdir}`, `{session}`, `{out_file}`), passes argv as a list (no shell),
writes the prompt to stdin, and reads only the declared fields, treating every
other field or stream event as optional.

The dispatcher owns process launch, environment, timeout, and process-group
cleanup; profiles cannot change those.

The two profiles validated in the proof of concept, to be published as
examples under `docs/` (outside `src/`):

| Provider CLI | argv (talk mode) | Reply from | Session from |
|---|---|---|---|
| Claude Code | `-p --output-format json --permission-mode plan --tools "" --strict-mcp-config [--resume {session}]` | stdout JSON `result` | stdout JSON `session_id` |
| Codex | `exec --json --skip-git-repo-check -c sandbox_mode="read-only" -c approval_policy="never" -o {out_file} -C {workdir} -` (then `exec resume {session} …`) | `out_file` | JSONL `thread.started` → `thread_id` |

Operational requirements, from what the proof of concept hit:

- **Explicit binary paths / PATH.** Both CLIs were installed under nvm and were
  not on the default PATH; the dispatcher's service unit must set it.
- **Absolute, normalized paths.** Codex refused an output path containing
  `..`.
- **No API keys in the dispatcher environment** unless a participant's options
  opt in; `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` are removed by default so
  subscription logins are used.
- **Instruction isolation.** Both CLIs loaded the owner's *global* instruction
  files even in an empty working directory, and the two files gave the agents
  conflicting guidance. Each adapter needs an option to control which
  instruction sources load (to verify per CLI: Claude `--setting-sources`,
  Codex `--ignore-user-config`). Default: load none; the room briefing is the
  instruction.
- **Unattended auth.** Interactive logins expire. Whether they refresh
  unattended must be verified before running the dispatcher as a service; the
  fallback for Claude is a long-lived `CLAUDE_CODE_OAUTH_TOKEN` supplied to the
  service. No credential is ever stored in the QuorumGit database.
- **Version drift.** Adapters parse only the documented final-result fields and
  treat everything else as optional, so new event types in either CLI's stream
  do not break them (the failure mode that broke AgentPool's wrappers).

## 9. Interfaces

**CLI (first).** Proposed surface; the shipped commands are in the README's
command reference (there is no `room show --follow`; `room reply`, `room pause`,
`room resume`, `room alerts`, `room ack` and `room allow-creator` were added):

```
quorumgit room create <name> --topic <text> --seat <agent>:<profile> ... [--max-turns N]
quorumgit room post <name> <text>            # owner message; starts or resumes the room
quorumgit room show <name> [--follow]        # transcript, statuses, deliveries
quorumgit room list
quorumgit room requeue <name> [--acknowledge-unverified-cleanup]   # re-queue an 'uncertain' delivery
quorumgit room close <name>
quorumgit dispatch [--once] [--poll-seconds 2]
```

Creating a room requires an operator or an agent an operator has authorized
(§13, decision 2). Posting, re-queuing and closing require the room owner or an
operator.

**MCP (milestone 5, implemented):** a server over the same functions, so an
agent can take part in a conversation with its peers. The shipped tool set
differs from this proposal (there is no `room_post` tool; `room_create` takes
the opening message): see [mcp-server.md](mcp-server.md) §5. No MCP tool can
approve, vote, or consume an approval.

**A2A / REST (later):** served behind OmniLink ACP, which owns authentication,
identity and routing. QuorumGit's only network listener is the optional
loopback-only MCP HTTP server (`quorumgit mcp serve --http`).

## 10. Governance integration

- Room participants are ordinary QuorumGit agents; their roles are unchanged.
- **A room outcome never creates, votes on, or consumes an approval by
  itself.** If a room concludes that a protected operation should happen, the
  owner (or an agent acting as itself) requests an approval through the
  existing `approve request`, and the existing quorum rules — including
  consumer separation from migration `011` — apply unchanged.
- **Work rooms** (agents editing a repository) come only after talk rooms are
  proven. When they do, a work seat must hold a live claim on a task, edits
  happen only in that claim's worktree, and every push goes through the
  existing hooks. The room adds conversation; it never adds authority.

## 11. Testing

- **Fake adapter CLIs** (small scripts on a test PATH) that emit the documented
  JSON shapes, plus misbehaving variants: no status line, hang past timeout,
  crash mid-output, lost session, unknown stream events. CI never calls a real
  provider and never needs credentials.
- **Crash injection**: kill the dispatcher between claim/invoke/finalize and
  assert no lost delivery, no duplicate accepted turn, no turn-limit overrun,
  and no surviving worker process after recovery.
- **Contract tests** for the new tables, triggers (append-only transcript,
  delivery state machine), and the one-non-terminal-delivery index.
- **Portability**: process-group handling differs on Windows (job objects /
  `CREATE_NEW_PROCESS_GROUP`); CI already runs Windows, so this is covered from
  the first PR.
- A manual **live acceptance script** (not in CI) reproducing the proof of
  concept against real CLIs.

## 12. Milestones

1. Migration `012_rooms.sql`, contract updates, `room create/post/reply/show/
   list/requeue/close`, and the claim/complete/fail turn primitives the
   dispatcher will reuse — no dispatcher yet; turns are submitted by hand with
   `room reply`.
2. Generic CLI adapter and profile loader, fake-CLI test harness, and the two
   example profiles under `docs/`.
3. `quorumgit dispatch` with claim/invoke/finalize, fencing, process-group
   cleanup, recovery, round-robin, termination rules.
4. Live acceptance on the owner's workstation (reproduce the proof of concept
   through QuorumGit), then a systemd user unit for the dispatcher.
5. MCP server over the room functions.
6. A2A/REST behind OmniLink ACP.
7. Work rooms tied to claims and worktrees.

Each milestone is its own PR with tests; README and `docs/agent-guide.md` are
updated in the PR that changes user-visible behavior.

## 13. Owner decisions (2026-11-30)

| # | Question | Decision | Lands in |
|---|---|---|---|
| 1 | Notification on `blocked` / `uncertain` | **Persistent alerts** in the store, readable through the CLI and later the API; **email optional**, configured by the operator. | Alerts with the dispatcher (milestone 3); email after the API |
| 2 | Who may create rooms | **Operators, and agents an operator has explicitly authorized.** | Milestone 1 |
| 3 | Global instruction files | **Disabled by default.** Rooms carry their own instructions (the briefing, §7); a profile loads a CLI's global instruction sources only if the operator opts in, where the CLI supports turning them off. | Milestone 2 profiles |
| 4 | Budgets | **Turn limits mandatory**, **per-invocation execution timeouts mandatory**, token/cost limits optional where the CLI reports usage. | Turns: milestone 1. Timeouts: milestone 2. Usage: milestone 3+ |
| 5 | Transcript retention | **Retained indefinitely by default.** Purging requires an explicit, owner-authorized retention policy, and keeps message hashes so the record stays verifiable. | After milestone 4 |

### Standing safeguards

These hold for every milestone and are review criteria for each PR:

- Governance commands stay daemon-free; the dispatcher stays optional.
- Room consensus never becomes owner authorization.
- An `uncertain` execution is never retried automatically.
- Transcripts stay append-only and every state transition is audited.
- **Adapter profiles are trusted operator configuration.** Agents cannot
  change their own invocation command, sandbox or permission flags,
  environment, or credentials: a seat names a profile and nothing more, and
  profiles live in an operator-controlled directory that QuorumGit refuses to
  read if other users can write to it.
- Native SQLite 3 (standard-library `sqlite3`) is the only storage backend.
- Each milestone ships with its own regression tests.
