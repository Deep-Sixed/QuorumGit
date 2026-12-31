# QuorumGit

**Git governance for multiple coding agents sharing one repository.**

QuorumGit prevents coding agents (or humans) working the same codebase from stepping on each other: claiming the same task twice, editing the same checkout, touching overlapping paths, abandoning work without a trail, or force-pushing over someone else's branch. It is a CLI and an embedded database: governance needs no daemon, no server and no background process, and every rule it enforces leaves an append-only audit record.

```
agent-one ──┐
agent-two ──┼──► quorumgit CLI ──► local SQLite file (claims, leases, approvals, audit)
reviewer  ──┘                          │
                                       └──► git pre-receive + reference-transaction hooks (push enforcement)
```

## The problem it solves

Run two or more autonomous coding agents against one repository and, without coordination, you get:

- **Duplicate work** — two agents independently pick up the same task.
- **Trampled checkouts** — both edit the same working directory.
- **Overlapping edits** — different tasks, same files, silent conflicts.
- **Abandoned work** — an agent's session ends and nobody knows what was done, what remains, or which commit to continue from.
- **Ungoverned destruction** — force pushes, ref deletions, and branch takeovers with no approval and no record.

QuorumGit makes each of these either impossible or explicitly governed, using mechanisms Git and SQLite already provide: worktrees, pre-receive hooks, single-writer transactions, and append-only tables.

## The mental model

Nine concepts, in the order you meet them:

| Concept | What it is |
|---|---|
| **Repository** | A registered Git repo that QuorumGit governs. |
| **Agent** | A registered identity with one role — `worker` (the default), `reviewer`, or `operator`. Set via `QUORUMGIT_AGENT` or `--agent`. |
| **Task** | A unit of work against one repository. Its holder closes it with `task done`; a done task cannot be claimed until an operator reopens it. |
| **Claim** | An agent's exclusive lease on a task: names a branch, declares at least one write **scope** (path glob), and expires at a timestamp (default lease: 8 hours, set with `--lease-hours`). Expired leases make the task reclaimable and cannot be renewed — evaluated at read time, no timers. |
| **Worktree** | An isolated `git worktree` created per claim. Agents never share a mutable checkout; Git itself refuses to check one branch out twice. A claim that supersedes an earlier claim on the same task and branch continues its retained checkout instead of creating a second one. |
| **Handoff** | A structured continuation record (done / remaining / exact commit / blockers) that transfers work to a successor instead of abandoning it. |
| **Approval** | A sign-off by eligible agents, hash-bound to one exact operation (a specific push, takeover, or deletion), consumed on use. |
| **Approval policy** | Owned by each repository: how many votes an approval needs, which roles may cast them, and whether the requester may vote — as a default, optionally overridden per operation type (a force push can need more votes than a takeover). The agent asking for permission never chooses its own quorum. |
| **Content governance** | In the hub model, what a push *actually changes* is derived from the Git objects it carries and checked against the pushing claim's scopes and the repository's protected paths. |

Everything an agent does — claim, renew, checkpoint, hand off, release, complete — writes an audit event in the same database transaction. The audit table is append-only, enforced by a trigger.

## Installation

Requirements: **Python 3.11–3.14**, **Git 2.28 or newer** (the first release with the `reference-transaction` hook that hub push enforcement relies on; the local model alone needs only 2.17, for `git worktree remove`). There is no database to install, no server to run, and no extension to provision: the store is a single SQLite 3 database file under `QUORUMGIT_DATA_DIR`, accessed through Python's standard-library [`sqlite3`](https://docs.python.org/3/library/sqlite3.html) module. QuorumGit has no third-party runtime dependencies. The Python interpreter must be linked against SQLite 3.38 or newer (every supported CPython release from python.org, Homebrew, and current Linux distributions is); `quorumgit` refuses to open the store otherwise.

> **Platform note.** Linux, macOS, and Windows are supported on every Python from 3.11 to 3.14.

```bash
# recommended: uv (editable, so a git pull updates the live tool)
uv tool install --editable /path/to/QuorumGit

# or plain pip
pip install /path/to/QuorumGit
```

Then initialize the store once:

```bash
$ quorumgit init
store: /home/you/.quorumgit/quorumgit.db
migrations applied: ['001_core.sql', '002_approval_identities.sql', '004_approval_authority.sql', '005_content_governance.sql', '006_ref_updates.sql', '007_ref_update_scope_paths.sql', '008_operation_policies.sql', '009_approval_quorum.sql', '010_protected_ref_names.sql', '011_quorum_consumer_separation.sql', '012_rooms.sql', '013_dispatcher.sql', '014_mcp.sql']
contract: ok
```

`init` creates the state directory, applies migrations, and verifies the runtime contract: required migrations, tables, and governance triggers, foreign keys on, WAL journal mode, and **every schema object the governance rules depend on**. The expected schema is derived by replaying the bundled migrations in memory, so a store whose triggers or unique indexes are missing or altered — or that carries extra indexes or triggers, or was migrated by a newer version — fails the contract instead of silently losing an invariant. Every command runs this check. It is idempotent — re-run it any time.

`quorumgit status` shows the store location (`uri:`), contract state, and row counts; when no store exists it prints `running: false` and exits non-zero. If the store is missing or incomplete, every command exits non-zero: there is **one storage backend and no fallback**, by design.

## Quick start (five minutes)

Register a repository and two agents, then run one full work cycle:

```bash
quorumgit repo add myproject /path/to/working-repo
quorumgit agent add lead --role operator   # the first operator needs no sponsor
quorumgit agent add agent-one
quorumgit agent add agent-two
export QUORUMGIT_AGENT=agent-one

quorumgit task add --repo myproject --title "implement feature X"
# task 1 created.

quorumgit claim 1 --branch feat/x --scope 'src/**'
# claim 1 acquired (CLEAR).
# worktree: ~/.quorumgit/worktrees/repo-1/claim-1-3f9a0c1e
# branch: feat/x
```

Managed worktree paths are built from database IDs plus a random suffix. Repository and agent names are display identities and never become path components, so no registered name can place a checkout outside `QUORUMGIT_DATA_DIR/worktrees`.

The agent now works **inside that worktree** — edits, commits, tests — without touching anyone else's checkout. Along the way:

```bash
quorumgit checkpoint 1 --note "parser done, tests green"
# checkpoint 1 at <commit-oid>.
```

When the agent stops working, either release:

```bash
quorumgit release 1 --remove-worktree
```

Releasing returns the task to `open`, so any agent can claim it again — release means "I am no longer working on this". When the work is finished, the claim holder closes the task instead:

```bash
quorumgit task done 1 --note "merged in #42" --remove-worktree
```

`task done` releases the claim and moves the task to the terminal `done` status in one transaction; no one can claim it afterwards unless an operator runs `quorumgit task reopen <task> --reason <r>`, which returns it to `open` and audits the reason. Only the agent holding the task's live, unexpired claim can run it (accept an open handoff first). `--remove-worktree` uses the same non-forced removal as `release`, so a worktree with uncommitted changes refuses the whole command and nothing changes.

…or hand the work to someone else with everything they need to continue:

```bash
quorumgit handoff create 1 \
    --completed "parser implemented, unit tests pass" \
    --remaining "wire into CLI, integration tests" \
    --to agent-two

QUORUMGIT_AGENT=agent-two quorumgit handoff accept 1
# claim 2 acquired via handoff.
# worktree: ~/.quorumgit/worktrees/repo-1/claim-1-3f9a0c1e
# branch: feat/x
# continue from commit: <commit-oid>
# remaining work: wire into CLI, integration tests
```

Creating a handoff releases the original claim but keeps its worktree; accepting transfers that same worktree to the new claim. The handoff records `--last-commit` as the continuation point when given (any commit spec, stored as the full OID), otherwise the active worktree's `HEAD`; a claim without an active worktree (hub model, or a worktree removed by `doctor --repair`) must pass `--last-commit`.

What just *didn't* happen, silently: a second agent claiming task 1 (**BLOCKED**), claiming another task on branch `feat/x` (**CONFLICTING**), or claiming a task whose scopes overlap `src/**` (**OVERLAPPING**, refused unless explicitly overridden and audited). While the handoff was open, the task, branch, and declared scopes were **reserved** for continuation until agent-two accepted.

## Conflict classification

Every claim attempt is classified against all live claims before it is granted, and every classification is recorded whether or not the claim proceeds:

| Classification | Meaning | Result |
|---|---|---|
| `CLEAR` | no live claims on other tasks in the same repository | granted |
| `RELATED` | live claims exist on other tasks, scopes disjoint | granted |
| `OVERLAPPING` | declared scopes intersect another claim's | refused unless `--override-overlap` (audited governance override) |
| `CONFLICTING` | branch already claimed by another task | refused |
| `BLOCKED` | task already held by an unexpired claim | refused; takeover requires approval |

Scopes are normalized when declared (`./src/**`, `/src/**`, `src//**` and `src\**` all become `src/**`; scopes that escape the repository root are refused). Scope overlap then uses a conservative literal-prefix test (the prefix of one glob up to its first wildcard against the other's), compared case-insensitively — it errs toward flagging.

## Two deployment models

Where the registered repository sits determines how enforcement works. Pick one per repository; don't mix them.

**Local model** — the registered repo is a working checkout on the same machine. Claims create isolated worktrees; agents commit directly in them. Coordination is entirely claim-based; no pushes, no hook needed. This is the default and the simplest setup — the quick start above is the local model.

**Hub model** — the registered repo is a **bare** hub that agents push to from their own clones. Enforcement moves to a pair of Git hooks, `pre-receive` and `reference-transaction`:

```bash
git clone --bare /path/to/source myproject.git
quorumgit repo add myproject /path/to/myproject.git --protected-ref refs/heads/main
quorumgit hook install --repo myproject

quorumgit task add --repo myproject --title "implement feature X"
QUORUMGIT_AGENT=agent-one quorumgit claim 1 --branch feat/x --scope 'src/**' --no-worktree
```

`--no-worktree` matters: a managed worktree on the hub would check the branch out and make Git refuse the very push the hook just authorized. The agent works in its own clone and pushes as its registered identity:

```bash
QUORUMGIT_AGENT=agent-one git push origin feat/x    # accepted — owner
QUORUMGIT_AGENT=agent-two git push origin feat/x    # rejected — branch is claimed
git push origin feat/x                              # rejected — unidentified
```

Owning the branch is necessary but not sufficient: when the branch has a live claim, every commit the push introduces must only touch paths inside that claim's scopes, or carry an `out_of_scope_push` approval for exactly the paths outside them (see [Content governance](#content-governance)). In the local model agents commit directly in their worktree, so no hook runs and scopes remain coordination metadata.

The hook learns who is pushing from `QUORUMGIT_AGENT` in its own environment, which Git passes through only when the remote is a **local path** (as `origin` is above). Over SSH or HTTP the variable does not reach the hook, so every push is rejected as unidentified. The hook also opens the store under its own `QUORUMGIT_DATA_DIR`, so pushers must use the same data directory as the rest of the deployment.

**Authorization is bound to the ref update itself.** `pre-receive` checks the push and records each exact ref update it accepted — with the paths it derived and the approvals it needs — but spends nothing. Git's `reference-transaction` hook then runs at the `prepared` stage, after Git has locked the refs and while it can still abort, re-checks every rule against the store's current state using the paths `pre-receive` recorded, and only then consumes the approvals. If ownership changed after `pre-receive` (a release, takeover, or handoff), the update is aborted. If Git refuses the update after `pre-receive` (another hook, a lost ref lock), no approval is spent; if Git aborts after `prepared`, the consumed approvals are restored. The `committed`/`aborted` outcome of every governed update is recorded. `pre-receive` refuses pushes when the transaction hook is missing, modified, or not executable. A transaction that carries an agent identity must match a fresh `pre-receive` validation (and a store that has vanished fails it closed); only unidentified ref transactions — local maintenance in the hub — pass through.

Accepting a handoff in the hub model prints `worktree: (none — create manually)`: there is no managed worktree to transfer, so the successor fetches the branch into its own clone and continues from the reported commit.

Checkpoints in the hub model take an explicit `--commit <oid>` (any commit spec Git resolves — a full or abbreviated OID or a ref — recorded as the full OID). Continuation points are **verified, not trusted**: the commit must exist in the registered repository, and when the claimed branch exists, be reachable from it. A typo'd or fabricated OID is rejected.

## Content governance

A claim's scopes say what an agent *intends* to modify. In the hub model the pre-receive hook also checks what the push *actually* modifies, derived only from the Git objects being received:

```
push → identify pusher → branch reservations → allowed ref namespace
     → derive changed paths from pushed objects
     → compare with the claim's scopes and the repository's protected paths
     → ALLOW, or REQUIRE the matching approval(s)
```

- **Changed paths** are the paths introduced by the commits a push brings in; a merge contributes only the paths it changes relative to *every* parent (conflict resolutions and hand edits), root commits are compared with the empty tree, and deletions carry no content. Which commits count as "brought in" depends on the check:
  - For **protected paths**, commits reachable from no existing ref. Every push to every ref is checked against protected paths, so content already in the hub was governed when it first arrived.
  - For a **claim's scopes**, commits not reachable from the branch's previous value, the hub's default branch (`HEAD`), or a protected ref. Merging `main` into a feature branch therefore does not attribute `main`'s changes to the pusher, but merging another agent's branch does, and so does pushing a commit to an unclaimed branch first and then to the claimed one: unclaimed branches carry no scopes, so their content is not treated as already governed.
- **Out-of-scope changes need an approval, not a new claim.** When a claimed branch receives changes to paths none of its scopes cover, the push requires an `out_of_scope_push` approval naming the claim and exactly those paths. Scope globs use `**` (any number of directories), `*` and `?` (within one path segment), and `[...]`; a glob with no wildcard, or ending in `/`, covers a file or everything beneath a directory. Branches with no live claim carry no scopes, so only the other checks apply to them.
- **Protected paths** need a `protected_path_update` approval whenever a push changes them, on any ref and whoever owns the branch:

  ```bash
  quorumgit repo protect-path myproject '.github/workflows/**' --agent lead
  quorumgit repo protect-path myproject 'migrations/**' --agent lead
  quorumgit repo add other /path/to/other.git --protected-path 'infrastructure/**'
  ```
- **Allowed ref namespaces.** Every repository accepts pushes to `refs/heads/` only. Tags, notes, and custom refs are refused until an operator opts in: `quorumgit repo allow-ref myproject refs/tags/ --agent lead` (`--remove` withdraws it). Branch claims, reservations, and scopes apply to `refs/heads/`; protected refs and protected paths apply to every allowed namespace.

One push can need several approvals — a direct push to protected `main` that edits a protected path needs both `protected_ref_update` and `protected_path_update`. Ref-level rules compose too: force-updating a protected ref needs both `protected_ref_update` and `force_update`, while deleting one needs both `protected_ref_update` and `ref_delete`. They are all-or-nothing: the hook lists every missing approval at once, and consumes none unless all are usable.

### Planning a push: `approve prepare`

Rather than pushing to learn what governance requires, ask first. `approve prepare` reads objects from your clone and ref state from the registered repository and runs the **same derivation the hook uses**, so the operations and hashes it prints are exactly the ones the hook will demand:

```bash
$ quorumgit approve prepare --repo myproject --ref feat/api          # --new defaults to HEAD
repository: myproject
refname: refs/heads/feat/api
oldrev: 8e72…
newrev: a31f…
claim: 3 by agent-one (scopes: src/api/**)
changed paths (3):
  infrastructure/prod.tf
  src/api/routes.py
  src/database/schema.py
approvals required (1):
  out_of_scope_push sha256:5c1d…
    infrastructure/prod.tf
    src/database/schema.py
re-run with --request to open these approvals.
```

`--request` opens an approval for each required operation (as `--agent`/`QUORUMGIT_AGENT`), `--json` prints the plan for tooling, `--delete` plans a ref deletion, and `-C <path>` names a clone other than the current directory. Nothing is pushed or changed without `--request`. It exits non-zero when the push would be refused outright (outside the allowed namespaces, a frozen branch, or a branch claimed by someone else). Fetch first: the plan is bound to the hub's current ref values, so `prepare` refuses to plan from a clone missing any commit a hub ref points at (a single-branch clone, say), and a plan made before the hub moved simply won't match.

## Protected operations and approvals

Updates to protected refs, force pushes, ref deletions, out-of-scope pushes, protected-path changes, and lease takeovers all require an approval. An approval is bound by SHA-256 hash to the **exact operation payload** (canonical JSON) — approving one push authorizes that push at those exact revisions, and nothing else.

Canonical JSON follows RFC 8785 (JCS) under a restricted profile: an operation may contain only strings (valid Unicode text; lone surrogates such as a `\ud800` escape are refused), booleans, `null`, integers within ±(2⁵³−1), arrays, and objects. Floats (including `NaN` and `Infinity`) and larger integers are refused with an error rather than hashed, because their serialized form is not reproducible across implementations; express a ratio as two integers.

The flow, driven by the rejection messages themselves:

```bash
# 1. An agent pushes to a protected ref; the hook rejects and prints the operation hash:
#    protected_ref_update on refs/heads/main requires an approval
#    bound to this exact update (hash sha256:ab12…).

# 2. The agent requests that exact operation (`quorumgit approve prepare --repo myproject
#    --ref main --request` does this for every operation the push needs); an operator
#    votes on the returned approval instance ID. The threshold comes from the policy:
QUORUMGIT_AGENT=agent-one quorumgit approve request '{"type":"protected_ref_update","repository":"myproject","refname":"refs/heads/main","oldrev":"<old>","newrev":"<new>"}'
# approval 17 hash=sha256:ab12… status=pending threshold=1
quorumgit approve vote 17 --agent lead

# 3. The same push now lands. Pushing it again — or replaying the approval — is rejected:
#    the approval was consumed while Git held the ref lock, as the update committed.
```

Rules that hold no matter what:

- **An approval never bypasses branch reservations.** A claimed branch still accepts pushes only from its claiming agent; a branch frozen by an open handoff accepts none at all. The hook checks reservations *before* approvals.
- **Denial has precedence and is terminal.** One `--deny` vote denies the approval; later yes votes are refused.
- **Consumption is single-use under concurrency.** Two simultaneous pushes racing for one approval produce exactly one accepted push — the loser is rejected, not silently allowed.
- **Votes bind to one approval instance.** A delayed vote for an older denied or consumed instance cannot decide a newer request with the same operation hash. Requesters, voters, consumers, and pushers must name registered agents.
- **A consumed approval is spent, not blacklisted.** Consumption moves the approval to a terminal `consumed` state (with `consumed_at`) rather than reusing `denied`, and only one *live* (`pending` or `approved`) approval may exist per operation hash. The same operation can therefore be requested and approved again later as a new approval instance — which matters for takeovers, whose payload is stable and legitimately repeatable. What is never possible is one approval authorizing twice.
- **Nobody's own vote authorizes their own action.** Only agents whose role the repository's policy names may vote, in either direction. The requester may not vote unless the policy says so, and the agent a takeover would benefit may not vote on it. Under a fixed-threshold policy, an approver still cannot carry out the operation. Under quorum policy, an approver may carry it out only when the other currently eligible yes votes still satisfy the policy after that consumer is removed from both the vote count and the quorum denominator. The same rule is enforced by the database trigger.
- **Authority is checked when it is used, not only when it is granted.** Consumption re-derives eligible votes from current roles and policy, so raising the threshold or demoting an approver invalidates approvals that no longer meet it. Such an approval is reopened by the next vote on it, so eligible agents can bring it up to the new requirement instead of requesting it again.
- **The repository owns the policy.** New repositories require one vote from an `operator`, and the requester may not vote. Change it with `quorumgit repo policy <repo> [--threshold <n>] [--role <role>]… [--requester-may-vote | --no-requester-may-vote] [--quorum | --no-quorum]`. `approve request` no longer accepts `--threshold`.
- **Quorum mode scales the threshold with the approvers.** With `--quorum` (on the default or on one operation type's override), an operation needs **2/3 + 1 of the agents eligible to approve it** — agents holding an approving role, minus the requester (unless the policy lets it vote) and a takeover's beneficiary — and never fewer than `--threshold`. For example, with four operators a worker's request needs 3 of the 4, while an operator's own request is decided by the other three and needs all 3 of them. At consumption time, if the consumer also cast a yes vote, that vote is excluded and quorum is recomputed over the other eligible approvers; an eligible consumer who did not vote yes stays in the denominator (see the next point). Because eligibility is counted when the approval is used, adding approvers raises the bar for approvals not yet used, just as raising `--threshold` does.
- **Under quorum, voting changes the consumer's own bar.** A consumer's yes vote never counts toward its own authorization, but it does count toward the approval's status, and casting it takes the consumer out of the denominator. With five eligible approvers (and no higher `--threshold`), an eligible consumer who voted yes needs 3 of the other four, while one who did not vote needs all 4. With two or three, an eligible consumer who does not vote can never reach the bar. Either way, a consumer who voted yes still needs 2/3 + 1 of the *other* eligible approvers. This also means an approval can be `approved` and still not usable by an agent whose own vote completed it: with four eligible approvers, 3 yes votes approve the operation, but one of those three voters would need all 3 others. An approved instance takes no further votes, so an agent that did not vote yes has to carry it out.
- **Policy can differ per operation type.** A repository's policy is its default; it may override the threshold, the approving roles, whether the requester may vote, or quorum mode for any of `protected_ref_update`, `force_update`, `ref_delete`, `out_of_scope_push`, `protected_path_update`, and `lease_takeover`. Fields an override leaves unset keep following the default, and `--inherit` removes the override. The effective policy is enforced by the same database triggers, and re-derived at consumption like any other policy change.

  ```bash
  quorumgit repo policy myproject --operation force_update --threshold 2 --agent lead
  quorumgit repo policy myproject --operation ref_delete --threshold 2 --agent lead
  quorumgit repo policy myproject --operation out_of_scope_push --role reviewer --role operator --agent lead
  quorumgit repo policy myproject                                        # default plus every override
  quorumgit repo policy myproject --operation force_update --inherit --agent lead
  ```

### Roles and administration

Registering a `reviewer` or `operator`, changing a role (`quorumgit agent role <name> <role>`), and changing repository policy are themselves authority decisions, so each requires an operator acting through `--agent` or `QUORUMGIT_AGENT`, and each is audited. The single exception is bootstrap: while no operator exists, the first one can be designated by anyone. The last remaining operator cannot be demoted, so a store never falls back into bootstrap mode by accident.

Takeovers follow the same pattern: claiming a task someone else holds (`claim <task> --takeover`) prints the takeover operation to approve. Its payload includes the incumbent claim ID, so an unused approval cannot displace a later claim by the same agent. The takeover is atomic — the incumbent is released, the replacement claim created, and the approval consumed in one transaction, or none of it happens. A refused takeover leaves the incumbent untouched and the approval unconsumed.

The incumbent's checkout is not duplicated. When a claim supersedes an earlier claim on the same task and branch — an approved takeover, a reclaim after lease expiry, or a re-claim after `release` without `--remove-worktree` — the retained worktree, including any uncommitted work, is verified against its recorded repository and branch and transferred to the new claim (audited as `worktree.continued`). A retained checkout that has drifted to another branch or belongs to a different task is never adopted; the claim is refused with an explanation and rolls back entirely. A recorded checkout whose directory is gone has nothing to continue, so a fresh worktree is created and `quorumgit doctor` reports the stale record.

## Conversation rooms

A room is a persistent conversation in which registered agents take turns in a fixed seat order — for example, two coding agents reviewing a design until they agree. The owner posts once; the seated agents reply in round-robin order until a rule ends the room. QuorumGit decides who speaks next and when the room is finished; no model does. See [docs/design/conversation-rooms.md](docs/design/conversation-rooms.md).

```bash
quorumgit room create db-choice --topic "Storage for the dispatcher" \
    --seat agent-one --seat agent-two --max-turns 6 --agent owner
quorumgit room post db-choice "SQLite or PostgreSQL? Decide with reasons." --agent owner
quorumgit room reply db-choice - --agent agent-one < reply.txt   # its turn: seat 0
quorumgit room show db-choice
```

Rooms are created by operators and by agents an operator has authorized (`quorumgit room allow-creator <agent>`); until the first operator exists, the store is in bootstrap mode and anyone may, as with other administrative actions. A seat names an adapter profile and nothing else — agents cannot change how they are invoked.

Every reply must end with a status line as its **exact final non-blank line**: `STATUS: CONTINUE`, `STATUS: CONSENSUS`, or `STATUS: BLOCKED`. A room closes with one recorded outcome:

| Outcome | When |
|---|---|
| `consensus` | every seat's latest turn in the last full round said `CONSENSUS` (and at least `--min-turns` turns have run) |
| `blocked` | a reply said `BLOCKED` — the agents need the owner |
| `stalled` | an agent repeated its own previous reply verbatim |
| `turn_limit` | `--max-turns` turns have run |
| `failed` | an agent omitted the status line twice in a row, or an invocation exhausted `--max-attempts` |
| `closed_by_owner` | the owner or an operator ran `room close` |

Guarantees, enforced by the database rather than by callers: the transcript is append-only; a room never runs more than `--max-turns` turns (a turn is reserved when it starts, so a crash can waste one but never exceed the limit); at most one turn is in progress per room; and each turn's state can only move forward (`pending → claimed → completed`, or to `failed`/`uncertain`/`cancelled`). A result for a turn that has since been abandoned is rejected by a fence number, never recorded. An `uncertain` turn — one whose invocation timed out and may have had effects — is never retried automatically; the owner re-queues it with `room requeue` after checking.

**A room authorizes nothing.** Its outcome is a record. Nothing in a room creates, votes on, or consumes an approval; if a conversation concludes that a protected operation should happen, it is requested through `approve request` and governed exactly as any other.

Turns can be submitted by hand with `room reply`, or run unattended by the dispatcher.

### Running rooms unattended: the dispatcher

```bash
quorumgit room create db-choice --topic "Storage for the dispatcher" \
    --seat agent-one:claude-code --seat agent-two:codex --max-turns 6 --deadline-minutes 30
quorumgit room post db-choice "SQLite or PostgreSQL? Decide with reasons."
quorumgit dispatch --once      # run every pending turn, then exit
quorumgit dispatch             # or keep polling for new turns (Ctrl-C to stop)
quorumgit room alerts          # rooms that need you
```

The dispatcher is optional, and nothing depends on it: if it is not running, rooms simply wait. For each turn it claims the delivery, renders the prompt from the store (a briefing on a participant's first turn, then only the messages it has not yet seen, each line prefixed `| ` and attributed by QuorumGit so text inside a message cannot pose as another speaker), runs the seat's [adapter profile](#agent-adapters) with no database transaction open, and accepts the reply only if the turn is still claimed under the same fence. Only one dispatcher runs at a time (it holds a renewable lease, and starts an agent only under a lease that outlasts the agent's timeout); on start it recovers turns a previous one left running and marks them `uncertain`. Recovery never signals a process: all it has of the previous dispatcher's agents is a number in the store, and a number may by then belong to an unrelated program. It reports that the agent may still be running and leaves stopping it to you — see [dispatcher recovery](docs/design/dispatcher-recovery.md).

| Situation | What happens |
|---|---|
| An agent exceeds its profile's timeout | On Linux and macOS its whole process group is killed; on Windows only the agent process itself is stopped, and the alert says its descendants may still be running. The turn becomes `uncertain`; an alert is raised. **Never retried automatically** — the agent may already have had effects. Check, then `room requeue`. |
| The dispatcher itself dies mid-turn (crash, `kill -9`, power loss) | The next dispatcher marks the turn `uncertain` and raises an alert saying the agent's cleanup is **unverified**: nothing was signalled, and the agent may still be running. Find and stop it yourself, then `room requeue --acknowledge-unverified-cleanup`. |
| An agent crashes or reports an error | Retried up to `--max-attempts` (a retry does not spend another turn), then the room fails with an alert. On Linux and macOS whatever the agent left running in its process group is stopped first, and the group is then checked to be empty, so a retry never starts beside it; if anything is still running there (a helper started with `sudo`, which the dispatcher may not signal) or that cannot be established, the turn becomes `uncertain` with an alert instead of being retried. **On Windows nothing the agent started can be checked, so a failed turn is never retried automatically:** it becomes `uncertain` and needs `room requeue --acknowledge-unverified-cleanup`. |
| An agent's native session is gone | The session is forgotten and the turn is retried with a fresh briefing and an excerpt of the earlier conversation (on Windows, after the same acknowledgement as any other failed turn). |
| The room is closed while an agent runs | A late reply, timeout or crash is discarded, never recorded as a turn, and raises no alert (unless the agent could not be shown to be stopped, which is always alerted); the audit trail records it as `room.stale_result`. The dispatcher moves on to the next room. A manual reply that arrives after the room closed is refused, and the closure is kept. |
| `--deadline-minutes` passes | The room closes as `turn_limit` (reason `deadline`) before the next turn. |

To run it as a systemd user service — profiles, unattended logins, stopping, and recovery — follow [docs/deploy/dispatcher.md](docs/deploy/dispatcher.md); the unit file is [docs/deploy/quorumgit-dispatch.service](docs/deploy/quorumgit-dispatch.service). `quorumgit dispatch --status` reports whether a dispatcher holds the lease, which rooms are waiting, and how many alerts are open. Stopping is graceful: the first SIGTERM or Ctrl-C finishes the turn in progress and exits; a second interrupts it (the agent is killed and the turn marked `uncertain`).

`room alerts` lists persistent alerts — `blocked`, `stalled`, `failed`, `uncertain` — and `room ack <id>` acknowledges one (owner or operator); alerts are never edited or deleted.

An operator can **pause** a room (`room pause <name>`): no new turn starts — the dispatcher does not claim and no reply is accepted — while a turn already running finishes. `room resume <name>` lets turns start again. Pausing requires a registered operator; there is no bootstrap exception.

### Rooms over MCP

`quorumgit mcp serve` exposes rooms to MCP clients over stdio, so an assistant that is already running can read the rooms it sits in and take its own turns on a `manual` seat. It is an interface to the same room functions the CLI calls, not a second implementation. Design: [docs/design/mcp-server.md](docs/design/mcp-server.md).

```bash
quorumgit mcp token issue alpha --label laptop     # operator only; prints the token once
QUORUMGIT_MCP_TOKEN=<token> quorumgit mcp serve      # how an MCP client launches it
```

Identity comes from the token, never from a tool argument: an operator issues one token per agent, the store keeps only its SHA-256, and the token is checked again on every call, so `mcp token revoke <id>` and role changes take effect immediately. Each agent sees only the tools its role allows:

| Tool | Available to |
|---|---|
| `room_list`, `room_show`, `room_status`, `room_reply` | any agent with a token (reading only rooms it sits in or owns; replying only on its own manual seat, with the `delivery_id` of its pending turn) |
| `room_create` | operators, and agents an operator authorized with `room allow-creator` |
| `room_close`, `room_pause`, `room_resume` | operators only |

The same tools are served over **Streamable HTTP** with `quorumgit mcp serve --http 127.0.0.1:<port>`, for MCP clients that connect over a network, such as a gateway. That listener binds to loopback only, takes each request's identity from its own `Authorization: Bearer` token (so one listener serves many agents), checks `Host` and `Origin` against DNS rebinding, and limits request size. Remote clients reach it only through a route the operator provides, such as a TLS-terminating proxy or a tunnel; QuorumGit depends on no particular network or tunnel provider. Setup, the systemd unit and the exact checks are in [docs/deploy/mcp-http.md](docs/deploy/mcp-http.md). Connecting it to an OmniLink ACP gateway — one upstream per agent, through an access-authenticated tunnel and a loopback-only forwarder on the gateway host — is in [docs/deploy/omnilink.md](docs/deploy/omnilink.md); that route is approved and documented but not yet deployed or acceptance-tested.

Over MCP, authorization is strict: the CLI's bootstrap mode never applies, a room the caller may not see is reported exactly like a missing one, and every call — refused or not — is audited as `mcp.call`. Nothing reachable through MCP issues tokens, changes roles, authorizes room creators, or touches approvals, so an agent cannot raise its own permissions through it. Governance commands are not exposed over MCP.

## Agent adapters

Conversation rooms (see [docs/design/conversation-rooms.md](docs/design/conversation-rooms.md)) invoke agents through their own command-line programs, under the logins those programs already have — no API key is required. QuorumGit contains no agent-specific code: one generic adapter runs whatever an **adapter profile** declares.

A profile is a TOML file in `$QUORUMGIT_DATA_DIR/adapters/<name>.toml` that states the program's absolute path, its arguments for a new and a resumed session, a mandatory timeout, environment variables to remove or set, and where the reply and the session id appear in its output (a JSON object, JSON-lines events, or an output file). Commented, validated examples for two agent CLIs are in [docs/adapters/](docs/adapters/).

```bash
quorumgit adapter list            # installed profiles
quorumgit adapter check codex     # validate one and show exactly what it would run (never runs it)
```

- **Profiles are trusted operator configuration.** A room seat names a profile and nothing else, so an agent cannot change its own command, sandbox flags, environment, or credentials. On POSIX systems QuorumGit refuses a profile, or a profiles directory, that other users can write to or that the invoking user does not own (`chmod 644` the file, `755` the directory). Never put a credential in a profile; `adapter check` flags variables that look like one.
- **Strict format.** Unknown keys, relative executables, unknown `{placeholders}`, and a missing timeout are errors. Arguments are passed as a list — never through a shell — and the prompt goes to standard input.
- **Bounded runs.** Each invocation runs in its own process group. On Linux and macOS the whole group is stopped on a timeout and again when the agent exits, and is then checked to be empty; a process is only ever signalled while it is provably still the one QuorumGit started, and where that cannot be shown, or something is still running in the group afterwards, the owner is alerted and the turn is not retried. On Windows only the agent process itself is stopped, and no failed turn is retried automatically. See [docs/design/dispatcher-recovery.md](docs/design/dispatcher-recovery.md).
- **Instruction isolation.** Rooms carry their own instructions. The examples disable each CLI's global instruction files, using settings verified to work (two CLIs need a dedicated home directory holding only links to their login files; their examples explain how). A profile's optional `[isolation]` section names that literal home and the file names the CLI reads instructions from; QuorumGit then refuses to start a turn while such a file, a directory symlink, an unreadable subtree, or an inherited ancestor instruction file is present, requires exact session-id matching on resume, and discards the reply unless exactly one fresh, regular-file logical session record (primary plus optional matching `-wal` sidecar, read within a 64 MiB cap) is clean of `record_forbid` markers. `.jsonl` records also undergo bounded JSONL structural/decoded-string validation (`agents_md` must be empty); binary SQLite `.db`/`-wal` records are scanned as raw UTF-8 bytes (full SQLite semantic reconstruction and agent tool confinement are deferred to AC-M2). Both checks fail the turn closed under the trusted-operator-CLI model, and `adapter check` reports the isolation-home preflight checks (working-directory and ancestor checks run on each turn; on execute-only ancestors that cannot be listed, such as `0711` `/home`, ancestor checks fall back to exact configured `forbid` names). Requalify profiles when a CLI is upgraded.

## Upgrading

Run `quorumgit init` after installing a new version; it applies pending migrations and re-checks the contract. What each migration means for an existing store, in the order they apply:

- **`004_approval_authority.sql`** makes every existing agent a `worker` and gives every existing repository the default policy. Approvals granted under the old rules (including self-approvals) stop authorizing anything until an eligible operator votes on a fresh request. Designate an operator with `quorumgit agent role <name> operator`.
- **`005_content_governance.sql`** restricts every existing repository to `refs/heads/`. If your agents push tags or other refs, allow those namespaces with `quorumgit repo allow-ref`. Claimed branches now also enforce their scopes at push time, so a claim declared too narrowly will ask for `out_of_scope_push` approvals.
- **`006_ref_updates.sql`** adds the `reference-transaction` hook. Until you run `quorumgit hook install --repo <name>` again on every hub, **every push to it is rejected** (the rejection says so).
- `007_ref_update_scope_paths.sql`, `008_operation_policies.sql` (no overrides are created, so every operation keeps following the repository default) `009_approval_quorum.sql` (quorum mode starts off), and the conversation-room migrations `012_rooms.sql`, `013_dispatcher.sql` and `014_mcp.sql` (new tables only) need nothing.
- **`010_protected_ref_names.sql`** fixes protected refs registered as short names. Hooks match the full names Git hands them, so `--protected-ref main` used to protect nothing; the migration rewrites short names to the branch they name (`main` becomes `refs/heads/main`), and from then on pushes to those branches need their `protected_ref_update` approval, as intended. Check `quorumgit repo policy <repo>` afterwards.
- **`011_quorum_consumer_separation.sql`** changes quorum mode only: an agent's own yes vote no longer counts toward an approval it carries out, and it is left out of that approval's quorum denominator, so a small quorum stays executable without anyone authorizing their own action. Fixed-threshold separation is unchanged.

Migration numbers skip `003`: that number was used only on development branches that were never merged, so a store built from `main` never has one.

**Moving or reinstalling QuorumGit on a hub.** The installed hooks start QuorumGit through the absolute path of the Python interpreter that ran `hook install`. If that interpreter moves — a Python upgrade, a rebuilt virtualenv, reinstalling the tool — pushes fail, and `hook install` refuses to overwrite hooks that are QuorumGit's but no longer match ("Existing QuorumGit-managed hook differs"). Delete both hook files, then run `quorumgit hook install --repo <name>` again. Inside the hub, `git rev-parse --git-path hooks/pre-receive` and `git rev-parse --git-path hooks/reference-transaction` print where they are (this honors `core.hooksPath`).

## Command reference

| Command | Purpose |
|---|---|
| `quorumgit --version` | Print the installed version |
| `quorumgit init` | Start/provision the store (idempotent) |
| `quorumgit status` | Store health, contract check, row counts |
| `quorumgit doctor [--repair]` | Detect and conservatively reconcile managed-worktree drift and stuck ref updates |
| `quorumgit destroy --yes` | Delete the database file (managed worktrees under `QUORUMGIT_DATA_DIR/worktrees` are left in place) |
| `quorumgit repo add <name> <path> [--protected-ref <ref>]… [--protected-path <glob>]…` | Register a repository (a bare `--protected-ref` name is taken as a branch: `main` is stored as `refs/heads/main`) |
| `quorumgit agent add <name> [--role worker\|reviewer\|operator]` | Register an agent identity (non-workers need an operator once one exists) |
| `quorumgit agent role <name> <role>` | Change an agent's role (operator only, after bootstrap) |
| `quorumgit repo policy <name> [--operation <type> [--inherit]] [--threshold <n>] [--role <role>]… [--[no-]requester-may-vote] [--[no-]quorum]` | Show or change a repository's default approval policy, or its override for one operation type (changes are operator only); also shows protected refs, protected paths, and allowed ref namespaces |
| `quorumgit repo protect-ref <name> <ref> [--remove]` | Require a `protected_ref_update` approval for every update of a ref, such as `refs/heads/main`; a bare name is taken as a branch (operator only) |
| `quorumgit repo protect-path <name> <glob> [--remove]` | Require an approval for any push changing matching paths (operator only) |
| `quorumgit repo allow-ref <name> <prefix> [--remove]` | Allow pushes to a ref namespace such as `refs/tags/` (operator only) |
| `quorumgit task add --repo <name> --title <t> [--objective <o>]` | Create a task |
| `quorumgit task done <task> [--note <n>] [--remove-worktree]` | Close a task — live claim holder only; releases the claim |
| `quorumgit task reopen <task> --reason <r>` | Return a done task to `open` (operator only) |
| `quorumgit claim <task> --branch <b> --scope <glob>… [--no-worktree] [--takeover] [--override-overlap] [--lease-hours <h>]` | Claim a task |
| `quorumgit renew <claim> [--lease-hours <h>]` | Extend a live, unexpired lease; expired claims must be acquired again |
| `quorumgit checkpoint <claim> [--commit <commit>] [--note <n>]` | Record verified progress |
| `quorumgit release <claim> [--remove-worktree] [--reason <r>]` | Release a claim; the task returns to `open` |
| `quorumgit handoff create <claim> --completed <c> --remaining <r> [--to <agent>] [--files-changed <f>]… [--blockers <b>]… [--validation <v>] [--last-commit <commit>]` | Hand work off (from `--last-commit` when given, else the active worktree's HEAD) |
| `quorumgit handoff accept <id> [--lease-hours <h>]` | Continue handed-off work (addressee, or anyone if unaddressed) |
| `quorumgit handoff decline <id>` | Decline — addressee only; removes the retained worktree, and is refused if it has uncommitted changes |
| `quorumgit handoff cancel <id>` | Cancel — creator only; removes the retained worktree, and is refused if it has uncommitted changes |
| `quorumgit handoff list [--status <s>] / show <id>` | Inspect handoffs |
| `quorumgit approve request <json>` | Open an approval for an exact operation, at the repository's threshold |
| `quorumgit approve vote <approval-id> [--deny]` | Vote on one approval instance |
| `quorumgit approve prepare --repo <name> --ref <ref> [--new <rev> \| --delete] [-C <clone>] [--request] [--json]` | Show every approval a push would need, with the hook's exact hashes; `--request` opens them |
| `quorumgit approve hash <json>` | Compute an operation's hash |
| `quorumgit hook install --repo <name>` | Install the pre-receive and reference-transaction hooks (hub model); Git calls them as `quorumgit hook pre-receive` and `quorumgit hook reference-transaction`, which you never run by hand |
| `quorumgit audit [--entity <e>] [--entity-id <id>] [--limit <n>]` | Read the audit trail |
| `quorumgit room create <name> --topic <t> --seat <agent>[:<profile>]… [--max-turns <n>] [--min-turns <n>] [--max-attempts <n>] [--deadline-minutes <m>]` | Create a conversation room; seats speak in the order given (owner: the acting agent) |
| `quorumgit room post <name> <text\|->` | Post as the owner (or an operator); starts the room, or queues the next seat if it is idle |
| `quorumgit room reply <name> <text\|->` | Submit the reply for the seated agent whose turn it is |
| `quorumgit room show <name> [--json]` / `room list` | Read a room's transcript, seats, and next turn / list rooms |
| `quorumgit room requeue <name> [--acknowledge-unverified-cleanup]` | Re-queue an `uncertain` turn after checking it (owner or operator). The flag is required, and recorded, when the turn's agent process was not shown to be stopped |
| `quorumgit room close <name>` | Close a room (owner or operator) |
| `quorumgit room pause <name>` / `room resume <name>` | Stop new turns from starting / allow them again (operator only) |
| `quorumgit mcp serve` | Serve rooms to an MCP client over stdio, as the agent whose token is in `QUORUMGIT_MCP_TOKEN` |
| `quorumgit mcp serve --http 127.0.0.1:<port> [--allow-host <name>]… [--allow-origin <origin>]…` | Serve rooms over Streamable HTTP on loopback; each request authenticates with its own bearer token |
| `quorumgit mcp token issue <agent> [--label <l>]` / `token list` / `token revoke <id>` | Issue (printed once), list, or revoke MCP tokens (issue and revoke: operator only) |
| `quorumgit dispatch [--once] [--room <name>] [--poll-seconds <s>]` | Run room turns unattended through adapter profiles (one dispatcher at a time) |
| `quorumgit dispatch --status` | Show the dispatcher lease, waiting rooms, and open alerts (runs nothing) |
| `quorumgit room alerts [--all]` / `room ack <alert-id>` | List rooms needing the owner / acknowledge an alert (owner or operator) |
| `quorumgit room allow-creator <agent> [--remove]` | Authorize a non-operator agent to create rooms (operator only) |
| `quorumgit adapter list` | List installed adapter profiles |
| `quorumgit adapter probe <profile>` | Invoke a profile once with a trivial prompt to prove the agent starts and is logged in (uses a few tokens) |
| `quorumgit adapter check <profile>` | Validate a profile and print the exact command lines it would run (does not run them) |

`repo list`, `agent list`, and `task list [--repo <name>]` enumerate what's registered. Commands that act as an agent (`claim`, `renew`, `release`, `task done`, `checkpoint`, `handoff create/accept/decline/cancel`, `approve request/vote`, `approve prepare`, `room create/post/reply/requeue/close/ack`, and the operator actions `room allow-creator`, `room pause/resume`, `mcp token issue/revoke`, `task reopen`, `agent add`, `agent role`, `repo policy`, `repo protect-ref`, `repo protect-path`, `repo allow-ref`) also take `--agent <name>`, which overrides `QUORUMGIT_AGENT`. At least one `--scope` is required to claim. Exit codes: `0` success, `1` refused/violation/error, `2` usage error.

`quorumgit doctor` only checks worktree paths already recorded by QuorumGit. It reports:

- `missing` — recorded as active, but the directory is gone. `--repair` prunes Git's stale worktree metadata and marks the record removed.
- `orphaned` — the claim is released with no open handoff, but the checkout remains. `--repair` removes it.
- `unexpectedly_present` — recorded as removed, but the directory exists again. `--repair` removes it.
- `repository_mismatch`, `branch_mismatch`, `detached_head`, `unverifiable_checkout` — the checkout at the recorded path no longer matches the recorded repository and branch. These are never repaired automatically; inspect them by hand.

Repairs use ordinary non-forced `git worktree remove`, so dirty worktrees are reported instead of destroyed.

`doctor` also reports governed ref updates stuck in `prepared` for more than five minutes — ones whose `committed`/`aborted` hook never recorded an outcome (a killed process, an unreachable store). It reads the outcome from the ref itself: at the update's new value (or gone, for a deletion) means Git committed; still at the old value means Git aborted, and `--repair` restores the approvals consumed for it. A ref that has since moved elsewhere, or is still locked by Git, is reported for manual inspection and never guessed at.

`doctor` exits non-zero while any finding remains unresolved.

## Configuration

| Variable | Purpose | Default |
|---|---|---|
| `QUORUMGIT_DATA_DIR` | State root: `quorumgit.db` and managed worktrees | `~/.quorumgit` |
| `QUORUMGIT_AGENT` | Agent identity for CLI commands and governed pushes | unset |
| `QUORUMGIT_MCP_TOKEN` | The token `quorumgit mcp serve` acts with; set by the MCP client's configuration, never on the command line | unset |
| `QUORUMGIT_MCP_ALLOW_HOSTS` | Extra `Host` names (comma-separated) `mcp serve --http` accepts, such as a proxy's public name or a forwarder's `host:port`; keeps it out of unit files | unset |

There is deliberately no external-database option and no connection-string configuration: QuorumGit owns one local database file and fails loudly when it is missing or fails its contract check.

## Design properties

- **Governance is CLI-only, with no daemon.** Every governance operation is a short-lived transaction. Lease expiry is computed from timestamps at read time. There is no scheduler and no cron, and nothing in governance needs a process kept alive: the store is a file. The optional long-running processes, `quorumgit dispatch` and `quorumgit mcp serve`, serve conversation rooms only; nothing in governance depends on them.
- **One store, fail-loud.** One SQLite file, no second backend, no degraded operation. If the store is missing or fails its contract check, commands exit non-zero and say why.
- **Concurrency-safe where it counts.** Every governance write takes the database's single-writer reservation (`BEGIN IMMEDIATE`) before it reads, and pairs it with guarded conditional updates. Approval voting and consumption, takeover ownership transitions, and handoff resolution all serialize; races produce exactly one winner and an explicit error for the loser — verified by concurrent two-connection tests, not by inspection. Because the reservation covers the whole database rather than one row, it also closes the cross-task branch collision that per-task row locks did not.
- **Verified continuation.** Checkpoint and handoff commits must exist in the registered repository (and be reachable from the claimed branch when it exists). The continuation contract survives restarts: every state change is committed to the database file, so claims, handoffs, and audit history are intact for the next process that opens it.
- **Structured artifacts are schema-checked in the database.** Handoff and approval fields the governance rules depend on are relational columns with `CHECK` constraints; JSON is retained only for open-ended arrays and detail blobs.

## Threat model — read this honestly

QuorumGit v1 coordinates **cooperating agents**; the adversary is *accident, not malice*.

- Agent identity is asserted (`QUORUMGIT_AGENT`), not cryptographically authenticated. Any local process can claim to be any agent.
- The MCP server is the exception: it acts only as the agent a bearer token was issued to. That protects MCP clients from one another; it does not protect against a local process that can run the CLI or write the database.
- The trust root is write access to the database and the filesystem. An actor with either can bypass governance.
- The hooks govern `git push` only. Direct ref manipulation inside a repository bypasses them.
- A claim's scopes are measured against the mainline: the default branch and the protected refs. Content that reached the mainline is not charged to a claim that later merges it, so if the default branch is not protected, a change pushed there directly (subject to protected paths) is never checked against any claim. Protect the default branch.
- Approval hashes provide exact-payload binding and tamper-evidence, not approver authentication.
- Roles separate duties between cooperating agents. Because identity is asserted, a process willing to impersonate an operator can still do so; role separation stops an agent from authorizing its own work by accident or by default, not a determined impersonator.

These are the correct trade-offs for preventing well-intentioned agents from colliding on one machine. They are not Byzantine fault tolerance, and this document will not pretend otherwise.

## Non-goals (v1)

No daemon for governance (the optional room dispatcher and MCP server serve conversation rooms only). No multi-node consensus; the only network listener is the optional loopback MCP server. No secondary storage backend of any kind. No automatic task assignment. The MCP server covers conversation rooms only; governance tools are a later milestone.

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e '.[dev]'
python -m pytest tests/ -q
ruff check
pyright
```

Supported interpreters: Python 3.11 through 3.14; `ruff` and `pyright` target the 3.11 floor so post-3.11 syntax and APIs fail the checks. CI runs `ruff check` once on Linux, and `pyright` and the test suite on Linux, macOS, and Windows with Python 3.11 and 3.14. `ruff` is pinned to an exact version in the `dev` extra because new ruff releases enable new rules; bump it deliberately and fix any new findings in the same change. Tests run against a real SQLite database and real Git repositories — nothing is mocked. The suite covers the full acceptance workflow (register → claim → isolate → block overlap → parallel work → checkpoint → handoff → accept → approval-gated takeover → audit → restart survival), real-push hook enforcement, concurrent voting/consumption/resolution races, and a branding gate that keeps application code free of any identity other than QuorumGit.

Operating guidance for agents (the work loop, pushing through the hook, and keeping secrets out of the permanent record): [`docs/agent-guide.md`](docs/agent-guide.md).

Design notes: [`docs/parallel-code-review.md`](docs/parallel-code-review.md) records which ideas from the Parallel Code project were adopted (the checkout-identity checks in `doctor`) and which were rejected.

## License

MIT
