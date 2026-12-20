# claude-on-the-fly

> **Experimental.** Defaults come in three layers, and which one you get depends on
> whether a config file already exists:
>
> 1. **New install** (no `~/.claude-on-the-fly/config.yaml` yet): the seeded file
>    starts gated — `sandbox.mode: env`, `permissions.mode: ask`,
>    `security.taint: enforce`, `policy.mode: enforce`.
> 2. **Existing install**: your file is never rewritten, so `sandbox.mode` and
>    `permissions.mode` stay whatever you set (both default to `off` when absent —
>    the agent then inherits the daemon environment and tool calls are not gated).
>    Bundled defaults still merge under your file, so a key you never set can flip
>    on upgrade (e.g. `sandbox.broker_only_loopback: true`,
>    `limits.max_concurrent_turns: 4`).
> 3. **Code defaults** apply where neither file says anything, and several are
>    fail-closed regardless of install age: `security.strict_config: enforce`,
>    `broker.privsep: enforce`, `sandbox.scope_sessions` and
>    `sandbox.strict_namespaces` on, signed job payloads required.
>
> See [Upgrade safely](docs/how-to/upgrade-safely.md#default-flips-on-upgrade-and-how-to-opt-out)
> for the full flip list and opt-outs. Enable `jail` before using it on a machine
> with sensitive data.

Remote access to Claude Code via Slack and Telegram. Send a message, get Claude working on it, see the response with cost/latency/token stats.

## Important: API Key Required

Using a Claude subscription (Max/Pro) OAuth token with Claude Code in any external tool violates [Anthropic's Consumer Terms of Service](https://docs.anthropic.com/en/docs/claude-code/legal-and-compliance). You must use an [Anthropic API key](https://console.anthropic.com/settings/keys) (`ANTHROPIC_API_KEY`) instead. Claude subscription OAuth is therefore **not a supported credential for this project**, even where a code path can read an existing CLI login: the credential broker cannot inject or refresh it, and no doc here should be read as endorsing that posture. Codex signed in with a ChatGPT login is a different provider arrangement (see `agent.codex.chatgpt_via_broker`); whether it fits OpenAI's terms for your use is yours to check, and an OpenAI API key is the broker-covered alternative.

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager
- [Claude Code CLI](https://docs.anthropic.com/en/docs/claude-code) installed and authenticated with an API key (`ANTHROPIC_API_KEY`)

## Quick Start (no clone needed)

Tokens live in `~/.claude-on-the-fly/.env`; everything else lives in
`~/.claude-on-the-fly/config.yaml`, seeded with a commented template on first start
and re-read whenever you save it.

Pin the revision you install. A bare `git+https://...` URL installs
whatever the default branch contains at that moment — unreviewed code
running with your tokens. Set `COTF_REV` to a release tag or, safest,
the full 40-character commit SHA you have reviewed, and keep it pinned
until you deliberately upgrade:

```bash
# Replace with a reviewed release tag (e.g. vX.Y.Z) or full commit SHA.
# Never a branch name: branches move.
export COTF_REV="<reviewed-tag-or-full-commit-SHA>"
case "$COTF_REV" in *"<"*|*">"*|"") echo "set COTF_REV to a reviewed tag or full commit SHA first" >&2; return 1 2>/dev/null || exit 1;; esac

# Telegram
export TELEGRAM_BOT_TOKEN=...
# then set telegram.allowed_user_id in ~/.claude-on-the-fly/config.yaml
uvx --from "git+https://github.com/CJHwong/claude-on-the-fly@$COTF_REV" claude-telegram

# Slack
# first time: generate the app manifest to paste into Slack (asks 3 questions)
uvx --from "git+https://github.com/CJHwong/claude-on-the-fly@$COTF_REV" claude-slack --manifest
export SLACK_APP_TOKEN=xapp-...
export SLACK_TOKEN=xoxb-...   # xoxp- replies as you, xoxb- replies as the app
uvx --from "git+https://github.com/CJHwong/claude-on-the-fly@$COTF_REV" claude-slack

# Cron (scheduled prompts, and tracker polling via a shell producer)
# write ~/.claude-on-the-fly/cron.yaml (see docs/how-to/cron.md)
uvx --from "git+https://github.com/CJHwong/claude-on-the-fly@$COTF_REV" claude-cron
uvx --from "git+https://github.com/CJHwong/claude-on-the-fly@$COTF_REV" claude-jobs  # runs what cron queues
```

## Local Development

```bash
git clone https://github.com/CJHwong/claude-on-the-fly && cd claude-on-the-fly
git checkout "$COTF_REV"  # the same reviewed tag/SHA as above; omit only for development on main
mkdir -p ~/.claude-on-the-fly && cp .env.example ~/.claude-on-the-fly/.env  # fill in your tokens
uv sync
uv run claude-tui    # supervisor TUI: start/stop daemons, tail logs, doctor
# or run a daemon directly:
uv run claude-slack  # or claude-telegram, claude-cron, claude-jobs
```

## Workspace retention

Workspace retention is **on by default**: the cron engine inserts a built-in daily job at 03:30 local time that removes workspace output older than 30 days, whether or not `cron.yaml` mentions it. Set top-level `workspace_retention_days: N` in `cron.yaml` to change the age, or `workspace_retention_days: 0` to disable cleanup — removing the key does **not** disable it, it restores the 30-day default. From the checkout, preview eligible files first with `uv run python -m claude_on_the_fly.workspace_retention --days 30`. The scheduler runs the sweep directly and records its result in the job log.

Each chat also has a scratch directory for large working trees such as clones, exported to the agent as `$COTF_SCRATCH`. A second daily sweep at 03:45 removes scratch entries unused for 14 days. Set `scratch_retention_days: N` in `cron.yaml` to change the age, or `0` to disable it.

The sweep covers task output throughout `workspaces/`, including Slack channels, DMs and group DMs, Telegram, cron and background jobs. Keyed workspace directories and session records are preserved. Files outside `workspaces/`, including shared memory, transcripts, configuration, credentials, the job queue and daemon state, stay under their existing lifecycle policies. Workspace memory, inboxes, outboxes and Git checkouts are protected. Directory structure, symlinks, persona files and multiply linked files are preserved. Other regular files expire according to modification time.

## Documentation

- [Documentation map](docs/index.md)
- New deployment: [build a safe Slack installation](docs/tutorials/first-safe-deployment.md)
- Common tasks: [how-to guides](docs/how-to/)
- Exact schemas and defaults: [reference](docs/reference/)
- Security and design concepts: [explanation](docs/explanation/)
- `CLAUDE.md` and `docs/agent/` are maintainer notes.
