# Security model

Claude-on-the-fly assumes model output and tool arguments may be attacker-influenced.
Its controls reduce available capability; they do not make an autonomous agent trusted.

## Three independent controls

1. **Sandboxing** decides what the agent process can read, write, and hold in its
   environment.
2. **Capability policy** pre-authorizes egress hosts and credentialed commands.
3. **Tool approvals** pause selected calls for an operator decision.

Approval prompts are the softest control: an attacker can shape the request and a human
can approve it. Metadata endpoints and credential readback are therefore refused rather
than offered for approval.

## What is enforced, and what is only asked for

Not everything this project cares about is defended by a mechanism, and the difference
decides what you should put in front of the agent.

**Enforced — narrowly, and only in the modes that enforce it.** With
`sandbox.mode: env` or `jail`, *broker-covered* credentials stay out of the agent
process: supported API keys live in the keychain behind the credential broker
(in `brokerd` by default, see below), credentialed CLIs run outside the jail and
return only their output, and HTTPS leaves through a CONNECT proxy that checks
the destination host. That claim does not extend further than that:

- With `sandbox.mode: off` — still the default for an existing install that never
  set it — the agent inherits the daemon environment, credentials included.
  Nothing in this section is enforced in that posture.
- A backend that cannot be brokered carries its own credential: a jailed claude
  turn holds a short-lived access token in its environment, and a codex turn
  reads `auth.json` (refresh token included) unless
  `agent.codex.chatgpt_via_broker` is on. See "Known limits".
- A brokered CLI's *output* crosses back, and its provider-side token scope is
  the real authorization boundary. An allowed HTTPS host is a covert channel.
- Provider-side tools and browsing execute on provider infrastructure, outside
  every local control here.

When a configured boundary cannot be established (an unusable jail, broken
security config under `security.strict_config: enforce`), startup fails rather
than continuing weaker.

**Enforced by default under `jail`, asked for otherwise.** One conversation
staying out of another's transcripts: `sandbox.scope_sessions` is on by default,
so a jailed turn reaches only its own conversation's session store. It is only
an instruction — not a boundary — when the sandbox is `off`/`env`, or when an
operator explicitly sets `scope_sessions: false` to restore the shared store.
An instruction does not survive prompt injection, which is the same threat that
justifies the sandbox.

Even scoped, this is a shared assistant: threads of one DM, group DM or channel
share a workspace and its memory, and `DATA_DIR/memory` is one shared tree. If
you need one person's conversations to be unreadable by another person who can
also message the bot, run separate daemons with separate data directories.

**Out of scope.** The agent runs model-generated code by design, so anything it can do
with the capability it has been granted is not a containment failure. Scope the
provider-side tokens accordingly.

The practical consequence: anything pasted into a conversation should be treated as
readable by anyone who can message the bot, unless that conversation runs jailed
with `sandbox.scope_sessions` left on (the default).

## Sandbox modes

`off` inherits the daemon environment. `env` removes credentials and routes supported
provider traffic through a loopback broker. `jail` adds filesystem, credential-store, and
network restrictions: Seatbelt on macOS, bubblewrap plus a network namespace on Linux.

`jail` does not degrade. If the mechanism is missing or unusable the daemon refuses to
start, and it proves at startup both that the jail runs and that a jailed process cannot
reach the internet directly. A switch to `jail` while the daemon runs gets the same two
checks before the first jail turn spawns; if they fail, that turn is refused.

The two implementations hold the same contract but not the same behaviour, and the
difference is worth knowing before reading a log:

| | macOS | Linux |
|---|---|---|
| Blocked read | `EPERM`, path still exists | `ENOENT`, path is absent from the namespace |
| Blocked write | `EPERM` | `EROFS` |
| Credential store | Keychain denied | No D-Bus session bus, so libsecret and friends are unreachable |
| Reachable host ports | Broker/proxy ports only by default (bundled `sandbox.broker_only_loopback: true`; an explicit `false` re-opens every loopback port) | Only the brokered services, always |
| `sandbox.fs` | `allow-reads` or `deny-most` | `deny-most` only; a mount namespace cannot express a denylist over a global allow |

Under either setting Linux is at or above the macOS posture.

`SSH_AUTH_SOCK` is forwarded to the agent on both platforms and the socket behind it is
unreachable on both, so a jailed turn cannot sign as you. That is free on macOS, where
the profile permits no unix socket at all, and explicit on Linux, where the socket is a
real path a mount namespace would otherwise expose.

Parity between the two is enforced by `tests/test_sandbox_parity.py`, which runs one
contract against whichever real jail the host provides. Reading the two profiles
side by side is not a control; they have drifted before.

An approved HTTPS host remains a covert channel because the CONNECT proxy does not
intercept TLS. A brokered CLI runs outside the jail, so its provider-side token scope is
the real authorization boundary.

## Scoping a thread to its own conversation

Under `jail`, a turn reaches only its own conversation's transcripts:
`sandbox.scope_sessions` is **on by default** (unset and unrecognised values stay
on; only an explicit `false` opts out). A token is a single secret; a transcript
is the message text itself, including what other people wrote in other threads.

Off — an explicit opt-out — the agent is asked to stay in its own thread rather
than stopped from leaving it, and other threads' transcripts are writable as
well as readable. See "What is enforced, and what is only asked for" above
before relying on either state.

Scoping moves the stores, which is why the flip is handled rather than assumed:
a codex thread started while it was off left its rollout in the shared tree,
where `codex resume` cannot reach it from a per-workspace `CODEX_HOME`. The
backend copies that rollout into the new home on the first turn after the flip,
so the conversation survives; a thread whose rollout is gone for good starts
again instead of failing the turn. Existing installs therefore get the scoped
store on upgrade without editing config.

Each chat thread already gets its own workspace, so the workspace is the boundary the
jail scopes to. The two backends need different mechanisms because they store sessions
differently.

| | Claude | Codex |
|---|---|---|
| Where sessions live | `<config dir>/projects/<workspace hash>/` | `$CODEX_HOME/sessions/<date>/rollout-*.jsonl` |
| Keyed by the workspace | Yes, so the path is known before the run | No, the name is chosen at startup |
| How the jail scopes it | Denies `projects/`, grants this thread's directory | Gives each workspace its own `CODEX_HOME` |

The agent CLI is itself the jailed process, so it must keep write access to the session
file it is currently writing. A blanket deny over the whole store looks safer and is not:
it stops the CLI persisting the session, the turn still completes, and nothing surfaces
until a later resume comes back with no memory of the conversation.

Claude Code's memory lives at `<config dir>/projects/<hash>/memory/`, inside that same
per-workspace directory, so it is covered by the same grant and isolated by the same rule.
A workspace is one conversation, so the boundary is the DM, group DM or channel, and every
thread inside it shares the grant. cotf's own conversation memory sits inside the workspace
(`<workspace>/memory/`) for the same reason: the jail already grants exactly that directory.
That is also why a blanket deny cost more than resume: the agent's memory was off too,
just as quietly. This is separate from cotf's own memory under `DATA_DIR/memory`, which
has its own grant.

Beyond its session directory, a turn writes runtime scratch: shell snapshots for the
Bash tool, per-session env, plugin cache, rate-limit state. Those are granted from a
measured list, on the principle that separates them from `settings.json`, hooks,
commands, skills, agents and the plugins root. Nothing in the granted set decides what
the agent executes or is told, so nothing in it survives into the next invocation as
instructions. `docs/agent/broker.md` records the list and how it was measured.

`history.jsonl` is denied for reading, not merely unwritable. It holds every prompt
typed in every project on the host, so it crosses threads the same way `projects/` does,
and no measured turn writes it.

A codex home holds links back to the operator's `config.toml`, `AGENTS.md`, hooks, rules,
plugins, prompts and `auth.json`. Writes through those links resolve onto the shared paths
the profile already governs, so the execution and instruction surface stays read-only
while token refresh keeps working. With `agent.codex.chatgpt_via_broker` on, the
`auth.json` link resolves to a file the jail denies, and the broker refreshes it instead.

Deleting a thread's workspace removes both stores, because each is named after a path
that will never exist again.

The daemon is not jailed and reads every thread's store, which is what cross-backend
handoff needs. The isolation is enforced at the jail, not by narrowing the daemon.

## Authentication boundaries

The credential broker can protect a backend only when it can inject an API key header
and redirect the client through a base URL.

| Authentication | Broker coverage |
|---|---|
| Claude with Anthropic API key | Covered |
| Claude subscription OAuth | **Not supported.** No injectable API key, and using a subscription token in an external tool violates Anthropic's Consumer Terms (see README) — use an API key. Code paths that read an existing CLI login exist so a jailed turn can start; they are not support or endorsement of that posture, and the broker cannot refresh that credential |
| Codex with OpenAI API key | Covered |
| Codex with ChatGPT login | A separate provider arrangement: uses its own OAuth endpoints and token store, and `agent.codex.chatgpt_via_broker` can hold it behind the broker. Whether it fits OpenAI's terms for your use is yours to check |

Provider-side tools and browsing may execute outside the local process entirely. Local
sandbox and egress logs cannot observe or confine provider infrastructure.

## Scratch directories

Each chat has a scratch directory beside its workspace:
`DATA_DIR/workspaces/slack/dm/U1` gets `DATA_DIR/scratch/slack/dm/U1`. A turn
receives its path as `COTF_SCRATCH`. Under `jail`, a turn may write its own scratch
directory and no other chat's.

It keeps the workspace small. Before each jailed turn, the jail scans the whole
workspace for nested repositories and denies their `.git/hooks`. The scan has no
size limit, but its cost grows with the workspace: about 2 seconds for 98,056
directories, and a warning in the log past 5 seconds. A workspace holding more than
256 nested repositories is refused, because the jail would need a rule for each.
The jail does not scan the scratch directory, so a clone there costs nothing.

The scan protects an operator who later runs git in a workspace outside the jail.
Nobody runs git in a scratch directory outside a turn. A hook planted there runs only
in a later jailed turn of the same chat. If you run git there by hand, you take that
risk back.

The scratch sweep (`scratch_retention_days`, 14 days by default) removes whole
entries. Keep nothing in scratch that must last.

## Temporary files on macOS

A jailed macOS turn gets its chat's own `TMPDIR` under `/private/tmp/cotf-...`. Other
chats' jailed turns cannot read or write it. Anything that follows `TMPDIR` is covered:
Python's `tempfile`, pytest, and most build tools. Files written to a `/tmp` path by
name, and macOS `mktemp` with no template, still land in shared space. On Linux each
jailed turn has a private `/tmp`, so this applies only to macOS.

## Known limits

Recorded because they are deliberate or structural, not because they are
acceptable everywhere. Each is a reason to scope provider-side permissions rather
than to trust the jail alone.

**Process visibility is scoped, not eliminated.** The Linux jail unshares the
PID, IPC and UTS namespaces (`sandbox.strict_namespaces`, on by default), so a
jailed turn sees only its own processes. The macOS seatbelt profile narrows
`signal` and `process-info*` to self/session scope and whitelists mach-lookup;
that profile is unit/parity-tested and should be live-verified on macOS after
upgrading (see `scripts/verify-macos.sh`).

**The agent holds the credential it runs on.** A backend cannot authenticate
without one, so a hijacked turn can exfiltrate it through the already-approved
model host. Structural on both platforms. Under `jail`, a claude turn gets only
the short-lived access token, in `ANTHROPIC_AUTH_TOKEN`: the daemon reads it from
the keychain on macOS or from `.credentials.json` on Linux, and the jail hides
both. The refresh token stays out of reach. An expired token needs a claude run
outside the jail to refresh it. `~/.codex/auth.json` stays readable, refresh
token included, unless `agent.codex.chatgpt_via_broker` is on. Then the credential
broker holds codex's ChatGPT login: it adds the access token to each model call on the
upstream leg, refreshes the login itself, and the jail hides the file, so a codex turn
holds no credential at all. A turn can still use the login through the broker while it
runs, on the eight ChatGPT paths codex was measured calling.

**A brokered CLI is a capability grant.** It runs outside the jail with your real
credential and only its output crosses back, so the provider-side token scope is
the boundary, not the sandbox.

**An approved HTTPS host is a covert channel.** The CONNECT proxy does not
intercept TLS, so it gates the destination and nothing else.

**On Linux, `~/.codex` is writable with a named deny list.** Config, hooks,
standing instructions, rules and plugin loading are mounted read-only over it,
but a *new* execution-control file introduced by a future codex release would be
writable until it is added to that list. The inverse (freezing everything
unknown) was tried and broke session resume within one run, because codex creates
its own state there.

**On Linux, the jail materialises placeholder files in the workspace.** An absent
`.mcp.json` gets an inert `{}` so a jailed turn cannot create one. It is visible
in `git status`, which is the intended trade: the alternative is a real hole,
since MCP config decides what later runs load.

**A job never asks — it is refused instead.** The jobs daemon starts its own
credential broker, command broker and egress proxy, so a jailed job reaches the
same pre-authorized things a chat turn does. Nobody is there to answer a prompt,
so every ask a chat turn would raise (new host, off-allowlist command, credential
route outside its scope) is denied without asking. Interactive tool approvals
are the other half: a job's turn runs `bypassPermissions` with no approval
service at all, so "no prompts" must not be read as "gated" — the sandbox,
egress and command allowlists are the controls that bind a job. A job that needs
a new command or host fails until the operator adds it to the allowlist.

**The Linux jail has an availability failure mode macOS does not.** It needs
bubblewrap installed and unprivileged user namespaces permitted. Where they are
not, the daemon refuses to serve rather than running unsandboxed. That refusal
path is unit-tested but has never been exercised against a real
AppArmor-restricted host.

## Unattended work

Cron and background jobs do not use interactive tool approvals: their turns run
`bypassPermissions`. Nobody is guaranteed to be watching their conversation, so
pausing every call would turn unattended work into automatic failure. What still
binds them is pre-authorization — sandbox mode, egress allowlist, command
allowlist and credential-route scope — and anything outside it is refused
without asking, not queued for a human. Limit those prompts, credentials, and
provider permissions directly.


## Hardening posture (fail-closed defaults)

- Broken security configuration refuses to load (`security.strict_config:
  enforce`, the default) instead of degrading to weaker bundled defaults.
  New installs seed `sandbox.mode: env`, `permissions.mode: ask`,
  `security.taint: enforce` and `policy.mode: enforce`; existing operator
  files are never rewritten.
- Approvals require a per-session authenticated channel, grants bind the full
  subject digest, and approvers are separate from allowed senders.
- Egress asks before resolving, pins and private-checks after approval, and
  caps tunnel lifetime/bytes; only configured ports (443 by default) tunnel.
- The shared tmux socket is not granted into the jail.
- Job queue payloads are HMAC-signed; unsigned or forged payloads are
  quarantined, producer items are sanitized and fenced, poison jobs
  dead-letter after a bounded number of attempts.
- Downloaded/cloned content is tainted; executing it needs a path+digest
  approval (`security.taint`).
- Untrusted output is sanitized and fenced before it reaches prompts or logs.
- `cotf-brokerd` is the **default** home for credential, command and approval
  operations (`broker.privsep: enforce`): each frontend/jobs daemon spawns it
  as a child and routes credential/command/approval traffic through it over a
  peer-credential-checked Unix socket with a per-start token. The frontend
  holds only that client token and placeholder route templates, and its
  broker-credential environment is scrubbed. `broker.privsep: legacy` is the
  explicit opt-out that keeps the brokers — and every broker credential — in
  the frontend process, with a startup WARNING. Route-scope widening inside
  brokerd has no operator channel and fails closed (403) instead of asking.
  Same-uid separation is not a boundary against a same-uid attacker who can
  read the token file or the socket; the jail denying the data dir is what
  keeps a sandboxed agent away from both.
- The `stub` backend is scripted test infrastructure, never a production
  model; outside the test suite it is refused unless `COTF_ALLOW_STUB=1` is in
  the daemon's real environment, and it logs a warning on construction.

### Supporting mechanisms

- **Unified policy** (`policy:` section, `policy.mode`): one allow/ask/deny
  manifest over commands, hosts, credentials and tools, dual-read with the
  legacy sections. The stricter verdict wins; policy only narrows. Denied
  tools are not shimmed into the agent's PATH (visibility as policy).
- **Output sanitizing**: command-broker output, thread context, producer
  items and log records pass one sanitizer (control stripping, secret-shape
  masking, caps, untrusted fencing with a random nonce).
- **Parse sandbox** (`parse_sandbox.run_parse_sandbox`): untrusted parsing
  runs with read-only inputs, one writable output dir, and no network. The
  library function itself is fail-closed: with no sandbox mechanism available
  it raises unless the caller explicitly passes `allow_unsandboxed=True`, and
  even then a working sandbox is never bypassed. **One caller opts into a
  fallback:** verified-reply formatter reproduction, when no mechanism exists
  on the host, re-runs the digest-pinned formatter bytes on the host with an
  empty environment, `cwd=/` and `python -I -S`, logging a warning — rather
  than withholding every verified reply on such a host. That path is bounded
  by the digest pin and the isolated interpreter, not by a jail; do not read
  "parse sandbox" as a guarantee that every reproduction was jailed.
- **Claim memory** (`claims.ClaimStore`, `~/.claude-on-the-fly/state/claims/`,
  deliberately outside the jail-writable `memory/` tree): memory as typed
  claims with quote/source/supersedes. Proposed claims are inert until an
  approver promotes them (`cotf-claims approve`, approver recorded in the
  file); only approved, sanitized titles enter the system prompt.
  Superseded claims are kept, never deleted.
- **CLI contract checks**: installed claude/codex/ollama versions are compared
  with the verified range at startup (warn, never block), and CI runs a
  nightly live-contract job installs the latest CLIs and checks their
  versions against the verified range (version drift, not full
  output-shape parsing).

## Operating policy, taint and claims

These three are operator procedures, not just mechanisms. The system prompt the
daemon ships is not an operator-editable file in this repo, so the rules below
are stated here rather than left to a prompt a persona might not repeat.

### Unified policy (`policy:`)

Start from `policy.mode: observe` on an existing install (new installs seed
`enforce`): observe logs what enforcement would change while the legacy
sections decide. Read those log lines, fix the entries, then set
`policy.mode: enforce`. Both the mode and entry edits apply from the next turn. Enforce applies the stricter of legacy and policy; policy can
only narrow, never widen a legacy refusal. A denied tool is not shimmed into
the agent's PATH at all. Malformed entries raise in enforce mode and only log
in observe mode, which is exactly why observe is a migration step, not a
resting state.

### Execution-risk taint (`security.taint`, `cotf-taint`)

Downloaded, cloned or attached content is data, not instructions. Taint marks
fetched paths with a content digest; in `enforce` mode executing a tainted
path (or a copy of its content) is refused until cleared. The operator flow
is:

```bash
cotf-taint list                      # tainted paths with their digests
cotf-taint clear <path> --approver <name> --digest <digest-from-list>
```

Clearing binds the exact path and digest reviewed; changing the content
afterwards re-taints it. **Taint is not a security boundary.** Its candidate
parsing is a conservative heuristic over shell shapes and will miss
constructions (`eval`, decoding, interpreter imports, content re-typed by
hand). The boundaries are the jail's noexec layer over tainted paths and the
broker allowlists; taint exists to catch the plain shapes early with a clear
refusal. `warn` (the existing-install default) only logs; `off` disables the
gate. New installs seed `enforce`; changing the mode needs a restart.

Attachments deserve the same caution as a clone: Slack/Telegram files land in
the workspace `inbox/`, and extracting an archive is a fetch. Extract into a
fresh, empty, dedicated directory — never over the workspace, a checkout, or
anything with standing instructions in it — and treat absolute entries,
`..` entries and symlink/hardlink entries as hostile: later entries can be
written through them. The taint marker follows the resolved destination and
marks the whole extraction subtree when an entry escapes or links, but that
marking is after-the-fact bookkeeping, not containment of the extraction
itself. Read extracted content as data; do not run its scripts, installers or
build steps without the path+digest approval above.

### Claim memory (`cotf-claims`)

Memory claims are proposed inert and only enter the agent's index after a
human approves the exact bytes reviewed:

```bash
cotf-claims list --status proposed   # shows each claim and its digest
cotf-claims approve <id> --approver <name> --digest <digest-from-list>
cotf-claims list                     # active claims
cotf-claims check                    # store integrity
```

Approval refuses if the file changed since the digest was taken, and the
approver is recorded in the file. Superseded claims are kept, never deleted.
The store lives at `~/.claude-on-the-fly/state/claims/` (override:
`COTF_CLAIMS_ROOT`), deliberately outside the jail-writable `memory/` tree —
back it up with the data dir, and do not hand-edit claim files to activate
them; that bypasses the digest check the approval exists for.
