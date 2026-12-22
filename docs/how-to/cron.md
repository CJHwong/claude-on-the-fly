# Cron

Run agent prompts and shell commands on a schedule. Two daemons cooperate:
`claude-cron` decides *what* to work on, `claude-jobs` runs it.

To test just one definition under the sandbox, set
`sandbox.scheduler.jobs.<name>` in `config.yaml` using the exact entry
name. The rule covers the command, producer and any resulting agent turns.
See [the rollout guide](enable-sandboxing.md#start-with-one-channel-or-job).

Write `~/.claude-on-the-fly/cron.yaml`:

```yaml
entries:
  # 1. plain: one job per fire, fresh session each time
  - name: standup
    cron: "30 6 * * 1-5"          # Mon-Fri 06:30
    prompt: "Summarise yesterday's merged PRs and post them to the team channel."
    timeout: 1800                 # optional, default 1800s, max 86400
    profile: cheap                # optional, an agent.profiles block in config.yaml

  # 2. producer: the command lists work items, each becomes its own job
  - name: jira
    cron: "*/2 * * * *"
    max_concurrent: 3             # how many of THIS entry's items run at once
    max_fires: 3                  # fires against an unchanged item before parking
    producer_timeout: 300         # seconds for the command below; default 120, max 3600
    prompt_file: ./prompts/jira.md
    command: |
      acli jira workitem search --jql 'assignee = currentUser() AND status not in (Done)' \
        --fields key,status,summary --limit 20 --json \
        | jq -c '.[] | {key, status: .fields.status.name, summary: .fields.summary}'

  # 3. side effect: no prompt, no agent, just runs
  - name: prune
    cron: "0 4 * * *"
    command: ~/scripts/prune.sh --verbose
```

Then run both daemons:

```bash
uv run claude-cron    # fires entries, enqueues work
uv run claude-jobs    # runs the queued work
```

Output goes to `~/.claude-on-the-fly/logs/cron-<name>-<host>-<date>.log`, agent
replies included. Config edits are picked up within a minute, no restart.
`prompt_file` is re-read on every fire, so editing a brief takes effect next fire. The
dashboard's cron tab shows the highlighted entry's command and prompt, with a
`prompt_file` inlined, so you can read what an entry runs without opening the file. Press
`v` there for the daemon log instead.

For entries a real deployment runs, see [Cron recipes](cron-recipes.md).

The built-in daily workspace sweep runs by default, removing workspace output older than 30 days (memory, outbox, personas and git trees are protected). It also holds each chat's attachment `inbox/` below its upload cap (1,000 files or 200 MiB) with a message's worth of headroom, oldest files first, so the next upload fits after a trim instead of meeting an inbox trimmed to exactly full. Only the workspace-root attachment inbox is trimmed this way; a project's own `project/inbox/` folder is ordinary workspace content. The cron engine inserts the job automatically. Set top-level `workspace_retention_days: N` to change the age; zero disables the age sweep, and a built-in `inbox-trim` job then keeps only the inbox cap.

A second built-in sweep runs at 03:45 and removes scratch entries (`$COTF_SCRATCH`) unused for 14 days. On macOS it also removes each chat's temp directory (`/private/tmp/cotf-<hash>`) unused for the same period. Set top-level `scratch_retention_days: N` to change the age; zero disables both. Installs sharing one macOS user share those temp directories, so the shortest retention any of them sets is the one that applies.

## Entry types

| Keys | What happens |
|---|---|
| `prompt` or `prompt_file` | One job per fire. Keyed to the entry, so a slow run blocks the next fire instead of overlapping. Fresh session every time. |
| `command` + a prompt | Producer. Each stdout line is one work item; each becomes a job whose session **resumes** across fires. Runs in the background, one at a time per entry. |
| `command` alone | Subprocess run for its side effects. No job, no agent. |

`prompt` and `prompt_file` are mutually exclusive. `max_concurrent` above 1 needs
a `command`, since without one there is only ever a single item.

## Writing a producer

The command must print **one JSON object per line**, each with a `key`:

```
{"key":"ACE-1","status":"In Progress","summary":"Fix the thing"}
{"key":"ACE-2","status":"Backlog","summary":"Other thing"}
```

`jq` emits an array by default, so pipe through `jq -c '.[]'` to get lines.

The `key` is what makes dedup and session resume work: an item already queued or
running is not enqueued again, and the next fire for the same key continues the
same agent session rather than starting over.

**Emit a field that moves when the work moves.** This is the one rule worth
getting right. Each item is fingerprinted, and an item whose fingerprint has not
changed after `max_fires` fires is *parked* until it does — that is what stops an
item the agent cannot advance from being worked forever.

For a Jira poller, that field is `status`. Note that `acli jira workitem search`
rejects `updated` outright (`field 'updated' is not allowed`), so status is what
you have, and it works: if your workflow moves a ticket's status as the agent
progresses, progress is visible. An agent that only comments will park after
`max_fires`, which is usually the right outcome — three attempts with no movement
is when a human should look.

**One producer runs at a time per entry.** The command runs in the background, so
it does not hold up any other entry due in the same minute, but a fire that
arrives while the previous run is still going is skipped and logged:

```
cron jira: producer from a previous fire is still running, skipping this fire
```

Nothing is lost, since the next fire polls again. Seeing that line repeatedly
means the command takes longer than the gap between fires: widen the cron
expression, or make the command faster. Raise `producer_timeout` only if the
command is being killed part-way, which logs `timed out after Ns` instead.

Emit the object's fields consistently. Templates render strictly, so an item
missing a field the template references is skipped with a warning. Give optional
fields a default in `jq`:

```
jq -c '.[] | {key, status: .fields.status.name, priority: (.fields.priority.name // "none")}'
```

## Prompt templates

Both `prompt` and `prompt_file` are [Liquid](https://shopify.github.io/liquid/)
templates. A producer's items arrive as `item`:

```markdown
Work on {{ item.key }}: {{ item.summary }}
Current status: {{ item.status }}

Transition the ticket as you progress. Stop when it is done.
```

A plain entry has no `item`, and referencing one is rejected when the config
loads rather than at 3am.

## Failure handling

A key whose job fails backs off exponentially (10s, 20s, 40s… capped at 5min)
instead of retrying every poll. A success clears the streak, and an item that
*changes* skips the wait — new information should not sit behind a backoff.

Failures also alert to a monitoring surface when one is configured: set
`slack.alert_target` (a Slack channel or DM id) or `telegram.alert_target` (a
Telegram chat id) in `config.yaml`, and a failed agent run, a side-effect
command that exits non-zero, or a producer that exits non-zero posts a compact
heads-up there. Within 30 minutes of an entry's alert, its next failures
reply under that alert instead of posting a new one. Unset, failures stay
in the entry's log as they always did. Both settings need a restart of
`claude-jobs` and `claude-cron`.

## Catching up after a stop

When `claude-cron` starts, it logs and alerts every fire it missed while it was
stopped. A fire missed by less than a minute, as in a quick restart, runs late instead
and sends no alert. To also run an entry once after a stop, give it a window:

```yaml
  - name: release-notes
    cron: "0 18 * * 1-5"
    catch_up: 6h
    command: ./discover.py --now "$COTF_SCHEDULED_AT"
```

If the daemon was down at 18:00 and starts again before midnight, the entry fires
once, with `COTF_SCHEDULED_AT` set to the 18:00 time. A prompt reads the same value as
`{{ scheduled_at }}`. Use it in any entry that checks the clock, so a late run still
does the missed run's work.

The same window covers a run that a stop cut. If a restart cancels the entry's command
at 18:02 and the daemon starts again at 18:03, the entry fires once more at 18:03 with
`COTF_SCHEDULED_AT` set to 18:00. The command must be safe to start twice for one
scheduled time. For example, it can find a round that the cut run left running and wait
for it, instead of starting a second round.

## Checking your config

```bash
uv run claude-tui   # then `d` for doctor
```

Doctor parses the config and compiles every template, so a bad cron expression, a
missing `prompt_file`, or a template typo shows up before you start the daemon.
`claude-cron` also refuses to start on a config it cannot load.

## Running one entry on a different model

Every entry shares the daemon's agent config by default. A job that reads three
files and posts a line does not need the same model as one that reviews a diff, and
one global setting cannot serve both.

Name the difference in `~/.claude-on-the-fly/config.yaml`:

```yaml
agent:
  backend: codex
  codex:
    model: gpt-5
    effort: high

  profiles:
    cheap:
      codex:
        model: gpt-5-mini
        effort: low
```

Then point the entry at it with `profile: cheap`. Keys the profile leaves out are
inherited, so `cheap` above changes the model and the effort and nothing else. See
[config.yaml](../reference/config-yaml.md) for the full rules.

Two things to know before you use it:

- A bare `command:` entry cannot take a profile. It runs a shell and never reaches
  an agent, so the config refuses it rather than accepting a setting that would do
  nothing.
- Changing a profile's **model** changes the session identity. A producer entry,
  whose items resume across fires, starts a fresh transcript on the next fire.
  Changing only the **effort** does not.

An unknown profile name fails when the daemon loads the config, and a profile
naming a backend whose CLI is not installed stops the daemon from starting. Neither
waits for the entry to fire.

## Concurrency

Three stacked caps, smallest wins:

- `max_concurrent` on an entry — how much of *that entry's* work may be
  outstanding at once. Default 1.
- `jobs.concurrency` on the worker — how many agents the worker runs at once.
  Default 1.
- `limits.max_concurrent_turns` — the cross-process pool chat daemons and the
  worker share on one data dir. Default 4 (bundled); excess turns queue.

## Coming from `schedule.yaml`

The first `claude-cron` start migrates an existing config for you: it writes
`cron.yaml` and renames the original to `schedule.yaml.migrated`.

The migration is a text move, not a rewrite. Exactly one line changes, the root
`jobs:` key becoming `entries:`, and everything else survives byte for byte
because your comments are the part of a config that cannot be regenerated. That
also means a `script:` + `args:` pair is left exactly as you wrote it: it still
loads (the two are read as one `command:`), and `command:` is simply the current
spelling if you want to modernize it later.

The flip side of preserving comments is preserving stale ones, so notes describing
the old key names come across too. The migrated file says as much at the top. To
start over from the fully commented current example, delete `cron.yaml` and open
the config from the TUI, which re-seeds it.

Nothing is destroyed and the migration is idempotent: it is a no-op once
`cron.yaml` exists, so it will never overwrite a config you have since edited.
