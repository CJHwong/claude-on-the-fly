# Slack

## Setup (5 minutes)

### Create the app

Generate a manifest for your install. It asks three questions (token kind, app
name, slash command) and explains each. No clone needed:

```bash
uvx --from git+https://github.com/CJHwong/claude-on-the-fly claude-slack --manifest
```

From a checkout it's `uv run claude-slack --manifest`.

Non-interactively, for scripts and headless installs, pass the answers as flags
and it prints the manifest to stdout instead of asking:

```bash
uvx --from git+https://github.com/CJHwong/claude-on-the-fly claude-slack \
  --manifest --mode bot --name "COF (yourname)" --command /cof-yourname \
  > slack_manifest.json
```

`--mode` is required in that form. `--command` is optional: leave it out and no
slash command is declared.

1. Go to https://api.slack.com/apps
2. Click "Create New App" -> "From a manifest"
3. Select your workspace
4. Switch to JSON tab, paste the generated manifest
5. Click "Create"

Why it's generated rather than a file you copy: a bot install and a user install
need different scope blocks, and the slash command has to be unique in the
workspace. Slack doesn't namespace slash commands, so if two installed apps
declare the same one, the most recent install wins for everybody and the other
silently stops firing. The suggested command carries your login name for that
reason (`/cof-yourname`); answer `none` if you'd rather have no slash command.

### Get your tokens

6. Left sidebar -> "Socket Mode" -> Toggle ON
7. Left sidebar -> "Basic Information" -> scroll to "App-Level Tokens" -> Create a token (name: anything, scope: `connections:write`)
8. Copy the `xapp-...` token
9. Left sidebar -> "Install App" -> "Install to Workspace" -> Allow
10. Copy one bearer token into `SLACK_TOKEN` — the kind is inferred from the prefix:
    - **User OAuth Token** (`xoxp-...`) — Claude replies as you, sees every channel you can.
    - **Bot User OAuth Token** (`xoxb-...`) — Claude replies as the app. The bot must be invited to each channel, but DMs work out of the box. Pick this for a normal Slack bot.

### Run

Tokens go in `~/.claude-on-the-fly/.env`:

```bash
SLACK_APP_TOKEN=xapp-...
SLACK_TOKEN=xoxb-...   # xoxp- to reply as you, xoxb- to reply as the app
```

Everything else goes in `~/.claude-on-the-fly/config.yaml`, which is seeded with a
commented template on first start. All of it is optional:

```yaml
slack:
  # Senders allowed to trigger Claude. Users (U…/W…) and bots (B…) share one list;
  # "*" allows any human. The token's own id is always allowed.
  allowed_senders: [U111, U222, B07JPABE2]
  # Who may click approval buttons (separate from who may trigger).
  # Unset: the named allowed senders above. With allowed_senders: ["*"]
  # this list is required, or nobody can approve.
  approvers: [U111]
  # Denied senders, users or bots. Wins over the allowlist.
  blocked_senders: [U999]
  # Senders heard but never answered: no reply, and their $ commands, slash
  # commands and button taps are dropped.
  silent_senders: [B07JPABE2]
  # Optional pre-agent gate for an allowed automation bot. The patterns are
  # yours: write the ones that describe your bot's messages.
  bot_policies:
    B07JPABE2:
      mode: selective
      process_if:
        - explicitly_mentions_agent
        - name: ticket_activity
          match: 'new (ticket )?(comment|reply|mention)'
        - name: support_escalation
          match: 'support escalation|priority: ?urgent|severity: ?s[12]'
      drop_before_ai:
        - name: discovery_booked
          match: 'discovery booked'
        - name: payment_notification
          match: 'payment received|overdue invoice'
      audit_dropped_events: true
  # Bot token only: the slash command you declared in the manifest. Must match it
  # exactly. Unset means no slash command -- open the skill picker from a message's
  # "..." menu instead. Registered at startup, so a change needs a restart.
  slash_command: /cof-yourname
  # Background jobs are on by default under `$job`, run by the `claude-jobs` worker
  # in a fresh session, which replies in the same thread when it finishes. Sent on
  # its own it lists what this channel already has queued. Needs claude-jobs
  # running. Set this to rename the trigger, or set it empty ("") to turn
  # background jobs off entirely.
  job_command: "$job"
```

Then:

```bash
uv run claude-slack
```

The sender lists are read on every message, so adding someone takes effect on their
next one without a restart.

## How it works

- **DMs are gated exactly like channels.** Being able to DM you (user token) or
  the bot (bot token) does not trigger Claude: the sender must be an allowed
  sender. The one auto-allowed ID is the token's own — with a **user token**
  that is you, so your own messages always get through, but nobody else's DM
  does unless their `U…` id is in `slack.allowed_senders` (or the list is
  `["*"]`, any human).
- With a **bot token**, the auto-allowed ID is the bot's, not yours — add your
  own `U…` id to `slack.allowed_senders` (or use `"*"`; the quotes are
  required by YAML) or your own DMs will be dropped. The bot's own posts never
  trigger it, whatever the list says.
- In channels, only allowed senders (auto-allowed ID + `slack.allowed_senders`) can trigger Claude via @mention. `slack.blocked_senders` wins over the allowlist in DMs and channels alike, including over `"*"`.
- Bot posts (HubSpot, Jira, etc.) are ignored unless their bot ID (`B…`) is in `slack.allowed_senders`; trusted bot posts trigger Claude without an @mention. Don't list this app's own bot ID (it would loop)
- A new automation (a Workflow Builder flow, an integration) that tags the agent while unlisted is dropped, and its first such post raises a card in `slack.alert_target`. To answer such posts without a card, set `slack.unlisted_bots: allow`; to drop them without a card, `drop`. An approver presses **Allow (only when it tags me)** to let it in (every channel, mention-only, no `$` commands; the card states the scope and whether the allow expires), or **Ignore** to stop the cards; `unlisted_bots: allow` does not override an Ignore. A `bot_policies` entry for an unlisted bot is dormant and is shown on its card; Allow activates it only narrowed to mention-only until you list the bot in `allowed_senders`. To revoke an allow, delete the bot's entry from `~/.claude-on-the-fly/state/slack-bot-approvals.json` or add its ID to `slack.blocked_senders`; `doctor` lists the standing allows. This needs `slack.approvers`; see [the reference](../reference/config-yaml.md#unlisted-bots-that-tag-the-agent)
- Senders listed in `slack.silent_senders` still trigger Claude with a plain message, but their reply is not posted back — useful for alert/automation bots you want handled quietly. Their `$` commands, slash commands, shortcuts and button taps are dropped, so they cannot stop, compact, pin a model, queue a job or continue a gated thread. The exact list, and the paths that can still post, are in [the reference](../reference/config-yaml.md#silent-senders)
- A `slack.bot_policies` entry can narrow an allowed bot before agent dispatch. Under `selective`, a message reaches the agent only if it mentions the agent or matches one of your `process_if` patterns; everything else is dropped without consuming an agent turn
- Claude responds in a thread — as you with a user token, or as the app with a bot token
- Each thread = one Claude session. All threads of a DM, group DM or channel share one working directory and one conversation memory (`memory/notes.md` in that directory), on top of the per-person memory
- The app must be invited to private channels (`/invite @your-app-name`)
- A restart reloads recent active-conversation watermarks and asks Slack for
  messages sent while Socket Mode was down: channel history, plus the replies
  in each thread COTF answered in. The scan covers the 100 most recently active
  conversations and threads, 24 hours of history, and at most 500 messages in
  one scan, oldest first. Past that cap it logs a warning, and the next
  catch-up continues where this one stopped. Catch-up skips the posts made by
  this app, including job results. Slack redeliveries are deduplicated against
  the same durable processed-event ledger.
- A message held back by the reply limit is not re-read by a later catch-up,
  so a restart never runs it without Continue. The Continue backlog lives in
  memory, so after a restart send the message again. A `$stop` runs once and
  is not re-read either.
- A message whose handler raises before Claude gets it is kept in
  `state/slack.failed_events.json` and retried at the next catch-up, including
  the first connection after a restart. It is retried at every catch-up until it
  goes through, and dropped with a warning in the log after 24 hours.

See the [`slack` reference](../reference/config-yaml.md#slack) for every field.

## Unfinished requests and recovery

Recent unfinished requests resume after a restart, keeping their original source
and bounded retry count. The journal retains them until their replies land, so a
crash between reserving and requeuing work does not erase the request.

Requests older than 30 minutes, requests that exhaust their restart retries, and
requests that fail unexpectedly are preserved in
`~/.claude-on-the-fly/state/slack.turns.recovery.json`. They are offered back for
explicit recovery rather than silently discarded or automatically retried. The
recovery file is owner-only and retains the original text, route, and session.
Slack posts a fixed notice in the original thread. The notice never quotes the
request, so it does not say which request it means. It links to the original
message when the request came from a Slack message and the link checks out.
A suggestion tap or a replayed request gets the notice without a link. Slack
skips the notice for silent or blocked senders and for a thread it cannot verify.
Check whether a request was already fulfilled or cancelled before resending it.

One failed request does not stop later messages in the same conversation from
being processed. Its queue markers are retired without consuming a later
message's reaction target or reply-suppression setting.
