# CLAUDE.md

Experimental project that spawns Claude Code with `--permission-mode bypassPermissions` to give Slack/Telegram/cron frontends a Claude session. See [README.md](README.md) for human-facing overview.

## Stack

- Python 3.12+, [uv](https://docs.astral.sh/uv/) (never pip)
- Agent backends: `claude` (default), `codex`, and `stub` (scripted, test-only, gated by `COTF_ALLOW_STUB=1` outside pytest) — see `src/claude_on_the_fly/agent.py` for dispatch
- `prek` for hooks, `ruff` + `ruff-format` for lint/format, `ty` for typecheck, `pytest` + `pytest-asyncio` (asyncio_mode=auto)

## Layout

```
src/claude_on_the_fly/
  agent.py             # Backend dispatch + Response + shared helpers
  backends/            # claude.py, codex.py, stub.py (scripted, COTF_ALLOW_STUB-gated)
  transcript.py        # Cross-backend conversation handoff
  pricing.py           # OpenRouter-backed price table (codex)
  logs.py              # Log naming (<role>-<host>-<date>), rollover, retention
  audit.py             # Replay past transcripts against jail/broker policy (audit-before-jailing)
  orchestrator.py      # Shared session/queue layer for chat frontends
  button_presses.py    # Press ledger and start-up marker for suggestion taps
  migration.py         # Folds a pre-shared-workspace thread directory into its workspace
  interim.py           # Mid-turn progress: coalescing + rate limiting for one turn
  model_command.py     # The $model / /model command: grammar, catalogue checks, wording
  accounts.py          # Named CLI account profiles; account_fallback.py: quota fallback
  codex_auth.py        # ChatGPT-login broker route; codex_state.py: per-workspace homes
  broker.py            # Loopback credential broker (keeps API keys out of the agent)
  brokerd.py           # Privsep broker process (default): credentials/commands/grants
  git_route.py         # Broker route for git over HTTPS from inside the jail
  git_guard.py         # The git a brokered gh runs: no programs from repo config
  egress.py            # CONNECT proxy gating outbound HTTPS by destination host
  commands.py          # Runs credentialed CLIs outside the sandbox via PATH shims
  approvals.py         # Runtime permission grants (ask the operator, then widen)
  permissions.py       # Tool-call approvals: config, subjects, per-backend wiring
  cotf_approve.py      # Shim a sandboxed backend runs to ask (MCP or hook)
  policy.py            # Unified allow/ask/deny manifest, dual-read with legacy sections
  taint.py             # Execution-risk taint registry + cotf-taint CLI (not a boundary)
  claims.py            # Claim-style memory store + cotf-claims CLI (digest-approved)
  output_sanitize.py   # Untrusted-output sanitizer: control strip, secret mask, fencing
  parse_sandbox.py     # One-shot jail for parsing untrusted files (fail-closed)
  verified_reply.py    # Digest-pinned formatter reproduction (parse-sandbox caller)
  limits.py            # Cross-process concurrent-turn cap (state/limits slot pool)
  cli_contract.py      # Installed claude/codex/ollama version vs verified range
  checks.py            # Doctor/posture checks; preflight.py: startup gates
  settings.py          # config.yaml (all settings, re-read on save); .env is secrets only
  envfile.py           # Reads DATA_DIR/.env the way a spawned daemon receives it (file wins)
  sandbox.py           # Spawn-time env curation + jail wrapping (dispatch)
  sandbox_linux.py     # bubblewrap jail; sandbox_macos.py: seatbelt jail
  sandbox_profiles.py  # Named sandbox profiles; sandbox_routes.py: per-workload modes
  sandbox_ops.py       # Broker refusal/started signals; sandbox_verify.py: probes
  sandbox_cli.py       # `claude-tui sandbox plan|verify`; sandbox_replay.py: replay
  netns_relay.py       # Bridges broker/proxy loopback ports into the Linux netns
  pty_install.py       # claude-pty install/refresh; quota.py: provider quota reads
  tmux.py              # Hosts a turn on cotf's shared tmux server; captures the pane
  turns.py             # Durable record of unanswered chat turns (restart recovery)
  workspace_retention.py # Daily workspace sweep (on by default, 30 days)
  heartbeat.py         # Daemon heartbeat/instance lock; watchdog.py: stale restart
  event_dedupe.py      # Processed-event ledger; source_event.py: Slack provenance
  slack_*.py           # manifest, mrkdwn, decisions, watermarks, failed events
  recover.py           # `cotf recover`: operator replays a parked Slack turn via the live daemon
  upgrade.py           # Resolves how this install updates, and runs it
  protocol.py          # Frontend protocol (add new interfaces here)
  cron.py              # Cron producer daemon — runs shell, enqueues Jobs
  slack.py             # telegram.py
  jobs/                # Background-job daemon (claim/run/notify)
    core.py            # Job + the ports the worker depends on
    file_queue.py      # HMAC-signed maildir queue (quarantine, dead-letter)
    keys.py            # job key -> filename / workspace segment
    key_state.py       # per-key backoff + no-progress memory
    brokers.py         # Job brokers: every ask is DenyAllGate (refused, not queued)
    agent_runner.py    # Runs one job's agent turn; notifiers.py/alerts.py: delivery
    ...
```

Work reaches an agent one of two ways: a chat frontend through `orchestrator.py`,
or `cron.py` -> the job queue -> `jobs/`. Nothing else calls `agent.run`.

Both paths survive a stop. Chat turns are journaled to `state/<platform>.turns.json`
before they run (`turns.py`) and resumed or offered back on the next start; jobs
recover through the maildir. See `docs/agent/frontend.md` for the recovery contract.

## Verification

Always run before saying a change is done:

```bash
uv run prek run --all-files    # ruff + ruff-format + ty + gitleaks + sanity
uv run pytest                  # tests in tests/
```

Coverage is 100% of statements. `fail_under = 100` enforces it **locally**; CI measures
it and reports the number without failing the build, so a drop is visible rather than
blocking. Locally it is not in pytest's `addopts` because it adds about a minute to the
suite's wall clock, so run it explicitly when you add or change code:

```bash
uv run pytest --cov=claude_on_the_fly --cov-report=term-missing
```

A green coverage number is not proof a test ran. It counts lines executed, not
assertions reached, so a test that dies at the call still leaves its lines covered by
somebody else's test. Read the counts line as well as the percentage.

New code needs a test that fails without it. If a line genuinely cannot run under
test, `# pragma: no cover` with a comment saying why is the escape hatch. There
are two of those outside the `if __name__ == "__main__"` guards, both on states a
correctly-behaving OS will not produce: a child the kernel has not reaped after
SIGKILL, and a binary that vanished between the construction filter and the run.

`ty` covers the project — don't introduce mypy. `prek run --all-files` is the gate; never `--no-verify` on commit.

## Before working on…

Each subsystem has its own notes file. Read the relevant one before touching the area:

- `docs/agent/backends.md` — when modifying or adding an agent backend
- `docs/agent/cron.md` — when touching the cron producer, its config schema, or key state
- `docs/agent/frontend.md` — when adding a new frontend (Slack/Telegram-like)
- `docs/agent/jobs.md` — when touching the background-job worker, a queue adapter, or anything that reads the job queue
- `docs/agent/panes.md` — when changing how a turn is hosted in tmux, how the TUI's live view picks its source, or how a hosted turn is reaped
- `docs/agent/broker.md` — when changing the credential broker or sandbox/jail wiring
- `docs/agent/security-findings.md` — before changing a sandbox profile or a broker: what
  a review already found, what was accepted, and what is still open. Add findings here
  rather than leaving them in a scan report.

Operator docs follow Diátaxis and start at `docs/index.md`:

- `docs/tutorials/` teaches through one complete first deployment.
- `docs/how-to/` gives task-oriented procedures.
- `docs/reference/` is the exact schema, defaults, and lifecycle contract.
- `docs/explanation/` describes security and design concepts.
- `docs/agent/` remains contributor-only implementation notes.
- `docs/examples/<name>/` holds one example each: its `cron.yaml` entry, any script, and a
  `SKILL.md` when the agent needs instructions. They are not part of the package; their
  tests run with the suite, and `test_cron_entries.py` loads every entry with the
  daemon's validator.

Keep each page focused on one of those jobs. A setting change must update the packaged
`config.yaml` template and the reference lifecycle table; add how-to or explanation only
when the operator gains a new task or concept.

When working across multiple areas, read all relevant files first — the subsystems share state through `orchestrator.py` and `agent.py`.

## Adding a setting

Settings live in `~/.claude-on-the-fly/config.yaml`; `.env` holds credentials and
`LOG_LEVEL` only. To add one:

1. Add a `FIELDS` entry in `settings.py` mapping the dotted YAML path to the
   environment-variable name readers use. Set `sep` if it is a list.
2. Document it in the bundled `config.yaml`, commented out. Defaults belong in the code
   that reads the setting, not in the template — an absent key means "whatever this
   build does". The exceptions ship real values because the safe value must reach
   existing installs through the bundled merge (`settings.DEFAULTED_SECTIONS`:
   egress, commands, permissions, sandbox, limits). A new-install-only posture
   instead goes in `seed_operator_settings`, which rewrites the seeded copy and
   never touches an existing operator file. Document the flip and its opt-out in
   `docs/how-to/upgrade-safely.md` either way.
3. Read it with `settings.get(NAME, default)`, which is a drop-in for
   `os.environ.get`. Never bind one to a module constant: that cannot see a value
   `envfile.load_into_process()` sets after import, nor a later edit to the file. That
   is the only `.env` load: it reads `DATA_DIR/.env` by path, never a search upward.
4. If acting on a change means binding a socket, writing a PATH shim, or constructing a
   service, add it to `RESTART_REQUIRED` — otherwise an operator's edit silently does
   nothing.

An environment variable listed in `FIELDS` keeps working and keeps winning, so nothing
breaks for a deployment that never edits the file. `checks.fix_hint` derives "where do I
set this" from `FIELDS`, so a moved setting cannot leave a `.env` hint behind.
