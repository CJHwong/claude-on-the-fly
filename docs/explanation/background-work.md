# Background work

Cron is a producer and `claude-jobs` is a worker. Separating them keeps schedules,
durable queueing, agent capacity, and result delivery independently observable.

## Three cron entry shapes

- A prompt creates one fresh-session job per fire.
- A command plus prompt emits keyed items whose sessions resume across fires.
- A command without a prompt runs directly for side effects.

Keyed producer output provides deduplication and progress detection. An unchanged item
is parked after `max_fires`; a changed item skips failure backoff because it contains new
information.

## Concurrency caps

Three caps stack, and the effective limit is the smallest that applies:

1. A cron entry's `max_concurrent` caps outstanding work from that entry.
2. `jobs.concurrency` caps agent processes the jobs worker runs at once.
3. `limits.max_concurrent_turns` (default 4, bundled) is the cross-process
   pool shared by chat daemons and the jobs worker on one data dir; excess
   turns queue, bounded by the turn timeout, instead of spawning. There is no
   "unlimited" spelling — raise the number if the machine can take it.

Raising an outer cap cannot exceed an inner one: `max_concurrent: 10` on an
entry still runs at most `jobs.concurrency` at a time, and chat plus jobs
together still share the `limits` pool. Daemons on different data dirs share
the pool only when every one sets `COTF_LIMITS_STATE_DIR` to the same absolute
path.

## Delivery and recovery

The file queue claims by atomic rename. Completion and reply delivery are tracked
separately, so a crash after the agent finishes retries only the reply, not the tool
effects. In-flight work is at-least-once after a worker crash.

Background agents do not receive interactive tool approvals — their turns run
`bypassPermissions` — and their egress, command-broker and credential-route
asks are refused without asking. Their credentials and prompts must be scoped
for unattended execution, and anything a job needs must be pre-authorized in
config.
