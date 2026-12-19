# Configure background workers

Slack `$job` requests and cron prompts share one `claude-jobs` worker.

```yaml
jobs:
  queue_kind: file
  concurrency: 2
  poll_interval_s: 2
  timeout: 3600
```

Restart `claude-jobs` after editing any worker setting. Restart Slack too after changing
`queue_kind`, because its producer must construct the same queue adapter.

Use a bot token for job replies:

```dotenv
JOBS_SLACK_TOKEN=xoxb-...
```

Without it, the worker falls back to `SLACK_TOKEN`. A user token can make Slack ingest
the worker's result as a new request.

Concurrency is capped at two layers: `jobs.concurrency` bounds agent processes
this worker runs, and `limits.max_concurrent_turns` (default 4) is the
cross-process pool chat daemons and the worker share on one data dir — the
effective limit is the smaller, and excess turns queue. A cron entry's
`max_concurrent` is a further per-entry cap on outstanding work. A cron
entry's `timeout` overrides the worker default for its own job.

Queue payloads are HMAC-signed by default (`jobs.require_signed: true`, key at
`<data dir>/.jobs-queue.key` unless `jobs.queue_key_file` moves it): an invalid
signature is quarantined and never runs, and an unsigned pre-signing payload is
quarantined too unless you set `require_signed: false` for a one-time migration
of a legacy queue — turn it back on once that queue drains. Every producer and
the worker must share the same key file. `jobs.max_attempts` (default 3)
dead-letters a poison job instead of retrying it forever.

Start the worker with `uv run claude-jobs`; run doctor before relying on unattended
work. Interactive tool approvals do not apply to jobs (their turns run
`bypassPermissions`); their egress/command/credential asks are refused without
asking, so pre-authorize what a job needs.

Workers use `routing.defaults` for the job's backend.
A string pins one account. An ordered list permits fallback after confirmed exhausted credits or quota.
Each attempt stays within that list and backend.
Channel and user rules apply only to chat conversations.
Restart the worker after changing `accounts`; no per-job account override exists.
See [Select accounts by channel or user](select-accounts.md).
