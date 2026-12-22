# Configuration model

Configuration is split by risk and ownership.

Credentials stay in `.env`, where secret scanners expect them and daemons read them at
startup. Non-secret settings live at an absolute `config.yaml` path, so behavior does
not depend on the process working directory. Scheduled entries use `cron.yaml` because
they have their own schema and reload loop.

## Defaults versus operator intent

Packaged `config.yaml` supplies vetted defaults. The operator file is never overwritten;
missing values therefore mean “use this version's default,” while uncommenting a value
pins an explicit choice across upgrades.

`egress`, `commands`, `permissions`, `sandbox` (`broker_only_loopback: true`)
and `limits` (`max_concurrent_turns: 4`) ship real values, so those defaults
reach existing installs through the merge. Most other sections are commented
examples whose defaults remain in the reader — and several reader defaults are
fail-closed (`security.strict_config`, `broker.privsep`, signed job payloads).
A brand-new install is seeded differently again: `sandbox.mode: env`,
`permissions.mode: ask`, `security.taint: enforce`, `policy.mode: enforce` are
written into the seeded file, while an existing file is never rewritten, so
its sandbox/permissions modes stay as set. Environment forms from older
versions still win so an upgrade cannot silently remove an existing jail or access rule.

## Two ways `.env` reaches a process, with opposite precedence

A daemon started from a shell reads the file itself at startup, and an existing
environment variable wins. A daemon the TUI supervises never calls that: the supervisor
merges the file into the child's environment at spawn, and there the file wins. Both are
right for who is asking. A frontend loading its own configuration is accepting that the
shell may override it; the spawn path is deciding what the child gets.

The consequence is that "what is in the environment" is not one question. A process that
resolves a *path* from a variable an operator set in `.env` is really asking where some
other process wrote, and only the spawn path's answer is that. Reading its own
environment instead means reading its own configuration and calling it the daemon's.

That distinction had teeth. The session-log directory was derived from `CLAUDE_CONFIG_DIR`
at import time, so a deployment setting it in `.env` had the daemon writing transcripts
under one directory while the dashboard looked under another, and the live view reported
that the agent had not run a turn over a session that was streaming. The symptom was
indistinguishable from nothing having happened.

So the merge is one reader (`envfile`) rather than a habit each module repeats. Anything
resolving a path from an operator-set variable goes through it and gets the daemon's
answer. A checker handed an environment mapping must use that mapping, too: a function
that accepts one and then consults its own environment is a signature no caller can
work around.

## Reload is a property of the consumer

Re-parsing YAML does not rebuild services. A sender list can reload at the next message;
a bound broker, generated PATH shim, or worker pool cannot. The lifecycle belongs in the
setting reference because “the file reloads” and “the running subsystem changed” are
different claims.

## Failure boundaries

Sections fail independently — except security sections, deliberately. A broken
cosmetic setting should not prevent a daemon starting, and a malformed
non-security section falls back on its own. But under
`security.strict_config: enforce` (the default), a malformed security
section, an unknown security key, or an unparseable file refuses to load:
degrading there is how a typo used to switch approvals off silently.
`security.strict_config: warn` restores per-section degrade-and-log for a
migration window.

A live edit that weakens a security setting takes effect on the next turn, with no
restart. The cron daemon checks the file every minute and reports each weakening once,
to `slack.alert_target` or `telegram.alert_target`. For example, `sandbox.mode: jail ->
off`, `slack.unlisted_bots: ask -> allow`, a new approver, a wider `bot_policies` entry,
or a channel moved out of the jail. A stricter value is not reported.

If you meant the change, do nothing: the new value is what the next check compares with.
The daemon keeps those values in `~/.claude-on-the-fly/state/config-posture.json`, so:

- A change you save while cron is stopped, or just before a restart, is still reported.
- A restart does not repeat an alert that was sent. An alert that could not be sent is
  tried again every minute.
- An upgrade that changes a bundled list is not reported as your edit.

A value the setting does not accept, such as a typo, is not reported, because nothing
runs under it. The next valid value is compared with the last valid one.

If the edit moves or clears an alert target, the old target gets the alert too. If the
old target cannot be reached, the alert to the current one says so. All
daemons read the same file, so this one report covers chat turns and scheduled work
alike. Without an alert target, the report is a WARNING in the cron log only. An install
that runs no cron daemon gets no report.

The file sits outside agent-writable paths. Otherwise an agent could pre-authorize its
own host, broker a credentialed CLI, or weaken a readback refusal.
