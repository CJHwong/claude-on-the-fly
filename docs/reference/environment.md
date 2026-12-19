# Environment variables

Credentials belong in `~/.claude-on-the-fly/.env`. File permissions should restrict it
to the operator account. Restart affected daemons after changing it.

| Variable | Required by | Meaning |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Telegram | BotFather token |
| `SLACK_APP_TOKEN` | Slack | `xapp-` Socket Mode token |
| `SLACK_TOKEN` | Slack, jobs fallback | `xoxb-` bot or `xoxp-` user token |
| `JOBS_SLACK_TOKEN` | Optional jobs override | Token used to post job results |
| `LOG_LEVEL` | All daemons | `DEBUG`, `INFO`, `WARNING`, or `ERROR`; default `INFO` |
| `COTF_DATA_DIR` | All daemons | Data directory instead of `~/.claude-on-the-fly`; must be set in the real environment, see below |
| `ANTHROPIC_API_KEY` | Claude backend (sandbox off), broker provisioning | Anthropic API key. The supported Claude credential; subscription OAuth is not supported (see README) |
| `OPENAI_API_KEY` | Codex backend (sandbox off), broker provisioning | OpenAI API key, the broker-covered alternative to a ChatGPT login |
| `COTF_ALLOW_STUB` | Test/development only | `1`/`true`/`yes` permits selecting the scripted `stub` backend outside the test suite; without it that selection is refused. Never set it in production |
| `COTF_LIMITS_STATE_DIR` | Multi-data-dir installs | Absolute path to a shared `limits.max_concurrent_turns` slot pool; every daemon must set the same value or each data dir caps separately |
| `COTF_CLAIMS_ROOT` | `cotf-claims` | Claim store directory instead of `<data dir>/state/claims` |
| `CLAUDE_CONFIG_DIR` / `CODEX_HOME` | Agent CLIs | The CLIs' own config/credential trees; set them when a second data dir also needs isolated CLI logins |
| `OLLAMA_HOST` | Ollama mode | Where the local Ollama server listens, when not the CLI's default |

### Multiple daemons on one machine

Every daemon serves one data directory: its `config.yaml`, `.env`, `cron.yaml`,
logs, workspaces, memory, and state (heartbeat and pid files) all hang off
`~/.claude-on-the-fly`. Setting `COTF_DATA_DIR` before launching moves all of
that to another directory, which is how a second daemon gets its own config, its
own credentials, and its own heartbeat and pid files instead of fighting the
first for all three.

It has to be a real environment variable, not a setting in `config.yaml` or
`.env`: both files live inside the data directory, so a file in the directory
cannot point at the directory. An empty value behaves like an absent one.

What is shared across daemons either way: the agent CLIs' own configuration
(`~/.claude` / `CLAUDE_CONFIG_DIR`, `~/.codex` / `CODEX_HOME`) and the local
Ollama installation. Set `CLAUDE_CONFIG_DIR` or `CODEX_HOME` as well if the
second daemon needs those isolated too.

Use a bot token for `JOBS_SLACK_TOKEN`. If the worker inherits a user token, it posts
as that user and the Slack frontend can ingest the result as a new request.

Model API keys may be inherited directly when sandboxing is off — which is
also the posture where the agent process holds them. Under `sandbox.mode:
env` or `jail`, provision supported keys in the host keychain so the credential broker
(in `cotf-brokerd` by default; `broker.privsep: legacy` keeps it in the
frontend) can inject them upstream, and the agent environment is scrubbed of
token-like variables. Claude subscription OAuth is not a supported credential
here (see README); Codex's ChatGPT login is a separate arrangement, brokered
only with `agent.codex.chatgpt_via_broker`. For Claude on macOS:

```bash
security add-generic-password -a "$USER" -s cotf-anthropic -w "<key>" -U
```

See [authentication boundaries](../explanation/security-model.md#authentication-boundaries)
before relying on OAuth-based backends.

`DEBUG` logs include message text and vendor payloads. Treat them as sensitive.

A Slack daemon also keeps a press ledger in its data directory,
`state/slack.button-presses.jsonl`, at every log level and with no setting to turn it
off: one line per counted suggestion-button press, storing the presser's user id,
display name and the button text on disk (mode 0600). Past 8 MiB it keeps its newest
4 MiB and the whole old file becomes one backup, `slack.button-presses.jsonl.1`.
Rotation needs a hard link to the ledger: if creating it fails for any reason (a
filesystem without hard links is the usual one), the daemon logs one warning, stops
rotating until it restarts, and the ledger grows past that limit meanwhile.

Legacy names such as `SLACK_USER_TOKEN`, `SLACK_BOT_TOKEN`, and environment forms of
`config.yaml` settings remain compatibility inputs, not the current configuration API.
