# Dispatcher recovery

Status: **ticket 1 of the recovery hardening** (migration `015_room_workers.sql`).
This ticket removes unsafe behaviour. It does **not** yet clean up orphaned
agents; that is separate, later work (below).

## The rule

> Preventing the termination of an unrelated process takes precedence over
> cleaning up an orphaned agent.

A process number is not an identity. Once a process has exited and been
collected, the operating system may give its number to anything. Comparing a
start time and then signalling by number does not fix this: the process can
change between the comparison and the signal. So a number may be signalled
only while something makes it impossible for it to have changed hands, and
wherever that cannot be established QuorumGit does not signal: it reports.

## What changed

| Before | Now |
|---|---|
| On start, the dispatcher killed the process group whose number the previous dispatcher had stored on the delivery. | Recovery sends no signal, on any platform. `adapters.kill_process_group` and `adapters.boot_time` are removed. |
| The stored number stayed on the delivery across retries and re-queues, so a later recovery could act on a number from an earlier attempt. | Each agent process has its own record (`room_workers`), keyed by the claim's fence and a random marker that is never reused. A new claim clears the old column, which is no longer read. |
| A "same boot" guard was meant to prevent killing a reused number. It compared against a timestamp every claim refreshes, and existed only on Linux. | No guard is needed: nothing is signalled. |
| A turn whose room was closed after its dispatcher died was never examined, so its agent ran on unreported. | Recovery walks worker records, not deliveries: a worker whose delivery was cancelled is still settled and alerted. |
| A delivery that changed while recovery ran aborted the dispatcher's start. | Each worker is settled in one transaction that re-reads it; a change is recorded as `room.stale_result` and recovery continues. |
| On a timeout, the agent's process group was sent SIGTERM, the agent was collected, and the group number was then sent SIGKILL. After the collection that number could belong to another process group. | Every signal is sent while the agent is still uncollected, and so still pins its number. A process already collected is never signalled. |
| The version probe signalled a process group after collecting its leader. | The same rule applies there. |
| A dispatcher that had lost its lease could still start an agent. | The lease is checked in the claim's transaction, again immediately before the process is created (and must outlast the agent's timeout), and again when the process is recorded; an agent started as the lease is lost is stopped at once by the dispatcher that started it. |
| The timeout clock started after the dispatcher had recorded the process. | It starts when the process exists; nothing done in between extends it. |

## Worker records

`room_workers` holds one row per agent process, written in the claim's
transaction before the process exists:

```
launching ──▶ running ──▶ ended (cleanup: complete | unverified)
     └──────────────────▶ ended
```

`cleanup` is what the dispatcher that started the process could itself
establish:

- `complete`: the process was never started; or it exited and was collected
  by that dispatcher; or that dispatcher killed its whole process group while
  still holding it uncollected.
- `unverified`: anything else. Every worker settled by recovery is
  `unverified`, whatever it finds: a legacy claim with no record, a record
  with no process, a record from another host, boot or process namespace, a
  malformed record, and a record whose process appears to be running are all
  treated the same way.

The host, boot, namespace, process number and start time on a record are
evidence for the person reading the alert. No code path signals a process
because of them, and none concludes from them that a process has stopped (a
cloned machine id or a shared kernel would make that conclusion wrong).

The schema enforces the record's integrity: it can only be opened for a
current claim, its identity cannot be changed, an ended record is final, and
rows are never deleted. Updates must name the exact invocation marker.

## What the owner sees and does

- A turn left behind by a dead dispatcher becomes `uncertain`, with an alert
  whose detail carries `cleanup: unverified`, the worker record, and
  `requeue_requires_acknowledgement: true`. The audit trail has one
  `room.worker_recovered` event per worker, with `signalled: false`.
- A turn with unverified cleanup is **never retried automatically**, whatever
  its attempt count.
- `quorumgit room requeue <room>` is refused until the owner or an operator
  passes `--acknowledge-unverified-cleanup`. The acknowledgement is stored on
  the worker record, once, with who gave it, and appears in the
  `room.requeued` audit event.

## Limitations of this ticket

These are deliberate, and each is reported rather than papered over.

1. **Orphans are not cleaned up.** After a dispatcher is killed outright, its
   agent keeps running until it finishes or a person stops it. Recovery tells
   the owner; it does not act.
2. **After a reboot the acknowledgement is still required.** Nothing can be
   running, but ticket 1 does not conclude that from a boot identifier.
3. **Descendants that leave the process group are not seen.** `complete`
   speaks for the agent's process group. A descendant that started its own
   session is outside it, and is neither stopped nor reported.
4. **Windows: descendants are not stopped at all.** Windows finds a process's
   descendants only by parent-process number, which is bound to nothing. On a
   timeout or interruption only the agent process itself is terminated,
   through the handle the dispatcher holds; the turn's cleanup is recorded as
   `unverified` and the alert says its descendants may still be running. This
   is a reduction in cleanup on Windows compared with the previous
   `taskkill /T`, made because that tree walk ends in a kill by number.
5. **macOS before Python 3.13 has no `os.waitid`.** The timeout path there
   cannot observe the agent's exit without collecting it, so it waits the
   full grace period (5 s) before the final SIGKILL when other group members
   linger. It is slower, not less safe.
6. **A dispatcher frozen for longer than its lease, between the last lease
   check and creating the process, can still start an agent after a
   successor has taken over.** The window is two adjacent statements; the
   agent is then stopped when the dispatcher tries to record it. Closing the
   window entirely needs the agent's side to enforce the lease.

## Not in this ticket

Orphan cleanup needs a mechanism that *owns* the agent rather than remembers
its number: one supervisor process per invocation, holding the agent
uncollected, with a lifeline to the dispatcher and its own deadline; on
Windows a job object. Feasibility experiments for both ran on disposable
processes in isolated CI runners and are recorded in
[../qualification/recovery-ticket-1/](../qualification/recovery-ticket-1/README.md).
None of it is implemented here, and recovery signalling stays off on every
platform until its mechanism has been qualified independently.
