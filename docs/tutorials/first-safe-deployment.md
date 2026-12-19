# Build a safe Slack installation

This tutorial starts one Slack bot, removes model credentials from the agent process,
and makes selected tool calls wait for your approval.

## 1. Create the Slack app

Follow [Slack setup](../how-to/slack.md) through token creation. Use a bot token
(`xoxb-`): the skill picker and the slash command need one. Approval buttons work
with either token kind. Under a user token (`xoxp-`) the approval card is posted as
that user, and `slack.approvers` still decides who may answer it.

Put the two Slack tokens in `~/.claude-on-the-fly/.env`:

```dotenv
SLACK_APP_TOKEN=xapp-...
SLACK_TOKEN=xoxb-...
```

## 2. Provision the model credential

Sandboxed agents reach providers through the credential broker. For Claude, store the
API key in the macOS keychain:

```bash
security add-generic-password -a "$USER" -s cotf-anthropic -w "<key>" -U
```

The broker supports injectable API-key authentication. Claude subscription
OAuth is not supported for this project (see README); the full stance is in
the [security model](../explanation/security-model.md#authentication-boundaries).

## 3. Configure one operator and the safe modes

Start once to seed `~/.claude-on-the-fly/config.yaml` — a new install is seeded
gated (`sandbox.mode: env`, `permissions.mode: ask`, taint and policy
enforcing) — then edit it to name yourself:

```yaml
sandbox:
  mode: env

permissions:
  mode: ask
  claude_mode: default

slack:
  allowed_senders: [U_YOUR_SLACK_ID]
  approvers: [U_YOUR_SLACK_ID]
```

`env` removes credentials from the agent process on every platform. On macOS, switch
to `jail` after the first successful turn to add filesystem and network confinement.

## 4. Check the installation

```bash
uv run claude-tui
```

Press `d` for doctor. Fix blocking failures before starting Slack. Install tmux: with
Claude pty, approvals cannot drive the fallback script backend — and under
`sandbox.mode: jail` that fallback is what a jailed claude-pty turn gets,
because the shared tmux socket is not granted into the jail, so use the native
backend for jailed approvals. With any hosted backend the dashboard's live
view shows the agent's live terminal instead of a transcript tail.

## 5. Start and verify

Start the Slack daemon, then ask the bot to run `git status`. Ask it next to run a
command Claude considers sensitive, such as `git init` in a temporary directory. The
second request should produce an approval card in the originating conversation.

Restart the daemon after changing `sandbox.mode`. A `permissions.mode` edit applies from
the next turn. Other timing and policy edits follow the lifecycle in the
[settings reference](../reference/settings.md).

You now have three separate controls:

- the sandbox limits what the agent process can hold and reach;
- egress and command policy define pre-authorized capabilities;
- tool approvals pause selected calls for a human decision.

They complement one another; approval prompts are not a replacement for confinement.
