# Running the dispatcher unattended

This guide sets up `quorumgit dispatch` as a systemd **user** service on a
Linux workstation, so conversation rooms run while nobody is watching. The
dispatcher is optional: governance commands never depend on it, and if it is
stopped, rooms simply wait.

Everything here runs as your own user. Nothing needs root except, on some
systems, `loginctl enable-linger`.

## 1. Install QuorumGit and initialize the store

```bash
uv tool install --editable /path/to/QuorumGit      # provides ~/.local/bin/quorumgit
quorumgit init                                     # creates ~/.quorumgit/quorumgit.db
quorumgit agent add owner --role operator           # the first operator needs no sponsor
```

Register one QuorumGit agent per seat you intend to use (for example
`claude-agent` and `codex-agent`).

## 2. Install adapter profiles

Profiles are trusted operator configuration (see the README, *Agent adapters*).

```bash
mkdir -p ~/.quorumgit/adapters && chmod 755 ~/.quorumgit/adapters
cp docs/adapters/claude-code.toml docs/adapters/codex.toml ~/.quorumgit/adapters/
chmod 644 ~/.quorumgit/adapters/*.toml
```

Edit each file:

- Set `executable` to an **absolute** path. If `command -v <cli>` is a Node
  script (an npm install), use the absolute `node` binary as `executable` and
  put the script's absolute path first in both argument lists (the Codex
  example explains this). The service's PATH does not include version
  managers such as nvm.
- For Claude Code, Codex, and Antigravity, create the isolated home each
  profile points at and replace both literal `/home/USER/...` paths in the
  profile (`[env].set` and `[isolation].home`) with the same actual absolute
  path, so the agent loads no global instruction files. Each example's header
  gives the exact commands; for Claude Code and Codex:

  ```bash
  mkdir -p ~/.quorumgit/profiles/claude-code/home && chmod 700 ~/.quorumgit/profiles/claude-code/home
  mkdir -p ~/.quorumgit/profiles/codex/home && chmod 700 ~/.quorumgit/profiles/codex/home
  ln -s ~/.codex/auth.json ~/.quorumgit/profiles/codex/home/auth.json
  ```

  For Claude Code, prefer `CLAUDE_CODE_OAUTH_TOKEN` (below) over symlinking
  `~/.claude/.credentials.json` for unattended runs so login refresh cannot
  replace the link or disturb the host session. `adapter check` then fails if
  an instruction file, directory symlink, or unreadable subtree is in an
  isolated home (regular login-file symlinks such as `auth.json` or
  `.credentials.json` are permitted and not flagged as inline credentials; on
  each turn, working-directory ancestor checks fall back to exact configured
  `forbid` spellings for execute-only ancestors such as `0711` `/home`). Record
  inspection is bounded (64 MiB), enforces freshness and exact session identity
  on resume, validates `.jsonl` structure (including whitespace- and
  escape-independent detection of `"type": "instructions"` attachments), and
  scans binary SQLite `.db`/`-wal` files as raw UTF-8 bytes; full SQLite
  reconstruction and tool confinement are separate (AC-M2).

Then check, and probe, each profile:

```bash
quorumgit adapter check claude-code     # static: shows the exact command lines
quorumgit adapter probe claude-code     # live: one tiny prompt; proves the login works
quorumgit adapter check codex
quorumgit adapter probe codex
```

`adapter probe` really invokes the agent (a few tokens of its account's
allowance). Run it with the service's environment to be sure the service can
log in too:

```bash
env -i HOME=$HOME PATH=/usr/local/bin:/usr/bin:/bin QUORUMGIT_DATA_DIR=$HOME/.quorumgit \
    ~/.local/bin/quorumgit adapter probe claude-code
```

## 3. Unattended logins

The agents use their own subscription logins, not API keys; the unit removes
`ANTHROPIC_API_KEY` and `OPENAI_API_KEY` from the environment, and the Claude
Code profile additionally unsets conflicting Anthropic auth, endpoint, and
cloud-backend variables (`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`,
`ANTHROPIC_CUSTOM_HEADERS`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`,
`CLAUDE_CODE_USE_FOUNDRY`) while preserving `CLAUDE_CODE_OAUTH_TOKEN`.

- **Interactive logins can expire.** `claude auth status` shows the Claude
  Code login's expiry. If it does not refresh by itself, create a long-lived
  token with `claude setup-token` and give it to the service only:

  ```bash
  mkdir -p ~/.config/quorumgit && umask 077
  printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' '<token>' > ~/.config/quorumgit/dispatch.env
  chmod 600 ~/.config/quorumgit/dispatch.env
  ```

  Never put a credential in an adapter profile; `adapter check` flags
  variables that look like one.
- Probe regularly (for example daily, from a systemd timer or cron) so an
  expired login shows up before a room needs it. A failed probe exits
  non-zero and prints the CLI's own error.

## 4. Install the service

```bash
mkdir -p ~/.config/systemd/user
cp docs/deploy/quorumgit-dispatch.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now quorumgit-dispatch
loginctl enable-linger "$USER"     # keep user services running when logged out
```

## 5. Operate it

```bash
quorumgit dispatch --status                          # lease holder, waiting rooms, open alerts
journalctl --user -u quorumgit-dispatch -f           # one line per turn
quorumgit room alerts                                # rooms that need you
quorumgit room show <room>                           # the transcript
```

**Stopping.** `systemctl --user stop quorumgit-dispatch` sends one SIGTERM:
the dispatcher finishes the turn in progress, records it, releases its lease,
and exits. The unit uses `KillMode=mixed` so the agent CLI itself is not
signalled, and `TimeoutStopSec=660` so a turn up to the profiles' 600-second
timeout can finish. A second signal (or the stop timeout) interrupts
immediately: the agent's process group is killed and the turn is marked
`uncertain` with an alert. It is never retried automatically: check what the
agent did, then `quorumgit room requeue <room>`.

**After a crash or reboot.** Only one dispatcher runs at a time. A new one
waits for the previous lease to expire (60 seconds by default), then marks
every turn the previous one left running `uncertain` and raises an alert for
each.

It does **not** stop the agents the previous dispatcher left running, and it
sends no signal to anything. All it knows of them is a process number in the
store, and by then that number may belong to an unrelated program; killing
the wrong process is worse than leaving an orphan. The alert says the turn's
cleanup is `unverified` and gives the recorded process number as a lead. What
you do:

```bash
quorumgit room alerts                      # which turn, which agent, which pid was recorded
ps -o pid,ppid,pgid,lstart,command -p <pid>   # is it still that agent? (compare the start time)
# stop it yourself if it is, and anything it started
quorumgit room requeue <room> --acknowledge-unverified-cleanup
```

Without `--acknowledge-unverified-cleanup` the re-queue is refused: starting
a second agent beside one that may still be running is your decision, and it
is recorded with your name. After a reboot nothing can still be running, but
QuorumGit does not conclude that for you; the acknowledgement is the same.

`systemctl --user stop` with the shipped unit does not have this problem: the
dispatcher finishes or stops its own agent before it exits. It arises when
the dispatcher is killed outright (`kill -9`, the OOM killer, power loss).

**"Refusing to start agents: SIGCHLD is not at its default".** The
dispatcher can only stop an agent safely while the operating system keeps the
exited agent for it, and that needs SIGCHLD at its default. A dispatcher
launched by something that ignores SIGCHLD inherits that and refuses to run.
The shipped systemd unit does not have this problem; a wrapper script or
supervisor that sets `trap '' CHLD` (or the equivalent) does. Start the
dispatcher without it.

**Programs an agent leaves running.** On Linux and macOS, when an agent
exits, whatever it left running in its process group is stopped before the
next turn or retry starts, and the group is then checked to be empty. If an
agent CLI has a helper that must outlive a turn, it has to start its own
session; QuorumGit then neither stops nor reports it.

If something in the group is still running afterwards, the turn becomes
`uncertain` with an alert saying its cleanup is `unverified`, and it is not
retried. The usual cause is a helper the agent started as another user
(through `sudo`), which the dispatcher is not allowed to signal. Find it
with `ps -A -o pid,user,pgid,command` (the agent's process number in the
alert is the process-group number to look for in the third column), stop it
yourself, then re-queue with the acknowledgement. The same happens on every turn if `/proc` is mounted with
`hidepid`, because the dispatcher then cannot see other users' processes to
check; run the dispatcher where it can.

**Windows.** A timed-out or interrupted agent is stopped, but not the
programs it started: Windows can only find those by parent-process number,
which is not tied to anything. The alert says so, the turn's cleanup is
`unverified`, and re-queuing needs the same acknowledgement. When an agent
exits by itself, nothing it started can be checked or stopped either. So on
Windows **no failed turn is retried automatically**: a crash, an error or a
lost session leaves the turn `uncertain` with an alert, and it waits for
`room requeue --acknowledge-unverified-cleanup`. Turns that succeed carry on
without an alert. Windows is not suitable for unattended operation until
agents run inside a job object (a later ticket).

**Upgrading QuorumGit.** Stop the service, upgrade, run `quorumgit init`
(applies new migrations), start the service.
