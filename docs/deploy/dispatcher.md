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
waits for the previous lease to expire (60 seconds by default), kills any
agent process group the previous one left running in the same boot, and
marks those turns `uncertain`.

**Upgrading QuorumGit.** Stop the service, upgrade, run `quorumgit init`
(applies new migrations), start the service.
