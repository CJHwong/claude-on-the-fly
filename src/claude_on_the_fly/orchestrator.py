"""Session management, message queuing, and agent execution."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import re
import signal
import time
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from claude_on_the_fly import (
    account_fallback,
    agent,
    broker,
    codex_auth,
    commands,
    cotf_approve,
    egress,
    extensions,
    logs,
    migration,
    model_command,
    permissions,
    quota,
    sandbox,
    sandbox_ops,
    sandbox_routes,
    settings,
    tmux,
    turns,
    verified_reply,
)
from claude_on_the_fly import approvals as approvals_mod
from claude_on_the_fly.agent import (
    AGENT_FAILURE_NOTICE,
    DATA_DIR,
    EMPTY_REPLY_NOTICE,
    SUGGESTIONS_BLOCK_RE,
    WORKSPACE_MEMORY_DIRNAME,
    AgentTurnError,
    ClaudeUnavailableError,
    Response,
    current_backend_key,
    strip_suggestions_blocks,
    workspace_path,
)
from claude_on_the_fly.approvals import ApprovalBroker, GlobalApprovalBudget
from claude_on_the_fly.events import (
    EVENT_DISPATCHED,
    EVENT_SESSION_COMPACTED,
    EVENT_WORKER_DONE,
    EVENT_WORKER_FAILED,
    EventLog,
)
from claude_on_the_fly.heartbeat import HeartbeatWriter
from claude_on_the_fly.interim import InterimProgress, interim_progress_enabled
from claude_on_the_fly.jobs.alerts import ALERT_COOLDOWN_S, live_alert_sink
from claude_on_the_fly.jobs.core import Result
from claude_on_the_fly.jobs.orphans import ProcessLedger
from claude_on_the_fly.output_sanitize import mask_secrets, strip_controls
from claude_on_the_fly.protocol import Frontend
from claude_on_the_fly.source_event import SourceEvent, source_event_note
from claude_on_the_fly.turns import PendingTurn, TurnJournal, new_turn_id

logger = logging.getLogger(__name__)


def _public_error(prefix: str, exc: object) -> str:
    """An error message safe to post to the chat.

    Exception text quotes whatever the failing layer saw -- a config
    value, a credential a provider rejected, a path -- and the chat
    is not the operator's log. Controls are stripped, secret shapes
    masked, and the detail capped; the full text stays in the log
    line beside this. `prefix` is ours and already public.
    """
    detail = mask_secrets(strip_controls(str(exc)))[0].strip()
    if len(detail) > 500:
        detail = detail[:500] + "…"
    return f"{prefix}: {detail}" if detail else prefix


# Percentage of the model's context window above which the next inbound message
# is preceded by a compaction. Unset or 0 disables it, which is the default:
# compaction is a full-context pass, so firing it unasked costs real money.
#
# Read per-instance rather than at import: `load_dotenv()` runs after this module is
# imported, and the config file can change under a running daemon either way. Only pty
# mode can supply the reading it compares against
# (see `Response.context_tokens`), so in native mode this is inert however it is
# set — the manual trigger is the whole feature there.
AUTO_COMPACT_PCT_VAR = "COTF_AUTO_COMPACT_PCT"

# Idle compaction: compact a big conversation shortly before its prompt cache
# expires, so the pass reads the context at the cached rate and the next message
# starts from a short context instead of paying for the long one uncached. Off
# unless the toggle is on; the other two only tune it.
IDLE_COMPACT_VAR = "COTF_IDLE_COMPACT"
IDLE_COMPACT_TOKENS_VAR = "COTF_IDLE_COMPACT_TOKENS"
IDLE_COMPACT_LEAD_MIN_VAR = "COTF_IDLE_COMPACT_LEAD_MIN"
DEFAULT_IDLE_COMPACT_TOKENS = 200_000
DEFAULT_IDLE_COMPACT_LEAD_MIN = 5
IDLE_COMPACT_TICK_S = 60.0
# Per daemon. Each one is a full-context model pass, and a burst of chats going
# idle together should not become a burst of spend.
IDLE_COMPACT_MAX_RUNNING = 2

# Queued turns per chat. A chat whose turn is running can accumulate
# messages without bound -- each one journaled, each one a future model
# pass -- so a flood (or a stuck turn) becomes unbounded memory and
# spend. Twenty is far above a human typing ahead; past it, message
# turns are refused with a notice (never journaled, so a restart does
# not resurrect them) and compaction turns coalesce into the one
# already queued. Replayed journal turns are exempt: they were
# accepted before the restart and refusing them would lose work the
# journal promised to resume.
MAX_QUEUED_TURNS = 20

# How long each provider keeps a prompt cached after the request that wrote it.
# Claude's default is five minutes; `CLAUDE_CODE_PROMPT_CACHE_TTL=1h` in the
# agent's environment raises it to an hour. Codex caches for thirty minutes.
CLAUDE_CACHE_TTL_VAR = "CLAUDE_CODE_PROMPT_CACHE_TTL"
CLAUDE_CACHE_TTL_S = 300
CLAUDE_CACHE_TTL_1H_S = 3600
CODEX_CACHE_TTL_S = 1800

# Appended to every chat turn's prompt when suggestions are enabled: the agent
# ends its reply with the follow-ups it was asked for, wrapped so the daemon
# can strip them and render them as buttons without the user ever seeing the
# machine half of the reply. Appended per turn rather than baked into the
# system prompt so cron and the job queue (which share the agent) never carry
# it, and so an edit takes effect on the next read like any live setting.
SUGGESTIONS_TEMPLATE = (
    "<cotf-suggest>\n"
    "System instruction, not user text. Answer the user first, then ALWAYS "
    "end your reply with the block. The block is mandatory in every reply: a "
    "JSON array of 1 to 3 short follow-up options when the conversation has a "
    "real decision fork, or an empty array when it does not. The block is "
    "the END of your reply, never the whole reply.\n"
    "\n"
    "For Slack, describe the outcome, target, content and limits before a "
    "sensitive action. Use a clear button label in the user's language. "
    "A recorded click establishes selection only. Verify authority separately.\n"
    "Offer as many real options as the fork actually has. Never invent one to "
    "reach a count: two real options beat three, and one beats two padded.\n"
    "\n"
    "Cap each option's length: at most 16 CJK characters or 32 English "
    "letters. Slack cannot display a longer option.\n"
    "\n"
    "Put the most concrete executable step first. The first option is the one "
    "you judge most likely.\n"
    "\n"
    'Never offer "wait", "monitor" or "leave it as is" as filler. Offer a '
    "cancel option only when acting would be hard to undo.\n"
    "\n"
    "Offer an option only when it addresses an unresolved choice or next "
    "action tied to the user's stated goal.\n"
    "If the reply completes the request and leaves no choice, return an "
    "empty array.\n"
    "\n"
    "Example of a complete reply:\n"
    "The Eiffel Tower is in Paris, built for the 1889 World's Fair.\n"
    '<suggestions>["Tell me more about its history", "Show me photos", '
    '"Compare it with other landmarks"]</suggestions>\n'
    "\n"
    "A tapped option is sent back verbatim as the user's next message, so "
    "each option must be a step you can execute with no further input "
    '("Audit the release posts") or a question you can answer by doing work '
    '("What is it doing now?").\n'
    "</cotf-suggest>"
)

# Slack allows at most five buttons per actions block, and button text maxes
# out at 75 characters (the block-kit hard cap; more and chat_postMessage
# rejects the whole block); both caps live here so the frontends and the
# parser agree without importing each other.
MAX_SUGGESTIONS = 5
MAX_SUGGESTION_LENGTH = 75
# The template asks for short options -- 16 CJK characters or 32 English
# letters -- because Slack cannot display an option longer than that. This
# parser-side cap enforces the same figure width-aware: a CJK character
# occupies two columns, so 16 CJK chars and 32 ASCII chars land on the same
# 32-column ceiling. Truncation keeps the ellipsis inside the cap, and the
# 75-character block-kit cap above is unreachable at this width, which is what
# keeps a long agent label from sinking a whole actions block.
MAX_SUGGESTION_WIDTH = 32

_TRUTHY = frozenset({"1", "true", "yes", "on"})

# How long shutdown may spend telling interrupted chats their work died. Sized
# under the supervisor's safe grace (`supervisor.SAFE_GRACE_S`) so the notices
# finish inside the window rather than being cut off by the SIGKILL that ends it.
SHUTDOWN_NOTICE_BUDGET_S = 8.0

# The startup canary: one real agent turn, judged by its reply.
CANARY_PROMPT = "Reply with exactly the word PONG and nothing else."
CANARY_TIMEOUT_S = 180.0
CANARY_DETAIL_LIMIT = 300


def _utc_now_iso() -> str:
    """The heartbeat's own timestamp format, so the dashboard parses one shape."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# Prepended to a resumed turn whose agent had already started before the daemon
# stopped. The turn is replayed rather than handed back, because somebody asked
# for the work and wants it done; this is what keeps the replay from silently
# repeating a push, a message, or a file write that already happened. Wrapped like
# SUGGESTIONS_TEMPLATE so the machine half never reads as the user's own words,
# and deliberately short on instructions: what "already done" looks like is the
# agent's judgement, not something this can enumerate.
RESUME_TEMPLATE = (
    "<cotf-resume>\n"
    "System note, not user text. A restart interrupted this turn while you were "
    "working on it, and you are picking it up again. Some of it may already be "
    "done. Check the current state before repeating anything that writes, sends, "
    "or publishes, then carry on and answer normally.\n"
    "</cotf-resume>"
)


def _session_tag(value: int | str | None) -> str | None:
    """The session discriminator as journaled text, or None for the base session.

    `_session_counters` holds an int for cron's bumps and a str for a token the
    frontend pinned. Stringifying both keeps one field on disk; 0 and None both
    mean "the base session", which needs nothing restored.
    """
    if not value:
        return None
    return str(value)


def _read_json_mapping(path: Path) -> dict:
    """A JSON mapping from disk, or an empty one.

    Never raises. The file is one an operator can hand-edit, and a typo in it
    must not cost a turn: a conversation that cannot read its pin runs on the
    configured agent, which is where it would have been anyway.
    """
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        logger.warning("model pins: %s is not a mapping", path)
        return {}
    return raw


def _pinned_fields(value: object) -> dict[str, str]:
    """The overridable fields of one stored entry, ignoring everything else.

    Anything unknown is dropped rather than kept, so a hand-edited key cannot
    reach `dataclasses.replace` and raise there, on the turn that read it.
    """
    if not isinstance(value, dict):
        return {}
    # `str(name)` rather than `name`: a dict narrowed from an `object` has no key
    # type, so its items arrive as `object` and the return type would follow.
    return {
        str(name): str(pinned)
        for name, pinned in value.items()
        if name in agent.OVERRIDABLE_FIELDS
    }


def _resume_prompt(entry: PendingTurn) -> str:
    """The text to replay for one pending turn.

    A turn that never reached an agent is replayed verbatim. One that had already
    started carries the resume note, so it can check what it already did instead
    of doing it twice.
    """
    if entry.phase != turns.DISPATCHED:
        return entry.text
    return f"{RESUME_TEMPLATE}\n\n{entry.text}"


def _suggestions_enabled() -> bool:
    """Live gate for the suggestions template. Read per turn, not at import."""
    return settings.get("COTF_SUGGESTIONS_ENABLED").lower() in _TRUTHY


def _extract_suggestions(body: str) -> tuple[str, list[str]]:
    """Split a reply into (visible text, suggestion labels).

    Every <suggestions> block is stripped from the visible body; the labels
    come from the last one, since the template tells the agent to end the
    reply with it. A reply that was only blocks gets a placeholder so
    frontends never send an empty message, and its labels are dropped —
    buttons with no reply above them are blind taps. The backends nudge a
    block-only reply before it ever reaches here, so this is the last resort.
    """
    matches = list(SUGGESTIONS_BLOCK_RE.finditer(body))
    if not matches:
        return body, []
    cleaned = strip_suggestions_blocks(body)
    if not cleaned:
        # The agent skipped its reply and emitted only the block. Drop the
        # labels too (a button without a reply carries no context) and log
        # so the frequency of the failure stays measurable. The text matches
        # the backends' own empty-reply fallback: naming the buttons here
        # would promise an affordance the line above just deleted.
        logger.warning("suggestions: reply body empty; dropping suggestion labels")
        return EMPTY_REPLY_NOTICE, []
    return cleaned, _parse_suggestion_block(matches[-1].group(1))


def _display_width(text: str) -> int:
    """Display columns of a label: two per East-Asian-wide character, one
    otherwise. Matches how Slack renders button text for CJK readers."""
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def _fit_label(label: str) -> str:
    """One option label at or under MAX_SUGGESTION_WIDTH display columns.

    The template asks the agent for 16 CJK / 32 ASCII characters, so this only
    bites on labels that ignore the ask. An ellipsis marks the cut, and the
    ellipsis is counted so the fitted label stays inside the cap."""
    if _display_width(label) <= MAX_SUGGESTION_WIDTH:
        return label
    keep = MAX_SUGGESTION_WIDTH - 1  # room for the ellipsis
    fitted: list[str] = []
    width = 0
    for char in label:
        char_width = 2 if unicodedata.east_asian_width(char) in "WF" else 1
        if width + char_width > keep:
            break
        fitted.append(char)
        width += char_width
    return "".join(fitted) + "…"


def _labels_from(data: object) -> list[str]:
    """Suggestion labels out of a parsed block payload (a list of strings)."""
    if not isinstance(data, list):
        return []
    return [
        _fit_label(str(item).strip())
        for item in data
        if isinstance(item, str) and item.strip()
    ]


def _parse_suggestion_block(raw: str) -> list[str]:
    """Turn the block's contents into labels: a JSON list first, a
    Python-style literal (single-quoted lists, trailing commas) as a lenient
    second, a markdown list as a third. Anything else yields nothing, and the
    caller shows no buttons for a malformed block rather than stale ones."""
    content = raw.strip()
    if content.startswith("```"):
        # The agent sometimes wraps the block in a code fence despite the
        # template; strip the fence and any "json" language tag.
        content = re.sub(r"^```[a-zA-Z]*\s*", "", content)
        content = re.sub(r"\s*```$", "", content).strip()
    items: list[str] = []
    try:
        items = _labels_from(json.loads(content))
    except json.JSONDecodeError:
        try:
            items = _labels_from(ast.literal_eval(content))
        except (ValueError, SyntaxError):
            for line in content.splitlines():
                match = re.match(r"^\s*[-*]\s+(.+?)\s*$", line)
                if match:
                    items.append(_fit_label(match.group(1)))
    return items[:MAX_SUGGESTIONS]


@dataclass(frozen=True)
class Turn:
    """One item of queued work for a chat.

    A compaction is queued as a turn rather than run inline so it inherits the
    whole per-turn lifecycle — the reaction, the live status ticker, `$stop`, and
    the event-log entry — and so it takes its place in FIFO order ahead of the
    message that triggered it.
    """

    text: str
    compact: bool = False
    # The `turns` journal entry this turn was recorded as, so the phase can be
    # advanced and the record dropped once the reply is posted. Empty for a turn
    # nothing journaled (a compaction, which is daemon maintenance rather than
    # somebody's message, and which the auto-compact gate re-queues by itself).
    journal_id: str = ""
    # A compaction the idle loop queued, not one somebody asked for. It runs
    # through the same queue, so a message arriving meanwhile waits behind it,
    # but it says nothing: the chat went quiet, and a reply out of nowhere
    # would read as the agent talking to itself.
    background: bool = False
    source_event: SourceEvent | None = None
    replayed: bool = False
    unmarked: bool = False


@dataclass(frozen=True)
class IdleReading:
    """What the idle loop knows about a chat's last turn."""

    # Monotonic time the turn ended. It errs late against the cache clock, which
    # starts at the request, so the loop compacts at worst a little after the
    # lead it was given, never before.
    ended_at: float
    context_tokens: int
    cache_ttl_s: int


class SessionEgress:
    """One CONNECT proxy, with its own grant store, per session.

    Per-session rather than one daemon-wide proxy for two reasons that are really
    the same reason:

    - **Attribution.** A CONNECT carries a hostname and nothing else, so a shared
      proxy cannot tell which of several concurrently running chats made it. The
      port is the only available label, so giving each session its own port is
      what lets the approval prompt land in the conversation that caused it.
    - **Grant scope.** A grant lives on an ApprovalBroker's store. Share the
      broker and approving a host in one chat silently authorizes it for every
      other chat and for cron. One store per session confines it.

    A session is (chat_id, session_uuid), so `/new` earns a fresh proxy and drops
    the previous session's grants rather than inheriting them.
    """

    def __init__(
        self,
        frontend: Frontend,
        *,
        ask: bool | None = None,
        global_budget: GlobalApprovalBudget | None = None,
    ) -> None:
        self._frontend = frontend
        # One ask budget for the whole daemon, shared with the route
        # and permission brokers: per-session limits do not bound the
        # operator. The composition root passes its single instance;
        # a directly-built manager gets its own rather than none.
        self._global_budget = global_budget or GlobalApprovalBudget()
        # False under `sandbox.egress: open`. None reads the setting for each
        # session's proxy, so an edit applies from the next turn; a fixed value
        # is for callers that decide it themselves.
        self._ask = ask
        self._proxies: dict[int, tuple[str, egress.EgressProxy]] = {}
        self._asks: dict[int, bool] = {}

    def _current_ask(self) -> bool:
        return sandbox.egress_asks() if self._ask is None else self._ask

    async def env_for(self, chat_id: int, session: str) -> dict[str, str]:
        """Proxy env for this session, starting a proxy the first time."""
        existing = self._proxies.get(chat_id)
        ask = self._current_ask()
        if (
            existing is not None
            and existing[0] == session
            and self._asks.get(chat_id) == ask
        ):
            return existing[1].proxy_env()
        if existing is not None:
            # Session changed under this chat, or sandbox.egress moved between
            # gated and open: the old grants died with the old proxy.
            await existing[1].stop()
            logger.info("egress: chat %s proxy replaced, grants dropped", chat_id)
        # Both the proxy and its grant store carry the chat label, so every gate
        # decision in the log names the conversation it belongs to. Without it two
        # concurrent chats reaching the same host are indistinguishable, and the
        # per-session confinement this class exists for cannot be verified.
        label = f"chat {chat_id}"
        approvals = ApprovalBroker(
            approvals_mod.gate_from_frontend(self._frontend, chat_id),
            policy=approvals_mod.ApprovalPolicy(never_ask=egress.never_ask_subjects()),
            label=label,
            global_budget=self._global_budget,
        )
        tunnel_ttl, tunnel_max_bytes = egress.configured_tunnel_limits()
        proxy = egress.EgressProxy(
            approvals,
            label=label,
            ask=ask,
            tunnel_ttl_seconds=tunnel_ttl,
            tunnel_max_bytes=tunnel_max_bytes,
            **egress.configured_session_limits(),
        )
        await proxy.start()
        self._proxies[chat_id] = (session, proxy)
        self._asks[chat_id] = ask
        logger.info(
            "egress: chat %s -> 127.0.0.1:%d (own grant store, session %s)",
            chat_id,
            proxy.port,
            session[:8],
        )
        return proxy.proxy_env()

    def begin_turn(self, chat_id: int, session: str) -> None:
        """Rotate this session's egress token for a new turn.

        The previous turn's token -- the one in the agent's env,
        transcript and any surviving child -- stops working, while the
        proxy, its port and its grant store survive.
        """
        existing = self._proxies.get(chat_id)
        if existing is not None and existing[0] == session:
            existing[1].rotate_token()

    def end_turn(self, chat_id: int, session: str) -> None:
        """Revoke the turn's egress token; no valid token between turns."""
        existing = self._proxies.get(chat_id)
        if existing is not None and existing[0] == session:
            existing[1].revoke_token()

    async def close_all(self) -> None:
        """Revoke every session's egress at once."""
        for _session, proxy in list(self._proxies.values()):
            await proxy.stop()
        self._proxies.clear()
        self._asks.clear()


class SessionPermissions:
    """One approval service, with its own grant store, per session.

    Mirrors SessionEgress, for the same two reasons: a grant must not leak into
    another chat, and the prompt has to land in the conversation that caused it.
    Separate from SessionEgress rather than folded into it because a deployment can
    run either without the other -- egress gating is COTF_SANDBOX, tool approvals
    are `permissions.mode`, and neither implies the other.
    """

    def __init__(
        self,
        frontend: Frontend,
        platform: str,
        brokerd_client: object = None,
        global_budget: GlobalApprovalBudget | None = None,
    ) -> None:
        self._frontend = frontend
        self._platform = platform
        # Shared with the egress and route brokers (see SessionEgress).
        self._global_budget = global_budget or GlobalApprovalBudget()
        # Privsep: approval判定/grant state in brokerd; cards stay here.
        self.brokerd_client = brokerd_client
        self._services: dict[int, tuple[str, permissions.PermissionService]] = {}
        # chat_id -> the service's request total as of the end of the last turn.
        # The guard needs a per-turn delta, not a lifetime count: a session that
        # asked once and then lost its gate would otherwise pass every later check
        # on the strength of that one early request.
        self._asked_before_turn: dict[int, int] = {}

    async def env_for(
        self,
        chat_id: int,
        session: str,
        workspace: Path,
        sender_id: str = "",
    ) -> dict[str, str]:
        """Approval env for this session, starting a service the first time."""
        resolved = permissions.configured()
        if not resolved.enabled:
            return {}
        existing = self._services.get(chat_id)
        if existing is not None and existing[0] == session:
            existing[1].session_id = session
            existing[1].sender_id = sender_id
            existing[1].workspace = workspace
            existing[1].update_timing(
                ttl_seconds=resolved.ttl_seconds,
                timeout_seconds=resolved.timeout_seconds,
            )
            return self._env(existing[1])
        if existing is not None:
            await existing[1].stop()
            # The replacement service starts its count at zero, so a stale
            # baseline here would make the first turn's delta negative.
            self._asked_before_turn.pop(chat_id, None)
            logger.info("permissions: chat %s session changed, grants dropped", chat_id)
        label = f"chat {chat_id}"
        service = permissions.PermissionService(
            broker=ApprovalBroker(
                approvals_mod.gate_from_frontend(self._frontend, chat_id),
                policies={"tool": approvals_mod.tool_policy()},
                timeout_seconds=resolved.timeout_seconds,
                label=label,
                global_budget=self._global_budget,
            ),
            workspace=workspace,
            ttl_seconds=resolved.ttl_seconds,
            label=label,
            tmux_session=permissions.tmux_session_name(
                self._platform, chat_id, session
            ),
            notify=self._notifier(chat_id),
            brokerd_client=self.brokerd_client,
            session_id=session,
            sender_id=sender_id,
        )
        await service.start()
        self._services[chat_id] = (session, service)
        logger.info(
            "permissions: chat %s -> 127.0.0.1:%d (own grant store, session %s, "
            "pane %s)",
            chat_id,
            service.port,
            session[:8],
            service.tmux_session,
        )
        return self._env(service)

    def _notifier(self, chat_id: int) -> Callable[[str], Awaitable[None]]:
        """How a permission service reaches the conversation it belongs to.

        A plain message rather than an approval card: these are reports of a gate
        that could not function, not questions, and offering buttons for something
        already decided would only invite a tap that does nothing.
        """

        async def send(text: str) -> None:
            await self._frontend.send(chat_id, Response(body=text))

        return send

    @staticmethod
    def _env(service: permissions.PermissionService) -> dict[str, str]:
        """What a spawned agent needs to reach this service.

        The pane name is published too, because claude-pty picks its own otherwise
        and the daemon has to know where an approval keystroke goes.
        """
        # agent_env shape: token-free endpoint URLs plus the session token
        # as its own variable (COTF_APPROVE_TOKEN). The sandbox passthrough
        # must name that variable or the shim inside the jail never sees it
        # and every decision 403s -- loudly, by design.
        return {
            **service.agent_env(),
            cotf_approve.REQUEST_TIMEOUT_ENV: str(service.broker.timeout_seconds + 5),
            permissions.TMUX_SESSION_ENV: service.tmux_session,
            **permissions.pty_env(),
        }

    def begin_turn(self, chat_id: int, session: str) -> None:
        """Rotate the permission token for a new turn (see
        `PermissionService.rotate_token`)."""
        existing = self._services.get(chat_id)
        if existing is not None and existing[0] == session:
            existing[1].rotate_token()
            # The brokers are rebuilt after an edit to what they bake in, and
            # the old brokerd stops; a service made before that follows along.
            existing[1].brokerd_client = self.brokerd_client

    def end_turn(self, chat_id: int, session: str) -> None:
        """Revoke the turn's permission token between turns."""
        existing = self._services.get(chat_id)
        if existing is not None and existing[0] == session:
            existing[1].revoke_token()

    def check_turn(self, chat_id: int, response: Response, backend: str) -> None:
        """Report a turn that used tools without the gate ever being asked.

        codex runs the command when its hook is untrusted or crashes, so that
        failure is invisible from the outside: the operator sees an ordinary turn
        and assumes it was supervised. Comparing the turn's own tool count against
        what the service was asked is the only place the two facts meet.

        Compares a per-turn delta rather than the service's lifetime total. With the
        total, a session that asked about one thing early and then lost its gate
        would pass every subsequent check forever on the strength of that one
        request -- which is the failure mode most worth catching, since a gate that
        never worked at all is far more likely to be noticed.
        """
        entry = self._services.get(chat_id)
        if entry is None:
            return
        total = entry[1].requests_seen
        asked_this_turn = total - self._asked_before_turn.get(chat_id, 0)
        self._asked_before_turn[chat_id] = total
        permissions.warn_if_ungated(
            permissions.gated_tool_calls(
                response.tool_counts,
                backend=backend,
                claude_mode=permissions.configured().claude_mode,
            ),
            asked_this_turn,
            backend=backend,
        )

    async def close_all(self) -> None:
        for _session, service in list(self._services.values()):
            await service.stop()
        self._services.clear()


@dataclass(eq=False)
class ServiceSet:
    """One build of the brokers, and how many running turns hold it."""

    broker: broker.Broker | None
    commands: commands.CommandBroker | None
    fingerprint: str
    leases: int = 0

    async def stop(self) -> None:
        if self.commands is not None:
            await self.commands.stop()
        if self.broker is not None:
            await self.broker.stop()


# The service set this turn started on, so its command token comes from and
# goes back to the broker that issued it even if a later turn swaps the set.
_TURN_SERVICES: ContextVar[ServiceSet | None] = ContextVar(
    "turn_services", default=None
)


class SandboxServices:
    """The chat daemon's sandbox services, built when a turn first needs them.

    `sandbox.mode` is live, so a daemon that started with every route `off` can
    receive a `jail` turn later. That turn must not spawn without the credential
    broker, the command broker and the egress manager, and a jail turn must not
    spawn across a boundary nobody verified. `ensure` builds what is missing
    under a lock and runs `sandbox.verify_boundary` before the first jail turn.
    Any failure refuses the turn rather than running it unprotected.

    Once built the services stay up until the daemon stops. A turn under `off`
    does not use them, and stopping them would race a turn that is starting.
    """

    def __init__(
        self,
        frontend: Frontend,
        global_budget: GlobalApprovalBudget,
        urls: dict[str, str],
        on_built: Callable[[SandboxServices], None] = lambda _services: None,
    ) -> None:
        self._frontend = frontend
        self._global_budget = global_budget
        self.urls = urls
        self._on_built = on_built
        self.egress: SessionEgress | None = None
        # The current set's brokers, kept in step with `_current` by `_install`.
        self.broker: broker.Broker | None = None
        self.commands: commands.CommandBroker | None = None
        self._current: ServiceSet | None = None
        # Replaced sets that a running turn still holds. Each stops when its
        # last turn ends.
        self._retired: list[ServiceSet] = []
        self._jail_verified = False
        self._lock = asyncio.Lock()

    def _install(self, held: ServiceSet) -> None:
        self._current = held
        self.broker, self.commands = held.broker, held.commands

    async def start(self, route_mode: str | None) -> None:
        """Build what the start-up routes need, as the daemon always did."""
        with sandbox_routes.use(route_mode, self.urls):
            fingerprint = sandbox_ops.services_fingerprint()
            built = await _start_sandbox(self._frontend, self._global_budget)
            self._install(ServiceSet(built[0], built[2], fingerprint))
            self.egress = built[1]
            self._jail_verified = sandbox.mode() == "jail"

    async def acquire(self, route_mode: str | None) -> ServiceSet | None:
        """Build what this turn needs, and hold that set until `release`.

        Raises `sandbox.SandboxUnavailable` when it cannot be built or verified.
        """
        await self.ensure(route_mode)
        held = self._current
        if held is not None:
            held.leases += 1
        return held

    async def release(self, held: ServiceSet | None) -> None:
        """Let go of a turn's set; a replaced set stops with its last turn."""
        if held is None:
            return
        held.leases -= 1
        await self._stop_idle()

    async def ensure(self, route_mode: str | None) -> None:
        """Make the services this turn's pinned mode needs exist.

        Raises `sandbox.SandboxUnavailable` when they cannot be built or verified.
        """
        if not self._missing():
            return
        async with self._lock:
            if not self._missing():
                return
            try:
                await self._build(route_mode)
            except Exception as exc:
                logger.exception(
                    "sandbox: services for a %s turn failed", sandbox.mode()
                )
                raise sandbox.SandboxUnavailable(str(exc)) from exc

    def _stale(self) -> bool:
        built = self._current
        return (
            built is not None
            and built.fingerprint != sandbox_ops.services_fingerprint()
        )

    def _missing(self) -> bool:
        if self._stale():
            return True
        if not sandbox.enabled():
            return False
        if self.commands is None:
            return True
        return sandbox.mode() == "jail" and not self._jail_verified

    async def _build(self, route_mode: str | None) -> None:
        with (
            sandbox_ops.restore_published_on_failure(self.urls),
            sandbox_routes.use(route_mode, self.urls),
        ):
            if self.commands is None or self._stale():
                await self._replace()
            else:
                await sandbox.verify_boundary()
            self._jail_verified = self._jail_verified or sandbox.mode() == "jail"

    async def _replace(self) -> None:
        """Build a fresh set from the file; turns already running keep theirs.

        Covers both a first build after a mode switch and a swap after an edit
        to what the brokers bake in (tools, accounts, the codex login route,
        policy shims). A failed build raises and leaves the running set alone.
        """
        fingerprint = sandbox_ops.services_fingerprint()
        built_broker, built_egress, built_commands = await _start_sandbox(
            self._frontend, self._global_budget
        )
        if self._current is not None:
            self._retired.append(self._current)
            logger.info("sandbox: services rebuilt after a settings edit")
        self._install(ServiceSet(built_broker, built_commands, fingerprint))
        # Per-chat proxies and their grants do not depend on what changed.
        self.egress = self.egress or built_egress
        await self._stop_idle()
        self._on_built(self)

    async def _stop_idle(self) -> None:
        idle = [held for held in self._retired if held.leases <= 0]
        self._retired = [held for held in self._retired if held.leases > 0]
        for held in idle:
            await sandbox_ops.stop_replaced(held.stop)

    async def stop(self) -> None:
        """Revoke every route out of the sandbox at once."""
        if self.egress is not None:
            await self.egress.close_all()
        held_sets = [*self._retired, self._current]
        self._retired = []
        for held in held_sets:
            if held is not None:
                await held.stop()


class Orchestrator:
    # Class-level empties, so an instance built without __init__ (as some tests
    # do) still reads "no hooks" rather than failing on a missing attribute.
    _intake = extensions.Hooks()
    _recovery = extensions.Hooks()

    def __init__(
        self,
        frontend: Frontend,
        platform: str,
        event_log: EventLog | None = None,
        egress_manager: SessionEgress | None = None,
        permissions_manager: SessionPermissions | None = None,
        command_broker: commands.CommandBroker | None = None,
        alert_sink: Any | None = None,
        intake: extensions.Hooks | None = None,
        recovery: extensions.Hooks | None = None,
        sandbox_services: SandboxServices | None = None,
    ) -> None:
        # None when no alert target is configured: failures stay in the log.
        self._alert_sink = alert_sink
        # Deployment hooks (`extensions:` in config.yaml). Empty unless configured,
        # and every call site below checks for that before doing anything new.
        self._intake = intake or extensions.Hooks()
        self._recovery = recovery or extensions.Hooks()
        self._recovery_lock = asyncio.Lock()
        # The frontend's message handler can fail while the daemon stays up and
        # its heartbeat stays fresh. These are the only record of that state.
        self._handler_failures = 0
        self._last_handler_error: dict[str, str] | None = None
        self._last_handled_at: str | None = None
        self._last_handler_alert_at: float | None = None
        self._canary: dict[str, Any] | None = None
        # None when sandboxing is off: no proxy, no per-session env, and the
        # spawn sites behave exactly as they did before any of this existed.
        self._egress = egress_manager
        # None when approvals are off, which keeps the spawn env untouched.
        self._permissions = permissions_manager
        # Daemon-wide service, but each turn receives a token bound to its own
        # workspace before the backend process is spawned.
        self._commands = command_broker
        self._sandbox_urls: dict[str, str] = {}
        # The daemon's lazily built set. When present, a turn makes sure the
        # services its mode needs exist before it spawns (see `_acquire_sandbox`).
        self._services = sandbox_services
        if sandbox_services is not None:
            self._sandbox_urls = sandbox_services.urls
            self._sync_services()
        self._frontend = frontend
        self._platform = platform
        self._running: dict[int, asyncio.Task] = {}
        # Session discriminator per chat: cron bumps an int via
        # reset_session; telegram /new pins a string token via set_session_token.
        # Either feeds session_uuid's `{chat_id}-{value}` tag.
        self._session_counters: dict[int, int | str] = {}
        self._queues: dict[int, asyncio.Queue[Turn]] = {}
        # Chats with a compaction already queued, for coalescing: a
        # second compaction behind the first compacts an already-short
        # context at full price. Discarded when the queued compaction
        # starts (a new one may then queue behind the running pass)
        # and on abort.
        self._queued_compacts: set[int] = set()
        # What a conversation pinned with `$model`: a field of `AgentProfile` to
        # its value, for the fields that differ from config.yaml. Empty means the
        # conversation runs on the configured agent. Read from disk on first use
        # rather than here, for the reason `_journal` gives: DATA_DIR is a module
        # constant, so a path read in `__init__` cannot see a later redirect.
        self._model_overrides: dict[int, dict[str, str]] = {}
        self._models_loaded = False
        # Last turn's prompt size and window per chat, for the auto-compact gate.
        # Only pty mode populates it; elsewhere the gate never has a reading and
        # so never fires.
        self._context: dict[int, tuple[int, int]] = {}
        # None means use the live setting. Tests and embedders may assign an
        # explicit threshold through the compatibility property below.
        self._auto_compact_pct_override: int | None = None
        # Chats whose last turn finished with a reading, for the idle loop. In
        # memory only: after a restart the on-return gate above still covers a
        # chat that went quiet before it.
        self._idle: dict[int, IdleReading] = {}
        # Chats with an idle compaction queued or running, to hold the cap.
        self._background: set[int] = set()
        self._event_log = event_log if event_log is not None else EventLog()
        # chat_id -> {identifier, started_at_monotonic, session_uuid}.
        # Populated at dispatch, cleared on completion. Drives the heartbeat
        # `running_jobs` slot consumed by the TUI's Active AI jobs pane.
        self._in_flight: dict[int, dict] = {}
        # Restart-required config fields already reported. Compared as a set rather
        # than a flag so a second edit is reported too, and reverting one clears it.
        self._restarts_reported: tuple[str, ...] = ()
        # Live settings already reported as weakened since startup, de-duplicated
        # the same way and independently: the two notices have opposite tense
        # (not yet in effect vs already in effect) and must not swallow each
        # other when both fire on one edit.
        self._weakening_reported: tuple[str, ...] = ()
        # Whether the interruption notices already went out. Shutdown happens in
        # two steps from two places (see notify_interrupted), and a person told
        # twice that their turn died would go looking for two lost turns.
        self._interruptions_sent = False

    @property
    def _journal(self) -> TurnJournal:
        """Pending turns, on disk, written before a turn can run. This is what
        makes a stop recoverable at all: everything above it is in memory.

        Resolved per call rather than held from construction, for the reason
        `supervisor._last_running_file` gives: DATA_DIR is a module constant, so a
        path captured in `__init__` cannot see a later redirection of it. Cheap,
        because a journal is a path and nothing else.
        """
        return TurnJournal(DATA_DIR / "state" / f"{self._platform}.turns.json")

    def session_uuid(self, chat_id: int) -> str:
        counter = self._session_counters.get(chat_id, 0)
        tag = f"{chat_id}" if counter == 0 else f"{chat_id}-{counter}"
        return str(uuid5(NAMESPACE_URL, tag))

    def reset_session(self, chat_id: int) -> None:
        # Cron uses an int counter here; telegram pins a str token via
        # set_session_token. Only the int form is bumped (different chat_id
        # spaces), so coerce defensively to keep the +1 well-typed.
        current = self._session_counters.get(chat_id, 0)
        self._session_counters[chat_id] = (
            current if isinstance(current, int) else 0
        ) + 1
        self._forget_context(chat_id)

    def set_session_token(self, chat_id: int, token: str) -> None:
        """Pin the session discriminator to a token the frontend minted, so the
        session UUID matches the frontend's workspace suffix (telegram's /new
        uses a unique timestamp token). The tag formatting in session_uuid
        accepts a string just as it does cron's integer counter, which
        reset_session still bumps."""
        self._session_counters[chat_id] = token
        self._forget_context(chat_id)

    def _forget_context(self, chat_id: int) -> None:
        """Drop this chat's context reading because its session changed.

        The reading is keyed by chat, but it describes a *session* — and both
        callers above repoint a chat at a fresh one. Cron does this
        before every fire, so without this a big reading from the last fire would
        survive into the next and queue a compaction against a session that has
        nothing in it yet.
        """
        self._context.pop(chat_id, None)
        self._idle.pop(chat_id, None)

    def _fold_legacy_workspace(
        self, chat_id: int, workspace: Path, session: str
    ) -> None:
        """Move this session out of the per-thread directory it had before
        workspaces were shared, if that directory is still there.

        Before `mkdir`, so a migration that cannot run leaves the old directory
        exactly as it was. Never raises: a turn must run whether or not its
        history could be carried over.
        """
        legacy = self._frontend.legacy_workspace(chat_id)
        if legacy is None:
            return
        try:
            old = workspace_path(legacy.name, DATA_DIR)
        except ValueError as exc:
            logger.warning("legacy workspace name refused: %s", exc)
            return
        try:
            migration.migrate_thread(old, workspace, [session], legacy.thread_key)
        except Exception:
            logger.exception("legacy workspace %s not migrated", old)

    def is_busy(self, chat_id: int) -> bool:
        return chat_id in self._running and not self._running[chat_id].done()

    def queue_size(self, chat_id: int) -> int:
        queue = self._queues.get(chat_id)
        return queue.qsize() if queue else 0

    async def abort(self, chat_id: int) -> bool:
        """Stop the in-flight turn for a chat and drop anything queued behind it.

        Cancelling the drain task raises CancelledError into the awaited
        agent.run; the backend's exec finally reaps the whole process tree
        (spawned with start_new_session), so the agent CLI and its tool
        subprocesses die together instead of orphaning. Returns whether a turn
        was actually running.
        """
        self._queued_compacts.discard(chat_id)
        # Work an intake hook holds outside the queue is stopped too.
        held = self._intake.cancel(chat_id)
        for ident in held:
            self._journal.forget(ident)
        queue = self._queues.get(chat_id)
        if queue is not None:
            while not queue.empty():
                try:
                    dropped = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                # Somebody asked for this to stop, so it is not pending work the
                # next start should resume. Without this, `$stop` would come back
                # to haunt them after a restart.
                self._journal.forget(dropped.journal_id)
        task = self._running.get(chat_id)
        if task is None or task.done():
            return bool(held)
        logger.info("abort: chat_id=%s cancelling in-flight turn", chat_id)
        running = self._in_flight.get(chat_id) or {}
        self._journal.forget(running.get("journal_id", ""))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True

    async def on_message(
        self,
        chat_id: int,
        text: str,
        *,
        source_event: SourceEvent | None = None,
        unmarked: bool = False,
    ) -> None:
        logger.debug("on_message: chat_id=%s text=%s", chat_id, logs.redact(text))
        claimed = not self._intake.empty and self._intake.claim(
            chat_id, text, self._frontend.route_for(chat_id)
        )
        if not claimed and self._due_for_compaction(chat_id):
            # Ahead of the message, not during the idle window before it. An idle
            # thread may never be spoken to again, and compacting one that isn't
            # pays a full-context pass for nothing. Waiting until someone
            # actually comes back costs them this turn's latency and saves every
            # turn after it. `idle_compact_loop` is the exception, and only inside
            # the cache lifetime, where the same pass reads the context cached.
            logger.info("on_message: chat_id=%s auto-compacting first", chat_id)
            await self._enqueue(chat_id, Turn("", compact=True, unmarked=True))
        await self._enqueue(
            chat_id, Turn(text, source_event=source_event, unmarked=unmarked)
        )

    async def on_compact(self, chat_id: int) -> None:
        """Queue a compaction for this chat. Runs in FIFO order like any turn.

        Unmarked: `$compact` returns before its message joins the pending queue,
        so a marked start would take the next message's reaction and its
        reply-suppression flag, and a silent sender's reply would be posted.
        """
        await self._enqueue(chat_id, Turn("", compact=True, unmarked=True))

    def current_profile(
        self, chat_id: int, *, persist: bool = False
    ) -> agent.AgentProfile:
        """The agent configuration this conversation runs on.

        The resolved base configuration with the account selection and whatever
        this conversation pinned on top, which is the one answer a turn, a
        compaction, and a `$model` report all read. Raises ValueError on a
        configuration that does not resolve, exactly as `agent.resolve_profile`
        does: the caller that can tell somebody is the one that should catch it.

        Layered in this order, each on top of the last: the global `agent:`
        block, or the named profile `agent.channel_profiles` maps this channel
        to; then the account selection; then this conversation's `$model` pin,
        so a pin made in a mapped channel still wins.
        """
        from claude_on_the_fly import accounts

        channel, user = self._frontend.account_subjects(chat_id)
        profile = agent.resolve_profile(agent.channel_profile(self._platform, channel))
        chosen = accounts.selection(
            self._platform,
            self.session_uuid(chat_id),
            profile.backend,
            channel,
            user,
            persist=persist,
        )
        profile = accounts.apply_profile(profile, chosen.account)
        if chosen.pool:
            profile = replace(profile, account_pool=chosen.pool)
        return agent.apply_override(profile, self._overrides(chat_id))

    def on_model(self, chat_id: int, tokens: list[str]) -> str:
        """Apply a `$model` request and return the reply to post for it.

        Returns the text instead of sending it, because the frontends post it
        differently and neither owns the grammar. A refusal changes nothing: the
        reply says why, and the conversation keeps the model it had.
        """
        try:
            profile = self.current_profile(chat_id)
            channel, _ = self._frontend.account_subjects(chat_id)
            channel_profile = agent.channel_profile(self._platform, channel)
        except ValueError as exc:
            return _public_error(
                "I cannot read the agent configuration, so I changed nothing", exc
            )

        result = model_command.parse(tokens, profile)
        if isinstance(result, model_command.Refusal):
            return result.text
        if isinstance(result, model_command.Report):
            return model_command.describe(
                profile,
                pinned=bool(self._overrides(chat_id)),
                channel_profile=channel_profile,
            )

        self._apply_model_change(chat_id, result.values)
        return model_command.ack(self.current_profile(chat_id), note=result.note)

    def _apply_model_change(self, chat_id: int, values: dict[str, str | None]) -> None:
        """Store one command's fields, and drop the reading they invalidate.

        The cached context reading describes the model that produced it, and a
        different model may have a different window. Dropping it is what stops
        the auto-compact gate from thresholding against a window this model does
        not have; `_run_compaction` drops it for the same reason.
        """
        overrides = self._overrides(chat_id)
        for field, value in values.items():
            if value is None:
                overrides.pop(field, None)
            else:
                overrides[field] = value
        if overrides:
            self._model_overrides[chat_id] = overrides
        else:
            # Nothing is pinned any more, so the store keeps no empty entry that
            # would claim otherwise.
            self._model_overrides.pop(chat_id, None)
        self._forget_context(chat_id)
        self._save_model_overrides()

    def _overrides(self, chat_id: int) -> dict[str, str]:
        """This conversation's pinned fields, as a dict the caller may mutate."""
        self._load_model_overrides()
        return self._model_overrides.get(chat_id, {})

    @property
    def _model_store(self) -> Path:
        """Where pins are kept. Resolved per call, for the reason `_journal` is."""
        return DATA_DIR / "state" / f"{self._platform}.models.json"

    def _load_model_overrides(self) -> None:
        """Read the pins once for this process's lifetime.

        Once, not per turn: only this process writes the file, so a read on every
        turn would be a stat per message for an answer nothing else can change.
        """
        if self._models_loaded:
            return
        self._models_loaded = True
        for key, value in _read_json_mapping(self._model_store).items():
            fields = _pinned_fields(value)
            if not fields:
                continue
            try:
                self._model_overrides[int(key)] = fields
            except (TypeError, ValueError):
                logger.warning("model pins: %r is not a chat id", key)

    def _save_model_overrides(self) -> None:
        """Write the pins, best effort.

        A conversation that cannot record its pin still runs on it for the rest
        of this process's life, so a failed write is logged rather than raised:
        it costs the pin at the next restart, not the turn that asked for it.
        """
        path = self._model_store
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self._model_overrides, sort_keys=True))
        except OSError:
            logger.exception("model pins: could not write %s", path)

    def _journal_turn(self, chat_id: int, turn: Turn, *, replays: int = 0) -> Turn:
        """Record a turn as pending and return it carrying its journal id.

        Before the queue, not after: a record written after the turn could run is
        a record that does not exist for the crash it was meant to survive.

        A compaction is not journaled. It is daemon maintenance with no text, so
        replaying it would answer nobody and offering it back would show an empty
        prompt; the auto-compact gate re-queues one when the next message arrives.
        A replay already has a reserved record; preserve its id and source data.
        """
        if turn.compact or turn.journal_id:
            return turn
        route = self._frontend.route_for(chat_id)
        if turn.unmarked:
            route = dict(route, unmarked=True)
            route.pop("message_ts", None)
            route.pop("suppress_reply", None)
        entry = PendingTurn(
            chat_id=chat_id,
            text=turn.text,
            route=route,
            session=_session_tag(self._session_counters.get(chat_id)),
            compact=turn.compact,
            turn_id=new_turn_id(),
            recorded_at=time.time(),
            replays=replays,
            source_event=turn.source_event,
        )
        self._journal.record(entry)
        try:
            self._intake.after_record(entry)
        except BaseException:
            # Refused before it was queued: leave no record for a restart to
            # replay past the check that just refused it.
            self._journal.forget(entry.turn_id)
            raise
        return replace(turn, journal_id=entry.turn_id)

    async def _enqueue(self, chat_id: int, turn: Turn, *, replays: int = 0) -> bool:
        """Queue one turn; False when refused/coalesced at the cap.

        The cap is checked before journaling, so a refused message
        leaves no journal record to resurrect after a restart, and the
        sender is told rather than left watching a queue that will
        never reach their message. Compactions coalesce instead of
        refusing: the queued one already does the work. Replayed
        turns bypass the cap (accepted before the restart) and wait
        for room if the queue is full, with the drain ensured running
        so the wait cannot deadlock.
        """
        queue = self._queues.get(chat_id)
        if queue is None:
            queue = self._queues[chat_id] = asyncio.Queue(maxsize=MAX_QUEUED_TURNS)
        if turn.compact and not turn.replayed:
            if chat_id in self._queued_compacts:
                logger.info(
                    "enqueue: chat_id=%s compaction already queued, coalescing",
                    chat_id,
                )
                return False
            if queue.qsize() >= MAX_QUEUED_TURNS:
                # No room and nothing to coalesce into: dropping the
                # compaction is safe (the on-return gate re-queues it),
                # raising QueueFull into the caller is not.
                logger.info(
                    "enqueue: chat_id=%s queue full, dropping compaction",
                    chat_id,
                )
                return False
        elif not turn.replayed and queue.qsize() >= MAX_QUEUED_TURNS:
            logger.warning(
                "enqueue: chat_id=%s queue full (%d), refusing turn",
                chat_id,
                queue.qsize(),
            )
            try:
                await self._frontend.send(
                    chat_id,
                    Response(
                        body=(
                            f"I already have {MAX_QUEUED_TURNS} messages "
                            "queued for this chat, so I did not queue that "
                            "one. Send it again once the queue drains, or "
                            "$stop to clear it."
                        )
                    ),
                )
            except Exception:
                logger.exception(
                    "enqueue: could not tell chat_id=%s its turn was refused",
                    chat_id,
                )
            return False
        turn = self._journal_turn(chat_id, turn, replays=replays)
        if turn.compact:
            self._queued_compacts.add(chat_id)
        if queue.full():
            # Only a replay can reach here (the cap above refused the
            # rest). Make sure a drain is consuming before waiting.
            if not self.is_busy(chat_id):
                self._running[chat_id] = asyncio.create_task(self._drain(chat_id))
            await queue.put(turn)
        else:
            queue.put_nowait(turn)
        if self.is_busy(chat_id):
            queued = queue.qsize()
            logger.debug("enqueue: chat_id=%s busy, queued=%s", chat_id, queued)
            if not turn.unmarked:
                await self._frontend.notify_queued(chat_id, queued)
        else:
            logger.debug("enqueue: chat_id=%s starting drain", chat_id)
            self._running[chat_id] = asyncio.create_task(self._drain(chat_id))
        return True

    def _due_for_compaction(self, chat_id: int) -> bool:
        """Whether this chat's last turn left the context over the threshold.

        Consumes the reading, so two messages arriving back to back queue one
        compaction rather than two — the second would find nothing to compact and
        bill a full-context pass to be told so.
        """
        threshold = self._auto_compact_pct
        if not threshold:
            return False
        reading = self._context.get(chat_id)
        if reading is None:
            return False
        tokens, window = reading
        if window <= 0:
            return False
        pct = tokens * 100 / window
        if pct < threshold:
            return False
        self._context.pop(chat_id, None)
        logger.info(
            "auto-compact: chat_id=%s context %.0f%% (%s/%s) >= %s%%",
            chat_id,
            pct,
            tokens,
            window,
            threshold,
        )
        return True

    @property
    def _auto_compact_pct(self) -> int:
        if self._auto_compact_pct_override is not None:
            return self._auto_compact_pct_override
        return _auto_compact_pct()

    @_auto_compact_pct.setter
    def _auto_compact_pct(self, value: int) -> None:
        self._auto_compact_pct_override = value

    async def _drain(self, chat_id: int) -> None:
        queue = self._queues[chat_id]
        try:
            while True:
                try:
                    turn = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if turn.compact:
                    self._queued_compacts.discard(chat_id)
                try:
                    await self._process(chat_id, turn)
                except Exception as exc:
                    # One intake/adapter failure must not strand later messages.
                    # Park instead of blindly retrying possibly completed writes.
                    logger.exception(
                        "turn failed: chat_id=%s turn=%s", chat_id, turn.journal_id
                    )
                    entry = next(
                        (
                            item
                            for item in self._journal.pending()
                            if item.turn_id == turn.journal_id
                        ),
                        None,
                    )
                    if entry is not None and await self._intake_owns_failure(
                        entry, exc
                    ):
                        continue
                    if entry is not None:
                        parked = self._journal.park(entry)
                        if parked:
                            self._journal.forget(entry.turn_id)
                        try:
                            await self._frontend.retire_failed_turn(
                                chat_id, entry.route
                            )
                        except Exception:
                            logger.exception(
                                "turn failed: could not retire source markers"
                            )
                        if parked:
                            await self._offer_back(entry)
        finally:
            if self._running.get(chat_id) is asyncio.current_task():
                self._running.pop(chat_id, None)

    async def _intake_owns_failure(self, entry: PendingTurn, exc: Exception) -> bool:
        """Whether an intake hook took over this failed turn's outcome."""
        if self._intake.empty:
            return False

        def park() -> bool:
            parked = self._journal.park(entry)
            if parked:
                self._journal.forget(entry.turn_id)
            return parked

        return await self._intake.on_failure(entry, exc, park)

    async def _typing_loop(self, chat_id: int) -> None:
        while True:
            await self._frontend.send_typing(chat_id)
            await asyncio.sleep(4)

    async def _report_config_restarts(self, chat_id: int) -> None:
        """Name config edits this turn will not honour, and weakenings it will.

        Checked per turn. Two notices, opposite tense: a restart-required
        edit is *not* in effect (`settings.check_reload`), while a weakened
        live setting already is (`settings.check_weakening`) -- saving the
        file was enough, which is exactly why it needs naming. Each is
        reported once per distinct set and de-duplicated independently, so
        one edit that does both sends both, and reverting either clears only
        its own.

        The restart notice goes into the conversation the turn came from: it
        names a field, not a posture. The weakening goes to the operator's
        alert target instead. Whoever sends the next message triggers the
        check, and with `allowed_senders: "*"` that is anyone in the
        workspace; the notice names the security posture (`sandbox.mode:
        jail -> off`), and the operator must be the one who sees it. With no
        alert target it is logged only.

        Chat turns only: the caller skips background turns, and the cron /
        jobs processes never run this check, so a weakening that only ever
        serves those is not announced there -- the warning below lands in
        this daemon's log when a chat turn next runs, and nowhere else.
        Wiring the worker side is deliberately not done here.

        Frontend failures are swallowed on purpose. A missed notice is a worse log
        line; an exception here would kill the drain task with turns still queued.
        """
        changed = settings.check_reload()
        if changed != self._restarts_reported:
            self._restarts_reported = changed
            if changed:
                logger.warning(
                    "settings: %s changed in %s and needs a daemon restart "
                    "to take effect",
                    ", ".join(changed),
                    settings.operator_settings(),
                )
                body = (
                    f"Config change to {', '.join(changed)} needs a restart. "
                    f"The rest of {settings.FILENAME} is picked up on its own, "
                    "but this part is read once at startup, so this turn and "
                    "the ones after it still run the old value."
                )
                try:
                    await self._frontend.send(chat_id, Response(body=body))
                except Exception:
                    logger.exception(
                        "settings: could not report the restart-required change"
                    )
        weakened = settings.check_weakening()
        if weakened != self._weakening_reported:
            self._weakening_reported = weakened
            if weakened:
                logger.warning(
                    "settings: weakened since startup in %s: %s",
                    settings.operator_settings(),
                    "; ".join(weakened),
                )
                body = (
                    f"Config change weakened live settings: "
                    f"{'; '.join(weakened)}. Unlike a restart-required "
                    "change, this is already in effect -- this turn and the "
                    "ones after it run the weaker value, no restart needed. "
                    f"Edit {settings.FILENAME} back to restore the startup "
                    "posture."
                )
                await self._alert_operator("config weakened", body)

    async def _process(self, chat_id: int, turn: Turn) -> None:
        # The status spans account setup too. A setup failure that skipped the
        # start left this message in the frontend's queue, and the next turn's
        # start then marked the wrong message. A stop can land while the start
        # waits on Slack, so the start sits inside the `try` as well.
        try:
            if not turn.background:
                if turn.unmarked:
                    await self._frontend.notify_unmarked_start(chat_id)
                else:
                    await self._frontend.notify_start(chat_id)
            policy = sandbox_routes.policy()
            channel, _ = self._frontend.account_subjects(chat_id)
            mode = policy.chat(self._platform, channel)
            target = (self._platform, channel)
            with sandbox_routes.use(mode, self._sandbox_urls, target=target):
                if sandbox_ops.paused(target):
                    self._journal.forget(turn.journal_id)
                    sandbox_ops.failure("paused", sandbox_routes.turn())
                    if not turn.background:
                        await self._frontend.send(
                            chat_id,
                            Response(
                                body="This workload is paused by the operator. Please retry after it resumes."
                            ),
                        )
                    return
                await self._process_sandboxed(chat_id, turn, mode)
        finally:
            if not turn.background:
                await self._frontend.notify_complete(chat_id)

    async def _process_sandboxed(
        self, chat_id: int, turn: Turn, route_mode: str | None
    ) -> None:
        """Pin this turn's sandbox settings, build what they need, then run it.

        A broken mode or a sandbox that cannot be set up refuses the turn.
        """
        try:
            sandbox_token = sandbox.pin_turn()
        except sandbox.SandboxModeError as exc:
            await self._refuse_unsandboxed(chat_id, turn, exc)
            return
        try:
            held = await self._acquire_sandbox(route_mode)
        except sandbox.SandboxUnavailable as exc:
            sandbox.reset_turn(sandbox_token)
            await self._refuse_unsandboxed(chat_id, turn, exc)
            return
        services_token = _TURN_SERVICES.set(held)
        try:
            logger.info(
                "chat: platform=%s chat=%s sandbox=%s",
                self._platform,
                chat_id,
                sandbox.mode(),
            )
            await self._process_with_account(chat_id, turn)
        finally:
            _TURN_SERVICES.reset(services_token)
            sandbox.reset_turn(sandbox_token)
            await self._release_sandbox(held)

    async def _refuse_unsandboxed(
        self, chat_id: int, turn: Turn, exc: Exception
    ) -> None:
        """Refuse a turn whose sandbox cannot be set up, rather than run it bare."""
        logger.error("chat %s: turn refused, sandbox unavailable: %s", chat_id, exc)
        self._journal.forget(turn.journal_id)
        sandbox_ops.failure("unavailable", sandbox_routes.turn())
        if turn.background:
            return
        await self._frontend.send(
            chat_id,
            Response(
                body=(
                    "The sandbox for this chat could not be set up, so this turn "
                    "did not run. The operator can see why in the daemon log."
                )
            ),
        )

    def _sync_services(self) -> None:
        services = self._services
        assert services is not None  # callers check first
        # Egress is only ever from None to built. A turn's command broker comes
        # from the set it holds (`_turn_commands`), never from this attribute.
        self._egress = services.egress or self._egress
        self._commands = services.commands

    async def _acquire_sandbox(self, route_mode: str | None) -> ServiceSet | None:
        """Build what this turn's pinned sandbox mode needs and hold it, or raise."""
        if self._services is None:
            return None
        held = await self._services.acquire(route_mode)
        self._sync_services()
        return held

    async def _release_sandbox(self, held: ServiceSet | None) -> None:
        if self._services is not None:
            await self._services.release(held)

    def _turn_commands(self) -> commands.CommandBroker | None:
        """The command broker of the set this turn holds."""
        held = _TURN_SERVICES.get()
        return held.commands if held is not None else self._commands

    async def _process_with_account(self, chat_id: int, turn: Turn) -> None:
        from claude_on_the_fly import accounts

        try:
            profile = self.current_profile(chat_id, persist=True)
            account = accounts.for_profile(profile)
            with accounts.use(account, mode=profile.mode):
                workspace = workspace_path(
                    self._frontend.workspace_name(chat_id), DATA_DIR
                )
                accounts.prepare(workspace)
        except (accounts.AccountError, OSError) as exc:
            logger.error("account selection failed: %s", exc)
            self._journal.forget(turn.journal_id)
            await self._frontend.send(
                chat_id, Response(body=_public_error("Account selection failed", exc))
            )
            return
        # Outside the try: TimeoutError is an OSError, and a turn that fails
        # after selection belongs to _drain, which parks it for recovery. Caught
        # here, it would read as a selection failure and lose its journal entry.
        with accounts.use(account, mode=profile.mode):
            await self._process_turn(chat_id, turn, profile)

    async def _intake_dispatched(self, chat_id: int, turn: Turn) -> bool:
        """Offer a queued turn to the intake hooks; True when one took it.

        "pending" keeps the journal entry for the hook's own recovery; "done"
        forgets it. Either way no agent runs here. The route is the journaled
        one, or None when the entry is gone, which a hook may refuse.
        """
        if self._intake.empty or turn.compact:
            return False
        route = next(
            (e.route for e in self._journal.pending() if e.turn_id == turn.journal_id),
            None,
        )
        taken = await self._intake.dispatch(chat_id, turn, route)
        if taken is None:
            return False
        self._journal.mark_dispatched(turn.journal_id)
        if taken == "done":
            self._journal.forget(turn.journal_id)
        return True

    async def _process_turn(
        self, chat_id: int, turn: Turn, profile: agent.AgentProfile
    ) -> None:
        if await self._intake_dispatched(chat_id, turn):
            return
        text = turn.text
        # Before any of this turn's setup: from here on an agent may start, and a
        # turn that started is never replayed automatically. Marking early errs
        # toward offering it back rather than repeating side effects, which is the
        # safe direction for the few milliseconds of difference.
        self._journal.mark_dispatched(turn.journal_id)
        if turn.journal_id:
            text += self._intake.prompt_suffix(turn.journal_id)
        interrupted = False
        # Any turn replaces the idle reading: a normal one records a fresh one
        # when it ends, and a compaction leaves nothing left to compact.
        self._idle.pop(chat_id, None)
        if not turn.background:
            # Not into a chat nobody is in: the notice would land in whichever
            # quiet chat the loop picked and never reach the operator.
            await self._report_config_restarts(chat_id)
        workspace = workspace_path(self._frontend.workspace_name(chat_id), DATA_DIR)
        session = self.session_uuid(chat_id)
        # Resolved once per turn, before anything can report on it, so the event
        # rows, the dashboard row, the approval check and the run itself cannot
        # disagree about which agent this turn used. Resolving here rather than
        # inside the try is deliberate: a configuration that does not resolve
        # already failed on this line before this change, when the dispatch event
        # called `current_backend_key()` for the same answer.
        logger.info(
            "account: platform=%s chat=%s backend=%s account=%s",
            self._platform,
            chat_id,
            profile.backend,
            profile.account or "daemon default",
        )
        self._fold_legacy_workspace(chat_id, workspace, session)
        workspace.mkdir(parents=True, exist_ok=True)
        # Contained creation: memory/ and outbox/ live in the agent-writable
        # workspace, so a planted symlink at either name must fail closed
        # rather than redirect daemon writes outside the workspace.
        agent.ensure_contained_dir(workspace, WORKSPACE_MEMORY_DIRNAME)
        outbox: Path | None = None
        if self._platform in agent.ATTACHMENT_PLATFORMS:
            outbox = agent.ensure_contained_dir(
                workspace, agent.OUTBOX_DIRNAME, session
            )
        agent.ensure_persona(workspace, self._frontend.persona_source(chat_id))
        identifier = self._frontend.workspace_name(chat_id)
        logger.debug(
            "process: chat_id=%s workspace=%s session=%s", chat_id, workspace, session
        )

        self._event_log.append(
            EVENT_DISPATCHED,
            source=self._platform,
            backend=current_backend_key(profile),
            identifier=identifier,
            workspace=workspace,
            session_uuid=session,
        )
        self._in_flight[chat_id] = {
            "identifier": identifier,
            # The agent this turn runs on, so the dashboard row names the model a
            # pinned conversation actually uses rather than the daemon's default.
            "backend": current_backend_key(profile),
            # Same identifier with the conversation's human name on the end,
            # for the dashboard row. Resolved here rather than in the TUI,
            # which has no way to ask Slack what C09AB… is called.
            "label": self._frontend.display_label(chat_id),
            "started_at_monotonic": time.monotonic(),
            "session_uuid": session,
            # So `abort` can drop the journal entry of the turn it cancels: a
            # stop somebody asked for is not work to resume later.
            "journal_id": turn.journal_id,
        }

        # Startup notification performs frontend I/O and is therefore a
        # cancellation point. Keep it inside the lifecycle try/finally so an
        # abort while it is in progress still clears the in-flight slot and
        # any partially-applied frontend status/reaction.
        typing_task: asyncio.Task | None = None
        sender_token = None
        permissions_token = None
        turn_gated = False
        env_token = None
        relay: sandbox.SessionRelay | None = None
        command_token: str | None = None
        turn_commands: commands.CommandBroker | None = None
        pane: tmux.Pane | None = None
        interim: InterimProgress | None = None
        # Set only once the agent answered. A failed or stopped turn keeps its
        # progress message, because it is the last thing the agent was doing.
        answered = False
        sink_token = None
        try:
            # Point this turn's agent at its own egress proxy. Set here rather
            # than passed down because the spawn is several frames below, inside
            # a backend; asyncio copied this task's context at creation, so the
            # value reaches that spawn and no other session's.
            #
            # Inside the try because starting a proxy can fail (a bound port, an
            # exhausted fd table). Outside it, that failure escaped _process
            # entirely: the in-flight slot set just above leaked, notify_complete
            # never ran, and the whole drain task died with turns still queued.
            session_overrides: dict[str, str] = {}
            # Host this turn in its own tmux server so the TUI can mirror the
            # pane. The name is `permissions.tmux_session_name` because the
            # approval path addresses the same pane to type an answer into it;
            # both call that one function, so the two cannot name different
            # panes. Skipped entirely when tmux is absent — a turn then runs
            # unmirrored rather than not at all.
            if tmux.hosting_available():
                # Socket directory private before tmux binds in it:
                # the socket is a command channel to every pane.
                logs.ensure_private_dir(tmux.panes_root())
                logs.ensure_private_dir(tmux.socket_path().parent)
                pane = tmux.pane_for(
                    permissions.tmux_session_name(self._platform, chat_id, session)
                )
            if pane is not None:
                session_overrides.update(pane.env)
                logger.debug("tmux: chat %s hosted in pane %s", chat_id, pane.session)
            elif not tmux.available():
                # INFO rather than debug: this is the whole reason a live view
                # shows a transcript instead of the agent's terminal, and it is
                # the one cause an operator can actually fix. Silent when they
                # switched hosting off themselves — that one is not a surprise.
                logger.info(
                    "tmux is not on PATH, so this turn runs unmirrored; "
                    "install tmux to watch the agent's own terminal"
                )
            identity_fn = getattr(self._frontend, "sender_identity", None)
            sender_id = ""
            if callable(identity_fn):
                try:
                    sender_id = str(identity_fn(chat_id))
                except Exception:
                    logger.exception("sender_identity failed for chat %s", chat_id)
            # Memory grant wiring: name this turn's sender so the jail
            # grants memory/users/<sender>/ alone, not every sender's
            # profile. Tolerated absent (older sandbox = wider grant).
            session_sender = getattr(sandbox, "session_sender", None)
            if callable(session_sender):
                sender_token = session_sender(sender_id or None)
            if (
                self._egress is not None
                and sandbox.enabled()
                and sandbox.egress_proxy_enabled()
            ):
                self._egress.begin_turn(chat_id, session)
                session_overrides.update(await self._egress.env_for(chat_id, session))
            # The mode this turn runs under, held for all of it. An edit to
            # permissions.mode applies from the next turn.
            turn_permissions = permissions.configured()
            permissions_token = permissions.pin_turn(turn_permissions.mode)
            turn_gated = turn_permissions.enabled
            if self._permissions is not None:
                self._permissions.begin_turn(chat_id, session)
                session_overrides.update(
                    await self._permissions.env_for(
                        chat_id, session, workspace, sender_id=sender_id
                    )
                )
            turn_commands = self._turn_commands()
            if turn_commands is not None and sandbox.enabled():
                command_env = turn_commands.agent_env(workspace)
                command_token = command_env[commands.TOKEN_ENV]
                session_overrides.update(command_env)
            # An ollama turn's model server, so the relay below bridges it.
            session_overrides.update(sandbox.model_endpoint_env(profile.mode))
            session_overrides.update(_cache_ttl_env(profile))
            # Must come before the spawn and after the overrides are known: on a
            # Linux jail the agent's network namespace contains nothing until
            # this bridges the brokered ports into it, and one of those ports
            # belongs to this session's own egress proxy. Inert on macOS, where
            # seatbelt reaches the host's loopback directly.
            relay = await sandbox.open_session_relay(session_overrides, str(chat_id))
            if session_overrides:
                env_token = sandbox.session_env(session_overrides)
            if not turn.background:
                typing_task = asyncio.create_task(self._typing_loop(chat_id))
            if turn.compact:
                response = await self._run_compaction(
                    chat_id,
                    workspace,
                    session,
                    self._frontend.timeout_for(chat_id),
                    profile,
                )
            else:
                identity = getattr(self._frontend, "sender_identity", None)
                suggestions = _suggestions_enabled()
                prompt = text
                if outbox is not None:
                    prompt = f"{prompt}\n\n{agent.outbox_note(outbox)}"
                if suggestions:
                    prompt = f"{prompt}\n\n{SUGGESTIONS_TEMPLATE}"
                if self._platform == "slack":
                    # Last, and tied to the queued turn, not session_facts:
                    # another message can arrive while this one is waiting.
                    prompt = f"{prompt}\n\n{source_event_note(turn.source_event, replayed=turn.replayed)}"
                # The backend's nudge retry (an empty or block-only reply)
                # carries the suggestions instruction too, so the retried
                # answer comes back with working buttons rather than a bare
                # reply. None keeps the backend's plain nudge.
                nudge_prompt = (
                    f"{agent.NUDGE_PROMPT}\n\n{SUGGESTIONS_TEMPLATE}"
                    if suggestions
                    else None
                )
                interim = self._start_interim(chat_id)
                if interim is not None:
                    sink_token = agent.set_progress_sink(interim.emit)
                try:
                    response = await agent.run(
                        workspace,
                        session,
                        prompt,
                        self._platform,
                        user_name=(
                            identity(chat_id)
                            if callable(identity)
                            else self._frontend.sender_name(chat_id)
                        ),
                        channel_context=self._frontend.channel_context(chat_id),
                        timeout=self._frontend.timeout_for(chat_id),
                        nudge_prompt=nudge_prompt,
                        profile=profile,
                        facts=self._frontend.session_facts(chat_id),
                    )
                    if profile.account_pool:
                        profile = self.current_profile(chat_id)
                except asyncio.CancelledError:
                    # FIRST, and the order is load-bearing rather than stylistic:
                    # CancelledError IS a BaseException, so the arm below would
                    # otherwise catch an abort and take the graceful path.
                    # Synchronous on purpose — $stop is somebody waiting for an
                    # ack, and aclose() can spend INTERIM_CLOSE_GRACE draining
                    # posts that are now moot. One in-flight post may be
                    # cancelled with its ts unrecorded; that is the trade.
                    if interim is not None:
                        interim.cancel()
                    raise
                except BaseException:
                    # Both `except ClaudeUnavailableError` and `except Exception`
                    # below post a message of their own; the relay has to be shut
                    # down before either of them does, or a progress line lands
                    # after the error text and a cancelled post leaves an
                    # unrecorded ts. flush=True because on this path there is no
                    # reply body to duplicate against, and the last thing the
                    # agent said before it failed is the most useful line there is.
                    if interim is not None:
                        await interim.aclose(flush=True)
                    raise
                # A stray <suggestions> block is stripped whether or not the
                # feature is on: an agent mid-session keeps emitting them
                # after a toggle-off, and raw machine text must never reach
                # the user. The labels only become buttons while enabled.
                response.body, parsed = _extract_suggestions(response.body)
                if suggestions:
                    response.suggestions = parsed
                if interim is not None:
                    # Before the reply is posted, so a late progress message cannot
                    # land after the answer it was leading up to. Discards whatever
                    # is still held rather than dumping a digest above the reply.
                    await interim.aclose()
                    answered = True
            if self._permissions is not None and turn_gated:
                # After the turn, because the tool count only exists once it is
                # over. Reporting late beats not reporting: an ungated turn is
                # exactly what an operator who enabled approvals must never
                # discover by accident.
                self._permissions.check_turn(chat_id, response, profile.backend)
            logger.debug(
                "process: chat_id=%s response cost=%.4f tokens_in=%s tokens_out=%s",
                chat_id,
                response.cost,
                response.tokens_in,
                response.tokens_out,
            )
            # pty reports it off the statusline; native (non-ollama) adds it up
            # in `_native_context_fields`; ollama withholds it. A turn that
            # doesn't report sets nothing rather than zeroing the reading, so a
            # mode switch mid-thread can't make a large context look small.
            if response.context_tokens and response.context_window_size:
                self._context[chat_id] = (
                    response.context_tokens,
                    response.context_window_size,
                )
            if not turn.compact:
                self._note_idle(chat_id, response, profile)
            if outbox is not None:
                response.attachments = agent.collect_outbox(outbox)
            if turn.background:
                delivered = None
                self._log_background_compaction(chat_id, identifier, profile, response)
            else:
                delivered = await verified_reply.send_verified(
                    self._frontend, chat_id, response
                )
            if delivered:
                agent.archive_outbox(workspace, delivered)
            if outbox is not None:
                agent.retire_outbox(outbox)
            self._event_log.append(
                EVENT_WORKER_DONE,
                source=self._platform,
                backend=current_backend_key(profile),
                identifier=identifier,
                workspace=workspace,
                session_uuid=session,
                cost=response.cost,
                tokens_in=response.tokens_in,
                tokens_out=response.tokens_out,
            )
        except asyncio.CancelledError:
            logger.info("process: chat_id=%s aborted", chat_id)
            # Keep the journal entry: this is exactly the case recovery exists
            # for, and the record is what lets the next start offer it back.
            interrupted = True
            raise
        except ClaudeUnavailableError as exc:
            if sandbox.enabled():
                sandbox_ops.failure("missing", sandbox_routes.turn())
            logger.warning("Claude unavailable for chat %s: %s", chat_id, exc)
            if not turn.background:
                await self._frontend.send(
                    chat_id,
                    Response(body=_public_error("Claude unavailable", exc)),
                )
            self._event_log.append(
                EVENT_WORKER_FAILED,
                source=self._platform,
                backend=current_backend_key(profile),
                identifier=identifier,
                workspace=workspace,
                session_uuid=session,
                error=str(exc),
                reason="unavailable",
            )
        except Exception as exc:
            if sandbox.enabled():
                sandbox_ops.failure(sandbox_ops.classify(exc), sandbox_routes.turn())
            logger.exception("Agent error for chat %s", chat_id)
            # Even a curated public_message is masked: it is built
            # from provider/agent text and posted to the chat.
            public_message = mask_secrets(
                strip_controls(
                    exc.public_message
                    if isinstance(
                        exc,
                        (
                            verified_reply.DeliveryError,
                            AgentTurnError,
                            account_fallback.AccountFallbackError,
                            quota.AccountExhaustedError,
                        ),
                    )
                    else AGENT_FAILURE_NOTICE
                )
            )[0][:1000]
            if not turn.background:
                await self._frontend.send(
                    chat_id,
                    Response(body=public_message),
                )
            self._event_log.append(
                EVENT_WORKER_FAILED,
                source=self._platform,
                backend=current_backend_key(profile),
                identifier=identifier,
                workspace=workspace,
                session_uuid=session,
                error=str(exc),
            )
        finally:
            if not interrupted:
                # Answered, or answered with an error the person can see. Either
                # way nothing is owed, so the record goes.
                self._journal.forget(turn.journal_id)
            self._in_flight.pop(chat_id, None)
            if typing_task is not None:
                typing_task.cancel()
            if sink_token is not None:
                agent.reset_progress_sink(sink_token)
            if interim is not None:
                # Synchronous, like typing_task: a finally on the abort path must
                # not spend INTERIM_CLOSE_GRACE before the "Stopped" ack goes out.
                # Idempotent with the aclose/cancel above.
                interim.cancel()
                # After the reply, so a successful turn's progress message goes
                # only once the answer is there to replace it. On every path, so
                # the next turn never edits a message this one kept.
                await self._frontend.end_progress(chat_id, succeeded=answered)
            if env_token is not None:
                sandbox.reset_session_env(env_token)
            if sender_token is not None:
                sandbox.reset_session_sender(sender_token)
            if permissions_token is not None:
                permissions.reset_turn(permissions_token)
            if pane is not None:
                # Ends the server, so a backend that left its pane running past
                # the deadline is reaped here too. A process-group kill cannot
                # reach a pane child, which is why this is not covered by the
                # backend's own teardown.
                tmux.kill(pane)
            if relay is not None:
                # Closing this drops the namespace's only route to the host, so
                # it has to outlive the spawn. Safe on every path including the
                # abort one, and a no-op unless this was a Linux jail.
                await relay.close()
            if command_token is not None and turn_commands is not None:
                turn_commands.revoke_token(command_token)
            # Per-turn revocation, mirroring the command broker above: the
            # permission and egress tokens this turn's agent held stop
            # working when the turn ends, on every exit path.
            if self._permissions is not None:
                self._permissions.end_turn(chat_id, session)
            if self._egress is not None:
                self._egress.end_turn(chat_id, session)
            if turn.background:
                self._background.discard(chat_id)

    def _start_interim(self, chat_id: int) -> InterimProgress | None:
        """This turn's progress relay, or None when nothing could come of one.

        The second gate is not redundant with the first. `send_progress` is a
        concrete no-op on the ABC, so a frontend that never overrode it — today,
        Telegram — would otherwise get a relay per turn whose drain task ticks for
        the life of the turn and delivers into nothing. Comparing the attribute on
        the class rather than the instance's bound method, the same way
        `tests/test_telegram.py` asserts the no-op is still inherited.
        """
        if not interim_progress_enabled():
            return None
        if type(self._frontend).send_progress is Frontend.send_progress:
            logger.debug(
                "interim: %s does not deliver progress, not starting a relay",
                type(self._frontend).__name__,
            )
            return None

        async def post(text: str) -> None:
            await self._frontend.send_progress(chat_id, text)

        return InterimProgress(post)

    async def _run_compaction(
        self,
        chat_id: int,
        workspace: Path,
        session: str,
        timeout: float | None,
        profile: agent.AgentProfile,
    ) -> Response:
        """Compact the session and render the outcome as this turn's reply.

        Takes the conversation's profile, not the daemon's: a compaction that ran
        under different settings than the turn it compacts would summarize with a
        model the conversation never used and bill it for the privilege.
        """
        # Whatever this chat was holding describes the pre-compaction prompt and
        # is stale the moment the compaction lands. Dropping it (rather than
        # guessing the new size) is what stops a manual `$compact` from being
        # followed straight away by an automatic one on the next message.
        self._context.pop(chat_id, None)
        outcome = await agent.compact(
            workspace, session, timeout=timeout, profile=profile
        )
        if outcome is None:
            return Response(body="This backend can't compact a conversation.")
        return Response(body=outcome.summary(), compaction=outcome)

    def _note_idle(
        self, chat_id: int, response: Response, profile: agent.AgentProfile
    ) -> None:
        """Record what the idle loop needs from the turn that just ended.

        Called inside the turn, so `sandbox.agent_env()` still carries this
        session's overrides and reads the environment the agent actually got.
        Under the sandbox that matters: the one-hour cache setting is not on the
        passthrough list, so the agent ran on the five-minute default whatever
        the daemon's own environment says.
        """
        ttl = _cache_ttl_s(profile, sandbox.agent_env() or os.environ)
        if not response.context_tokens or ttl is None:
            return
        self._idle[chat_id] = IdleReading(
            ended_at=time.monotonic(),
            context_tokens=response.context_tokens,
            cache_ttl_s=ttl,
        )

    def _log_background_compaction(
        self,
        chat_id: int,
        identifier: str,
        profile: agent.AgentProfile,
        response: Response,
    ) -> None:
        """Record an idle compaction where the operator looks, not in the chat."""
        outcome = response.compaction
        if outcome is None:
            result = "unsupported"
        else:
            result = "compacted" if outcome.ok else "failed"
        started = self._in_flight.get(chat_id, {}).get("started_at_monotonic")
        duration = time.monotonic() - started if started is not None else 0.0
        logger.info(
            "idle-compact: chat_id=%s %s: %s",
            chat_id,
            result,
            logs.redact(response.body),
        )
        self._event_log.append(
            EVENT_SESSION_COMPACTED,
            source=self._platform,
            identifier=identifier,
            backend=current_backend_key(profile),
            # No `tokens_after`: nothing measures the whole prompt after a
            # compaction, and the log drops a None field anyway.
            tokens_before=(outcome.pre_tokens or None) if outcome else None,
            conversation_tokens_after=(
                outcome.conversation_tokens_after if outcome else None
            ),
            duration_s=round(duration, 1),
            outcome=result,
        )

    async def idle_compact_loop(self) -> None:
        """Compact quiet chats shortly before their prompt cache expires.

        This reverses the choice `on_message` records, on purpose. Compacting a
        chat nobody returns to used to be a full-context pass for nothing; inside
        the cache lifetime the same pass reads the context at the cached rate, so
        it costs little, and a chat that does come back starts short.
        """
        while True:
            await asyncio.sleep(IDLE_COMPACT_TICK_S)
            try:
                await self.recovery_tick()
                await self.compact_idle_chats()
            except Exception:
                # One bad tick must not end the loop for the daemon's lifetime.
                logger.exception("idle-compact: tick failed")

    async def compact_idle_chats(self, now: float | None = None) -> None:
        """Queue a silent compaction for each chat whose window is open now."""
        if not _idle_compact_enabled():
            return
        now = time.monotonic() if now is None else now
        # A compaction that `abort` dropped before it started never reaches the
        # discard in `_process`, so the cap counts only chats still working.
        self._background = {chat for chat in self._background if self.is_busy(chat)}
        due = self._idle_compact_due(
            now, _idle_compact_tokens(), _idle_compact_lead_min() * 60
        )
        for chat_id in due:
            if len(self._background) >= IDLE_COMPACT_MAX_RUNNING:
                return
            reading = self._idle.pop(chat_id)
            # `_run_compaction` drops it too, but only after the awaits that
            # set up the turn; a message landing first would read the
            # pre-compaction size and queue a second, visible compaction.
            self._context.pop(chat_id, None)
            logger.info(
                "idle-compact: chat_id=%s %s tokens, idle %.0fs of %ss cache",
                chat_id,
                reading.context_tokens,
                now - reading.ended_at,
                reading.cache_ttl_s,
            )
            self._background.add(chat_id)
            await self._enqueue(chat_id, Turn("", compact=True, background=True))

    def _idle_compact_due(self, now: float, threshold: int, lead_s: int) -> list[int]:
        """Chats inside their window, the nearest cache expiry first.

        A reading whose cache already expired is dropped: the pass would read
        the context at the full rate and save nothing, and the on-return gate
        still covers the chat when somebody writes to it.
        """
        due: list[tuple[float, int]] = []
        for chat_id, reading in list(self._idle.items()):
            idle_s = now - reading.ended_at
            if idle_s >= reading.cache_ttl_s:
                self._idle.pop(chat_id)
                continue
            if reading.context_tokens < threshold:
                continue
            # A lead as long as the cache (the five-minute default against a
            # five-minute lead) leaves no window, only a compaction per turn.
            if reading.cache_ttl_s <= lead_s or idle_s < reading.cache_ttl_s - lead_s:
                continue
            if self.is_busy(chat_id) or self.queue_size(chat_id):
                continue
            due.append((reading.ended_at + reading.cache_ttl_s, chat_id))
        return [chat_id for _expiry, chat_id in sorted(due)]

    def heartbeat_extra(self) -> dict:
        """Snapshot in-flight chat jobs for the TUI's Active AI jobs pane.

        Shape mirrors the jobs worker's rows so the dashboard can merge
        across sources with a single normalizer.
        """
        now = time.monotonic()
        running_jobs = [
            {
                "identifier": j["identifier"],
                "label": j["label"],
                "chat_id": chat_id,
                "uptime_s": int(now - j["started_at_monotonic"]),
                "session_uuid": j["session_uuid"],
                # The turn's own agent, not the daemon's: a conversation pinned
                # with `$model` runs a different model from the one the TUI's
                # environment resolves, and the row would otherwise name the
                # wrong one.
                "backend": j.get("backend"),
            }
            for chat_id, j in self._in_flight.items()
        ]
        # Queued turns live only in this process's memory, so the heartbeat is
        # the one place an outside reader can learn they exist. The supervisor
        # needs that to say what a stop is about to cost before it signals.
        extra: dict[str, Any] = {
            "running_jobs": running_jobs,
            "queued_turns": sum(queue.qsize() for queue in self._queues.values()),
            "handler": {
                "failures": self._handler_failures,
                "last_error": self._last_handler_error,
                "last_handled_at": self._last_handled_at,
            },
        }
        # Absent until a canary runs: `claude-tui status` prints scalar extras,
        # and a None here would read as `canary=None` on every row.
        if self._canary is not None:
            extra["canary"] = self._canary
        return extra

    def note_handler_success(self) -> None:
        """The frontend handled one inbound event without raising."""
        self._last_handled_at = _utc_now_iso()

    async def note_handler_failure(self, error: BaseException) -> None:
        """Count a message handler that raised, and alert the operator.

        The platform library catches the error, so the daemon looks healthy
        while every message fails. On 2026-10-27, 52 messages failed over ten
        hours and left only a log line.

        One alert per cooldown window, not one per failure. The alert target can
        be a conversation this daemon serves, and then each alert arrives as a
        new message; with a broken handler that message fails too and would
        alert again, forever. The count in the heartbeat keeps every failure.
        """
        self._handler_failures += 1
        detail = f"{type(error).__name__}: {error}"
        self._last_handler_error = {"at": _utc_now_iso(), "error": detail}
        now = time.monotonic()
        last = self._last_handler_alert_at
        if last is not None and now - last < ALERT_COOLDOWN_S:
            return
        self._last_handler_alert_at = now
        await self._alert_operator(
            "message handler",
            f"{detail}\n{self._handler_failures} failure(s) since start.",
        )

    async def run_canary(self) -> None:
        """One real agent turn at startup, so a broken agent fails loudly now.

        It proves the backend CLI, its login and the sandbox route to the model
        in this daemon's own environment. A daemon started outside the login
        session cannot read the keychain, and then every turn fails. Off unless
        `<platform>.startup_canary` is set.
        """
        flag = settings.get(f"{self._platform.upper()}_STARTUP_CANARY")
        if flag.strip().lower() not in _TRUTHY:
            return
        started = time.monotonic()
        try:
            body = await self._canary_turn()
        except Exception as exc:  # NOT BaseException: a stop must cancel it
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        else:
            # Exact, not a substring: a reply that echoes the prompt or says
            # it cannot answer PONG still contains the word.
            detail = body.strip()
            ok = detail.rstrip(".!").upper() == "PONG"
        self._canary = {
            "ok": ok,
            "at": _utc_now_iso(),
            "duration_s": round(time.monotonic() - started, 1),
            "detail": detail[:CANARY_DETAIL_LIMIT],
        }
        if ok:
            logger.info("canary: agent answered in %.1fs", self._canary["duration_s"])
            return
        logger.error("canary: agent turn failed: %s", self._canary["detail"])
        await self._alert_operator("startup canary", self._canary["detail"])

    async def _canary_turn(self) -> str:
        """The canary's agent run, with the per-turn sandbox route it needs.

        One session for every start, so restarts do not pile up a transcript
        and an account selection each. It grows by one exchange per start.
        """
        sandbox_token = sandbox.pin_turn()
        held: ServiceSet | None = None
        services_token = None
        try:
            held = await self._acquire_sandbox(sandbox_routes.current())
            services_token = _TURN_SERVICES.set(held)
            return await self._canary_agent_turn()
        finally:
            if services_token is not None:
                _TURN_SERVICES.reset(services_token)
            sandbox.reset_turn(sandbox_token)
            await self._release_sandbox(held)

    async def _canary_agent_turn(self) -> str:
        profile = agent.resolve_profile()
        workspace = workspace_path(f"{self._platform}/canary", DATA_DIR)
        workspace.mkdir(parents=True, exist_ok=True)
        overrides = sandbox.model_endpoint_env(profile.mode)
        relay: sandbox.SessionRelay | None = None
        env_token = None
        try:
            relay = await sandbox.open_session_relay(overrides, "canary")
            env_token = sandbox.session_env(overrides) if overrides else None
            response = await agent.run(
                workspace,
                str(uuid5(NAMESPACE_URL, f"{self._platform}/canary")),
                CANARY_PROMPT,
                self._platform,
                channel_context="startup canary",
                timeout=CANARY_TIMEOUT_S,
                profile=profile,
            )
        finally:
            if env_token is not None:
                sandbox.reset_session_env(env_token)
            if relay is not None:
                await relay.close()
        return response.body

    async def _alert_operator(self, what: str, detail: str) -> None:
        """Send one daemon failure to the configured alert target, if any.

        A failed alert is logged and dropped. The log and the heartbeat still
        hold the failure.
        """
        if self._alert_sink is None:
            return
        origin = {"kind": "daemon", "entry": f"{self._platform} {what}"}
        try:
            await self._alert_sink.alert(origin, Result(ok=False, text=detail))
        except Exception:
            logger.exception("alerts: could not deliver the %s alert", what)

    def interrupted_chats(self) -> dict[int, tuple[bool, int]]:
        """chat_id -> (a turn is running, how many turns wait behind it).

        What a stop is about to destroy. Chats with neither are left out, so an
        empty mapping means a stop costs nobody an answer.
        """
        chats: dict[int, tuple[bool, int]] = {}
        for chat_id, task in self._running.items():
            # An idle compaction is nobody's answer and is not journaled, so
            # nothing resumes it: saying "interrupted" would post into a quiet
            # chat about work nobody asked for.
            if not task.done() and chat_id not in self._background:
                chats[chat_id] = (True, 0)
        for chat_id, queue in self._queues.items():
            queued = queue.qsize()
            if not queued and chat_id not in chats:
                continue
            chats[chat_id] = (chats.get(chat_id, (False, 0))[0], queued)
        return chats

    async def resume_pending(self) -> tuple[int, int]:
        """Act on the journal left by the last stop. Returns (replayed, nudged).

        Must run after the sandbox is up, because a replayed turn spawns a jailed
        agent that needs the broker, the egress proxy and the shims, and before
        the frontend starts listening, so a live message cannot overtake work that
        was already waiting.

        `take` persists each reservation before anything here runs, so a crash
        cannot lose a handoff or reset the bounded replay count.
        """
        handed_back: set[str] = set()
        if not self._recovery.empty:

            async def hand_back(entry: PendingTurn) -> None:
                handed_back.add(entry.turn_id)
                await self._replay_chat(entry.chat_id, [entry])

            await self._recovery.resume(self._journal, hand_back)
        replay, nudge = self._journal.take(exclude=self._recovery.owned() | handed_back)
        if not replay and not nudge:
            return 0, 0
        logger.info("resume: replaying %d, offering back %d", len(replay), len(nudge))
        for entry in nudge:
            await self._offer_back(entry)
        by_chat: dict[int, list[PendingTurn]] = {}
        for entry in replay:
            by_chat.setdefault(entry.chat_id, []).append(entry)
        for chat_id, entries in by_chat.items():
            await self._replay_chat(chat_id, entries)
        return len(replay), len(nudge)

    async def recovery_tick(self) -> None:
        """One idle-loop pass of the recovery hooks, skipping busy chats."""
        if self._recovery.empty or self._recovery_lock.locked():
            return
        async with self._recovery_lock:
            busy = {chat for chat in self._running if self.is_busy(chat)}

            async def hand_back(entry: PendingTurn) -> None:
                await self._replay_chat(entry.chat_id, [entry])

            await self._recovery.tick(self._journal, hand_back, busy)

    def _restore_chat(self, entry: PendingTurn) -> None:
        """Put back what a replay or a nudge needs before it can be delivered.

        The route first: the frontend's session tables are empty after a restart,
        so without it the turn runs and then has nowhere to post, and no reaction
        can land on the message that asked. Then the session discriminator, or the
        turn would resume a different conversation than the one the person was in.

        Called once per entry rather than once per chat, because a route carries
        the *message* that asked as well as the thread it lives in, and each turn
        has its own.
        """
        route = entry.route
        if entry.source_event and route.get("message_ts"):
            route = dict(
                route,
                replay_user=entry.source_event.user,
                replay_bot=entry.source_event.bot_id,
            )
        self._frontend.restore_route(entry.chat_id, route)
        if entry.session:
            self._session_counters[entry.chat_id] = entry.session

    async def _offer_back(self, entry: PendingTurn) -> None:
        """Hand one turn back, for the rare case a replay is the wrong answer."""
        try:
            # A notice is not another queued turn. Restore its destination and
            # session without appending a reaction target that will never run.
            if entry.route.get("suppress_reply"):
                return
            route = dict(entry.route)
            route.pop("message_ts", None)
            self._restore_chat(replace(entry, route=route))
            await self._frontend.notify_nudge(entry.chat_id, entry.source_event)
        except Exception:
            logger.exception(
                "resume: could not offer chat_id=%s its interrupted turn",
                entry.chat_id,
            )

    async def _replay_chat(self, chat_id: int, entries: list[PendingTurn]) -> None:
        """Re-queue one chat's pending turns, oldest first.

        Silent by design: no announcement, because the turn's own reaction and its
        reply are what tell the person it is running, exactly as they would for a
        message sent a second ago.
        """
        try:
            await self._frontend.notify_resumed(chat_id, len(entries))
        except Exception:
            # The work matters more than any announcement of it.
            logger.exception(
                "resume: could not tell chat_id=%s it was resumed", chat_id
            )
        for entry in entries:
            self._restore_chat(entry)
            await self._enqueue(
                chat_id,
                Turn(
                    _resume_prompt(entry),
                    compact=entry.compact,
                    journal_id=entry.turn_id,
                    source_event=entry.source_event,
                    replayed=True,
                    unmarked=bool(entry.route.get("unmarked")),
                ),
                replays=entry.replays,
            )

    async def notify_interrupted(self) -> None:
        """Tell every chat with unfinished work that this daemon is going down.

        Called while the frontend is still fully connected, and again (as a
        no-op) from `shutdown`. Both, because the ordering matters in opposite
        directions: the notices must go out before the frontend's own listener is
        torn down, and they must not be forgettable by a caller that only knows
        about `shutdown`. Idempotent, so saying it twice says it once.

        Bounded by a budget: the supervisor SIGKILLs after its grace, and a
        frontend whose API has gone away must cost the exit a few seconds rather
        than the whole window.
        """
        if self._interruptions_sent:
            return
        self._interruptions_sent = True
        chats = self.interrupted_chats()
        if not chats:
            return
        logger.info("shutdown: notifying %d interrupted chat(s)", len(chats))
        try:
            await asyncio.wait_for(
                self._post_interruptions(chats), SHUTDOWN_NOTICE_BUDGET_S
            )
        except TimeoutError:
            logger.warning(
                "shutdown: interruption notices unfinished after %.0fs, exiting anyway",
                SHUTDOWN_NOTICE_BUDGET_S,
            )

    async def _post_interruptions(self, chats: dict[int, tuple[bool, int]]) -> None:
        """Post one notice per chat. One frontend failure never costs the rest."""
        for chat_id, (running, queued) in chats.items():
            try:
                await self._frontend.notify_interrupted(
                    chat_id, running=running, queued=queued
                )
            except Exception:
                logger.exception(
                    "shutdown: could not notify chat_id=%s of its lost work", chat_id
                )

    async def shutdown(self) -> None:
        await self.notify_interrupted()
        for task in self._running.values():
            task.cancel()
        await asyncio.gather(*self._running.values(), return_exceptions=True)


def _auto_compact_pct() -> int:
    """Resolve the auto-compact threshold. 0 (off) for unset or unusable values.

    A junk value disables the feature rather than taking the daemon down: this
    is a cost optimization, not something worth refusing to start over. The
    value is logged so a typo doesn't look like a silently working setting.
    """
    raw = settings.get(AUTO_COMPACT_PCT_VAR).strip()
    if not raw:
        return 0
    try:
        pct = int(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not a number, auto-compact off", AUTO_COMPACT_PCT_VAR, raw
        )
        return 0
    if not 1 <= pct <= 100:
        logger.warning(
            "%s=%d is outside 1-100, auto-compact off", AUTO_COMPACT_PCT_VAR, pct
        )
        return 0
    return pct


def _idle_compact_enabled() -> bool:
    """Live toggle for idle compaction. Read per tick, so an edit needs no restart."""
    return settings.get(IDLE_COMPACT_VAR).strip().lower() in _TRUTHY


def _idle_compact_tokens() -> int:
    return _positive_setting(IDLE_COMPACT_TOKENS_VAR, DEFAULT_IDLE_COMPACT_TOKENS)


def _idle_compact_lead_min() -> int:
    return _positive_setting(IDLE_COMPACT_LEAD_MIN_VAR, DEFAULT_IDLE_COMPACT_LEAD_MIN)


def _positive_setting(name: str, default: int) -> int:
    """A positive integer setting, or its default when unset or unusable.

    The default rather than off, unlike `_auto_compact_pct`: the toggle already
    says whether the feature runs, so a typo in a tuning value should not
    silently switch it off. The value is logged so the typo is visible.
    """
    raw = settings.get(name).strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value > 0:
        return value
    logger.warning("%s=%r is not a positive number, using %d", name, raw, default)
    return default


def _cache_ttl_env(profile: agent.AgentProfile) -> dict[str, str]:
    """The one-hour cache for claude turns while idle compaction is on.

    Claude's five-minute default leaves no window to compact in, so enabling the
    feature without this would do nothing for claude. An operator value in the
    daemon's environment wins. It is forwarded rather than left to inherit,
    because the sandbox passthrough list does not carry it. Ollama mode is left
    alone: that request goes to ollama, not to Anthropic's cache.
    """
    if (
        not _idle_compact_enabled()
        or profile.backend != "claude"
        or profile.mode == "ollama"
    ):
        return {}
    return {CLAUDE_CACHE_TTL_VAR: os.environ.get(CLAUDE_CACHE_TTL_VAR) or "1h"}


def _cache_ttl_s(profile: agent.AgentProfile, env: Mapping[str, str]) -> int | None:
    """How long this turn's prompt stays cached, or None for no idle compaction.

    Under ollama it is whatever the operator declared, None when unset: the
    hosted lifetimes say nothing about the model ollama routed the turn to, and
    ollama's own cache is implicit, with no lifetime to read.
    """
    if profile.mode == "ollama":
        return profile.ollama_cache_ttl_s
    if profile.backend == "codex":
        return CODEX_CACHE_TTL_S
    if env.get(CLAUDE_CACHE_TTL_VAR, "").strip().lower() == "1h":
        return CLAUDE_CACHE_TTL_1H_S
    return CLAUDE_CACHE_TTL_S


def _redact_token(token: str) -> str:
    """Mask a secret for log output."""
    if not token:
        return "<unset>"
    if len(token) <= 4:
        return "***"
    return f"{token[:2]}***{token[-2:]}"


def _log_settings_summary(platform: str, frontend: Frontend) -> None:
    """Dump the resolved runtime settings at startup.

    Pulls shared bits (log level, data dir, agent backend) from the resolved
    settings, then
    appends frontend-specific fields via Frontend.describe(). Secrets are
    expected to be redacted by the frontend before being returned.
    """

    backend = settings.get("AGENT_BACKEND", "claude").lower()
    mode_var = f"{backend.upper()}_MODE"
    mode = settings.get(mode_var, "native").lower()

    logger.info("%s settings:", platform)
    logger.info("  platform        = %s", platform)
    logger.info("  log_level       = %s", os.environ.get("LOG_LEVEL", "INFO").upper())
    logger.info("  data_dir        = %s", DATA_DIR)
    logger.info("  agent_backend   = %s", backend)
    logger.info("  %-15s = %s", mode_var.lower(), mode)
    if mode == "ollama":
        logger.info("  ollama_model    = %s", settings.get("OLLAMA_MODEL", "<unset>"))

    for label, value in frontend.describe().items():
        logger.info("  %-15s = %s", label, value)


def _route_approvals(
    frontend: Frontend, global_budget: GlobalApprovalBudget | None = None
) -> ApprovalBroker:
    """Who answers when a turn reaches past a broker route's scope."""
    return ApprovalBroker(
        approvals_mod.gate_from_frontend(frontend),
        policy=approvals_mod.ApprovalPolicy(never_ask=egress.never_ask_subjects()),
        global_budget=global_budget or GlobalApprovalBudget(),
    )


async def _start_sandbox(
    frontend: Frontend,
    global_budget: GlobalApprovalBudget | None = None,
) -> tuple[broker.Broker | None, SessionEgress | None, commands.CommandBroker | None]:
    """Bring up the credential broker, per-session egress, and command broker.

    All three None when sandboxing is off, which is what makes the spawn sites
    behave exactly as they did before any of this existed.

    Partial failure tears down what already started and re-raises. Without that,
    a command broker that cannot bind left the credential broker listening with
    every route's key loaded in memory and ANTHROPIC_BASE_URL published, for a
    daemon that was on its way to exiting.
    """
    # Approval artifacts are independent of the sandbox. Generate them before
    # the sandbox-off return so a fresh ask-mode deployment has both backends'
    # prompt/hook wiring available.
    permissions.check()
    # Written whether or not approvals are on: permissions.mode is live, and the
    # first ask turn after an edit points claude and codex at these files.
    permissions.write_shim()
    permissions.write_mcp_config()
    permissions.write_pty_settings()
    if not sandbox.enabled():
        # The ChatGPT login is brokered on its own when asked for, so an operator
        # can run the broker for a while before turning the jail on.
        if not codex_auth.enabled():
            return None, None, None
        only = await broker.start_default_broker(
            approvals=_route_approvals(frontend, global_budget), keychain=False
        )
        logger.info("sandbox: off, broker=on for the codex ChatGPT login only")
        return only, None, None
    # Resolved before anything binds a socket, so a bad value is reported by a
    # daemon that has started nothing rather than by one already tearing down.
    egress_mode = sandbox.egress_mode()
    broker_instance = None
    command_broker = None
    try:
        # The broker is shared: its routes are operator config, not something a
        # session earns, so one credential-holding proxy for the daemon is right.
        # Egress is the opposite -- see SessionEgress for why it is per-session.
        # Privsep: that proxy lives in brokerd; tool definitions ride
        # along at spawn so the same brokerd executes command_run, and
        # the command broker below only forwards through its client.
        tools = commands.load_tools()
        broker_instance = await broker.start_default_broker(
            approvals=_route_approvals(frontend, global_budget), tools=tools
        )
        # The broker is daemon-wide, but its bearer token is per turn so the
        # request can be bound to the originating workspace. Publish only the
        # harmless endpoint here; the session token is layered by _process().
        command_broker = commands.CommandBroker(
            sandbox.shim_dir(),
            tools,
            brokerd_client=getattr(broker_instance, "client", None),
        )
        await command_broker.start()
        if sandbox_routes.current() is None:
            command_broker.publish_endpoint()
    except Exception:
        logger.exception("sandbox: startup failed, revoking what already started")
        if command_broker is not None:
            await command_broker.stop()
        if broker_instance is not None:
            await broker_instance.stop()
        raise
    # Built before the log line so the line reports what was actually started.
    # Built whenever the sandbox is: sandbox.egress is live, and a turn starts a
    # proxy only when its pinned egress mode asks for one.
    session_egress = SessionEgress(frontend, global_budget=global_budget)
    logger.info(
        "sandbox: mode=%s broker=%s egress=%s commands=%s content_log=%s",
        sandbox.mode(),
        "on" if broker_instance else "none",
        egress_mode,
        ",".join(command_broker.shimmed) or "none",
        "on" if logs.log_content() else "redacted",
    )
    # macOS cannot report a seatbelt denial, so the agent's own blocked reads are
    # permanently invisible. Probing the denies here is the substitute: it records,
    # per run, that the boundary was actually in force rather than inferring it
    # from an absence of errors.
    # Both halves, in the order that makes the second meaningful. The job worker
    # runs the same gate from its own composition root, so the sequence lives in
    # sandbox.verify_boundary rather than being repeated per daemon.
    await sandbox.verify_boundary()
    return broker_instance, session_egress, command_broker


def _ensure_memory_dirs() -> Path:
    """Create memory/users and memory/knowledge under the resolved memory tree.

    The memory tree itself may be an operator symlink to a notes repository (a
    supported layout; the sandbox grants use its realpath). Resolve that one
    operator-owned component, then create the jail-writable subdirectories
    segment-checked so a planted users/ or knowledge/ symlink is refused.
    """
    memory_root = Path(os.path.realpath(DATA_DIR / "memory"))
    agent.ensure_contained_dir(memory_root, "users")
    agent.ensure_contained_dir(memory_root, "knowledge")
    return memory_root


async def run(frontend: Frontend, platform: str) -> None:
    """Start the orchestrator with the given frontend. Blocks until SIGINT/SIGTERM."""
    from claude_on_the_fly import logs

    logs.disable_core_dumps()
    logs.configure(platform)
    # memory/ is jail-writable, so its subdirectories are created
    # segment-checked: a planted memory/users symlink must not redirect
    # daemon writes outside DATA_DIR/memory.
    _ensure_memory_dirs()

    _log_settings_summary(platform, frontend)

    # Before anything reads the policy: seed the operator's file if it is missing,
    # name any problem with it now, and record what the restart-required fields
    # were, so a later edit to one can be reported rather than silently ignored.
    #
    # Unconditional, where this used to sit inside the sandbox branch. The file
    # holds more than sandbox policy now, and `permissions:` in particular is read
    # with the sandbox off -- so gating the seeding and the validation on
    # `sandbox.enabled()` meant the one deployment shape that most needs the
    # diagnostics was the shape that never got them.
    settings.check_operator_settings()
    # Right after the file is checked, before any service starts: a configured
    # hook that does not load stops startup here rather than run without it.
    hook_context = extensions.ExtensionContext(platform=platform, frontend=frontend)
    intake_hooks = extensions.load(extensions.INTAKE, hook_context)
    recovery_hooks = extensions.load(extensions.RECOVERY, hook_context)
    # Started before anything shared, so a hook that cannot start stops the
    # daemon while there is nothing to undo; stopped last, in `finally`.
    await intake_hooks.start()
    try:
        await recovery_hooks.start()
    except BaseException:
        await intake_hooks.stop()
        raise
    try:
        await _run_with_hooks(frontend, platform, intake_hooks, recovery_hooks)
    finally:
        await intake_hooks.stop()
        await recovery_hooks.stop()


async def _run_with_hooks(
    frontend: Frontend,
    platform: str,
    intake_hooks: extensions.Hooks,
    recovery_hooks: extensions.Hooks,
) -> None:
    """The daemon body once the hooks are loaded and started."""

    # Heartbeat freshness is not an atomic startup guard: two daemons can both
    # pass it before either writes. Claim ownership before sweeping orphaned
    # process groups or starting any shared service.
    heartbeat = HeartbeatWriter(platform)
    heartbeat.claim()

    # Agent CLIs are separate process groups. Recover groups left by a forced
    # daemon stop before accepting new work, and record every live group so the
    # supervisor can reap it even if this process is SIGKILLed.
    process_ledger = ProcessLedger(DATA_DIR / "state" / f"{platform}.pids")
    listener_attached = False
    heartbeat_task: asyncio.Task[None] | None = None
    idle_task: asyncio.Task[None] | None = None

    try:
        process_ledger.sweep()
        agent.add_process_listener(process_ledger.on_process)
        listener_attached = True
        # Same recovery, one layer out: a pane is a child of cotf's tmux server,
        # not of this daemon, so the process ledger above never saw it and it
        # outlives a daemon that died mid-turn. Only this daemon's own prefix --
        # the jobs worker reaps `cotf-job-` on its own schedule, and reaping a
        # sibling's live turn is exactly what the prefix prevents.
        tmux.sweep(permissions.tmux_session_prefix(platform))

        # When sandboxing is enabled, the broker holds the real API keys and the
        # agent reaches them only through loopback. start_default_broker publishes
        # base URLs to the current route or the legacy daemon environment.
        #
        # The egress proxy covers everything the broker cannot: it gates ordinary
        # HTTPS by destination host and, via the approval broker, can ask the
        # operator to grant an unknown one mid-run instead of failing the task.
        policy = sandbox_routes.policy()
        # One operator ask budget across route, egress and permission
        # brokers: per-session rate limits bound a conversation, this
        # bounds the human being asked.
        global_budget = GlobalApprovalBudget()
        # Built whether or not approvals are on: permissions.mode is live. It
        # starts nothing itself; a chat's service starts on its first ask turn.
        session_permissions = SessionPermissions(
            frontend, platform, global_budget=global_budget
        )

        def services_built(built: SandboxServices) -> None:
            # Approvals ride the same brokerd as the credentials, whenever the
            # set is built: at start, or on the first turn that needs it.
            session_permissions.brokerd_client = getattr(
                built.broker, "client", None
            ) or getattr(built.commands, "brokerd_client", None)

        services = SandboxServices(frontend, global_budget, {}, services_built)
        await services.start(policy.chat_mode(platform))
        services_built(services)
        # Read on every heartbeat: the routing and the services are live.
        heartbeat.sandbox = lambda: sandbox_ops.started(
            platform, services.commands, services.broker
        )
        orch = Orchestrator(
            frontend,
            platform,
            permissions_manager=session_permissions,
            alert_sink=live_alert_sink(cron_only=False),
            intake=intake_hooks,
            recovery=recovery_hooks,
            sandbox_services=services,
        )
        frontend.set_orchestrator(orch)

        stop = asyncio.Event()
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)

        heartbeat.set_extra_provider(orch.heartbeat_extra)
        heartbeat_task = asyncio.create_task(heartbeat.run())
        idle_task = asyncio.create_task(orch.idle_compact_loop())

        # Between the sandbox and the listener, deliberately. A replayed turn
        # spawns a jailed agent, so it needs the broker, the proxy and the shims
        # that _start_sandbox built; and queueing it before the frontend accepts
        # traffic is what stops a live message from overtaking work that was
        # already waiting when the daemon went down.
        await orch.resume_pending()

        frontend_task = asyncio.create_task(frontend.start(orch.on_message))
        # Beside the listener, not before it: a slow agent must not hold back
        # the messages that are already arriving.
        with sandbox_routes.use(policy.chat_default, services.urls):
            canary_task = asyncio.create_task(orch.run_canary())
        logger.info("Running (%s). Ctrl+C to stop.", platform)

        await stop.wait()

        logger.info("Shutting down...")
        # First, while the frontend's own connection is still up: tell everyone
        # whose work this stop is about to destroy. Cancelling the frontend task
        # first can tear down the client the notice needs to post through.
        await orch.notify_interrupted()
        heartbeat_task.cancel()
        # Before `orch.shutdown`, so no idle compaction is queued behind a stop.
        idle_task.cancel()
        frontend_task.cancel()
        canary_task.cancel()
        await asyncio.gather(
            heartbeat_task,
            idle_task,
            frontend_task,
            canary_task,
            return_exceptions=True,
        )
        await orch.shutdown()
        await frontend.stop()
        # Stopping these revokes every route out of the sandbox at once.
        await session_permissions.close_all()
        await services.stop()
    finally:
        # Startup or frontend failures can happen before the normal shutdown
        # sequence. Never leave a durable process listener attached to the module.
        if listener_attached:
            agent.remove_process_listener(process_ledger.on_process)
        # Before remove_owned, always. A failure between the heartbeat task
        # starting and the normal shutdown sequence (resume_pending raising, or
        # a sandbox teardown error) used to leave the loop alive across the
        # removal, and its next write recreated the file with a fresh timestamp
        # and the pid of a process that is exiting. The TUI then read a live
        # daemon that was already gone.
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
        if idle_task is not None:
            idle_task.cancel()
            await asyncio.gather(idle_task, return_exceptions=True)
        heartbeat.remove_owned()
        heartbeat.release()
