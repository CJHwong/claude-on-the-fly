"""Codex CLI backend."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from rich.text import Text

from claude_on_the_fly import (
    agent,
    codex_auth,
    codex_state,
    permissions,
    pricing,
    quota,
    sandbox,
    tmux,
    transcript,
    verified_reply,
)
from claude_on_the_fly.agent import (
    COMPACT_TIMEOUT,
    DEFAULT_TIMEOUT,
    NUDGE_PROMPT,
    Compaction,
    OllamaLauncher,
    Response,
    build_system_prompt,
    strip_suggestions_blocks,
)

logger = logging.getLogger(__name__)

# Passed via `-c` for one compaction run only, never written to the user's
# config.toml. Any value comfortably under a real thread's context makes codex's
# pre-turn `run_auto_compact` check fire; the exact number doesn't matter, so
# this is small enough to always trip and non-zero to stay a plausible limit.
COMPACT_TOKEN_LIMIT = 2000
# Codex compaction is checked *before* a turn, so it needs one to hang off — it
# cannot be a standalone operation the way claude's `/compact` is. `compact`
# stops codex before the model reads this, so it is only a backstop: if it does
# reach the model, it asks for nothing. An earlier "Reply with the single word:
# compacted" did reach one, and the model took it as the task — it replied
# "compacted" to the user's next question, and one model made tool calls that
# compacted the thread again in a loop.
COMPACT_TRIGGER_PROMPT = "Automatic context checkpoint. No action is needed."
# How often `compact` reads the rollout for the compacted history. The trigger's
# user message follows the `turn_context` record by about 0.3s, and the model
# request follows that, so a slow poll lets the model start.
COMPACT_POLL_S = 0.1

# How long to let codex exit on its own after it has gone quiet on a finished
# turn, before killing it.
#
# codex can deadlock in its own teardown: it drops its tokio runtime with no
# `shutdown_timeout`, so one stuck `spawn_blocking` task — which `abort()`
# cannot cancel — parks the process forever with its reply already written to
# stdout. Waiting for EOF is no escape, because a surviving
# `codex-code-mode-host` child inherits stdout and holds the pipe open for as
# long as it lives; observed hangs lasted days.
#
# `turn.completed` is codex saying the turn produced everything it is going to.
# After that, continued silence is teardown rather than work, so kill it and let
# the caller deliver the reply already in hand.
POST_TURN_EXIT_GRACE = 30.0

# has-session also returns false when its control call times out. Give a
# finishing turn a bounded chance to persist its completion before failing it.
PANE_MISSING_GRACE_S = 5.0

CAPACITY_RETRY_DELAYS = (10, 30, 60)
CAPACITY_RESUME_PROMPT = (
    "Continue the interrupted request from the recorded tool results. "
    "The model service was at capacity. Check the current state before any "
    "action. Do not repeat completed actions."
)


class _CapacityError(agent.AgentTurnError):
    """Keep the failed turn so a retry can preserve its work."""

    def __init__(self, result: dict) -> None:
        super().__init__(
            "Codex selected model is at capacity",
            "The selected model is at capacity, so this request stopped "
            "without a final answer. Try again shortly, or ask me to use "
            "a different model.",
        )
        self.result = result


async def _kill_once_quiet_after_turn(
    proc: asyncio.subprocess.Process, follower: _RolloutFollower
) -> None:
    """Kill `proc` once it has been silent for the grace period post-turn.

    "Silent" is measured on the rollout rather than on stdout: without `--json`
    stdout carries only the closing reply, so a codex wedged after finishing
    would look silent from the moment it started.
    """
    await follower.turn_completed.wait()
    while True:
        idle = time.monotonic() - follower.last_output_at
        if idle >= POST_TURN_EXIT_GRACE:
            break
        # Re-armed by any further output, so a second turn in one exec
        # (auto-compaction) is never cut short.
        await asyncio.sleep(POST_TURN_EXIT_GRACE - idle)
    logger.warning(
        "codex exec: silent for %ss after task_complete and still running; "
        "killing it so the finished reply can be delivered",
        POST_TURN_EXIT_GRACE,
    )
    await agent._kill_process_tree(proc)


# `model_reasoning_effort` choices, from codex's config reference. Whichever key
# the resolver read it from is validated against this before it reaches codex,
# because the shared `agent.ollama.effort` is also claude's, and claude's
# accepted set differs: no `minimal`.
#
# `max` is codex's too, not claude-only, and `ultra` sits above it. Codex's own
# model catalog is the source: `supported_reasoning_levels` reads
# [low, medium, high, xhigh, max] for gpt-5.6-luna and gpt-reserve, and adds
# `ultra` for gpt-5.6-sol and gpt-5.6-terra. Omitting them here made
# `effort: max` a silently dropped setting -- warned, replaced with no `-c`,
# leaving the turn on whatever ~/.codex/config.toml said.
#
# Levels are per-model in that catalog (gpt-5.5 stops at xhigh), so this one
# flat set is a lower bound on correctness: it can still accept a level the
# chosen model lacks, and codex rejects that itself.
_CODEX_EFFORT_LEVELS = frozenset(
    {"minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
)


def _merge_codex_results(first: dict, second: dict) -> dict:
    """Combine an initial result with a nudge retry: body from retry, usage
    and tool_counts summed, thread_id preserved.
    """
    return {
        "thread_id": first.get("thread_id") or second.get("thread_id"),
        "body": second.get("body") or "",
        "verified_reply": second.get("verified_reply"),
        "usage": agent._sum_counts(first.get("usage"), second.get("usage")),
        "error": None,
        "tool_counts": agent._sum_counts(
            first.get("tool_counts"), second.get("tool_counts")
        ),
    }


_CODEX_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def _usage_from_events(events: list[dict]) -> dict:
    """Sum a run of per-call usage records into one turn's counts."""
    return {
        field: sum(int(event.get(field, 0) or 0) for event in events)
        for field in _CODEX_USAGE_FIELDS
    }


def _billable_usage(usage: dict) -> tuple[int, int, int, int]:
    """Return non-overlapping ``(input, output, cache_read, cache_write)``."""
    input_tokens = usage.get("input_tokens", 0)
    cache_read = usage.get("cached_input_tokens", 0)
    cache_write = usage.get("cache_write_input_tokens", 0)
    output_tokens = usage.get("output_tokens", 0)
    reasoning_tokens = usage.get("reasoning_output_tokens", 0)
    return (
        max(input_tokens - cache_read - cache_write, 0),
        output_tokens + reasoning_tokens,
        cache_read,
        cache_write,
    )


# --- rollout reading -------------------------------------------------------
#
# The rollout, not stdout, is this backend's machine data. `codex exec --json`
# would put the same events on stdout, but a `--json` run renders JSONL into the
# terminal, and the terminal is what the tmux pane mirrors — so the flag buys a
# parser and costs the live view. Reading the rollout instead serves both arms
# from one source, which is also the only way the hosted and unhosted arms can be
# guaranteed to report a turn identically.
#
# The rollout names items in PascalCase where the `--json` stream used
# snake_case, so this is a second vocabulary rather than the same one. Both sets
# are observed, not guessed: this one comes from every item type present across
# 400 local rollouts (Reasoning, CommandExecution, AgentMessage,
# CollabAgentToolCall, UserMessage, FileChange, Extension, ImageView,
# ContextCompaction). An unknown type counts as a tool, which is the safe
# direction — a new tool shows up in the footer rather than vanishing from it.
_NON_TOOL_ROLLOUT_ITEMS = frozenset(
    {"AgentMessage", "ContextCompaction", "Reasoning", "UserMessage"}
)

# The `response_item` shapes that are a tool call. These are the model's own
# conversation history, which codex has to persist to resume a thread, so a call
# cannot go missing from here. The item stream above is a UI notification and is
# best-effort: it dropped at least one record on 393 of the 602 September
# rollouts on the host that runs these turns, and every record on 2 of them.
#
# `local_shell_call` is the pre-0.149 spelling and carries no `name`, so the
# record type is the fallback label.
_RESPONSE_TOOL_TYPES = frozenset(
    {"custom_tool_call", "function_call", "local_shell_call"}
)

# `phase` on an AgentMessage says what the message was for: codex marks its
# closing reply `final_answer` and everything it says along the way
# `commentary`. The stream had no such field, which is why the old relay had to
# infer narration by waiting for a tool call to prove it. Reading the phase is
# the same judgement made by the producer instead of reconstructed here.
_PHASE_FINAL = "final_answer"

# How often a running turn's rollout is re-read. Progress is the only thing
# waiting on it, and a chat frontend coalesces what it forwards anyway
# (`interim.py`), so a faster poll would buy nothing a reader could see and
# would stat the file for the whole length of a turn.
ROLLOUT_POLL_S = 1.0

# What codex takes as "read the prompt from stdin", per `codex exec --help`.
_STDIN_PROMPT = "-"

# Keep a small diagnostic from a failed pane. TUI frames can be one enormous
# line of ANSI controls, so a row limit alone does not bound the exception.
_PANE_ERROR_ROWS = 40
_PANE_ERROR_BYTES = 8192
_PANE_ERROR_CHARS = 2000

# How often the hosted arm asks whether the turn is done. The answer comes from
# the rollout follower, which polls once a second itself, so anything finer only
# adds `tmux has-session` calls.
_PANE_POLL_S = 0.5


def _rollout_content_text(content: Any) -> str:
    """The text of a rollout `content` list, which holds typed parts.

    Codex writes `[{"type": "Text", "text": ...}]` on an item and
    `[{"type": "output_text", "text": ...}]` on a response_item. Both are read
    because both name the same thing, and a part with no text is skipped rather
    than rendered as "None".
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [
        part.get("text") or ""
        for part in content
        if isinstance(part, dict) and part.get("text")
    ]
    return "".join(parts)


def _count_tool_calls(
    items: list[tuple[str, str]], calls: list[tuple[str, str]]
) -> dict[str, int]:
    """Fold both of a rollout's tool-call streams into one count per tool.

    `items` is `(item type, item id)` per tool-typed `item_completed`, `calls` is
    `(call_id, label)` per `response_item` tool call. The same call appears in
    both, so neither stream can be added to the other, and neither can be read
    alone: the item stream drops records, and the unified `exec` tool starts more
    than one command per call, so items outnumbered calls on 113 of the 602
    September rollouts measured. Reading either one alone undercounts.

    Two id namespaces meet here. An orchestration item carries the model's own
    `call_id` as its id, and every one of those on that host (418 of 418) matched
    a `response_item` call_id, so that pair joins exactly. Anything the local
    executor ran carries an id it minted itself (`exec-<uuid4>`), which is never
    a call_id, so those cannot be joined at all.

    What is left after the exact join is a count of the same calls from two
    lossy angles, so the larger of the two readings is taken. That cannot
    double-count a call both streams reported, and it cannot report zero while
    either stream holds a record.

    An item names its own count, because an item type (`CommandExecution`) is
    what this footer has always shown. A call only names the shortfall the item
    stream left, and it names it with the tool the model asked for (`exec`) --
    the item that would have named it better is exactly what went missing.
    """
    call_ids = {call_id for call_id, _ in calls if call_id}
    item_ids = {item_id for _, item_id in items if item_id}
    counts: dict[str, int] = {}
    unjoined_items = 0
    for item_type, item_id in items:
        counts[item_type] = counts.get(item_type, 0) + 1
        if item_id not in call_ids:
            unjoined_items += 1
    unjoined_calls = [label for call_id, label in calls if call_id not in item_ids]
    shortfall = max(len(unjoined_calls) - unjoined_items, 0)
    for label in unjoined_calls[:shortfall]:
        counts[label] = counts.get(label, 0) + 1
    return counts


def parse_codex_rollout(records: Iterable[dict]) -> dict:
    """One turn's rollout records folded into the same dict `run` consumes.

    The keys match what the `--json` stream parser produced, so nothing
    downstream had to learn a second shape: `thread_id`, `body`,
    `last_assistant_text`, `usage`, `completed`, `tool_counts`, `error`.

    `completed` comes from `task_complete`, which codex writes after the final
    message — the same in-band proof the stream's `turn.completed` gave, and what
    the nudge retry keys on. A failed `task_complete` also carries `error`; it
    must win over an empty body so a rejected model call is never nudged.
    `turn_aborted` is the other terminal failure record.

    `usage` is a fallback here rather than the source of truth: `run` diffs the
    rollout's cumulative `total_token_usage` across the call, which is what makes
    a resumed thread's numbers per-turn instead of running totals.
    """
    records = list(records)
    thread_id: str | None = None
    body = ""
    last_assistant_text = ""
    usage: dict = {}
    error: str | None = None
    error_code: str | None = None
    completed = False
    tool_items: list[tuple[str, str]] = []
    tool_calls: list[tuple[str, str]] = []
    for record in records:
        kind = record.get("type")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "session_meta":
            thread_id = payload.get("session_id") or thread_id
            continue
        if kind == "response_item":
            item_type = payload.get("type")
            if item_type == "message" and payload.get("role") == "assistant":
                text = _rollout_content_text(payload.get("content"))
                # A lone <suggestions> block is the protocol token the prompt
                # asked for, not something the agent said. Keeping the last real
                # text is what lets a block-only reply fall back to it.
                if strip_suggestions_blocks(text).strip():
                    last_assistant_text = text
            elif item_type in _RESPONSE_TOOL_TYPES:
                tool_calls.append(
                    (payload.get("call_id") or "", payload.get("name") or item_type)
                )
            continue
        if kind != "event_msg":
            continue
        sub = payload.get("type")
        if sub == "item_completed":
            item = payload.get("item") or {}
            item_type = item.get("type")
            if item_type and item_type not in _NON_TOOL_ROLLOUT_ITEMS:
                tool_items.append((item_type, item.get("id") or ""))
        elif sub == "token_count":
            usage = (payload.get("info") or {}).get("last_token_usage") or usage
        elif sub == "task_complete":
            completed = True
            body = payload.get("last_agent_message") or body
            failure = payload.get("error")
            if failure is not None:
                if isinstance(failure, dict):
                    error_code = failure.get("codex_error_info")
                detail = (
                    failure.get("message") if isinstance(failure, dict) else failure
                )
                error = str(detail) if detail else "codex turn failed"
        elif sub == "turn_aborted":
            error = payload.get("reason") or "codex turn aborted"
    return {
        **_quota_evidence(records),
        "thread_id": thread_id,
        "body": body,
        "last_assistant_text": last_assistant_text,
        "usage": usage,
        "error": error,
        "error_code": error_code,
        "completed": completed,
        "tool_counts": _count_tool_calls(tool_items, tool_calls),
    }


def _quota_evidence(records: list[dict]) -> dict:
    """Require durable tool outputs before another account can resume work."""
    calls: set[str] = set()
    results: set[str] = set()
    item_ids: set[str] = set()
    started = False
    exhausted = False
    for record in records:
        payload = record.get("payload") or {}
        kind = payload.get("type")
        if record.get("type") == "response_item":
            if kind in _RESPONSE_TOOL_TYPES:
                started = True
                calls.add(payload.get("call_id") or "")
            elif kind in {"function_call_output", "custom_tool_call_output"}:
                results.add(payload.get("call_id") or "")
        if record.get("type") != "event_msg":
            continue
        if kind in {"item_started", "item_completed"}:
            item_kind = (payload.get("item") or {}).get("type")
            if item_kind and item_kind not in _NON_TOOL_ROLLOUT_ITEMS:
                started = True
                item_ids.add((payload.get("item") or {}).get("id") or "")
        if kind == "task_complete":
            exhausted = quota.provider_exhausted(payload.get("error"))
        elif kind == "error":
            exhausted = exhausted or quota.provider_exhausted(payload)
    return {
        "account_exhausted": exhausted,
        "tools_started": started,
        "resume_ready": (
            bool(calls)
            and "" not in (calls | item_ids)
            and (calls | item_ids) <= results
        ),
    }


def read_rollout(path: Path, offset: int) -> tuple[list[dict], int]:
    """Records appended to `path` after `offset`, and where reading stopped.

    Byte offsets rather than a line count because the rollout is append-only
    across `codex exec resume`: a resumed thread's file already holds every
    previous turn, and parsing from the top would fold an old turn's tool counts
    and final message into this one.

    A trailing partial line is left unread — the offset stops before it — so a
    follower polling a file codex is still writing never sees half a record.
    """
    records: list[dict] = []
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read()
    except OSError:
        return records, offset
    consumed = 0
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        consumed += len(raw)
        line = raw.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            logger.warning("codex: skipping malformed rollout line: %s", line[:120])
    return records, offset + consumed


def rollout_size(path: Path | None) -> int:
    """`path`'s current size, or 0 when it does not exist yet.

    0 is right for the missing case rather than an error: a fresh thread has no
    rollout until codex creates one, and everything in it then belongs to the
    turn being started.
    """
    if path is None:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


class _RolloutFollower:
    """Watch one turn's rollout while it runs.

    Two jobs the run itself cannot do: forward the agent's commentary to the
    conversation as it happens, and notice that the turn is finished. Both used
    to come from the `--json` stream. They come from the rollout now, so the
    hosted and unhosted arms behave identically and neither has to read a
    terminal it may not own.

    Locating the file is the awkward part of a first turn: codex names a rollout
    after a thread id it has not told anyone yet, so a new thread is found by the
    cwd in its `session_meta`, and only once codex has written it. Polling is
    therefore for the file as well as for its contents.
    """

    def __init__(
        self,
        workspace: Path,
        thread_id: str | None,
        emit: Callable[[str], None] | None,
        known_rollouts: frozenset[Path] = frozenset(),
        on_resolved: Callable[[], None] | None = None,
    ) -> None:
        self._workspace = workspace
        self._thread_id = thread_id
        self._emit = emit
        # Fired once, the moment this turn owns a rollout path. Discovery is the
        # only part of a first turn that cannot run beside another one, so the
        # caller uses this to stop serialising and let the next turn start.
        self._on_resolved = on_resolved
        # A first turn finds its rollout by cwd, and the cwd is shared with every
        # other thread of the conversation. The rollouts that existed before this
        # turn spawned are theirs, whatever their mtime says.
        self._known_rollouts = known_rollouts
        self._path = transcript._find_codex_rollout(thread_id) if thread_id else None
        # Everything already in a resumed thread's file belongs to earlier turns.
        # Starting at its current size is what keeps their tool counts and their
        # final messages out of this turn's result.
        self._offset = rollout_size(self._path)
        self.records: list[dict] = []
        self.turn_completed = asyncio.Event()
        self.last_output_at = time.monotonic()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._follow())

    async def aclose(self) -> None:
        """Stop polling, then read whatever landed after the last poll.

        The final read is not optional: codex writes `task_complete` and exits,
        so the last records routinely arrive between two polls, and they are the
        ones carrying the reply.
        """
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._drain()

    def _resolve(self) -> None:
        if self._path is not None:
            return
        found = (
            transcript._find_codex_rollout(self._thread_id)
            if self._thread_id
            # The matcher resolves both sides, so either form works here. It
            # did not always: codex writes back the `-C` argument verbatim, so
            # comparing one resolved name against one unresolved one matched
            # nothing and the turn returned "No response" with the work already
            # done and billed.
            else transcript._find_codex_rollout_by_cwd(
                str(self._workspace), exclude=self._known_rollouts
            )
        )
        if found is not None:
            self._path = found
            # Only a thread with no id starts at the top. A resumed one already
            # holds every earlier turn, so reading from 0 folds their tool counts
            # and their last reply into this turn -- and fires turn_completed on
            # a task_complete that happened before this turn began. Starting at
            # the current size can miss a few of this turn's opening records; it
            # cannot invent a finished turn.
            self._offset = 0 if not self._thread_id else rollout_size(found)
            if self._on_resolved is not None:
                self._on_resolved()

    def _drain(self) -> None:
        """Read new records once, feeding progress and completion. Never raises."""
        self._resolve()
        if self._path is None:
            return
        try:
            records, self._offset = read_rollout(self._path, self._offset)
        except Exception:
            logger.exception("codex: could not read the rollout")
            return
        if not records:
            return
        self.last_output_at = time.monotonic()
        self.records.extend(records)
        for record in records:
            self._observe(record)

    def _observe(self, record: dict) -> None:
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        if payload.get("type") == "task_complete":
            self.turn_completed.set()
            return
        if payload.get("type") != "item_completed":
            return
        item = payload.get("item") or {}
        if item.get("type") != "AgentMessage":
            return
        # The closing reply is delivered as the turn's answer, so forwarding it
        # here too would post it twice. Commentary is the part nobody would
        # otherwise see until the turn ended.
        if item.get("phase") == _PHASE_FINAL:
            return
        text = _rollout_content_text(item.get("content")).strip()
        if not text or self._emit is None:
            return
        try:
            self._emit(text)
        except Exception:
            # Progress is best effort. A broken frontend must not abort the turn.
            logger.exception("codex: progress relay failed")

    async def _follow(self) -> None:
        while True:
            self._drain()
            await asyncio.sleep(ROLLOUT_POLL_S)


def _ensure_workspace_trusted(workspace: Path, codex_home: Path) -> None:
    """Record the workspace as trusted in `codex_home`, so the TUI does not park.

    The interactive binary asks "do you trust the contents of this directory?"
    before it will do anything, and nobody is there to answer: the turn would
    spend its whole timeout on a keystroke that never comes. `codex exec` never
    asks, which is why this is only needed by the hosted arm.

    The key is the **resolved** path. Codex records the directory it actually
    resolved, so on macOS a workspace under `/tmp` is stored as `/private/tmp/...`
    and a stanza written under the unresolved name matches nothing — measured,
    the dialog still appeared.

    Append-only and idempotent: this is codex's own config file, and when session
    scoping is off it is the operator's. Adding a stanza for a directory cotf
    created is the same thing codex would write had somebody answered the dialog.
    """
    real = os.path.realpath(workspace)
    stanza = f'[projects."{real}"]'
    config = codex_home / "config.toml"
    try:
        current = config.read_text()
    except OSError:
        current = ""
    if stanza in current:
        return
    separator = "" if current.endswith("\n") or not current else "\n"
    try:
        with config.open("a") as handle:
            handle.write(f'{separator}\n{stanza}\ntrust_level = "trusted"\n')
    except OSError as exc:
        # Best effort, like every other pane concern: an unwritable CODEX_HOME
        # costs the interactive UI (the turn parks on the trust dialog and the
        # timeout ends it), and raising here would cost the turn outright even
        # where the plain arm would have run it.
        logger.warning(
            "codex: could not record workspace trust in %s (%s)", config, exc
        )
        return
    logger.debug("codex: trusted %s for the interactive pane", real)


# Narration includes tool output and can grow throughout a long report run.
# The rollout is the durable record; retain only enough diagnostics for errors.
_DIAGNOSTIC_TAIL_BYTES = 64 * 1024


async def _read_diagnostic_tail(stream: asyncio.StreamReader) -> bytes:
    tail = bytearray()
    while chunk := await stream.read(64 * 1024):
        tail.extend(chunk)
        del tail[:-_DIAGNOSTIC_TAIL_BYTES]
    return bytes(tail)


async def _communicate_plain(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    """Cap the final reply while draining narration with bounded memory."""
    stdout_stream = getattr(proc, "stdout", None)
    stderr_stream = getattr(proc, "stderr", None)
    if not isinstance(stdout_stream, asyncio.StreamReader) or not isinstance(
        stderr_stream, asyncio.StreamReader
    ):
        # Embedders and lightweight test processes may only offer communicate.
        stdout, stderr = await proc.communicate()
        stderr = stderr[-_DIAGNOSTIC_TAIL_BYTES:]
    else:
        stdout_task = asyncio.create_task(agent._read_to_eof_capped(stdout_stream))
        stderr_task = asyncio.create_task(_read_diagnostic_tail(stderr_stream))
        try:
            # Both readers run concurrently: narration must never fill its pipe
            # while we await the final reply. Check its cap before awaiting EOF
            # on stderr, which may still be held by a descendant.
            stdout = await stdout_task
            if len(stdout) > agent.MAX_AGENT_OUTPUT_BYTES:
                await agent._kill_process_tree(proc)
                raise agent.AgentOutputLimitError(
                    f"agent stdout exceeded {agent.MAX_AGENT_OUTPUT_BYTES} bytes"
                )
            stderr = await stderr_task
        finally:
            stdout_task.cancel()
            stderr_task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
    if len(stdout) > agent.MAX_AGENT_OUTPUT_BYTES:
        await agent._kill_process_tree(proc)
        raise agent.AgentOutputLimitError(
            f"agent stdout exceeded {agent.MAX_AGENT_OUTPUT_BYTES} bytes"
        )
    return stdout, stderr


async def _wait_for_exit(
    proc: asyncio.subprocess.Process, follower: _RolloutFollower
) -> tuple[bytes, bytes]:
    """Collect codex's output, without being held hostage by a codex that won't exit."""
    watchdog = asyncio.create_task(_kill_once_quiet_after_turn(proc, follower))
    try:
        return await _communicate_plain(proc)
    finally:
        watchdog.cancel()


async def _run_codex_plain(
    wrapped: list[str],
    workspace: Path,
    env: dict[str, str],
    follower: _RolloutFollower,
    timeout: float | None,
) -> tuple[int, str]:
    """Run codex as a direct child. Returns `(returncode, stderr text)`.

    The arm taken when tmux is absent, or when the daemon did not host this run.
    Without `--json`, codex writes its closing reply to stdout and its narration
    to stderr — neither is parsed, because the rollout is the machine data. The
    stderr text is kept only to explain a failing exit.
    """
    proc = await asyncio.create_subprocess_exec(
        *wrapped,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        # DEVNULL, not inherited. `codex exec` appends piped stdin to the prompt
        # as a `<stdin>` block, so a spawn that inherits an open pipe prints
        # "Reading additional input from stdin..." and blocks there until the
        # turn's whole timeout expires (measured, codex 0.151.0; the same is true
        # with `--json`). A supervised daemon is safe because `supervisor.spawn`
        # passes DEVNULL, which is exactly why this never bit in production and
        # bit immediately anywhere else. The prompt is in argv; codex has no
        # business reading this process's stdin.
        stdin=asyncio.subprocess.DEVNULL,
        cwd=workspace,
        start_new_session=True,
        env=env,
    )
    agent.track_agent_process(proc, wrapped)
    try:
        if timeout is not None:
            _, stderr_bytes = await asyncio.wait_for(
                _wait_for_exit(proc, follower), timeout=timeout
            )
        else:
            _, stderr_bytes = await _wait_for_exit(proc, follower)
    except TimeoutError:
        logger.warning("codex exec: timed out after %ss", timeout)
        raise RuntimeError(f"Codex CLI timed out after {timeout}s") from None
    finally:
        await agent._kill_process_tree(proc)
    return (
        proc.returncode if proc.returncode is not None else -1,
        stderr_bytes.decode(errors="replace").strip(),
    )


def _pane_env_file(env: dict[str, str], path: Path) -> Path | None:
    """Write the curated env for a pane to sourceable 0600 file. None on failure.

    A pane on a tmux server that was already running does not see the client's
    environment at all (measured on tmux 3.7c), and cotf's panes now share one
    server, so `env=` on the `new-session` client reaches the pane only for
    whichever turn happened to start the server. The obvious fix, `-e KEY=VALUE`
    per pair, is not available here: it would put `COTF_CMD_TOKEN` into a command
    line any local `ps` can read, and that token reaches credentialed CLIs
    *outside* the jail.

    So the pane sources a file instead, which is what `claude-pty` has always
    done. 0600, daemon-owned, and named per turn (`tmux.turn_file`) rather than in
    the agent-writable workspace. The agent can read its own file, which is no new
    exposure -- it is the agent's own environment, and it is about to have it.
    Another turn reading it would be, which is why the name carries the session.

    Only the keys cotf actually set are written. Forwarding all of `os.environ`
    would be hundreds of pairs, and the ones that matter are exactly the ones
    that differ from what the daemon inherited.

    The turn-scoped keys (proxy, command broker, approvals) are the exception:
    each is exported or unset whatever the daemon holds, because the shared
    server's global environment came from whichever process started it. On
    2026-12-18 that was a daemon holding a dead proxy, and every pane got it.
    """
    scoped = sandbox.turn_scoped_keys()
    curated = {
        key: value
        for key, value in env.items()
        if (key in scoped or os.environ.get(key) != value) and "\0" not in key
    }
    unset = sorted(scoped - env.keys())
    try:
        # O_NOFOLLOW + fchmod inside write_turn_file: a pre-planted symlink
        # at the predictable pane name must not redirect the token, and a
        # pre-existing loose-mode file is tightened before bytes land.
        tmux.write_turn_file(
            path,
            "".join(f"unset {key}\n" for key in unset)
            + "".join(
                f"export {key}={shlex.quote(value)}\n"
                for key, value in sorted(curated.items())
            ),
        )
    except OSError as exc:
        logger.warning(
            "codex exec: could not stage the pane env (%s); the pane runs with "
            "whatever the tmux server inherited",
            exc,
        )
        return None
    return path


def _write_pane_script(body: str, path: Path) -> Path:
    """Stage the pane's shell script at `path`, 0600. Raises OSError.

    The script is a file rather than `bash -c <string>` because a tmux client
    packs its whole argv into one imsg, and tmux refuses anything over 16KB with
    `command too long`. The turn's prompt rides in that argv (`exec codex ...
    <prompt>`), so a long enough prompt used to kill the turn -- measured on tmux
    3.7c, 16300 bytes went through and 16400 did not, and a first codex turn
    carries the system prompt and the claude handoff before the user types a
    word. Off the command line the length stops mattering.

    0600 and daemon-owned for the same reason the env file is: it carries this
    turn's prompt, and the pane it belongs to is the only reader.
    """
    return tmux.write_turn_file(path, body + "\n")


# Names of the tmux server a daemon was started under. Dropped from every spawn
# env: they would aim claude-pty at the operator's server, and nothing cotf runs
# needs them (see `tmux.argv_prefix`).
_INHERITED_TMUX = frozenset({"TMUX", "TMUX_PANE"})

# One lock per workspace directory, held across a first turn's rollout discovery.
#
# A first turn has no thread id until codex has written its rollout, so the
# follower finds the file by cwd, and the cwd is shared by every thread of the
# conversation. Two first turns in one directory at once would race to claim the
# same new rollout: the loser delivers the winner's reply and records the winner's
# thread id as its own. A resumed turn takes no lock, because it already holds the
# thread id and reads its own file by name.
_first_turn_locks: dict[str, asyncio.Lock] = {}


class _FirstTurnGate:
    """Serialise a first turn until it owns a rollout, then step aside.

    The race above lasts from the spawn to the moment codex writes the file.
    That is about a second. The turn behind it is the whole reply, which is
    minutes. So this releases on `release()` -- the follower calls it the moment
    it binds a path -- and again on exit, for a turn that never got that far.

    Holding it for the whole turn instead is one line shorter and was what cotf
    did. It cost real concurrency: three new threads in one Slack DM ran back to
    back, 41m40s then 1m37s then the rest, and the two behind the first waited
    36 and 32 minutes for a file that already existed one second in.

    Releasing on exit as well is what removes the need for a discovery timeout.
    A codex that dies without ever writing a rollout still ends its turn, and
    the exit path frees the next one.
    """

    def __init__(self, lock: asyncio.Lock) -> None:
        self._lock = lock
        self._held = False

    async def __aenter__(self) -> _FirstTurnGate:
        await self._lock.acquire()
        self._held = True
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.release()

    def release(self) -> None:
        """Let the next first turn in. Safe to call twice, and from the follower.

        The `_held` flag is not decoration: `asyncio.Lock` has no notion of an
        owner, so a second release would free whichever turn acquired it next.
        """
        if not self._held:
            return
        self._held = False
        self._lock.release()


class _ResumedTurnGate:
    """The no-op gate a resumed turn gets. It races with nobody."""

    async def __aenter__(self) -> _ResumedTurnGate:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    def release(self) -> None:
        return None


def _first_turn_guard(
    workspace: Path, thread_id: str | None
) -> _FirstTurnGate | _ResumedTurnGate:
    if thread_id:
        return _ResumedTurnGate()
    key = os.path.realpath(workspace)
    lock = _first_turn_locks.get(key)
    if lock is None:
        lock = _first_turn_locks[key] = asyncio.Lock()
    return _FirstTurnGate(lock)


class _PaneUnavailable(Exception):
    """The pane did not land on cotf's server, so this turn runs unhosted.

    Private and caught one frame up. Not a `RuntimeError`: the caller has a
    working fallback in `codex exec`, so this must not travel the same path as a
    failure that costs the turn.
    """


async def _run_codex_in_pane(
    pane: tmux.Pane,
    argv: list[str],
    workspace: Path,
    env: dict[str, str],
    follower: _RolloutFollower,
    timeout: float | None,
) -> tuple[int, str]:
    """Run codex's interactive TUI inside its pane. Returns `(returncode, detail)`.

    The pane runs the **interactive** binary, not `codex exec`. That is the whole
    point of hosting it: exec is non-interactive by definition, so a mirror of it
    shows plain lines rather than the agent's screen, and the pane reads as dead
    next to claude-pty's. Interactive codex draws its own UI, and the mirror shows
    exactly what somebody sitting at the terminal would see.

    Two things follow from that, and they are why this arm is not just a different
    argv:

    - **It never exits.** The TUI returns to its prompt when the turn is done and
      waits for the next one. So the end of a turn is read from the rollout
      (`task_complete`, via the follower) rather than from a process exit, and the
      session is killed once it lands. A `tmux wait-for` on the command finishing
      would never fire here, which is why this polls rather than blocks.
    - **There is no exit code.** A turn that completed is a success by definition,
      because the reply is already in the rollout. A pane that vanished before
      completing is the failure, and the tap explains it.

    Nothing this builds may land on the tmux command line, which is capped at
    16KB (`_write_pane_script`). And a pane that cannot be built is not a failed
    turn: every arm here raises `_PaneUnavailable`, and the caller runs the turn
    through `codex exec` instead.

    Every tmux call goes through `tmux.argv_prefix()`. Addressing the server by
    name rather than by `TMUX_TMPDIR` is what stops an inherited `TMUX` -- which a
    daemon started inside the operator's tmux has -- from putting the pane on the
    operator's server while `tmux.alive` looks for it on cotf's, a split that read
    a working agent as a dead pane and left it running unsupervised.
    """
    tmux_argv = tmux.argv_prefix()
    output_path = tmux.turn_file(pane.session, "out")
    channel = f"{pane.session}-start"
    env_file = _pane_env_file(env, tmux.turn_file(pane.session, "env"))
    # The pane blocks on `start` first so the tap below cannot miss codex's
    # opening output, then sources the curated env, then execs. `exec` so the
    # pane's process is codex itself rather than a bash holding it: a
    # `kill-session` reaps the process group either way, but the mirror and any
    # `ps` read straighter without the shell in between.
    inner = f"tmux wait-for {shlex.quote(channel)}; "
    if env_file is not None:
        inner += f". {shlex.quote(str(env_file))}; "
    inner += f"exec {shlex.join(argv)}"
    script_file = tmux.turn_file(pane.session, "sh")
    try:
        _write_pane_script(inner, script_file)
    except OSError as exc:
        logger.warning(
            "codex exec: could not stage the pane script (%s); this turn runs unhosted",
            exc,
        )
        if env_file is not None:
            with contextlib.suppress(OSError):
                env_file.unlink()
        raise _PaneUnavailable from exc
    create = [
        *tmux_argv,
        "new-session",
        "-d",
        "-s",
        pane.session,
        "-c",
        str(workspace),
        # tmux's default for a detached session is 80x24. Starting at the floor
        # the mirror reflows to means the first captured frame is already usable,
        # and the TUI lays itself out for a width worth reading.
        "-x",
        "120",
        "-y",
        str(tmux.MIRROR_MIN_ROWS),
        # bash explicitly rather than whatever /bin/sh is: on a Debian-family
        # host that is dash, and this is the one place the backend depends on a
        # shell it did not choose.
        "bash",
        str(script_file),
    ]
    try:
        create_proc = await asyncio.create_subprocess_exec(
            *create,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd=workspace,
            env=env,
        )
        _, create_err = await create_proc.communicate()
        if create_proc.returncode != 0:
            # Not a failed turn: `codex exec` is a working fallback, and refusing to
            # host is exactly what tmux does to a duplicate session name or a
            # command it will not carry. Raising here cost the turn instead.
            logger.warning(
                "codex exec: tmux refused to host the turn (%s); running unhosted",
                (create_err or b"").decode(errors="replace").strip(),
            )
            raise _PaneUnavailable

        # A zero exit from `new-session` is not proof the session landed on our
        # server: tmux reports success for a session it created somewhere else. Ask
        # the address we will poll, so a mismatch degrades to an unhosted turn here
        # instead of being read as a dead pane forty lines below. That misread is the
        # bug this check exists for -- it reported `Exit code -1` on turns whose agent
        # was still running, and left them running.
        if not await asyncio.to_thread(tmux.alive, pane):
            logger.warning(
                "codex exec: the session did not land on %s, so this turn runs "
                "unmirrored; check for TMUX in the daemon's environment",
                tmux.socket_path(),
            )
            raise _PaneUnavailable

        # Pre-create the tap output through the same O_NOFOLLOW path: the
        # pipe-pane shell appends by name, and a symlink pre-planted at the
        # predictable output name would otherwise redirect pane output
        # (prompt included) wherever it points.
        try:
            tmux.write_turn_file(output_path, "")
        except OSError as exc:
            logger.warning("codex exec: could not stage pane output (%s)", exc)
            raise _PaneUnavailable from exc
        # Tap the pane, then release it. A failed tap costs the failure detail, not
        # the run, so it is logged and released anyway rather than wedging the pane.
        tap = await asyncio.create_subprocess_exec(
            *tmux_argv,
            "pipe-pane",
            "-t",
            pane.session,
            f"cat >> {shlex.quote(str(output_path))}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        _, tap_err = await tap.communicate()
        if tap.returncode != 0:
            logger.warning(
                "codex exec: could not tap the pane (%s); a failure will have no detail",
                (tap_err or b"").decode(errors="replace").strip(),
            )
        release = await asyncio.create_subprocess_exec(
            *tmux_argv,
            "wait-for",
            "-S",
            channel,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        await release.wait()

        deadline = None if timeout is None else time.monotonic() + timeout
        missing_since: float | None = None
        while True:
            if follower.turn_completed.is_set():
                # End the session here, not at the end of the run. The TUI does
                # not exit on its own, and a nudge retry opens a session with this
                # same name -- `tmux new-session` refuses a duplicate, so leaving
                # it alive turned every retry into "tmux refused to host the codex
                # turn".
                tmux.kill(pane)
                return 0, ""
            if not await asyncio.to_thread(tmux.alive, pane):
                # A failed probe can be a control timeout, and the rollout may
                # still be flushing its final records. Do not discard completed
                # work or replay it through the unhosted fallback.
                follower._drain()
                if follower.turn_completed.is_set():
                    continue
                now = time.monotonic()
                if missing_since is None:
                    missing_since = now
                if now - missing_since >= PANE_MISSING_GRACE_S:
                    return -1, _pane_output_tail(output_path)
            else:
                missing_since = None
            if deadline is not None and time.monotonic() > deadline:
                logger.warning("codex exec: timed out after %ss", timeout)
                raise RuntimeError(f"Codex CLI timed out after {timeout}s")
            await asyncio.sleep(_PANE_POLL_S)
    finally:
        # This turn's files go as soon as the pane can no longer need them -- on
        # the timeout and the crash paths too, not just the clean one. The env
        # file holds the turn's `COTF_CMD_TOKEN` and the script holds its prompt.
        # The tap output goes with them: `pipe-pane` appends, so keeping it would
        # both grow without bound and let one turn's failure be explained by an
        # older turn's rows. `_pane_output_tail` has already read whatever the
        # caller is about to report.
        for path in (env_file, script_file, output_path):
            if path is not None:
                with contextlib.suppress(OSError):
                    path.unlink()


def _pane_output_tail(path: Path) -> str:
    """A bounded, plain-text diagnostic from a failed terminal pane."""
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - _PANE_ERROR_BYTES))
            text = stream.read(_PANE_ERROR_BYTES).decode(errors="replace")
    except OSError:
        return ""
    # `pipe-pane` commonly writes CRLF. The pane renderer treats a row ending
    # in carriage return as blank, so normalize it before trimming rows.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    rows = tmux.trim_trailing_blank_rows(text).splitlines()
    plain = Text.from_ansi("\n".join(rows[-_PANE_ERROR_ROWS:])).plain
    printable = "".join(c for c in plain if c.isprintable() or c in "\n\t")
    return printable[-_PANE_ERROR_CHARS:].strip()


async def _run_codex_exec(
    workspace: Path,
    cmd: list[str],
    timeout: float | None,
    thread_id: str | None = None,
    interactive: list[str] | None = None,
    gate: _FirstTurnGate | _ResumedTurnGate | None = None,
) -> dict:
    """Run one codex turn and return its result. Raises RuntimeError on failure.

    Two arms, one result. When the daemon hosted this run in a tmux pane, codex
    runs inside it so the pane mirrors the real terminal; otherwise it runs as a
    direct child. Both read the turn from the rollout through the same parser,
    which is what keeps a hosted turn and an unhosted one from reporting
    differently.

    `thread_id` is codex's own id for a resumed thread, and only decides where
    the follower starts reading. A fresh thread has none until codex writes one.

    `gate` is the caller's first-turn gate, released here rather than at the
    call site: the rollout snapshot below has to be taken under it, and the
    follower is the first thing that knows discovery is over.

    `interactive` is the argv for the hosted arm. It is a second argv rather than
    a flag because the two arms run different programs: `codex exec` for a plain
    child, and the interactive binary for a pane worth mirroring. Omitting it
    (compaction does) keeps a run on the plain arm even where a pane exists.
    """
    # Before the wrap: the jail grants this path by name, and on Linux it is a
    # mount source, which has to exist. Set on the child rather than through a
    # session override so every spawn path gets it -- the jobs and cron daemons
    # never open a session, and a codex turn there would otherwise write its
    # rollout into the shared tree that the jail no longer grants.
    codex_home = codex_state.ensure_home(workspace)
    wrapped = await sandbox.wrap_async(cmd, workspace)
    # Again, after the wrap. The Linux wrap writes a deny placeholder for each
    # absent operator entry (config.toml, AGENTS.md, hooks.json), so bwrap has
    # something to mount over. The first ensure skipped those names because
    # their targets were absent. Without this pass the pre-spawn check finds a
    # target with no link and refuses the first turn on such a host.
    codex_state.ensure_home(workspace)
    logger.debug("codex exec: cwd=%s cmd=%s", workspace, agent.argv_for_log(wrapped))
    curated = sandbox.agent_env(workspace=workspace)
    # `TMUX` names a server, and a tmux client obeys it over every other hint. A
    # daemon started from inside the operator's tmux carries it into every child,
    # so forwarding it sends claude-pty -- which takes no `-S` and can only be
    # aimed with `TMUX_TMPDIR` -- to the operator's server instead of cotf's.
    # cotf's own calls use `tmux.argv_prefix()` and are already immune.
    env: dict[str, str] = {
        key: value
        for key, value in (os.environ if curated is None else curated).items()
        if key not in _INHERITED_TMUX
    }
    env.pop(verified_reply.DIGEST_ENV, None)
    env.pop(verified_reply.PATH_ENV, None)
    pin = verified_reply.configured() if interactive is not None else None
    if pin is not None:
        env[verified_reply.DIGEST_ENV] = pin.sha256
        env[verified_reply.PATH_ENV] = str(pin.path)
    env["CODEX_HOME"] = str(codex_home)
    pane = tmux.pane_from_env(env) if interactive else None
    if interactive and pane is None:
        logger.info(
            "codex pty mode needs a hosted pane and this turn has none, so it "
            "runs `codex exec`; install tmux, or check agent.pane"
        )
    if pane is not None:
        # Before the spawn: the interactive TUI will not act until the directory
        # is trusted, and nobody is watching the pane to answer it.
        _ensure_workspace_trusted(workspace, codex_home)

    logger.debug(
        "codex exec: %s",
        f"hosted in pane {pane.session}" if pane is not None else "not hosted",
    )
    # Under the gate: a snapshot taken after another first turn's rollout landed
    # would treat that file as pre-existing and skip past it, which is the race
    # the gate exists to stop.
    known = frozenset() if thread_id else transcript.snapshot_rollouts()
    follower = _RolloutFollower(
        workspace,
        thread_id,
        agent.progress_sink(),
        known,
        on_resolved=gate.release if gate is not None else None,
    )
    follower.start()
    try:
        # Re-verify the codex home's links/sessions immediately
        # before spawn (TOCTOU): ensure_home ran before sandbox wrap
        # and env building, and the home is writable by a lingering
        # previous turn. A swapped link here is standing orders.
        if not codex_state.verify_home(workspace):
            raise RuntimeError(
                "codex home link verification failed before spawn; "
                "refusing to run on a swapped home"
            )
        hosted = pane is not None and interactive is not None
        if hosted:
            try:
                returncode, stderr_text = await _run_codex_in_pane(
                    pane,
                    await sandbox.wrap_async(interactive, workspace),
                    workspace,
                    env,
                    follower,
                    timeout,
                )
            except _PaneUnavailable:
                hosted = False
        if not hosted:
            returncode, stderr_text = await _run_codex_plain(
                wrapped, workspace, env, follower, timeout
            )
    finally:
        await follower.aclose()

    parsed = parse_codex_rollout(follower.records)
    if pin is not None and parsed.get("completed") and not parsed.get("error"):
        parsed["verified_reply"] = verified_reply.Delivery(
            pin,
            verified_reply.observations(
                follower.records, pin, plugin_root=env.get("CLAUDE_PLUGIN_ROOT")
            ),
        )
        if parsed["verified_reply"].executions and not parsed.get("body"):
            raise verified_reply.DeliveryError(
                "missing final reply after formatter execution"
            )
    if parsed.get("account_exhausted"):
        raise quota.AccountExhaustedError(
            "codex",
            tools_started=parsed.get("tools_started", False),
            resume_ready=parsed.get("resume_ready", False),
            thread_id=parsed.get("thread_id") or thread_id,
        )
    if parsed.get("error"):
        detail = parsed["error"]
        if "401 Unauthorized" in detail:
            raise agent.AgentTurnError(
                "Codex model authentication rejected (401)",
                "I couldn't finish this request because the model service rejected "
                "authentication (401). The failure was logged.",
            )
        if "403 Forbidden" in detail:
            raise agent.AgentTurnError(
                "Codex model access denied (403)",
                "I couldn't finish this request because the model service denied "
                "access (403). The failure was logged.",
            )
        if (
            parsed.get("error_code") == "server_overloaded"
            or "selected model is at capacity" in detail.casefold()
        ):
            raise _CapacityError(
                {**parsed, "thread_id": parsed.get("thread_id") or thread_id}
            )
        raise RuntimeError(detail)
    if returncode != 0:
        # A non-zero exit *after* the turn completed means the turn's work is
        # done and only codex's own teardown failed. That happens: codex can
        # deadlock at exit (main thread parked in pthread_join on a runtime
        # thread that never finishes), leaving a process that has already
        # finished its reply but never exits, until something kills it. Raising
        # here would discard a reply we are holding in `parsed` and post an exit
        # code to the chat instead, so deliver it and log the exit.
        #
        # `body` alone would not be enough to gate on: a turn killed mid-work can
        # leave an intermediate message that reads exactly like a final answer.
        # Only `task_complete` distinguishes "finished, then died" from "died".
        if parsed.get("completed") and parsed.get("body"):
            logger.warning(
                "codex exec: exit %s after task_complete; delivering the "
                "parsed reply anyway. output: %s",
                returncode,
                stderr_text[:500] or "(empty)",
            )
            return parsed
        raise RuntimeError(stderr_text or f"Exit code {returncode}")
    return parsed


class _CompactionWatch:
    """Reads the records a compaction run appends to a rollout.

    Reading from the pre-run size, not by timestamp, keeps an older compaction
    in a long thread from counting as this one.
    """

    def __init__(self, path: Path, offset: int) -> None:
        self.path = path
        self.offset = offset
        self.compacted = False
        self.settled = False

    def poll(self) -> None:
        records, self.offset = read_rollout(self.path, self.offset)
        for record in records:
            kind = record.get("type")
            if kind == "compacted":
                self.compacted = True
            elif kind == "turn_context":
                # The turn's `turn_context` comes before its model request, and
                # a compaction before the turn comes ahead of it. So whether or
                # not codex compacted, nothing more is coming that matters.
                self.settled = True


def _codex_prompts_dir() -> Path:
    """Codex custom-prompt dir: `$CODEX_HOME/prompts` (defaults to ~/.codex)."""
    home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    return Path(home) / "prompts"


_NAMED_ARG_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_PLACEHOLDER_RE = re.compile(r"\$\$|\$([1-9])|\$([A-Za-z_][A-Za-z0-9_]*)")


def _strip_frontmatter(text: str) -> str:
    """Drop a leading YAML front-matter block (metadata, not prompt body)."""
    if text.startswith("---\n") or text.startswith("---\r\n"):
        return re.sub(r"^---\r?\n.*?\r?\n---\r?\n", "", text, count=1, flags=re.DOTALL)
    return text


def _substitute_placeholders(template: str, args_raw: str) -> str:
    """Fill codex prompt placeholders: $ARGUMENTS, $1..$9, named $NAME (from
    KEY=value args), and $$ for a literal $. Unknown placeholders become empty,
    matching codex's own substitution."""
    try:
        tokens = shlex.split(args_raw)
    except ValueError:
        tokens = args_raw.split()
    positional: list[str] = []
    named: dict[str, str] = {}
    for tok in tokens:
        match = _NAMED_ARG_RE.match(tok)
        if match:
            named[match.group(1)] = match.group(2)
        else:
            positional.append(tok)

    def _replace(match: re.Match) -> str:
        if match.group(0) == "$$":
            return "$"
        if match.group(1):
            idx = int(match.group(1))
            return positional[idx - 1] if idx <= len(positional) else ""
        name = match.group(2)
        if name == "ARGUMENTS":
            return args_raw
        return named.get(name, "")

    return _PLACEHOLDER_RE.sub(_replace, template)


def _expand_codex_prompt(prompt: str) -> str:
    """Expand a `/<name> [args]` codex custom-prompt into its file body.

    `codex exec` (non-interactive) does not expand custom prompts — that is an
    interactive slash-menu feature — so the picker's forwarded `/name` would
    otherwise reach the model as literal text. Read the matching prompt file,
    strip front-matter, substitute placeholders, and return the body. Leaves the
    prompt unchanged when it isn't a slash invocation or has no matching file.
    """
    stripped = prompt.strip()
    if not stripped.startswith("/"):
        return prompt
    name, _, args_raw = stripped[1:].partition(" ")
    if name.startswith("prompts:"):  # accept the namespaced form too
        name = name[len("prompts:") :]
    if not name:
        return prompt
    # Slack controls this name. Keep the documented top-level prompt surface,
    # but never let an absolute, traversing, or symlinked name escape it.
    if name in {".", ".."} or "/" in name or "\\" in name:
        return prompt
    prompts_dir = _codex_prompts_dir()
    try:
        prompts_root = prompts_dir.resolve()
        path = prompts_dir / f"{name}.md"
        if path.resolve().parent != prompts_root:
            return prompt
    except OSError as exc:
        logger.warning("expand: cannot resolve prompt %s: %s", name, exc)
        return prompt
    if not path.is_file():
        return prompt
    try:
        template = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("expand: cannot read %s: %s", path, exc)
        return prompt
    return _substitute_placeholders(_strip_frontmatter(template), args_raw.strip())


# What a lean turn (agent.lean_turn) asks codex to switch off. Measured on
# 0.179.0 for a one-word reply: 17,550 input tokens with the defaults, 11,306
# with these off. Switching off ten more features saved nothing.
_LEAN_DISABLED_FEATURES = (
    "multi_agent",
    "browser_use",
    "computer_use",
    "image_generation",
    "goals",
    "plugins",
)
_FEATURES_PROBE_TIMEOUT_S = 15.0
# Feature names per codex binary, from `codex features list`. Read once per
# process: the installed binary changes only with an upgrade, which restarts us.
_KNOWN_FEATURES: dict[tuple[str, ...], frozenset[str]] = {}


async def _known_features(binary: list[str]) -> frozenset[str]:
    """The feature names this codex knows. Empty when it cannot say.

    `--disable <name>` with a name codex does not know stops it with "Unknown
    feature flag", so a name an upgrade removed must be left out, not passed.
    A failed probe is not cached, and it disables nothing.
    """
    key = tuple(binary)
    if key in _KNOWN_FEATURES:
        return _KNOWN_FEATURES[key]
    try:
        proc = await asyncio.create_subprocess_exec(
            *binary,
            "features",
            "list",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        logger.warning("codex: could not list its features: %s", exc)
        return frozenset()
    try:
        out, _ = await asyncio.wait_for(
            proc.communicate(), timeout=_FEATURES_PROBE_TIMEOUT_S
        )
    except TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("codex: could not list its features: timed out")
        return frozenset()
    if proc.returncode != 0:
        logger.warning("codex: could not list its features: exit %s", proc.returncode)
        return frozenset()
    names = frozenset(
        line.split()[0]
        for line in out.decode(errors="replace").splitlines()
        if line.strip()
    )
    _KNOWN_FEATURES[key] = names
    return names


async def _lean_feature_args() -> list[str]:
    """`--disable <name>` for each lean feature the installed codex knows."""
    known = await _known_features(["codex"])
    return [
        arg
        for name in _LEAN_DISABLED_FEATURES
        if name in known
        for arg in ("--disable", name)
    ]


class CodexBackend:
    """Drives the `codex exec` CLI in non-interactive (`--json`) mode.

    Codex assigns its own `thread_id` and offers no flag to pre-seed it, so
    COTF persists a daemon-owned, workspace-bound mapping after the first turn
    and passes `resume <thread_id>` on follow-ups. The mapping is never read from
    the agent-writable workspace.
    """

    def __init__(
        self,
        launcher: OllamaLauncher | None = None,
        pty: bool = False,
        model: str = "",
        effort: str = "",
    ) -> None:
        self.launcher = launcher
        # Both already resolved by `agent.resolve_profile`, which is also where
        # the ollama/native key routing lives. Binding them here rather than
        # reading settings at argv time is what lets one process run two jobs
        # under different models without them reading each other's.
        self.model = model
        self.effort = effort
        # `pty` picks the interface, not the runtime: the interactive binary
        # rather than `codex exec`. Kept separate from hosting so a break in
        # codex's UI or its trust format costs this backend its TUI and nothing
        # else -- `agent.pane` is global, so using it as the escape hatch would
        # take claude-pty's mirror away too.
        self._pty = pty

    async def _run_with_capacity_retry(
        self,
        workspace: Path,
        session_uuid: str,
        base: list[str],
        thread_id: str | None,
        prompt: str,
        timeout: float | None,
        gate: _FirstTurnGate | _ResumedTurnGate | None = None,
    ) -> dict:
        """Resume recorded work after overload, within one deadline."""
        deadline = time.monotonic() + timeout if timeout is not None else None
        previous: dict | None = None
        attempt = 0
        while True:
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise RuntimeError("Codex CLI timed out during capacity recovery")
            cmd = [*base, "resume", thread_id, prompt] if thread_id else [*base, prompt]
            try:
                result = await _run_codex_exec(
                    workspace,
                    cmd,
                    timeout=remaining,
                    thread_id=thread_id,
                    interactive=self._interactive_argv(workspace, thread_id, prompt)
                    if self._pty
                    else None,
                    gate=gate,
                )
                if previous and previous.get("tool_counts"):
                    result["resume_ready"] = not result.get(
                        "tools_started"
                    ) or result.get("resume_ready", False)
                    result["tools_started"] = True
                return (
                    {**result, **_merge_codex_results(previous, result)}
                    if previous
                    else result
                )
            except quota.AccountExhaustedError as failure:
                if previous and previous.get("tool_counts"):
                    failure.resume_ready = (
                        not failure.tools_started or failure.resume_ready
                    )
                    failure.tools_started = True
                raise
            except _CapacityError as failure:
                failed = failure.result
                thread_id = failed.get("thread_id") or thread_id
                if thread_id:
                    codex_state.write_thread_id(workspace, session_uuid, thread_id)
                safe = not failed.get("tools_started") or failed.get("resume_ready")
                if not thread_id or not safe or attempt == len(CAPACITY_RETRY_DELAYS):
                    raise
                delay = CAPACITY_RETRY_DELAYS[attempt]
                if deadline is not None and time.monotonic() + delay >= deadline:
                    raise
                previous = (
                    _merge_codex_results(previous, failed) if previous else failed
                )
                logger.warning(
                    "codex: capacity retry %s/%s in %ss, thread=%s",
                    attempt + 1,
                    len(CAPACITY_RETRY_DELAYS),
                    delay,
                    thread_id,
                )
                attempt += 1
                await asyncio.sleep(delay)
                prompt = CAPACITY_RESUME_PROMPT
                gate = None

    async def run(
        self,
        workspace: Path,
        session_uuid: str,
        prompt: str,
        platform: str,
        user_name: str = "unknown",
        channel_context: str = "dm",
        timeout: float | None = DEFAULT_TIMEOUT,
        nudge_prompt: str | None = None,
        facts: dict[str, str] | None = None,
    ) -> Response:
        logger.info(
            "session: id=%s platform=%s user=%s context=%s workspace=%s",
            session_uuid,
            platform,
            user_name,
            channel_context,
            workspace,
        )
        # codex exec won't expand a /custom-prompt itself, so do it here.
        prompt = _expand_codex_prompt(prompt)
        existing_thread = codex_state.read_thread_id(workspace, session_uuid)
        # A mapping is only a thread id, and the rollout it names has to be in the
        # home this spawn will use. Turning the session boundary on moves that home,
        # so a mapping written before the change points at a rollout codex cannot
        # see: `resume` then fails the whole turn with "no rollout found for thread
        # id". Adopting the rollout keeps the conversation; when there is none left
        # to adopt, the mapping is dead and the thread starts again with the system
        # prompt and the handoff, which is a forgetful turn instead of a failed one.
        if existing_thread and not codex_state.adopt_rollout(
            workspace, existing_thread
        ):
            logger.warning(
                "codex: thread=%s is not resumable here, starting a new one, "
                "session=%s",
                existing_thread,
                session_uuid,
            )
            codex_state.clear_thread_id(workspace, session_uuid)
            existing_thread = None

        # First codex turn for this session: forward any prior claude history,
        # and prepend the system prompt (codex has no --system-prompt flag, so
        # this is our only way to deliver it). On subsequent turns the system
        # prompt is already in the thread's persisted history — re-sending it
        # every turn inflates tokens (~4.7KB per turn) and bloats context.
        if existing_thread:
            composed_prompt = prompt
        elif agent.is_lean_turn():
            # codex has no switch for its built-in tools, so a lean turn drops
            # only what cotf adds: the full prompt and the earlier conversation.
            composed_prompt = f"{agent.LEAN_SYSTEM_PROMPT}\n\n---\n\n{prompt}"
        else:
            user_payload = prompt
            if platform not in agent.NO_HANDOFF_PLATFORMS:
                user_payload = transcript.prepend_latest_handoff(
                    workspace, prompt, session_uuid=session_uuid, platform=platform
                )
            # In a thread: building the prompt calls `sandbox.agent_guidance`,
            # which walks the workspace and the granted trees to enumerate
            # the jail's grants, and that must not stall the event loop.
            # `to_thread` carries this turn's context in for the sender and
            # sandbox route the guidance reads.
            system_prompt = await asyncio.to_thread(
                build_system_prompt,
                platform,
                user_name,
                channel_context,
                workspace,
                session_uuid,
                facts,
            )
            composed_prompt = f"{system_prompt}\n\n---\n\n{user_payload}"

        # `ollama launch codex` already invokes the codex binary; repeating
        # "codex" after `--` would make it argv[1], which codex treats as the
        # subcommand. Skip the binary when the launcher is set.
        base = self._base_argv(workspace)
        if agent.is_lean_turn() and not self.launcher:
            base = [*base, *await _lean_feature_args()]
        if existing_thread:
            logger.debug(
                "codex: resuming thread=%s session=%s", existing_thread, session_uuid
            )
        else:
            logger.debug("codex: starting new thread session=%s", session_uuid)

        # Snapshot the thread's cumulative token usage before invoking codex
        # so we can compute this exec's per-turn delta afterward. For fresh
        # threads there's no prior session, so pre-totals are zero.
        # Pin the file the baseline came from. Reading the pair by thread id
        # alone lets the newest-by-mtime lookup return a different rollout
        # after the exec than before it, and the two do not share a history.
        # Count the per-call usage records this thread already has, and pin the
        # file they were counted in. What the exec appends is its own cost. A
        # before/after subtraction of `total_token_usage` cannot give that:
        # codex writes each call's own figures there, not a running total.
        pre_rollout = (
            transcript.codex_rollout_path(existing_thread) if existing_thread else None
        )
        pre_event_count = (
            len(transcript.extract_codex_usage_events(existing_thread))
            if existing_thread
            else 0
        )

        started_at = time.monotonic()
        try:
            async with _first_turn_guard(workspace, existing_thread) as gate:
                result = await self._run_with_capacity_retry(
                    workspace,
                    session_uuid,
                    base,
                    existing_thread,
                    composed_prompt,
                    timeout,
                    gate,
                )
        except quota.AccountExhaustedError as failure:
            if failure.thread_id and not existing_thread:
                codex_state.write_thread_id(workspace, session_uuid, failure.thread_id)
            raise
        duration = time.monotonic() - started_at

        new_thread = result.get("thread_id")
        if not existing_thread and new_thread:
            codex_state.write_thread_id(workspace, session_uuid, new_thread)
            logger.info(
                "codex: persisted new thread=%s for session=%s",
                new_thread,
                session_uuid,
            )

        body = (result.get("body") or "").strip()
        if body and not strip_suggestions_blocks(body).strip():
            # The turn ended with only a <suggestions> block: the protocol
            # token the prompt asked for, not a reply. The agent did say
            # something earlier in the turn, so use the last real text it
            # produced instead of the orchestrator's placeholder. This is
            # still NOT the empty case below — the block is evidence the
            # turn ran to completion, so it is still not nudged.
            last_text = (result.get("last_assistant_text") or "").strip()
            if last_text:
                body = last_text
        if not body:
            # Nothing at all came back: a plausible dead turn, worth one retry.
            #
            # A body that is only a <suggestions> block is NOT this case and is
            # deliberately not retried. That block is the protocol token the
            # turn was asked to end with, so emitting it well-formed is
            # evidence the turn ran to completion and chose to say nothing to
            # the user — an unattended router told not to reply does exactly
            # that. Nudging it re-asks a question already answered: measured
            # across a day of routed alerts the retry changed the reply 0 times
            # out of 11 and cost a second full-context turn each time. The
            # orchestrator turns such a body into its placeholder instead.
            thread_for_retry = result.get("thread_id") or existing_thread
            if thread_for_retry:
                logger.warning(
                    "codex: no visible reply, retrying with nudge, session=%s",
                    session_uuid,
                )
                retry_started = time.monotonic()
                retry_thread = result.get("thread_id") or existing_thread
                try:
                    retry_result = await self._run_with_capacity_retry(
                        workspace,
                        session_uuid,
                        base,
                        retry_thread,
                        nudge_prompt or NUDGE_PROMPT,
                        max(0, timeout - duration) if timeout is not None else None,
                    )
                except quota.AccountExhaustedError as failure:
                    previous_tools = result.get("tools_started") or bool(
                        result.get("tool_counts")
                    )
                    current_safe = not failure.tools_started or failure.resume_ready
                    previous_safe = not previous_tools or result.get(
                        "resume_ready", False
                    )
                    failure.tools_started = failure.tools_started or previous_tools
                    failure.resume_ready = bool(
                        current_safe and previous_safe and failure.tools_started
                    )
                    raise
                duration += time.monotonic() - retry_started
                result = _merge_codex_results(result, retry_result)
                body = (result.get("body") or "").strip() or agent.EMPTY_REPLY_NOTICE
            else:
                body = agent.EMPTY_REPLY_NOTICE

        # Prefer the model codex actually recorded in its session file; fall
        # back to whatever the profile resolved. With no model configured that
        # is the literal "codex", which is uninformative — the session-file
        # lookup gives us the real name.
        configured_label = (
            self.launcher.model if self.launcher else (self.model or "codex")
        )
        thread_for_lookup = result.get("thread_id") or existing_thread
        model_label = (
            transcript.extract_codex_model(thread_for_lookup)
            if thread_for_lookup
            else None
        ) or configured_label
        post_rollout = (
            transcript.codex_rollout_path(thread_for_lookup)
            if thread_for_lookup
            else None
        )
        events = (
            transcript.extract_codex_usage_events(thread_for_lookup)
            if thread_for_lookup
            else []
        )
        # A rollout that moved under the turn makes the earlier count refer to
        # another file's history, so only this exec's own last record is safe.
        start = (
            pre_event_count
            if pre_rollout == post_rollout or pre_rollout is None
            else len(events) - 1
        )
        fresh = events[max(start, 0) :]
        usage = _usage_from_events(fresh) if fresh else (result.get("usage") or {})
        tokens_in = usage.get("input_tokens", 0)
        tokens_out = usage.get("output_tokens", 0) + usage.get(
            "reasoning_output_tokens", 0
        )
        billable_in, billable_out, cache_read, cache_write = _billable_usage(usage)
        # Codex CLI doesn't emit cost; look it up from a price table off-thread
        # so the rare fetch never blocks the event loop. None coalesces to 0.
        computed_cost = (
            await asyncio.to_thread(
                pricing.cost_for,
                model_label,
                billable_in,
                billable_out,
                cache_read,
                cache_write,
            )
            or 0
        )
        # The reading the auto-compact gate thresholds on. Codex reports it in
        # the rollout rather than on stdout: `last_token_usage.input_tokens` is
        # this turn's own prompt, and `model_context_window` the window it has to
        # fit in. Absent (no rollout yet) leaves both None, which reads
        # downstream as "no reading" rather than as an empty context.
        context: dict = {}
        if thread_for_lookup:
            reading = transcript.extract_codex_prompt_tokens(thread_for_lookup)
            if reading and reading[1]:
                context = {
                    "context_tokens": reading[0],
                    "context_window_size": reading[1],
                }

        return Response(
            body=body,
            verified_reply=result.get("verified_reply"),
            cost=computed_cost,
            duration=duration,
            cached_input_tokens=usage.get("cached_input_tokens"),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model_label,
            tool_counts=result.get("tool_counts", {}),
            skill_counts={},
            **context,
        )

    @staticmethod
    def _shell_args() -> list[str]:
        # macOS login shells run path_helper, putting Homebrew before the
        # session's CLI shims. Keep the environment the broker prepared.
        if sys.platform == "darwin" and sandbox.has_command_session():
            return ["-c", "allow_login_shell=false"]
        return []

    def _base_argv(self, workspace: Path) -> list[str]:
        """`codex exec` argv up to (not including) the prompt or `resume`."""
        # `ollama launch codex` already invokes the codex binary; repeating
        # "codex" after `--` would make it argv[1], which codex treats as the
        # subcommand. Skip the binary when the launcher is set.
        prefix = self.launcher.prefix("codex") if self.launcher else []
        binary = [] if self.launcher else ["codex"]
        model_args = self._model_args()
        effort_args = self._effort_args()
        # --yolo stays whether approvals are on or not. codex exec overrides
        # approval_policy to `never` regardless (measured: request untrusted, get
        # never), so there is no CLI-side gate to leave enabled -- the PreToolUse
        # hook in permissions.codex_argv is the entire gate.
        return [
            *prefix,
            *binary,
            "exec",
            # No `--json`, deliberately. It puts the same events on stdout that
            # the rollout already records, and renders JSONL into the terminal —
            # which is the terminal the tmux mirror shows. The rollout costs
            # nothing to read and leaves the pane human-readable.
            "--skip-git-repo-check",
            "--yolo",
            *permissions.codex_argv(),
            *self._shell_args(),
            "-C",
            str(workspace),
            *model_args,
            *effort_args,
        ]

    def _model_args(self) -> list[str]:
        """How the model is chosen: `-m`, or nothing when a launcher chose it.

        Under ollama, also switch off the hosted web_search tool. codex sends it
        by default, and ollama's endpoint refuses the whole request over it with
        `the web_search tool is not supported`, so no ollama turn got a token.
        The agent still reaches the web through its shell.

        Natively, a ChatGPT login the broker holds (`codex_auth`) adds the
        provider overrides that point codex at the broker. Keyed on the URL the
        broker published rather than on the setting, so a turn and the jail both
        follow what started, not an edit that has not been applied yet.
        """
        if self.launcher:
            return ["-c", 'web_search="disabled"']
        model = ["-m", self.model] if self.model else []
        brokered = codex_auth.published_url()
        return [*model, *codex_auth.provider_args(brokered)] if brokered else model

    def _effort_args(self) -> list[str]:
        """`-c model_reasoning_effort=...`, or [] when no effort is configured.

        Unset means inherit: no `-c` is passed and codex reads
        model_reasoning_effort from ~/.codex/config.toml exactly as it did
        before this setting existed. Quoted as TOML per the `-c` contract.

        Responses-API-only in codex, so under ollama it reaches the model only
        when that endpoint honors it -- harmless either way. Under ollama the
        value came from the shared `ollama.effort`, whose accepted levels differ
        from codex's (claude has no `minimal`), so a value codex doesn't accept
        is skipped rather than passed through to die in codex's own config
        parse. A native value takes the same check: a typo in config.yaml should
        warn here rather than fail the turn.

        Shared by both argv builders because `-c` is a global codex option, not
        an `exec` one. The interactive entry point honours it: driven under tmux
        with `-c model_reasoning_effort="low"` against a config.toml saying
        `medium`, codex's own statusline reads `gpt-5.6-luna low` and its
        rollout records `effort: low`.
        """
        effort = self.effort
        if effort and effort not in _CODEX_EFFORT_LEVELS:
            logger.warning(
                "codex: ignoring unknown effort %r "
                "(minimal|low|medium|high|xhigh|max|ultra)",
                effort,
            )
            return []
        return ["-c", f'model_reasoning_effort="{effort}"'] if effort else []

    def _interactive_argv(
        self, workspace: Path, thread_id: str | None, prompt: str
    ) -> list[str]:
        """Argv for the interactive binary, which is what a hosted turn runs.

        Not `_base_argv` with a flag removed: the interactive entry point takes
        no `exec` subcommand and no `--skip-git-repo-check`, and it resumes with
        `codex resume <id>` rather than `codex exec resume <id>`. Autonomy comes
        from `--dangerously-bypass-approvals-and-sandbox` rather than `--yolo`,
        because that is the spelling both the interactive entry point and
        `resume` document; `--yolo` is undocumented on `resume`.
        """
        prefix = self.launcher.prefix("codex") if self.launcher else []
        binary = [] if self.launcher else ["codex"]
        model_args = self._model_args()
        flags = [
            "--dangerously-bypass-approvals-and-sandbox",
            *permissions.codex_argv(),
            *self._shell_args(),
            "-C",
            str(workspace),
            *model_args,
            *self._effort_args(),
        ]
        if thread_id:
            return [*prefix, *binary, "resume", *flags, thread_id, prompt]
        return [*prefix, *binary, *flags, prompt]

    def _thread_id(self, workspace: Path, session_uuid: str) -> str | None:
        """Codex's own thread id for one of our sessions, or None if unmapped."""
        return codex_state.read_thread_id(workspace, session_uuid)

    async def compact(
        self,
        workspace: Path,
        session_uuid: str,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> Compaction | None:
        """Compact the thread by forcing codex's own auto-compaction to fire.

        Codex has two compaction paths and neither is a command we can send.
        `thread/compact/start` belongs to the app-server protocol, which `exec`
        doesn't speak. And typing `/compact` as a prompt is worse than useless:
        `exec` *recognizes* it (a bogus slash command answers "Unknown command")
        and replies "Context compacted." — but the context does not change.
        Measured across a real thread, 45,730 → 46,335 → 46,357 tokens, and the
        rollout gains none of the compaction bookkeeping the binary defines. The
        turn compacts in memory and `exec` exits without writing it back, so the
        next `resume` rebuilds from an untouched rollout.

        What does work is the threshold codex checks for itself before a turn:
        `run_auto_compact` lives in exec's own code path. Passing a limit far
        below the current context via `-c` makes that check fire on this turn
        only, leaving the user's `~/.codex/config.toml` alone. Same thread, that
        took 46,357 → 18,507 and it survived later plain resumes.

        That check runs before a turn, so it needs a prompt, and the model then
        answers the prompt. So the run is stopped at the first `turn_context`
        it writes: past that point any compacted history is on disk and the
        model has not been called yet. It stops there even with no `compacted`
        record, because a run that skipped the compaction (the provider ignored
        the lowered limit, or the compaction failed) would otherwise send the
        trigger to the model and run a turn in the chat's session. The
        `compacted` record is the evidence of success. A token drop is not, and
        an earlier build that judged by it failed real compactions, because codex
        re-sends its developer instructions after compacting.

        The size after compaction is unknown: codex writes no count for it, and
        no request runs on the compacted context before codex is stopped. So
        the result carries `pre_tokens` only.
        """
        thread_id = self._thread_id(workspace, session_uuid)
        if thread_id is None:
            logger.info("compact: no codex thread for %s yet", session_uuid)
            return Compaction(
                ok=False,
                error="this thread has no session yet, so there is nothing to compact",
            )
        rollout = transcript._find_codex_rollout(thread_id)
        if rollout is None:
            return Compaction(ok=False, error="couldn't find the thread's rollout")

        before = transcript.extract_codex_prompt_tokens(thread_id)
        pre_tokens = before[0] if before is not None else 0
        watch = _CompactionWatch(rollout, rollout_size(rollout))
        argv = [
            *self._base_argv(workspace),
            "-c",
            f"model_auto_compact_token_limit={COMPACT_TOKEN_LIMIT}",
            "resume",
            thread_id,
            COMPACT_TRIGGER_PROMPT,
        ]
        deadline = timeout if timeout is not None else COMPACT_TIMEOUT
        logger.info("compact: codex thread=%s timeout=%s", thread_id, deadline)
        run = asyncio.create_task(
            _run_codex_exec(workspace, argv, timeout=deadline, thread_id=thread_id)
        )
        try:
            while not run.done():
                await asyncio.wait({run}, timeout=COMPACT_POLL_S)
                watch.poll()
                if watch.settled:
                    logger.info("compact: turn context written, stopping codex")
                    break
        finally:
            # Cancelling the run is what kills codex: `_run_codex_plain` reaps
            # the process group in its `finally`.
            run.cancel()
            (result,) = await asyncio.gather(run, return_exceptions=True)
        watch.poll()
        if watch.compacted:
            return Compaction(ok=True, pre_tokens=pre_tokens)
        if isinstance(result, BaseException) and not isinstance(
            result, asyncio.CancelledError
        ):
            # Its text is codex's stderr. `_process` owns failures: it logs the
            # traceback, records the turn as failed and posts the public text.
            raise result
        error = "codex did not compact the thread"
        logger.info("compact: codex thread=%s failed: %s", thread_id, error)
        return Compaction(ok=False, pre_tokens=pre_tokens, error=error)

    def takeover_command(self, workspace: Path, session_uuid: str) -> str | None:
        """`codex resume <thread_id>` when a thread mapping exists for this uuid."""
        thread_id = codex_state.read_thread_id(workspace, session_uuid)
        if not thread_id:
            return None
        return f"codex resume {shlex.quote(thread_id)}"

    def session_log_path(self, workspace: Path, session_uuid: str) -> Path | None:
        """The rollout JSONL codex appends to, resolved via our session mapping.

        Codex names rollouts by its own thread id, not our session_uuid, so we
        read the thread id from the daemon-owned mapping and let the
        transcript helper locate the dated rollout file. The watch formatter
        understands codex's message events (role + input_text/output_text)."""
        thread_id = codex_state.read_thread_id(workspace, session_uuid)
        if thread_id:
            rollout = transcript._find_codex_rollout(thread_id)
            if rollout is not None:
                return rollout
        # No mapping yet (first turn, still running): codex only reveals its
        # thread id at the end, so match the rollout it's actively writing by
        # the workspace cwd. Lets the watch pane tail live instead of staying
        # blank until the turn completes.
        return transcript._find_codex_rollout_by_cwd(str(workspace))

    async def list_skills(self) -> list[tuple[str, str]]:
        """List codex custom prompts as (name, description).

        Codex has no CLI to enumerate them, so scan its prompts dir directly:
        `$CODEX_HOME/prompts/*.md` (CODEX_HOME defaults to ~/.codex). The
        filename without .md is the slash name; the description comes from the
        file's YAML front-matter. Empty when the dir is absent.
        """
        prompts_dir = _codex_prompts_dir()
        try:
            files = sorted(p for p in prompts_dir.glob("*.md") if p.is_file())
        except OSError as exc:
            logger.warning("list_skills: cannot read %s: %s", prompts_dir, exc)
            return []
        out: list[tuple[str, str]] = []
        for path in files:
            try:
                meta = agent.parse_frontmatter(path.read_text(encoding="utf-8"))
            except OSError:
                meta = {}
            out.append(
                (path.stem, " ".join(str(meta.get("description") or "").split()))
            )
        return out
