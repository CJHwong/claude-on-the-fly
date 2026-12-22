# Configuration files and lifecycle

Claude-on-the-fly reads three operator-owned files.

| File | Purpose | Reload |
|---|---|---|
| `~/.claude-on-the-fly/.env` | Credentials and `LOG_LEVEL` | Restart the affected daemon |
| `~/.claude-on-the-fly/config.yaml` | Shared, non-secret settings | Usually live; exceptions below |
| `~/.claude-on-the-fly/cron.yaml` | Scheduled entries | Within one minute |

See the exact schemas for [`config.yaml`](config-yaml.md), [environment
variables](environment.md), and [`cron.yaml`](cron-yaml.md).

## Precedence and upgrades

Legacy environment variables for `config.yaml` settings still work and win over YAML.
The daemon warns once and names the replacement key. New options are documented only
in YAML.

The first daemon start seeds `config.yaml` from the packaged template. An existing
operator file is never overwritten on upgrade. Missing fields inherit current packaged
defaults; open the packaged reference through `[g]` in the TUI to see new options.

Sections are merged independently — with one deliberate exception. Under
`security.strict_config: enforce` (the default), broken *security* config
refuses to load instead of falling back: an unparseable file, an unknown
top-level or nested security key, or a malformed security section/field stops
startup with the problem named. Security sections are `accounts`, `routing`,
`egress`, `commands`, `permissions`, `sandbox`, `slack`, `telegram`,
`security`, `policy`, `jobs`, `broker`, `limits`, `agent`, `verified_reply`,
`extensions`.
Non-security sections still degrade independently, and
`security.strict_config: warn` restores degrade-and-log everywhere for a
migration window. See the [`security` reference](config-yaml.md#security).

## Lifecycle vocabulary

| Lifecycle | Meaning |
|---|---|
| Immediate | The next authorization, policy, or formatting check reads it |
| Next turn | The next agent spawn reads it |
| New conversation | Account selection reads it before the first turn; saved conversations keep their account and fallback list |
| Next grant | Existing grants keep their expiry; newly requested grants use it |
| Startup | Read while constructing a frontend, worker, handler, or service |
| Restart required | The running process deliberately retains its startup value |

## Restart-required settings

| Setting | Restart | Reason |
|---|---|---|
| `extensions` | Chat and jobs daemons | Hooks are imported and bound once, at startup |
| `slack.slash_command` | Slack daemon | Registered with Slack at startup |
| `slack.job_command` | Slack daemon | Trigger and producer queue are constructed together |
| `jobs.queue_kind` | Slack and jobs daemons | Producer and worker must use the same adapter |
| `broker.privsep` | Chat and jobs daemons | Decides whether credentials live in `cotf-brokerd` or in the frontend process; brokers are constructed once either way |
| `broker.git_owners` | Chat and jobs daemons | Decides whether the git route exists; routes are built once at startup |

The chat frontend reports changes represented by `settings.RESTART_REQUIRED` on the
next turn. The jobs worker cannot post that notice; restart it explicitly after editing
worker settings.

`commands`, `accounts`, `agent.codex.chatgpt_via_broker` and `policy.mode` are not
restart-required. All four are built into the brokers when they start. After an
edit, the next turn, job or sandboxed cron command builds a fresh broker set from
the file. Turns already running keep the old set, which stops when the last of
them ends. If the fresh set cannot be built, that turn is refused and the old set
keeps running. Approval grants held in `cotf-brokerd` do not carry over to the
fresh set.

## Startup-only controls

These are not safe to describe as live even though they do not all appear in the
restart notification:

- `jobs.diagnose_failures` is read per failed job; no restart.
- `agent.pty.auto_install` and `agent.pty.auto_refresh` act during preflight.
- `logs.keep_days` acts when pruning runs, normally daemon startup.
- `logs.host_tag` selects the current log filename at handler construction; a daily
  rollover reads it again.
- `agent.profiles` is read per turn, so an edit to an existing profile takes
  effect on the next fire. Adding a profile is different: the CLI check that
  refuses a bad one runs during preflight, so a newly added profile is not
  validated until the daemon restarts.
- `agent.channel_profiles` is read per turn too. Each turn checks the table's
  structure and its own channel's row, and resolves the profile that row names, which
  re-validates that profile's settings. Only the CLI check runs during preflight, so a
  row pointing at a newly added profile is not CLI-checked until the daemon restarts.

## Validation

Under `security.strict_config: enforce` (the default), unknown top-level
sections, unknown nested keys inside security sections, malformed security
sections/fields and an unparseable file all refuse to load — a misspelled key
is a boundary you believe is set and is not. Unknown nested keys in
non-security sections are still only logged by their readers. Use doctor
after editing rather than treating a silent key as proof it was accepted:

```bash
uv run claude-tui  # press d
```
