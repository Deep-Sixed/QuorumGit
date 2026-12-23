# Design: optional metered (API-based) room participants through a profile wrapper

Status: **proposed, for review.** Documentation only. Nothing here is
implemented, no part of QuorumGit's code changes, and no paid API call has been
made or is authorized.

Builds on: [conversation-rooms.md](conversation-rooms.md) (rooms, adapters,
dispatcher), §1 non-goal "API-key adapters are optional extensions", and the
adapter profile format documented in `src/quorumgit/adapters.py` and
[docs/adapters/](../adapters/).

## 0. Position: subscription-first, metered optional (owner decisions, 2026-12-18)

QuorumGit's primary operating model does not change. These decisions bind this
design:

1. **QuorumGit remains subscription-first and MCP-native.** The primary
   participants are subscription-backed: provider CLIs under their own logins
   (the validated profiles in [docs/adapters/](../adapters/)), and assistants
   that take their own turns on manual seats over MCP
   ([mcp-server.md](mcp-server.md)), directly or through OmniLink ACP.
2. **API participants are an optional extension**, never a replacement for a
   subscription-backed participant.
3. **Normal operation needs no API credential and no additional commercial
   service.** A deployment that never seats an API participant is unaffected
   by this design.
4. **The generic adapter architecture is preserved.** An API participant is an
   ordinary profile pointing at a wrapper executable (§2); nothing in `src/`
   changes.
5. **No automatic switch from subscription to metered use.** When a
   subscription-backed seat fails, for example because its plan's usage limit
   is exhausted, the turn fails through the existing paths (retry up to
   `--max-attempts`, then a room failure and an alert). Nothing substitutes a
   metered participant, in QuorumGit or in a profile.
6. **Metered execution requires explicit owner authorization and spending
   controls** (§5a).
7. **Only official provider mechanisms.** No unofficial authentication
   endpoints, no browser scraping of consumer web applications, and nothing
   that works around a subscription's usage limits.
8. **Local inference stays a future option** (§6a), independent of commercial
   billing.

Where MCP fits: MCP is how an assistant reaches a room and takes its turn; it
is not an inference entitlement. Whether a turn is covered by a subscription
depends on the provider and the client the assistant runs in. A ChatGPT or
Claude session that answers a manual seat over MCP uses that session's own
plan; QuorumGit pays for nothing. Its limitation, unchanged, is that MCP wakes
no one: a manual seat answers only while its session is active (mcp-server.md
§1).

## 1. Goal

For deployments that opt in, seat a model that is reached through a provider's HTTP API, rather than through
a provider CLI, in a conversation room, so that a room can include models that
have no agent CLI or whose CLI is not installed on the dispatcher host.

The participant takes turns like any other dispatcher seat: QuorumGit decides
who speaks, enforces the turn limit, timeout, fence and `uncertain` rules, and
records the transcript. The API participant only answers.

## 2. Approach: a wrapper executable, not a new adapter kind

QuorumGit already runs any program that behaves like an agent CLI: prompt on
stdin, reply and session id at declared places in its output
(`adapters.py`, module docstring; `load_profile`, `run`). An API participant is
therefore a **small wrapper executable** that:

1. reads the prompt from stdin;
2. loads the seat's conversation history from its own state directory (for a
   resumed session);
3. makes one API request;
4. on success, appends the turn to the history atomically;
5. prints one JSON object with the reply, an error flag, the session id, the
   model and token usage.

A normal adapter profile points at the wrapper. Nothing in `src/` changes:

| Concern | Where it stays |
|---|---|
| Seats, order, turn limits, deadlines, fences, `uncertain`, retries, alerts, audit | QuorumGit (unchanged) |
| Process launch, timeout, process-group kill, environment filtering | QuorumGit's generic adapter (unchanged) |
| Which wrapper runs, its arguments, where reply / error / session / usage appear | An operator profile, e.g. [docs/adapters/api-wrapper.toml](../adapters/api-wrapper.toml) |
| API request, history, provider SDK, credential lookup | The wrapper, a separate package outside this repository |

Why not a native HTTP adapter in `src/`:

- `tests/test_branding.py` forbids provider names in `src/`, and the standing
  constraints exclude provider logic there. A wrapper keeps every provider
  detail outside the repository, as the CLI profiles do.
- QuorumGit has no third-party runtime dependencies. Provider SDKs live in the
  wrapper's own environment.
- The generic adapter's guarantees (timeout, killing the whole process group,
  bounded output parsing, the fence) apply to the wrapper unchanged; a native
  HTTP path would have to re-establish each of them.

## 3. Wrapper contract

Invocation (argv as a list, no shell; the only placeholder used is `{session}`):

```
<wrapper> new    --config <absolute path to wrapper config>
<wrapper> resume <session> --config <absolute path to wrapper config>
<wrapper> --version
```

Standard output: exactly one JSON object.

| Field | Type | Meaning |
|---|---|---|
| `result` | string | The reply text (on success) or a short error description (on failure). Never a credential, a raw provider response body or request headers. |
| `is_error` | boolean | `true` when the turn failed; the profile's `error_path` |
| `session_id` | string | Matches QuorumGit's session id rule (`_SESSION_ID` in `adapters.py`): 1–128 characters, starting with a letter or digit |
| `model` | string | The model that answered (for `[observe.model]`) |
| `usage` | object | `input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens` for this turn (for `[observe.tokens.turn]`) |
| `session_usage` | object | The same four counters, running totals for the session (for `[observe.tokens.session]`) |

`--version` prints the wrapper's version as the first line of stdout, in the
form `<name> <major>.<minor>[...]` (for example `room-wrapper 1.2.0`), which
`quorumgit adapter capabilities` reads through `[observe].version_command`.

Exit status: `0` on success, non-zero on failure. When `resume` names a session
whose history does not exist, the wrapper writes `no session found` to stderr
and exits non-zero; the profile's `[session_lost]` maps that to the
dispatcher's existing session-lost path (briefing plus bounded transcript
excerpt, conversation-rooms.md §7).

The wrapper adds **no instructions of its own**: no system prompt, no hidden
preamble. The room briefing is the participant's only instruction, as decided
in conversation-rooms.md §13 (decision 3).

## 4. Behaviour

### State and atomicity

- History lives in one file per session, `sessions/<session>.json`, under the
  wrapper's home: an operator-created directory (`0700`) named by
  `ROOM_WRAPPER_HOME` in the profile's `[env].set`. Each file is `0600`.
- A turn is appended **only after a successful reply**, by writing a temporary
  file in the same directory and renaming it over the old one. A failed, timed
  out or killed turn leaves the history exactly as it was before the turn.
- If the dispatcher kills the wrapper after the API answered but before the
  rename, the turn is `uncertain` as today. A requeue resends the same prompt
  against the unchanged history: it costs tokens but has no other effect,
  because an API participant with no tools cannot act outside the room.
- The wrapper holds an exclusive lock on the session file while it runs.
  QuorumGit already allows at most one turn per room; the lock is defence in
  depth against two dispatchers or a manual run.

### Errors and retries

- Transient API failures (rate limits, overload, connection errors) are retried
  inside the wrapper by the provider SDK's own bounded retry, with a per-request
  timeout set **below** the profile's `timeout_seconds`, so the wrapper reports
  an error before QuorumGit's timeout makes the turn `uncertain`.
- After retries, the wrapper reports `is_error: true`; the dispatcher's
  existing `--max-attempts` decides whether to retry the turn (a retry does not
  spend another turn).
- A reply cut off by the output limit, or a model refusal, is reported as an
  error, never as a partial reply.

### Cost

- Each turn resends the seat's history. Prompt caching of the history prefix
  makes the repeated part cheap; the delta-only prompts QuorumGit already sends
  (conversation-rooms.md §7) keep the new part small.
- Rooms are bounded by `--max-turns` and the deadline, so history is bounded.
  Server-side history compaction is a later option, not part of this design.
- Usage is reported per turn through `[observe.tokens.turn]`; token and cost
  limits remain optional (§13 decision 4).

## 5. Credentials

Standing rule: no credential in a profile, in the store, or in a log
(`adapters.py` refuses `env.set` values that look like credentials).

- **The API credential is never in the dispatcher's environment by default.**
  The CLI profiles remove provider API keys from the environment so
  subscription logins are used; an API key exported to the dispatcher would sit
  beside every CLI seat. Instead the wrapper reads its credential itself, from
  one of:
  - the provider CLI's own signed-in profile on the dispatcher host, if the
    provider's SDK reads it without an environment variable; or
  - a key file named in the wrapper config (`api_key_file`), owned by the
    dispatcher's user, mode `0600`. The path is not a credential; the file is.
- The wrapper never prints, logs or stores the credential, and never echoes
  provider error bodies that could contain request details.
- An API participant is billed per token on a provider API account, unlike the
  subscription-backed CLI seats. That is the operator's opt-in, per seat.

## 5a. Execution policy and spending controls

The owner's decision is the authorization; this section proposes how it is
expressed. **Everything in this section is proposed, not existing
functionality.** Today, an operator authorizes a metered participant only by
installing its profile and seating it, which is already an operator-only act
(profiles are trusted operator configuration, conversation-rooms.md §13).

Proposed execution modes, as a deployment setting:

| Mode | Behaviour |
|---|---|
| `subscription_only` (default) | Only subscription-backed or local participants may be seated. A room that seats a profile marked metered is refused at creation. |
| `subscription_preferred` | Subscription-backed participants are used. A metered participant may be seated only when the owner authorizes it for that room explicitly; it never replaces a failing subscription seat automatically. |
| `metered_allowed` | Metered participants may be seated, within the spending limits below. |

What implementing this would need (a later milestone with its own design and
tests, not this PR):

- a profile key declaring the billing class (`subscription`, `metered`,
  `local`), validated by `load_profile` and shown by `adapter check`;
- room creation checking the deployment mode and the seats' billing classes;
- spending limits for metered seats: a per-room and per-day ceiling in tokens
  (from `[observe.tokens.turn]`) and turns, checked by the dispatcher before it
  claims a turn, with an alert when reached. A ceiling stops the room; it never
  reroutes it.

Until that exists, the wrapper itself should enforce a hard per-session token
ceiling from its own config and fail the turn once it is reached.

## 6. Scope

- **Talk seats only.** The wrapper offers the model no tools, matching the
  talk-mode CLI profiles (no tools, plan or read-only mode). It cannot read
  files, run commands or reach the network beyond the one API request.
- **Not a coding worker.** Claiming tasks and editing worktrees needs a full
  agent harness; use a provider CLI for that.
- **Provider-neutral contract.** Any provider can be wrapped by implementing §3.
  Each wrapper is its own small program with its own profile. This document's
  sketch (§8) covers one provider as an example.
- **Not a quota workaround.** An API participant is never used to continue a
  conversation because a subscription seat ran out of allowance (§0, decision 5).
- **Not a browser.** Driving a provider's consumer web application instead of
  its API is out of scope: it typically conflicts with providers' terms of
  service, depends on automation those sites try to block, and returns
  untrusted page content.

## 6a. Official subscription delegation and local inference (to investigate)

- **Provider-supported plan sharing.** OpenAI documents a way for ChatGPT
  subscribers to let participating applications use their plan's allowance
  through Sign in with ChatGPT, with explicit consent, instead of an API key
  ("Using your ChatGPT plan in other apps and sites", OpenAI Help Center).
  **Not verified here:** the current terms, which plans are eligible, how an
  application becomes a participating one, and whether QuorumGit or OmniLink
  ACP could qualify. Investigating this is an open item (§10). If such a
  mechanism is official and applies, a wrapper using it would be classed as
  subscription-backed; one using an unofficial endpoint never would.
- **Codex CLI already uses a ChatGPT login.** The validated Codex profile
  authenticates with the CLI's own ChatGPT sign-in and no API key
  ([docs/adapters/codex.toml](../adapters/codex.toml)), so ChatGPT-plan turns
  are already available through the primary, subscription-backed path.
- **Local inference.** A wrapper following §3 can equally call a local
  inference service (for example an InferenceDeck deployment) instead of a
  provider API, classed `local` in §5a. Its interface is not assessed here.

## 7. Security notes

- Room text is data, not instructions (conversation-rooms.md §7). The wrapper
  passes the rendered prompt through unchanged; QuorumGit's `| ` line prefixes
  and speaker labels still apply.
- The wrapper is trusted operator configuration in the same way a CLI binary
  is: the profile names its absolute path, and a seat cannot change it.
- The profile's `[env].unset` should remove variables that redirect the SDK to
  another endpoint or add headers (for example a base-URL override), so a
  poisoned environment cannot send room transcripts elsewhere.
- `[isolation]` applies, as for the CLI profiles. The wrapper's home is the
  isolation home; its session file is the session record. QuorumGit then
  refuses a turn while an instruction file or a directory symlink is in the
  home, and discards a reply unless exactly one fresh session record was
  written and it contains none of the `record_forbid` markers, which are the
  spellings of a system prompt in the stored history. This enforces "no
  instructions of its own" (§3) from QuorumGit's side, not only the wrapper's.
- A test of the wrapper should still assert that the request it sends contains
  only the history and the prompt.

## 8. Reference sketch (not shipped)

A sketch of a wrapper for one provider, using that provider's official Python
SDK. It is illustrative only: it is not part of this repository, has not been
run, and lacks the session lock, the per-session token ceiling (§5a) and the
`api_key_file` handling described above.

```python
"""Room wrapper: one Messages API turn per invocation, history on disk."""
import json, os, secrets, sys, tempfile, tomllib
import anthropic

VERSION = "0.0.1-sketch"

def save_atomic(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)

def main(argv):
    if argv[:1] == ["--version"]:
        print(f"room-wrapper {VERSION}"); return 0
    with open(argv[argv.index("--config") + 1], "rb") as f:
        cfg = tomllib.load(f)
    state = os.path.join(os.environ["ROOM_WRAPPER_HOME"], "sessions")
    if argv[0] == "new":
        session = secrets.token_hex(16)
        convo = {"model": cfg.get("model", "claude-opus-5-5"), "messages": [], "totals": {}}
    else:
        session = argv[1]
        path = os.path.join(state, f"{session}.json")
        if not os.path.exists(path):
            print("no session found", file=sys.stderr); return 2
        with open(path, "rb") as f:
            convo = json.load(f)
    path = os.path.join(state, f"{session}.json")

    messages = convo["messages"] + [{"role": "user", "content": sys.stdin.read()}]
    client = anthropic.Anthropic(max_retries=4, timeout=cfg.get("request_timeout", 500))
    out = {"session_id": session, "model": convo["model"]}
    try:
        resp = client.beta.messages.create(
            model=convo["model"],
            max_tokens=16000,
            output_config={"effort": cfg.get("effort", "high")},
            cache_control={"type": "ephemeral"},          # cache the history prefix
            betas=["server-side-fallback-2026-07-01"],     # rerun a declined request on a
            fallbacks="default",                           # fallback model, in the same call
            messages=messages,
        )
    except anthropic.RateLimitError:
        out.update(is_error=True, result="rate limited after retries")
    except anthropic.APIStatusError as e:
        out.update(is_error=True, result=f"API error {e.status_code}")
    except anthropic.APIConnectionError:
        out.update(is_error=True, result="connection error")
    else:
        if resp.stop_reason in ("refusal", "max_tokens"):
            out.update(is_error=True, result=f"stopped: {resp.stop_reason}")
        else:
            data = resp.to_dict()
            text = "".join(b.text for b in resp.content if b.type == "text")
            u = data["usage"]
            turn = {k: u.get(k) or 0 for k in ("input_tokens", "output_tokens",
                    "cache_read_input_tokens", "cache_creation_input_tokens")}
            totals = {k: convo["totals"].get(k, 0) + v for k, v in turn.items()}
            # Store every content block unchanged: the API checks replayed
            # thinking blocks, so the history must not be edited.
            messages.append({"role": "assistant", "content": data["content"]})
            save_atomic(path, {**convo, "messages": messages, "totals": totals})
            out.update(is_error=False, result=text, model=resp.model,
                       usage=turn, session_usage=totals)
    print(json.dumps(out))
    return 1 if out["is_error"] else 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```

Notes on the sketch:

- The model is a configuration value. Thinking is always on for the default
  model, so the sketch sets effort explicitly.
- The refusal fallback (`fallbacks="default"`) is on by default; remove those
  two lines to have a declined request simply fail the turn.

## 9. Qualification before use

Like the CLI profiles, a wrapper and its profile are qualified before a room
relies on them. Steps 2 to 5 make real API calls, which are
billed: running them needs the owner's explicit authorization and a spending
limit, and is not part of this PR.

1. `quorumgit adapter check <profile>` passes and shows the exact command.
2. A two-seat room (one CLI seat, one API seat) runs to its turn limit; every
   API turn is `completed` and its usage is reported by
   `quorumgit adapter capabilities`.
3. A killed API turn leaves the history unchanged and becomes `uncertain`; a
   `room requeue` completes it.
4. Deleting a session file produces `session_lost` and the dispatcher's
   briefing re-send.
5. An exhausted rate limit yields `is_error`, then the dispatcher's retry, with
   no partial history written.
6. The request body contains no system prompt and no text other than history
   and prompt.
7. No credential appears in stdout, stderr, the store, alerts or logs.

## 10. Open questions

1. Should example wrappers live in a separate repository, or under `docs/` as
   sketches only (this proposal)?
2. Should the dispatcher's documented environment (docs/deploy/dispatcher.md)
   explicitly exclude provider API keys, now that API seats exist?
3. Is a per-seat token or cost cap wanted before API seats are used, or is the
   turn limit enough (§13 decision 4 leaves it optional)?
4. Does an official subscription-delegation mechanism (§6a) apply to
   QuorumGit or OmniLink ACP, and on what terms?
5. Are the execution modes in §5a the right shape, and should the billing
   class become a required profile key when they are implemented?
