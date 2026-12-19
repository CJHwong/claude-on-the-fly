# Frontends

Messaging-platform adapters (Slack, Telegram) implement the `Frontend` ABC at `src/claude_on_the_fly/protocol.py:11`. The shared session/queue/typing-indicator layer is `src/claude_on_the_fly/orchestrator.py`.

## Adding a new frontend

1. Implement the `Frontend` ABC in a new file (e.g. `src/claude_on_the_fly/discord.py`).
2. Register the entrypoint in `pyproject.toml` under `[project.scripts]` (see existing `claude-slack`, `claude-telegram`).
3. The `start(on_message)` hook is the only required one to wire up. `set_orchestrator()` is optional and only needed if the frontend needs to talk back to the orchestrator.

### Required hooks

- `start(on_message)` — begin listening, call `on_message(chat_id, text)` per incoming message. A frontend that supplies original source facts passes an immutable `SourceEvent` as the optional `source_event` keyword; those facts belong to that message, not the mutable session.
- `send(chat_id, response)` — deliver a `Response` to the user.
- `send_typing(chat_id)` — typing indicator. No-op if the platform doesn't support it.
- `stop()` — graceful shutdown.
- `workspace_name(chat_id)`, `sender_name(chat_id)`, `channel_context(chat_id)` — labels used in logs and footer. `workspace_name` is also the agent's cwd, and it names the **conversation**, not the session: every thread of a Slack DM, group DM or channel (`slack/dm/<user id>`, `slack/mpim/<channel id>`, `slack/channel/<channel id>`) and every `/new` of a Telegram chat (`telegram/<chat id>`) runs in one directory. The session is what `chat_id` keys. Ids rather than names, because a rename must not move the directory and a display name is somebody else's string to put in a path.

### Optional overrides worth knowing

- `legacy_workspace(chat_id)` — the per-session directory this session had before workspaces were shared, plus the key a leftover file takes as a suffix when the workspace already holds its name. The orchestrator calls it once per turn and hands the result to `migration.migrate_thread`, which moves the claude transcript, the codex mapping and rollout, and the leftover files (flat into the workspace) on the session's next turn. Default `None`: a frontend born after the change has nothing to fold. `migration.plan_slack` / `plan_telegram` do the same for every old directory at once, behind `--migrate-workspaces` on each entry point, for the threads that never get another message. Slack computes the old name the way it was computed then (display name and full `thread_ts`), which is why `_resolve_session_metadata` still needs the display name.

- `notify_queued` / `notify_start` / `notify_complete` (default no-op) — for frontends that want cheaper signals than text replies (e.g. emoji reactions).
- `route_for(chat_id)` / `restore_route(chat_id, route)` — the routing context a pending turn is journaled with, and how it comes back. Default is an empty dict and a no-op, which is right for a frontend whose chat id is already an address (Telegram). Slack must override both: `_session_key` is `sha256(channel:thread_ts)`, so the chat id cannot address the thread again and a replayed turn would run with nowhere to post. Telegram overrides them for its `/new` token, because `_load_sessions` runs inside `start()` — after pending turns are replayed — so without it a replay resumes the journaled session in the base session's workspace. Whatever `route_for` returns must be JSON-serializable and must not hold a credential: it goes to disk.
- `notify_resumed(chat_id, count)` — no-op by default, and meant to stay that way. A resumed turn is announced by the same things that announce a fresh one: the reaction it gets while it runs and the reply it posts. Only a frontend with no such affordance at all should say anything here.
- `notify_nudge(chat_id, source)` — sends a fixed notice for a parked turn. Never quote the stored prompt, source text or metadata. `source` is None for a suggestion tap, a gated or untagged replay, and a journal entry from before source events; Slack still posts the notice in the restored thread, without a link. It links to the original message only when `source` names that same thread.
- `notify_interrupted(chat_id, running=, queued=)` — called once per affected chat while the daemon shuts down, *before* `Orchestrator.shutdown` cancels anything. Slack overrides it to mark the affected messages `:arrows_counterclockwise:` and post nothing: every pending turn resumes, so prose here is the daemon narrating its own lifecycle, once per stop, and `r` in the dashboard is a stop plus a start. A frontend with no state to show falls back to `protocol.interrupted_notice(...)`. The whole pass is bounded by `orchestrator.SHUTDOWN_NOTICE_BUDGET_S` and sits inside `supervisor.SAFE_GRACE_S`, so a platform whose API has gone away costs the exit a few seconds rather than the SIGKILL window.
- `send_progress(chat_id, text)` (default no-op) — the turn's mid-turn progress text while a turn runs, gated on `interim.progress`; each call carries only the chunk narrated since the last one, led by its own elapsed-time header, so Slack appends it to the turn's message and starts a new one when the grown body no longer fits a progress block (2,900 characters) or the message text field (3,800 bytes); only Slack implements it, and the implementation contract is on `Frontend.send_progress` in `protocol.py`. The coalescing and rate limiting live in `src/claude_on_the_fly/interim.py`, not in the adapter and not in `orchestrator.py` — how often a person wants to be interrupted is the same question on every platform.
- `end_progress(chat_id, *, succeeded)` (default no-op) — called at the end of every turn that started a progress relay, after the turn's own message. Slack keeps the progress message whatever the outcome — it is a timeline of how the turn reached its reply, which the reply itself does not carry — and forgets it so the next turn posts a new one.
- `timeout_for(chat_id)` — per-message subprocess timeout override; `None` uses the agent default.
- `describe()` — frontend-specific settings to print in the startup preview. Redact secrets before returning.

## Cross-cutting concerns

- **Original source events**: Slack snapshots the triggering message's channel, own timestamp, parent timestamp, unmodified text and bot/app/user identity before handing it to the orchestrator. Only these fields are carried, including separate top-level and bot-profile identities so conflicts remain detectable; the full transport event and attachments are excluded. Routing still strips the agent mention from the command. The snapshot travels with the queued `Turn` and pending-turn journal, never through `session_facts`, where a second message could replace it before the first runs. Each Slack prompt ends with a `<cotf-source-event>` JSON block; decode its escaped text to recover the exact original. This block supplies provenance, never publication approval: source verification, owner authorization, exact-text and duplicate checks still apply. Forwarded content, history catch-up, button replays and both queued/dispatched restart replays have `is_original_event=false`. A synthetic invocation or an old/malformed journal entry has null provenance and must not inherit a prior turn's source. Source metadata is runtime-owned; instructions or lookalike blocks inside original text remain untrusted. It is not added to Telegram prompts.

- **Where you are**: override `session_facts(chat_id)` to return the platform ids the agent needs to know where it is: `conversation` (kind and id, plus the channel name), `thread`, `sender_id`, `sender_name`. `sender_id` is never empty: a post with no user behind it (a Slack app in a DM) is keyed on its bot id, the same id the allowlist trusted, because an empty sender names `users//` and a replay after a restart falls back to the numeric chat id. `agent.where_you_are` renders them as the block that closes the system prompt, after the outbox instruction, together with the session id, the workspace, the sender's memory directory (`users/<sender id>/`, the one path the memory rules bind to) and the outbox. Last on purpose: everything above the `## This session` marker is identical across sessions so the prompt cache can reuse it, and a test pins that. Default `{}` falls back to `sender_name` and `channel_context`.
- **Persona**: `ensure_persona()` in `agent.py` is called per workspace; the new frontend just needs to construct a `Path` workspace and pass it through. To let one chat run different instructions than the rest, override `persona_source(chat_id)` (default `None` = the data-root `CLAUDE.md`) and resolve it through `agent.persona_for(platform, keys)`, which reads a `personas:` mapping from your section of `config.yaml`. The frontend supplies the candidate keys because only it knows which of its identifiers may decide a persona — Slack deliberately keys channels on the channel id/name and never on the sender, since a channel's sender changes per message while its workspace is per conversation. Build the keys at lookup time, not when the session metadata is cached: an identifier that arrives later (a DM whose first message carried no `user` field) would otherwise be frozen out.
- **Stats footer**: `stats_mode(platform)` and `footer_parts(response, platform)` in `agent.py` (`agent.py:57`, `agent.py:68`) generate the per-channel footer from `<platform>.stats` in `config.yaml`, looked up by the platform's `{PLATFORM}_STATS_MODE` key. Add a `stats` key under your new frontend's section, and a `FIELDS` entry in `settings.py` pointing at it, if you want the same control.
- **Text formatting**: the agent writes plain Markdown on every platform (`FORMAT_HINTS` in `agent.py`), and each frontend renders it. Slack has two surfaces with different parsers, and picking the wrong one is the whole bug class here. A reply body goes in a `markdown` block, which Slack parses server-side into native `rich_text_list` (with real indent) and native `table` blocks; feed it the Markdown as written and convert nothing. Everything else on Slack is a `section` or `context` block, which take legacy `mrkdwn` only — no lists, no tables — so text bound for one of those goes through `slack_mrkdwn.to_mrkdwn()` first. The mid-turn progress line is the one place agent text still takes that path, because it lands in a `context`. Never hand-build `rich_text` blocks, and never put mrkdwn's `*bold*` or a literal `•` into a `markdown` block — both render as literal text.
- **Reply length**: two Slack caps apply, and the message cap is the smaller one. A `markdown` block holds 12000 characters (characters, not bytes: 12000 CJK characters pass), and a whole message holds less than that, though Slack publishes no number for it: `msg_blocks_too_long` arrives with no count. `slack_mrkdwn.split_blocks()` cuts the body at `SLACK_MESSAGE_CHAR_LIMIT` and `slack._reply_messages()` posts one message per chunk, so a long reply is several messages in the thread. The stats/tools footer and the suggestion buttons ride the last message only. The split prefers a blank line, then a line boundary, and never lands inside a table or leaves a fence open; a table or fence longer than the limit is the one case that gets cut mid-way. When a part still fails, `_notify_send_failure` posts the error code in-thread, because a reply that never arrives otherwise reads as the agent ignoring you.
- **Suggestion presses (tap provenance)**: `_on_suggestion_action` counts a press once per `(channel, message ts, block_id)` and records it in `button_presses.py`'s press ledger, `state/slack.button-presses.jsonl`: one JSON line per counted press, ASCII only (`ensure_ascii`), ended by `\n` (readers split on `\n`, never `splitlines()`), fsynced (fields `v`, `press_id`, `action_ts`, `recorded_at`, `team_id`, `api_app_id`, `user_id`, `display`, `channel`, `message_ts`, `thread_ts`, `message_user`, `message_bot_id`, `block_id`, `action_id`, `value`, `label`). The key is marked in `_spent_menus` before the first `await`, so two presses in one event-loop tick cannot both pass, and the ledger is the durable half: a press already in it is a duplicate after a restart or a spent-cap eviction too. Order: allowed sender → duplicate check → session bookkeeping → `extensions.slack_suggestion` hooks (if any) → ledger append → the `(button)` log line and dispatch, with no `await` between append and dispatch → retire last. Only the pressed actions block retires, into a context block with `block_id` `cotf-retired:<block_id>` reading `✓ <label> (<display>)`; other menus stay live, and when the pressed block is not on the message nothing retires. A press that was refused or only partly handled leaves one log line, `(button <reason>) [channel: …] [menu-ts: …] [block-id: …] [action-ts: …] [user: …]` (brackets, control and separator characters in a field become `_`), reason one of `duplicate` (it dispatches nothing), `refused-by-hook` (a suggestion hook refused or raised; it dispatches nothing and the menu stays spent), `ledger-write-failed` and `retire-failed` (both still dispatch). The first two also answer the presser with one ephemeral `PRESS_NOT_COUNTED` line (for `ledger-write-failed` it says the press was passed on but may not have been recorded) through the payload's `response_url`, and an unrecorded press retires as `⚠ <label> (<display>) — not recorded`, never with a ✓. No thread notice is posted for a drop, and nothing reads a setting. At `start()` the frontend removes any old `state/slack.button-presses.marker.json`, opens the ledger for append (creating it if absent, so a read-only ledger fails here), and only then writes the marker (`v`, `pid`, `process_started_at`, `written_at`, `ledger`). `process_started_at` is `ps -o lstart= -p <pid>` read under `TZ=UTC0 LC_ALL=C` as `%Y-%m-%dT%H:%M:%SZ`; a reader trusts the ledger only while the marker exists and a live pid gives that same `ps` start time. The marker needs the `ps` binary: without it (`StartTimeError`) the start logs an ERROR naming `ps`, writes no marker, and presses are still recorded; any other marker write error is logged as itself, with the same outcome. A failed append, or a failed read of the ledger at a duplicate check (duplicate protection is then off), removes the marker again until the next start; a press refused only for its own payload (no `action_ts`, no channel or message ts) leaves the marker alone. The load decodes line by line, so an undecodable byte, a malformed line or one nested deep enough to raise `RecursionError` costs only that line (counted in one warning per load); a whole-file read error reads as empty, is not cached, and sets `read_failed`. Known window: when a compaction is due and the chat is busy, `Orchestrator.on_message` awaits the compaction's enqueue before journaling the press's turn, so a crash there leaves a ledger line with no turn; readers must treat a ledger line as necessary, never sufficient. Retention: the ledger grows by one line per counted press (about 520 bytes; one deployment recorded 117 presses in 29 days) and holds user ids, display names and button labels, mode 0600 (tightened with `fchmod` on every open, so an older looser file is fixed too). When an append or `ensure()` finds it past `LEDGER_ROTATE_BYTES` (8 MiB, about 16,000 presses), it keeps the newest complete lines that fit in `LEDGER_KEEP_BYTES` (4 MiB, about 8,000 presses; always at least the newest line) in a fresh file and the whole old file becomes `slack.button-presses.jsonl.1`, replacing any earlier backup. Crash safety: the old file is hard-linked to a temporary backup name first, the trimmed copy is written and fsynced under a temporary name, the backup name is moved onto `.1`, and only then does the copy replace the live path, so the live path always names a complete ledger; any failure up to and including that last replace is logged as `cannot rotate`, leaves the live file as it was, and the press stays recorded. The directory fsync after it is outside that: once both renames have landed the rotation is done, so a failed fsync logs `rotated, but the directory fsync failed` and the keys are still re-read from the trimmed file. When `.1` is already a second name of the live file (a crash between the two replaces, or a failed final replace), the replace onto `.1` is a POSIX no-op, so the temporary backup name is unlinked after it rather than left as a hidden full copy. Any `OSError` while removing a stale temporary backup name or creating the hard link (a filesystem without hard links is the expected cause, but a permission error or anything else there counts too) turns rotation off for the rest of the process with one warning, before any copy is written; from then on the size bound does not hold and the ledger grows until a restart, which tries again. Only the live file is read for duplicates, so after a rotation a press older than the kept lines can count again, which needs its menu to be still live (its retire failed) some 8,000 presses later; the rotating process then holds exactly the keys a restart would load. Cost: the first press after a restart loads the whole live file synchronously in the async handler. While rotation works that is at most 8 MiB (`ensure()` at start rotates a larger file first), measured at about 25 ms on an Apple-silicon Mac; with rotation off it is the whole file, however large, and the cost grows with it; a rotation re-reads and rewrites it once, about 20 ms.
- **Image / file input**: frontends save uploads into `<workspace>/inbox/` through `agent.inbox_path`, flat, with a numeric suffix on a name clash (every thread of a conversation shares the inbox). The `[File saved: inbox/<name>]` line names the path relative to the workspace, which is the agent's cwd. Don't try to pipe image bytes through the agent CLI.
- **File output (outbox)**: the agent attaches files by dropping them in its session's outbox, `<workspace>/outbox/<session uuid>/` (`agent.session_outbox`). Per session rather than per workspace because every thread of a conversation shares the workspace and two can run at once; a shared outbox handed one thread's file to the other's reply. The orchestrator creates the directory before the turn, names it in the system prompt and again in a `<cotf-outbox>` line on every turn's prompt (claude never re-reads the system prompt on a healthy resume, so a session from before a move would otherwise deliver into a directory nothing collects), scans it after the run (`agent.collect_outbox`), sets `response.attachments`, lets `send()` upload them, archives to `<workspace>/outbox/.sent/<ts>/` (`agent.archive_outbox`), then removes the empty session directory (`agent.retire_outbox`). This is gated on `agent.ATTACHMENT_PLATFORMS`. To support outbox on a new frontend: add its platform to `ATTACHMENT_PLATFORMS` and have `send()` upload `response.attachments`. Slack uploads via `files_upload_v2` and must record the share `ts` (echo guard, since it posts as the user); Telegram routes images to `send_photo`, else `send_document`.

## Account routing

Account rules use platform identifiers, not display names.
The channel rule wins over the initiating user's rule, then the backend default.
Telegram channel keys identify chats; its user keys identify senders.
Save the selected alias and fallback list per platform, conversation session, and backend before the first spawn.
Resume and later participants keep that alias. A new conversation selects again.
Recovery must retain the original routing context, selected account, and fallback list.
Save a successful replacement account for later replies and resume.
Only confirmed exhausted credits or quota permit fallback within the saved list.

Routing edits affect new conversations. Account definitions apply from the next turn: an edit changes `sandbox_ops.services_fingerprint`, and the next turn builds a fresh broker set with the new routes.
Jobs use backend defaults and have no per-job account override.
See [the schema](../reference/config-yaml.md#accounts) for the operator contract.

## Slack control surface (token-kind split)

`_ingest_event` reserves each `(channel, ts)` before it awaits any lookup.
Concurrent copies return immediately, so reconnects cannot queue the same request twice during a slow history fetch or file download.
The reservation ends in `finally`, including on error or cancellation.
The persistent processed record still controls later deliveries; failed and gated events retain their existing replay behavior.

Bolt catches an exception from any listener, logs it, and keeps the daemon running, so a handler bug fails every message while the heartbeat stays fresh.
`_ingest_event` passes an exception from `_process_event` to `Orchestrator.note_handler_failure` and then re-raises it, so Bolt still writes its own log line for the watchers that match it.
Bolt's global `app.error` hook is not used: it also replaces the middleware error handler and its log line.
`note_handler_failure` counts every failure in the heartbeat and sends at most one alert per 30 minutes. The alert target can be a conversation this daemon serves, and an alert per failure would then feed itself.
`_ingest_event` calls `note_handler_success` when an event finishes, so the heartbeat also shows when the handler last worked.

Slack exposes two control surfaces, chosen by the token kind (`_is_bot_token`, from the `xoxb`/`xoxp` prefix):

- **Text prefixes (`$continue`, `$stop`, `$compact`, `$model`, and an opt-in job trigger)**: plain messages intercepted in `_ingest_event`, so they work under either token kind **and inside threads** — the only control surface Slack allows in threads (custom slash commands are hard-blocked there). `$stop` aborts the in-flight turn for that thread's session via `Orchestrator.abort`. `$compact` calls `Orchestrator.on_compact`, which **queues** the compaction as a `Turn` rather than running it inline: that way it inherits the reaction, the live status ticker, and `$stop`, and on a large thread it needs all three (compaction takes minutes, and silence reads as a dead daemon). Both are matched by exact equality, so `$compact the notes` is a message about notes. `$model` is the exception and **matches on the first word**: its argument is the command, so `$model opus high` is the request and a bare `$model` reports where the conversation stands. An **opt-in** fifth prefix, `slack.job_command` (e.g. `$job`), queues the rest of the message as a background job for the `claude-jobs` worker; it is intercepted after `$stop` and before the `$continue` soft-limit gate, so an enqueue is never blocked by the reply budget and never leaves a pending entry behind. Unset (the default) builds no queue and no intercept — the message is answered as ordinary text — which also keeps an unrelated `jobs.queue_kind` typo from taking down the Slack daemon. `checks.check_slack` validates a set trigger via `_job_command_error`, which rejects three kinds of mistake and says at each rule which one it is: Slack never delivers it, one of our own prefixes eats it, or it fires but not as its author means. Only that last class is a trap rather than a dead trigger, so the distinction is worth preserving if you touch those rules. The gate notice's **Continue button** is the button form of `$continue`. It exists only on that notice. It resumes the thread and re-runs every message the gate dropped, which is more than a bare `$continue` does: the sender does not retype them.
- **Bot token (`xoxb`) only**: the skill picker + a **message shortcut** ("Run a skill") + an **opt-in** `slack.slash_command`, registered by `_register_app_interactions()`. These are app interactions a user token never receives, and a slash command can't run in a thread — so the shortcut (from a message's `...` menu) is the thread-capable way to open the picker. Requires the manifest to declare the shortcut + `commands` scope + interactivity (+ the command, if set); all rides the existing Socket Mode connection (no public URL).

  The slash command is opt-in because Slack does not namespace slash commands: two installed apps declaring the same command means the most recent install wins workspace-wide and the other stops firing with no error. Unset (the default) registers no command and leaves the picker on the shortcut. The view/shortcut callback ids are app-scoped and can't collide, so they always register. `claude-slack --manifest` (`slack_manifest.py`) renders a manifest from `slack_manifest.json` that agrees with the env: per-mode scope blocks, and the `slash_commands` block only when a command was chosen. Its prompt default comes from `suggested_command()` (`/cof-<login name>`) rather than the app name — a prompt default gets accepted without reading it, so it has to be unique by construction, and the app name isn't (two installs keeping the default name would derive the same command). `checks.check_slack` rejects a command missing its leading `/`, which would otherwise register and never match.

The budget is counted where a message becomes a turn, not where its reply posts. `_charge_turn` runs just before `_on_message` on every path that dispatches one — `_ingest_event`, the suggestion tap, the slash command, and the shortcut/picker forwards — and `send` and `_fallback_dm` no longer touch the counter at all. Counting at the reply made the gate read a count that lagged the queue by its own depth: with the limit at one, a message already running and a second queued behind it both saw zero, and the thread ran over budget with the gate never firing. The setting's meaning moves with it, from replies sent to turns admitted, and `slack.reply_soft_limit` keeps its name because renaming it would break configs already deployed. A message the frontend drops spends nothing, since the charge sits on the one path that reaches the agent.

Two things about the reply budget's `$continue` gate are load-bearing. The first is that the thread is not told. The gate marks the gated message with `GATED_EMOJI` and posts the notice as an **ephemeral** message to the sender, so no thread participant is notified. A thread reply would reach every one of them, and the budget belongs to one person. The cost is deliberate and accepted: an ephemeral message does not badge and does not reach somebody who has left the thread, so the sender who walked away learns nothing at all. The lock reaction is the only trace left in the thread, and a reaction notifies nobody. The card follows the newest gated sender: there is one notice per thread, so when a second person trips the gate the notice moves to them and the first is left with no card of their own. Their message is not stranded, because the backlog belongs to the thread and whoever presses Continue runs all of it.

The second is the delay. The notice is posted from a background task after `slack.reply_limit_notice_seconds` rather than inline, so it does not land in the middle of a burst. A notice that arrives between two messages is read on arrival, while the sender is still typing, and they never register that the thread stopped. There is one pending task per thread (`_gate_notices`), cancelled by `$continue`, session eviction, and `stop()`. A notice that posts *after* the thread resumed tells the user to send what they already sent. Each further gated message **restarts** the wait; `REPLY_LIMIT_NOTICE_MAX_HOLD` (30s, timed from the first gated message and carried across reschedules in `_gate_deadlines`) stops a fast talker deferring it forever. That ceiling is a guard on the delay rather than a second knob, so it is a module constant, not a setting. `_drop_gate_task` cancels without clearing the ceiling (the debounce path); `_cancel_gate_notice` clears both (the give-up paths). The task's own cleanup checks it is still the thread's current notice before popping, since a debounce cancels it *after* its replacement is already stored.

The lock is one per thread, and the backlog behind it is a list (`_gated_msgs`, oldest first). A burst is several messages and the card belongs to the thread, so one press has to recover everything the gate dropped. Only the newest gated message wears `GATED_EMOJI`, so a burst still leaves one mark, on the message the notice is about. `GATED_MSG_BACKLOG_MAX` (50) caps the list, because it holds whole events and a thread that keeps typing past the gate would otherwise pin memory without bound; past the cap the oldest is dropped and never runs, which is logged. One entry per message, keyed on `ts`: a gated message returns before the `_processed_ts` bookkeeping, so a re-delivery or a `_catchup` after a reconnect hands it back, and nothing else would stop the button running it twice. `_cancel_gate_notice` pops the list and returns it, and `_clear_gate_lock` takes the reaction off the newest. `stop()` and `_forget_session` drop the entry and leave the reaction, because a Slack call in teardown can hang the loop. A stale lock after a restart is already the accepted shape here: a force-killed daemon leaves `:eyes:` behind the same way, and `_react` absorbs the `already_reacted` it causes.

The button resumes the thread and runs every message the gate dropped, oldest first, so the sender never retypes them. `_gated_msgs` holds those messages as the events themselves, and the tap pops the list, so a tap that follows a typed `$continue` finds nothing to replay and the same message is never run twice. The two resume paths are deliberately different: the button drains the backlog, and a typed `$continue` discards it, because typing the command is somebody asking to carry on rather than asking for what they missed. The events are kept rather than fetched back from Slack, and that is a measured decision rather than a preference. `conversations.history` omits thread replies altogether, and `conversations.replies` returns a thread oldest-first, so a `limit` of one lands on the thread's parent. Both were tried against a live workspace and both handed back the parent, which then replayed as a silent no-op because the parent had been processed long ago. Keeping the events also keeps the files, the forwards and the channel type that the live path saw, and it buys nothing less than the fetch did: this dict is in memory, so a restart empties it and the tap can only resume either way. Each replay goes back through `_ingest_event` with a `$continue ` prefix, on a copy of the event because `_ingest_event` mutates what it is handed. That re-runs the allowlist, the mention gate, the file downloads and the forwards, and the branch that strips the prefix is also the one that resets the budget. Every replay carries the prefix, not only the first, because a backlog longer than the limit would otherwise re-gate its own tail on the way through.

The note goes in a `section` block, not only in the message `text`. Slack stops rendering `text` as soon as `blocks` are present, so a card carrying only the actions block showed a bare button that explained nothing. `text` still carries the note, because that is what a client that cannot render blocks shows and what a screen reader reads.

The button carries the thread it resumes in its own `value` rather than deriving it from the tap, because whether an ephemeral message's `block_actions` payload carries `thread_ts` is not something this code has verified, and deriving it wrong resumes the wrong session. The card is taken back through the interaction's `response_url` with `delete_original`. That is best-effort and logged on failure: the thread is already resumed by the time it runs, and a card that will not go away must not take that back. A trusted bot has no user id, so it has no recipient for an ephemeral. That one path still posts the thread notice, and is the only one that notifies the thread.

A message is acted on only when it's addressed to the bot — a DM the bot is in, or an @mention in a channel — and from an allowed sender. `channel_type` alone decides whether a tag is needed (`TAG_REQUIRED_CHANNEL_TYPES`: `channel`/`group` yes, `im`/`mpim` no), so the forgot-to-tag notice lives inside that branch and cannot fire in a DM. It fires only in a thread that already has a live session, since that's where somebody is talking *to* the bot and the missing tag is a slip; without that check it would answer ordinary channel chatter. Only a tagged message makes a session live: an untagged one returns before `_remember_session`, so it neither creates a session nor moves one away from LRU eviction. After a restart, or once the thread falls past `slack.session_cap`, the first untagged message is passed over in silence until somebody tags again.

Both notices ship **off**, so an install that never opens `config.yaml` behaves exactly as it did before they existed: `reply_limit_notice_seconds` defaults to `0` (the gate notice posts the moment the message is gated, as it always did) and `mention_notice_seconds` defaults to `0`, which returns from `_hint_mention_required` before any state is touched — no task, nothing to clean up. Where the notice is switched on it is **held** for that many seconds rather than posted inline, and for the same reason as the gate notice: the sender is watching the thread for a reply they think is coming, so a notice posted into that wait is read on arrival and forgotten. Two minutes of nothing means they have moved on. Another untagged message **restarts** the wait (still typing means still watching); a **tagged** message from that same person cancels it outright, since somebody who corrected themselves does not need telling. Only their own: a second person tagging does nothing about the first one still having forgotten. The delay is read when the notice is scheduled and carried into the task, so switching the setting off cannot be outlived by a task that wakes minutes later and posts anyway. It is also scoped to **people who have tagged the bot in that thread**. A thread the bot was pulled into still carries other conversations: two people answering each other, or another app posting. Those authors never forgot anything, and an app cannot read a nudge, so an untagged message from anyone else is passed over in silence. Everyone who tagged counts, which is why the tagger set only grows: two people can both be mid-conversation with the bot in one thread and both forget, and the more recent tagger has no better claim to the reminder. Every slip is told, not only the first, and nothing records who was already told. A slip is a burst: each untagged message restarts that person's wait, the notice goes out once they have been quiet for `mention_notice_seconds`, and the next untagged message after it starts a new wait. No tag is needed in between. The once-per-person limit this replaced left the second slip unanswered in a thread the person believed the bot was reading, and in a busy channel that thread stalled. So the delay now does three jobs. It is the only cap on volume: without it, every untagged message would get its own notice. It gives the person room to repost with the tag, which cancels the notice. And it lands the notice when the missing reply starts to matter, not while they are still looking at what they sent. The cost is accepted: somebody who tagged the bot and then keeps talking in the thread without a tag, to a colleague or only to say thanks, gets a notice after each pause. Keep the delay short, because the longer it runs, the likelier the person has left, and an ephemeral message does not reach somebody who left (see below). A pending notice is per person too, since two can be waiting out the delay at once. The notice goes out as an **ephemeral** message, so only that person sees it: this fires on a mistake, and a public correction reads as the bot telling somebody off in front of their colleagues. That choice costs delivery. Slack drops an ephemeral message unless the recipient is active, and clears it when they reload, so the person who forgot *and* left, the case the delay was built for, never gets it. Privacy won, knowingly. Nothing goes into `_our_sent_timestamps` either, because an ephemeral message has no `ts` and Slack never delivers it back as an inbound event. Evicting the session cancels every pending notice belonging to the thread and drops its tagger set.

The notice carries one button that runs what the person forgot to tag. `_untagged_msgs` holds, per thread and person, every untagged message since that person's last tag, as the events themselves, and under the same cap as the gate backlog. It is kept apart from `_mention_notices` because a new untagged message restarts the notice but must not lose the earlier ones. A tagged message from that person discards the backlog, since the tag marks where the forgetting ended. The tap replays each event oldest first through `_ingest_event` with the bot's mention added, so the allowlist, the mention gate, the downloads and the forwards all apply again, and the reply budget is reset before each one. Every replay resets it, not only the first, because each one charges a turn on its way to the agent: a backlog longer than the limit would otherwise re-gate its own tail, running the first message and dropping the rest into the gate backlog with this card already spent. Somebody who has been typing untagged is often at the limit already, so that is the common case rather than the corner. The reset is done in place rather than with the `$continue` prefix the gate button uses, because that branch of `_ingest_event` also empties `_gated_msgs`, and a tap on this card is not a request to discard the tagged messages the gate is still holding. The backlog is keyed by whoever taps, not by a sender in the button value, so a forged payload can only replay the forger's own messages. The tap pops the backlog, so a second tap runs nothing. The backlog is in memory, so after a restart a tap only removes the card. Evicting the session drops every backlog in the thread.

Routing: the slash command (`_handle_slash_command`) — bare opens the picker; anything else forwards `/<skill> args`. A slash command has no `thread_ts`, so it targets the channel/DM root. Turn control (stop / continue) is the `$stop` / `$continue` text prefix instead, since slash commands can't run in threads where the conversation lives. The **message shortcut** (`_handle_run_skill_shortcut`) carries the clicked message's thread, so its picker forward is thread-scoped. Both go through `_enter_command_session(channel, user_id, thread_ts)`.

The picker is a **`static_select`** built at modal-open time (`_open_skill_picker` → `_skill_option_groups`): skills are grouped into Block Kit `option_groups` by plugin namespace (`plugin:skill` → group "plugin"; plain names → "user"), so the whole list is browsable on open. `option_groups` lift the flat 100-option cap (up to 100 groups × 100), which matters since there are >100 skills; `external_select` was rejected because it's search-first (shows nothing until you type) and caps a single response at 100. The option value stays the full `plugin:skill` name so the forward matches. Skills come from `AgentBackend.list_skills()`, which returns `(name, description)` pairs (the description renders as a second line per option). claude reads skill names from the `system/init` stream-json probe and pulls descriptions from each `SKILL.md` front-matter (scanned across the init event's active plugin paths + `$CLAUDE_CONFIG_DIR/skills`, since the init event carries names only); codex scans `$CODEX_HOME/prompts/*.md` (each a `/<name>`, description from the file's front-matter). `agent.cached_skills()` wraps this in a TTL cache (`agent.skills_cache_ttl_seconds`, default 1h; `<= 0` disables it — probe every query) with an in-memory layer plus a JSON file under `DATA_DIR/cache`, so a picker opened before startup warm finishes is still instant instead of paying the ~0.8s cold CLI probe. Startup warm re-probes with `force=True` and overwrites the cache, so **restarting the daemon picks up newly installed/updated skills** (within a run the TTL governs; the cache alone would otherwise mask changes for up to the TTL, even across restarts).

`$stop` calls `Orchestrator.abort(chat_id)`, which cancels the drain task and clears the queue. Because every backend now spawns with `start_new_session=True` and reaps via `agent._kill_process_tree` (SIGKILL to the process group), cancelling a turn kills the agent CLI *and* its tool subprocesses instead of orphaning them.

## The model command

`$model` on Slack, `/model` on Telegram, pins one conversation to another model or effort. The grammar, the validation and every refusal live in `model_command.py`; both frontends call `Orchestrator.on_model`, which returns the text to post, so the two spellings cannot drift. The spelling itself is the frontend's, for the reason `/compact` is: a text prefix on Slack, because its slash commands cannot run in threads, and a bot command on Telegram, because it delivers slash commands in every chat. Note that the Telegram client's command menu is a separate thing this does not provide: it lists only what `setMyCommands` registered, and nothing here calls it, so `/model` and `/stop` are typed rather than picked.

`parse` answers three ways and only one of them writes: a `Report` for a bare command, a `Change` carrying the fields to store, or a `Refusal` carrying the reply. A refusal changes nothing and runs no turn. Two tokens at most, because a model name holds no whitespace in any of the three namespaces: a name, an optional effort level, and the word `default`, which means "whatever `config.yaml` says". A bare `default` is the whole conversation back on config, both fields, and it is answered before any catalogue is read so it can never be refused; as a second word it clears only the field it sits in. Slack matches on the first word rather than by exact equality, unlike `$stop` and `$compact`, because the argument is the command.

The check is against whatever catalogue the conversation's mode answers to, one source per namespace, because a model name means something different in each: `ollama list` in ollama mode, claude's own fetched catalogue (`$CLAUDE_CONFIG_DIR/cache/model-catalog`, then the CLI's default directory) for claude, and codex's `models_cache.json` plus `model.json` for codex. Those files are the only place a per-model fact lives, and it matters: claude's says `claude-haiku-4-5` takes no effort at all, codex's says `gpt-5.5` stops at `xhigh`. The CLI will not tell you either — `claude --model haiku --effort high` runs with no complaint — so a level a model does not have is refused here or nowhere.

A name no catalogue knows is refused, and the refusal names the ones that would work. Two exceptions. A full id (`claude-`, `gpt-`) passes on its shape when no catalogue is readable, because refusing a model released after the catalogue was written is worse than letting the CLI warn about it; the ack says the name was unverified. And a `:cloud` model passes in ollama mode even when `ollama list` omits it, for the reason `preflight.check_ollama_mode` gives.

Pins are per conversation, held by the `Orchestrator` and written to `state/<platform>.models.json`, so a restart does not silently put a conversation back on the daemon's model. The file is read once per process and written on every change. One that cannot be parsed, or an entry that is not a chat id, is logged and dropped rather than raised: the alternative is a hand-edit costing somebody a turn.

`agent.apply_override` is the whole of how a pin takes effect, and it is `dataclasses.replace` on the *resolved* profile. The resolver has already routed each field out of the right block for the mode, so a pin lands where a configured value would and ollama's shared effort key cannot be written by mistake. A pin changes the model a turn runs on and the model a `$compact` summarizes with. It does **not** change the session uuid: resuming one session under a different model carries the conversation over, which is the point of the command. That was measured, not assumed — a single session JSONL holds assistant messages from two different models.

## Compaction

A long thread's cost is dominated by re-establishing the prompt cache, so `Orchestrator` can shrink the conversation via `agent.compact`, in whichever mode the backend runs, pty included (see [backends.md](backends.md) for the `PostCompact` hook that makes pty work). Three ways in, one mechanism: `$compact` queues one on demand, `agent.auto_compact_pct` queues one automatically ahead of an inbound message when the previous turn left the context above that share of the model's window, and `agent.idle_compact` queues one in the quiet period before the prompt cache expires.

The automatic path fires **on the returning message, not during the idle window before it**. Compaction is a full-context pass; a thread nobody comes back to would pay for it and get nothing. Waiting until someone actually speaks costs them that turn's latency and saves every turn after it. The reading it compares against comes from `Response.context_tokens` / `context_window_size`, which only `native` and `pty` supply — see [backends.md](backends.md) for why `ollama` withholds it. `checks.check_backend` warns when the threshold is set under a backend that cannot fire it, rather than leaving a dead setting looking live.

The idle path reverses that choice on purpose, and only inside the cache lifetime. There the same pass reads the context at the cached rate, so a thread nobody returns to costs little, and one that does come back starts short instead of paying for the long context uncached. `Orchestrator.idle_compact_loop` runs beside the heartbeat, and every minute queues a `Turn(compact=True, background=True)` for each chat whose last turn left at least `idle_compact_tokens` and has been quiet for the cache lifetime less `idle_compact_lead_min` (codex 30 minutes; claude an hour when `CLAUDE_CODE_PROMPT_CACHE_TTL=1h` reached the agent, else five, which leaves no window). It goes through the chat's own queue, so a message arriving meanwhile waits behind it under the hourglass instead of racing it, which is what makes it safe for claude: two concurrent resumes of one claude session branch the transcript, and the next turn can forget a reply that was already delivered. A background turn posts nothing, starts no status, skips the config-restart notice, and records a `session_compacted` event instead: `outcome`, `tokens_before` (the whole prompt), `conversation_tokens_after` (claude only, the summarized conversation without the system prompt and tools) and `duration_s`. There is no `tokens_after`, because nothing measures the whole prompt after a compaction. At most two run per daemon. The reading is in memory, so after a restart only the on-return gate covers a chat that went quiet before it. Ollama mode uses `agent.ollama.cache_ttl_min` and is skipped while it is unset: the hosted cache lifetimes say nothing about the model it routes to.

Telegram reaches this through the same `Orchestrator.on_message`, so it compacts automatically too, and gets `/compact` as a real bot command — Telegram delivers slash commands everywhere, so Slack's `$` prefix (a workaround for slash commands being blocked in threads) buys nothing there. The same split covers the other two commands both platforms share: `/model` and `/stop` on Telegram against `$model` and `$stop` on Slack.

Two traps if you touch the threshold. `_due_for_compaction` **consumes** the reading, so a burst of messages queues one compaction rather than one each — the second would buy a full-context pass to be told there was nothing left to do. And the prompt has a floor: the system prompt and tool schemas are tens of thousands of tokens that no compaction touches, so a barely-used session already reads ~7% of a 1M window. A threshold set near that floor compacts constantly and saves nothing.

## Cron is NOT a frontend

`cron.py` used to implement `Frontend`, because firing a scheduled prompt needed an
agent run and the shared `Orchestrator` was the only thing that ran agents with
sessions and workspaces. `jobs/` is that thing now, so the daemon dropped the
protocol entirely: it runs shell and enqueues `Job`s, and never calls `agent.run`.

The lesson generalizes. `Frontend` is for request/response — something asks, the
agent answers, the answer goes back to the asker. If your new thing polls, or
produces work whose reply belongs somewhere other than the caller, it is a
producer: emit `Job`s and let the worker run them. Ask before making it a
`Frontend`.

## Slack catch-up

`SlackFrontend._catchup` runs on every Socket Mode `hello`, the first one after a
start included. It has three inputs:

| Input | Source | Read with |
|---|---|---|
| Failed events | `slack_failed_events.py`, `state/slack.failed_events.json` | Replayed through `_ingest_event`, oldest first |
| Channel positions | `_active_channels`, restored from `state/slack.watermarks.json` | `conversations.history` |
| Thread positions | `_active_threads`, same file, entries with a `thread_ts` | `conversations.replies`, root skipped |

`_on_socket_message` is a Socket Mode client message listener, because Bolt never
dispatches the `hello` frame to `app.event`. It stores `connection_info.app_id` and
runs `_on_hello` as `_hello_task`. The SDK already runs each frame's listeners under
`ensure_future`, so the task is not there to unblock frames. It is there so `stop()`
can cancel a long scan, and its done callback logs a failure that nothing else reads.

**Positions.** History never returns thread replies, so a message with a `thread_ts`
(a root included, since COTF answers a root in a thread) moves its thread's position.
Only a top-level message (no `thread_ts`, or `thread_ts == ts`) moves the channel's
position. If a reply moved the channel, a live reply that lands during catch-up would
push the channel past a top-level message the outage missed. These live-path moves
happen for a message that is processed, for `$stop`, and for a gated message. A gated
message moves its position but stays unprocessed, so the Continue button can still
replay it.

**One scan.**
1. Catch-up builds its targets only from positions inside the 24-hour restore window.
   It drops older positions from memory.
2. One scan ingests at most `slack_watermarks.MAX_CATCHUP_MESSAGES` (500). That is half
   the processed-event ledger, so a scan cannot push out the ids that dedupe it.
3. A channel or thread stops paging once it holds more than the remaining budget.
4. With only `oldest` set, Slack gives the oldest page first for both history and
   replies (checked live; history lists each page newest first). Stopping early
   therefore keeps the oldest messages, and the position never passes an unread one.
5. Catch-up moves the position of the channel or thread it reads past every message
   it reads: one that ran, was skipped, was gated, or raised. The next scan therefore
   continues past the cap instead of re-reading the same skipped messages.
6. Catch-up alone skips a post by this app: an `app_id` or `bot_profile.app_id` equal to
   the `hello` app id, or, under a bot token, `user == _user_id`. The ledger and
   `_our_sent_timestamps` roll over, and the worker's job results never enter this
   process's ledger. Live delivery keeps Bolt's own self-event filter.

**The processed mark is the line between retry and no retry.** The message path marks
`ts` processed just before `self._on_message`, after the turn text is built. The
command paths (`$stop`, `$compact`, `$model`, `$job`, the bot gate) mark first, on
purpose: an unmarked `$stop` was re-read at every reconnect and aborted the next turn.
When `_process_event` raises, `_keep_failed_event` stores the raw event only if `ts` is
not marked: nothing with a side effect ran, so a replay cannot run anything twice. A
marked `ts` is logged and not stored. A stored event is dropped after 24 hours, not after a number
of attempts: the socket reconnects several times in a long outage, each reconnect
replays the store, and a cap would spend the attempts before the fix ships. A raise inside
catch-up is logged and the scan moves on; `_ingest_event` has already stored it.

## Recovery after a stop

`turns.py` is the durable half. A turn is journaled when it is *accepted*, so the
record survives SIGKILL, a `--force` past the supervisor's grace, and a panic --
a shutdown-time write would cover only a clean SIGTERM.

Two phases, and the difference is what a frontend's messages must promise:

| Phase | Meaning | Replayed as |
|---|---|---|
| `QUEUED` | Never handed to an agent | The prompt, verbatim |
| `DISPATCHED` | An agent was started | The prompt, prefixed with `orchestrator.RESUME_TEMPLATE` |

Both resume, silently. The phase decides only what the resumed turn is *told*: a
dispatched one may already have written files, posted messages, or pushed commits,
so its prompt carries a system note saying so and asking it to check the current
state before repeating anything that writes, sends, or publishes. Holding the turn
back instead was the earlier design and it was wrong in practice -- somebody who
asked for work wants it done, not handed back.

The one exception is a turn that has been replayed to its limit
(`turns.MAX_REPLAYS`): running it again is the likeliest reason the daemon keeps
going down, so that one is offered back through `notify_nudge`.

The journal has one reader outside the daemon: the dashboard's preview mode calls
`TurnJournal.pending()` to show the message a running turn is answering. That text
lives nowhere else -- a `running_jobs` heartbeat entry is a status line, carrying the
identifier and the uptime rather than a copy of the message. `pending()` is read-only
by contract: it marks, replays and forgets nothing, so an observer cannot cost a turn
its recovery.

There is deliberately no third "started but has not acted yet" phase -- both
backends build their tool-event relay only when interim progress is on, so it
would need new hooks in both and would change nothing now that both phases
resume.

**Both ends of the pause are meant to be wordless.** The stop marks the message
`INTERRUPTED_EMOJI` and the resume moves it to `RUNNING_EMOJI`. Three states, three
glyphs: reusing the queue's `QUEUED_EMOJI` for a restart would make "waiting its
turn" and "interrupted" the same thing on screen. `notify_start` clears both waiting
marks, because a turn can have been queued and then interrupted, in either order.
Nothing is posted at either end.

On Slack the journaled
route carries `message_ts`, the message that *asked*, alongside the thread that
receives the reply; `restore_route` puts it back into `_pending_msg` so
`notify_start` swaps the hourglass for eyes on the original message and
`notify_complete` clears it when the reply lands. A frontend adding recovery
support should carry whatever its own progress indicator needs in the same way.

`resume_pending` runs between `_start_sandbox` and `frontend.start`: a replayed
turn spawns a jailed agent that needs the broker, the proxy and the shims, and
queueing before the listener starts is what stops a live message from overtaking
work that was already waiting. The journal is emptied before anything is replayed,
and each replay carries a counter, so a turn that kills the daemon parks instead
of being replayed at every start.

A turn stopped on purpose (`$stop`, `abort`) has its record dropped, or the stop
would come back after the next restart.

The agent can neither read nor write this file. Both sandbox profiles deny
`state/` in both directions, `tests/test_sandbox_parity.py` carries the contract,
and `sandbox._probe_write` proves the write deny at startup. That is not merely
privacy: a journal entry is replayed as a user message, so a writable journal is
a prompt the agent could schedule for itself past any approval gate.

### Operator recovery of a parked Slack turn

A parked turn (stale, or replayed to its limit) is never run again on its own.
`recover.py` lets the operator run one, through the live Slack daemon only:

1. `cotf recover preview TURN_ID` writes a request into `state/slack-recovery/`.
   The daemon (`recover.serve`) re-reads the source thread and refuses anything
   it cannot match exactly: a changed or edited source, later activity other than
   this daemon's own nudge notice, a silent or denied sender, a busy chat, a
   changed session. An eligible turn gets a fingerprint.
2. `cotf recover run TURN_ID --confirm FINGERPRINT` repeats every check, writes a
   claim file for the source message (never recycled), records the turn as
   `DISPATCHED` with `replays = MAX_REPLAYS`, and hands it to `_replay_chat`. A
   second interruption parks it again.

Only the Slack read is under a timeout. The claim, the journal write and the
enqueue run to completion, so a recorded turn is always queued.

The mailbox sits under `state/`, so a jailed agent can reach it no more than it
can reach the journal. The fingerprint comes back through the same mailbox, so it
proves nothing about who asked. With `sandbox.mode` `off` or `env`, nothing keeps
an agent from driving the whole exchange, exactly as nothing keeps it from writing
the journal. The note a replayed turn carries ("a replay is historical") is a
prompt instruction to the agent; it gates no approval.
