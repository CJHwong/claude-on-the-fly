# Upgrade safely

An upgrade fetches the new code while the daemons keep serving, then stops them, swaps the
code, and starts them again. The daemons are down for the swap alone.

Warning: a turn an agent had already started is resumed with a note telling it to check
what it already did, but a side effect it had completed before the stop cannot be undone.

Chat turns, background jobs, and cron commands all come back by themselves afterwards.

## Upgrade from the terminal

```bash
claude-tui upgrade
```

The command reports what it is about to interrupt, asks to continue, runs the prepare step
with the daemons still up, stops them, runs the activate step, and starts them again:

```
upgrade: git fetch (daemons stay up), then git merge --ff-only && uv sync   [git checkout at /srv/cotf]
pending work:
  slack: 1 running, 2 queued (resumes after the restart)
  jobs: 1 running, 3 queued (resumes after the restart)
  cron: 1 running (cancelled, runs again at its next scheduled time, or on start with catch_up)
stop everything and upgrade? [y/N]
```

A prepare step that fails stops the upgrade before anything is stopped, so a fetch that
cannot reach the network costs an error message rather than an outage. Use `--yes` to skip
the prompt in a script. Use `--no-resume` to leave the daemons stopped.

The daemons start again even when the activate step fails, so a failed swap leaves the old
build running rather than nothing.

A running cron command does not resume. The stop cancels it. If its entry has `catch_up`,
it runs again once when the daemon starts, for the same scheduled time, as long as that time
is inside the window. Otherwise it runs again at its next scheduled time: for an hourly entry
at most an hour away, for the last run of the day tomorrow. Jobs it already queued are kept. A command that starts its own
detached process (`start_new_session`) keeps that process running, so only the command's
wait for it is cancelled.

Chat turns and jobs are on disk and come back on their own. A chat turn is written to
`state/<platform>.turns.json` before it runs, so a stop delays it rather than destroying it:
the daemon replays it on the next start, and tells the person it may be repeating itself.

Two narrow cases do not come back, and the count cannot show them because the heartbeat it
reads does not carry either one. A turn already replayed twice is parked rather than run a
third time, and a turn older than the 30-minute TTL is dropped. Both mean something already
went wrong before this upgrade.

## Upgrade from the dashboard

Press `U`. The modal shows the same commands, which step costs uptime, and the same pending
work. The dashboard relaunches itself on the new code once the daemons are back, and writes
both steps' output to `~/.claude-on-the-fly/logs/upgrade-<host>-<date>.log`.

## The two steps

An upgrade is up to two commands, split by whether the daemons have to be down for them.

| Step | When it runs | What belongs in it |
|---|---|---|
| `prepare_command` | First, with every daemon serving | Work that changes nothing a running daemon reads. A fetch. |
| `command` | Second, with the daemons stopped | Work that replaces the code underneath them. A merge, a checkout, a sync. |

The split is what keeps the outage short. A command that changes files a daemon loads has to
be in the second step; a command that only reaches the network belongs in the first one.

## Choose the commands

Leave both unset unless the derived commands are wrong for your deployment:

| Install | Prepare | Activate |
|---|---|---|
| Git checkout | `git fetch` | `git merge --ff-only && uv sync` |
| `uv tool install` | none | `uv tool upgrade <tool>` |
| Anything else | none | Refused; set `upgrade.command` |

A `uvx --from git+...` run needs no upgrade: it fetches the current code at every start.

```yaml
upgrade:
  prepare_command: git fetch --tags
  command: git checkout v1.4.0 && uv sync
```

Set `prepare_command` only when the split is safe. Everything it changes is read by a daemon
that is still serving, so a fetch is fine and a checkout is not. Setting `command` alone
keeps the single-step behaviour, because an operator's own command is not split for them.

## When a service manager owns the daemons

On a server, systemd or launchd usually owns the daemons rather than the terminal that
started them. Stopping them still works, because a service manager leaves a deliberately
stopped service alone. Starting them does not: the supervisor would start a child of the
process running the upgrade, so the manager's unit would read inactive while an
unsupervised copy served traffic. Nothing brings the unit back on its own either, because
the manager reads the external stop as a clean exit.

Set `daemons.restart_command` and the supervisor asks the manager instead:

```yaml
daemons:
  restart_command: systemctl --user restart cotf-{frontend}
```

`{frontend}` is the frontend name, so one template covers every unit. The supervisor runs
the command and then waits for that daemon's heartbeat, so `claude-tui start`,
`claude-tui restart` and the dashboard's `U` all put the daemon back where it belongs.

To upgrade by hand on such a host, use the manager rather than `claude-tui upgrade`:

```bash
systemctl --user stop cotf-slack cotf-cron cotf-jobs
uv tool upgrade claude-on-the-fly
systemctl --user start cotf-slack cotf-cron cotf-jobs
```

## What each daemon does when it stops

| Daemon | Pending work | On stop |
|---|---|---|
| Slack, Telegram | Running turn, queued turns | Both are journaled and resumed on the next start, silently |
| `claude-jobs` | Claimed job | The origin thread is told; the job re-runs at the next start |
| `claude-cron` | Running command | Named in the daemon log; the entry fires again on schedule |

Stop, restart, and stop-all also report pending work and give the daemon 20 seconds to
send those notices. `--force` cuts the grace to 5 seconds, which stops the notices
mid-send. Use it only when a daemon is already unresponsive.

## What comes back, and what does not

A chat turn is written to `~/.claude-on-the-fly/state/<platform>.turns.json` when it
is accepted, so recovery also covers a crash, an OOM kill, and `--force`, not only a
clean stop.

| State when the daemon stopped | On the next start |
|---|---|
| Queued, never started | Runs, exactly as sent |
| Already running | Runs again, told to check what it already did first |
| Stopped on purpose with `$stop` | Nothing. You stopped it |
| Older than 30 minutes | Dropped, so yesterday's question does not resurface |
| Already retried twice | Offered back instead, since retrying is what kept failing |

Both ends of the pause are silent on Slack, and each state has its own reaction:

| Reaction | Means |
|---|---|
| 🔄 | Interrupted by a stop. It resumes when the daemon is back |
| ⏳ | Waiting its turn behind other work |
| 👀 | Running now. Cleared when the reply lands |

There is nothing to read at either end. A turn with no message behind it (a slash
command) gets one short line instead, since there is nothing to put a reaction on.

A turn that was already running is resumed rather than held back, on the assumption
that you asked for the work because you want it done. Its prompt says a restart
interrupted it and asks it to check the current state before repeating anything that
writes, sends, or publishes. That is a mitigation, not a guarantee: a push or an email
it had already completed is out of reach.

The file holds the text of unanswered messages. It is denied to the agent in both
directions under `sandbox.mode: jail`, and the daemon proves that at startup, but it
is plain text on disk: it falls under the same retention thinking as
`~/.claude-on-the-fly/logs`.

## Default flips on upgrade, and how to opt out

An existing `config.yaml` is never rewritten. That does **not** mean an upgrade
changes nothing: bundled defaults merge under your file, and code defaults
apply where neither file says anything. Before upgrading a deployment that
matters, check which of these you are relying on the old side of, and pin the
opt-out in your own file first if you need it. A legacy environment variable,
where one exists, still wins over the file.

Only a **new install** (no config file yet) is seeded gated:
`sandbox.mode: env`, `permissions.mode: ask`, `security.taint: enforce`,
`policy.mode: enforce`. An existing install keeps its sandbox and permissions
modes exactly as set — both still default to `off` when absent.

These apply to existing installs on upgrade, because the key was never set:

| Flip | New behaviour | Opt out |
|---|---|---|
| `security.strict_config` | `enforce`: broken security config (unparseable file, unknown security key, malformed security section/field) refuses to load instead of degrading | Fix the config; or `security.strict_config: warn` for a migration window, then remove it |
| `broker.privsep` | `enforce`: credentials, command execution and approval grants move into a spawned `cotf-brokerd`; route-scope misses fail closed instead of asking | `broker.privsep: legacy` (startup WARNING; frontend holds every broker credential) |
| `broker.scope_enforce` | `enforce`: credential routes refuse method/path calls outside their measured scope | `broker.scope_enforce: warn` (logs only; migration opt-in) |
| `sandbox.broker_only_loopback` | Bundled `true` merges in: a macOS jail reaches only broker/proxy loopback ports | Explicit `sandbox.broker_only_loopback: false` (re-opens every host loopback service) |
| `sandbox.scope_sessions` | On: a jailed turn reaches only its own conversation's session store; codex rollouts are carried into per-workspace homes | Explicit `sandbox.scope_sessions: false` (shared store; cross-thread transcript reads/writes return) |
| `sandbox.strict_namespaces` | On: Linux jail also unshares PID/IPC/UTS/cgroup; a host that refuses fails the spawn loudly | `sandbox.strict_namespaces: false` (doctor warns) |
| `limits.max_concurrent_turns` | Bundled `4` merges in: excess turns queue instead of spawning unbounded agent CLIs; there is no "unlimited" spelling | Set your own higher value; `0`/negative are rejected |
| `jobs.require_signed` | `true`: unsigned legacy queue payloads are quarantined like forgeries; invalid signatures never run | `jobs.require_signed: false` for a one-time legacy-queue migration, then back to `true` once drained |
| Workspace retention | Daily sweep on by default, 30 days, even with no `workspace_retention_days` key | `workspace_retention_days: 0` in `cron.yaml` (removing the key restores 30). The `inbox-trim` job still runs: it removes the oldest files of an inbox over its upload cap, which a full inbox otherwise refuses forever |
| Unlisted bots with a `bot_policies` entry | A bot let in by an approval card or by `unlisted_bots: allow` must tag the agent and gets no `$` commands, whatever its `bot_policies` entry says | Add the bot to `slack.allowed_senders`; its entry then applies as written |
| Scratch retention | Daily sweep on by default: a scratch entry unused for 14 days is removed, even with no `scratch_retention_days` key | `scratch_retention_days: 0` in `cron.yaml` (removing the key restores 14) |
| Egress bounds | CONNECT only to port 443 unless `egress.allowed_ports` adds more; tunnel/session byte, lifetime, idle and concurrency caps apply | Add ports explicitly; `0`/`off`/`none` disables a named cap |
| `security.output_sanitize` | `on`: untrusted output is sanitized before prompts/logs | `security.output_sanitize: "off"` (command-broker pass only) |

These do **not** flip for an existing install: `sandbox.mode` and
`permissions.mode` (stay as set, `off` when absent), `security.taint`
(existing-install default `warn`) and `policy.mode` (existing-install default
`observe`). Turning those on is a deliberate edit plus a restart, which is
also the recommended order after an upgrade: strict config first, then
sandbox, then approvals, watching doctor and the logs at each step.

If `security.taint` is already `enforce`, this release refuses three more cases.
It refuses them only while the taint registry holds an entry:

1. A path the check cannot `lstat`, or a file it cannot read.
2. A file too large to fingerprint whose size equals a tainted file's size.
3. A command that names 512 or more paths. Split it into smaller commands.

In `warn` mode these cases log a `taint (warn)` line instead.
