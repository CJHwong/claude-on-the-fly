# Roll out the sandbox one workload at a time

Use the same account, `COTF_DATA_DIR`, PATH and environment as the daemons.
The default data directory is `~/.claude-on-the-fly`. Upgrade the worker and
producers together before enabling routing. Older workers ignore the new
queue field. Keep a copy of the previous settings.

## Preview the change

Edit the [sandbox selectors](enable-sandboxing.md#start-with-one-channel-or-job).
Leave the defaults off for a single pilot. Run the following before restarting.

```sh
claude-tui sandbox plan
claude-tui sandbox plan --job sys-ping-gws
claude-tui sandbox plan --slack C0123456789 --replay --since 7d
```

`plan` compares the candidate with each live daemon's startup policy.
It lists affected processes, paused workloads and pending file-queue items.
An existing daemon without a policy heartbeat is shown as `unknown`. A stopped
daemon has no live baseline. The scheduler's `job` table covers shell launches,
and its `enqueue` table shows the policy it expects the jobs worker to use.
Select a job to see which of those steps the definition actually uses.

`--replay` reads Claude and Codex transcripts modified during the lookback.
It counts recognizable CLI calls against the candidate broker rules and flags
possible shim bypasses. It executes no recorded commands. It scans whole files,
including older turns in recently resumed sessions. A Slack channel maps to
its workspace. A keyed cron session maps through its archived job. One-shot
workspaces, DM folders keyed by sender, alternate account homes and dynamic
shell code can be missing. Empty results mean unknown coverage. Filesystem,
network and provider behavior need runtime checks.

## Verify on the target host

```sh
claude-tui sandbox verify
claude-tui sandbox verify --job sys-ping-gws
claude-tui sandbox verify --slack C0123456789
claude-tui sandbox verify --telegram -1001234567890
```

Without a selector, the verifier constructs a private jail even if the main
switch is off. With a selector it requires every relevant step to use `jail`.
It creates a temporary data directory, isolates sessions, drops extra write
grants and general egress, and adds a synthetic receiver for the probe. A
nested shell calls the broker. Both the refusal record and the receiver's
receipt must agree that only a read arrived. The host control checks that
an unselected environment gets no command token. The startup probes test
the OS boundary. This checks process inheritance. Exercise provider-managed
subagents, MCP tools and actual delivery paths separately.

```sh
claude-tui sandbox verify --live --job sys-ping-gws --google
claude-tui sandbox verify --live --slack C0123456789 --aws-profile my-readonly-profile
```

`--live` uses the host account. It can refresh logins and consume model quota.
For an agent workload it starts a private job runner with a synthetic prompt
and asks a second turn to recall a random value. The installed backend and
model profile apply. Codex requires the ChatGPT broker. Claude needs a
usable model route under the test's egress limits. Run separately for each
backend and auth configuration. A command-only definition skips both model
turns. No configured job command, real prompt, chat listener, delivery or
production queue is used. This is a narrower test than the deployed worker.
Existing provider integrations and the normal CLI session stores may retain
activity.

Provider reads are explicit. `--google` accepts the reviewed file-backed wrapper by
SHA-256 and requests the Gmail profile message count. If the wrapper changes,
review the new code before updating the pin. Never substitute an unguarded
`gws`. `--aws-profile` requires a named profile and calls STS GetCallerIdentity.
If the profile ends in a 12-digit account number, it must match. The model
receives neither CLI through the test broker. The report omits provider output.

## Deploy, observe and pause

The next turn or job reads the change; no restart is needed. Check a selected
workload and an ordinary control, including the expected artifact or
provider-side receipt.

```sh
claude-tui sandbox status
claude-tui sandbox failures --since 24h
claude-tui sandbox failures --job sys-ping-gws --since 3d
claude-tui sandbox pause --job sys-ping-gws
claude-tui sandbox resume --job sys-ping-gws
```

Status shows the current routing fingerprint, OS mechanism and brokers, as of
the daemon's last heartbeat. A heartbeat proves liveness. It cannot prove a live
request works. Exit 1 signals a stale or unknown running daemon. Exit 2
signals a configuration or usage problem. Recheck `verify` after changing
next-turn settings, which can change without a restart.

Failures are signals. One turn can emit several. The bounded local files
in `state/sandbox/` record time, workload, profile, tool name and reason,
without arguments, prompts, response text, target URLs or credentials.
The eight rotating buckets hold up to about 1 MiB each. A worker error can
be unrelated to isolation. OS denials hidden inside successful tool output
and commands that bypass the broker can be invisible.

Pause accepts any exact selector. It leaves active processes alone, skips
future cron fires, holds queued jobs and asks chat users to retry later.
Resume does not replay skipped fires. A pause stays in effect across restarts.

## Roll back

Pause the pilot and inspect the queue. Drain it under the original policy
before changing that policy when possible. Remove the selector or restore the
saved configuration and check `status`. New
sandboxed file-queue jobs carry a policy fingerprint. A mismatch leaves
the job pending and permits unrelated work to proceed. Restoring matching
settings and lifting the pause releases it. Resume alone cannot override a
mismatch. Legacy and unsandboxed records take the current worker policy.
