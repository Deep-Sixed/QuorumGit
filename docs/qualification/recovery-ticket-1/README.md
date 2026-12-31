# Recovery hardening, ticket 1: qualification evidence

Baseline: `8dc2f03729f25d43eb4c7fcd0d404f50274463ec`.
Design and limitations: [../../design/dispatcher-recovery.md](../../design/dispatcher-recovery.md).

Ticket 1 removes unsafe recovery behaviour. It does not provide orphan
cleanup, and nothing here qualifies a mechanism for it.

## 1. Defects reproduced on the unchanged baseline

The new regression tests were written before the fixes and run against the
baseline source tree: **76 failed, 0 passed**
([baseline-failures.txt](baseline-failures.txt)). The defect tests fail on
the defective behaviour itself:

| Defect | Test | How it fails on the baseline |
|---|---|---|
| F1 recovery kills by stored number | `test_recovery_does_not_kill_the_process_holding_a_stored_number` | `recovery killed an unrelated process` (a disposable bystander holding the stored number exits with SIGTERM) |
| F1 | `test_recovery_sends_no_signal_of_any_kind` | 53 signal calls recorded, first `killpg(2000000000, SIGTERM)` |
| F2 number carried across claims | `test_a_retry_does_not_inherit_…`, `test_a_requeued_delivery_does_not_inherit_…` | `assert 4242 is None` |
| F3 boot guard ineffective / Linux-only | covered by F1: no guard is needed once nothing is signalled; `test_no_helper_that_signals_by_stored_number_remains` | `kill_process_group` still present |
| F4 cancelled delivery's worker never examined | `test_recovery_reports_a_worker_whose_room_closed_after_the_dispatcher_died` (a real dispatcher is killed mid-turn, the room is closed, a new dispatcher starts) | no alert: `[] == ['uncertain']` |
| F5 recovery aborts on a stale delivery | `test_recovery_survives_a_room_closed_while_it_runs`, `test_recovery_skips_a_claim_settled_since_it_was_listed` | `StaleResult` escapes and the dispatcher's start aborts |
| F6 timeout path signals after reaping | `test_kill_group_never_signals_a_group_whose_leader_it_has_reaped` | `[(SIGTERM, None), (SIGKILL, -15)]`: the SIGKILL goes to the group number after its leader was reaped |
| F6 | `test_kill_group_sends_nothing_for_a_process_already_reaped`, `test_version_probe_does_not_signal_a_process_it_has_reaped` | a reaped process's number is signalled |
| Lease: an expired dispatcher starts an agent | `test_a_dispatcher_that_lost_its_lease_does_not_start_the_agent` and three more | `an agent was started without the lease` |
| Recovery not crash-consistent | `test_recovery_settles_each_worker_in_one_transaction` | the turn is left `uncertain` with no alert |
| Hooks extend the agent's deadline | `test_timeout_is_measured_from_the_start_of_the_process` | a 2 s timeout fires after 3.5 s |
| No acknowledgement before re-queue | `test_requeue_after_unverified_cleanup_requires_acknowledgement` | `DID NOT RAISE` |

## 2. Regression suite on the candidate

| Platform | Result |
|---|---|
| Linux (local, Python 3.14.8) | 711 passed, 1 skipped (baseline: 637 passed, 1 skipped) |
| CI: Lint, and Ubuntu / macOS / Windows × Python 3.11 / 3.14 | see the pull request's checks |

Ruff, Pyright and `git diff --check` are clean. The upgrade from 014 to 015
is tested with a turn in flight
(`test_upgrade_from_014_carries_no_process_number_into_recovery`): the
migration applies once, the full schema contract holds afterwards, nothing is
backfilled from the old column, and the in-flight turn is settled as
`unverified` without a signal.

## 3. Mutation testing

Each mutant removes or weakens one safety guard; the regression tests must
then fail. **63 mutants, 63 killed, 0 survived**
([mutation-results.txt](mutation-results.txt), which names the test that
kills each; the script is `experiments/recovery/mutate_ticket1.py` on the
scratch branch named in section 4). The mutants cover: recovery signalling and classification,
identity isolation, the no-automatic-retry and acknowledgement rules, the
three lease checks, cleanup classification, `kill_group` ordering, the
version probe, the deadline, and every trigger and constraint added by
migration 015.

An earlier run left five survivors. Three were missing tests, now added
(`test_recovery_skips_a_claim_settled_since_it_was_listed`, recording a
process twice, and a late report after a successor's settlement). Two were a
redundant clause in a trigger and a state-machine trigger that other
constraints masked; the clause was removed and the trigger is now tested in
isolation (`test_the_state_machine_holds_without_the_other_guards`).

Not mutation-tested locally: the Windows branch of `kill_group`. It is
exercised by the Windows CI jobs (`test_timeout_kills_the_whole_process_tree`,
`test_a_timed_out_turn_records_what_cleanup_could_establish`,
`test_invocation_reports_what_became_of_the_process`), and its consequence
(an uncontained kill is `unverified`, alerts, and needs acknowledgement) is
mutation-tested on every platform through a simulated uncontained kill.

## 4. Platform feasibility experiments

Disposable processes only, on GitHub-hosted runners, from the scratch branch
`experiments/recovery-platform-feasibility` (never merged; it must be kept
for this evidence to stay reproducible), commit
`e2ce3263b0e5896fdf595b6320dc25459e055d4b`: scripts under
`experiments/recovery/`, workflow `recovery-feasibility.yml`,
[run 53012983332](https://github.com/Deep-Sixed/QuorumGit/actions/runs/53012983332)
(6 of 6 jobs passed). Unedited outputs, including platform versions and each
script's own cleanup check, are in [platform/](platform/). PID-cycling loops
are bounded by count and time and ran only on these isolated runners.

These experiments ask whether a mechanism is *feasible*. They do not qualify
one for production, and no recovery signalling is enabled on any platform.

### Windows (Server 2025, 10.0.26100; Python 3.11.9 and 3.14.11)

| Question | Result |
|---|---|
| Job membership | The agent, its child, and a `DETACHED_PROCESS \| CREATE_NEW_PROCESS_GROUP` grandchild are all members of the supervisor's job. `CREATE_BREAKAWAY_FROM_JOB` is refused (error 5). |
| Kill on close | Killing the dispatcher closes the lifeline, the supervisor exits, the only job handle closes: every member is gone within 0.1 s. |
| Handle-bound termination | `TerminateProcess` on a held handle whose creation time was verified through that same handle ends the supervisor, and with it the job. |
| Non-inheritance of the job handle | Required. With the job handle made inheritable, the job outlives the supervisor: all three members were still alive 10 s later. |
| Nested jobs | The runner already runs inside a job; creating and assigning a nested kill-on-close job succeeded. |
| PID pinned by a handle | Yes: no reuse in 3,000 spawns while a handle was open. After closing it the number was reused within 239 and 456 spawns (under a second). **Windows recycles numbers quickly.** |
| Does `taskkill /T` follow a recycled parent number? | No, in 2 of 2 trials: an orphan whose recorded parent number had been recycled to an unrelated process survived `taskkill /F /T` on that process. |

On the last row: the tree walk did not follow a stale parent link here. That
is evidence about which processes `taskkill` selects, not about how it ends
them; it cannot be shown to bind its kills to handles it verified, so ticket
1 does not rely on it (limitation 4 in the design note).

### macOS (26.7.3, arm64; Python 3.11.9 without `os.waitid`, 3.14.11 with)

| Question | Result |
|---|---|
| Lifeline closure | With the dispatcher killed, the supervisor sees end-of-file and kills the agent's group while holding the agent unreaped: all gone within 0.11–0.23 s. |
| Deadline enforcement | With the dispatcher frozen (SIGSTOP) and the lifeline still open, the supervisor's own deadline (3 s after launch) ends the agent: gone 2.5 s after the freeze. An agent that ignores SIGTERM is killed after the 2 s grace period. |
| Group ownership | The agent leads its own group; a same-group child stays in it; a daemonized grandchild leaves it (new session, parent 1). |
| Delayed reaping | An exited, unreaped leader keeps its number: not handed out in 56,176 forks (90 s); reused after reaping within 41,234 forks on one run. `killpg(leader, 0)` succeeds while a group member runs and returns EPERM once only zombies remain; `waitid(WNOWAIT)` reports the exit without collecting (through `os.waitid` on 3.14, through libc on 3.11). |
| Escaped descendants | The daemonized grandchild survives the group kill, and the supervisor reports `escaped_descendants=unknown` rather than claiming completion. `ps -E` shows an environment marker for same-user processes, which could support report-only detection. |

The Linux runs (kernel 7.0, Python 3.11 and 3.14) repeat the same script as a
control: same results, except that `killpg(leader, 0)` succeeds for a
zombie-only group, and the marker is visible through `/proc/<pid>/environ`
rather than `ps -E`.

## 5. What is not qualified

- Any mechanism that terminates a process the dispatcher did not start
  itself. Recovery signalling is off on Linux, macOS and Windows.
- Windows descendant cleanup, in any path. Since round 3 (section 7) no
  failed turn is retried automatically on Windows; the next turn after a
  successful one can still start beside what the previous agent left running.
- Detection or reporting of descendants that leave the agent's process group.
- Behaviour under a real production workload: everything above used fake
  agents and disposable processes.

## 6. Verification round 2: findings F7, F8 and F9

Independent verification of candidate
`cdfd600d133620a02ef5082d4ace2b33c89523a8` reproduced three defects that
sections 1 to 3 had missed. Sections 1 to 4 describe that candidate and are
kept as they were; this section describes what changed after it.

### Reproduced before fixing

The regression tests were written and committed first (`fab5379`) and run
against the unchanged candidate: **27 failed, 75 passed** in the two files
they live in ([round-2-candidate-failures.txt](round-2-candidate-failures.txt)).

| Finding | Test | How it fails on `cdfd600` |
|---|---|---|
| F7 signalling after the kernel has collected the child | `test_kill_group_sends_nothing_once_the_kernel_has_collected_the_child` (SIGCHLD ignored, the child gone, `Popen.returncode` still `None`) | `a number the kernel had released was signalled`, and the cleanup is reported complete |
| F7 | `test_kill_group_sends_nothing_once_something_else_has_collected_the_child` | `a collected child's number was signalled` |
| F7 | `test_kill_group_does_not_signal_a_running_child_it_cannot_pin` | SIGTERM and SIGKILL sent to a child that would not stay uncollected once it exited |
| F7 | `test_a_child_lost_during_the_grace_period_is_not_sent_the_final_signal`, `test_a_child_lost_as_the_final_signal_is_sent_is_not_reported_contained` | containment reported (`True`) for a child that was collected mid-way |
| F7 | `test_a_timeout_that_cannot_be_enforced_safely_is_reported_not_claimed` | the timeout says the process was stopped |
| F7 (fail closed) | `test_the_dispatcher_refuses_to_run_where_it_cannot_contain_agents`, `test_a_turn_is_not_started_once_containment_is_lost` | `DID NOT RAISE`: agents are started |
| F8 retry beside a descendant | `test_a_retry_never_starts_beside_the_failed_attempts_descendant` (a real dispatcher; the agent fails leaving a child in its own process group with its streams redirected) | `the retry started while the first attempt's descendant was running` |
| F8 | `test_a_normal_exit_stops_what_is_left_of_the_agents_process_group` (failure and success) | the child is still running after the turn |
| F8 | `test_a_failed_turn_is_not_retried_when_its_process_group_could_not_be_checked`, `test_a_reply_is_kept_but_alerted_…` | retried; recorded `complete`; no alert |
| F9 recovery after losing the lease | `test_recovery_by_a_dispatcher_that_lost_its_lease_touches_nothing` (the lease expires, a successor acquires it, claims a turn and starts a worker; the expired dispatcher then recovers) | `DID NOT RAISE`: the successor's running worker is settled as `unverified` and its delivery as `uncertain` |
| F9 | `test_the_lease_is_checked_inside_the_transaction_that_settles`, `test_recovery_stops_as_soon_as_the_lease_is_taken_over`, `test_recovery_does_not_act_on_a_lease_that_has_expired` | `DID NOT RAISE` |

Three further tests added in this round pass on `cdfd600` too. They hold
properties the candidate already had and exist so that the mutation run can
tell if a fix loses them (a reaped process whose number is a child again;
the version probe stopping what its command leaves behind; an agent that
closes its streams and keeps running still times out).

One of the new tests was corrected after its first CI run (`c5e1371`, test
only). `test_a_child_lost_as_the_final_signal_is_sent_is_not_reported_contained`
simulates the child being collected by other code around the final signal;
on macOS its stand-in raised before doing so, because macOS refuses a signal
to a group whose only member has exited, so the situation never arose there.
The two mutants that test and its neighbour kill were re-run afterwards.

One existing test changed meaning.
`test_recovery_skips_a_claim_settled_since_it_was_listed` had a second
dispatcher recover without holding the lease, which is exactly what F9
forbids. The settlement it races against is now made under the same lease,
and `test_recovery_stops_when_a_successor_has_settled_what_it_listed` covers
the takeover.

### After the fixes

| Check | Result |
|---|---|
| Full suite, Linux (local, Python 3.14.8) | **740 passed, 1 skipped** (candidate `cdfd600`: 711 passed, 1 skipped) |
| CI: Lint, and Ubuntu / macOS / Windows × Python 3.11 / 3.14 | see the pull request's checks |
| Ruff; Pyright for Linux, macOS and Windows; `git diff --check` | clean |
| Mutation testing | **84 mutants, 84 killed, 0 survived** ([mutation-results-round-2.txt](mutation-results-round-2.txt)) |

The 84 mutants are the 63 from section 3, eight of them re-pointed at the code
that replaced what they targeted, and 21 new ones: 13 for F7 (each check
before and after a signal, the SIGCHLD disposition, "lost" counted as
"exited", waiting on a refused process, the two containment refusals, a lost
exit status, the timeout's wording), 6 for F8 (collecting before the group is
dealt with, claiming containment without stopping the group, classifying an
unchecked exit as complete, the alert when a reply is kept, waiting for the
process after its streams close, letting "not checked" excuse a failed kill)
and 2 for F9 (no lease check; a check made
outside the settling transaction). The script is
`experiments/recovery/mutate_ticket1_round2.py` on the scratch branch.

A first run of the new set left four survivors, all resolved before the run
recorded above: two assertions were too loose to tell the mutant apart (the
refusal to start now also asserts that no lease was taken; the timeout's
wording is matched exactly), one test was missing (the version probe
stopping what its command leaves in its group), and one guard was duplicated
in three places so that removing any one changed nothing. It is now in one
place, with a test that fails without it.

### What this round does not establish

- The Windows branches (`kill_group`, and the unchanged
  `Popen.communicate` path in `run`) are exercised by Windows CI only.
- The C-library `waitid` path used on macOS before Python 3.13 is exercised
  by the macOS Python 3.11 CI job only.
- The check before each signal narrows, and does not close, the window in
  which other code in the dispatcher's own process could collect the agent
  (limitation 6 in the design note). The tests show the check is made and
  acted on at each step; they cannot show that no window remains.

## 7. Verification round 3: finding F10, and no automatic retry on Windows

Review of candidate `e95ee307599b49eeaa490c4f4b867667724e3024` asked whether
a group kill that does not fully succeed could still be reported as a
completed cleanup. It could. Sections 1 to 6 describe earlier candidates and
are kept as they were.

### F10 reproduced before fixing

An agent starts a helper as another user, through passwordless `sudo`, in its
own process group. The group signal reaches the agent, reports no error, and
does not reach the helper; `kill_group` reported the group as contained while
the helper ran on. Run on GitHub-hosted runners from the scratch branch
(`experiments/recovery/partial_group_kill.py`, commit `7b11d7e`,
[run 53053486783](https://github.com/Deep-Sixed/QuorumGit/actions/runs/53053486783)),
against the tree before the fix and the tree after it. Unedited outputs are
in [platform/](platform/) as `f10-*.txt`.

| Platform | Before (`e95ee30`) | After (`d720fbc`) |
|---|---|---|
| Linux 7.0 (Ubuntu), Python 3.11 and 3.14 | `kill_group returned True`; helper still running: **defect** | `returned False` after 2 s; helper left running and reported |
| macOS (Darwin 25.6), Python 3.11 and 3.14 | `kill_group returned True`; helper still running: **defect** | `returned False` after 2 s; helper left running and reported |

Only processes the probe starts are involved. The root-owned helper is a
`sleep 20` that ends by itself; nothing is signalled by number.

The regression tests were written and committed first (`44a5f9c`) and run
against the unchanged candidate: **28 failed, 101 passed** in the two
recovery test files ([round-3-candidate-failures.txt](round-3-candidate-failures.txt)).
Nine of the 28 fail on behaviour; the other 19 are unit tests of the group
listing, which did not exist on that candidate.

| Subject | Test | How it fails on `e95ee30` |
|---|---|---|
| F10 | `test_kill_group_does_not_claim_a_group_with_a_member_it_may_not_signal` (the real case, through `sudo`) | `containment reported with another user's process still running in the group` |
| F10 | `test_kill_group_does_not_claim_a_group_it_could_not_empty` (the same delivery, simulated, so it runs without `sudo`) | `containment reported with a group member still running` |
| F10 | `test_a_retry_does_not_start_beside_a_member_the_group_kill_did_not_reach` (through a dispatcher) | the turn is retried and completes: `retry`, `completed` instead of `uncertain` |
| F10 | `test_a_group_that_cannot_be_listed_is_not_reported_contained` | `True` |
| F10 | `test_kill_group_reports_a_group_it_emptied` | containment is reported before the group is empty |
| F10 | `test_kill_group_does_not_wait_for_a_leader_its_signals_did_not_stop` | waits for the process without a bound |
| Windows | `test_a_failed_turn_is_not_retried_where_an_exit_cannot_be_verified` | `retry`, `completed` instead of `uncertain` |
| Windows | `test_a_reply_is_kept_without_an_alert_where_no_exit_can_be_verified`, the `cleanup_of` table | recorded `complete` |

The real-`sudo` test runs wherever `sudo` is passwordless and leaves its
command in the caller's process group, and skips itself otherwise. It ran,
and was not skipped, on the Linux and macOS CI jobs and locally; the skip
counts in the pull request's checks account for it.

The two Windows tests run for real on Windows. On Linux and macOS the same
state (an exit about which nothing is known) is imposed on the invocation, so
the rule is tested on every platform.

### After the fixes

| Check | Result |
|---|---|
| Full suite, Linux (local, Python 3.14.8) | **767 passed, 1 skipped** (previous candidate: 740 passed, 1 skipped) |
| CI: Lint, and Ubuntu / macOS / Windows × Python 3.11 / 3.14 | see the pull request's checks |
| Ruff; Pyright for Linux, macOS and Windows; `git diff --check` | clean |
| Mutation testing | **99 mutants, 99 killed, 0 survived** ([mutation-results-round-3.txt](mutation-results-round-3.txt)) |

The 99 mutants are round 2's 84, less one retired, plus 16 new: 13 for F10
(containment reported without the listing; "cannot tell" counted as empty;
no time given for the group to empty; the leader not required in the
listing; running and exited members confused; the thread check; each reason
for distrusting `/proc`; waiting without bound; `ps` not telling an exited
member from a running one) and 3 for the Windows rule (recorded as complete;
an alert on every successful turn; a POSIX exit passed off as "unchecked").
The retired mutant weakened a guard that kept "not checked" from excusing a
failed kill when "not checked" still meant `complete`; nothing unchecked is
`complete` any more, so there is nothing left for it to break. Two round 2
mutants were re-pointed at the code that replaced what they targeted. The
script is `experiments/recovery/mutate_ticket1_round3.py` on the scratch
branch.

A first run of this set left three survivors, resolved before the run
recorded above. The polling after the final signal had no deterministic test
(added). The check that the agent is still held after the listing was masked
by the rule that the agent must appear in the listing; a test now separates
them (an empty listing does not stand in for holding the child). The third
was the retired mutant.

Existing tests changed for Windows only: three dispatcher tests and one
recovery test that expect an automatic retry are skipped there, and three
others expect `uncertain`, or `unverified`, there. On Linux and macOS their
expectations are unchanged. To find them, the whole suite was run locally
with every exit forced into the Windows state; with the tests' Windows
expectations switched on the same way, only tests that are skipped on
Windows failed.

### What this round does not establish

- The listing is a look, not a proof: see limitation 7 in the design note.
- The `hidepid` handling is tested on the mount-table text and by making the
  check answer "hidden". No test ran on a host whose `/proc` is actually
  mounted that way.
- The macOS listing (`/bin/ps`) is exercised by the macOS CI jobs and the
  runs above, and its parsing by a test that runs wherever there is a `ps`.
  It is not mutation-tested on macOS itself.
- Windows behaviour is exercised by Windows CI only.
