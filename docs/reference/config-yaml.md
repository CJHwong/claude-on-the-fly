# `config.yaml` reference

Path: `~/.claude-on-the-fly/config.yaml`. Values shown as “unset” use the code default.
Lifecycle terms are defined in [Configuration files and lifecycle](settings.md).

## `sandbox`

| Key | Type / default | Values and effect | Lifecycle |
|---|---|---|---|
| `mode` | string / `off` | `off`, `env`, `jail`; an unrecognised value refuses to start, or refuses the turn after an edit; an absent or empty one means `off` | Next turn or job |
| `chat.mode` | mode / inherit | Default for Slack and Telegram turns and Slack-origin background jobs | Next turn or job |
| `chat.slack`, `chat.telegram` | mapping / empty | Exact conversation ID to mode. A Slack channel ID covers its threads. Quote Telegram IDs. | Next turn or job |
| `profiles` | mapping / empty | [Named sandbox profiles](#named-sandbox-profiles) restrict selected jailed workloads | Next turn or job |
| `scheduler.mode` | mode / inherit for agents | Default for scheduled work. Setting it explicitly also selects the mode for command-only jobs and producer shells. | Next turn or job |
| `scheduler.jobs` | mapping / empty | Exact `cron.yaml` entry name to mode, applied to its shell and every agent job it produces. Unknown names and retention-only targets fail schedule validation. | Next turn or job |
| `fs` | string / allow reads | `deny-most` narrows home-directory reads; jail only | Next turn |
| `extra_paths` | list / empty | Up to six read grants for `deny-most`; an entry that resolves to the home directory, an ancestor of it, or a credential store or file the profile denies is logged at ERROR and dropped | Next turn |
| `write_paths` | list / empty | Up to six write grants for `deny-most`, readable as well as writable. Refuses everything `extra_paths` refuses, plus entries reaching a shell rc, a git config, a systemd or autostart unit, a LaunchAgent, a directory on the daemon's PATH, or an agent config tree (`~/.claude`, `~/.codex`, `~/.agents`). A refused entry is logged at ERROR and dropped. The list catches common mistakes; it is not a substitute for granting the narrowest tree that works. Inside a grant, `.git/hooks`, `.git/config` and the file behind a linked `cron.yaml` or `config.yaml` stay read-only unless named as their own entry | Next turn |
| `egress` | string / `gated` | `gated`: CONNECT proxy asks about hosts outside `egress.allow`; `open`: tunnels any public host without asking (private/metadata/port rules still refuse); `"off"`: no proxy, no outbound HTTPS (brokered model calls still work under `jail`) | Next turn or job |
| `broker_only_loopback` | boolean / `true` (bundled; code default when unset everywhere is `false`) | macOS jail only: limit loopback to published broker/proxy ports plus `macos_loopback_ports`. The bundled template ships `true` and merges under your file, so an existing install that never set it gets it on upgrade; only an explicit `false` (or legacy env) re-opens every host loopback service. Linux namespaces are always broker-only, so the key is inert there. An unrecognised value narrows (on) and logs an ERROR | Next turn |
| `macos_loopback_ports` | list of integers / empty | Allow additional localhost ports in a macOS jail with `broker_only_loopback` enabled. The whole worker can contact any listener on those ports. Ports must be 1 through 65535. The turn fails if the configured ports and dynamic services together exceed five distinct ports. | Next turn |
| `scope_sessions` | boolean / `true` | Give each chat thread its own agent session store, so a jailed turn reads/writes only its own transcripts; jail only in effect. Unset and unrecognised values stay on; only an explicit `false` restores the legacy shared store (every thread can then read every other thread's transcripts). Turning it on carries each codex thread's rollout into its per-workspace home on the next turn | Next turn |
| `strict_namespaces` | boolean / `true` | Linux jail only: also unshare PID, IPC, UTS and cgroup namespaces, so a jailed turn sees only its own processes. Unset and unrecognised values stay on. Set `false` only on a host whose kernel/AppArmor policy refuses the extra unshares — the jail then fails to start loudly rather than degrading, and doctor warns while it is off | Next turn |

Each route accepts `"off"`, `env` or `jail`. The most specific rule takes
precedence over the section default, which takes precedence over the global
mode for agents. A shell command with neither an exact rule nor an explicit
scheduler default keeps its original host execution. An explicitly routed
`"off"` turn uses the host login and does not receive a broker endpoint,
including for ChatGPT. Without routing blocks, the standalone
`agent.codex.chatgpt_via_broker` option keeps its previous behavior.
See [rolling out one channel or job](../how-to/enable-sandboxing.md#start-with-one-channel-or-job).

In `jail` mode, the agent may read the global Claude configuration needed to start but
cannot persist turn-created global `~/.claude` settings, hooks, or plugins. The
workspace-created `CLAUDE.md`/`AGENTS.md` persona symlinks remain intentional and are
still loaded by the backend CLIs; this read-side policy is about untrusted handoff and
configuration writes, not those persona links.

### Named sandbox profiles

Use an exact channel or job selector with `{mode: jail, profile: NAME}`.
Names use ASCII letters, digits, underscores and hyphens. A missing profile,
unknown rule field or any mode other than `jail` fails validation. An agent
profile controls model selection separately.

```yaml
sandbox:
  mode: "off"
  fs: deny-most
  broker_only_loopback: true
  profiles:
    google-ping:
      tools:
        gws:
          allow: ["gmail users getProfile"]
    review:
      hosts: [docs.example.org]
      credentials:
        /anthropic: ["POST v1/messages", "POST v1/messages/count_tokens"]
      tools:
        gh:
          allow_read_only: ["api"]
          exact: [["pr", "list", "--limit", "5"]]
  chat:
    slack:
      C0123456789: {mode: jail, profile: review}
  scheduler:
    jobs:
      sys-ping-gws: {mode: jail, profile: google-ping}
```

Configure corresponding global command and destination rules first. For a
shell script outside the workspace, include its approved read grant in both
lists. Every profile field defaults to empty.

| Field | Effect |
|---|---|
| `tools` | Tool name to `allow`, `allow_read_only` and/or `exact`. The first two use the normal command broker prefix semantics. Each `exact` entry matches an entire argv vector after the executable. Global refusals still apply. Profiled host CLIs get no extra `allow_paths` outside the workspace. |
| `hosts` | Exact lowercase CONNECT hosts on port 443, subject to the existing egress policy. This controls network contact. It grants no managed login. |
| `credentials` | Broker route prefix to exact uppercase HTTP method and path tail pairs. Example `/chatgpt: ["POST backend-api/codex/responses"]`. Each named account needs its own route. Base route restrictions still apply. Additional SDK operations may be needed. |
| `extra_paths`, `write_paths` | Keep only matching entries in the corresponding global path lists. Use the same path spelling. |
| `macos_loopback_ports` | Keep only matching ports from the global additional-port list. Broker ports are automatic. |

Profiles use deny-most and restricted loopback on macOS. They suppress
direct Claude OAuth handoff and hide Codex login files. Provision the model
broker and explicitly list the required operations. Jobs cannot approve
exceptions. A profile denial cannot be widened by a chat approval.

Credential routes authorize method and path. Query parameters, request bodies
and CLI stdin still need provider-side controls. CONNECT cannot inspect TLS
payloads. Host CLIs execute with their configured host credentials. Restrict
commands that accept arbitrary recipients or destinations. Workspace,
shared memory, transcript and same-user trust rules still apply. See the
[rollout guide](../how-to/sandbox-rollout.md).

## `agent`

| Key | Type / default | Values and effect | Lifecycle |
|---|---|---|---|
| `backend` | string / `claude` | `claude`, `codex`, or `stub` (scripted test backend, gated — see [Stub backend](#stub-backend)) | Next turn |
| `claude.mode` | string / `native` | `native`, `pty`, or `ollama` | Next turn |
| `claude.model` | string / unset | Passed to Claude in native/pty mode | Next turn |
| `claude.effort` | string / unset | `low`, `medium`, `high`, `xhigh`, `max`; applies in native **and** pty mode, and unset lets the CLI read its own `effortLevel`; an unaccepted level is ignored with a warning | Next turn |
| `codex.mode` | string / `native` | `native`, `pty`, or `ollama`; `pty` runs codex's interactive UI in a hosted pane, and degrades to `codex exec` with a log line when there is no pane | Next turn |
| `codex.model` | string / unset | Passed to Codex native mode | Next turn |
| `codex.effort` | string / unset | `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`; applies in native **and** pty mode, and unset lets codex read its own `model_reasoning_effort`; an unaccepted level is ignored with a warning | Next turn |
| `codex.chatgpt_via_broker` | boolean / `false` | Codex signed in with ChatGPT only. The credential broker holds `auth.json`, adds the token to each model call, and refreshes it; the jail hides the file from the turn. Starts the broker even with the sandbox off. Startup fails if `auth.json` holds no ChatGPT login. Not for `ollama` mode or an API key | Next turn |
| `ollama.model` | string / unset | Required when either backend mode is `ollama` | Next turn |
| `ollama.effort` | string / unset | Effort for the ollama-served model, whichever backend runs under it; wins over the backend's own `effort` key | Next turn |
| `ollama.context_window` | integer / unset | Window that `ctx N%` and `auto_compact_pct` measure against in ollama mode; unset reports the token count but no window, so both stay off | Next turn |
| `ollama.cache_ttl_min` | integer / unset | How long ollama keeps a prompt cached, in minutes; idle compaction uses it in ollama mode, and unset skips those chats | Next turn |
| `auto_compact_pct` | integer / unset | `1..100`; invalid disables automatic compaction | Immediate |
| `idle_compact` | boolean / `false` | Compact a quiet chat shortly before its prompt cache expires; `true`, `1`, `yes` or `on` switches it on | Immediate |
| `idle_compact_tokens` | integer / `200000` | Smallest context an idle compaction acts on; invalid uses the default | Immediate |
| `idle_compact_lead_min` | integer / `5` | Minutes before the cache expires that a chat becomes eligible; invalid uses the default | Immediate |
| `skills_cache_ttl_seconds` | number / `3600` | `<=0` probes on every query; invalid uses default | Immediate |
| `pricing_ttl_seconds` | integer / `604800` | `0` always refreshes; negative never expires | Immediate |
| `pane` | boolean / true | Host each turn in its own tmux server so the dashboard's live view mirrors the agent's terminal; `false`, `0`, `no` or `off` switches it off, anything else leaves it on. Inert without tmux | Next turn |
| `pty.auto_install` | boolean / false | Install missing claude-pty without prompting | Startup |
| `pty.auto_refresh` | boolean / true | Re-splice incomplete pty hooks | Startup |
| `profiles` | mapping / unset | Named overrides of the keys above, named by a cron entry's `profile` or by `channel_profiles`. Same nesting and same key names; an omitted key inherits the global value. Resolved and CLI-checked at daemon start | Next turn |
| `channel_profiles` | mapping / unset | Platform (`slack`, `telegram`) → channel id → profile name. Every conversation in a mapped channel runs on that profile; see [One channel on a profile](#one-channel-on-a-profile). Fully checked when `claude-slack`, `claude-telegram` or `claude-jobs` starts; afterwards each turn re-checks the table's structure and its own channel's row, and resolves the profile it names, but never re-runs the CLI check | Next turn |

`pane` and the per-backend `mode` answer different questions. `mode` picks what runs
— `claude.mode: pty` for claude's TUI, `codex.mode: pty` for codex's — and `pane`
picks whether it is mirrored. Keeping them apart means a break in one backend's
interactive path costs that backend its UI rather than taking the other's mirror
away with it.

With `pane` off, every turn runs as a plain child and the live view falls back to
tailing the session transcript. Native `claude -p` and `codex.mode: native` are never
worth hosting either way: their panes would show stream JSON and plain lines.

Automatic compaction requires a reliable context-window reading. Native and pty
derive one. Ollama cannot, so it is inert there until `ollama.context_window`
supplies one; manual `$compact` remains available either way.

Idle compaction runs only for chats this daemon served since it started, and only
inside the cache lifetime: 30 minutes on codex and an hour on claude. While
`idle_compact` is on, claude turns get `CLAUDE_CODE_PROMPT_CACHE_TTL=1h`, forwarded
past the sandbox too, because the 5-minute default leaves no window. A value in the
daemon's environment wins, and a claude turn left on 5 minutes is skipped.

That setting applies to every claude turn outside ollama mode, including chats far
under `idle_compact_tokens`. A 1-hour cache write costs about 2x the base input price,
against 1.25x for the 5-minute default, so each turn's new context costs more to cache.
Reads cost the same. The trade pays off when chats come back between 5 and 60 minutes
later; a daemon whose chats rarely do pays the higher write price for nothing.

The daemon reads only its own process environment. A `CLAUDE_CODE_PROMPT_CACHE_TTL` in
the `env` block of claude's `settings.json` overrides the process environment inside
claude, so a `5m` set there makes claude cache for 5 minutes while the daemon counts on
an hour. Idle compaction then runs after the cache has expired and pays the full price
for the pass. Leave the variable out of `settings.json` when this is on.

Ollama mode uses `ollama.cache_ttl_min`. Ollama's cache is implicit: it honours no
`cache_control` TTL and no `keep_alive`, and documents no lifetime. Measured on two
cloud models, `glm-5.3-flash` hit at 3 and 6 minutes and missed from 11 minutes on.
`deepseek-v4.1-flash` hit at 3, 6, 11, 31 and 46 minutes and missed at 21 and 61. So
the lifetime runs from under 11 minutes to over 46 depending on the model, and a model
can miss and then hit again, which points at routing. The value is a best estimate,
and unset skips ollama chats. Claude under ollama needs nothing more: its token count is
the routed model's own, and the idle compaction reads only that count, never the window.

### Profiles

A profile answers the same questions the block above does, for one cron entry or one
chat channel at a time. A `cron.yaml` entry names one with `profile: cheap`, and
`channel_profiles` (below) names one per channel; anything that names none runs on the
settings above, unchanged.

```yaml
agent:
  backend: codex
  codex:
    mode: native
    model: gpt-5
    effort: high

  profiles:
    cheap:
      codex:
        model: gpt-5-mini
        effort: low
    local:
      codex:
        mode: ollama
      ollama:
        model: qwen3:30b
```

Three rules decide what a profile does.

1. **Anything it leaves out is inherited.** `cheap` above changes the model and the
   effort and keeps everything else, `local` changes the mode and lets the `ollama`
   block supply the rest.
2. **A profile beats the matching environment variable.** Everywhere else in this
   file the environment wins, so a deployment cannot lose a daemon-wide default to a
   file nobody edited. A profile is neither daemon-wide nor a default.
3. **It overlays the same key space, so it is inert in the wrong place.** A `codex:`
   block under a claude backend does nothing, exactly as the global `agent.codex.model`
   does nothing there. Set `backend` in the profile too, or move the override under
   the backend that is running.

Every profile is resolved and its CLI checked when the daemon starts, so an
uninstalled backend or a mode typo refuses to start rather than failing on the first
fire of whichever entry names it. Profiles that differ only by model share one check.

The model is part of the session identity, so a keyed entry whose profile changes its
model starts a fresh transcript rather than resuming one that model never wrote.
Effort is not, so raising it leaves the transcript alone.

#### One channel on a profile

`channel_profiles` runs every conversation in one chat channel on a named profile.
A DM is mapped the same way, by its own id (a Slack `D…` id, a Telegram private chat
id); channels and DMs without a row keep the global settings:

```yaml
agent:
  profiles:
    triage:
      claude:
        model: haiku
        effort: low
  channel_profiles:
    slack:
      C0123456789: triage
```

- **Layering.** The channel's profile replaces the global block as the base. Account
  selection applies on top of it: a routed account that sets `model` wins over the
  profile's model, and one that sets `mode` wins over its mode. An account that moves
  into or out of `ollama` mode without setting `model` takes the global
  `<backend>.model` rather than the profile's. Effort comes from the profile, since an
  account cannot set it. A
  conversation's `$model` pin applies last, so a pin made in a mapped channel wins over
  both, effort included when the pin names one. A bare `$model` names the channel's
  profile in its report.
- **Refusals at start.** A platform other than `slack` or `telegram`, a value that is
  not a mapping, or a row that does not name a profile defined under `profiles` stops
  `claude-slack`, `claude-telegram` and the `claude-jobs` worker from starting; all
  three run the same backend check. Every profile a row names is resolved and its CLI
  checked then, like any other profile.
- **Edits while running.** The file is read per turn. Each turn re-checks the table's
  structure and its own channel's row, then resolves the profile that row names,
  re-validating its backend, mode, ollama model and key types exactly as at start;
  only the CLI check waits for a restart. A row that fails, or names a profile that no
  longer resolves, fails that channel's turns: the turn is not run, the sender gets the
  usual resend offer, and the daemon log names the problem, the same as a fault in the
  global `agent` block. Every other channel and DM keeps running. A structural defect
  (an unknown platform key, a platform entry or the whole table that is not a mapping)
  fails every conversation on every platform, DMs included, except one the frontend
  cannot place in a channel, since there is no telling which channels it meant to
  move. A channel whose row fails never
  runs on the global model in its place. Two cases are not looked up at all and run on
  the global configuration: a conversation the frontend cannot place in a channel, and
  any conversation while the operator file cannot be parsed, since none of that file,
  this mapping included, is then in effect.
- **Sessions.** A chat session's identity is its chat id and its `/new` state, not its
  profile, so mapping a channel that already has threads does not restart them. When
  the profile changes only the model or effort, their next turn resumes the same transcript on the new model, as
  a global model edit would. One difference from a `$model` pin: a pin drops the
  conversation's cached context reading, a configuration edit does not, so the first
  automatic-compaction check after the change still measures against the previous
  model's window. When the profile sets `backend` or `mode`, the channel switches
  exactly as a global `backend` or `mode` edit would, not as a plain resume: after a
  backend change a thread resumes that backend's own transcript if it has one, and is
  otherwise carried over through the cross-backend handoff. Cron differs here: a keyed
  entry's session identity includes the backend, mode and model its profile resolves
  to, so changing any of those starts a fresh transcript, while an effort-only change
  keeps it.
- **Why not `routing`.** `routing.<platform>.channels` picks an *account*, not a model.
  Configuring any account switches every chat into account mode, an account cannot set
  effort, and a Claude account with no `home` runs without the daemon's
  `CLAUDE_CONFIG_DIR`, so the CLI falls back to its own default directory.

## `accounts`

Optional mapping from an account alias to a CLI profile. Aliases contain no credentials.
If `accounts` and `routing` are absent, existing account behavior stays unchanged.
An edit to account definitions applies from the next turn or job. The brokers are rebuilt with the new routes; see [Restart-required settings](settings.md#restart-required-settings).

| Key | Type / default | Values and effect | Lifecycle |
|---|---|---|---|
| `<alias>.backend` | required string | `claude` or `codex` | Next turn |
| `<alias>.home` | path or null / null | Existing CLI profile directory; `~` expands to the operator home | Next turn |
| `<alias>.mode` | optional string | `native`, `ollama`, or `pty`; overrides the backend mode | Next turn |
| `<alias>.model` | optional string | Overrides the model; specify the served model for `ollama` mode | Next turn |

For Claude, `home: null` leaves `CLAUDE_CONFIG_DIR` unset.
An explicit `~/.claude` sets that variable and can select different login state.
For Codex, `home: null` selects `~/.codex` for authentication.
Codex keeps the daemon's default configuration source; an account home selects credentials, not its `config.toml`.
Omitted `mode` and `model` inherit the existing agent settings.
Account homes must be separate directories. Do not nest them inside another account home or a daemon base profile.

The daemon shares only transcripts for its workspace across Claude account contexts.
It does not merge the operator's complete personal histories.
Codex uses a separate home for each workspace and account, with shared workspace sessions.
The daemon does not copy Codex credentials into that home.

## `routing`

| Key | Type / default | Values and effect | Lifecycle |
|---|---|---|---|
| `defaults.<backend>` | alias or nonempty alias list / unset | Default account for `claude` or `codex`, including jobs | New conversation |
| `<platform>.channels.<id>.<backend>` | alias or nonempty alias list / unset | Account for a Slack channel or Telegram chat | New conversation |
| `<platform>.users.<id>.<backend>` | alias or nonempty alias list / unset | Account for the user who starts the conversation | New conversation |

Supported platforms are `slack` and `telegram`. Use stable platform identifiers.
Quote Telegram numeric identifiers. Telegram `channels` keys are chat identifiers; `users` keys are sender identifiers.
See [Select accounts by channel or user](../how-to/select-accounts.md) for a complete example.

Selection follows this order:

1. Use the matching channel rule for the active backend.
2. Otherwise, use the initiating user's rule for that backend.
3. Otherwise, use the backend default.
4. If no rule selects an account, keep the existing daemon account behavior.

The daemon saves the alias and ordered fallback list per platform, conversation session, and backend.
Replies and resume keep that selection, including after a daemon restart.
Another participant does not change the account by replying.
A new Slack thread or Telegram `/new` selects again.
Routing does not select a backend; existing backend and model controls still apply.

A missing account, wrong backend, or invalid selected profile fails explicitly.
A string pins the selected account. A nonempty ordered list permits fallback after provider-confirmed exhausted credits or quota.
Every alias must name the same backend. The daemon never selects an account outside the saved list.
Routing edits affect new conversations, including the list they save.

Each turn starts with the saved account, then follows the list and wraps around.
The daemon attempts each alias at most once per turn and saves the successful replacement.
If all accounts are exhausted, the turn fails with a clear error.
Temporary rate limits, generic HTTP 429 responses, overload, model capacity, authentication errors, and network errors do not trigger fallback.
There is no quota polling or background rotation.

After partial work, retry requires a durable native transcript with completed tool results.
The replacement continues from that transcript and does not replay the original request.
An unknown or incomplete checkpoint stops automatic retry.
Workspace history already spans account profiles; replacement accounts receive that history.
Only configure a fallback list when every account may receive the same messages and tool results.
Jobs use backend defaults; this version has no per-job account override or account command.

## `watchdog`

| Key | Type / default | Values and effect | Lifecycle |
|---|---|---|---|
| `stale_seconds` | number / `90` | How long a live process may go without a heartbeat before `claude-watchdog` restarts it; non-numeric, zero, or negative warns and uses the default | Immediate |

Read per run by a one-shot process, so an edit applies on the next scheduler
tick with nothing to restart.

The threshold is deliberately higher than the dashboard's 15 second staleness
window. That one decides a colour, where being early is free; this one decides a
restart, which costs every turn in flight, and the heartbeat coroutine can be
briefly starved by a poll cadence or a slow tracker call.

`claude-watchdog` acts only on a daemon whose process is alive and whose
heartbeat has gone stale. It never starts a stopped daemon: nothing on disk
separates a crash from a deliberate stop or from the middle of an upgrade. See
[Recover a wedged daemon](../how-to/recover-a-wedged-daemon.md).

## `interim`

| Key | Type / default | Values and effect | Lifecycle |
|---|---|---|---|
| `progress` | boolean / false | Show the agent's mid-turn narration in one progress message in the thread | Immediate |
| `warmup_seconds` | number / `300` | Silence before a turn's progress message first appears; `0` shows it from the first line; negative or invalid uses default | Immediate |
| `min_gap_seconds` | number / `300` | Shortest gap between two updates of the progress message; `0` updates it on every line; negative or invalid uses default | Immediate |

Interim progress needs a line-by-line stream, so it is inert under `agent.claude.mode:
pty` and on a frontend that does not implement progress delivery (today, Telegram).
Claude native/ollama provides the required stream, and so does every Codex mode: Codex narrates from its rollout, which a hosted pane does not change. It posts only
in DMs and group DMs, is paced by `warmup_seconds` and `min_gap_seconds` so a short turn
produces nothing and a long one a periodic update, and it does not count against
`slack.reply_soft_limit`.

A turn normally has one progress message, and each update appends to it, so the
message grows into a timeline of the turn. Each update adds how long the turn has run,
then the agent's newest 3 lines of that gap, each cut to 200 characters. When the
message can hold no more (Slack caps a progress block at 2,900 characters and the
message text at 3,800 bytes, and CJK reaches the byte cap first) the update starts a
new message carrying only itself, and later updates append to that one. A failed edit
does the same. Progress messages stay in the thread after the turn ends, whether it
answered, failed, timed out, or was stopped with `$stop`: the reply says what the agent
concluded, and these say how it got there. The next turn starts a new message and never
appends to an earlier turn's.

## `egress`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `allow` | list of hostnames or IP addresses / packaged list | Tunnel without asking | Immediate, next CONNECT |
| `private_allow` | list of hostnames or IP addresses / empty | Permit explicitly listed names to resolve to private or loopback addresses | Immediate, next CONNECT |
| `never_ask` | list of hostnames or IP addresses / packaged list | Refuse without offering approval | Immediate, next CONNECT |
| `tunnel_ttl_seconds` / `tunnel_max_bytes` | positive number / grant-aligned, 1 GiB | Per-tunnel lifetime and byte cap; `0`/`off`/`none` disables the byte cap | Next session |
| `allowed_ports` | list of ports / `[443]` plus listed | CONNECT ports permitted (listed ports add to 443) | Immediate, next CONNECT |
| `session_max_bytes` | positive integer / 4 GiB | Aggregate bytes one session proxy carries before refusing new CONNECTs; `0`/`off`/`none` disables | Next session |
| `max_concurrent_tunnels` | positive integer / `64` | Tunnels open at once per session; `0`/`off`/`none` disables | Next session |
| `preapproved_ttl_seconds` | positive number / `3600` | Lifetime of a pre-approved or ungated tunnel; `0`/`off`/`none` disables | Next session |
| `idle_timeout_seconds` | positive number / `900` | A tunnel idle this long in both directions closes; `0`/`off`/`none` disables | Next session |

Operator lists are unioned with packaged lists. They cannot subtract packaged model
hosts or metadata denials, and the metadata names are also compiled in, so even a
damaged bundled template cannot re-open one. Matching is exact-host only: no
wildcards, no suffix match. An entry that is not a hostname or an IP address is
dropped with an error naming it, and the rest of the list applies — except a
type error in `never_ask` (not a list, a non-string entry), which under
`security.strict_config: enforce` refuses to load rather than silently dropping
your own never-ask additions; `warn` degrades to the packaged list. A non-list
`allow`/`private_allow` falls back to packaged entries with an ERROR. Link-local
addresses stay refused even in `private_allow`. `allow` alone never bypasses
public-address validation; use `private_allow` only for a known local service, and
note a `private_allow` entry also waives the `allowed_ports` gate for that host.
`allowed_ports` only ever adds to 443 — there is no spelling that removes 443.
The operator is asked before the name is resolved for an unlisted host; after
approval the answer is private-checked and the address pinned, so DNS rebinding
between approval and dial does not widen the grant. Policy is re-checked at tunnel
registration, so removing a host or revoking a grant mid-dial cuts the tunnel
before bytes cross. Caps: a tunnel lives at most its grant-aligned TTL (or
`tunnel_ttl_seconds`) and `tunnel_max_bytes`; pre-approved/ungated tunnels live at
most `preapproved_ttl_seconds`; idle tunnels close after `idle_timeout_seconds`;
one session proxy carries at most `session_max_bytes` across at most
`max_concurrent_tunnels` tunnels. `0`/`off`/`none` disables the named bound —
that is an explicit opt-out of a bound, not a default. An allowed host is a
covert channel: TLS payloads are not inspected.

## `commands`

`tools` is a list merged over packaged tools by `name`. An edit applies from the next turn: the next turn builds fresh shims and brokers from the file.

| Tool field | Type / default | Meaning |
|---|---|---|
| `name` | non-empty string / required | Executable shimmed onto the agent PATH |
| `readback` | list of command prefixes / empty | Commands refused because they reveal or change credentials |
| `readback_flags` | list of strings / empty | Flags that make any command reveal a credential |
| `allow` | list of leading subcommand prefixes / empty | Positive command allowlist; empty or absent denies every invocation except a help request (`<words> --help`, `-h` or `--version` last with no earlier flag, or a leading `help`) |
| `allow_read_only` | list of leading subcommand prefixes / empty | Prefixes admitted only when the invocation reads |
| `allow_api_writes` | list of `METHOD path` / empty | `gh` only, with `api` on `allow_read_only`. The exact REST writes that may still run, such as `POST repos/my-org/*/issues/comments/*/reactions`. `*` is one path segment |
| `allow_paths` | list of paths / empty | Trees outside the workspace that absolute path arguments may reach |
| `boolean_flags` | list of strings / empty | Flags that never take the next token as a value when the subcommand is read |
| `value_flags` | list of strings / empty | Flags that always take the next token as a value when the allowlist reads the subcommand; the readback check ignores it. A flag cannot be in both lists |
| `cwd` | `workspace` or `neutral` / `workspace` | The folder the real CLI starts in. `neutral` is `/`, so a settings file the agent wrote cannot steer the CLI. The CLI then cannot open workspace files by a relative path |
| `env_passthrough` | list of names / empty | Additional daemon variables forwarded to the real CLI |

The whole section requires a chat-daemon restart. Removing a packaged refusal is
allowed but logged as a warning. Arguments and flags after an allowed prefix are passed
through, so the broker is not a full CLI-semantics parser; scope the credential itself.
A flag before the subcommand is refused unless it is listed in `boolean_flags` or
`value_flags`, and the refusal tells the agent to move it after the subcommand.
Operator overrides replace packaged entries by name. They do not inherit the packaged
`allow` list, so an override that omits it disables that tool.

## `permissions`

| Key | Type / default | Values and effect | Lifecycle |
|---|---|---|---|
| `mode` | string / `off` | `off` or `ask` | Next turn |
| `claude_mode` | string / `default` | `default`, `acceptEdits`, `manual`, `auto` | Next turn |
| `ttl_seconds` | positive number / `1800` | Lifetime assigned to new grants | Next grant |
| `timeout_seconds` | positive number / `300` | Operator answer window for subsequent requests | Next turn |

`bypassPermissions` and `dontAsk` are rejected under `ask`. `auto` delegates decisions
to a model and is not a security boundary. Cron and background jobs get no
interactive tool approvals (their turns run `bypassPermissions`): nobody is
watching to answer. That is not "ungated" overall — a job's egress, command-broker
and credential-route asks are **refused without asking** (`DenyAllGate`), so a job
only reaches hosts, commands and routes already pre-authorized in config.

## `slack`

Slack keeps a bounded watermark for the 100 most recently active conversations,
where a thread COTF answered in counts as its own conversation. After a daemon
restart, the initial Socket Mode connection scans conversations whose last
processed message was within the previous 24 hours, using the same catch-up an
in-process reconnect uses: channel history and thread replies, paged to the end,
oldest first, at most 500 messages per scan. The same scan first retries
messages whose handler raised before they reached the agent
(`state/slack.failed_events.json`, up to 100 events, kept for 24 hours).
The processed-event ledger discards Slack redeliveries, so a message found by
both paths still runs once. This is deliberately recent-conversation recovery,
not an unbounded workspace history replay. None of these bounds is a setting.

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `allowed_senders` | list / token identity | Humans or explicitly listed bot IDs allowed to trigger | Immediate |
| `blocked_senders` | list / empty | Deny list; wins over allowed | Immediate |
| `silent_senders` | list / empty | Heard, never answered: plain messages run with no reply; commands and taps are dropped (see below) | Immediate |
| `bot_policies` | mapping / empty | Per-allowed-bot pre-agent gate; see below | Immediate |
| `stats` | string / `summary` | `off`, `summary`, `detailed`; invalid uses summary | Immediate |
| `slash_command` | string / unset | Bot-token Slack command | Restart required |
| `job_command` | string / `$job` | Prefix for background work; empty disables | Restart Slack |
| `alert_target` | string / unset | Slack channel or DM id for alerts: cron and job failures, a Slack message handler that raises (at most one alert per 30 minutes), and a failed startup canary; unset disables alerts | Next alert |
| `unlisted_bots` | string / `ask` | What a post from an unlisted bot that tags the agent gets: `ask` drops it and posts an approval card, `allow` answers it (mention-only), `drop` only logs it. See [Unlisted bots that tag the agent](#unlisted-bots-that-tag-the-agent) | Immediate |
| `bot_approval_expiry_days` | integer / `0` | How long a first-contact card **Allow** lasts, in days; `0` is never. An expired allow stops being honoured and the bot's next tagged post raises a fresh card. **Ignore** never expires. An invalid value fails closed: no allow is honoured until it parses | Immediate |
| `startup_canary` | boolean / `false` | At startup, run one agent turn that must answer `PONG`; a failure is logged, shown in the dashboard and `claude-tui status`, and sent to `alert_target`. Costs one small turn per start: a new session, a one-line system prompt, and on claude no tools, skills, MCP servers or CLAUDE.md files | Startup |
| `progress_end_label` | boolean / `false` | When a turn ends, add `✓ Completed` or `■ Stopped` as the last line of its progress timeline in a DM or group DM | Immediate |
| `session_cap` | positive integer / `1000` | Retained thread sessions; invalid uses default | Immediate |
| `reply_soft_limit` | positive integer / `10` | Turns admitted per thread before `$continue` is required; a turn counts when it reaches the agent, so messages queued behind a running one are counted too | Immediate |
| `reply_limit_notice_seconds` | non-negative number / `0` | Seconds the `$continue` notice is held before posting, so it lands after the sender's burst rather than between two of their messages; `0` posts it immediately | Immediate |
| `mention_notice_seconds` | non-negative number / `0` | Seconds an untagged channel message waits before the bot tells the sender, in an ephemeral message only they see, that it only sees messages tagging it; one notice per burst of untagged messages, once the sender has been quiet this long, with no limit on repeats (a sender who keeps chatting untagged after tagging gets one after each pause), and only for someone who has tagged the bot there; the notice has a button that runs the sender's untagged messages since their last tag, oldest first, as if they had tagged; `0` disables the notice and records no per-thread state for it | Immediate |
| `personas` | mapping / empty | Per-chat instructions file, replacing the data-root `CLAUDE.md`; keys are channel id, channel name, sender id, `dm`, or `default` | Immediate |

Persona values are paths relative to the data root and must resolve inside it. A value
that escapes it, does not exist, or is not a string is refused with an ERROR naming the
key, and that chat falls through to its next key, then `default`, then the data-root
`CLAUDE.md`. `telegram` and `jobs` take a `personas` mapping too, keyed by chat id and
job key. See [Persona](persona.md) for the full key order.

Use `allowed_senders: ["*"]` to allow every human sender. The quotes are required:
a bare `*` starts a YAML alias and makes the configuration invalid.

`*` allows any human but never implicitly allows bots. With a bot token, list your own
human Slack ID or your DMs are ignored.

`bot_policies` is keyed by an allowed bot's `B…` id. Supported modes are `all`
(every message reaches the agent), `selective` (`process_if` decides), and `drop`
(nothing does).

`process_if` and `drop_before_ai` are ordered lists of your own patterns, because
which of a bot's messages deserve an agent turn is specific to that bot and that
workspace. Each entry is a mapping with a `name` and a `match`, where `match` is a
regular expression applied to the message text with `re.IGNORECASE` and no other
flag. `DOTALL` is deliberately off, so `.` does not cross newlines in a message
flattened from blocks and attachments; write `(?s)` in your own pattern if you want
it. The first matching rule wins and its `name` becomes the audit reason.

`explicitly_mentions_agent` is the one bare string allowed, and only in
`process_if`. It is a structural test rather than a text match, so there is no
pattern an operator could write for it.

Under `selective` an event matching nothing is dropped. `drop_before_ai` does not
decide that. It labels it: a matched rule replaces `unmatched` in the audit line so
a known routine event is distinguishable from a message no rule describes.

When `audit_dropped_events` is true (the default), the normal Slack log records only
the bot id, channel id, event timestamp, and decision reason — not the message text.
It defaults on because this gate discards work before the agent sees it, and a
pattern that does not match what its author expected should be a log line rather
than silence. An invalid policy logs an error once per configuration and drops that
bot's posts until it is fixed: a policy nobody can parse must not widen into the
trusted-bot default. `silent_senders` remains independent: it applies only to an
allowed event.

A `bot_policies` entry for a bot that is **not** in `allowed_senders` is dormant: it
does not admit the bot by itself. If the bot is admitted by a first-contact card or
by `unlisted_bots: allow`, the entry takes effect only narrowed to the mention-only
ceiling (`selective`, a mention required, no `$` commands). Its `process_if` and
`drop_before_ai` rules still apply on top. The full entry as written applies
only once the operator lists the bot in `allowed_senders`. The card shows the entry
and says so, so an approver is never unknowingly activating a permissive policy.

### Unlisted bots that tag the agent

`slack.unlisted_bots` decides what happens to a post from an unlisted bot that tags the
agent. An untagged post from an unlisted bot is always dropped, at DEBUG.

| Value | A tagged post from an unlisted bot | Lifecycle |
|---|---|---|
| `ask` (default) | Dropped and logged at INFO (`skipped: untrusted ... bot_id=B...`). The first such post raises a card, described below. | Immediate |
| `allow` | Answered, with the same implied mention-only policy an allowed bot gets. Logged at INFO as `admitted unlisted bot B...`. No card. | Immediate |
| `drop` | Dropped and logged at INFO. No card. | Immediate |

An unknown value acts as `ask` and logs one WARNING, so a typo cannot admit bots.
`blocked_senders` wins in every mode, and so does a prior **Ignore** decision:
`allow` does not resurrect a bot an approver already refused. `allow` trusts every bot in the
workspace that can put the agent's mention in a post, including integrations that relay
outside text; use it only where that is acceptable.

With `ask`, the first tagged post raises a card in `alert_target`. The card names the bot, its app, the channel and a link to the post,
and shows the start of the text. It has two buttons:

| Button | Effect |
|---|---|
| Allow (only when it tags me) | The bot is admitted in every channel, only when it tags the agent, with no `$` commands (the implied mention-only ceiling). A `bot_policies` entry of your own for that bot is shown on the card and applies only narrowed to that ceiling (its rules still narrow further); it takes effect as written only if you also list the bot in `allowed_senders`. The post that raised the card is answered once, if it is under 24 hours old. The allow lasts until revoked, or for `bot_approval_expiry_days` if set; the card states which. |
| Ignore | No more cards for that bot, and `unlisted_bots: allow` does not override the decision. Its drops keep the INFO line. |

- Only `slack.approvers` may press. With an `allowed_senders` of `"*"` and no
  approvers, nobody can, so no card is posted and a WARNING says why.
- No `alert_target`: the INFO line only.
- A bot in `blocked_senders` or `silent_senders` gets no card.
- One card per bot is open at a time, at most 20 cards across all bots, and an
  unanswered card expires after 7 days. Open cards live in memory, so after a
  restart the bot's next tagged post asks again.
- The answers are stored in `DATA_DIR/state/slack-bot-approvals.json` (0600), never in
  `config.yaml`. To revoke one, delete its entry, or add the bot to `blocked_senders`,
  which wins over an allow. Both take effect on the next message. `doctor` lists the
  standing allows (who approved, when, and whether they expire) as the
  `slack.bot_approvals` posture row.

### Silent senders

A sender in `silent_senders` is heard and never answered. It must also be allowed.

- **A plain message** runs a turn as usual, and the turn's reply is not posted.
- **A `$` command is dropped** before it posts or reaches the agent: `$stop`,
  `$compact`, `$model`, `$continue` (with any text after it, which does not run),
  and the `job_command` trigger, bare or with a task, while the job queue is on.
  Nothing is aborted, compacted, pinned or queued, a dropped `$continue` leaves
  the thread's gated backlog in place, and the message is marked processed. Text
  that only looks like a command (`$stop now`, or the trigger with the queue off)
  is a plain message.
- **A slash command, message shortcut or skill-picker submit is dropped.** Slack
  gets its acknowledgement and nothing else: no response, no anchor message, no
  picker, no turn.
- **A button tap is dropped**: a suggestion button, the Continue and replay
  buttons on the gate and mention notices, and an approval card's buttons. A
  dropped suggestion tap leaves the menu as it was. A silent person cannot answer
  the approval card on their own turn: somebody else must, or the request is
  denied when it times out.
- **No notices.** An untagged channel message gets no mention notice. A message
  over the reply soft-limit is gated (it takes the lock reaction and waits in the
  thread's backlog) with no notice, and a notice already pending for somebody
  else in the thread is left as it is. The silent sender cannot clear the gate.
  Somebody else can: the Continue button on that person's own gate notice runs
  the thread's backlog, the silent sender's messages included, and a typed
  `$continue` from that person resumes the thread and discards the backlog. A
  turn parked at restart gets no recovery notice either: the journal keeps the
  turn's suppression, so removing the sender from the list later does not
  bring the notice back.

What still shows for a silent sender's plain message: the reactions on it, the
assistant status line under a bot token, and an approval card if the turn needs
a grant. The journal preserves reply suppression across restart. A compaction
(automatic or `$compact`), a slash command and a picker run have no source
reaction and leave the next message's suppression flag in place.

## `telegram`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `allowed_user_id` | integer / required | Sole authorized user and fallback approval DM | Immediate |
| `stats` | string / `summary` | `off`, `summary`, or `detailed` | Immediate |
| `alert_target` | integer / unset | Telegram chat id for alerts: cron and job failures, and the Slack daemon's own failures; unset disables alerts | Next alert |
| `personas` | mapping / empty | Per-chat instructions file, keyed by chat id or `default` | Immediate |

Changing `allowed_user_id` immediately revokes the previous ID for messages and approval
taps. An invalid edit retains the last valid startup ID and logs an error.

## `suggestions`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `enabled` | boolean / `false` | Ask the agent to end each chat reply with follow-up buttons instead of the static shortcut list | Next turn |

While enabled, the agent's own follow-up questions render as buttons and the static
shortcut list is suppressed; a reply without a suggestions block shows no buttons at all.

## `jobs`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `queue_kind` | string / `file` | Queue adapter shared by producer and worker | Restart Slack and jobs |
| `concurrency` | integer / `1` | Concurrent agent processes; below 1 uses 1 | Next pass of the worker loop |
| `poll_interval_s` | number / `2.0` | Idle queue polling interval | Next pass of the worker loop |
| `timeout` | number / agent default | Per-job wall clock; `<=0` means unlimited | Next job |
| `workspace_keep_days` | integer / `30` | Retention for finished one-shot job workspaces; `0` keeps them forever. A job with a session key keeps its workspace indefinitely | Next daily sweep |
| `keyed_workspace_max` | integer / `0` | Keyed job workspaces kept per platform. Over the cap, the least recently touched are deleted at worker startup, with their agent sessions. `0` keeps them all | Next daily sweep |
| `diagnose_failures` | boolean / `false` | Experimental. Appends deterministic signals read from the run's own transcript to a failed job's alert. codex and claude; another backend alerts exactly as before | Live |
| `max_attempts` | integer / `3` | Poison-job bound: a job claimed this many times without completing is dead-lettered to `failed/` and the origin is notified/alerted, instead of running again. Below 1 falls back to 3 with a warning | Restart jobs (read at queue construction) |
| `require_signed` | boolean / `true` | Queue payloads are HMAC-SHA256 signed at enqueue (and re-signed at claim/requeue stamps). An invalid signature is quarantined and never runs, in either mode. An *unsigned* payload is a pre-signing legacy file: required (default) quarantines it like a forgery; `false` is the one-time migration mode — unsigned legacy files run with a warning and are re-signed at claim. Read per operation, so flipping it for a migration needs no restart; an unparseable value fails closed (required). Turn it back on once the legacy queue has drained | Immediate |
| `queue_key_file` | path / `<data dir>/.jobs-queue.key` | Signing key file, created mode 0600 on first enqueue, deliberately outside the maildir. Every producer and the worker must share the same key file or payloads verify as forgeries. Back it up with the queue: losing it quarantines every queued job; rotating it does the same to jobs signed under the old key | Restart producers and jobs |
| `retry_backoff_s` | number / `30` | Delay before a requeued (crashed/interrupted) job becomes claimable again; `0` makes it immediately claimable | Restart jobs (read at queue construction) |
| `producer_item_max_chars` | integer / `4000` | Longest single producer-item string interpolated into a prompt; longer values are truncated, and item values are sanitized/fenced as untrusted data. Out-of-range or non-integer falls back to 4000. Read by `claude-cron` per fire | Next fire |
| `personas` | mapping / empty | Per-job instructions file, keyed by the job key or `default` | Immediate |

A timeout carried by a cron job overrides the worker default for that job.

Concurrency is capped at two layers, and the effective limit is the smaller:
`jobs.concurrency` bounds agent processes this worker runs, and
`limits.max_concurrent_turns` (default 4) is the cross-process pool shared by
chat daemons and the jobs worker on one data dir — excess turns queue rather
than spawn. A cron entry's `max_concurrent` is a third, per-entry cap on
outstanding work; raising it cannot exceed either layer below it. See
[Background work](../explanation/background-work.md#concurrency-caps).

## `logs`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `keep_days` | integer / `30` | Retention; `0` disables pruning, invalid uses default | Next prune/startup |
| `host_tag` | string / short hostname | Host component in log filenames | Startup and daily rollover |

## `daemons`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `restart_command` | string / unset | Command that starts a frontend, when a service manager owns it | Immediate |

Leave it unset and the supervisor starts each daemon itself, as a child of whatever ran
the command. That is right for a deployment you drive with `claude-tui start` and a
terminal.

Set it when a service manager owns the daemons, which is the usual shape on a server.
Stopping works either way, because systemd and launchd leave a deliberately stopped
service alone. Starting does not: without this, `claude-tui start`, `claude-tui restart`
and the dashboard's upgrade leave the manager's unit inactive while an unsupervised copy
serves traffic.

`{frontend}` is replaced with the frontend name, so one template covers every unit. The
command runs through a shell, and the supervisor then waits for the daemon's heartbeat,
so a command that prints nothing is fine.

```yaml
daemons:
  restart_command: systemctl --user restart cotf-{frontend}
```

## `upgrade`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `command` | string / derived from the install | Shell command `claude-tui upgrade` runs to activate new code | Immediate |
| `prepare_command` | string / derived from the install | Shell command that runs first, with the daemons still serving | Immediate |

An upgrade is up to two commands, split by whether the daemons have to be down for them.
`prepare_command` runs first, while every daemon still serves, so it is where the network
round trip belongs. `command` replaces the code the daemons are running, so they stop for
it and start again afterwards.

Leave both unset and they follow how the copy was installed. A git checkout gets
`git fetch` then `git merge --ff-only && uv sync`, from the repository root. A
`uv tool install` gets `uv tool upgrade <tool>` in one step, because uv builds the
replacement environment itself. Any other shape refuses to guess and asks for `command`.

Set `prepare_command` only when the split is safe for your command. A daemon still serving
reads whatever the prepare step changes, so a fetch is fine and a checkout is not. Setting
`command` alone keeps the single-step behaviour: an opaque command is not split for you.

See [Upgrade safely](../how-to/upgrade-safely.md).

## `extensions`

Deployment code that runs at fixed points, instead of a patch to cotf's own files.
Each key is a list of `module:attribute` import paths. The hooks run in list order.
The section is absent by default, which means no hooks.

| Key | Protocol (version) | Called | When a hook raises | Lifecycle |
|---|---|---|---|---|
| `intake` | `IntakeHook` (2) | `claim` on each chat message; `after_record` right after its journal entry is written; `dispatch` before each agent turn; `prompt_suffix` appended to the prompt of a turn the agent runs; `cancel` on `$stop`; `on_failure` when a queued turn raises | The turn fails (closed) | Restart required |
| `recovery` | `RecoveryHook` (2) | `owned` and `resume` at startup recovery; `tick` on the idle loop | Logged, that hook skipped (open) | Restart required |
| `jobs` | `JobsHook` (2) | `wrap(runner, notifier)` once, when the jobs worker starts | Logged, that hook skipped (open) | Restart required |
| `slack_suggestion` | `SuggestionHook` (2) | `before_record(press)` after the thread is registered, before the press ledger records it | The press is refused (closed) | Restart required |
| `slack_route` | `SlackRouteHook` (1) | `record` when a message becomes a pending turn; `annotate` when its journal route is built; `restore` when a journaled route is re-registered after a restart (True suppresses the reply); `forget` when the session is dropped | The turn fails (closed) | Restart required |
| `slack_event` | `SlackEventHook` (1) | `pre_dispatch(event)` at three stages of each Slack message: `received` (before any sender gate), `parsed` (sender and text read, before the allowlist and mention gates), `admitted` (every gate passed). True stops normal ingest | The event fails and is kept for retry (closed) | Restart required |

Every kind also takes `on_start()` and `on_stop()`, sync or async. The chat daemon
starts intake and recovery hooks right after loading them and stops them at
shutdown; the Slack frontend does the same for its three kinds, the jobs worker for
its own. A start that raises stops startup. A stop that raises is logged and the
other hooks still stop. `on_stop` can run more than once and must be idempotent.

Intake and suggestion hooks fail closed because a skipped hook could let out a reply
the hook exists to stop. Recovery and jobs hooks fail open so that one broken hook
cannot stop the daemon.

A callable attribute (usually a class) is called once with an `ExtensionContext`
carrying the platform and the frontend; anything else is used as it is. Every method
is optional. A hook that sets `api_version` must name a version its subsystem still
accepts: the version in the table, or an older one (each version only adds optional
methods). A path that does not import, or a version this build does not accept,
stops startup. The protocols are in
`src/claude_on_the_fly/extensions.py`.

## `security`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `strict_config` | string / `enforce` | `enforce` (default): broken security config **refuses to load** instead of degrading to weaker bundled defaults, at three places — (1) the whole file: unparseable YAML, duplicate keys, or `config.yaml` not a regular file; (2) unknown keys: an unrecognised top-level section, or an unrecognised nested key inside a security section; (3) a security section that is not a mapping, or a security field whose value cannot be read as its type. Security sections are `accounts`, `routing`, `egress`, `commands`, `permissions`, `sandbox`, `slack`, `telegram`, `security`, `policy`, `jobs`, `broker`, `limits`, `agent`, `verified_reply`, `extensions`. Individual readers add their own refusals on top (e.g. a malformed `egress.never_ask`, an unusable `permissions` block, a bad `commands` tool entry). `warn` restores the old degrade-and-log behaviour for a migration window: the broken piece falls back to bundled/code defaults and everything else still loads. An unrecognised `strict_config` value itself is an error in both modes | Immediate |
| `taint` | string / `warn` (new installs seed `enforce`) | Execution-risk taint gate for cloned/downloaded content: `enforce` refuses to execute tainted paths until a path+digest-bound approval clears them; `warn` logs; `off` disables | Immediate |
| `output_sanitize` | string / `on` | Sanitize untrusted output (ANSI/control stripping, secret-shape masking, length caps) before prompts/logs; `off` disables the command-broker pass | Next turn |

## `limits`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `max_concurrent_turns` | integer / `4` (bundled; unset inherits it, no unlimited spelling) | Cross-process cap on concurrent agent turns: daemons/jobs sharing a data dir share one slot pool (`state/limits/`, strictest declared limit wins; different data dirs share only via a common absolute `COTF_LIMITS_STATE_DIR`); excess turns queue | Next turn |
| `turn_timeout_seconds` | number / unset | Default turn timeout when a caller passes none | Next turn |

## `policy`

Unified allow/ask/deny manifest, dual-read with the legacy sections; the
stricter verdict wins and policy can only narrow legacy behaviour.

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `mode` | string / `observe` (new installs seed `enforce`) | `off` ignores the block; `observe` logs what enforcement would change; `enforce` applies deny/ask verdicts and hides denied tools from shim generation | Next turn |
| `default` / `defaults` | `ask` or `deny` | Verdict for subjects no entry matches (per kind: command, host, credential, tool) | Next turn |
| `entries` | list / empty | `{name, kind, decision, scope, quota?}` rows; malformed entries raise. A `quota` on an `allow` entry is counted by the caller (one tunnel/request/execution) and refuses past the limit | Next turn |

## `broker`

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `privsep` | string / `enforce` | Where broker credentials live. `enforce` (default, existing installs included): each frontend/jobs daemon spawns `cotf-brokerd` as a child process holding the keychain/codex/env credentials, command execution and approval grants, reached over a peer-credential-checked Unix socket with a per-start token; the frontend holds only a client token and placeholder route templates, and its broker-credential environment is scrubbed. Route-scope widening inside brokerd has no operator channel and fails closed (403) instead of asking. `legacy` is the explicit opt-out: credential and command brokers run in the frontend process, which then holds every broker credential in memory; startup logs a WARNING. An unrecognised value enforces | Restart required |
| `scope_enforce` | string / `enforce` | Credential-broker route sub-scope (method × path tail, plus allowed query keys). `enforce` (default, new installs included) refuses out-of-scope calls, or asks the operator where an approval channel exists; in privsep mode there is no channel inside brokerd, so it refuses. `warn` only logs scope misses and is an explicit migration opt-in, never the shipped posture | Immediate, next request |
| `git_owners` | list / none | GitHub owners whose repositories a jailed turn may clone, fetch and push with plain git. The broker adds this host's `gh` login. A named sandbox profile does not get it. See [broker a command](../how-to/broker-a-command.md#let-a-jailed-turn-use-git-with-github) | Restart required |

## Approvers

Triggering the agent and approving a widening are separate privileges.

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `slack.approvers` | list of `U…`/`W…` ids / unset | Who may click approval buttons. Unset: the explicitly named allowed senders approve (under a bot token the bot's own id is removed; under a user token your own id stays). If allowed senders contain `*`, approvers must be explicit or **nobody** can approve. An explicit empty list also means nobody. A malformed list (not a list, blank/non-string entry, `*`, or a `B…` bot id) approves nobody. An approver need not be an allowed sender; once the list is written out, an allowed sender is not automatically an approver. `blocked_senders` wins over both. Legacy env: `SLACK_APPROVERS` | Next turn |
| `telegram.approvers` | list of integer user ids / unset | Who may tap approval buttons. Unset: `telegram.allowed_user_id` approves. Set: only the listed ids approve — even the allowed user cannot, unless listed. An explicit empty list or a malformed list means nobody can approve, and cards are then denied up front rather than posted unanswerable. Legacy env: `TELEGRAM_APPROVERS` | Next turn |

See [Enable tool approvals](../how-to/enable-tool-approvals.md#name-the-approvers)
for the operator procedure.

## Stub backend

| Key | Type / default | Effect | Lifecycle |
|---|---|---|---|
| `agent.backend: stub` | string | Deterministic scripted backend for tests/development; no API, CLI, network, or credentials. Never production. **Gated:** outside the test suite, selecting it is refused unless `COTF_ALLOW_STUB=1` (also `true`/`yes`) is in the daemon's real environment, so a copied test config cannot silently serve scripted replies. It logs a warning on construction | Restart required |
| `agent.stub.mode` | string / `native` | Only `native` exists; anything else refuses to start | Next turn |
| `agent.stub.model` | string / `stub` | Model label reported in footers | Next turn |
| `agent.stub.scenario` | path / unset | Scenario YAML/JSON inside the data dir; escaping paths are refused | Next turn |
