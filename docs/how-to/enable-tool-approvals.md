# Enable tool approvals

Tool approvals pause selected calls and ask in the conversation that caused them.

## Prerequisites

- Slack installations need an `xoxb-` bot token for interactive buttons.
- Telegram prompts are authorized against `telegram.approvers`, falling back
  to `telegram.allowed_user_id` when approvers are unset.
- Claude pty needs an addressable tmux pane. Under `sandbox.mode: jail` the
  shared tmux socket is deliberately not granted into the jail, so a jailed
  claude-pty turn falls back to its script backend: the turn still runs,
  unmirrored, but its permission dialog has no pane to read and cannot be
  driven — approvals under jail need the native backend (or codex, whose pane
  the daemon creates outside the jail and whose jail runs inside the pane).

## Configure

```yaml
permissions:
  mode: ask
  claude_mode: default
  ttl_seconds: 1800
  timeout_seconds: 300
```

Restart the chat daemon after changing `mode`. Timing changes apply to subsequent
requests without replacing a session.

Claude native and pty forward Claude's own questions. Codex has no answerable human
approval channel under `codex exec`, so cotf classifies calls before they run. See the
[approval model](../explanation/tool-approvals.md) before comparing prompt volume.

`claude_mode: auto` delegates decisions to another model. Use it to reduce prompts,
not as protection. Cron and background jobs get no interactive tool approvals
(their turns run `bypassPermissions`); their egress/command/credential asks are
refused without asking instead, so pre-authorize what a job needs in config.

## Name the approvers

Triggering the agent and approving a widening are separate privileges. Name
who may answer, especially before widening who may trigger:

```yaml
slack:
  allowed_senders: ["*"]     # anyone may ask the agent for work
  approvers: [U_YOUR_SLACK_ID]  # only you may widen what it can do

telegram:
  allowed_user_id: 123456789
  approvers: [123456789]     # optional; unset means allowed_user_id
```

- Slack, approvers unset: the explicitly named allowed senders approve. With
  `allowed_senders: ["*"]` and no approvers, **nobody** can approve — prompts
  are denied up front rather than posted unanswerable. An explicit
  `approvers: []`, or a malformed list (`*`, a `B…` bot id, a blank entry),
  also means nobody. An approver need not be an allowed sender, and
  `blocked_senders` wins over both lists.
- Telegram, approvers unset: `allowed_user_id` approves. Approvers set: only
  the listed ids approve, including against the allowed user. Empty or
  malformed means nobody.
- Approver edits apply to the next prompt; no restart. Legacy env spellings
  `SLACK_APPROVERS` / `TELEGRAM_APPROVERS` still win over the file.

A grant you approve is bound to the **exact call** shown — the full tool
input, digested — for `ttl_seconds`, in that session only. Approving
`chmod 700 /path` does not approve the next chmod, the next write to the same
file with different content, or the same call in another conversation; expect
to be asked again when any part of the call changes. That is deliberate:
program- or path-level grants are how one approval quietly becomes a standing
capability.

## Test

Ask for a harmless inspection, then a call the selected backend normally questions.
Confirm the approval appears in the originating conversation and that denial prevents
the call. Check logs for `permissions: approvals ON` and the per-session endpoint.
