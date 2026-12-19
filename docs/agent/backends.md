# Backends

Two agent CLIs are supported: `claude` (default) and `codex`, plus a scripted `stub` backend for tests and development (no CLI, no API, no network). The dispatch layer is `src/claude_on_the_fly/agent.py`; each backend lives in `src/claude_on_the_fly/backends/`.

## Contract

Every backend implements the `AgentBackend` Protocol at `src/claude_on_the_fly/agent.py` (search `class AgentBackend`):

- `run(workspace, session_uuid, prompt, platform, user_name, channel_context, timeout) -> Response` — execute one turn
- `takeover_command(workspace, session_uuid) -> str | None` — interactive resume command, or `None` if no session yet
- `session_log_path(workspace, session_uuid) -> Path | None` — live JSONL for the TUI's live view to tail, or `None`
- `list_skills() -> list[tuple[str, str]]` — `(name, description)` pairs for the Slack picker; empty when the backend has no skill concept

A new backend means: implement the protocol, add a builder in `agent.py:_build_*_backend()` (see `_build_claude_backend` at `agent.py:786`), and add the env-driven switch in `get_backend()` at `agent.py:706`.

## Behavioral differences that affect integration code

These are the differences that *downstream* code (footer, orchestrator, TUI) has to compensate for. If you change one, grep for the comment header below.

### Cost

- **claude** (`backends/claude.py`): native CLI emits cost in the JSONL — use it as-is.
- **codex** (`backends/codex.py:370`): no cost field. Pricing layer at `src/claude_on_the_fly/pricing.py` looks up models in OpenRouter's registry, multiplies by tokens. Cache at `~/.claude-on-the-fly/pricing/openrouter.json`, TTL 7 days (`agent.pricing_ttl_seconds`).
- **claude under `ollama`**: also priced from that registry, because the CLI's `total_cost_usd` comes from Anthropic's table for a model Anthropic isn't serving.

`cost_for` prices four **non-overlapping** buckets: plain input, output, cache reads, cache writes. The cache arguments default to 0, which is what keeps codex (no prompt caching at all) billing identically. Don't feed it `Response.tokens_in` — that folds cache reads in for the footer's `↑N`, so passing it alongside `cache_read_tokens` bills those twice at the dearer rate. `_billable_usage` in the claude backend exists to keep the two apart.

Cache rates fall back to the *prompt* rate when a model publishes none (184 of 342 registry entries publish `input_cache_read`, only 55 publish `input_cache_write`), because for those a cache write genuinely is billed as ordinary input — falling back to zero would make the largest term on a cold thread free. A published `0` is honoured as free. Reading only `prompt`/`completion`, as this did originally, understated a measured turn by 39-43% across the models in use: cache writes were dropped entirely while cache reads were billed at up to 10x their real rate, so the two errors didn't cancel.

### Session resume

- **claude**: `--resume <uuid>` works for both create and resume.
- **codex**: assigns its own `thread_id`. Persist the authenticated mapping in the
  daemon-owned `~/.claude-on-the-fly/codex-sessions/` store after the first turn, then
  `resume <thread_id>` on follow-ups. The store is outside the agent-writable workspace,
  reads reject symlinks, and new records are atomic owner-only (`0600`) files.
  A mapping is only a thread id, so `codex_state.adopt_rollout` checks the rollout is in
  the `CODEX_HOME` this spawn will use, copying it out of the shared tree when
  `sandbox.scope_sessions` has moved the home under it. When there is no rollout left to
  adopt the mapping is dead: it is cleared and the turn starts a new thread with the
  system prompt and the handoff, because `resume` on a missing rollout fails the turn
  outright (`thread/resume failed: no rollout found for thread id`).

### Codex hook trust

Codex CLI 0.163.0 or later is required in native, pty, and Ollama modes.
Every launch passes `--dangerously-bypass-hook-trust`, including resume and compaction.
This keeps enabled hooks active without a review dialog, even when `permissions.mode` is `off`.
With approvals enabled, the same launch also carries the inline approval hook.
The bypass runs enabled workspace hooks as well as host hooks.
Protect hook configuration in persistent workspaces before you enable it.

### Account profiles

`accounts` names authentication profiles; `routing` selects an alias for the active backend.
Keep account selection separate from backend and model selection.
Resolve each account into a value passed with the turn; never change the daemon's environment for a turn.
Concurrent conversations can select different accounts.

Claude selects credentials with `CLAUDE_CONFIG_DIR`; a null home leaves that variable unset.
Workspace transcript links preserve resume across profile contexts without sharing complete personal histories.
Codex selects authentication from the account home and keeps the daemon's default configuration source.
Its per-workspace, per-account home shares workspace sessions, without copying credentials.
Transcript lookup, handoff, compaction, and sandbox grants must use the same effective paths as the spawn.

Missing selected profiles fail explicitly.
Only ordered routing lists permit fallback after provider-confirmed exhausted credits or quota.
Keep each attempt within the saved backend and list; start with the saved alias and attempt each alias once per turn.
Save the successful replacement. Generic rate limits, authentication errors, network errors, overload, and model capacity do not trigger fallback.
After partial work, continue only from a durable native transcript with completed tool results.
Unknown or incomplete checkpoints stop automatic retry. Never replay the original request after completed tool work.
When account configuration is absent, preserve existing spawn and session behavior.

### Shared workspaces

Every session of a conversation runs in one directory (`protocol.Frontend.workspace_name`),
so a workspace path no longer identifies a session. Three places used to assume it did:

- **Handoff.** `transcript.prepend_latest_handoff` takes the session uuid and the platform.
  On a platform in `agent.SHARED_WORKSPACE_PLATFORMS` it reads only the same uuid's file on
  the other backend; the newest transcript in the directory is a different thread's.
  `cron` keeps the old rule (newest other session in the workspace), because a profile
  change mints a new uuid there on purpose.
- **A codex first turn.** It has no thread id until codex writes the rollout, so the
  follower finds the file by cwd, and the cwd is shared. `_run_codex_exec` snapshots the
  rollouts on disk before the spawn and excludes them, and `CodexBackend.run` holds one
  `asyncio.Lock` per directory, so the only new rollout with that cwd is its own. A resumed
  turn takes no lock. Without both, the loser of two concurrent first turns delivered the
  winner's reply and stored the winner's thread id.

  **The lock covers discovery, not the turn.** `_FirstTurnGate` is released by the follower
  the moment it binds a path, which is about a second after the spawn, and again on exit for
  a turn that never got a rollout at all. That second release is why there is no discovery
  timeout. Holding it for the whole turn was the earlier rule and it serialised a whole
  conversation: three new threads in one Slack DM ran back to back at 41m40s, 1m37s and the
  rest, and the two behind the first waited 36 and 32 minutes for a file that already
  existed. New threads in one DM now start together; only their first second overlaps.
- **The outbox and the inbox.** A turn's outbox is `outbox/<session uuid>/`, created and
  retired by the orchestrator, so two threads' deliveries never mix; uploads land flat in
  `inbox/` with a numeric suffix on a clash. The workspace root is the conversation's own
  folder, for the human as much as the agent, so nothing else is split per thread.
- **The session stores.** claude keys `projects/<hash of path>/`, codex keys the mapping
  and `CODEX_HOME` on the path, so a moved directory orphans both. `migration.migrate_thread`
  moves the transcript, the mapping and the rollout on a session's first turn in the new
  layout. Measured on both CLIs: `claude --resume` and `codex exec resume` pick the
  conversation up from the moved directory and record the new cwd from then on.

### Tool / skill counts (footer display)

- **claude**: skills populated by CLI; tools from `tool_use` blocks.
- **codex**: no skill concept in the footer (`skill_counts` always empty). Tools from the rollout's `item_completed` events, which name items in PascalCase (`CommandExecution`, `FileChange`). `Reasoning`, `UserMessage`, `AgentMessage` and `ContextCompaction` are what the turn did rather than tools it called, so they are excluded; an unknown type counts as a tool, so a new one appears in the footer rather than vanishing. `list_skills()` scans `$CODEX_HOME/prompts/*.md` for the picker.

### Interim progress

When enabled, native and Ollama turns from both backends can forward mid-turn
narration through the shared progress sink. Claude consumes its stream line by line
in `agent._consume`; Codex follows its rollout file (`_RolloutFollower`), polling it
once a second while the turn runs. An `AgentMessage` carries a `phase`, so narration is
read from the producer rather than inferred: `commentary` is forwarded, `final_answer` is
not, because `Response.body` posts that one once as the answer. The existing
`InterimProgress` relay then applies its warm-up and pacing policy.

Progress delivery is best effort: a parser or frontend failure is logged and never
turns a successful agent run into an error. Claude pty has no line-oriented stream,
and Telegram still inherits the frontend no-op, so both remain unsupported.

### Where codex's machine data comes from

A hosted codex turn runs the **interactive** binary rather than `codex exec`, so the
pane mirrors codex's own UI; see [panes](panes.md). Either way it runs **without
`--json`**. The flag would put the same events on stdout, but a
`--json` run renders JSONL into the terminal, and the terminal is what the pane mirrors
(see [panes](panes.md)) — so it buys a parser and costs the live view.

Everything is read from the rollout instead, by `parse_codex_rollout`:

| Needed | Rollout record |
|---|---|
| thread id | `session_meta.session_id` |
| the reply | `event_msg/task_complete.last_agent_message` |
| turn finished | `event_msg/task_complete` present |
| turn failed | `event_msg/task_complete.error` or `event_msg/turn_aborted.reason` |
| tool counts | `event_msg/item_completed.item.type` |
| usage fallback | `event_msg/token_count.info.last_token_usage` |

An `error` on `task_complete` is terminal even though the turn has a completion
record. The backend raises it before the empty-reply nudge. Authentication
rejections get a fixed, credential-free notice. A selected-model capacity error
gets a fixed notice naming the capacity limit and suggesting a retry or a model
change, without claiming that no work occurred. The provider's raw text stays
in the Codex rollout and never becomes the Slack reply.

Usage and the context reading already came from the rollout before this, so the numbers
in the footer did not move.

One parser serves both the hosted and the unhosted arm. That is the point: two readers of
one turn drift, and a hosted turn reporting differently from an unhosted one would be
invisible until somebody compared them.

The rollout is append-only across `codex exec resume`, so the follower records the file's
size before the spawn and reads only what arrives after it. Parsing from the top would
fold an earlier turn's tool counts and final message into this one.

### System prompt

- **claude**: `--system-prompt-file <path>`, a 0600 file staged in the workspace and
  discarded after the turn. The inline `--system-prompt <text>` is a real flag but hidden
  from `--help`, and the file variant keeps the one argument cotf cannot bound off the
  command line. Only sent when (re-)establishing a session; a healthy `--resume` reuses
  the prompt claude recorded into the session (`--system-prompt-snapshot` defaults to on).
  There is no fallback to the inline flag: a CLI release that drops the file variant makes
  every first turn fail loudly at launch (`unknown option`), which is the intended trade
  over quietly putting the prompt back into argv. pty mode still passes the inline flag,
  because claude-pty's handling of the file variant has not been measured.
- **codex**: no flag — format hint is prepended to each user message.

### The turn's prompt

One argv element is capped at `MAX_ARG_STRLEN` (32 pages, 131072 bytes, Linux), and a reply
in a long Slack thread replays up to 50 prior messages ahead of the prompt. Measured on the
thread that broke: 131360-142743 bytes, which killed the spawn in `execve` with `E2BIG`
before the CLI started. The user saw the failure as the reply itself:
`OSError: [Errno 7] Argument list too long: 'ollama'`.

- **claude, native and ollama**: written to the CLI's stdin by `agent._exec`, which passes
  `DEVNULL` when a turn has no prompt. An inherited open pipe would instead cost the CLI's
  3-second stdin probe before the turn starts. Verified end to end on the deployment host
  through `ollama launch claude`: 143072 bytes in argv reproduced the `E2BIG`, and the same
  bytes on stdin answered correctly in one turn, so the launcher does forward its stdin.
- **claude, pty**: stays in argv, and so does the inline system prompt. claude-pty reads
  its prompt from argv and its stdin is the pane's TTY. **Known gap**: a pty deployment
  still dies on a prompt past the argv cap.
- **codex**: stays in argv on every arm, so the same gap applies. The tmux arm moves that
  argv into the pane script (`_write_pane_script`), which lifts the 16 KB imsg limit a tmux
  client imposes, but the script still execs codex with the prompt in argv, so codex's own
  `execve` carries it either way.

### Permission mode

- **claude**: `--permission-mode bypassPermissions` (per the experimental warning in README).
- **codex**: no flag — built-in tools (`read`, `bash`, `edit`, `write`) all enabled by default.

### Image input

Both: frontends save images to workspace, agent reads through its own file tooling. No `-i` flag or equivalent. Models are multimodal.

## Rough performance footprint

Rough numbers from one cold turn (a trivial one-word prompt, no tools) driven through `ollama launch <cli> --model deepseek-v4-flash:cloud` so both backends hit the same model — this isolates per-CLI overhead from model differences. n=2, single machine; wall time includes the `ollama launch` spawn and the cloud round-trip, so absolute times are network-dependent. **Treat the relative ordering as the signal, not the exact figures.**

| Backend  | Wall / cold turn | Peak process-tree RSS | Context the CLI injects | CLI runtime |
|----------|------------------|-----------------------|-------------------------|-------------|
| claude   | ~4–5s            | ~430 MB               | ~33.5k tokens           | Node        |
| codex    | ~10–13s          | ~175 MB               | ~26.8k tokens           | Rust        |

Reading it:

- **Latency:** codex is the slower and more variable of the two.
- **Memory:** codex is lighter (Rust binary, ~175 MB vs claude's ~430 MB Node tree). The Python daemon baseline is ~28 MB, so the rest is the CLI tree.
- **Context overhead** (tokens each CLI prepends before the user prompt) drives per-turn cost: for this one-word reply, both landed at ~$0.0026–0.0033 on deepseek pricing.

Warm resumes are faster than these cold numbers and skip the first-turn system-prompt re-send.

## Where the model and the effort come from

One resolver decides, and the backends consume its answer. `agent.resolve_profile(name)`
returns a frozen `AgentProfile(backend, mode, model, effort, ollama_context_window)`
with every value already routed, and `agent.get_backend(profile)` binds the model and
the effort onto the backend it constructs. Nothing below that line reads `settings`
for any of the four.

Two things depend on that.

**The routing lives in one place.** Which key owns the effort depends on the mode:
under a launcher it is `agent.ollama.effort`, otherwise the backend's own. The model
is suppressed entirely under a launcher, since `ollama launch … --model X` already
pinned it and a second `--model` would be a dead flag on the wrapped argv. Both
backends used to re-derive that, and `current_backend_key` derived it a third time.

**A per-job override is safe under concurrency.** The worker runs several jobs as
asyncio tasks in one interpreter. The answer travels as an argument from
`jobs/agent_runner.py` through `agent.run(profile=…)` into the constructor, so two
jobs cannot read each other's. Any design that swapped process-global settings around
the call would be a data race, which is why the profile is a value and not ambient
state.

**Both backends apply the effort in pty mode.** For codex, `-c` is a global option,
not an `exec` one, so both argv builders pass it and `_effort_args` resolves it once
for both. Verified by driving the interactive TUI under tmux with
`-c model_reasoning_effort="low"` against a `config.toml` saying `medium`: codex's own
statusline read `gpt-5.6-luna low`, and a `resume` with `xhigh` on the same thread
reported `xhigh`.

Claude was an exception until the same method was applied to it. `--effort` is a
session flag in claude's own help, not a `-p` one, and the interactive TUI acts on it:
started under tmux with `--effort low` it banners `Opus 5 (1M context) with low
effort`, with `--effort max` it banners `max`, and with no flag it banners the
`effortLevel` from settings. The earlier carve-out rested on the flag being untested
rather than on any measurement, and it had grown a `$model` refusal that dropped the
model change along with the effort.

`AgentProfile.key` is the `backend:mode:model` string that seeds session uuids. It is
a wire format: codex substitutes `default` for an empty model and claude does not, and
that asymmetry is preserved deliberately because changing the rendering would restart
every session an earlier build wrote.

## Transport modes

### ollama launch

Wraps the agent CLI in `ollama launch <agent> --model <X> --yes --`. Implementation: `OllamaLauncher` at `src/claude_on_the_fly/agent.py:636`. Triggered by `agent.claude.mode: ollama` / `agent.codex.mode: ollama`. Requires `ollama` installed and target model pulled (`ollama pull <name>`). Session resume, tool use, and Skills behave identically to native mode — only the model provider changes. For claude, the footer cost reflects Ollama's billing (`:cloud` models) or `$0` (local). For codex, the argv also carries `-c web_search="disabled"`: codex sends its hosted web_search tool by default, and ollama's endpoint refuses the whole request over it (`the web_search tool is not supported`).

### pty (claude only)

Drives `claude-pty` from [claude-interactive-p](https://github.com/CJHwong/claude-interactive-p) under a PTY, surfacing `ctx N%` and `5h N% → HH:MM` in the footer (fields `claude -p` doesn't expose). Wall-clock ~1–2s slower per turn. Doctor surfaces three stale-install failure modes: missing `claude-pty` binary, missing `jq`, or missing Stop-hook / statusline-shim wiring in `~/.claude/settings.json`. Tool/skill counts are not surfaced in pty mode.

**pty spawns trust their workspace first.** claude records a per-directory trust decision and skips the dialog only in non-interactive mode — `-p`, or a non-TTY stdout ([`claude --help`](https://docs.claude.com/en/docs/claude-code/cli-reference), verified on 2.1.220). Native mode therefore never sees it and pty always does, because handing claude a TTY is what pty is for. An untrusted directory does not fail the turn, it stops on `❯ 1. Yes, I trust this folder` and waits for a keystroke nobody sends, so the turn ends at the caller's timeout with no output. No flag suppresses it interactively and no subcommand grants it (`claude project` only purges), which leaves claude's own project-state file as the only lever. `pty_install.ensure_workspace_trusted` sets `projects.<workspace>.hasTrustDialogAccepted` there as the first statement of `_exec_pty`, before the spawn — after would be useless, since claude waits rather than failing.

Bounded three ways. Only paths under `DATA_DIR/workspaces` qualify (`cotf_owns_workspace` resolves before comparing, so `..` cannot smuggle one in), so a session pointed at an operator's own checkout is left alone. Only that one key is written, through a temp file and `os.replace` at `0600`, and a state file that fails to parse is reported rather than replaced — the file is claude's, reaches megabytes, and rewriting it from a failed parse would discard the lot. `st_mtime_ns` is compared before the replace and the read retried (three attempts) when it moved, because claude rewrites this file on its own schedule; that is a re-read, not a lock, since claude takes no lock either. A successful grant is memoized per process, so a daemon does not re-parse a megabyte per turn.

It grants no privilege: cotf created the directory and already runs claude with `--permission-mode bypassPermissions`. The seatbelt jail and the approval gate are the controls, and neither is touched. Two limits worth knowing: on the first-run path where the file does not exist yet there is no mtime to compare, so a file claude creates inside that window would be overwritten; and the process memo does not notice a trust key stripped by hand, which stays memoized until restart. A failed grant is logged and the spawn proceeds anyway, degrading to the old hang rather than refusing the turn.

**The state file is not inside `CLAUDE_CONFIG_DIR` by default.** It is `$CLAUDE_CONFIG_DIR/.claude.json` when that variable is set, and `~/.claude.json` at *home root* when it is not — not `~/.claude/.claude.json`, which on a machine that once set the variable may exist as an unrelated stale file with no `projects` key at all. `pty_install.claude_state_file` encodes that split and resolves the variable through `envfile`, so it reads what the daemon receives rather than what the viewing shell exports.

**Compaction under pty needs claude-interactive-p's `PostCompact` hook.** claude-pty's envelope is written by its **Stop** hook, and a compaction fires no Stop hook: it produces no assistant message. Without a second writer the envelope never appears, the TUI drops back to waiting for input, and claude-pty's poll loop has no wall-clock cap of its own — so the run only ends when the caller's timeout does, an hour by default. `hooks/postcompact_envelope.sh` writes it instead, gated on `trigger == "manual"`: Claude Code's *own* mid-turn compaction lands as `trigger: "auto"` while the real turn is still running, and an envelope there would end the turn early and return the summary in place of the answer. `checks.check_pty_hooks` warns (does not block) when the hook is absent, so an older install keeps running ordinary turns and only loses compaction.

`ClaudeBackend.compact` runs in whichever mode the backend is in — no cross-mode shortcut. Reaching for `claude -p` from a pty backend would forfeit what pty is for (an operator can `tmux attach` to a live turn, and a compaction is the longest, priciest thing a thread does, so the worst one to make invisible), and the two resolve their own effort / fast-mode / output-style settings, so a `-p` compaction could summarize a conversation under settings it never ran under.

Whether a compaction happened is reported in-band in both modes, under the same `compact` key. Native `-p` emits `{"type":"system","subtype":"status","status":"compacting"}` and then a `compact_result`, folded in by `agent._fold`; the pty PostCompact hook writes the equivalent subtree into its envelope. Without that signal a compaction is indistinguishable from a turn that died — both end `subtype: "success"` with an empty `result` — which is why `run()` checks for one before reaching for `NUDGE_PROMPT`. The token numbers come from the transcript either way, out of the newest `compact_boundary` record's `compactMetadata` (`preTokens` / `postTokens` / `durationMs`); those count the conversation, not the billed prompt, which also carries the uncompactable system prompt and tool schemas.

### Compaction

Both backends compact, by unrelated mechanisms.

**claude** takes `/compact` as a prompt. The CLI intercepts it, emits `status: "compacting"` then a `compact_result`, and writes a `compact_boundary` into the transcript carrying `preTokens` / `postTokens` / `durationMs`. It is a standalone operation: no turn, no reply.

**codex** has no compaction command we can send. `thread/compact/start` belongs to the app-server protocol, which `exec` doesn't speak — and sending `/compact` as a prompt is the trap: `exec` *recognizes* it (a bogus slash command answers `Unknown command`) and replies `Context compacted.`, but the context is untouched. Measured on one thread: 45,730 → 46,335 → 46,357 tokens, with none of the compaction bookkeeping the binary defines appearing in the rollout. The turn compacts in memory and `exec` exits without writing it back, so the next `resume` rebuilds from an unmodified rollout. **Never send it.**

What works is the threshold codex checks itself before each turn (`run_auto_compact`, in exec's own code path). `CodexBackend.compact` passes `-c model_auto_compact_token_limit=<low>` for that one run, so the check fires and the user's `~/.codex/config.toml` is never touched. Same thread: 46,357 → 18,507, and it survived later plain resumes.

Codex's route needs a turn to hang off, and the model then answers that turn's prompt. An earlier trigger, "Reply with the single word: compacted", did reach the model: it answered the user's next question with "compacted", and one ollama model made tool calls that compacted the thread again in a loop. So `compact` watches the rollout and cancels the run at the first `turn_context`. At that point any compacted history is on disk and the model has not been called yet. It stops there even when no `compacted` record came first, so a run that skipped the compaction never reaches the model either; it reports a failure. The trigger text is now inert ("Automatic context checkpoint. No action is needed.") as a backstop. Only records written after the run starts count, so an older compaction in a long thread does not.

The `compacted` record is the evidence of success. A token drop is not: codex re-sends about 10k tokens of developer instructions after compacting, and judging by the drop failed real compactions. Codex writes no size after the compaction and no duration, so `Compaction` carries only `pre_tokens`, and `summary()` omits the timing rather than printing "in 0s".

**The numbers on both backends.** `pre_tokens` is the whole prompt before. Nothing measures the whole prompt after. claude's `postTokens` counts the summarized conversation only and leaves out the system prompt and tools, so it is reported separately as `conversation_tokens_after` and never with an arrow. Measured on one thread: 55,161 before, 6,050 conversation after, and the next request was 50,171.

### Context readings

Both modes report prompt size and window size, which is what the auto-compact gate thresholds on. pty reads them off the statusline (`context_window.total_input_tokens` / `context_window_size`). Native derives them in `_native_context_fields`: all three `usage` terms summed, paired with the widest `modelUsage[…].contextWindow`. codex reports both in its rollout instead of on stdout — `last_token_usage.input_tokens` for the turn's own prompt and `model_context_window` for the window, read by `transcript.extract_codex_prompt_tokens` (which skips the `input_tokens: 0` count a compaction writes, since that describes the pass rather than the context it left behind). **ollama has no window to read**: the claude CLI fills in `contextWindow` from its own table even when ollama is serving another vendor's model (200000 observed for `glm-5.2:cloud`), so the figure describes a model that is not answering. Cost has a real substitute in the OpenRouter registry; a context window has none the engine can derive, so the engine does not invent one — unset, it reports the token count and no window, which switches the auto-compact gate and `ctx N%` off there instead of thresholding against a made-up denominator. The count is the routed model's own, so the idle compaction, which thresholds on the count alone, still works. `agent.ollama.context_window` lets the operator state the window instead. A stated window is not a guess, so with it set both `ctx N%` and the gate work in ollama mode; `_native_context_fields` takes it as `window_override` and skips the `modelUsage` lookup. `$compact` is unaffected. Note `Response.tokens_in` is **not** usable for this — it omits `cache_creation_input_tokens` by design, and on a cold cache that is most of the prompt (22k of 40k on a measured turn), which is exactly the case the feature exists for.

## Persona / cross-backend handoff

- `ensure_persona()` in `agent.py` symlinks a persona into every workspace as both `CLAUDE.md` (for claude) and `AGENTS.md` (for codex) — see `PERSONA_FILENAMES`. The source is `~/.claude-on-the-fly/CLAUDE.md` unless the caller resolved a per-chat one through `agent.persona_for` (Slack channel, Telegram chat, or job key) through its `personas:` table.
- `transcript.py` handles cross-backend handoff: when the daemon switches backends, it parses the prior backend's session JSONL into a single prompt so context carries over. If you're changing session-log paths or output schemas in a backend, this is the file that will break.
- `remove_workspace_sessions()` deletes the session directory claude keys to a workspace path but keeps *outside* it (`~/.claude/projects/<hash>/`) and removes matching Codex mappings from the daemon-owned store.

### Direct Codex diagnostic output

The direct `codex exec` subprocess writes its final reply to stdout and ongoing
narration (including tool output) to stderr. Keep the final reply subject to the
shared 8 MiB cap, but drain stderr continuously and retain only its last 64 KiB
for exit diagnostics. Cumulative narration is not a response-size violation.
The rollout remains the durable execution record. Both readers must be cancelled
and awaited when the turn is cancelled or the stdout cap is exceeded, so a
surviving descendant holding a pipe cannot strand the reader tasks.

### Codex capacity recovery

A terminal `server_overloaded` error permits three retries after 10, 30, and 60 seconds.
The backend also recognizes the older capacity message when Codex omits the error code.
Retries keep the selected model and resume the same native thread.
The continuation prompt requires a state check before actions and prohibits repetition of completed actions.
After tool activity, recovery requires recorded results for every tool call.
Missing thread identifiers or incomplete results stop recovery.
All attempts and waits share the original timeout budget, and cancellation stops a pending wait.
The backend preserves the thread mapping even if every attempt fails.
Usage and tool counts include failed attempts that precede recovery.
Authentication errors, access errors, and unrelated failures do not enter capacity recovery.

## Verified reply blocks

The optional `verified_reply` section of operator `config.yaml` selects one
dependency-free Python formatter by absolute path and SHA-256. The Codex PTY
profile exports that pin as `COTF_VERIFIED_REPLY_FORMATTER_PATH` and
`COTF_VERIFIED_REPLY_FORMATTER_SHA256` for the turn. A compatible formatter
returns its block and a standalone digest marker derived from its UTF-8 output.

The rollout follower supplies only this turn’s new records. The verifier
accepts a single literal `uv run --script` invocation via Codex code mode.
The call and result must have the same tool call ID and turn ID. The host
accepts its own path variable or the installed plugin-root anchor when the
launch environment resolves it to the pin. It rejects composed shell commands
and JavaScript that could rewrite a subprocess result. An explicit `--plain`
call opts out for translation by the model.

Before frontend delivery, the host verifies the script bytes and reproduces
the result in isolated Python. It replaces a standalone marker or accepts an
already complete standalone block. Repeated identical invocations can share one placement. Each execution keeps
its own call ID and output digest in the receipt.
Other asks keep their original text. A missing or ambiguous marker on a
verified invocation withholds the raw reply and reports a delivery error.
The delivered Response carries hashes of the original body, the sent body,
and each formatter result. This verifies delivery only. It cannot prevent
duplicate tool calls made earlier in the turn.

A formatter can explicitly submit the complete frontend reply with
`--reply-before <assessment and preceding results>` and optional
`--reply-after <remaining results>`. The formatter owns the complete message,
including sibling asks. The host reproduces that full submission and sends
its verified body even if the final assistant message omits the marker.
A complete receipt includes `delivery_mode: complete_reply`; the raw and
delivered digests still refer to their separate messages. The Codex transport
rejects a submission while another tool is active, later tool activity
(except an identical resubmission), and a new user message before delivery.
A trusted structured-tool adapter must enforce the same turn ordering before
supplying execution receipts. Mixed block and complete submissions are ambiguous.

This feature assumes the daemon and its per-turn Codex rollout are trusted.
A runtime that cannot protect its execution observations must leave it disabled.


## Stub backend (test/development only)

`agent.backend: stub` (or `AGENT_BACKEND=stub`, or a named profile with
`backend: stub`) selects `backends/stub.py`: a deterministic, scripted
backend that never calls an agent API, never spawns a CLI, never touches the
network, and needs no account or credential. It exists so integration paths
(orchestrator, jobs, footer, compaction, error handling) can be tested
without a model. **Never run it in production**: it answers from a script,
and construction logs a warning saying so. It occupies the same position as a
real backend, so sandbox/approval posture around a turn is unchanged; it
writes only its session JSONL under `<workspace>/.cotf-stub/sessions/`.

Behaviour, in precedence order:

1. Inline directives in the prompt: `[[stub:reply=...]]`,
   `[[stub:error=timeout|quota|quota_partial|quota_partial_incomplete|auth|empty|partial]]`,
   `[[stub:tools=Bash:2,Read:1]]`, `[[stub:progress=...]]`. Directives are
   stripped before the prompt is echoed or stored.
2. A scenario file (`agent.stub.scenario`, resolved inside the data dir;
   paths escaping it are refused): YAML/JSON with `rules` (first match wins;
   `match` substring, `match_regex`, or `turn`), a `default` block, and
   optional `skills`. Rule fields: `reply` (with `{prompt}`, `{turn}`,
   `{history_count}`, `{session_uuid}`, `{user_name}`, `{platform}`
   placeholders), `error`, `tool_counts`, `skill_counts`, `tokens_in`,
   `tokens_out`, `cost`, `duration`, `model`, `suggestions`, `progress`,
   `attachments` (workspace-relative only), `delay_seconds`.
3. Default: echo `[stub] {prompt}` with deterministic token estimates.

Same session UUID accumulates history; `compact()` summarises token counts;
`session_log_path()` returns the JSONL once a turn has run;
`takeover_command()` is `None`. Quota errors raise `AccountExhaustedError`
with `tools_started`/`resume_ready` set per kind, so `account_fallback` and
jobs `min_tool_calls`/`success_marker` paths can be exercised. Stub turns
bypass account routing entirely. `agent.stub.mode` accepts only `native`;
anything else fails loudly at profile resolution. CLI existence checks skip
the stub.
