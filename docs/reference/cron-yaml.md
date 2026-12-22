# `cron.yaml` reference

Path: `~/.claude-on-the-fly/cron.yaml`. The cron daemon reloads it at most one minute
after a valid save. A failed reload keeps the prior entries.

```yaml
entries:
  - name: standup
    cron: "30 6 * * 1-5"
    prompt: "Summarize yesterday."
```

## Top-level keys

| Key | Type / default | Constraints |
|---|---|---|
| `entries` | list / required | The entries below. The legacy root key `jobs` is accepted and migrated to `entries`. An empty list is allowed only when `workspace_retention_days` or `scratch_retention_days` is present |
| `workspace_retention_days` | integer / `30` | Age for the built-in daily workspace sweep (03:30 local), which runs **by default** whether or not this key is present. `N` changes the age (max 3650); `0` disables the sweep; removing the key restores 30. An entry named `workspace-retention` conflicts with the built-in job while the sweep is enabled. With `0`, a built-in `inbox-trim` job runs instead at the same time: it removes only the oldest files of an inbox over its upload cap (1,000 files or 200 MiB), because a full inbox refuses every new upload. It has no opt-out, and an entry named `inbox-trim` conflicts with it |
| `scratch_retention_days` | integer / `14` | Age for the built-in daily scratch sweep (03:45 local), which runs **by default**. It removes each top-level entry in a chat's scratch directory (`$COTF_SCRATCH`) when nothing inside it changed for `N` days, and a chat's scratch directory that is empty and unused for `N` days. On macOS the same sweep removes each chat's temp directory (`/private/tmp/cotf-<hash>`) when nothing inside it changed for `N` days; installs sharing one macOS user share those directories, so the shortest retention any of them sets applies. `N` changes the age (max 3650); `0` disables the sweep, temp directories included; removing the key restores 14. An entry named `scratch-retention` conflicts with the built-in job while the sweep is enabled |

## Entry fields

| Key | Type / default | Constraints |
|---|---|---|
| `name` | string / required | Unique; letters, digits, `_`, and `-` |
| `cron` | string / required unless `at` | Standard five-field expression |
| `at` | string / unset | One-shot fire time, in local time: ISO (`2026-09-19 09:00`, bare `2026-09-19`) or relative (`30m`, `2h`, `1d`). Mutually exclusive with `cron`; needs a `prompt` or `prompt_file` and no `command`. Fires once, then the entry is spent -- the fire is recorded durably, so a daemon restart cannot run it a second time. An `at` already in the past fires on the next loop tick (a daemon that was down at the fire time runs the work late rather than never). To run it again, set a new `at` |
| `prompt` | non-empty string | Mutually exclusive with `prompt_file` |
| `prompt_file` | path | Re-read every fire; relative to `cron.yaml` |
| `command` | non-empty shell string | Producer when paired with a prompt; side effect otherwise |
| `timeout` | integer / `1800` | `1..86400` seconds; bounds the agent run, or a bare command |
| `producer_timeout` | integer / `120` | `1..3600` seconds; bounds the producer command that prints the work list. Requires a producer |
| `max_concurrent` | integer / `1` | At least 1; above 1 requires a producer command |
| `max_fires` | integer / `3` | Unchanged fires before parking; `0` disables parking |
| `profile` | string / unset | Names an `agent.profiles` block in `config.yaml`; needs a prompt, since a bare command runs no agent |
| `min_tool_calls` | integer / `0` | Fewest tool calls a fire must make to count as a success; `0` is no floor. Needs a prompt, since a bare command runs no agent |
| `success_marker` | nonblank single-line string / unset | Requires a match on the first nonblank line of the final agent reply. Allows trailing spaces and tabs on a marker configured without them. Accepts `prompt`, `prompt_file`, and their producer forms |
| `catch_up` | string / unset | A window: `30m`, `2h`, `1d`. On start, if the entry's latest missed fire is inside the window, it fires once for that time. A command or producer that a stop cut also fires again, for its own scheduled time, under the same window. It fires at most 3 more times for one scheduled run, and not at all if the entry's schedule, command or prompt changed since the run started. Needs `cron`, not `at` |
| `record_usage` | boolean / `false` | Include the model and token usage in the entry's completion record. Needs a prompt, since a bare command runs no agent |

Every entry needs a prompt, prompt file, or command. A producer command writes one JSON
object per line with a non-empty `key`.

Any key outside this table is rejected at load. A key nobody reads would sit on a live
entry doing nothing and saying nothing, which reads exactly like a setting that works.
The legacy `script` and `args` are the exception: they are translated to `command`
before the check.

`timeout` and `producer_timeout` bound two different things. `producer_timeout` bounds
the command that prints the work list, and is measured in seconds. `timeout` bounds the
agent run each printed item becomes, and is measured in tens of minutes.

`min_tool_calls` catches a fire that ran and did nothing. A backend that answers
raises nothing, so an agent that refused, or replied without acting, is recorded as a
success and alerts nobody. Set the floor and a run below it is recorded `FAILED` and
alerts on the ordinary failure path. Leave it unset on an entry that legitimately has
nothing to do on some fires, or every such fire alerts.

Use `success_marker` when a job must report a specific completed outcome. For example:

```yaml
entries:
  - name: publish-cache
    cron: "0 6 * * *"
    success_marker: CACHE_PUBLISHED
    prompt: |
      Publish the cache and read back the generation. Compare it with the
      generation returned by publication. Only after they match, write
      CACHE_PUBLISHED as the first nonblank line of your final reply.
      If the operation or verification fails, report the failure instead.
```

The worker accepts the reply line as-is or with trailing spaces and tabs removed.
Case and leading spaces must match. Blank lines before it and details after it
are allowed. A partial match or a marker on a later nonblank line fails. The
failure uses the existing alert path and retains
the agent's reply. Backend errors and `min_tool_calls` still apply independently.
The worker checks what the agent reported. The prompt owns the artifact verification.
Upgrade both the cron producer and job worker before enabling this field. Older workers
ignore queue fields they do not recognize.

## Missed fires

The daemon records each scheduled fire of a `cron` entry. On start it counts the fires
that came due while it was stopped.

If an entry's only missed fire is less than 60 seconds old, the entry fires once, late,
for that time, and nothing is logged as missed or alerted. A restart takes seconds, and
one that crosses a due minute is a late fire, not an outage. Otherwise:

1. Each entry that missed fires logs `cron: missed <name> xN (last <time>)`.
2. The start sends one alert to the configured alert channel, headed
   `cotf-cron: missed fires while stopped`. The alert lists every entry that missed
   fires.
3. If the entry has `catch_up` and its latest miss is inside that window, the entry
   fires once, for the latest missed time only. An entry that missed several fires
   still runs once.
4. If the entry has `catch_up` and the stop cut its command or producer, the entry
   fires again for the cut run's scheduled time, if that time is inside the
   window. This is in addition to step 3, which is a different scheduled run, unless
   step 3 fired that exact time. The daemon drops the cut run, and says so in the
   missed-fires alert, if the entry's schedule, command or prompt changed, if its time
   is in the future, or after 3 repeats. A fire that cannot start (paused, refused,
   producer already running) keeps the record for the next start. A daemon that crashed
   counts the same as a stop.

An entry with no record yet (new, or first start after an upgrade) starts its record
then and replays nothing. A changed `cron` expression also starts a new record, so the
old schedule's times never count as missed. Fires missed while the daemon runs are not
caught up here; a late wake-up already fires them.

## Scheduled time

Every fire carries the local time it was scheduled for, with its offset, as `2026-10-28T18:00:00+08:00`:

- A prompt reads it as `{{ scheduled_at }}`.
- A command or producer command reads it as `$COTF_SCHEDULED_AT`.

A catch-up fire carries the missed time, not the restart time. A run-now fire carries
the time of the request.

An unknown `profile` fails at load, so a typo is caught when you save the file rather
than on the entry's next fire. Changing a profile's model changes the session identity,
so a keyed entry starts a fresh transcript on its next fire instead of resuming. Prompt text is strict Liquid; producer fields
are available under `item`.

The old root key `jobs` is accepted and migrated to `entries`. Legacy `script` plus
`args` is accepted and translated to `command`.

See [Run scheduled work](../how-to/cron.md) for examples and operating guidance.
