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
| "Not collected by this code" was taken to mean "still uncollected". With SIGCHLD ignored the kernel collects a child by itself, and other code in the process can too; the number was then signalled anyway. | The kernel is asked, without collecting, immediately before each signal (see [When a number may be signalled](#when-a-number-may-be-signalled)). If the child is not this process's own, or would not stay uncollected, nothing is sent and nothing is waited for. |
| An agent that exited was collected at once. What it had left running in its process group was not noticed, was recorded as `complete`, and a retry could start beside it. | On Linux and macOS an exited agent is held uncollected while what is left of its group is stopped; only then is it collected. Where that cannot be done under the rule, cleanup is `unverified`: an alert, and no automatic retry. |
| A group signal that was sent was taken to mean the group had stopped. A group signal succeeds if it reaches any one member and skips, without an error, members the dispatcher may not signal (an agent's `sudo` helper, running as another user). Such a helper survived, the cleanup was recorded as `complete`, and a retry could start beside it. | After the last signal the group is listed, while the uncollected agent still pins its number, until nothing is seen running in it (see [When a group counts as stopped](#when-a-group-counts-as-stopped)). If something is, or the group cannot be listed, cleanup is `unverified`. |
| On Windows, an agent that exited by itself was recorded as `complete` although nothing it started could be checked, so a failed turn was retried beside whatever it had left running. | Recorded as `unverified`: a failed turn becomes `uncertain`, is not retried automatically, and needs the acknowledgement. |
| Recovery settled whatever it found without checking the lease, so a dispatcher whose lease had been taken over could mark its successor's running agent as left behind. | Each settlement checks the lease inside its own transaction; without it the dispatcher stops and changes nothing. |
| The version probe signalled a process group after collecting its leader. | The same rule applies there. |
| A dispatcher that had lost its lease could still start an agent. | The lease is checked in the claim's transaction, again immediately before the process is created (and must outlast the agent's timeout), and again when the process is recorded; an agent started as the lease is lost is stopped at once by the dispatcher that started it. |
| The timeout clock started after the dispatcher had recorded the process. | It starts when the process exists; nothing done in between extends it. |

## When a number may be signalled

`adapters.kill_group` is the only code that signals a process group, and it
signals only a child it can show it still holds. All of these must be true
immediately before each signal:

1. The process has not been collected through its `Popen` object.
2. SIGCHLD is at its default in the dispatcher. If it is ignored, the kernel
   collects a child the moment it exits; if it is handled, the handler may.
   In both cases the number could be released between the check and the
   signal, so the answer is no even for a child that is still running.
3. The kernel, asked with `waitid(..., WNOWAIT | WNOHANG)`, says the process
   is this process's child, running or exited. This collects nothing. "No
   such child" means the number is no longer the dispatcher's, whoever
   collected it. macOS before Python 3.13 has no `os.waitid`; the same call
   is made through the C library.

After the last signal the same question is asked once more. `kill_group`
reports the group as contained only if the answer is still yes, which shows
it was yes for every signal. Otherwise it reports "not contained", sends
nothing further, and does not wait for the process.

A dispatcher that could not satisfy 2 or 3 does not start agents at all: it
refuses to run, and refuses each turn, with the reason.

## When a group counts as stopped

Sending the signals does not show that the group stopped. `killpg` succeeds
when it reaches any one member, and it skips members the caller may not
signal without reporting anything; on macOS it also answers "not permitted"
both for a group with only exited members and for one whose running members
all belong to someone else. So the signals' results are not used. After the
final signal, and while the uncollected agent still pins the group number,
`kill_group` lists the group until nothing is seen running in it, for at
most 5 seconds:

- **Linux:** every `/proc/<pid>/stat` whose group is the agent's. A process
  whose first thread has exited is shown there as a zombie while its other
  threads run, so its threads are checked too. `/proc` is not trusted, and
  the answer is "cannot tell", if it is mounted with `hidepid` (which hides
  other users' processes, exactly the ones a signal cannot reach), is not a
  process listing, or describes a different set of processes than the
  dispatcher's own.
- **macOS:** `/bin/ps -A`, which lists every user's processes.
- **Elsewhere:** no listing has been qualified; the answer is "cannot tell".

The agent itself must appear in the listing (exited or not); if it does not,
the listing is not of the agent's group and the answer is "cannot tell".

The group is reported as contained only if a listing showed nothing running
and the agent was still held afterwards. Otherwise the cleanup is
`unverified`. Nothing more is signalled: a member that survived is reported
to the owner, not pursued. If even the agent is still running after the final
signal it is not waited for.

## Worker records

`room_workers` holds one row per agent process, written in the claim's
transaction before the process exists:

```
launching ──▶ running ──▶ ended (cleanup: complete | unverified)
     └──────────────────▶ ended
```

`cleanup` is what the dispatcher that started the process could itself
establish:

- `complete`: the process was never started; or that dispatcher signalled
  its whole process group while still holding it uncollected, after it
  exited by itself or on a timeout or interruption, and then saw nothing
  left running in the group. Windows can establish neither, so no process
  that was started is ever `complete` there (limitation 4).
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
4. **Windows: descendants are not stopped, or checked, at all, so nothing is
   retried automatically there.** Windows finds a process's descendants only
   by parent-process number, which is bound to nothing. On a timeout or
   interruption only the agent process itself is terminated, through the
   handle the dispatcher holds. This is a reduction in cleanup on Windows
   compared with the previous `taskkill /T`, made because that tree walk
   ends in a kill by number. When an agent exits by itself, nothing can be
   said about what it started. In every case the cleanup is `unverified`
   (with `descendants: not_checked` after a normal exit), so **a failed turn
   on Windows becomes `uncertain` and waits for the owner's acknowledgement
   instead of being retried.** A turn that succeeds is kept and raises no
   alert, because an alert on every turn would say nothing; the next turn
   can therefore still start beside something the previous agent left
   running. Windows is not qualified for unattended operation until agents
   run inside a job object.
5. **On Linux and macOS, whatever an agent leaves in its process group is
   stopped when the agent exits**, on success as well as failure. A helper
   an agent CLI means to outlive it must leave the group (start its own
   session); it is then outside what QuorumGit sees (limitation 3).
6. **The check before a signal narrows a window; it cannot close it.** POSIX
   has no way to signal a process group through a handle. If other code in
   the dispatcher's own process collected the agent in the instant between
   the kernel's answer and the signal, the signal would go to a released
   number. The dispatcher contains no such code and refuses to run with a
   SIGCHLD handler or with SIGCHLD ignored; the check after the last signal
   detects the case and the cleanup is then `unverified`, but it cannot undo
   the signal. Closing the window needs the one-supervisor-per-invocation
   design below, where nothing else shares the agent's parent process.
7. **The listing is one look, on two platforms.** "Nothing was seen running"
   is the result of a listing made after the final signal, not a guarantee:
   a member the dispatcher cannot signal that starts another and exits
   between two entries being read could be missed. On a Linux host whose
   `/proc` hides other users' processes, and on any platform other than
   Linux and macOS, no group is ever reported as contained, so every turn's
   cleanup is `unverified` there. When a member survives, the turn waits the
   full 5 seconds before saying so.
8. **Where the dispatcher cannot hold an exited agent, it does not run.** A
   dispatcher started with SIGCHLD ignored (inherited from whatever launched
   it) or handled refuses to start agents and says why.
9. **A dispatcher frozen for longer than its lease, between the last lease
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
