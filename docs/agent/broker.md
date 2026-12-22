# Broker, sandbox, and approval implementation

Contributor notes for the security subsystems. Operator-facing material lives in:

- [Security model](../explanation/security-model.md)
- [Tool approval model](../explanation/tool-approvals.md)
- [Enable sandboxing](../how-to/enable-sandboxing.md)
- [Manage egress](../how-to/manage-egress.md)
- [Broker a command](../how-to/broker-a-command.md)
- [`config.yaml` reference](../reference/config-yaml.md)

## Composition

`orchestrator.run` validates settings, initializes approval artifacts, and starts the
credential and command brokers when the startup sandbox mode is enabled. `SessionEgress`
and `SessionPermissions` allocate independent services and grant stores per chat session.
Their endpoint variables travel through `sandbox.session_env`, an asyncio `ContextVar`.

`sandbox.mode`, `sandbox.egress` and the routing blocks are live. Each turn or job pins
its mode with `sandbox.pin_turn`, then asks its daemon's holder to make the services that
mode needs exist: `orchestrator.SandboxServices.ensure` for chat, `JobBrokers.ensure` for
jobs and cron shells. A holder builds what is missing under a lock, runs
`sandbox.verify_boundary` before its first jail turn, and raises
`sandbox.SandboxUnavailable` on any failure, which refuses the turn. Once built, the
services stay up until the daemon stops; a later `off` turn does not use them.

`commands`, `accounts`, `agent.codex.chatgpt_via_broker` and `policy.mode` are also live,
but brokerd takes all four at spawn (`tools.json`, `routes.json`, `--codex`, the env
passthrough) and the command broker writes the shims once. So a holder never updates a
running set. It compares `sandbox_ops.services_fingerprint` with the fingerprint the set
was built from, and on a difference builds a fresh set. A chat turn holds its set from
`SandboxServices.acquire` to `release`, and takes its command token from that set; a job
holds its command broker for the life of `JobBrokers.for_job`. A replaced set stops when
its last holder ends. A failed build raises, refuses that turn, and restores the old set's
routes and published endpoints (`sandbox_ops.restore_published_on_failure`). Egress
sessions survive a swap. brokerd's approval grants do not; `SessionPermissions.begin_turn`
points an existing approval service at the new brokerd.

The credential broker is daemon-wide because provider routes are operator policy. Egress
and tool grants are per session because a CONNECT or tool request otherwise carries no
reliable chat identity.

## Privsep: brokerd is the default home

`broker.privsep: enforce` is the default, existing installs included. Each
frontend/jobs daemon spawns `cotf-brokerd` (`brokerd.py`) as a child;
brokerd hosts the HTTP credential broker with the keychain/codex/env routes,
executes `command_run`, and holds approval grant state, over a Unix socket
(`<data dir>/brokerd/brokerd.sock`, dir 0700, socket 0600) with kernel peer
credentials (Linux `SO_PEERCRED`, macOS `getpeereid` — written, untested on a
Mac; if no uid mechanism works the caller is admitted on the token alone and
that degradation is logged at WARNING per connection) plus a per-start bearer
token. The frontend holds only a `RemoteBroker`: placeholder route templates
that are not a usable capability, the client token, and per-turn URLs
minted/revoked over the socket. Its broker-credential environment is scrubbed
(`brokerd.is_credential_env`; Slack/Telegram tokens are the frontend's own and
stay). The operator question itself (Slack/Telegram card) stays in the
frontend, which records the answer back through `approval_decide`, so a grant
is brokerd state, not frontend memory. Route-scope widening inside brokerd
has no operator channel and fails closed (403) instead of asking — including
for chat turns, where the legacy in-process broker could ask.

`broker.privsep: legacy` is the explicit opt-out: brokers run in the frontend
process, which then holds every broker credential in memory, with a startup
WARNING. An unrecognised value enforces. Changing it needs a restart
(`settings.RESTART_REQUIRED`). Same-uid separation is not a boundary against a
same-uid process that can read the token file; the jail denying the data dir
is what keeps a sandboxed agent away from the socket, so the socket must stay
out of every sandbox allowlist. Killing brokerd revokes every capability at
once.

## Named sandbox profiles

The trusted channel ID or cron name selects the profile in `sandbox_routes`.
The command broker captures that turn when issuing its token and the CONNECT
proxy captures it at construction. Profiled model URLs use independent tokens
bound to one route. The handler checks the exact method/path pair before
credential lookup and the dispatch context revokes those tokens on exit.
A denied profile operation cannot reach the approval path. The broker
records fixed refusal categories in `sandbox_ops`. See the
[operator guide](../how-to/sandbox-rollout.md) for the limits of those signals.

## Credential broker

`broker.py` strips caller authentication, injects the keychain credential on the
upstream leg, and never forwards it across redirects. Routes constrain methods,
path tails and query keys by default (`broker.scope_enforce: enforce`; `warn`
only logs scope misses and is a migration opt-in). Its loopback URLs are paired with a per-turn token bound to the originating
workspace, so discovering a port does not by itself authorize a request or let a turn
choose another cwd. `sandbox.agent_env` forwards provider base URLs but omits token-like
daemon variables.

## codex's ChatGPT login

`codex_auth.py` turns codex's `auth.json` into a broker route. With
`agent.codex.chatgpt_via_broker` on, `start_default_broker` adds a `/chatgpt` route to
`https://chatgpt.com` whose `Route.source` is a `ChatGPTLogin`. The source is read per
request, because the operator's own `codex` can rotate the token while the daemon runs.
The broker publishes `COTF_CHATGPT_BASE_URL`, and two things key on that variable rather
than on the setting: `CodexBackend._model_args` adds a custom provider pointed at it,
and the jail denies `auth.json` (`_CODEX_AUTH` in `jail.sb`, a mask in `_linux_grants`,
and a startup probe). The route and the deny therefore cannot disagree.

The route starts with the sandbox off as well, alone, with no keychain route. That lets
an operator run the broker on real traffic before turning the jail on. Publishing
`ANTHROPIC_BASE_URL` there would move claude turns onto the broker as a side effect.

Named Codex accounts add `/chatgpt/accounts/<name>` routes with independent path
capabilities. The default capability cannot authorize these routes. An account's
capability cannot authorize another route. The daemon keeps account URLs in memory;
`codex_auth.published_url()` selects the current account. The sandbox publishes only
that URL as `COTF_CHATGPT_BASE_URL` to the child. Account routes read their profile's
`auth.json` and cache that source separately.

Unused accounts can lack credentials. Selection checks the account's login before
the child starts and never falls back to the default route. With named Codex
accounts configured, the default login can also remain absent at startup.
Refresh locks use the resolved profile path, so aliases share a lock. An alias of
the default profile shares the existing `codex-auth.lock`.

Refresh rules, from codex's own `manager.rs` and a live run against the token endpoint:

- Refresh at 7 days, one day before codex's 8, or 5 minutes before the access token
  expires, or after an upstream 401. A 401 gets one retry with the recovered token.
- Take `DATA_DIR/state/codex-auth.lock` and re-read the file first. The chat daemon and
  the jobs worker both run a broker, and only one should spend the token.
- codex treats a refresh token as single-use. Measured, the endpoint accepted one that a
  hand-run codex had spent seconds earlier, so a lost race may simply succeed. When it
  is refused, the broker re-reads the file: a changed refresh token means another
  process won, and nothing failed. An unchanged one is logged at
  ERROR once, naming `codex login`, and not retried until the file changes.
- Rewrite the file in place, the way codex does, keeping every field codex wrote. Not a
  temporary file renamed over it: the Linux jail hides the file with a bind mount, and
  a rename over the path on the host drops that mount in every namespace. Measured with
  bubblewrap 0.11.1 on Linux 7.0, a jailed process read the new content a second after
  the rename. A read that lands mid-write gets the broker's last good copy.

Measured with codex 0.156 through the real route on macOS, with no placeholder headers:

- `auth.json` hidden by seatbelt: a turn answered, and codex made two calls,
  `POST backend-api/codex/responses` and `GET backend-api/plugins/featured`. Those two
  are always needed.
- `auth.json` visible (the jail off): a turn with a tool call answered, and codex also
  called `codex/models`, `codex/analytics-events/events`, `ps/plugins/installed`,
  `ps/plugins/list`, `ps/plugins/suggested/codex` and `wham/settings/user`. A
  refusal did not affect the turn, but they are on the allowlist anyway, so the
  jail-off stage behaves like codex without the broker. The cost is that a jailed
  turn can reach them too with the operator's login. codex sent its own
  `Authorization` once, and the broker stripped it.
- codex 0.156 treats a denied `auth.json` as logged out and keeps going, rather than
  exiting as 0.147 did.
- With plugins on, codex's MCP client also polls `ps/mcp`, ChatGPT's apps and
  connectors endpoint, every 10 to 30 seconds. Refused, each poll asked the operator
  again and denied. It is on the allowlist.
- codex closes every streamed model call after the last event and before the chunked
  terminator. The broker logs that at DEBUG; aiohttp logged it as an unhandled error.
  A caller can also hang up before the response headers go out, so `prepare()` has
  the same guard.
- The session token sits in every brokered path. The broker's `allow` line logs the
  route path after the token is stripped, and `_RedactingAccessLogger` replaces
  aiohttp's access line with one that shows `/_session/<redacted>/...`.

Real cotf turns through `CodexBackend` (`gpt-6-luna`, `medium`), each answering
correctly:

| Case | Jail off | Jail on |
|---|---|---|
| exec, tool call writing a file | pass | pass, both bases |
| exec, resume | pass | pass |
| pty, tool call and resume | pass | pass (default `~/.codex`) |
| resume a thread started without the broker | pass | not run |
| `auth.json` read from a tool call | readable | refused |
| 401 on a bad access token, then refresh and retry | | pass |
| login 8 days old, refreshed before the call | | pass |
| hand-run codex refreshes during the broker's refresh | pass | |

## Egress proxy

`egress.py` handles HTTPS CONNECT without TLS interception. Packaged and operator host
lists are unioned. Private addresses, metadata names, invalid hosts, rate limits, and
operator denial fail before tunneling. Error causes must fit in the HTTP reason phrase;
common clients discard CONNECT bodies.

## Command broker

`commands.py` writes reserved PATH shims and relays argv, bounded stdin, and a narrow
environment to the real executable outside the jail. A tool's explicit `allow` prefixes
are a deny-by-default positive gate; absolute/escaping path arguments and cwd values
outside the turn's workspace are rejected before process creation; readback prefixes and
flags prevent credential material crossing back. Tool entries merge by name; removed
packaged refusals are warned. An operator override without `allow` therefore disables
that tool until its safe subcommands are listed.

The chat and jobs daemons each run a command broker on the one shim dir under
`DATA_DIR`. That is safe: a shim carries no endpoint and reads `COTF_CMD_ENDPOINT` and
`COTF_CMD_TOKEN` from its environment, so two daemons with the same config write
identical files. `write_shims` writes each shim aside and renames it over, and the stale
sweep skips dot files, so neither daemon can hand an agent half a shim or sweep the
other's temp file. `sandbox._with_shims_on_path` still puts the shims on PATH only when
the spawn env carries `COTF_CMD_ENDPOINT`, so a daemon with no broker runs the real
binary rather than a shim with nothing to reach.

On macOS, a Codex turn holding a command session uses
[`allow_login_shell=false`](https://learn.chatgpt.com/docs/config-file/config-reference).
This keeps the shims ahead of Homebrew when the shell tool omits its login
option. Codex rejects explicit login requests. A nested shell or an absolute
executable path can still select a different binary. Credential isolation
continues to depend on the outer jail.

`jobs/brokers.JobBrokers` gives a job what a chat turn gets: the credential broker, the
command broker, a per-job egress proxy, and the jail relay. The token is bound to the
job's workspace and revoked when the job ends. Nobody can answer a prompt for a job, so
every gate is `DenyAllGate`: a command off the allowlist, a host off the egress list,
and a credential route that would ask are all refused, and the log says so.

The broker does not parse arbitrary CLI semantics after an allowed prefix. Generic API
subcommands remain unavailable unless explicitly listed, and provider-side credential
scope is still required because argv inspection cannot safely model every future flag.

`_unsafe_path_argument` reads an option token three ways, because an option carries its
value three ways: every `=` segment after the first, not just the first split, and
everything after the short option letter when there is no separator at all. Reading only
the first split let `-o/etc/passwd`, `-D/Users/someone`, `--opt=a=/etc/passwd` and `-C..`
through, all four verified against the guard. It runs *after* the cwd is settled and
resolves each candidate against it, which is the only reading that catches
`link/etc/passwd` where `link` is a symlink the turn planted in its own workspace.
Resolving rather than refusing symlink components is forced: the workspace itself is
reached through `/var` -> `/private/var` on macOS, so every argument in it has one.

## Tool approvals

`permissions.py` owns config parsing, request classification, per-session HTTP service,
Claude pty dialog parsing, and generated backend artifacts. `cotf_approve.py` is the
credential-free subprocess edge: MCP for Claude native, hook protocol for Codex, and
notification relay for pty.

Claude pty requires an addressable tmux pane. Dialog option numbers are parsed rather
than assumed, widen-scope choices are never selected, and an unreadable dialog is
cancelled or left unanswered rather than guessed. Under `jail` the shared tmux
socket is not granted into the jail (one server is a command channel to every
hosted turn, and `panes/` holds staged env files with broker tokens), so a
jailed claude-pty turn degrades to its script backend: unmirrored, dialog
unreadable, approvals undrivable. Codex pty keeps its pane because the daemon
creates it and `sandbox.wrap` is applied to the argv inside the pane.

Codex requires the hook trust bypass because inline hooks have no persisted trust entry.
Every Codex launch carries that flag, including when tool approvals are off.
Seatbelt therefore denies writes to Codex execution-control paths and re-grants only the
runtime paths measured as necessary.

## Per-workspace session grants

`sandbox.scope_sessions` gates the whole boundary and is **on by default**
(`sandbox.scoped_sessions()`): unset and unrecognised values stay scoped, only
an explicit `false` opts out. Off, the granted path resolves back onto the store it
sits in: `_CLAUDE_PROJECT` becomes `_CLAUDE_PROJECTS`, and `_CODEX_HOME` becomes the
shared `sessions` tree. SBPL is last-match-wins and the grant is written after the deny,
so each deny is nullified by its own re-grant and no profile line has to change. On
Linux the two masks are dropped instead, because a tmpfs and a read-write bind over the
same path would leave argv order deciding the policy.

`_CODEX_HOME` stops at `sessions/` in that state rather than resolving to `~/.codex`
itself. It used to resolve to the home, and because the profile writes
`(allow file-write* (subpath _CODEX_HOME))` after `(deny file-write* (subpath
_HOME/.codex))`, the allow then nullified that deny for the whole tree: `config.toml`,
`AGENTS.md`, `hooks.json`, `rules`, `agents`, `prompts`, `skills`. Those decide what
codex is told and what it runs, in every later run and outside any jail, so a jailed
turn could plant standing instructions for the operator's own sessions. Confirmed by a
real jailed write against a real `~/.codex`, under both filesystem profiles. Linux never
had it: `_linux_grants` lists `_codex_protected` under `write_denied` whatever the
setting says.

The two cross-thread read denies sit at the **end** of the read section in
`fs-deny-most.sb`, after the `_EXTRA_*` and `_RUNTIME_*` allows, for the same reason the
`_DATA_DIR` denies are last. Both of those are subpath allows naming operator- or
install-derived paths, so an entry naming an ancestor re-opens the stores. Measured with
the pairs above those allows: one `sandbox.extra_paths` entry of `$HOME` made another
thread's codex rollout and another thread's claude session readable again, with the
profile still loading and the log still saying jailed. `extra_paths` is also the remedy
the agent is told to relay when a read is blocked, so it is a value operators are
actively invited to add. `tests/test_sandbox.py` asserts the positions, not just the
behaviour: a behaviour test passed throughout the window the codex grant was wrong.

Four profile parameters carry the session boundary, resolved per run from the workspace
and realpath'd like every other one:

| Parameter | Value | Rule |
|---|---|---|
| `_CLAUDE_CONFIG` | `envfile.claude_config_dir()` | write denied, then re-granted below |
| `_CLAUDE_PROJECTS` | `<config dir>/projects` | read denied |
| `_CLAUDE_PROJECT` | `…/projects/<workspace hash>` | read and write granted |
| `_CODEX_SESSIONS` | `<shared codex home>/sessions` | read denied |
| `_CODEX_HOME` | `DATA_DIR/codex-homes/<workspace key>`, or the shared `sessions` tree when `scope_sessions` is off | read and write granted |

Every claude rule is written against `_CLAUDE_CONFIG` rather than `$HOME/.claude`,
because `CLAUDE_CONFIG_DIR` can move the tree outside `$HOME` where a `_HOME`-derived
rule matches nothing while the profile still loads.

## What a claude turn may write

`_CLAUDE_RUNTIME_WRITES` in `sandbox.py` is the re-grant list, and it is a
measurement: two real turns, one making a Bash tool call and one resuming with
`--continue`, diffing the config tree either side. The codex list above was built the
same way. Three buckets decide what goes in it:

| Bucket | Examples | Policy |
|---|---|---|
| Instruction-bearing | `settings.json`, `hooks.json`, `CLAUDE.md`, `commands/`, `skills/`, `agents/`, `plugins/` root | write denied; read on later invocations, so a write outlives the session |
| Conversation-bearing | `projects/<hash>/` (session JSONL **and** the per-project memory dir), `history.jsonl` | per-thread only, or denied outright |
| Runtime scratch | `shell-snapshots/`, `session-env/`, `sessions/`, `plugins/cache/`, `policy-limits.json` | granted machine-wide |

Two entries in that last bucket do not honestly belong in it. `shell-snapshots/` holds
shell the CLI sources on a later Bash tool call, and `plugins/cache/` holds the code a
plugin manifest points at, so a write to either can execute on a later run. The grant on
the first is already unsupported by measurement: a jailed turn that provably ran a Bash
tool wrote no snapshot. Both are left in place here rather than changed alongside the
denies above, because dropping them is a behaviour change on the one path still without
a real run behind it, and this note is the record that they are open questions rather
than a bucket the table has cleared.

`_CLAUDE_RUNTIME_WRITE_FILES` is split from `_CLAUDE_RUNTIME_WRITE_DIRS` because the
Linux wrap creates each mount source, and `mkdir` on a file target leaves a
*directory* called `policy-limits.json` that the CLI then cannot write. Same
distinction, and same reason, as `_CODEX_PROTECTED_DIRS`.

Claude Code's memory lives at `<config dir>/projects/<hash>/memory/`, inside the
per-workspace grant, so it is isolated by the same rule as the transcript and needs no
grant of its own. Before the per-workspace grant existed it was denied along with the
session file, so memory was silently off under `jail` too. A workspace is one
conversation, so every thread of a Slack channel or DM shares the grant; the boundary
is between conversations, not between threads.

Both bases reference all four, unlike `_EXTRA_*`, so `jail_argv` always passes them. A
profile referencing an unpassed `-D` is refused outright, which is the failure worth
having: the alternative is a jail that loads with the session grant silently absent.

Three ordering constraints, all found by a live probe rather than by reading:

- On Linux, `_ensure_session_mount_sources` runs **before** `_linux_grants`. The grants
  decide whether to mask a session store by whether it exists, so creating the sources
  afterwards left the shared codex tree unmasked and then created it. Since Linux binds
  `~/.codex` read-write, a jailed turn could write a rollout straight into it: measured
  at rc 0 with the file landing on the host, while the whole suite stayed green.

- The codex pair must come *after* the `~/.codex` read allow. SBPL is last-match-wins, so
  placed before it the allow won and a jailed turn still read another thread's rollout
  while the profile looked correct.
- `codex_state.ensure_home` creates `sessions/` before the spawn. A recursive mkdir that
  cannot stat an ancestor walks up and tries to create it, which under an opaque `$HOME`
  fails at `/Users/<name>` on a path whose leaf was granted.

The claude grant is derived from `envfile.claude_config_dir()`, and `agent_env` states
`CLAUDE_CONFIG_DIR` on the child for the same reason: it is not a passthrough key, so a
deployment setting it in `DATA_DIR/.env` would leave the daemon and the CLI resolving
different stores, and the grant pointing at a directory the CLI never writes.

The Codex backend sets `CODEX_HOME` on the child using the current workspace
and the effective mode of its turn.

## Operator read grants

`sandbox.extra_paths` is the one value an operator adds that can hand a read back, and
`_JAIL_GUIDANCE` tells the agent to ask for exactly that whenever a read is blocked. Each
entry is realpath'd and then refused if it is the home directory, an ancestor of it, or a
path that reaches a credential store or a file-level credential deny in either direction
(`sandbox._CREDENTIAL_STORES` and `sandbox._CREDENTIAL_FILES`, plus DATA_DIR, which
COTF_DATA_DIR can point anywhere). An entry can name a file as easily as a directory:
`~/.netrc` is neither the home nor an ancestor of it, so the file list exists because the
home rule alone would not stop an entry that re-opens exactly one denied file.
`tests/test_sandbox.py` asserts every `_DENY_PROBES` entry and every `_CREDENTIAL_FILES`
entry sits behind one of those rules, so a credential added to either list cannot be left
grantable here.

Entries are refused individually and the rest are still granted, unlike `sandbox.mode`,
which refuses to start. The two fail in opposite directions: a bad mode value serves
turns with the full environment, while a dropped read grant costs the agent capability
and nothing else. Symlinked entries are resolved rather than refused, because /tmp, /var
and most Homebrew and mise paths are symlinks on macOS, and the resolve happens on every
spawn, so a link repointed later is re-checked.

## The uv cache

Both profiles used to grant the agent writes to `~/.cache/uv`, which is the cache
`upgrade.run` installs this daemon's own dependencies from: it shells `uv sync` with no
`env=`, outside any jail and with the TUI's full environment. A jailed turn seeding a
wheel there is code the operator later runs on purpose, and a cache entry waits rather
than racing anything.

`sandbox.uv_cache_dir()` is `DATA_DIR/uv-cache`, exported as `UV_CACHE_DIR` by
`agent_env` because HOME is a passthrough key and uv would otherwise resolve the
operator's cache. `_ensure_session_mount_sources` creates it before the wrap on both
platforms: on Linux `--bind-try` skips an absent source, and on macOS the jailed process
cannot create a directory under a data dir it may not write. The *read* grant on
`~/.cache/uv` is kept, because a downloaded wheel is not a secret and a warm cache is
still worth having.

Measured under both bases: a jailed write to `$HOME/.cache/uv` reports "Operation not
permitted" and one to the agent's own cache succeeds, and under `deny-most` a jailed
`uv venv` plus `uv pip install --offline --no-index` both complete, populating
`uv-cache/` with `archive-v0`, `wheels-v6` and `interpreter-v4`. The read grant alone
does not break uv: it writes only where `UV_CACHE_DIR` points.

## Per-chat scratch

`scratch.directory_for` maps a workspace under `DATA_DIR/workspaces` to the same
relative path under `DATA_DIR/scratch`. Anything else, the workspaces root included,
maps to None. `wrap()` calls `scratch.ensure` before either platform builds its jail,
for the reason `_ensure_session_mount_sources` exists: a bwrap bind needs its source,
and a seatbelt turn cannot create the chain under a data dir it may not write.

- Linux: `_linux_grants` adds the chat's directory to `read_write`. Without the bind
  it would not exist inside the opaque data dir.
- macOS: `jail_argv` passes `-D _SCRATCH_DIR`. Both bases allow writes to it after
  the `_PROJECT_DIR` allow, and `deny-most` also allows reads. With no chat scratch,
  the parameter carries a name under the project that does not exist, the same fill
  rule as the unused `_WRITE_*` slots. The project path itself would re-open every
  project write deny placed above the scratch allow.

`agent_env(workspace=...)` exports `COTF_SCRATCH`. With a workspace it always returns
a dict, so an unsandboxed turn gets the variable too. `COTF_SCRATCH` is in
`_AGENT_CHILD_VARS` and `turn_scoped_keys()`, so a restarted daemon drops another
chat's value and a tmux pane always sets or unsets it.

The sweep finds chat directories by `MARKER`, which `ensure` touches on every turn.
It judges an entry by the newest `lstat` mtime anywhere inside, so one edited file
keeps a whole clone. It never follows a link and never crosses a device. It refuses
to run where `shutil.rmtree.avoids_symlink_attacks` is false.

## Per-chat TMPDIR on macOS

`sandbox.turn_tmpdir` is `/private/tmp/cotf-<first 12 hex of sha256(realpath of the
workspace)>`. It is 31 bytes, so sockets that tools create in `TMPDIR` stay under the
104-byte macOS limit. `ensure_turn_tmpdir` creates it 0700 before the wrap and refuses a
link, a file, or a directory another user owns, because `/private/tmp` is writable by
every local user. `agent_env(workspace=...)` exports it as `TMPDIR` only when the turn
is jailed on macOS; Linux keeps its private tmpfs `/tmp`.

Both bases follow the shared `/private/tmp/` write allow with a deny of every
`cotf-<12 hex>` directory, then allow `_TURN_TMPDIR`. The hex class is written out
twelve times: SBPL regex accepts `{12}` and then matches nothing, which the first
real-jail run of this change showed. `_turn_owned` treats a `cotf-*` `TMPDIR` as the
turn's own, so a daemon restarted from inside a turn does not adopt one chat's folder.

## Linux jail

`sandbox_linux.py` builds bubblewrap argv; `sandbox.py` owns which paths, beside the
Seatbelt profile selection. The mechanisms differ in ways that reach the rest of the
system, so they are worth stating rather than discovering:

- A denied read reports `ENOENT` and a denied write `EROFS`, where Seatbelt reports
  `EPERM` for both. `agent_guidance` therefore ships per-platform error text, and
  `_probe_deny` settles absent-versus-denied by stat'ing outside the jail first: a
  hidden path and a missing one are character-identical from inside.
- Mounts are ordered by path depth, not by argument order, so a read grant on a parent
  cannot re-expose an opaque child.
- A tmpfs is writable, so each opaque path is remounted read-only in a trailing pass.
  It has to be trailing: an early remount leaves bwrap unable to create the mount
  points beneath it.
- Write denies need something to mount over, so absent ones are materialised on the
  host first. The stand-in must parse as whatever reads it, which is why there is an
  empty-JSON placeholder as well as an empty file.
- `~/.codex` is writable with its execution-control entries mounted read-only back over
  it, inverting the Seatbelt posture. Seatbelt's sqlite regex matches files that do not
  exist yet; a mount namespace cannot, and codex creates `state_N.sqlite` on first run.

`netns_relay.py` bridges the brokered loopback ports into the namespace over unix
sockets, one per port, same port number on both ends so published URLs need no
rewriting. It fails closed: `--unshare-net` leaves no route anywhere, and only what the
relay bridges exists. A port mapper would fail open, which is why one is not used.

## Verification invariants

- Every failure path denies.
- Approval request count is checked against tool usage after each turn.
- Grants never cross sessions and die with their service.
- A turn or job keeps the sandbox mode, egress mode and permission mode it started
  with. The services its mode needs exist, and a jail is verified, before it spawns.
- Shim transport timeout exceeds the broker answer window.
- `sandbox.verify_denials` probes credential paths because macOS exposes no useful
  Seatbelt denial audit stream.
- `sandbox.preflight` proves the jail starts and refuses external egress before the
  daemon serves. `verify_denials` alone cannot: it settles absent-versus-denied outside
  the jail, so on a machine with none of the probed credentials it spawns nothing.
- Every daemon that reaches `agent.run` runs both, through `sandbox.verify_boundary`,
  before it accepts or claims work.
- A run that proved nothing fails. A probe that could not run is `UNTESTED`, not a
  dropped result.
- A missing or unusable mechanism is fatal on both platforms.

## The startup self-test

`sandbox.verify_boundary` is `preflight` then `verify_denials`, in that order, and it
exists as one name because the order is load-bearing and the call sites are now plural.
`verify_denials` settles absent-versus-denied outside the jail, so on a host holding none
of the probed credentials it spawns nothing at all, and a jail that never started would
report a clean sheet. `preflight` is what makes that silence mean something.

Each daemon verifies the strongest mode it can dispatch.

| Daemon | Calls it | Failure | Why |
|---|---|---|---|
| chat (`orchestrator._start_sandbox`) | yes | refuse to serve | Spawns a jailed agent per turn |
| jobs worker (`jobs/cli._run`) | yes | refuse to start, exit 2 | Spawns a jailed agent per job, unattended |
| cron producer (`CronDaemon.shell_services`) | for explicit protected scheduler routes | refuse to start, exit 2 | Can launch sandboxed shell commands and tracker producers |

The worker's refusal is fatal rather than advisory, and being unattended is the argument
for that rather than against it: it runs `bypassPermissions` turns against whatever a
producer queued, so an unproven credential boundary is worth more there than in the chat
daemon. The queue is durable, so a refusal costs a restart and the jobs wait; the
opposite choice is silent and cannot be undone once the reads have happened.

See [cron.md](cron.md) for the split between scheduled shell commands
and agent jobs. A legacy schedule with no scheduler rules keeps running
its commands on the host. The global mode still governs its agent jobs.

### Five outcomes, and only one of them is proof

`DENIED` is proof. `READABLE` / `WRITABLE` and `BROKEN` are failures. The other two are
the interesting pair:

- `ABSENT` — the file is genuinely not on this host, checked from outside the jail.
  There is no credential at that path to leak, so this is honest non-evidence and it is
  not fatal. `preflight` bounds it: the jail has already been shown to start, to refuse
  egress, and to write its session store.
- `UNTESTED` — the file *is* there and the probe never ran. Fatal.

`UNTESTED` used to be `None` and was filtered out of the results dict on the grounds that
it says nothing about the boundary. True, and that is exactly why it could not be
dropped: with every probe dropped the dict was empty, no entry matched `BROKEN` or
`READABLE`, and the function logged `0/0 probed paths confirmed denied` at INFO and
returned success. Each probe carries its own 15s ceiling and they run concurrently, so a
loaded host at startup was enough to reach that. `preflight` is already fatal on the same
spawn failures, so leniency here was the anomaly. Every probe now lands in the dict.

Tests for these invariants live in `test_sandbox.py`, `test_sandbox_linux.py`,
`test_netns_relay.py`, `test_approvals.py`, `test_permissions.py`, `test_cotf_approve.py`,
and `test_orchestrator.py`.

`test_sandbox_jail_live.py` is the only suite that runs the argv rather than asserting
about it, and so the only one that answers whether the kernel actually refuses. It skips
where bubblewrap or user namespaces are absent, and CI fails on a skip rather than
counting it green.

## The git route

`git_route.py` lets a jailed turn use git with GitHub. Why it is a route and not a command:
a brokered command runs outside the jail, and git executes hooks and config from the
repository it runs in, which the agent controls.

- `Route.permits` exists for it. Repository names cannot be listed as exact tails, so a
  predicate sees the method, the decoded tail and the query. A refusal is final: no
  approval, and warn mode does not apply.
- `Route.max_response_bytes` exists for it. A full clone of a large repository passes the
  broker's default limit. It also replaces the per-turn byte limit for that route.
- git learns the address from `GIT_CONFIG_*` environment entries
  (`url.<broker>.insteadOf`), set for jailed turns only. git prints the rewritten address
  on push, so the turn's capability can appear in a transcript. It dies with the turn.
- New clones start from `shims/.git-template`, whose sparse-checkout file leaves out the
  paths the jail refuses to write (`git_route._CLONE_SKIPS`). Without it, one such file
  fails the checkout. The jail rule stays: those files run later, outside the jail. A path
  added to `sandbox._PROJECT_WRITE_DENIES` must be added there too; a test compares them.
- git compresses a request over 1 KB. aiohttp unpacks it before the broker reads it, so
  the broker drops the `Content-Encoding` label. That applies to every route.
- A redirect from GitHub (a renamed repository) goes back to git as is, and the jail blocks
  the address it names.
